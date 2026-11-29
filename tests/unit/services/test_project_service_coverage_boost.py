"""Real coverage tests for services.project_service's unexercised branches."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from extensions import db
from models import ProjectMember, Task, TaskStage, Timesheet, User
from services.project_service import ProjectService


def _patch_tenant(mocker, tenant_id, *, global_owner=False, scope=None):
    mocker.patch("services.project_service.get_active_tenant_id", return_value=tenant_id)
    mocker.patch("services.project_service.is_global_owner_user", return_value=global_owner)
    mocker.patch("services.project_service.branch_scope_id_for", return_value=scope)


def _make_user(db_session, tenant, role, suffix):
    user = User(
        username=f"proj-{suffix}-{uuid4().hex[:8]}",
        email=f"proj-{suffix}-{uuid4().hex[:8]}@example.com",
        full_name=f"Project {suffix}",
        tenant_id=tenant.id,
        role_id=role.id,
        branch_id=None,
    )
    user.set_password("password123")
    db_session.add(user)
    db_session.flush()
    return user


class TestParsingHelpers:
    def test_as_int_bool_and_conversion_failures(self):
        with pytest.raises(ValueError, match="قيمة غير صالحة"):
            ProjectService._as_int(True, "flag")
        with pytest.raises(ValueError, match="قيمة غير صالحة"):
            ProjectService._as_int("not-a-number", "id")
        with pytest.raises(ValueError, match="قيمة غير صالحة"):
            ProjectService._as_int([], "id")
        assert ProjectService._as_int(None, "id") is None
        assert ProjectService._as_int("", "id") is None
        assert ProjectService._as_int("12", "id") == 12

    def test_required_int_missing(self):
        with pytest.raises(ValueError, match="قيمة مطلوبة"):
            ProjectService._required_int(None, "id")
        with pytest.raises(ValueError, match="قيمة مطلوبة"):
            ProjectService._required_int("", "id")
        assert ProjectService._required_int("7", "id") == 7

    def test_as_decimal_invalid_and_non_finite(self):
        assert ProjectService._as_decimal(None, "hours") == Decimal("0")
        assert ProjectService._as_decimal("", "hours", default="3") == Decimal("3")
        assert ProjectService._as_decimal("2.75", "hours") == Decimal("2.75")
        with pytest.raises(ValueError, match="رقم غير صالح"):
            ProjectService._as_decimal("abc", "hours")
        with pytest.raises(ValueError, match="رقم غير صالح"):
            ProjectService._as_decimal("NaN", "hours")
        with pytest.raises(ValueError, match="رقم غير صالح"):
            ProjectService._as_decimal("Infinity", "hours")

    def test_as_date_accepts_dates_datetime_and_iso_strings(self):
        assert ProjectService._as_date(None, "date") is None
        assert ProjectService._as_date("", "date") is None
        assert ProjectService._as_date(date(2026, 3, 4), "date") == date(2026, 3, 4)
        assert ProjectService._as_date(datetime(2026, 3, 4, 15, 30), "date") == date(2026, 3, 4)
        assert ProjectService._as_date("2026-03-04T15:30:00", "date") == date(2026, 3, 4)
        with pytest.raises(ValueError, match="تاريخ غير صالح"):
            ProjectService._as_date("not-a-date", "date")

    def test_as_datetime_accepts_dates_datetime_and_iso_strings(self):
        assert ProjectService._as_datetime(None, "when") is None
        assert ProjectService._as_datetime("", "when") is None
        stamp = datetime(2026, 3, 4, 15, 30)
        assert ProjectService._as_datetime(stamp, "when") is stamp
        assert ProjectService._as_datetime(date(2026, 3, 4), "when") == datetime(2026, 3, 4)
        assert ProjectService._as_datetime("2026-03-04T15:30:00", "when") == stamp
        with pytest.raises(ValueError, match="تاريخ غير صالح"):
            ProjectService._as_datetime("not-a-date", "when")

    def test_text_required_and_length_limits(self):
        assert ProjectService._text("  hello  ", "name", 20) == "hello"
        assert ProjectService._text(None, "name", 20) == ""
        with pytest.raises(ValueError, match="قيمة مطلوبة"):
            ProjectService._text("   ", "name", 20, required=True)
        with pytest.raises(ValueError, match="طويل جدًا"):
            ProjectService._text("x" * 21, "name", 20)


class TestGuardHelpers:
    def test_validate_branch_global_unscoped_and_mismatch(self, mocker):
        record = SimpleNamespace(branch_id=5)
        mocker.patch("services.project_service.is_global_owner_user", return_value=True)
        ProjectService._validate_branch(record, None)

        mocker.patch("services.project_service.is_global_owner_user", return_value=False)
        mocker.patch("services.project_service.branch_scope_id_for", return_value=None)
        ProjectService._validate_branch(record, None)
        ProjectService._validate_branch(SimpleNamespace(branch_id=None), None)

        mocker.patch("services.project_service.branch_scope_id_for", return_value=5)
        ProjectService._validate_branch(record, None)
        mocker.patch("services.project_service.branch_scope_id_for", return_value=6)
        with pytest.raises(ValueError, match="فرع آخر"):
            ProjectService._validate_branch(record, None)

    def test_ensure_mutable_terminal_statuses(self):
        for status in ("done", "cancelled"):
            with pytest.raises(ValueError, match="منجز أو ملغي"):
                ProjectService._ensure_mutable(SimpleNamespace(status=status))
        for status in ("planning", "active"):
            ProjectService._ensure_mutable(SimpleNamespace(status=status))

    def test_audit_never_breaks_a_business_operation(self, mocker):
        mocker.patch("utils.helpers.create_audit_log", side_effect=RuntimeError("audit down"))
        ProjectService._audit("create", "projects", 1, {"name": "x"})


class TestProjectLifecycle:
    def test_create_project_tenant_zero_status_and_color_fallback(self, mocker):
        _patch_tenant(mocker, 0)
        with pytest.raises(ValueError, match="معرّف الشركة"):
            ProjectService.create_project({"name": "Zero tenant"}, None)

        _patch_tenant(mocker, 1)
        with pytest.raises(ValueError, match="حالة المشروع"):
            ProjectService.create_project({"name": "Bad status", "status": "archived"}, None)
        with pytest.raises(ValueError, match="طويل جدًا"):
            ProjectService.create_project({"name": "x" * 201}, None)

        project = ProjectService.create_project({"name": "Fallback", "color": "green"}, None)
        assert project.color == "#10b981"
        assert project.status == "planning"

    def test_create_project_with_first_task(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project(
            {
                "name": "With task",
                "name_ar": "مع مهمة",
                "description": "desc",
                "color": "#123456",
                "task_name": "First task",
                "task_user_id": sample_user.id,
            },
            sample_user,
        )
        task = Task.query.filter_by(project_id=project.id).one()
        assert task.name == "First task"
        assert task.assigned_user_id == sample_user.id
        assert task.planned_hours == Decimal("0")

        with pytest.raises(ValueError, match="المستخدم غير صالح"):
            ProjectService.create_project(
                {"name": "Bad assignee", "task_name": "T", "task_user_id": 99999999}, sample_user
            )

    def test_create_project_first_task_flush_failure(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        # Project flush, default-stage flush, then the first-task flush.
        mocker.patch.object(db.session, "flush", side_effect=[None, None, RuntimeError("task flush down")])
        with pytest.raises(RuntimeError, match="task flush down"):
            ProjectService.create_project({"name": "Flush", "task_name": "Never stored"}, sample_user)

    def test_update_project_remaining_branches(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project({"name": "Update me"}, sample_user)
        with pytest.raises(ValueError, match="قيمة مطلوبة"):
            ProjectService.update_project(project.id, {"name": ""}, sample_user)
        with pytest.raises(ValueError, match="حالة المشروع"):
            ProjectService.update_project(project.id, {"status": "unknown"}, sample_user)
        with pytest.raises(ValueError, match="اللون غير صالح"):
            ProjectService.update_project(project.id, {"color": "blue"}, sample_user)

        updated = ProjectService.update_project(
            project.id,
            {"name_ar": "تحديث", "description": "new desc", "status": "", "date_start": date(2026, 5, 1)},
            sample_user,
        )
        assert updated.name_ar == "تحديث"
        assert updated.status == "planning"
        assert updated.date_start == datetime(2026, 5, 1)

    def test_archive_and_restore_project(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project({"name": "Archivable"}, sample_user)
        archived = ProjectService.archive_project(project.id, sample_user)
        assert archived.is_active is False
        with pytest.raises(ValueError, match="غير موجود"):
            ProjectService.get_project(project.id, sample_user)
        assert project not in ProjectService.list_projects(sample_user)

        restored = ProjectService.restore_project(project.id, sample_user)
        assert restored.is_active is True
        assert ProjectService.get_project(project.id, sample_user).id == project.id

    def test_load_project_branch_guard(self, mocker, db_session, sample_user, sample_tenant, sample_branch):
        _patch_tenant(mocker, sample_tenant.id, scope=sample_branch.id)
        project = ProjectService.create_project({"name": "Branched"}, sample_user)
        assert project.branch_id == sample_branch.id

        _patch_tenant(mocker, sample_tenant.id, scope=sample_branch.id + 77)
        with pytest.raises(ValueError, match="فرع آخر"):
            ProjectService.get_project(project.id, sample_user)

    def test_resolve_tenant_user_success_and_rejections(self, mocker, db_session, sample_user, sample_tenant):
        assert ProjectService._resolve_tenant_user(sample_user.id, sample_tenant.id, "uid").id == sample_user.id
        with pytest.raises(ValueError, match="قيمة مطلوبة"):
            ProjectService._resolve_tenant_user(None, sample_tenant.id, "uid")
        with pytest.raises(ValueError, match="المستخدم غير صالح"):
            ProjectService._resolve_tenant_user(99999999, sample_tenant.id, "uid")


class TestTaskBranches:
    def test_create_task_validation_paths(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project({"name": "Tasks"}, sample_user)
        stage = TaskStage.query.filter_by(project_id=project.id).first()

        with pytest.raises(ValueError, match="المهمة الأم"):
            ProjectService.create_task(project.id, {"name": "T", "parent_id": 99999999}, sample_user)
        with pytest.raises(ValueError, match="المستخدم غير صالح"):
            ProjectService.create_task(project.id, {"name": "T", "assigned_user_id": 99999999}, sample_user)
        with pytest.raises(ValueError, match="الأولوية"):
            ProjectService.create_task(project.id, {"name": "T", "priority": "critical"}, sample_user)
        with pytest.raises(ValueError, match="الساعات المخططة"):
            ProjectService.create_task(project.id, {"name": "T", "planned_hours": "-1"}, sample_user)
        with pytest.raises(ValueError, match="الساعات المخططة"):
            ProjectService.create_task(project.id, {"name": "T", "planned_hours": "1000000"}, sample_user)

        task = ProjectService.create_task(
            project.id,
            {
                "name": "Valid",
                "stage_id": stage.id,
                "description": "details",
                "assigned_user_id": sample_user.id,
                "priority": "urgent",
                "planned_hours": "8.5",
                "date_deadline": "2026-12-01T00:00:00",
            },
            sample_user,
        )
        assert task.stage_id == stage.id
        assert task.priority == "urgent"
        assert task.planned_hours == Decimal("8.50")
        assert task.assigned_user_id == sample_user.id

    def test_move_task_out_of_closed_stage_is_refused(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project({"name": "Stages"}, sample_user)
        stages = TaskStage.query.filter_by(project_id=project.id).order_by(TaskStage.sequence).all()
        assert stages[-1].is_closed is True
        task = ProjectService.create_task(project.id, {"name": "Moving"}, sample_user)

        ProjectService.move_task(task.id, stages[-1].id, sample_user)
        with pytest.raises(ValueError, match="مرحلة مغلقة"):
            ProjectService.move_task(task.id, stages[0].id, sample_user)

    def test_recompute_effective_hours_missing_task(self, db_session):
        with pytest.raises(ValueError, match="غير موجودة"):
            ProjectService._recompute_effective_hours(99999999)

    def test_terminal_project_refuses_task_and_member_writes(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project({"name": "Finished"}, sample_user)
        ProjectService.update_project(project.id, {"status": "done"}, sample_user)
        with pytest.raises(ValueError, match="منجز أو ملغي"):
            ProjectService.create_task(project.id, {"name": "Too late"}, sample_user)
        with pytest.raises(ValueError, match="منجز أو ملغي"):
            ProjectService.add_member(project.id, sample_user.id, "member", sample_user)


class TestTimesheetBranches:
    def test_timesheet_status_transitions_and_corrections(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project({"name": "Timesheets"}, sample_user)
        task = ProjectService.create_task(project.id, {"name": "Work"}, sample_user)

        with pytest.raises(ValueError, match="عدد الساعات غير صالح"):
            ProjectService.log_timesheet(task.id, {"hours": "1000000"}, sample_user)
        with pytest.raises(ValueError, match="سجل الوقت غير موجود"):
            ProjectService._load_timesheet(99999999, sample_user)

        first = ProjectService.log_timesheet(task.id, {"hours": "1.5"}, sample_user)
        assert ProjectService.approve_timesheet(first.id, sample_user).status == "approved"
        # A second approval is an idempotent no-op.
        assert ProjectService.approve_timesheet(first.id, sample_user).id == first.id
        with pytest.raises(ValueError, match="يجب رفض السجل المعتمد"):
            ProjectService.correct_timesheet(first.id, {"hours": "3"}, sample_user)

        second = ProjectService.log_timesheet(task.id, {"hours": "2"}, sample_user)
        second.status = "unknown"
        db.session.flush()
        with pytest.raises(ValueError, match="حالة سجل الوقت"):
            ProjectService.approve_timesheet(second.id, sample_user)
        with pytest.raises(ValueError, match="حالة سجل الوقت"):
            ProjectService.reject_timesheet(second.id, sample_user)
        second.status = "pending"
        db.session.flush()

        rejected = ProjectService.reject_timesheet(second.id, sample_user)
        assert rejected.status == "rejected"
        assert rejected.approved_by == sample_user.id
        db.session.refresh(task)
        assert task.effective_hours == Decimal("1.50")

        with pytest.raises(ValueError, match="عدد الساعات غير صالح"):
            ProjectService.correct_timesheet(second.id, {"hours": "0"}, sample_user)
        corrected = ProjectService.correct_timesheet(
            second.id,
            {"hours": "2", "date": "2026-06-15", "description": "fixed"},
            sample_user,
        )
        assert corrected.status == "pending"
        assert corrected.date == date(2026, 6, 15)
        assert corrected.description == "fixed"
        assert corrected.approved_by is None
        ProjectService.approve_timesheet(corrected.id, sample_user)
        db.session.refresh(task)
        assert task.effective_hours == Decimal("3.50")

    def test_timesheets_for_project(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project({"name": "Project timesheets"}, sample_user)
        task = ProjectService.create_task(project.id, {"name": "Logged"}, sample_user)
        entry = ProjectService.log_timesheet(task.id, {"hours": "1"}, sample_user)
        assert any(t.id == entry.id for t in ProjectService.timesheets_for_project(project.id, sample_user))
        assert Timesheet.query.filter_by(id=entry.id).one().status == "pending"


class TestMembers:
    def test_member_roles_and_last_manager_guards(self, mocker, db_session, sample_user, sample_tenant, sample_role):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project({"name": "Team rules"}, sample_user)
        peer = _make_user(db_session, sample_tenant, sample_role, "peer")

        with pytest.raises(ValueError, match="الدور غير صالح"):
            ProjectService.add_member(project.id, sample_user.id, "owner", sample_user)
        manager = ProjectService.add_member(project.id, sample_user.id, "manager", sample_user)
        ProjectService.add_member(project.id, peer.id, "member", sample_user)

        with pytest.raises(ValueError, match="العضو غير موجود"):
            ProjectService._load_member(project.id, 99999999, sample_user)
        with pytest.raises(ValueError, match="الدور غير صالح"):
            ProjectService.change_member_role(project.id, manager.id, "owner", sample_user)
        with pytest.raises(ValueError, match="آخر مدير"):
            ProjectService.remove_member(project.id, manager.id, sample_user)
        with pytest.raises(ValueError, match="آخر مدير"):
            ProjectService.change_member_role(project.id, manager.id, "viewer", sample_user)

        # Promote the peer and add a third manager so both a removal and a
        # manager downgrade can succeed without ever leaving the project with
        # zero managers.
        peer_member = ProjectMember.query.filter_by(project_id=project.id, user_id=peer.id).one()
        ProjectService.change_member_role(project.id, peer_member.id, "lead", sample_user)
        backup = _make_user(db_session, sample_tenant, sample_role, "backup")
        ProjectService.add_member(project.id, backup.id, "manager", sample_user)
        ProjectService.remove_member(project.id, manager.id, sample_user)
        assert ProjectMember.query.filter_by(project_id=project.id, user_id=sample_user.id).count() == 0
        changed = ProjectService.change_member_role(project.id, peer_member.id, "viewer", sample_user)
        assert changed.id == project.id
        assert ProjectMember.query.get(peer_member.id).role == "viewer"

    def test_remove_member_success(self, mocker, db_session, sample_user, sample_tenant):
        _patch_tenant(mocker, sample_tenant.id)
        project = ProjectService.create_project({"name": "Removal"}, sample_user)
        member = ProjectService.add_member(project.id, sample_user.id, "member", sample_user)
        assert ProjectService.remove_member(project.id, member.id, sample_user).id == project.id
        assert ProjectMember.query.get(member.id) is None
