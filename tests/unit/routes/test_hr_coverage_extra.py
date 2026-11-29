"""Focused coverage tests for routes/hr.py.

Exercises every route branch of the HR blueprint: attendance correction,
department edit/toggle, contract transitions, leave-type management, the
leave-ledger "all users" branch, the overtime hours filter, service-level
validation errors, and permission denials.

All DB/auth boundaries are mocked at the route boundary, in the same style as
``tests/unit/routes/test_hr.py`` and ``tests/unit/routes/test_hr_routes.py``.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from werkzeug.exceptions import NotFound

from tests.unit.routes.conftest import _chain_query, unauthenticated_client


def _obj(**kwargs):
    obj = MagicMock()
    obj.id = kwargs.get("id", 1)
    obj.name = kwargs.get("name", "Unit")
    obj.name_ar = kwargs.get("name_ar")
    obj.tenant_id = kwargs.get("tenant_id", 1)
    obj.user_id = kwargs.get("user_id", 5)
    obj.branch_id = kwargs.get("branch_id", 2)
    obj.state = kwargs.get("state", "draft")
    obj.duration = kwargs.get("duration", 5)
    obj.hours = kwargs.get("hours", 5)
    obj.work_hours = kwargs.get("work_hours", 8)
    obj.is_active = kwargs.get("is_active", True)
    obj.check_in = kwargs.get("check_in", datetime(2026, 6, 26, 9, 0))
    obj.fully_deducted_at = kwargs.get("fully_deducted_at")
    return obj


def _mock_attendance(**kwargs):
    return _obj(**kwargs)


def _mock_leave(**kwargs):
    return _obj(**kwargs)


def _mock_balance(**kwargs):
    return _obj(**kwargs)


def _mock_overtime(**kwargs):
    return _obj(**kwargs)


@contextmanager
def _hr_env(**kwargs):
    """Patch every service/DB boundary used by routes/hr.py."""
    tid = kwargs.get("tid", 1)
    users = kwargs.get("users", [_obj(id=u) for u in (1, 2)])
    balances = kwargs.get("balances", [_mock_balance(id=7)])
    entries = kwargs.get("entries", [_mock_overtime(id=10, hours=4)])
    leaves = kwargs.get("leaves", [_mock_leave(id=3)])
    departments = kwargs.get("departments", [_obj(id=4)])
    records = kwargs.get("records", [_mock_attendance(id=2)])
    leave_types = kwargs.get("leave_types", [_obj(id=6)])

    with ExitStack() as stack:
        stack.enter_context(patch("routes.hr.render_template", return_value="ok"))
        stack.enter_context(patch("routes.hr.get_active_tenant_id", return_value=tid))
        stack.enter_context(patch("routes.hr.tenant_query", side_effect=lambda model: _chain_query(all=leave_types)))
        stack.enter_context(patch("routes.hr.branch_scope_id_for", return_value=kwargs.get("branch_id", 2)))
        stack.enter_context(patch("routes.hr.HRService.report_attendance", return_value=records))
        stack.enter_context(patch("routes.hr.HRService.list_leaves", return_value=leaves))
        stack.enter_context(patch("routes.hr.HRService.list_departments", return_value=departments))
        stack.enter_context(patch("routes.hr.HRService.list_active_users", return_value=users))
        stack.enter_context(patch("routes.hr.HRService.clock_in", return_value=_mock_attendance()))
        stack.enter_context(patch("routes.hr.HRService.clock_out", return_value=_mock_attendance(work_hours=7.5)))
        stack.enter_context(
            patch(
                "routes.hr.HRService.correct_attendance",
                return_value=_mock_attendance(id=11, work_hours=7),
            )
        )
        stack.enter_context(patch("routes.hr.HRService.request_leave", return_value=_mock_leave()))
        stack.enter_context(patch("routes.hr.HRService.approve_leave", return_value=_mock_leave()))
        stack.enter_context(patch("routes.hr.HRService.refuse_leave", return_value=_mock_leave()))
        stack.enter_context(patch("routes.hr.HRService.create_department", return_value=_obj()))
        stack.enter_context(patch("routes.hr.HRService.update_department", return_value=_obj()))
        stack.enter_context(patch("routes.hr.HRService.set_department_active", return_value=_obj()))
        stack.enter_context(patch("routes.hr.HRService.create_contract", return_value=_obj()))
        stack.enter_context(patch("routes.hr.HRService.transition_contract", return_value=_obj()))
        stack.enter_context(patch("routes.hr.HRService.create_leave_type", return_value=_obj()))
        stack.enter_context(patch("routes.hr.HRService.set_leave_type_active", return_value=_obj()))
        stack.enter_context(patch("routes.hr.LeaveBalanceService.list_balances", return_value=balances))
        stack.enter_context(patch("routes.hr.LeaveBalanceService.accrue_leave", return_value=_mock_balance()))
        stack.enter_context(patch("routes.hr.LeaveBalanceService.carry_forward_leave", return_value=_mock_balance()))
        stack.enter_context(patch("routes.hr.OvertimeService.list_entries", return_value=entries))
        stack.enter_context(patch("routes.hr.OvertimeService.create_entry", return_value=_mock_overtime()))
        stack.enter_context(patch("routes.hr.OvertimeService.approve_entry", return_value=_mock_overtime()))
        stack.enter_context(patch("routes.hr.OvertimeService.reject_entry", return_value=_mock_overtime()))
        stack.enter_context(patch("routes.hr.tenant_get_or_404", return_value=_obj()))
        stack.enter_context(patch("routes.hr.LoggingCore.log_audit"))
        stack.enter_context(patch("extensions.limiter.limit", return_value=lambda f: f))
        yield


@pytest.fixture
def hr_client(app_factory, bypass_permission_auth):
    from routes.hr import hr_bp

    app = app_factory(hr_bp)
    return app.test_client()


class TestHrAuthExtra:
    def test_attendance_requires_login(self, hr_client):
        with _hr_env(), unauthenticated_client(hr_client):
            resp = hr_client.get("/hr/attendance")
        assert resp.status_code == 401

    def test_attendance_denied_without_permission(self, hr_client, bypass_permission_auth):
        bypass_permission_auth.has_permission.return_value = False
        bypass_permission_auth.is_super_admin.return_value = False
        with (
            _hr_env(),
            patch("utils.decorators.is_global_owner_user", return_value=False),
        ):
            resp = hr_client.get("/hr/attendance")
        assert resp.status_code == 403


class TestHrAttendanceExtra:
    def test_attendance_without_filters(self, hr_client):
        with _hr_env():
            resp = hr_client.get("/hr/attendance")
        assert resp.status_code == 200

    def test_attendance_filters(self, hr_client):
        with _hr_env():
            resp = hr_client.get("/hr/attendance?user_id=3&date_from=2026-01-01&date_to=2026-06-30")
        assert resp.status_code == 200

    def test_clock_in_with_form_branch(self, hr_client):
        with _hr_env():
            resp = hr_client.post("/hr/attendance/clock-in", data={"branch_id": "9"})
        assert resp.status_code == 302

    def test_clock_in_uses_scope_when_branch_absent(self, hr_client):
        with _hr_env():
            resp = hr_client.post("/hr/attendance/clock-in")
        assert resp.status_code == 302

    def test_clock_in_value_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.clock_in", side_effect=ValueError("already")):
            resp = hr_client.post("/hr/attendance/clock-in")
        assert resp.status_code == 302

    def test_clock_out_success(self, hr_client):
        with _hr_env():
            resp = hr_client.post("/hr/attendance/clock-out")
        assert resp.status_code == 302

    def test_clock_out_value_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.clock_out", side_effect=ValueError("no session")):
            resp = hr_client.post("/hr/attendance/clock-out")
        assert resp.status_code == 302

    def test_correct_attendance_success(self, hr_client):
        with _hr_env():
            with patch("routes.hr.LoggingCore.log_audit") as audit:
                resp = hr_client.post(
                    "/hr/attendance/2/correct",
                    data={"reason": "typo", "hours": "7"},
                )
        assert resp.status_code == 302
        audit.assert_called_once()

    def test_correct_attendance_value_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.correct_attendance", side_effect=ValueError("bad hours")):
            resp = hr_client.post("/hr/attendance/2/correct", data={"reason": "x"})
        assert resp.status_code == 302

    def test_correct_attendance_not_found(self, hr_client):
        with _hr_env(), patch("routes.hr.tenant_get_or_404", side_effect=NotFound()):
            resp = hr_client.post("/hr/attendance/99/correct", data={})
        assert resp.status_code == 404


class TestHrLeavesExtra:
    def test_leaves_list_filters(self, hr_client):
        with _hr_env():
            resp = hr_client.get("/hr/leaves?state=draft&user_id=1")
        assert resp.status_code == 200

    def test_leaves_list_no_tenant(self, hr_client):
        with _hr_env(tid=None):
            resp = hr_client.get("/hr/leaves")
        assert resp.status_code == 200

    def test_request_leave_get(self, hr_client):
        with _hr_env():
            resp = hr_client.get("/hr/leaves/request")
        assert resp.status_code == 200

    def test_request_leave_post_success(self, hr_client):
        with _hr_env():
            resp = hr_client.post(
                "/hr/leaves/request",
                data={"leave_type_id": "1", "date_from": "2026-07-01", "date_to": "2026-07-05"},
            )
        assert resp.status_code == 302

    def test_request_leave_post_error_rerenders(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.request_leave", side_effect=ValueError("overlap")):
            resp = hr_client.post("/hr/leaves/request", data={})
        assert resp.status_code == 200

    def test_approve_leave_success(self, hr_client):
        with _hr_env():
            resp = hr_client.post("/hr/leaves/3/approve")
        assert resp.status_code == 302

    def test_approve_leave_value_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.approve_leave", side_effect=ValueError("not draft")):
            resp = hr_client.post("/hr/leaves/3/approve")
        assert resp.status_code == 302

    def test_approve_leave_not_found(self, hr_client):
        with _hr_env(), patch("routes.hr.tenant_get_or_404", side_effect=NotFound()):
            resp = hr_client.post("/hr/leaves/99/approve")
        assert resp.status_code == 404

    def test_refuse_leave_success(self, hr_client):
        with _hr_env():
            resp = hr_client.post("/hr/leaves/3/refuse", data={"rejected_reason": "busy"})
        assert resp.status_code == 302

    def test_refuse_leave_value_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.refuse_leave", side_effect=ValueError("gone")):
            resp = hr_client.post("/hr/leaves/3/refuse", data={})
        assert resp.status_code == 302

    def test_refuse_leave_not_found(self, hr_client):
        with _hr_env(), patch("routes.hr.tenant_get_or_404", side_effect=NotFound()):
            resp = hr_client.post("/hr/leaves/99/refuse", data={})
        assert resp.status_code == 404


class TestHrDepartmentsExtra:
    def test_departments_list(self, hr_client):
        with _hr_env():
            resp = hr_client.get("/hr/departments")
        assert resp.status_code == 200

    def test_create_department_success(self, hr_client):
        with _hr_env():
            resp = hr_client.post("/hr/departments/create", data={"name": "Sales"})
        assert resp.status_code == 302

    def test_create_department_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.create_department", side_effect=ValueError("dup")):
            resp = hr_client.post("/hr/departments/create", data={})
        assert resp.status_code == 302

    def test_edit_department_success(self, hr_client):
        with _hr_env():
            with patch("routes.hr.HRService.update_department", return_value=_obj()) as update:
                resp = hr_client.post("/hr/departments/4/edit", data={"name": "Ops"})
        assert resp.status_code == 302
        update.assert_called_once()

    def test_edit_department_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.update_department", side_effect=KeyError("name")):
            resp = hr_client.post("/hr/departments/4/edit", data={})
        assert resp.status_code == 302

    def test_edit_department_not_found(self, hr_client):
        with _hr_env(), patch("routes.hr.tenant_get_or_404", side_effect=NotFound()):
            resp = hr_client.post("/hr/departments/99/edit", data={})
        assert resp.status_code == 404

    def test_toggle_department_success(self, hr_client):
        with _hr_env():
            with patch("routes.hr.HRService.set_department_active", return_value=_obj()) as toggle:
                resp = hr_client.post("/hr/departments/4/toggle", data={"is_active": "0"})
        assert resp.status_code == 302
        toggle.assert_called_once_with(4, False, toggle.call_args.args[2])

    def test_toggle_department_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.set_department_active", side_effect=ValueError("missing")):
            resp = hr_client.post("/hr/departments/4/toggle", data={})
        assert resp.status_code == 302

    def test_toggle_department_not_found(self, hr_client):
        with _hr_env(), patch("routes.hr.tenant_get_or_404", side_effect=NotFound()):
            resp = hr_client.post("/hr/departments/99/toggle", data={})
        assert resp.status_code == 404


class TestHrContractsExtra:
    def test_create_contract_success(self, hr_client):
        with _hr_env():
            resp = hr_client.post("/hr/contracts/create", data={"user_id": "1", "date_start": "2026-06-01"})
        assert resp.status_code == 302

    def test_create_contract_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.create_contract", side_effect=KeyError("user_id")):
            resp = hr_client.post("/hr/contracts/create", data={})
        assert resp.status_code == 302

    def test_transition_contract_success(self, hr_client):
        with _hr_env():
            with patch("routes.hr.HRService.transition_contract", return_value=_obj(state="active")) as transition:
                resp = hr_client.post("/hr/contracts/8/transition", data={"state": "active"})
        assert resp.status_code == 302
        transition.assert_called_once()

    def test_transition_contract_value_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.transition_contract", side_effect=ValueError("bad transition")):
            resp = hr_client.post("/hr/contracts/8/transition", data={"state": "bogus"})
        assert resp.status_code == 302

    def test_transition_contract_not_found(self, hr_client):
        with _hr_env(), patch("routes.hr.tenant_get_or_404", side_effect=NotFound()):
            resp = hr_client.post("/hr/contracts/99/transition", data={"state": "active"})
        assert resp.status_code == 404


class TestHrLeaveLedgerExtra:
    def test_leave_ledger_all_users_accumulates_balances(self, hr_client):
        users = [_obj(id=1), _obj(id=2)]
        with _hr_env(users=users):
            with patch(
                "routes.hr.LeaveBalanceService.list_balances",
                side_effect=lambda user_id, year, tid: [_mock_balance(id=user_id)],
            ) as balances:
                resp = hr_client.get("/hr/leave-ledger?year=2026")
        assert resp.status_code == 200
        assert balances.call_count == 2

    def test_leave_ledger_single_user(self, hr_client):
        with _hr_env():
            resp = hr_client.get("/hr/leave-ledger?user_id=5&year=2025")
        assert resp.status_code == 200

    def test_leave_ledger_no_tenant(self, hr_client):
        with _hr_env(tid=None):
            resp = hr_client.get("/hr/leave-ledger")
        assert resp.status_code == 200

    def test_accrue_leave_success(self, hr_client):
        with _hr_env():
            with patch("routes.hr.LeaveBalanceService.accrue_leave", return_value=_mock_balance()) as accrue:
                resp = hr_client.post(
                    "/hr/leave-ledger/accrue?year=2025",
                    data={"user_id": "10", "leave_type_id": "2", "entitled_days": "3"},
                )
        assert resp.status_code == 302
        accrue.assert_called_once()
        assert accrue.call_args.args[:3] == (10, 2, 2025)

    def test_accrue_leave_value_error(self, hr_client):
        with _hr_env(), patch("routes.hr.LeaveBalanceService.accrue_leave", side_effect=ValueError("bad days")):
            resp = hr_client.post(
                "/hr/leave-ledger/accrue",
                data={"user_id": "7", "leave_type_id": "1", "days": "abc"},
            )
        assert resp.status_code == 302

    def test_accrue_leave_missing_user_id(self, hr_client):
        with _hr_env():
            resp = hr_client.post("/hr/leave-ledger/accrue", data={"leave_type_id": "1"})
        assert resp.status_code == 302

    def test_carry_forward_success(self, hr_client):
        with _hr_env():
            with patch("routes.hr.LeaveBalanceService.carry_forward_leave", return_value=_mock_balance()) as carry:
                resp = hr_client.post(
                    "/hr/leave-ledger/carry-forward",
                    data={"user_id": "5", "leave_type_id": "2", "from_year": "2024"},
                )
        assert resp.status_code == 302
        carry.assert_called_once_with(5, 2, 2024, 1)

    def test_carry_forward_value_error(self, hr_client):
        with _hr_env(), patch("routes.hr.LeaveBalanceService.carry_forward_leave", side_effect=ValueError("none")):
            resp = hr_client.post(
                "/hr/leave-ledger/carry-forward",
                data={"user_id": "5", "leave_type_id": "2", "from_year": "2024"},
            )
        assert resp.status_code == 302

    def test_carry_forward_missing_fields(self, hr_client):
        with _hr_env():
            resp = hr_client.post("/hr/leave-ledger/carry-forward", data={"user_id": "5"})
        assert resp.status_code == 302

    def test_carry_forward_no_balance(self, hr_client):
        with _hr_env(tid=None), patch("routes.hr.LeaveBalanceService.carry_forward_leave", return_value=None):
            resp = hr_client.post(
                "/hr/leave-ledger/carry-forward",
                data={"user_id": "5", "leave_type_id": "1", "from_year": "2024"},
            )
        assert resp.status_code == 302


class TestHrOvertimeExtra:
    def test_overtime_list_without_filter(self, hr_client):
        with _hr_env():
            resp = hr_client.get("/hr/overtime")
        assert resp.status_code == 200

    def test_overtime_list_with_min_hours_filter(self, hr_client):
        entries = [_mock_overtime(id=1, hours=2), _mock_overtime(id=2, hours=6)]
        with _hr_env(entries=entries):
            resp = hr_client.get("/hr/overtime?min_hours=4")
        assert resp.status_code == 200

    def test_create_overtime_success(self, hr_client):
        with _hr_env():
            resp = hr_client.post(
                "/hr/overtime/create",
                data={
                    "user_id": "10",
                    "overtime_date": "2026-06-26",
                    "hours": "3.5",
                    "rate_multiplier": "1.5",
                    "overtime_type": "weekend",
                    "notes": "urgent",
                },
            )
        assert resp.status_code == 302

    def test_create_overtime_defaults(self, hr_client):
        with _hr_env():
            resp = hr_client.post(
                "/hr/overtime/create",
                data={"user_id": "10", "overtime_date": "2026-06-26", "hours": "2"},
            )
        assert resp.status_code == 302

    def test_create_overtime_value_error(self, hr_client):
        with _hr_env(), patch("routes.hr.OvertimeService.create_entry", side_effect=ValueError("hours required")):
            resp = hr_client.post("/hr/overtime/create", data={})
        assert resp.status_code == 302

    def test_create_overtime_key_error(self, hr_client):
        with _hr_env(), patch("routes.hr.OvertimeService.create_entry", side_effect=KeyError("user_id")):
            resp = hr_client.post("/hr/overtime/create", data={})
        assert resp.status_code == 302

    def test_approve_overtime_success(self, hr_client):
        entry = _mock_overtime()
        with _hr_env():
            with (
                patch("routes.hr.tenant_get_or_404", return_value=entry),
                patch("routes.hr.OvertimeService.approve_entry", return_value=entry) as approve,
            ):
                resp = hr_client.post("/hr/overtime/10/approve")
        assert resp.status_code == 302
        approve.assert_called_once()

    def test_approve_overtime_value_error(self, hr_client):
        entry = _mock_overtime()
        with _hr_env():
            with (
                patch("routes.hr.tenant_get_or_404", return_value=entry),
                patch(
                    "routes.hr.OvertimeService.approve_entry",
                    side_effect=ValueError("already approved"),
                ),
            ):
                resp = hr_client.post("/hr/overtime/10/approve")
        assert resp.status_code == 302

    def test_approve_overtime_not_found(self, hr_client):
        with _hr_env(), patch("routes.hr.tenant_get_or_404", side_effect=NotFound()):
            resp = hr_client.post("/hr/overtime/99/approve")
        assert resp.status_code == 404

    def test_reject_overtime_success(self, hr_client):
        entry = _mock_overtime()
        with _hr_env():
            with (
                patch("routes.hr.tenant_get_or_404", return_value=entry),
                patch("routes.hr.OvertimeService.reject_entry", return_value=entry) as reject,
            ):
                resp = hr_client.post("/hr/overtime/10/reject", data={"reason": "not needed"})
        assert resp.status_code == 302
        reject.assert_called_once()

    def test_reject_overtime_value_error(self, hr_client):
        entry = _mock_overtime()
        with _hr_env():
            with (
                patch("routes.hr.tenant_get_or_404", return_value=entry),
                patch(
                    "routes.hr.OvertimeService.reject_entry",
                    side_effect=ValueError("already"),
                ),
            ):
                resp = hr_client.post("/hr/overtime/10/reject", data={})
        assert resp.status_code == 302

    def test_reject_overtime_not_found(self, hr_client):
        with _hr_env(), patch("routes.hr.tenant_get_or_404", side_effect=NotFound()):
            resp = hr_client.post("/hr/overtime/99/reject", data={})
        assert resp.status_code == 404


class TestHrLeaveTypesExtra:
    def test_create_leave_type_success(self, hr_client):
        with _hr_env():
            with patch("routes.hr.HRService.create_leave_type", return_value=_obj()) as create:
                resp = hr_client.post("/hr/leave-types/create", data={"name": "Annual"})
        assert resp.status_code == 302
        create.assert_called_once()

    def test_create_leave_type_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.create_leave_type", side_effect=KeyError("name")):
            resp = hr_client.post("/hr/leave-types/create", data={})
        assert resp.status_code == 302

    def test_toggle_leave_type_success(self, hr_client):
        with _hr_env():
            with patch("routes.hr.HRService.set_leave_type_active", return_value=_obj()) as toggle:
                resp = hr_client.post("/hr/leave-types/6/toggle", data={"is_active": "false"})
        assert resp.status_code == 302
        toggle.assert_called_once_with(6, False, toggle.call_args.args[2])

    def test_toggle_leave_type_error(self, hr_client):
        with _hr_env(), patch("routes.hr.HRService.set_leave_type_active", side_effect=ValueError("missing")):
            resp = hr_client.post("/hr/leave-types/6/toggle", data={})
        assert resp.status_code == 302

    def test_toggle_leave_type_not_found(self, hr_client):
        with _hr_env(), patch("routes.hr.tenant_get_or_404", side_effect=NotFound()):
            resp = hr_client.post("/hr/leave-types/99/toggle", data={})
        assert resp.status_code == 404
