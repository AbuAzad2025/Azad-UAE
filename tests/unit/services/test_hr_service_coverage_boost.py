"""Real coverage tests for services.hr_service's unexercised branches."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from extensions import db
from models import (
    Attendance,
    Branch,
    Department,
    IdempotencyKey,
    LeaveBalance,
    LeaveType,
    OvertimeEntry,
    User,
)
from models.payroll import EmployeeLeave
from services.hr_service import (
    HRService,
    LeaveBalanceService,
    OvertimeService,
    PayrollBatch,
    PayrollEngine,
    PayrollService,
)


def _patch_hr(mocker, tenant_id, *, global_owner=False, branch=None):
    mocker.patch("services.hr_service.get_active_tenant_id", return_value=tenant_id)
    mocker.patch("services.hr_service.is_global_owner_user", return_value=global_owner)
    mocker.patch("services.hr_service.branch_scope_id_for", return_value=branch)


def _make_user(db_session, tenant, role, suffix, branch_id=None):
    user = User(
        username=f"hr-{suffix}-{uuid4().hex[:8]}",
        email=f"hr-{suffix}-{uuid4().hex[:8]}@example.com",
        full_name=f"HR {suffix}",
        tenant_id=tenant.id,
        role_id=role.id,
        branch_id=branch_id,
    )
    user.set_password("password123")
    db_session.add(user)
    db_session.flush()
    return user


def _leave_type(db_session, tenant, suffix, **values):
    lt = LeaveType(tenant_id=tenant.id, name=f"{suffix}-{uuid4().hex[:6]}", **values)
    db_session.add(lt)
    db_session.flush()
    return lt


class TestGuards:
    def test_actor_scope_check_self_tenant_and_branch(self, mocker):
        actor = SimpleNamespace(id=2)
        _patch_hr(mocker, 1, branch=1)
        with pytest.raises(ValueError, match="طلبه أو رفضه"):
            HRService._actor_scope_check(actor, user_id=2, tenant_id=1, branch_id=1)
        with pytest.raises(ValueError, match="شركتك النشطة"):
            HRService._actor_scope_check(actor, user_id=3, tenant_id=9, branch_id=1)
        with pytest.raises(ValueError, match="فرع آخر"):
            HRService._actor_scope_check(actor, user_id=3, tenant_id=1, branch_id=7)
        HRService._actor_scope_check(actor, user_id=3, tenant_id=1, branch_id=1)
        HRService._actor_scope_check(actor)

    def test_target_user_check_missing_and_cross_tenant(
        self, mocker, db_session, sample_user, sample_tenant, sample_role, sample_branch
    ):
        _patch_hr(mocker, sample_tenant.id, branch=None)
        with pytest.raises(ValueError, match="الموظف غير موجود"):
            HRService._target_user_check(sample_user, 99999999)
        assert HRService._target_user_check(sample_user, sample_user.id).id == sample_user.id

        _patch_hr(mocker, sample_tenant.id + 100, branch=None)
        with pytest.raises(ValueError, match="الموظف لا ينتمي"):
            HRService._target_user_check(sample_user, sample_user.id)

        peer = _make_user(db_session, sample_tenant, sample_role, "branch-peer", branch_id=sample_branch.id)
        _patch_hr(mocker, sample_tenant.id, branch=sample_branch.id + 99)
        with pytest.raises(ValueError, match="فرع آخر"):
            HRService._target_user_check(sample_user, peer.id)

    def test_require_active_tenant_rejects_zero_and_none(self, mocker):
        _patch_hr(mocker, 0)
        with pytest.raises(ValueError, match="شركة نشطة"):
            HRService._require_active_tenant(None)
        _patch_hr(mocker, None)
        with pytest.raises(ValueError, match="شركة نشطة"):
            HRService._require_active_tenant(None)
        _patch_hr(mocker, 3)
        assert HRService._require_active_tenant(None) == 3

    def test_current_actor_id_all_outcomes(self, mocker):
        mocker.patch("flask_login.current_user", SimpleNamespace(is_authenticated=True, id=7))
        assert LeaveBalanceService._current_actor_id() == 7
        mocker.patch("flask_login.current_user", SimpleNamespace(is_authenticated=False, id=7))
        assert LeaveBalanceService._current_actor_id() is None

        class BrokenUser:
            @property
            def is_authenticated(self):
                raise RuntimeError("no request context")

        mocker.patch("flask_login.current_user", BrokenUser())
        assert LeaveBalanceService._current_actor_id() is None

    def test_marker_helpers_without_tenant(self):
        raw, digest = LeaveBalanceService._marker_key("hr:test", (1, "a", 2))
        assert raw == "1:a:2"
        assert len(digest) == 64
        assert LeaveBalanceService._has_marker("hr:test", raw, None) is False
        assert LeaveBalanceService._has_marker("hr:test", raw, 0) is False
        assert LeaveBalanceService._write_marker("hr:test", raw, digest, None) is None


class TestAttendanceEdges:
    def test_clock_out_rejects_future_check_in(self, db_session, sample_user, sample_tenant):
        att = Attendance(
            tenant_id=sample_tenant.id,
            user_id=sample_user.id,
            check_in=datetime.now(UTC) + timedelta(hours=1),
            state="draft",
        )
        db_session.add(att)
        db_session.flush()
        with pytest.raises(ValueError, match="قبل تاريخ الحضور"):
            HRService.clock_out(sample_user)

    def test_clock_out_clamps_a_very_short_session(self, mocker, db_session, sample_user, sample_tenant):
        real_now = datetime.now(UTC)
        att = Attendance(
            tenant_id=sample_tenant.id,
            user_id=sample_user.id,
            check_in=real_now,
            state="draft",
        )
        db_session.add(att)
        db_session.flush()
        fake_datetime = mocker.patch("services.hr_service.datetime")
        fake_datetime.now.side_effect = [real_now, real_now + timedelta(seconds=1)]
        result = HRService.clock_out(sample_user)
        assert result.work_hours == Decimal("0.01")

    def test_clock_out_rejects_an_impossibly_long_session(self, mocker, db_session, sample_user, sample_tenant):
        real_now = datetime.now(UTC)
        att = Attendance(
            tenant_id=sample_tenant.id,
            user_id=sample_user.id,
            check_in=real_now.replace(hour=0, minute=0, second=0, microsecond=0),
            state="draft",
        )
        db_session.add(att)
        db_session.flush()
        fake_datetime = mocker.patch("services.hr_service.datetime")
        fake_datetime.now.side_effect = [real_now, real_now + timedelta(hours=25)]
        with pytest.raises(ValueError, match="بين 0 و 24 ساعة"):
            HRService.clock_out(sample_user)

    def test_correct_attendance_all_guards(self, mocker, db_session, sample_user, sample_tenant, sample_branch):
        att = Attendance(
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
            user_id=sample_user.id,
            check_in=datetime.now(UTC) - timedelta(hours=2),
            state="draft",
            notes="original",
        )
        db_session.add(att)
        db_session.flush()
        _patch_hr(mocker, sample_tenant.id, branch=None)
        actor = SimpleNamespace(id=2)

        with pytest.raises(ValueError, match="سجل الحضور غير موجود"):
            HRService.correct_attendance(99999999, {"reason": "x"}, actor)
        with pytest.raises(ValueError, match="سبب التصحيح مطلوب"):
            HRService.correct_attendance(att.id, {"work_hours": "3"}, actor)
        with pytest.raises(ValueError, match="بين 0 و 24 ساعة"):
            HRService.correct_attendance(att.id, {"reason": "x", "work_hours": "25"}, actor)
        with pytest.raises(ValueError, match="بين 0 و 24 ساعة"):
            HRService.correct_attendance(att.id, {"reason": "x", "work_hours": "-1"}, actor)

        _patch_hr(mocker, sample_tenant.id + 10, branch=None)
        with pytest.raises(ValueError, match="لا ينتمي"):
            HRService.correct_attendance(att.id, {"reason": "x"}, actor)
        _patch_hr(mocker, sample_tenant.id, branch=sample_branch.id + 10)
        with pytest.raises(ValueError, match="فرع آخر"):
            HRService.correct_attendance(att.id, {"reason": "x"}, actor)

        _patch_hr(mocker, sample_tenant.id, global_owner=True)
        corrected = HRService.correct_attendance(
            att.id, {"reason": "fixed", "work_hours": "7.5", "state": "validated"}, actor
        )
        assert corrected.work_hours == Decimal("7.50")
        assert corrected.state == "validated"
        assert "fixed" in corrected.notes
        draft = HRService.correct_attendance(att.id, {"reason": "again", "state": "draft"}, actor)
        assert draft.state == "draft"
        assert "again" in draft.notes


class TestLeaveGuards:
    def test_request_leave_past_date_and_overlap(self, mocker, db_session, sample_user, sample_tenant):
        lt = _leave_type(db_session, sample_tenant, "boost", days_per_year=60)
        _patch_hr(mocker, sample_tenant.id)
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        with pytest.raises(ValueError, match="تاريخ سابق"):
            HRService.request_leave({"leave_type_id": lt.id, "date_from": yesterday, "date_to": yesterday}, sample_user)
        first = HRService.request_leave(
            {"leave_type_id": lt.id, "date_from": "2030-01-01", "date_to": "2030-01-05"}, sample_user
        )
        assert first.duration == Decimal("5")
        with pytest.raises(ValueError, match="يتداخل"):
            HRService.request_leave(
                {"leave_type_id": lt.id, "date_from": "2030-01-04", "date_to": "2030-01-06"}, sample_user
            )

    def test_request_leave_manager_and_balance_recalculation_guard(
        self, mocker, db_session, sample_user, sample_tenant, sample_role
    ):
        lt = _leave_type(db_session, sample_tenant, "small", days_per_year=1)
        manager = _make_user(db_session, sample_tenant, sample_role, "manager")
        _patch_hr(mocker, sample_tenant.id)
        with pytest.raises(ValueError, match="الرصيد المتبقي لا يكفي"):
            HRService.request_leave(
                {
                    "leave_type_id": lt.id,
                    "date_from": "2031-01-01",
                    "date_to": "2031-01-03",
                    "manager_id": manager.id,
                },
                sample_user,
            )

        class NegativeAfterReservation:
            pending_days = Decimal("0")
            remaining_days = Decimal("5")

            def recalculate(self):
                self.remaining_days = Decimal("-1")

        mocker.patch(
            "services.hr_service.LeaveBalanceService.get_or_create_balance",
            return_value=NegativeAfterReservation(),
        )
        with pytest.raises(ValueError, match="الرصيد المتبقي لا يكفي"):
            HRService.request_leave(
                {
                    "leave_type_id": lt.id,
                    "date_from": "2031-02-01",
                    "date_to": "2031-02-02",
                    "manager_id": manager.id,
                },
                sample_user,
            )

    def test_approve_leave_balance_guards(self, mocker, db_session, sample_user, sample_tenant, sample_role):
        lt = _leave_type(db_session, sample_tenant, "approve", days_per_year=10)
        _patch_hr(mocker, sample_tenant.id)
        leave = HRService.request_leave(
            {"leave_type_id": lt.id, "date_from": "2032-01-01", "date_to": "2032-01-02"}, sample_user
        )
        manager = _make_user(db_session, sample_tenant, sample_role, "approver")

        class NoBalance:
            pending_days = Decimal("0")
            remaining_days = Decimal("0")
            taken_days = Decimal("0")

            def recalculate(self):
                self.remaining_days = Decimal("0")

        mocker.patch("services.hr_service.LeaveBalanceService.get_or_create_balance", return_value=NoBalance())
        with pytest.raises(ValueError, match="اعتماد الإجازة"):
            HRService.approve_leave(leave.id, manager)

        class NegativeAfterConsumption:
            pending_days = Decimal("5")
            remaining_days = Decimal("1")
            taken_days = Decimal("0")

            def recalculate(self):
                self.remaining_days = Decimal("-1")

        mocker.patch(
            "services.hr_service.LeaveBalanceService.get_or_create_balance",
            return_value=NegativeAfterConsumption(),
        )
        with pytest.raises(ValueError, match="اعتماد الإجازة"):
            HRService.approve_leave(leave.id, manager)

    def test_refuse_leave_balance_guard(self, mocker, db_session, sample_user, sample_tenant, sample_role):
        lt = _leave_type(db_session, sample_tenant, "refuse", days_per_year=10)
        _patch_hr(mocker, sample_tenant.id)
        leave = HRService.request_leave(
            {"leave_type_id": lt.id, "date_from": "2033-01-01", "date_to": "2033-01-02"}, sample_user
        )
        manager = _make_user(db_session, sample_tenant, sample_role, "refuser")

        class NegativeAfterRelease:
            pending_days = Decimal("5")

            def recalculate(self):
                self.remaining_days = Decimal("-1")

        mocker.patch("services.hr_service.LeaveBalanceService.get_balance", return_value=NegativeAfterRelease())
        with pytest.raises(ValueError, match="اعتماد الإجازة"):
            HRService.refuse_leave(leave.id, manager, reason="no")

        mocker.patch("services.hr_service.LeaveBalanceService.get_balance", return_value=None)
        assert HRService.refuse_leave(leave.id, manager, reason="busy").state == "refused"

    def test_request_leave_flush_failure(self, mocker, db_session, sample_user, sample_tenant):
        lt = _leave_type(db_session, sample_tenant, "flush", days_per_year=10)
        _patch_hr(mocker, sample_tenant.id)
        # The balance is flushed first; the leave insert is the second flush.
        mocker.patch.object(db.session, "flush", side_effect=[None, RuntimeError("leave flush down")])
        with pytest.raises(RuntimeError, match="leave flush down"):
            HRService.request_leave(
                {"leave_type_id": lt.id, "date_from": "2034-01-01", "date_to": "2034-01-02"}, sample_user
            )


class TestDepartmentsAndLeaveTypes:
    def test_department_duplicates_update_and_active_toggle(self, mocker, db_session, sample_user, sample_tenant):
        _patch_hr(mocker, sample_tenant.id)
        first = HRService.create_department(
            {
                "name": "Engineering",
                "name_ar": "هندسة",
                "manager_id": sample_user.id,
                "parent_id": None,
                "color": "#111111",
            },
            sample_user,
        )
        with pytest.raises(ValueError, match="مستخدم بالفعل"):
            HRService.create_department({"name": "engineering"}, sample_user)
        with pytest.raises(ValueError, match="مستخدم بالفعل"):
            HRService.create_department({"name": "Other", "name_ar": "هندسة"}, sample_user)
        with pytest.raises(ValueError, match="القسم غير موجود"):
            HRService.update_department(99999999, {"name": "X"}, sample_user)

        _patch_hr(mocker, sample_tenant.id + 1)
        with pytest.raises(ValueError, match="لا ينتمي"):
            HRService.update_department(first.id, {"name": "X"}, sample_user)

        _patch_hr(mocker, sample_tenant.id)
        updated = HRService.update_department(
            first.id, {"name": "Engineering 2", "name_ar": "", "color": ""}, sample_user
        )
        assert updated.name == "Engineering 2"
        assert updated.name_ar is None
        assert updated.color == "#111111"

        second = HRService.create_department({"name": "Sales"}, sample_user)
        with pytest.raises(ValueError, match="مستخدم بالفعل"):
            HRService.update_department(second.id, {"name": "Engineering 2"}, sample_user)

        with pytest.raises(ValueError, match="القسم غير موجود"):
            HRService.set_department_active(99999999, False, sample_user)
        _patch_hr(mocker, sample_tenant.id + 1)
        with pytest.raises(ValueError, match="لا ينتمي"):
            HRService.set_department_active(first.id, False, sample_user)
        _patch_hr(mocker, sample_tenant.id)
        assert HRService.set_department_active(first.id, False, sample_user).is_active is False
        assert Department.query.filter_by(id=first.id).one().is_active is False

    def test_leave_type_creation_and_toggle(self, mocker, db_session, sample_user, sample_tenant):
        _patch_hr(mocker, sample_tenant.id)
        with pytest.raises(ValueError, match="نوع الإجازة مطلوب"):
            HRService.create_leave_type({}, sample_user)
        with pytest.raises(ValueError, match="سالبة"):
            HRService.create_leave_type({"name": "Bad", "days_per_year": "-1"}, sample_user)
        lt = HRService.create_leave_type(
            {
                "name": "Sick",
                "name_ar": "مرضية",
                "color": "#abcdef",
                "allocation_type": "accrual",
                "days_per_year": "14",
                "carry_forward_days": "3",
                "max_carry_forward": "5",
            },
            sample_user,
        )
        assert lt.days_per_year == 14
        assert lt.carry_forward_days == 3
        assert lt.is_active is True

        with pytest.raises(ValueError, match="غير صالح"):
            HRService.set_leave_type_active(99999999, False, sample_user)
        _patch_hr(mocker, sample_tenant.id + 5)
        with pytest.raises(ValueError, match="غير صالح"):
            HRService.set_leave_type_active(lt.id, False, sample_user)
        _patch_hr(mocker, sample_tenant.id)
        assert HRService.set_leave_type_active(lt.id, False, sample_user).is_active is False

    def test_list_active_users(self, mocker, db_session, sample_user, sample_tenant):
        _patch_hr(mocker, sample_tenant.id)
        users = HRService.list_active_users(sample_tenant.id)
        assert any(u.id == sample_user.id for u in users)


class TestContracts:
    def test_contract_validation_and_transitions(self, mocker, db_session, sample_user, sample_tenant, sample_branch):
        _patch_hr(mocker, sample_tenant.id, global_owner=True)
        with pytest.raises(ValueError, match="الموظف مطلوب"):
            HRService.create_contract({}, sample_user)
        with pytest.raises(ValueError, match="تاريخ نهاية العقد"):
            HRService.create_contract(
                {"user_id": sample_user.id, "date_start": "2026-02-01", "date_end": "2026-01-01"}, sample_user
            )
        with pytest.raises(ValueError, match="الأجر لا يمكن"):
            HRService.create_contract({"user_id": sample_user.id, "wage": "-1"}, sample_user)

        contract = HRService.create_contract(
            {
                "user_id": sample_user.id,
                "branch_id": sample_branch.id,
                "date_start": "2026-01-01",
                "date_end": "2027-01-01",
                "wage": "5000",
            },
            sample_user,
        )
        assert contract.state == "draft"
        assert contract.date_end == date(2027, 1, 1)

        _patch_hr(mocker, sample_tenant.id, branch=None)
        with pytest.raises(ValueError, match="العقد غير موجود"):
            HRService.transition_contract(99999999, "active", sample_user)
        _patch_hr(mocker, sample_tenant.id + 10, branch=None)
        with pytest.raises(ValueError, match="لا ينتمي"):
            HRService.transition_contract(contract.id, "active", sample_user)
        _patch_hr(mocker, sample_tenant.id, branch=sample_branch.id + 10)
        with pytest.raises(ValueError, match="فرع آخر"):
            HRService.transition_contract(contract.id, "active", sample_user)
        _patch_hr(mocker, sample_tenant.id, branch=None)
        with pytest.raises(ValueError, match="انتقال حالة العقد"):
            HRService.transition_contract(contract.id, "terminated", sample_user)
        assert HRService.transition_contract(contract.id, "active", sample_user).state == "active"
        assert HRService.transition_contract(contract.id, "expired", sample_user).state == "expired"


class TestPayrollHelpers:
    def test_approve_batch_without_deductions(self, mocker):
        tx = MagicMock()
        tx.id = 10
        tx.basic_amount = Decimal("100")
        tx.allowances = Decimal("20")
        tx.deductions = Decimal("0")
        tx.net_salary = Decimal("120")
        batch = PayrollBatch([tx], status="draft", tenant_id=1, branch_id=1, month=1, year=2026)
        mocker.patch("services.gl_service.GLService.ensure_core_accounts")
        mocker.patch(
            "services.gl_service.GLService.get_account_code_for_concept",
            side_effect=["PAYROLL_EXPENSE_ACC", "PAYROLL_PAYABLE_ACC"],
        )
        post = mocker.patch("services.gl_posting.post_or_fail", return_value=SimpleNamespace(id=9))
        entry = PayrollService.approve_batch(batch, 1)
        assert entry.id == 9
        assert len(post.call_args[0][0]) == 2
        assert tx.status == "approved"

    def test_register_debt_without_tenant(self):
        PayrollEngine._debt_registry.clear()
        entry = PayrollEngine.register_employee_debt(4, None, "12.345", 2, 2026)
        assert entry["tenant_id"] is None
        assert entry["amount"] == Decimal("12.35")

    def test_unpaid_leave_deduction_loop_outcomes(self, mocker):
        matching = SimpleNamespace(start_date=date(2026, 6, 1), end_date=date(2026, 6, 2), days_taken=3)
        other = SimpleNamespace(start_date=date(2025, 6, 1), end_date=date(2025, 6, 2), days_taken=9)
        query = MagicMock()
        query.filter.return_value = query
        query.all.return_value = [matching, other]
        mocker.patch.object(EmployeeLeave, "query", new_callable=mocker.PropertyMock, return_value=query)
        assert PayrollEngine.get_unpaid_leave_deduction(SimpleNamespace(id=1), 6, 2026) == 3
        assert PayrollEngine.get_unpaid_leave_deduction(SimpleNamespace(id=1), 7, 2026) == 0


class TestLeaveBalances:
    def test_accrue_leave_negative_zero_and_idempotent(self, db_session, sample_user, sample_tenant):
        lt = _leave_type(db_session, sample_tenant, "accrue", days_per_year=10)
        with pytest.raises(ValueError, match="لا يمكن أن يكون سالباً"):
            LeaveBalanceService.accrue_leave(sample_user.id, lt.id, 2026, -1, tenant_id=sample_tenant.id)
        zero = LeaveBalanceService.accrue_leave(
            sample_user.id, lt.id, 2026, 0, tenant_id=sample_tenant.id, actor_id=sample_user.id
        )
        assert zero.entitled_days == Decimal("10")
        first = LeaveBalanceService.accrue_leave(
            sample_user.id, lt.id, 2026, 2, tenant_id=sample_tenant.id, actor_id=sample_user.id
        )
        assert first.entitled_days == Decimal("12")
        replay = LeaveBalanceService.accrue_leave(
            sample_user.id, lt.id, 2026, 2, tenant_id=sample_tenant.id, actor_id=sample_user.id
        )
        assert replay.entitled_days == Decimal("12")
        assert IdempotencyKey.query.filter_by(endpoint="hr:leave-accrual").count() == 1

    def test_carry_forward_current_year_and_replay(self, db_session, sample_user, sample_tenant):
        current_year = date.today().year
        lt = _leave_type(db_session, sample_tenant, "carry", days_per_year=20, max_carry_forward=5)
        with pytest.raises(ValueError, match="سنة حالية أو قادمة"):
            LeaveBalanceService.carry_forward_leave(
                sample_user.id, lt.id, current_year, tenant_id=sample_tenant.id, actor_id=sample_user.id
            )
        LeaveBalanceService.get_or_create_balance(sample_user.id, lt.id, 2025, tenant_id=sample_tenant.id)
        first = LeaveBalanceService.carry_forward_leave(
            sample_user.id, lt.id, 2025, tenant_id=sample_tenant.id, actor_id=sample_user.id
        )
        assert first.carried_forward == Decimal("5")
        replay = LeaveBalanceService.carry_forward_leave(
            sample_user.id, lt.id, 2025, tenant_id=sample_tenant.id, actor_id=sample_user.id
        )
        assert replay.id == first.id
        assert LeaveBalance.query.filter_by(
            tenant_id=sample_tenant.id, user_id=sample_user.id, leave_type_id=lt.id, year=2025
        ).one().entitled_days == Decimal("15")

    def test_carry_forward_uses_larger_carry_days_cap(self, db_session, sample_user, sample_tenant):
        lt = _leave_type(
            db_session, sample_tenant, "carry-cap", days_per_year=20, carry_forward_days=9, max_carry_forward=5
        )
        LeaveBalanceService.get_or_create_balance(sample_user.id, lt.id, 2024, tenant_id=sample_tenant.id)
        carried = LeaveBalanceService.carry_forward_leave(
            sample_user.id, lt.id, 2024, tenant_id=sample_tenant.id, actor_id=sample_user.id
        )
        assert carried.carried_forward == Decimal("9")


class TestOvertimeEdges:
    def test_create_entry_validation_and_bad_transition(self, mocker, db_session, sample_user, sample_tenant):
        _patch_hr(mocker, sample_tenant.id, branch=None)
        base = {"user_id": sample_user.id, "overtime_date": date(2026, 4, 1), "hours": "1"}
        with pytest.raises(ValueError, match="أكبر من صفر"):
            OvertimeService.create_entry({**base, "hours": "0"}, sample_user)
        with pytest.raises(ValueError, match="معامل الأجر الإضافي"):
            OvertimeService.create_entry({**base, "rate_multiplier": "3"}, sample_user)
        with pytest.raises(ValueError, match="معامل الأجر الإضافي"):
            OvertimeService.create_entry({**base, "rate_multiplier": "0"}, sample_user)
        entry = OvertimeService.create_entry(base, sample_user)
        assert entry.state == "draft"
        with pytest.raises(ValueError, match="حالة العمل الإضافي غير صالحة"):
            OvertimeService.transition_status(entry, "pending", sample_user)

    def test_list_entries_filters_by_branch_and_status(
        self, mocker, db_session, sample_user, sample_tenant, sample_branch
    ):
        _patch_hr(mocker, sample_tenant.id, branch=sample_branch.id)
        entry = OvertimeService.create_entry(
            {
                "user_id": sample_user.id,
                "branch_id": sample_branch.id,
                "overtime_date": date(2026, 4, 2),
                "hours": "2",
                "rate_multiplier": "1.25",
                "overtime_type": "weekend",
            },
            sample_user,
        )
        other_branch = Branch(
            tenant_id=sample_tenant.id,
            name=f"Other {uuid4().hex[:6]}",
            code=f"OB{uuid4().hex[:4].upper()}",
            is_active=True,
        )
        db_session.add(other_branch)
        db_session.flush()
        hidden = OvertimeEntry(
            tenant_id=sample_tenant.id,
            user_id=sample_user.id,
            branch_id=other_branch.id,
            overtime_date=date(2026, 4, 3),
            hours=Decimal("1"),
            rate_multiplier=Decimal("1"),
            status="pending",
        )
        db_session.add(hidden)
        db_session.flush()

        rows = OvertimeService.list_entries(
            sample_user,
            {
                "user_id": sample_user.id,
                "status": "pending",
                "date_from": "2026-04-01",
                "date_to": "2026-04-30",
            },
        )
        ids = [row.id for row in rows]
        assert entry.id in ids
        assert hidden.id not in ids
