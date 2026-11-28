"""IL mandatory pension — benefits components, gated by tenant switch."""

from decimal import Decimal

from services.payroll_service import PayrollService


def _run_payroll(emp, sample_tenant, db_session):
    from unittest.mock import patch

    gl_entry = __import__("unittest.mock", fromlist=["MagicMock"]).MagicMock(id=88)
    patches = [
        patch("services.payroll_service.GLService.ensure_core_accounts"),
        patch("services.payroll_service.GLService.get_default_liquidity_account", return_value="1100"),
        patch("services.payroll_service.GLService.get_account_code_for_concept", return_value="6100"),
        patch("services.payroll_service.post_or_fail", return_value=gl_entry),
        patch("services.payroll_service.PayrollService.post_payroll_accruals"),
        patch("services.payroll_service.db.session.flush"),
    ]
    for p in patches:
        p.start()
    try:
        return PayrollService.process_payroll(
            employee_id=emp.id,
            month=3,
            year=2026,
            days_worked=0,
            allowances=0,
            deductions=0,
            user_id=1,
        )
    finally:
        for p in reversed(patches):
            p.stop()


class TestIlPension:
    def test_pension_deducted_when_enabled(self, db_session, sample_branch, sample_tenant):
        tenant = sample_tenant
        tenant.vat_country = "IL"
        tenant.enable_tax = True
        tenant.enable_il_pension = True
        db_session.commit()
        from models import Employee

        emp = Employee(
            tenant_id=tenant.id,
            branch_id=sample_branch.id,
            name="IL Worker",
            basic_salary=Decimal("6000"),
            employment_type="salary",
            is_national=False,
        )
        db_session.add(emp)
        db_session.commit()

        txn = _run_payroll(emp, tenant, db_session)
        assert txn.pension_amount == Decimal("360.000")  # 6% of 6000
        assert txn.pension_employer_amount == Decimal("390.000")  # 6.5% of 6000
        # IL 2026 BTL: 4.27% employee social on 6000 = 256.200.
        assert txn.social_insurance_amount == Decimal("256.200")
        # Tax is assessed on gross minus both employee-side statutory shares.
        assert txn.income_tax_amount == Decimal("0.000")
        assert txn.net_salary == Decimal("5383.800")

    def test_pension_zero_when_disabled(self, db_session, sample_branch, sample_tenant):
        tenant = sample_tenant
        tenant.vat_country = "IL"
        tenant.enable_tax = True
        tenant.enable_il_pension = False
        db_session.commit()
        from models import Employee

        emp = Employee(
            tenant_id=tenant.id,
            branch_id=sample_branch.id,
            name="IL Worker 2",
            basic_salary=Decimal("6000"),
            employment_type="salary",
        )
        db_session.add(emp)
        db_session.commit()

        txn = _run_payroll(emp, tenant, db_session)
        assert txn.pension_amount == Decimal("0")
        assert txn.pension_employer_amount == Decimal("0")

    def test_pension_defaults_on_when_flag_unset(self, db_session, sample_branch, sample_tenant):
        """An unset tenant flag means the statutory default (IL: on)."""
        from types import SimpleNamespace
        from unittest.mock import patch

        from models import Employee

        tenant = sample_tenant
        tenant.vat_country = "IL"
        tenant.enable_tax = True
        db_session.commit()
        emp = Employee(
            tenant_id=tenant.id,
            branch_id=sample_branch.id,
            name="IL Default Worker",
            basic_salary=Decimal("6000"),
            employment_type="salary",
            is_national=False,
        )
        db_session.add(emp)
        db_session.commit()

        # The tenant row carries no enable_il_pension attribute at all (the
        # switch was never set), so the country profile decides. Keep IL as the
        # resolved country while the stubbed row has no pension flag.
        with (
            patch("utils.tax_settings.vat_country", return_value="IL"),
            patch("services.payroll_service.db.session.get", return_value=SimpleNamespace()),
        ):
            txn = _run_payroll(emp, tenant, db_session)
        assert txn.pension_amount == Decimal("360.000")
        assert txn.pension_employer_amount == Decimal("390.000")
