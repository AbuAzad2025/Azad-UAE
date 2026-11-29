"""Real coverage tests for services/payroll_service.py.

Targets actor-scope guards on employee creation, GOSI date normalization,
an explicit housing allowance, the whole statutory-liability remittance flow,
employee reactivation, and the unscoped sides of the list/page helpers.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from services.payroll_service import PayrollService

MOD = "services.payroll_service"


def _chain(*, all_result=None, first_result=None):
    q = MagicMock()
    q.filter.return_value = q
    q.filter_by.return_value = q
    q.order_by.return_value = q
    q.join.return_value = q
    q.limit.return_value = q
    q.all.return_value = all_result if all_result is not None else []
    q.first.return_value = first_result
    return q


class TestCreateEmployeeActorGuards:
    def _data(self):
        return {"name": "X", "branch_id": 2, "basic_salary": "100"}

    def test_tenant_mismatch_is_rejected(self, mocker):
        mocker.patch.object(PayrollService, "_branch_tenant_id", return_value=5)
        mocker.patch("utils.auth_helpers.is_global_owner_user", return_value=False)
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=9)

        with pytest.raises(ValueError, match="شركتك النشطة"):
            PayrollService.create_employee(self._data(), actor_user=MagicMock())

    def test_branch_scope_mismatch_is_rejected(self, mocker):
        mocker.patch.object(PayrollService, "_branch_tenant_id", return_value=5)
        mocker.patch("utils.auth_helpers.is_global_owner_user", return_value=False)
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=5)
        mocker.patch("utils.branching.branch_scope_id_for", return_value=3)

        with pytest.raises(ValueError, match="فرعك الحالي"):
            PayrollService.create_employee(self._data(), actor_user=MagicMock())

    def test_matching_scope_and_owner_actor_proceed(self, mocker):
        mocker.patch.object(PayrollService, "_branch_tenant_id", return_value=5)
        mocker.patch("utils.auth_helpers.is_global_owner_user", return_value=True)
        mocker.patch(f"{MOD}.db.session")

        employee = PayrollService.create_employee(self._data(), actor_user=MagicMock())

        assert employee.tenant_id == 5
        assert employee.branch_id == 2
        assert employee.is_national is False

    def test_matching_non_owner_scope_proceeds(self, mocker):
        mocker.patch.object(PayrollService, "_branch_tenant_id", return_value=5)
        mocker.patch("utils.auth_helpers.is_global_owner_user", return_value=False)
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=5)
        mocker.patch("utils.branching.branch_scope_id_for", return_value=2)
        mocker.patch(f"{MOD}.db.session")

        employee = PayrollService.create_employee(self._data(), actor_user=MagicMock())

        assert employee.tenant_id == 5
        assert employee.branch_id == 2


class TestProcessPayrollStatutoryInputs:
    def _employee(self):
        return SimpleNamespace(
            id=1,
            name="Ali",
            tenant_id=5,
            branch_id=3,
            employment_type="salary",
            basic_salary=Decimal("3000"),
            joined_date=date(2023, 1, 1),
            gosi_registration_date=datetime(2024, 8, 1),
            is_national=True,
            allowances=Decimal("0"),
            contract_type="limited",
            annual_leave_days=30,
        )

    def _run(self, employee, housing):
        amounts = {
            "gross": Decimal("3000"),
            "advances_deducted": Decimal("0"),
            "social_employee": Decimal("10"),
            "social_employer": Decimal("20"),
            "pension_employee": Decimal("0"),
            "pension_employer": Decimal("0"),
            "income_tax_monthly": Decimal("5"),
            "net_salary": Decimal("2965"),
            "unpayable": False,
            "max_deductible": Decimal("0"),
        }
        with ExitStack() as stack:
            emp_q = stack.enter_context(patch(f"{MOD}.Employee.query"))
            adv_q = stack.enter_context(patch(f"{MOD}.SalaryAdvance.query"))
            txn_q = stack.enter_context(patch(f"{MOD}.PayrollTransaction.query"))
            gl = stack.enter_context(patch(f"{MOD}.GLService"))
            stack.enter_context(patch(f"{MOD}.post_or_fail", return_value=MagicMock(id=91)))
            session = stack.enter_context(patch(f"{MOD}.db.session"))
            stack.enter_context(patch("utils.auth_helpers.is_global_owner_user", return_value=True))
            stack.enter_context(patch("utils.tax_settings.vat_country", return_value="AE"))
            stack.enter_context(patch("utils.country_tax.pension_enabled_by_default", return_value=False))
            stack.enter_context(patch("utils.country_tax.compute_payroll_amounts", return_value=amounts))
            stack.enter_context(patch.object(PayrollService, "post_payroll_accruals", return_value=None))

            emp_q.get_or_404.return_value = employee
            adv_q.filter_by.return_value = _chain()
            txn_q.filter_by.return_value = _chain()
            session.get.return_value = SimpleNamespace(enable_il_pension=None)
            gl.return_value.get_account_code_for_concept.side_effect = lambda code, **kw: code
            gl.return_value.get_default_liquidity_account.return_value = "1100"

            return PayrollService.process_payroll(
                1, 6, 2026, 0, Decimal("100"), Decimal("0"), 9, housing_allowance=housing
            )

    def test_datetime_gosi_date_and_explicit_housing_allowance(self):
        transaction = self._run(self._employee(), Decimal("50"))
        assert transaction.net_salary == Decimal("2965")
        assert transaction.income_tax_amount == Decimal("5")
        assert transaction.social_insurance_employer_amount == Decimal("20")


class TestRemitPayrollLiabilities:
    def _patch_models(self, mocker, *, existing, rows):
        gle = mocker.patch("models.GLJournalEntry")
        entry_query = _chain(first_result=existing)
        gle.query.filter.return_value = entry_query

        pt = mocker.patch("models.PayrollTransaction")
        txn_query = MagicMock()
        txn_query.filter_by.return_value = MagicMock(all=MagicMock(return_value=rows))
        pt.query = txn_query

    def _row(self, **overrides):
        row = {
            "social_insurance_amount": Decimal("10"),
            "social_insurance_employer_amount": Decimal("20"),
            "pension_amount": Decimal("0"),
            "pension_employer_amount": Decimal("0"),
            "income_tax_amount": Decimal("5"),
        }
        row.update(overrides)
        return SimpleNamespace(**row)

    def test_already_remitted_period_is_skipped(self, mocker):
        self._patch_models(mocker, existing=SimpleNamespace(id=7), rows=[])

        out = PayrollService.remit_payroll_liabilities(5, 6, 2026, 9)

        assert out["skipped"] is True
        assert out["skipped_existing_period"] is True
        assert out["gl_entry_id"] == 7
        assert out["total"] == Decimal("0")

    def test_no_liabilities_is_skipped(self, mocker):
        self._patch_models(mocker, existing=None, rows=[])

        out = PayrollService.remit_payroll_liabilities(5, 6, 2026, 9)

        assert out["skipped"] is True
        assert out["skipped_existing_period"] is False
        assert out["gl_entry_id"] is None
        assert out["period"] == "2026-06"

    def test_posts_balanced_remittance(self, mocker):
        self._patch_models(mocker, existing=None, rows=[self._row()])
        gl = mocker.patch(f"{MOD}.GLService")
        gl.resolve_liquidity_branch.return_value = 3
        gl.get_default_liquidity_account.return_value = "1120"
        gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
        post = mocker.patch(f"{MOD}.post_or_fail", return_value=MagicMock(id=88))
        mocker.patch(f"{MOD}.db.session")

        out = PayrollService.remit_payroll_liabilities(5, 6, 2026, 9, branch_id=7)

        assert out["skipped"] is False
        assert out["gl_entry_id"] == 88
        assert out["total"] == Decimal("35")
        lines = post.call_args.args[0]
        assert len(lines) == 4  # three positive liabilities + the bank credit
        assert lines[-1]["concept_code"] == "BANK"
        assert lines[-1]["credit"] == Decimal("35")
        assert post.call_args.kwargs["branch_id"] == 3
        assert post.call_args.kwargs["allow_closed_period"] is True

    def test_all_liability_concepts_posted_when_positive(self, mocker):
        self._patch_models(
            mocker,
            existing=None,
            rows=[self._row(pension_amount=Decimal("4"), pension_employer_amount=Decimal("6"))],
        )
        gl = mocker.patch(f"{MOD}.GLService")
        gl.resolve_liquidity_branch.return_value = None
        gl.get_default_liquidity_account.return_value = "1120"
        gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
        post = mocker.patch(f"{MOD}.post_or_fail", return_value=MagicMock(id=89))
        mocker.patch(f"{MOD}.db.session")

        out = PayrollService.remit_payroll_liabilities(5, 6, 2026, 9)

        assert out["total"] == Decimal("45")
        assert len(post.call_args.args[0]) == 6


class TestReactivateEmployee:
    def test_active_employee_is_rejected(self, mocker):
        query = mocker.patch(f"{MOD}.Employee.query")
        query.get_or_404.return_value = SimpleNamespace(id=1, tenant_id=5, is_active=True)

        with pytest.raises(ValueError, match="نشط بالفعل"):
            PayrollService.reactivate_employee(1, 9)

    def test_inactive_employee_is_reactivated(self, mocker):
        employee = SimpleNamespace(
            id=1,
            name="A",
            tenant_id=5,
            is_active=False,
            termination_date=date(2024, 5, 1),
            termination_reason="resigned",
        )
        query = mocker.patch(f"{MOD}.Employee.query")
        query.get_or_404.return_value = employee
        mocker.patch(f"{MOD}.db.session")

        out = PayrollService.reactivate_employee(1, 9)

        assert employee.is_active is True
        assert employee.termination_date is None
        assert employee.termination_reason is None
        assert out == {
            "employee_id": 1,
            "employee_name": "A",
            "tenant_id": 5,
            "reactivated_by": 9,
        }


class TestUnscopedListHelpers:
    def test_list_branches_at_scope_without_tenant(self, mocker):
        with patch("models.Branch") as branch:
            query = _chain()
            branch.query.filter_by.return_value = query
            assert PayrollService.list_branches_at_scope(None, 2) == []

    def test_list_active_employees_unscoped(self, mocker):
        query = _chain()
        with patch(f"{MOD}.Employee.query", new=query):
            assert PayrollService.list_active_employees() == []

    def test_advance_page_data_unscoped(self, mocker):
        with patch("models.Employee") as employee, patch("models.SalaryAdvance") as advance:
            employee.query.filter_by.return_value = _chain()
            advance.query.join.return_value = _chain()
            assert PayrollService.advance_page_data() == ([], [])

    def test_process_page_data_unscoped(self, mocker):
        with (
            patch("models.Employee") as employee,
            patch("models.Branch") as branch,
            patch("models.PayrollTransaction") as transaction,
        ):
            employee.query.filter_by.return_value = _chain()
            branch.query.filter_by.return_value = _chain()
            transaction.query = _chain()
            assert PayrollService.process_page_data() == ([], [], [])

    def test_get_employee_or_404_without_tenant(self, mocker):
        with patch("models.Employee") as employee:
            query = MagicMock()
            employee.query.filter_by.return_value = query
            PayrollService.get_employee_or_404(1)
            query.filter.assert_not_called()
