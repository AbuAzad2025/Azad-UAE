"""Focused coverage tests for routes/payroll.py.

Exercises every route branch of the payroll blueprint: employee add/edit,
scope denials, advances, payroll process/remit/branch-batch paths, slip and
statement, termination/reactivation, and the real ``_payroll_preview_rows``
computation (including its advance/statutory branches).

All DB/auth boundaries are mocked at the route boundary, in the same style as
``tests/unit/routes/test_payroll_routes.py`` and its coverage companions.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from werkzeug.exceptions import NotFound

from tests.unit.routes.conftest import _chain_query, unauthenticated_client


def _employee(**kwargs):
    emp = MagicMock()
    emp.id = kwargs.get("id", 1)
    emp.tenant_id = kwargs.get("tenant_id", 1)
    emp.branch_id = kwargs.get("branch_id", 2)
    emp.name = kwargs.get("name", "Ali")
    emp.name_ar = kwargs.get("name_ar")
    emp.is_active = kwargs.get("is_active", True)
    emp.phone = kwargs.get("phone")
    emp.employment_type = kwargs.get("employment_type", "salary")
    emp.basic_salary = kwargs.get("basic_salary", Decimal("5000"))
    emp.allowances = kwargs.get("allowances", Decimal("0"))
    emp.is_national = kwargs.get("is_national", False)
    emp.joined_date = kwargs.get("joined_date")
    emp.gosi_registration_date = kwargs.get("gosi_registration_date")
    return emp


def _branch(**kwargs):
    br = MagicMock()
    br.id = kwargs.get("id", 2)
    br.tenant_id = kwargs.get("tenant_id", 1)
    br.is_active = True
    br.code = "BR01"
    br.name = "Main"
    return br


def _transaction(**kwargs):
    txn = MagicMock()
    txn.id = kwargs.get("id", 10)
    txn.tenant_id = kwargs.get("tenant_id", 1)
    txn.branch_id = kwargs.get("branch_id", 2)
    txn.employee_id = kwargs.get("employee_id", 1)
    txn.net_salary = Decimal("5000")
    txn.month = kwargs.get("month", 6)
    txn.year = kwargs.get("year", 2026)
    txn.payment_date = kwargs.get("payment_date", datetime(2026, 6, 1))
    txn.income_tax_amount = kwargs.get("income_tax_amount", Decimal("0"))
    return txn


def _advance(**kwargs):
    adv = MagicMock()
    adv.date = kwargs.get("date", datetime(2026, 5, 1))
    adv.amount = kwargs.get("amount", Decimal("200"))
    adv.description = kwargs.get("description", "loan")
    adv.deducted_amount = kwargs.get("deducted_amount", Decimal("0"))
    adv.remaining_amount = kwargs.get("remaining_amount", Decimal("200"))
    adv.total_amount = kwargs.get("total_amount", Decimal("200"))
    adv.status = kwargs.get("status", "approved")
    adv.is_deducted = kwargs.get("is_deducted", False)
    adv.fully_deducted_at = kwargs.get("fully_deducted_at")
    return adv


def _tenant(**kwargs):
    tenant = MagicMock()
    tenant.id = kwargs.get("id", 1)
    tenant.enable_il_pension = kwargs.get("enable_il_pension")
    return tenant


_AMOUNTS = {
    "gross": Decimal("5000"),
    "withholding_total": Decimal("500"),
    "advances_deducted": Decimal("0"),
    "net_salary": Decimal("4500"),
    "unpayable": False,
}


@contextmanager
def _payroll_env(**kwargs):
    """Patch every service/DB boundary used by routes/payroll.py."""
    employee = kwargs.get("employee", _employee())
    branch = kwargs.get("branch", _branch())
    txn = kwargs.get("transaction", _transaction())
    advances = kwargs.get("advances", [_advance()])
    tid = kwargs.get("tid", 1)
    scope = kwargs.get("branch_scope")
    national_default = kwargs.get("national_default", False)

    def _session_get(model, pk):
        name = getattr(model, "__name__", str(model))
        if name == "Employee":
            return employee if int(pk) == int(employee.id) else None
        if name == "Branch":
            return branch if int(pk) == int(branch.id) else None
        if name == "Tenant":
            return kwargs.get("tenant", _tenant())
        return None

    emp_q = _chain_query(all=kwargs.get("employees", [employee]))
    branch_q = _chain_query(all=kwargs.get("branch_options", [branch]))
    txn_q = _chain_query(first=txn, all=kwargs.get("transactions", [txn]))
    adv_q = _chain_query(all=advances)

    termination = kwargs.get(
        "termination_result",
        {
            "termination_date": "2026-06-30",
            "eosb_status": "settled",
            "eosb_reason": "",
            "advances_cleared": True,
        },
    )
    reactivation = kwargs.get("reactivation_result", {"tenant_id": tid})

    with ExitStack() as stack:
        stack.enter_context(patch("routes.payroll.render_template", return_value="ok"))
        stack.enter_context(patch("routes.payroll.get_active_tenant_id", return_value=tid))
        stack.enter_context(patch("routes.payroll.branch_scope_id", return_value=scope))
        stack.enter_context(patch("routes.payroll.should_show_all_branch_columns", return_value=False))
        stack.enter_context(patch("routes.payroll.db.session.get", side_effect=_session_get))
        stack.enter_context(patch("models.Employee.query", emp_q))
        stack.enter_context(patch("models.Branch.query", branch_q))
        stack.enter_context(patch("models.PayrollTransaction.query", txn_q))
        stack.enter_context(patch("models.SalaryAdvance.query", adv_q))
        stack.enter_context(patch("routes.payroll.PayrollService.list_employees", return_value=[employee]))
        stack.enter_context(patch("routes.payroll.PayrollService.list_branch_options", return_value=[branch]))
        stack.enter_context(patch("routes.payroll.PayrollService.create_employee", return_value=employee))
        stack.enter_context(patch("routes.payroll.PayrollService.create_advance"))
        stack.enter_context(
            patch("routes.payroll.PayrollService.advance_page_data", return_value=([employee], advances))
        )
        stack.enter_context(
            patch(
                "routes.payroll.PayrollService.process_page_data",
                return_value=([employee], [branch], [txn]),
            )
        )
        stack.enter_context(patch("routes.payroll.PayrollService.process_payroll", return_value=txn))
        stack.enter_context(patch("routes.payroll.PayrollService.generate_branch_payroll", return_value=(3, 1)))
        stack.enter_context(
            patch(
                "routes.payroll.PayrollService.remit_payroll_liabilities",
                return_value={"skipped": False, "period": "2026-06"},
            )
        )
        stack.enter_context(
            patch(
                "routes.payroll.PayrollService.employee_statement_records",
                return_value=(advances, [txn]),
            )
        )
        stack.enter_context(patch("routes.payroll.PayrollService.get_transaction_or_404", return_value=txn))
        stack.enter_context(patch("routes.payroll.PayrollService.get_employee_or_404", return_value=employee))
        stack.enter_context(patch("routes.payroll.PayrollService.process_termination", return_value=termination))
        stack.enter_context(patch("routes.payroll.PayrollService.reactivate_employee", return_value=reactivation))
        stack.enter_context(patch("routes.payroll._payroll_preview_rows", return_value=kwargs.get("preview", [])))
        stack.enter_context(patch("routes.payroll.LoggingCore.log_audit"))
        stack.enter_context(patch("utils.tax_settings.vat_country", return_value="AE"))
        stack.enter_context(
            patch(
                "utils.country_tax.national_flag_default_for_country",
                return_value=national_default,
            )
        )
        stack.enter_context(patch("extensions.limiter.limit", return_value=lambda f: f))
        yield


@contextmanager
def _preview_env(**kwargs):
    """Dependencies for calling the real ``_payroll_preview_rows`` directly."""

    def _session_get(model, _pk):
        if getattr(model, "__name__", str(model)) == "Tenant":
            return kwargs.get("tenant", _tenant())
        return None

    with ExitStack() as stack:
        stack.enter_context(patch("routes.payroll.db.session.get", side_effect=_session_get))
        stack.enter_context(
            patch(
                "routes.payroll.PayrollService.employee_statement_records",
                side_effect=lambda emp_id, tenant_id: (
                    kwargs.get("advances", []),
                    kwargs.get("payments", []),
                ),
            )
        )
        stack.enter_context(patch("utils.tax_settings.vat_country", return_value=kwargs.get("country", "AE")))
        stack.enter_context(
            patch(
                "utils.country_tax.pension_enabled_by_default",
                return_value=kwargs.get("pension_default", False),
            )
        )
        compute = stack.enter_context(patch("utils.country_tax.compute_payroll_amounts", return_value=dict(_AMOUNTS)))
        yield compute


@pytest.fixture
def payroll_client(app_factory, bypass_permission_auth):
    from routes.payroll import payroll_bp

    app = app_factory(payroll_bp)
    return app.test_client()


class TestPayrollAuthExtra:
    def test_employees_requires_login(self, payroll_client):
        with _payroll_env(), unauthenticated_client(payroll_client):
            resp = payroll_client.get("/payroll/employees")
        assert resp.status_code == 401

    def test_employees_denied_without_permission(self, payroll_client, bypass_permission_auth):
        bypass_permission_auth.has_permission.return_value = False
        bypass_permission_auth.is_super_admin.return_value = False
        with (
            _payroll_env(),
            patch("utils.decorators.is_global_owner_user", return_value=False),
        ):
            resp = payroll_client.get("/payroll/employees")
        assert resp.status_code == 403


class TestPayrollEmployeesExtra:
    def test_employees_list(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.get("/payroll/employees")
        assert resp.status_code == 200

    def test_employees_list_branch_scope(self, payroll_client):
        with _payroll_env(branch_scope=2):
            resp = payroll_client.get("/payroll/employees")
        assert resp.status_code == 200


class TestPayrollAddEmployeeExtra:
    def test_add_get(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.get("/payroll/employees/add")
        assert resp.status_code == 200

    def test_add_get_with_edit_id(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.get("/payroll/employees/add?edit=1")
        assert resp.status_code == 200

    def test_add_get_edit_wrong_tenant_flashes_and_redirects(self, payroll_client):
        employee = _employee(tenant_id=99)
        with _payroll_env(employee=employee):
            resp = payroll_client.get("/payroll/employees/add?edit=1")
        assert resp.status_code == 302

    def test_add_post_create_success(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post(
                "/payroll/employees/add",
                data={"name": "Sara", "branch_id": "2", "basic_salary": "4000"},
            )
        assert resp.status_code == 302

    def test_add_post_missing_name(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post("/payroll/employees/add", data={"branch_id": "2"})
        assert resp.status_code == 200

    def test_add_post_branch_mismatch(self, payroll_client):
        with _payroll_env(branch_scope=2, branch=_branch(id=9)):
            resp = payroll_client.post("/payroll/employees/add", data={"name": "Sara", "branch_id": "9"})
        assert resp.status_code == 200

    def test_add_post_branch_wrong_tenant(self, payroll_client):
        with _payroll_env(branch=_branch(tenant_id=99)):
            resp = payroll_client.post("/payroll/employees/add", data={"name": "Sara", "branch_id": "2"})
        assert resp.status_code == 200

    def test_add_post_branch_not_found(self, payroll_client):
        with _payroll_env(branch=_branch(id=99)):
            resp = payroll_client.post("/payroll/employees/add", data={"name": "Sara", "branch_id": "2"})
        assert resp.status_code == 200

    def test_add_post_scoped_user_without_branch(self, payroll_client):
        with _payroll_env(branch_scope=2):
            resp = payroll_client.post("/payroll/employees/add", data={"name": "Sara"})
        assert resp.status_code == 200

    def test_add_post_service_error(self, payroll_client):
        with _payroll_env(), patch("routes.payroll.PayrollService.create_employee", side_effect=ValueError("bad")):
            resp = payroll_client.post("/payroll/employees/add", data={"name": "Sara"})
        assert resp.status_code == 200

    def test_add_post_national_default_carried_when_checkbox_absent(self, payroll_client):
        with _payroll_env(national_default=True):
            with patch("routes.payroll.PayrollService.create_employee") as create:
                resp = payroll_client.post(
                    "/payroll/employees/add",
                    data={"name": "Sara", "branch_id": "2"},
                )
        assert resp.status_code == 302
        submitted = create.call_args.args[0]
        assert submitted.get("is_national") == "1"

    def test_add_post_edit_existing_employee(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post(
                "/payroll/employees/add",
                data={
                    "employee_id": "1",
                    "name": "Ali Updated",
                    "name_ar": "علي",
                    "phone": "+971500000000",
                    "employment_type": "wage",
                    "branch_id": "2",
                    "basic_salary": "6000",
                    "is_national": "on",
                    "joined_date": "2025-01-15",
                },
            )
        assert resp.status_code == 302

    def test_add_post_edit_without_branch_change(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post(
                "/payroll/employees/add?edit=1",
                data={"employee_id": "1", "name": "Ali", "basic_salary": "5000"},
            )
        assert resp.status_code == 302

    def test_add_post_edit_wrong_scope(self, payroll_client):
        employee = _employee(branch_id=9)
        with _payroll_env(employee=employee, branch_scope=2):
            resp = payroll_client.post("/payroll/employees/add", data={"employee_id": "1", "name": "Ali"})
        assert resp.status_code == 302


class TestPayrollAdvancesExtra:
    def test_advances_get(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.get("/payroll/advances")
        assert resp.status_code == 200

    def test_advances_post_success(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post(
                "/payroll/advances", data={"employee_id": "1", "amount": "100", "description": "x"}
            )
        assert resp.status_code == 200

    def test_advances_post_missing_employee_id(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post("/payroll/advances", data={"amount": "100"})
        assert resp.status_code == 200

    def test_advances_post_missing_amount(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post("/payroll/advances", data={"employee_id": "1"})
        assert resp.status_code == 200

    def test_advances_post_employee_not_found(self, payroll_client):
        with _payroll_env(employee=_employee(id=99)):
            resp = payroll_client.post("/payroll/advances", data={"employee_id": "1", "amount": "50"})
        assert resp.status_code == 200

    def test_advances_post_wrong_tenant(self, payroll_client):
        with _payroll_env(employee=_employee(tenant_id=99)):
            resp = payroll_client.post("/payroll/advances", data={"employee_id": "1", "amount": "50"})
        assert resp.status_code == 200

    def test_advances_post_wrong_branch(self, payroll_client):
        with _payroll_env(employee=_employee(branch_id=9), branch_scope=2):
            resp = payroll_client.post("/payroll/advances", data={"employee_id": "1", "amount": "50"})
        assert resp.status_code == 200

    def test_advances_post_value_error(self, payroll_client):
        with _payroll_env(), patch("routes.payroll.PayrollService.create_advance", side_effect=ValueError("bad")):
            resp = payroll_client.post("/payroll/advances", data={"employee_id": "1", "amount": "50"})
        assert resp.status_code == 200

    def test_advances_post_generic_exception(self, payroll_client):
        with _payroll_env(), patch("routes.payroll.PayrollService.create_advance", side_effect=RuntimeError("backend")):
            resp = payroll_client.post("/payroll/advances", data={"employee_id": "1", "amount": "50"})
        assert resp.status_code == 200


class TestPayrollProcessExtra:
    def test_process_get(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.get("/payroll/process")
        assert resp.status_code == 200

    def test_process_get_with_preview_month_year(self, payroll_client):
        with _payroll_env(preview=[{"net": Decimal("4500")}]):
            resp = payroll_client.get("/payroll/process?month=3&year=2025")
        assert resp.status_code == 200

    def test_remit_success(self, payroll_client):
        with _payroll_env():
            with patch(
                "routes.payroll.PayrollService.remit_payroll_liabilities",
                return_value={"skipped": False, "period": "2026-06"},
            ) as remit:
                resp = payroll_client.post(
                    "/payroll/process",
                    data={"remit_liabilities": "1", "confirm_remit": "1", "month": "6", "year": "2026"},
                )
        assert resp.status_code == 200
        remit.assert_called_once()

    def test_remit_skipped(self, payroll_client):
        with _payroll_env():
            with patch(
                "routes.payroll.PayrollService.remit_payroll_liabilities",
                return_value={"skipped": True, "period": "2026-06"},
            ):
                resp = payroll_client.post("/payroll/process", data={"remit_liabilities": "1", "confirm_remit": "1"})
        assert resp.status_code == 200

    def test_remit_requires_confirmation(self, payroll_client):
        with _payroll_env():
            with patch("routes.payroll.PayrollService.remit_payroll_liabilities") as remit:
                resp = payroll_client.post(
                    "/payroll/process", data={"remit_liabilities": "1", "month": "6", "year": "2026"}
                )
        assert resp.status_code == 200
        remit.assert_not_called()

    def test_remit_value_error(self, payroll_client):
        with _payroll_env():
            with patch(
                "routes.payroll.PayrollService.remit_payroll_liabilities",
                side_effect=ValueError("bad period"),
            ):
                resp = payroll_client.post("/payroll/process", data={"remit_liabilities": "1", "confirm_remit": "1"})
        assert resp.status_code == 200

    def test_remit_generic_exception(self, payroll_client):
        with _payroll_env():
            with patch(
                "routes.payroll.PayrollService.remit_payroll_liabilities",
                side_effect=RuntimeError("backend"),
            ):
                resp = payroll_client.post("/payroll/process", data={"remit_liabilities": "1", "confirm_remit": "1"})
        assert resp.status_code == 200

    def test_process_requires_confirmation(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post("/payroll/process", data={"employee_id": "1", "month": "6", "year": "2026"})
        assert resp.status_code == 200

    def test_generate_branch_success(self, payroll_client):
        with _payroll_env():
            with patch("routes.payroll.PayrollService.generate_branch_payroll", return_value=(3, 1)) as generate:
                resp = payroll_client.post(
                    "/payroll/process",
                    data={
                        "confirm_payroll": "1",
                        "generate_branch": "1",
                        "branch_id": "2",
                        "month": "6",
                        "year": "2026",
                    },
                )
        assert resp.status_code == 200
        generate.assert_called_once()

    def test_generate_branch_missing_branch_id(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post("/payroll/process", data={"confirm_payroll": "1", "generate_branch": "1"})
        assert resp.status_code == 200

    def test_generate_branch_wrong_tenant(self, payroll_client):
        with _payroll_env(branch=_branch(tenant_id=99)):
            resp = payroll_client.post(
                "/payroll/process",
                data={
                    "confirm_payroll": "1",
                    "generate_branch": "1",
                    "branch_id": "2",
                    "month": "6",
                    "year": "2026",
                },
            )
        assert resp.status_code == 200

    def test_generate_branch_wrong_scope(self, payroll_client):
        with _payroll_env(branch=_branch(id=9), branch_scope=2):
            resp = payroll_client.post(
                "/payroll/process",
                data={
                    "confirm_payroll": "1",
                    "generate_branch": "1",
                    "branch_id": "9",
                    "month": "6",
                    "year": "2026",
                },
            )
        assert resp.status_code == 200

    def test_generate_branch_missing_month_or_year(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post(
                "/payroll/process",
                data={"confirm_payroll": "1", "generate_branch": "1", "branch_id": "2"},
            )
        assert resp.status_code == 200

    def test_generate_branch_value_error(self, payroll_client):
        with (
            _payroll_env(),
            patch("routes.payroll.PayrollService.generate_branch_payroll", side_effect=ValueError("dup")),
        ):
            resp = payroll_client.post(
                "/payroll/process",
                data={
                    "confirm_payroll": "1",
                    "generate_branch": "1",
                    "branch_id": "2",
                    "month": "6",
                    "year": "2026",
                },
            )
        assert resp.status_code == 200

    def test_generate_branch_generic_exception(self, payroll_client):
        with (
            _payroll_env(),
            patch("routes.payroll.PayrollService.generate_branch_payroll", side_effect=RuntimeError("backend")),
        ):
            resp = payroll_client.post(
                "/payroll/process",
                data={
                    "confirm_payroll": "1",
                    "generate_branch": "1",
                    "branch_id": "2",
                    "month": "6",
                    "year": "2026",
                },
            )
        assert resp.status_code == 200

    def test_process_single_success(self, payroll_client):
        with _payroll_env():
            with patch("routes.payroll.PayrollService.process_payroll") as process:
                resp = payroll_client.post(
                    "/payroll/process",
                    data={
                        "confirm_payroll": "1",
                        "employee_id": "1",
                        "month": "6",
                        "year": "2026",
                        "days_worked": "22",
                        "allowances": "100",
                        "deductions": "50",
                        "housing_allowance": "500",
                    },
                )
        assert resp.status_code == 200
        process.assert_called_once()

    def test_process_single_missing_employee_id(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post("/payroll/process", data={"confirm_payroll": "1", "month": "6", "year": "2026"})
        assert resp.status_code == 200

    def test_process_single_employee_not_found(self, payroll_client):
        with _payroll_env(employee=_employee(id=99)):
            resp = payroll_client.post(
                "/payroll/process",
                data={"confirm_payroll": "1", "employee_id": "1", "month": "6", "year": "2026"},
            )
        assert resp.status_code == 200

    def test_process_single_wrong_tenant(self, payroll_client):
        with _payroll_env(employee=_employee(tenant_id=99)):
            resp = payroll_client.post(
                "/payroll/process",
                data={"confirm_payroll": "1", "employee_id": "1", "month": "6", "year": "2026"},
            )
        assert resp.status_code == 200

    def test_process_single_value_error(self, payroll_client):
        with _payroll_env(), patch("routes.payroll.PayrollService.process_payroll", side_effect=ValueError("dup")):
            resp = payroll_client.post(
                "/payroll/process",
                data={"confirm_payroll": "1", "employee_id": "1", "month": "6", "year": "2026"},
            )
        assert resp.status_code == 200

    def test_process_single_generic_exception(self, payroll_client):
        with (
            _payroll_env(),
            patch("routes.payroll.PayrollService.process_payroll", side_effect=RuntimeError("backend")),
        ):
            resp = payroll_client.post(
                "/payroll/process",
                data={"confirm_payroll": "1", "employee_id": "1", "month": "6", "year": "2026"},
            )
        assert resp.status_code == 200


class TestPayrollSlipAndStatementExtra:
    def test_salary_slip(self, payroll_client):
        with _payroll_env():
            with (
                patch("services.print_service.PrintService._get_tenant_context", return_value={}),
                patch("services.print_service.PrintService._user_context", return_value={}),
            ):
                resp = payroll_client.get("/payroll/slip/10")
        assert resp.status_code == 200

    def test_salary_slip_branch_forbidden(self, payroll_client):
        with _payroll_env(transaction=_transaction(branch_id=9), branch_scope=2):
            resp = payroll_client.get("/payroll/slip/10")
        assert resp.status_code == 403

    def test_salary_slip_not_found(self, payroll_client):
        with _payroll_env(), patch("routes.payroll.PayrollService.get_transaction_or_404", side_effect=NotFound()):
            resp = payroll_client.get("/payroll/slip/999")
        assert resp.status_code == 404

    def test_statement_with_advance_repayment(self, payroll_client):
        repaid = _advance(
            date=date(2026, 5, 1),
            deducted_amount=Decimal("75"),
            fully_deducted_at=datetime(2026, 6, 15),
        )
        pending = _advance(date=date(2026, 5, 2))
        payment = _transaction(payment_date=date(2026, 6, 1))
        with _payroll_env(advances=[repaid, pending], transaction=payment):
            resp = payroll_client.get("/payroll/statement/1")
        assert resp.status_code == 200

    def test_statement_branch_forbidden(self, payroll_client):
        with _payroll_env(employee=_employee(branch_id=9), branch_scope=2):
            resp = payroll_client.get("/payroll/statement/1")
        assert resp.status_code == 403

    def test_statement_not_found(self, payroll_client):
        with _payroll_env(), patch("routes.payroll.PayrollService.get_employee_or_404", side_effect=NotFound()):
            resp = payroll_client.get("/payroll/statement/404")
        assert resp.status_code == 404


class TestPayrollTerminationExtra:
    def test_terminate_settled(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post(
                "/payroll/employees/1/terminate",
                data={"termination_date": "2026-06-30", "termination_reason": "resignation"},
            )
        assert resp.status_code == 302

    def test_terminate_pending_eosb(self, payroll_client):
        result = {
            "termination_date": "2026-06-30",
            "eosb_status": "pending",
            "eosb_reason": "service < 1 year",
            "advances_cleared": True,
        }
        with _payroll_env(termination_result=result):
            resp = payroll_client.post("/payroll/employees/1/terminate", data={})
        assert resp.status_code == 302

    def test_terminate_defaults_to_today(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post("/payroll/employees/1/terminate", data={})
        assert resp.status_code == 302

    def test_terminate_value_error(self, payroll_client):
        with (
            _payroll_env(),
            patch("routes.payroll.PayrollService.process_termination", side_effect=ValueError("already")),
        ):
            resp = payroll_client.post("/payroll/employees/1/terminate", data={})
        assert resp.status_code == 302

    def test_terminate_generic_exception(self, payroll_client):
        with (
            _payroll_env(),
            patch("routes.payroll.PayrollService.process_termination", side_effect=RuntimeError("backend")),
        ):
            resp = payroll_client.post("/payroll/employees/1/terminate", data={})
        assert resp.status_code == 302

    def test_terminate_wrong_scope(self, payroll_client):
        with _payroll_env(employee=_employee(branch_id=9), branch_scope=2):
            resp = payroll_client.post("/payroll/employees/1/terminate", data={})
        assert resp.status_code == 302


class TestPayrollReactivationExtra:
    def test_reactivate_success(self, payroll_client):
        with _payroll_env():
            resp = payroll_client.post("/payroll/employees/1/reactivate")
        assert resp.status_code == 302

    def test_reactivate_value_error(self, payroll_client):
        with (
            _payroll_env(),
            patch("routes.payroll.PayrollService.reactivate_employee", side_effect=ValueError("active")),
        ):
            resp = payroll_client.post("/payroll/employees/1/reactivate")
        assert resp.status_code == 302

    def test_reactivate_generic_exception(self, payroll_client):
        with (
            _payroll_env(),
            patch("routes.payroll.PayrollService.reactivate_employee", side_effect=RuntimeError("backend")),
        ):
            resp = payroll_client.post("/payroll/employees/1/reactivate")
        assert resp.status_code == 302

    def test_reactivate_wrong_scope(self, payroll_client):
        with _payroll_env(employee=_employee(branch_id=9), branch_scope=2):
            resp = payroll_client.post("/payroll/employees/1/reactivate")
        assert resp.status_code == 302


class TestPayrollPreviewRowsDirect:
    def test_preview_basic(self):
        from routes.payroll import _payroll_preview_rows

        emp = _employee()
        with _preview_env() as compute:
            rows = _payroll_preview_rows([emp], 1, 6, 2026)
        assert len(rows) == 1
        assert rows[0]["net"] == Decimal("4500")
        assert rows[0]["already_processed"] is False
        compute.assert_called_once()

    def test_preview_advances_and_prior_tax(self):
        from routes.payroll import _payroll_preview_rows

        emp = _employee()
        advances = [
            _advance(status="pending"),
            _advance(is_deducted=True),
            _advance(remaining_amount=Decimal("0"), total_amount=Decimal("200"), deducted_amount=Decimal("50")),
            _advance(remaining_amount=Decimal("80")),
        ]
        payments = [_transaction(month=3, year=2026, income_tax_amount=Decimal("120"))]
        with _preview_env(advances=advances, payments=payments) as compute:
            rows = _payroll_preview_rows([emp], 1, 6, 2026)
        assert rows[0]["advances"] == Decimal("0")
        kwargs = compute.call_args.kwargs
        assert kwargs["advance_deduction_total"] == Decimal("230")
        assert kwargs["prior_tax_withheld"] == Decimal("120")
        assert kwargs["tax_period_index"] == 2

    def test_preview_datetime_dates_and_explicit_housing(self):
        from routes.payroll import _payroll_preview_rows

        emp = _employee(
            joined_date=datetime(2024, 1, 1, 8, 30),
            gosi_registration_date=datetime(2024, 2, 1, 9, 0),
        )
        with _preview_env(tenant=_tenant(enable_il_pension=False)) as compute:
            rows = _payroll_preview_rows([emp], 1, 6, 2026, housing_allowance=Decimal("700"))
        assert rows[0]["gross"] == Decimal("5000")
        kwargs = compute.call_args.kwargs
        assert kwargs["pension_enabled"] is False
        assert kwargs["housing_allowance"] == Decimal("700")
        assert kwargs["joined_date"] == date(2024, 2, 1)

    def test_preview_already_processed_and_pension_default(self):
        from routes.payroll import _payroll_preview_rows

        emp = _employee()
        payments = [_transaction(month=6, year=2026)]
        with _preview_env(payments=payments, pension_default=True, tenant=_tenant()) as compute:
            rows = _payroll_preview_rows([emp], 1, 6, 2026)
        assert rows[0]["already_processed"] is True
        assert compute.call_args.kwargs["pension_enabled"] is True
