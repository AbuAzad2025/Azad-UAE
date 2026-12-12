import logging
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask_babel import gettext

from extensions import db
from models import Employee, PayrollTransaction, SalaryAdvance
from services.gl_posting import post_or_fail
from services.gl_service import GLService
from utils.field_validators import normalize_phone_optional
from utils.gl_reference_types import GLRef

logger = logging.getLogger(__name__)


class PayrollService:
    @staticmethod
    def _branch_tenant_id(branch_id):
        from models import Branch

        branch = db.session.get(Branch, int(branch_id))
        if not branch:
            raise ValueError(gettext("الفرع المحدد غير موجود."))
        tenant_id = getattr(branch, "tenant_id", None)
        if tenant_id is None:
            raise ValueError(gettext("الفرع المحدد غير مرتبط بشركة نشطة."))
        return int(tenant_id or 0)

    @staticmethod
    def _require_employee_tenant_id(employee):
        tenant_id = getattr(employee, "tenant_id", None)
        if tenant_id is None:
            raise ValueError(gettext("الموظف غير مرتبط بشركة — لا يمكن إتمام العملية."))
        return int(tenant_id or 0)

    @staticmethod
    def _assert_employee_in_actor_scope(
        actor_user,
        employee=None,
        *,
        tenant_id=None,
        branch_id=None,
        tenant_error=None,
        branch_error=None,
        tenant_first=False,
    ):
        """The single fail-closed scope guard for every employee write.

        ``employee`` is the persisted target (advance/payroll). Employee
        creation has no row yet, so its target is described by ``tenant_id``
        (derived from the branch, never from the form) and ``branch_id``.

        A global owner keeps their cross-tenant authority. Every other actor
        must resolve an active tenant and may only touch a target in that
        tenant and, when branch-scoped, in that branch. An employee with no
        branch is still outside a branch-scoped actor's reach, matching the
        behaviour of the guards this replaces. Callers that checked the
        tenant before the branch keep that order via ``tenant_first`` so a
        rejected form reports the same reason as before.
        """
        if actor_user is None:
            return

        from utils.auth_helpers import is_global_owner_user
        from utils.branching import branch_scope_id_for
        from utils.tenanting import get_active_tenant_id

        if is_global_owner_user(actor_user):
            return

        target_tenant = tenant_id if tenant_id is not None else PayrollService._require_employee_tenant_id(employee)
        target_branch = branch_id if branch_id is not None else getattr(employee, "branch_id", None)

        actor_tid = get_active_tenant_id(actor_user)
        # A missing tenant is not a reason to skip the check. An unscoped
        # company user has no business touching payroll data at all.
        if actor_tid is None:
            raise ValueError(gettext("لا توجد شركة نشطة مرتبطة بهذا الحساب."))
        actor_tid = int(actor_tid)

        def assert_tenant():
            if int(target_tenant or 0) != actor_tid:
                raise ValueError(gettext(tenant_error or "الموظف لا ينتمي إلى شركتك النشطة."))

        def assert_branch():
            scoped = branch_scope_id_for(actor_user)
            if scoped is not None and int(target_branch or 0) != int(scoped):
                raise ValueError(gettext(branch_error or "لا يمكنك التعامل مع موظف من فرع آخر."))

        if tenant_first:
            assert_tenant()
            assert_branch()
        else:
            assert_branch()
            assert_tenant()

    @staticmethod
    def create_employee(data, actor_user=None):
        branch_id = data.get("branch_id")

        if not branch_id:
            raise ValueError(gettext("يجب ربط الموظف بفرع محدد."))

        tenant_id = PayrollService._branch_tenant_id(branch_id)
        # A branch from another company must never become a cross-tenant
        # employee: derive the tenant from the branch, not from the form.
        PayrollService._assert_employee_in_actor_scope(
            actor_user,
            tenant_id=tenant_id,
            branch_id=int(branch_id),
            tenant_error="الفرع لا ينتمي إلى شركتك النشطة.",
            branch_error="لا يمكنك ربط الموظف إلا بفرعك الحالي.",
            tenant_first=True,
        )

        employee = Employee(
            name=data.get("name"),
            name_ar=data.get("name_ar"),
            phone=normalize_phone_optional(data.get("phone")),
            email=data.get("email"),
            employment_type=data.get("employment_type", "salary"),
            basic_salary=Decimal(str(data.get("basic_salary") or "0")),
            branch_id=int(branch_id),
            tenant_id=tenant_id,
            # Nationality flag drives GOSI (KSA) and GPSSA (AE) eligibility —
            # both schemes cover nationals only. PS/IL contribute for everyone.
            is_national=str(data.get("is_national") or "").lower() in ("1", "true", "on", "yes"),
            joined_date=(
                datetime.strptime(data.get("joined_date"), "%Y-%m-%d") if data.get("joined_date") else datetime.now()
            ),
        )

        db.session.add(employee)

        try:
            db.session.flush()
        except Exception:
            raise

        return employee

    @staticmethod
    def create_advance(employee_id, amount, description, user_id, actor_user=None):
        employee = Employee.query.get_or_404(employee_id)

        tenant_id = PayrollService._require_employee_tenant_id(employee)

        PayrollService._assert_employee_in_actor_scope(
            actor_user,
            employee,
            branch_error="لا يمكنك إنشاء سلفة لموظف في فرع آخر.",
        )

        advance = SalaryAdvance(
            employee_id=employee_id,
            amount=Decimal(str(amount or "0")),
            total_amount=Decimal(str(amount or "0")),
            deducted_amount=Decimal("0"),
            remaining_amount=Decimal(str(amount or "0")),
            description=description,
            created_by=user_id,
            status="approved",
            tenant_id=tenant_id,
        )

        db.session.add(advance)

        db.session.flush()

        GLService.ensure_core_accounts(tenant_id=tenant_id)
        cash_account = GLService.get_default_liquidity_account(
            "cash",
            branch_id=employee.branch_id,
            tenant_id=tenant_id,
        )

        gl_entry = post_or_fail(
            [
                {
                    "account": GLService.get_account_code_for_concept(
                        "EMPLOYEE_ADVANCES", tenant_id=tenant_id, branch_id=employee.branch_id
                    ),
                    "concept_code": "EMPLOYEE_ADVANCES",
                    "debit": Decimal(str(amount)),
                    "credit": 0,
                    "description": f"Advance - {employee.name}",
                },
                {
                    "account": cash_account,
                    "concept_code": "CASH",
                    "debit": 0,
                    "credit": Decimal(str(amount)),
                    "description": "Cash Payment",
                },
            ],
            description=f"Salary Advance for {employee.name}",
            reference_type=GLRef.SALARY_ADVANCE,
            reference_id=advance.id,
            branch_id=employee.branch_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )

        advance.gl_entry_id = gl_entry.id

        try:
            db.session.flush()
        except Exception:
            raise

        return advance

    @staticmethod
    def process_payroll(
        employee_id,
        month,
        year,
        days_worked,
        allowances,
        deductions,
        user_id,
        actor_user=None,
        housing_allowance=None,
    ):
        employee = Employee.query.get_or_404(employee_id)

        tenant_id = PayrollService._require_employee_tenant_id(employee)

        PayrollService._assert_employee_in_actor_scope(
            actor_user,
            employee,
            branch_error="لا يمكنك معالجة راتب لموظف في فرع آخر.",
        )

        basic_amount = Decimal(0)

        if employee.employment_type == "salary":
            basic_amount = employee.basic_salary

        else:
            # Decimal(str(...)): Decimal(float) materialises the binary
            # artifact (Decimal(0.1) is 0.1000000000000000055511151231257827).
            basic_amount = employee.basic_salary * Decimal(str(days_worked))

        pending_advances = SalaryAdvance.query.filter_by(
            employee_id=employee_id,
            is_deducted=False,
            status="approved",
            tenant_id=tenant_id,
        ).all()

        # حساب إجمالي الرصيد المتبقي للسلف (من remaining_amount أو fallback آمن)
        advance_deduction_total = Decimal("0")
        for adv in pending_advances:
            remaining = Decimal(str(adv.remaining_amount or 0))
            if remaining <= Decimal("0"):
                remaining = Decimal(str(adv.total_amount or 0)) - Decimal(str(adv.deducted_amount or 0))
                if remaining < Decimal("0"):
                    remaining = Decimal("0")
            advance_deduction_total += remaining

        from models import Tenant
        from utils.country_tax import compute_payroll_amounts, pension_enabled_by_default
        from utils.tax_settings import vat_country

        country = vat_country(tenant_id)
        tenant_row = db.session.get(Tenant, int(tenant_id)) if tenant_id is not None else None
        # ``None`` means the tenant never set the switch: statutory default
        # applies (IL pension is on unless explicitly opted out).
        tenant_pension_flag = getattr(tenant_row, "enable_il_pension", None)
        il_pension_enabled = (
            pension_enabled_by_default(country) if tenant_pension_flag is None else bool(tenant_pension_flag)
        )
        joined = getattr(employee, "joined_date", None)
        if isinstance(joined, datetime):
            joined = joined.date()
        # GOSI (KSA) applies different rates for members who joined on/after
        # 2024-07-03 (new law) vs before. Where the HR record carries a
        # separate GOSI registration date it decides the track; otherwise the
        # hire date is used. A missing date means the current law.
        gosi_registered = getattr(employee, "gosi_registration_date", None)
        if isinstance(gosi_registered, datetime):
            gosi_registered = gosi_registered.date()
        joined_for_social = gosi_registered or joined
        joined_after_2024_07_03 = (
            joined_for_social is None
            or not isinstance(joined_for_social, date)
            or joined_for_social >= date(2024, 7, 3)
        )
        if housing_allowance is None:
            housing_allowance = getattr(employee, "allowances", Decimal("0")) or Decimal("0")

        # YTD cumulation uses the number of payroll periods already in the
        # year, so the first period is always a plain 1/12 instalment.
        prior_rows = (
            PayrollTransaction.query.filter_by(employee_id=employee_id, tenant_id=tenant_id, year=year)
            .filter(PayrollTransaction.month < int(month))
            .all()
        )
        prior_tax_withheld = sum((Decimal(str(r.income_tax_amount or 0)) for r in prior_rows), Decimal("0"))
        amounts = compute_payroll_amounts(
            basic_amount,
            basic_amount,
            country,
            payroll_date=date(int(year), int(month), 1),
            allowances=allowances,
            deductions=deductions,
            advance_deduction_total=advance_deduction_total,
            is_national=bool(getattr(employee, "is_national", False)),
            joined_date=joined_for_social,
            joined_2024_07_03_or_later=joined_after_2024_07_03,
            pension_enabled=il_pension_enabled,
            housing_allowance=housing_allowance,
            prior_tax_withheld=prior_tax_withheld,
            tax_period_index=len(prior_rows) + 1,
        )
        gross_amount = amounts["gross"]
        actual_deduction = amounts["advances_deducted"]
        social_employee_amount = amounts["social_employee"]
        social_employer_amount = amounts["social_employer"]
        pension_employee_amount = amounts["pension_employee"]
        pension_employer_amount = amounts["pension_employer"]
        income_tax_monthly = amounts["income_tax_monthly"]
        net_salary = amounts["net_salary"]

        # التحقق من عدم وجود راتب مكرر لنفس الموظف/الشهر/السنة
        existing = PayrollTransaction.query.filter_by(
            employee_id=employee_id,
            tenant_id=tenant_id,
            month=month,
            year=year,
        ).first()
        if existing:
            raise ValueError(gettext(f'تمت معالجة راتب الموظف "{employee.name}" لشهر {month}/{year} مسبقاً.'))

        # Statutory withholding is never taken below zero pay. Advances are
        # recovered only to the extent pay remains after those withholdings;
        # if even the withholdings exceed pay, refuse the run instead of
        # posting a negative salary. compute_payroll_amounts() applied the
        # same cap to the preview, so what the operator saw is what posts.
        if amounts["unpayable"]:
            raise ValueError(
                gettext(f'صافي راتب الموظف "{employee.name}" سالب ({amounts["max_deductible"]}). لا يمكن صرف الراتب.')
            )

        transaction = PayrollTransaction(
            employee_id=employee_id,
            month=month,
            year=year,
            basic_amount=basic_amount,
            days_worked=days_worked if employee.employment_type == "daily" else 0,
            allowances=Decimal(str(allowances or "0")),
            deductions=Decimal(str(deductions or "0")),
            advances_deducted=actual_deduction,
            net_salary=net_salary,
            income_tax_amount=income_tax_monthly,
            social_insurance_amount=social_employee_amount,
            social_insurance_employer_amount=social_employer_amount,
            pension_amount=pension_employee_amount,
            pension_employer_amount=pension_employer_amount,
            branch_id=employee.branch_id,
            tenant_id=tenant_id,
            created_by=user_id,
            status="paid",
        )

        db.session.add(transaction)

        db.session.flush()

        # توزيع الخصم على السلف — يستخدم actual_deduction (ثابت) للتكرار
        remaining_to_apply = actual_deduction
        for adv in pending_advances:
            if remaining_to_apply <= Decimal("0"):
                break
            remaining = Decimal(str(adv.remaining_amount or 0))
            if remaining <= Decimal("0"):
                remaining = Decimal(str(adv.total_amount or 0)) - Decimal(str(adv.deducted_amount or 0))
                if remaining <= Decimal("0"):
                    continue
            to_deduct = min(remaining, remaining_to_apply)
            adv.deducted_amount = Decimal(str(adv.deducted_amount or 0)) + to_deduct
            adv.remaining_amount = Decimal(str(adv.total_amount or 0)) - Decimal(str(adv.deducted_amount or 0))
            remaining_to_apply -= to_deduct
            if adv.remaining_amount <= Decimal("0"):
                adv.is_deducted = True
                adv.fully_deducted_at = datetime.now()

        GLService.ensure_core_accounts(tenant_id=tenant_id)
        cash_account = GLService.get_default_liquidity_account(
            "cash",
            branch_id=employee.branch_id,
            tenant_id=tenant_id,
        )

        lines = [
            {
                "account": GLService.get_account_code_for_concept(
                    "PAYROLL_EXPENSE",
                    branch_id=employee.branch_id,
                    tenant_id=tenant_id,
                ),
                "concept_code": "PAYROLL_EXPENSE",
                "debit": Decimal(str(gross_amount)),
                "credit": 0,
                "description": f"Salary {month}/{year} - {employee.name}",
            },
            {
                "account": cash_account,
                "concept_code": "CASH",
                "debit": 0,
                "credit": Decimal(str(net_salary)),
                "description": "Net Salary Payment",
            },
        ]

        if social_employer_amount > Decimal("0"):
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "EMPLOYER_SOCIAL_INSURANCE_EXPENSE",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "EMPLOYER_SOCIAL_INSURANCE_EXPENSE",
                    "debit": Decimal(str(social_employer_amount)),
                    "credit": 0,
                    "description": "Employer social insurance contribution",
                }
            )
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "EMPLOYER_SOCIAL_INSURANCE_PAYABLE",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "EMPLOYER_SOCIAL_INSURANCE_PAYABLE",
                    "debit": 0,
                    "credit": Decimal(str(social_employer_amount)),
                    "description": "Employer social insurance payable",
                }
            )

        if pension_employer_amount > Decimal("0"):
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "EMPLOYER_PENSION_EXPENSE",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "EMPLOYER_PENSION_EXPENSE",
                    "debit": Decimal(str(pension_employer_amount)),
                    "credit": 0,
                    "description": "Employer pension contribution",
                }
            )
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "EMPLOYER_PENSION_PAYABLE",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "EMPLOYER_PENSION_PAYABLE",
                    "debit": 0,
                    "credit": Decimal(str(pension_employer_amount)),
                    "description": "Employer pension payable",
                }
            )

        if pension_employee_amount > Decimal("0"):
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "EMPLOYEE_PENSION_PAYABLE",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "EMPLOYEE_PENSION_PAYABLE",
                    "debit": 0,
                    "credit": Decimal(str(pension_employee_amount)),
                    "description": "Employee pension withheld",
                }
            )

        if social_employee_amount > Decimal("0"):
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "EMPLOYEE_SOCIAL_INSURANCE_PAYABLE",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "EMPLOYEE_SOCIAL_INSURANCE_PAYABLE",
                    "debit": 0,
                    "credit": Decimal(str(social_employee_amount)),
                    "description": "Employee social insurance withheld",
                }
            )

        if income_tax_monthly > Decimal("0"):
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "EMPLOYEE_INCOME_TAX_PAYABLE",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "EMPLOYEE_INCOME_TAX_PAYABLE",
                    "debit": 0,
                    "credit": Decimal(str(income_tax_monthly)),
                    "description": "Payroll income tax withheld",
                }
            )

        if deductions > 0:
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "PAYROLL_PAYABLE",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "PAYROLL_PAYABLE",
                    "debit": 0,
                    "credit": Decimal(str(deductions)),
                    "description": "Salary Deductions",
                }
            )

        if actual_deduction > 0:
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "EMPLOYEE_ADVANCES", tenant_id=tenant_id, branch_id=employee.branch_id
                    ),
                    "concept_code": "EMPLOYEE_ADVANCES",
                    "debit": 0,
                    "credit": Decimal(str(actual_deduction)),
                    "description": "Advance Deduction",
                }
            )

        gl_entry = post_or_fail(
            lines,
            description=f"Payroll {month}/{year} - {employee.name}",
            reference_type=GLRef.PAYROLL,
            reference_id=transaction.id,
            branch_id=employee.branch_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )

        transaction.gl_entry_id = gl_entry.id

        # Post monthly accruals (end-of-service provision + leave accrual).
        #
        # Fail loud. This used to catch Exception, warn, and return the payroll
        # as successful. The salary entry had already posted at :318 and
        # transaction.gl_entry_id was set at :328, so the only remaining GL work
        # was the accrual - Dr 6190 / Cr 2140 for end of service, Dr 6220 / Cr
        # 2160 for leave. On failure the payroll expense hit the P&L with no
        # matching liability, and because nothing on PayrollTransaction records
        # that the accrual was skipped, the under-accrual repeated every month
        # for the same employee and was indistinguishable from a correct run.
        #
        # It also quietly undid the D-C4 fix that moved payroll advances from
        # 1160 to 1170. Raising rolls the payroll transaction back, so an
        # employee is never paid without the provisions that make the balance
        # sheet honest.
        PayrollService.post_payroll_accruals(employee, month, year, user_id)

        try:
            db.session.flush()
        except Exception:
            raise

        return transaction

    @staticmethod
    def _calculate_eos_monthly_provision(basic_salary, contract_type="limited"):
        """Calculate monthly end-of-service provision (UAE labor law basis).
        Limited contract: 21 days/year for first 5 years, 30 days after.
        Unlimited contract: 30 days/year.
        Monthly provision = (basic_salary / 30) * (days_per_year / 12).
        """
        from decimal import Decimal

        basic = Decimal(str(basic_salary or 0))
        if basic <= 0:
            return Decimal("0")
        days_per_year = Decimal("30") if contract_type == "unlimited" else Decimal("21")
        monthly = (basic / Decimal("30")) * (days_per_year / Decimal("12"))
        return monthly.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    @staticmethod
    def _calculate_leave_monthly_accrual(basic_salary, annual_leave_days=30):
        """Calculate monthly leave accrual liability.
        Monthly = (basic_salary / 30) * (annual_leave_days / 12).
        """
        from decimal import Decimal

        basic = Decimal(str(basic_salary or 0))
        if basic <= 0:
            return Decimal("0")
        days = Decimal(str(annual_leave_days or 30))
        monthly = (basic / Decimal("30")) * (days / Decimal("12"))
        return monthly.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    @staticmethod
    def post_payroll_accruals(employee, month, year, user_id):
        """Post monthly end-of-service and leave accrual GL entries.

        Accounting entries:
        - EOS:   Dr 6190 (END_OF_SERVICE_PROVISION expense) / Cr 2140 (END_OF_SERVICE_LIABILITY)
        - Leave: Dr 6220 (PAYROLL_EXPENSE) / Cr 2160 (LEAVE_ACCRUAL_LIABILITY)
        """
        from decimal import Decimal

        tenant_id = PayrollService._require_employee_tenant_id(employee)
        branch_id = employee.branch_id

        eos_amount = PayrollService._calculate_eos_monthly_provision(
            employee.basic_salary, getattr(employee, "contract_type", "limited")
        )
        leave_amount = PayrollService._calculate_leave_monthly_accrual(
            employee.basic_salary, getattr(employee, "annual_leave_days", 30)
        )

        if eos_amount <= Decimal("0") and leave_amount <= Decimal("0"):
            return None

        GLService.ensure_core_accounts(tenant_id=tenant_id)
        accrual_lines = []

        if eos_amount > Decimal("0"):
            accrual_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "END_OF_SERVICE_PROVISION",
                        branch_id=branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "END_OF_SERVICE_PROVISION",
                    "debit": eos_amount,
                    "credit": 0,
                    "description": f"End of Service Provision Expense - {employee.name} {month}/{year}",
                }
            )
            accrual_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "END_OF_SERVICE_LIABILITY",
                        branch_id=branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "END_OF_SERVICE_LIABILITY",
                    "debit": 0,
                    "credit": eos_amount,
                    "description": f"End of Service Liability - {employee.name} {month}/{year}",
                }
            )

        if leave_amount > Decimal("0"):
            accrual_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "PAYROLL_EXPENSE",
                        branch_id=branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "PAYROLL_EXPENSE",
                    "debit": leave_amount,
                    "credit": 0,
                    "description": f"Leave Accrual Expense - {employee.name} {month}/{year}",
                }
            )
            accrual_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "LEAVE_ACCRUAL_LIABILITY",
                        branch_id=branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "LEAVE_ACCRUAL_LIABILITY",
                    "debit": 0,
                    "credit": leave_amount,
                    "description": f"Leave Accrual Liability - {employee.name} {month}/{year}",
                }
            )

        gl_entry = post_or_fail(
            accrual_lines,
            description=f"Payroll Accruals {month}/{year} - {employee.name}",
            reference_type=GLRef.PAYROLL,
            reference_id=employee.id,
            branch_id=branch_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )
        return gl_entry

    @staticmethod
    def remit_payroll_liabilities(tenant_id, month, year, user_id, branch_id=None):
        """Pay a period's withheld statutory liabilities in one balanced entry.

        Dr 2143 employee social / 2144 employer social / 2145 employee pension
        / 2146 employer pension / 2147 income tax, Cr bank. Each amount is a
        liability already credited by ``process_payroll``; this clears it.
        Idempotent per tenant and YYYY-MM, so retrying the HTTP route cannot
        pay the same remittance twice.
        """
        from models import GLJournalEntry, PayrollTransaction

        tid = int(tenant_id)
        month = int(month)
        year = int(year)
        key = f"payroll-remit-{tid}-{year}-{month:02d}"
        reference_id = int(f"{year}{month:02d}")
        period = f"{year}-{month:02d}"

        existing = GLJournalEntry.query.filter(
            GLJournalEntry.tenant_id == tid,
            GLJournalEntry.reference_type == GLRef.PAYROLL,
            GLJournalEntry.reference_id == reference_id,
            GLJournalEntry.status == "posted",
            GLJournalEntry.notes.like(f"IDEMPOTENT|{key}|%"),
        ).first()
        if existing is not None:
            return {
                "tenant_id": tid,
                "period": period,
                "totals": {},
                "total": Decimal("0"),
                "gl_entry_id": existing.id,
                "skipped": True,
                "skipped_existing_period": True,
            }

        rows = PayrollTransaction.query.filter_by(tenant_id=tid, month=month, year=year).all()
        totals = {
            "EMPLOYEE_SOCIAL_INSURANCE_PAYABLE": Decimal("0"),
            "EMPLOYER_SOCIAL_INSURANCE_PAYABLE": Decimal("0"),
            "EMPLOYEE_PENSION_PAYABLE": Decimal("0"),
            "EMPLOYER_PENSION_PAYABLE": Decimal("0"),
            "EMPLOYEE_INCOME_TAX_PAYABLE": Decimal("0"),
        }
        source_fields = {
            "EMPLOYEE_SOCIAL_INSURANCE_PAYABLE": "social_insurance_amount",
            "EMPLOYER_SOCIAL_INSURANCE_PAYABLE": "social_insurance_employer_amount",
            "EMPLOYEE_PENSION_PAYABLE": "pension_amount",
            "EMPLOYER_PENSION_PAYABLE": "pension_employer_amount",
            "EMPLOYEE_INCOME_TAX_PAYABLE": "income_tax_amount",
        }
        for row in rows:
            for concept, field in source_fields.items():
                totals[concept] += Decimal(str(getattr(row, field, 0) or 0))
        total = sum(totals.values(), Decimal("0"))
        if total <= Decimal("0"):
            return {
                "tenant_id": tid,
                "period": period,
                "totals": totals,
                "total": Decimal("0"),
                "gl_entry_id": None,
                "skipped": True,
                "skipped_existing_period": False,
            }

        GLService.ensure_core_accounts(tenant_id=tid)
        # A tenant-wide poster must still stamp the branch of the sole bank
        # account when every bank account is branch-scoped.
        bank_branch = GLService.resolve_liquidity_branch("bank", branch_id=branch_id, tenant_id=tid)
        bank_account = GLService.get_default_liquidity_account("bank", branch_id=bank_branch, tenant_id=tid)
        lines = []
        for concept, amount in totals.items():
            if amount > Decimal("0"):
                lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            concept, branch_id=bank_branch, tenant_id=tid
                        ),
                        "concept_code": concept,
                        "debit": amount,
                        "credit": Decimal("0"),
                        "description": f"Payroll remittance {period} - {concept}",
                    }
                )
        lines.append(
            {
                "account": bank_account,
                "concept_code": "BANK",
                "debit": Decimal("0"),
                "credit": total,
                "description": f"Payroll remittance {period}",
            }
        )
        gl_entry = post_or_fail(
            lines,
            description=f"Payroll liabilities remittance {period}",
            reference_type=GLRef.PAYROLL,
            reference_id=reference_id,
            date=date(year, month, 1),
            branch_id=bank_branch,
            tenant_id=tid,
            user_id=user_id,
            allow_closed_period=True,
            idempotency_key=key,
        )
        return {
            "tenant_id": tid,
            "period": period,
            "totals": totals,
            "total": total,
            "gl_entry_id": gl_entry.id,
            "skipped": False,
            "skipped_existing_period": False,
        }

    @staticmethod
    def calculate_eosb(employee):
        """
        Calculate End-of-Service Benefits settlement amount (UAE labor law).

        Limited contract:
        - First 5 years: 21 days/year
        - After 5 years: 30 days/year for additional years
        - Max = 2 years' total salary

        Unlimited contract:
        - First 1 year: no benefit
        - Years 2-5: 21 days/year
        - After 5 years: 30 days/year

        Daily wage = basic_salary / 30.
        """
        if not employee.joined_date or not employee.termination_date:
            return Decimal("0")

        basic = Decimal(str(employee.basic_salary or 0))
        if basic <= 0:
            return Decimal("0")

        joined = employee.joined_date
        terminated = employee.termination_date
        contract_type = getattr(employee, "contract_type", "limited")
        daily_wage = basic / Decimal("30")

        total_days = (terminated - joined).days
        years = total_days // 365

        if years < 1 and contract_type == "unlimited":
            return Decimal("0")

        eligible_years = max(0, years - 1) if contract_type == "unlimited" else years

        first_five = min(eligible_years, 5)
        after_five = max(0, eligible_years - 5)

        total_benefit_days = first_five * 21 + after_five * 30
        amount = daily_wage * Decimal(str(total_benefit_days))

        max_limit = daily_wage * Decimal("730")
        if amount > max_limit:
            amount = max_limit

        return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @staticmethod
    def settle_eosb(employee_id, user_id):
        """
        Settle EOS for a terminated employee:
        1. Calculate EOSB amount
        2. Post GL entry: Dr 2140 (EOS Liability, clearing the accrual) /
           Cr bank (the cash paid out). Re-booking the provision here would
           expense the same entitlement twice and grow the liability.
        3. Return the settlement details
        """
        employee = Employee.query.get_or_404(employee_id)
        tenant_id = PayrollService._require_employee_tenant_id(employee)

        eosb_amount = PayrollService.calculate_eosb(employee)
        if eosb_amount <= Decimal("0"):
            raise ValueError(gettext("مبلغ مكافأة نهاية الخدمة صفر — لا يمكن التسوية."))

        GLService.ensure_core_accounts(tenant_id=tenant_id)

        gl_entry = post_or_fail(
            [
                {
                    "account": GLService.get_account_code_for_concept(
                        "END_OF_SERVICE_LIABILITY",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "END_OF_SERVICE_LIABILITY",
                    "debit": eosb_amount,
                    "credit": 0,
                    "description": f"EOSB Settlement - {employee.name}",
                },
                {
                    "account": GLService.get_default_liquidity_account(
                        "bank",
                        branch_id=employee.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "BANK",
                    "debit": 0,
                    "credit": eosb_amount,
                    "description": f"EOSB Settlement - {employee.name}",
                },
            ],
            description=f"EOSB Settlement - {employee.name}",
            reference_type=GLRef.EOSB_SETTLEMENT,
            reference_id=employee.id,
            branch_id=employee.branch_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )

        return {
            "employee_id": employee.id,
            "employee_name": employee.name,
            "eosb_amount": eosb_amount,
            "gl_entry_id": gl_entry.id,
            "contract_type": getattr(employee, "contract_type", "limited"),
            "joined_date": str(employee.joined_date),
            "termination_date": str(employee.termination_date),
        }

    @staticmethod
    def process_termination(employee_id, termination_date, termination_reason, user_id):
        """
        Full offboarding flow:
        1. Mark employee inactive + set termination fields
        2. Deduct any remaining salary advances
        3. Settle EOSB via GL
        """
        employee = Employee.query.get_or_404(employee_id)
        tenant_id = PayrollService._require_employee_tenant_id(employee)

        if not employee.is_active:
            raise ValueError(gettext("الموظف غير نشط بالفعل."))

        if isinstance(termination_date, str):
            termination_date = datetime.strptime(termination_date, "%Y-%m-%d").date()

        employee.is_active = False
        employee.termination_date = termination_date
        employee.termination_reason = termination_reason

        pending_advances = SalaryAdvance.query.filter_by(
            employee_id=employee_id,
            is_deducted=False,
            status="approved",
            tenant_id=tenant_id,
        ).all()

        advances_cleared = Decimal("0")
        for adv in pending_advances:
            remaining = Decimal(str(adv.remaining_amount or 0))
            if remaining <= Decimal("0"):
                remaining = Decimal(str(adv.total_amount or 0)) - Decimal(str(adv.deducted_amount or 0))
                if remaining <= Decimal("0"):
                    continue
            adv.deducted_amount = Decimal(str(adv.total_amount or 0))
            adv.remaining_amount = Decimal("0")
            adv.is_deducted = True
            adv.fully_deducted_at = datetime.now()
            advances_cleared += remaining

        # Clearing an advance is an asset reduction, not a gift: the recovery
        # belongs to the employee's final pay, so debit the payroll payable
        # and credit EMPLOYEE_ADVANCES (1170) in the same transaction as the
        # advance rows above. The caller wraps the whole offboarding in
        # atomic_transaction(); post_or_fail refuses an unbalanced or closed
        # period, which rolls the termination back instead of leaving an
        # employee inactive with an unrecovered receivable.
        advance_recovery_entry_id = None
        if advances_cleared > Decimal("0"):
            GLService.ensure_core_accounts(tenant_id=tenant_id)
            advance_recovery_entry = post_or_fail(
                [
                    {
                        "account": GLService.get_account_code_for_concept(
                            "PAYROLL_PAYABLE", tenant_id=tenant_id, branch_id=employee.branch_id
                        ),
                        "concept_code": "PAYROLL_PAYABLE",
                        "debit": advances_cleared,
                        "credit": 0,
                        "description": f"Advance recovery on termination - {employee.name}",
                    },
                    {
                        "account": GLService.get_account_code_for_concept(
                            "EMPLOYEE_ADVANCES", tenant_id=tenant_id, branch_id=employee.branch_id
                        ),
                        "concept_code": "EMPLOYEE_ADVANCES",
                        "debit": 0,
                        "credit": advances_cleared,
                        "description": f"Advance recovery on termination - {employee.name}",
                    },
                ],
                description=f"Advance recovery on termination - {employee.name}",
                reference_type=GLRef.SALARY_ADVANCE,
                reference_id=employee.id,
                branch_id=employee.branch_id,
                tenant_id=tenant_id,
                user_id=user_id,
                idempotency_key=f"payroll-termination-advances-{employee.id}",
            )
            advance_recovery_entry_id = advance_recovery_entry.id

        eosb_result = None
        eosb_status = "settled"
        eosb_reason = None
        try:
            eosb_result = PayrollService.settle_eosb(employee_id, user_id)
        except ValueError as exc:
            # Never silently swallow a failed settlement. The termination is
            # still valid, but the outstanding benefit is recorded as pending
            # (and the route writes the same state into the audit log).
            eosb_status = "pending"
            eosb_reason = str(exc)
            logger.warning("EOSB settlement pending for employee %s: %s", employee_id, eosb_reason)

        db.session.flush()

        return {
            "employee_id": employee.id,
            "employee_name": employee.name,
            "termination_date": str(termination_date),
            "termination_reason": termination_reason,
            "advances_cleared": advances_cleared,
            "advance_recovery_gl_entry_id": advance_recovery_entry_id,
            "eosb": eosb_result,
            "eosb_status": eosb_status,
            "eosb_reason": eosb_reason,
        }

    @staticmethod
    def reactivate_employee(employee_id, user_id=None):
        """Undo an offboarding without touching the settlement already posted."""
        employee = Employee.query.get_or_404(employee_id)
        tenant_id = PayrollService._require_employee_tenant_id(employee)
        if employee.is_active:
            raise ValueError(gettext("الموظف نشط بالفعل."))
        employee.is_active = True
        employee.termination_date = None
        employee.termination_reason = None
        db.session.flush()
        return {
            "employee_id": employee.id,
            "employee_name": employee.name,
            "tenant_id": tenant_id,
            "reactivated_by": user_id,
        }

    @staticmethod
    def generate_branch_payroll(branch_id, month, year, user_id):
        tenant_id = PayrollService._branch_tenant_id(branch_id)
        employees = Employee.query.filter_by(branch_id=branch_id, tenant_id=tenant_id, is_active=True).all()

        generated_count = 0

        skipped_count = 0

        # Employees already paid for this period in ONE query (was a
        # per-employee existence probe inside the generation loop).
        existing_employee_ids = {
            row[0]
            for row in PayrollTransaction.query.with_entities(PayrollTransaction.employee_id)
            .filter_by(tenant_id=tenant_id, month=month, year=year)
            .all()
        }

        for emp in employees:
            if emp.id in existing_employee_ids:
                skipped_count += 1

                continue

            if emp.employment_type == "salary":
                PayrollService.process_payroll(
                    employee_id=emp.id,
                    month=month,
                    year=year,
                    days_worked=0,
                    allowances=0,
                    deductions=0,
                    user_id=user_id,
                )

                generated_count += 1

            else:
                skipped_count += 1

        return generated_count, skipped_count

    @staticmethod
    def list_employees(tenant_id=None, branch_id=None):
        from models import Employee

        query = Employee.query
        if tenant_id is not None:
            query = query.filter(Employee.tenant_id == tenant_id)
        if branch_id is not None:
            query = query.filter(Employee.branch_id == branch_id)
        return query.order_by(Employee.name).all()

    @staticmethod
    def list_branches_at_scope(tenant_id, scoped_branch_id):
        """Active branches restricted to the exact scoped branch id."""
        from models import Branch

        query = Branch.query.filter_by(id=scoped_branch_id, is_active=True)
        if tenant_id is not None:
            query = query.filter(Branch.tenant_id == tenant_id)
        return query.all()

    @staticmethod
    def list_branch_options(tenant_id=None, scoped_branch_id=None):
        from models import Branch

        query = Branch.query.filter_by(is_active=True)
        if tenant_id is not None:
            query = query.filter(Branch.tenant_id == tenant_id)
        if scoped_branch_id is not None:
            query = query.filter(Branch.id == scoped_branch_id)
        return query.order_by(Branch.code, Branch.name).all()

    @staticmethod
    def list_active_employees(tenant_id=None, branch_id=None):
        from models import Employee

        query = Employee.query.filter_by(is_active=True)
        if tenant_id is not None:
            query = query.filter(Employee.tenant_id == tenant_id)
        if branch_id is not None:
            query = query.filter(Employee.branch_id == branch_id)
        return query.order_by(Employee.name).all()

    @staticmethod
    def advance_page_data(tenant_id=None, scoped_branch_id=None):
        from models import Employee, SalaryAdvance

        employees_query = Employee.query.filter_by(is_active=True)
        advances_query = SalaryAdvance.query.join(Employee, SalaryAdvance.employee_id == Employee.id)
        if tenant_id is not None:
            employees_query = employees_query.filter(Employee.tenant_id == tenant_id)
            advances_query = advances_query.filter(Employee.tenant_id == tenant_id)
        if scoped_branch_id is not None:
            employees_query = employees_query.filter(Employee.branch_id == scoped_branch_id)
            advances_query = advances_query.filter(Employee.branch_id == scoped_branch_id)
        employees = employees_query.order_by(Employee.name).all()
        advance_list = advances_query.order_by(SalaryAdvance.date.desc()).limit(50).all()
        return employees, advance_list

    @staticmethod
    def process_page_data(tenant_id=None, scoped_branch_id=None):
        from models import Branch, Employee, PayrollTransaction

        employees_query = Employee.query.filter_by(is_active=True)
        branches_query = Branch.query.filter_by(is_active=True)
        transactions_query = PayrollTransaction.query
        if tenant_id is not None:
            employees_query = employees_query.filter(Employee.tenant_id == tenant_id)
            branches_query = branches_query.filter(Branch.tenant_id == tenant_id)
            transactions_query = transactions_query.filter(PayrollTransaction.tenant_id == tenant_id)
        if scoped_branch_id is not None:
            employees_query = employees_query.filter(Employee.branch_id == scoped_branch_id)
            branches_query = branches_query.filter(Branch.id == scoped_branch_id)
            transactions_query = transactions_query.filter(PayrollTransaction.branch_id == scoped_branch_id)
        employees = employees_query.order_by(Employee.name).all()
        branches = branches_query.order_by(Branch.code, Branch.name).all()
        transactions = transactions_query.order_by(PayrollTransaction.payment_date.desc()).limit(50).all()
        return employees, branches, transactions

    @staticmethod
    def get_transaction_or_404(record_id, tenant_id=None):
        from models import PayrollTransaction

        query = PayrollTransaction.query.filter_by(id=record_id)
        if tenant_id is not None:
            query = query.filter(PayrollTransaction.tenant_id == tenant_id)
        return query.first_or_404()

    @staticmethod
    def get_employee_or_404(record_id, tenant_id=None):
        from models import Employee

        query = Employee.query.filter_by(id=record_id)
        if tenant_id is not None:
            query = query.filter(Employee.tenant_id == tenant_id)
        return query.first_or_404()

    @staticmethod
    def employee_statement_records(employee_id, tenant_id=None):
        from models import PayrollTransaction, SalaryAdvance

        advance_list_query = SalaryAdvance.query.filter_by(employee_id=employee_id)
        payments_query = PayrollTransaction.query.filter_by(employee_id=employee_id)
        if tenant_id is not None:
            advance_list_query = advance_list_query.filter(SalaryAdvance.tenant_id == tenant_id)
            payments_query = payments_query.filter(PayrollTransaction.tenant_id == tenant_id)
        return advance_list_query.all(), payments_query.all()

    @staticmethod
    def get_wps_rows(tenant_id, month, year):
        """Employees with bank details joined to their payroll transaction
        for the given period — single bulk query (fixes per-employee N+1)."""
        from models import Employee, PayrollTransaction
        from utils.currency_utils import resolve_tenant_base_currency

        default_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
        rows = (
            db.session.query(Employee, PayrollTransaction)
            .join(
                PayrollTransaction,
                (PayrollTransaction.employee_id == Employee.id)
                & (PayrollTransaction.tenant_id == Employee.tenant_id)
                & (PayrollTransaction.month == month)
                & (PayrollTransaction.year == year),
            )
            .filter(
                Employee.tenant_id == tenant_id,
                Employee.is_active.is_(True),
                Employee.bank_code.isnot(None),
                Employee.iban.isnot(None),
            )
            .all()
        )
        out = []
        for emp, txn in rows:
            out.append(
                {
                    "wps_id": f"{emp.id:08d}",
                    "employee_id": emp.id,
                    "name": emp.name,
                    "iban": emp.iban,
                    "bank_code": emp.bank_code,
                    "basic_salary": str(txn.basic_amount),
                    "allowances": str(txn.allowances),
                    "net_salary": str(txn.net_salary),
                    "currency": emp.currency or default_currency,
                    "payment_date": txn.payment_date.isoformat() if txn.payment_date else "",
                }
            )
        return out
