from datetime import UTC, date, datetime
from decimal import Decimal

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from extensions import db
from models import Branch, Employee
from services.logging_core import LoggingCore
from services.payroll_service import PayrollService
from utils.branching import should_show_all_branch_columns
from utils.db_safety import atomic_transaction
from utils.decorators import branch_scope_id, permission_required
from utils.error_messages import safe_error
from utils.feature_guards import install_feature_gate
from utils.field_validators import normalize_phone_optional
from utils.numeric_input import parse_decimal_field
from utils.tenanting import get_active_tenant_id

payroll_bp = Blueprint("payroll", __name__, url_prefix="/payroll")
install_feature_gate(payroll_bp, "payroll")


def _assert_employee_scope(employee, scoped_branch_id, tid):
    if not employee:
        raise ValueError(gettext("الموظف غير موجود."))
    if tid is not None and int(employee.tenant_id) != int(tid):
        raise ValueError(gettext("الموظف لا ينتمي إلى شركتك النشطة."))
    if scoped_branch_id is not None and employee.branch_id != scoped_branch_id:
        raise ValueError(gettext("لا يمكنك التعامل مع موظف من فرع آخر."))


def _assert_branch_scope(branch_id, scoped_branch_id, tid):
    branch = db.session.get(Branch, int(branch_id))
    if not branch:
        raise ValueError(gettext("الفرع المحدد غير موجود."))
    if tid is not None and int(branch.tenant_id) != int(tid):
        raise ValueError(gettext("الفرع لا ينتمي إلى شركتك النشطة."))
    if scoped_branch_id is not None and int(branch_id) != int(scoped_branch_id):
        raise ValueError(gettext("لا يمكنك معالجة رواتب فرع آخر."))


def _national_flag_default(tenant_id):
    """Statutory default for the new-hire nationality flag (profile-derived)."""
    from utils.country_tax import national_flag_default_for_country
    from utils.tax_settings import vat_country

    return national_flag_default_for_country(vat_country(tenant_id))


def _payroll_preview_rows(
    employees,
    tenant_id,
    month,
    year,
    *,
    allowances=Decimal("0"),
    deductions=Decimal("0"),
    housing_allowance=None,
):
    """Read-only net-pay estimate for the selected period; never posts to GL.

    Uses the same pure computation as ``PayrollService.process_payroll`` so
    the confirmed net is exactly the net the operator approved.
    """
    from models import Tenant
    from utils.country_tax import compute_payroll_amounts, pension_enabled_by_default
    from utils.tax_settings import vat_country

    country = vat_country(tenant_id)
    tenant_row = db.session.get(Tenant, int(tenant_id)) if tenant_id is not None else None
    tenant_pension_flag = getattr(tenant_row, "enable_il_pension", None)
    pension_enabled = pension_enabled_by_default(country) if tenant_pension_flag is None else bool(tenant_pension_flag)
    allow = Decimal(str(allowances or 0))
    ded = Decimal(str(deductions or 0))
    payroll_date = date(int(year), int(month), 1)
    rows = []
    for employee in employees:
        advance_list, payments = PayrollService.employee_statement_records(employee.id, tenant_id)
        advance_total = Decimal("0")
        for adv in advance_list:
            # Only approved, not-yet-deducted advances are recoverable — the
            # same filter the posting path applies.
            if getattr(adv, "status", "approved") != "approved" or getattr(adv, "is_deducted", False):
                continue
            remaining = Decimal(str(getattr(adv, "remaining_amount", 0) or 0))
            if remaining <= 0:
                remaining = max(
                    Decimal("0"),
                    Decimal(str(adv.total_amount or 0)) - Decimal(str(adv.deducted_amount or 0)),
                )
            advance_total += remaining

        prior_rows = [p for p in payments if getattr(p, "year", None) == year and p.month < month]
        prior_tax = sum((Decimal(str(getattr(p, "income_tax_amount", 0) or 0)) for p in prior_rows), Decimal("0"))
        basic = Decimal(str(employee.basic_salary or 0)) if employee.employment_type == "salary" else Decimal("0")
        joined = getattr(employee, "joined_date", None)
        if isinstance(joined, datetime):
            joined = joined.date()
        gosi_registered = getattr(employee, "gosi_registration_date", None)
        if isinstance(gosi_registered, datetime):
            gosi_registered = gosi_registered.date()
        joined_for_social = gosi_registered or joined
        if housing_allowance is None:
            housing_allowance = getattr(employee, "allowances", Decimal("0")) or Decimal("0")
        amounts = compute_payroll_amounts(
            basic,
            basic,
            country,
            payroll_date=payroll_date,
            allowances=allow,
            deductions=ded,
            advance_deduction_total=advance_total,
            is_national=bool(getattr(employee, "is_national", False)),
            joined_date=joined_for_social,
            pension_enabled=pension_enabled,
            housing_allowance=housing_allowance,
            prior_tax_withheld=prior_tax,
            tax_period_index=len(prior_rows) + 1,
        )
        rows.append(
            {
                "employee": employee,
                "gross": amounts["gross"],
                "deductions": ded,
                "withholding": amounts["withholding_total"],
                "advances": amounts["advances_deducted"],
                "net": amounts["net_salary"],
                "unpayable": amounts["unpayable"],
                "already_processed": any(p.month == month and p.year == year for p in payments),
            }
        )
    return rows


@payroll_bp.route("/employees")
@login_required
@permission_required("manage_payroll")
def employees_list():
    tid = get_active_tenant_id(current_user)
    scoped_branch_id = branch_scope_id()
    employees = PayrollService.list_employees(tid, scoped_branch_id)
    return render_template(
        "payroll/employees.html",
        employees=employees,
        show_branch_columns=should_show_all_branch_columns(current_user),
        national_flag_default=_national_flag_default(tid),
    )


@payroll_bp.route("/employees/add", methods=["GET", "POST"])
@login_required
@permission_required("manage_payroll")
def add_employee():
    scoped_branch_id = branch_scope_id()
    tid = get_active_tenant_id(current_user)
    # The same form serves creation and editing: /employees/add?edit=<id>.
    edit_id = request.args.get("edit", type=int) or request.form.get("employee_id", type=int)
    employee = db.session.get(Employee, edit_id) if edit_id else None
    national_default = _national_flag_default(tid)
    if employee is not None:
        try:
            _assert_employee_scope(employee, scoped_branch_id, tid)
        except ValueError as e:
            flash(safe_error(e, context=__name__), "danger")
            return redirect(url_for("payroll.employees_list"))

    if request.method == "POST":
        try:
            if not request.form.get("name"):
                raise ValueError(gettext("اسم الموظف مطلوب."))
            form_branch_id = request.form.get("branch_id", type=int)
            if form_branch_id:
                _assert_branch_scope(form_branch_id, scoped_branch_id, tid)
            elif scoped_branch_id is not None:
                raise ValueError(gettext("لا يمكنك ربط الموظف إلا بفرعك الحالي."))
            if employee is not None:
                _assert_employee_scope(employee, scoped_branch_id, tid)
                with atomic_transaction("payroll_update_employee"):
                    employee.name = request.form.get("name")
                    employee.name_ar = request.form.get("name_ar") or None
                    employee.phone = normalize_phone_optional(request.form.get("phone"))
                    employee.employment_type = request.form.get("employment_type", "salary")
                    if form_branch_id:
                        employee.branch_id = form_branch_id
                    employee.basic_salary = parse_decimal_field(request.form.get("basic_salary"), field="basic_salary")
                    employee.is_national = str(request.form.get("is_national") or "").lower() in (
                        "1",
                        "true",
                        "on",
                        "yes",
                    )
                    joined = request.form.get("joined_date")
                    if joined:
                        employee.joined_date = datetime.strptime(joined, "%Y-%m-%d")
                    db.session.flush()
                LoggingCore.log_audit("update", "employees", employee.id, {"name": employee.name})
                flash(gettext("تم تحديث الموظف بنجاح"), "success")
            else:
                form_data = request.form
                # An unchecked checkbox is absent from the POST. Where the
                # country profile says the flag is on by default (statutory
                # schemes covering every employee), absence is not an opt-out:
                # carry the profile default into the service input.
                if "is_national" not in form_data and "is_national_submitted" not in form_data and national_default:
                    form_data = request.form.copy()
                    form_data["is_national"] = "1"
                with atomic_transaction("payroll_add_employee"):
                    created = PayrollService.create_employee(form_data, actor_user=current_user)
                LoggingCore.log_audit("create", "employees", created.id, {"tenant_id": created.tenant_id})
                flash(gettext("تم إضافة الموظف بنجاح"), "success")
            return redirect(url_for("payroll.employees_list"))
        except Exception as e:
            flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")

    # Branch options are always scoped to the actor; on a validation error the
    # submitted values are handed back so the operator does not retype the form.
    branches = PayrollService.list_branch_options(tid, scoped_branch_id)
    return render_template(
        "payroll/add_employee.html",
        branches=branches,
        employee=employee,
        form_data=request.form,
        national_flag_default=national_default,
    )


@payroll_bp.route("/advances", methods=["GET", "POST"])
@login_required
@permission_required("manage_payroll")
def advances():
    if request.method == "POST":
        try:
            scoped_branch_id = branch_scope_id()
            tid = get_active_tenant_id(current_user)
            employee_id_str = request.form.get("employee_id")
            if not employee_id_str:
                raise ValueError(gettext("معرف الموظف مطلوب."))
            employee_id = int(employee_id_str)
            amount_str = request.form.get("amount")
            if not amount_str:
                raise ValueError(gettext("المبلغ مطلوب."))
            amount = parse_decimal_field(amount_str, field="amount")
            employee = db.session.get(Employee, employee_id)
            _assert_employee_scope(employee, scoped_branch_id, tid)
            with atomic_transaction("payroll_create_advance"):
                PayrollService.create_advance(
                    employee_id=employee_id,
                    amount=amount,
                    description=request.form.get("description"),
                    user_id=current_user.id,
                    actor_user=current_user,
                )
            flash(gettext("تم تسجيل السلفة بنجاح"), "success")
        except ValueError as e:
            flash(gettext(f"خطأ في البيانات: {safe_error(e, context=__name__)}"), "danger")
        except Exception as e:
            flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")

    scoped_branch_id = branch_scope_id()
    tid = get_active_tenant_id(current_user)
    employees, advance_list = PayrollService.advance_page_data(tid, scoped_branch_id)
    return render_template("payroll/advances.html", advances=advance_list, employees=employees)


@payroll_bp.route("/process", methods=["GET", "POST"])
@login_required
@permission_required("manage_payroll")
def process_payroll():
    scoped_branch_id = branch_scope_id()
    remit_result = None
    if request.method == "POST":
        # Remittance clears the statutory payables built by payroll runs.
        # It has its own confirmation and its own idempotency key per period.
        if "remit_liabilities" in request.form:
            try:
                if not request.form.get("confirm_remit"):
                    raise ValueError(gettext("يرجى تأكيد تحويل الاستقطاعات قبل المتابعة."))
                today = datetime.now()
                month = request.form.get("month", type=int) or today.month
                year = request.form.get("year", type=int) or today.year
                tid = get_active_tenant_id(current_user)
                with atomic_transaction("payroll_remit_liabilities"):
                    remit_result = PayrollService.remit_payroll_liabilities(
                        tid, month, year, current_user.id, branch_id=scoped_branch_id
                    )
                if remit_result["skipped"]:
                    flash(gettext("لا توجد التزامات مستحقة لهذه الفترة، أو تم تحويلها مسبقاً."), "info")
                else:
                    flash(gettext(f"تم تحويل استقطاعات {remit_result['period']} بنجاح."), "success")
            except ValueError as e:
                flash(gettext(f"خطأ في البيانات: {safe_error(e, context=__name__)}"), "danger")
            except Exception as e:
                flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
        # Posting payroll writes to the GL; require an explicit confirmation
        # after the operator has seen the computed-net preview.
        elif not request.form.get("confirm_payroll"):
            flash(gettext("يرجى مراجعة المعاينة وتأكيد الصرف قبل المتابعة."), "danger")
        elif "generate_branch" in request.form:
            try:
                branch_id_str = request.form.get("branch_id")
                if not branch_id_str:
                    raise ValueError(gettext("معرف الفرع مطلوب."))
                branch_id = int(branch_id_str)
                tid = get_active_tenant_id(current_user)
                _assert_branch_scope(branch_id, scoped_branch_id, tid)
                month_str = request.form.get("month")
                year_str = request.form.get("year")
                if not month_str or not year_str:
                    raise ValueError(gettext("الشهر والسنة مطلوبان."))
                month = int(month_str)
                year = int(year_str)
                with atomic_transaction("payroll_generate_branch"):
                    gen, skipped = PayrollService.generate_branch_payroll(branch_id, month, year, current_user.id)
                flash(
                    gettext(
                        f"تم توليد الرواتب بنجاح: {gen} موظف، وتم تخطي {skipped} (تمت معالجتهم سابقاً أو نظام مياومة)"
                    ),
                    "success",
                )
            except ValueError as e:
                flash(gettext(f"خطأ في البيانات: {safe_error(e, context=__name__)}"), "danger")
            except Exception as e:
                flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
        else:
            try:
                employee_id_str = request.form.get("employee_id")
                if not employee_id_str:
                    raise ValueError(gettext("معرف الموظف مطلوب."))
                employee_id = int(employee_id_str)
                tid = get_active_tenant_id(current_user)
                employee = db.session.get(Employee, employee_id)
                _assert_employee_scope(employee, scoped_branch_id, tid)
                with atomic_transaction("payroll_process"):
                    PayrollService.process_payroll(
                        employee_id=employee_id,
                        month=int(request.form.get("month") or 0),
                        year=int(request.form.get("year") or 0),
                        days_worked=parse_decimal_field(request.form.get("days_worked"), field="days_worked"),
                        allowances=parse_decimal_field(request.form.get("allowances"), field="allowances"),
                        deductions=parse_decimal_field(request.form.get("deductions"), field="deductions"),
                        user_id=current_user.id,
                        actor_user=current_user,
                        housing_allowance=parse_decimal_field(
                            request.form.get("housing_allowance"), field="housing_allowance"
                        ),
                    )
                flash(gettext("تم صرف الراتب بنجاح"), "success")
            except ValueError as e:
                flash(gettext(f"خطأ في البيانات: {safe_error(e, context=__name__)}"), "danger")
            except Exception as e:
                flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")

    tid = get_active_tenant_id(current_user)
    employees, branches, transactions = PayrollService.process_page_data(tid, scoped_branch_id)
    today = datetime.now()
    month = request.form.get("month", type=int) or today.month
    year = request.form.get("year", type=int) or today.year
    preview_allowances = parse_decimal_field(request.form.get("allowances"), default=Decimal("0"), field="allowances")
    preview_deductions = parse_decimal_field(request.form.get("deductions"), default=Decimal("0"), field="deductions")
    preview_rows = _payroll_preview_rows(
        employees,
        tid,
        month,
        year,
        allowances=preview_allowances,
        deductions=preview_deductions,
        housing_allowance=parse_decimal_field(request.form.get("housing_allowance"), field="housing_allowance"),
    )
    return render_template(
        "payroll/process.html",
        transactions=transactions,
        employees=employees,
        branches=branches,
        today=today,
        preview_rows=preview_rows,
        preview_month=month,
        preview_year=year,
        form_data=request.form,
        remit_result=remit_result,
    )


@payroll_bp.route("/slip/<int:id>")
@login_required
@permission_required("manage_payroll")
def salary_slip(**kwargs):
    record_id = kwargs.pop("id")
    tid = get_active_tenant_id(current_user)
    transaction = PayrollService.get_transaction_or_404(record_id, tid)
    scoped_branch_id = branch_scope_id()
    if scoped_branch_id is not None and transaction.branch_id != scoped_branch_id:
        return render_template("errors/403.html"), 403

    from services.print_service import PrintService

    ctx = PrintService._get_tenant_context(transaction.tenant_id or tid)
    ctx.update(PrintService._user_context())
    ctx["printed_at"] = datetime.now(UTC)
    return render_template("payroll/slip.html", slip=transaction, **ctx)


@payroll_bp.route("/statement/<int:id>")
@login_required
@permission_required("manage_payroll")
def statement(**kwargs):
    record_id = kwargs.pop("id")
    tid = get_active_tenant_id(current_user)
    employee = PayrollService.get_employee_or_404(record_id, tid)
    scoped_branch_id = branch_scope_id()
    if scoped_branch_id is not None and employee.branch_id != scoped_branch_id:
        return render_template("errors/403.html"), 403
    advance_list, payments = PayrollService.employee_statement_records(record_id, tid)

    history = []
    for a in advance_list:
        history.append(
            {
                "date": a.date,
                "type": gettext("سلفة"),
                "amount": -a.amount,
                "desc": a.description,
            }
        )
        # عند خصم (جزء من) السلفة من راتب لاحق، يظهر الراتب في الكشف
        # بصافيه المخصوم أصلًا — فنضيف قيد سداد موجبًا بالمبلغ المخصوم
        # وإلا احتُسبت السلفة مرتين (سلفة سالبة + راتب منقوص).
        deducted = float(a.deducted_amount or 0)
        if deducted > 0:
            deducted_on = a.fully_deducted_at.date() if a.fully_deducted_at else a.date
            history.append(
                {
                    "date": deducted_on,
                    "type": gettext("سداد سلفة"),
                    "amount": deducted,
                    "desc": gettext("خصم السلفة من الراتب"),
                }
            )
    for p in payments:
        history.append(
            {
                "date": p.payment_date,
                "type": gettext("راتب"),
                "amount": p.net_salary,
                "desc": gettext(f"راتب {p.month}/{p.year}"),
            }
        )

    history.sort(key=lambda x: x["date"])

    return render_template("payroll/statement.html", employee=employee, history=history)


@payroll_bp.route("/employees/<int:employee_id>/terminate", methods=["POST"])
@login_required
@permission_required("manage_payroll")
def terminate_employee(employee_id):
    scoped_branch_id = branch_scope_id()
    tid = get_active_tenant_id(current_user)
    employee = db.session.get(Employee, employee_id)
    try:
        _assert_employee_scope(employee, scoped_branch_id, tid)
        termination_date = request.form.get("termination_date") or date.today().isoformat()
        termination_reason = request.form.get("termination_reason", "")
        with atomic_transaction("payroll_terminate_employee"):
            result = PayrollService.process_termination(
                employee_id, termination_date, termination_reason, current_user.id
            )
        LoggingCore.log_audit(
            "terminate",
            "employees",
            employee_id,
            {
                "termination_date": result["termination_date"],
                "eosb_status": result["eosb_status"],
                "eosb_reason": result["eosb_reason"],
                "advances_cleared": str(result["advances_cleared"]),
            },
        )
        if result["eosb_status"] == "pending":
            flash(
                gettext("تم إنهاء خدمة الموظف، لكن مكافأة نهاية الخدمة بانتظار التسوية: ") + result["eosb_reason"],
                "warning",
            )
        else:
            flash(gettext("تم إنهاء خدمة الموظف وتسوية مكافأة نهاية الخدمة"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    except Exception as e:
        flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
    return redirect(url_for("payroll.employees_list"))


@payroll_bp.route("/employees/<int:employee_id>/reactivate", methods=["POST"])
@login_required
@permission_required("manage_payroll")
def reactivate_employee(employee_id):
    scoped_branch_id = branch_scope_id()
    tid = get_active_tenant_id(current_user)
    employee = db.session.get(Employee, employee_id)
    try:
        _assert_employee_scope(employee, scoped_branch_id, tid)
        with atomic_transaction("payroll_reactivate_employee"):
            result = PayrollService.reactivate_employee(employee_id, current_user.id)
        LoggingCore.log_audit("reactivate", "employees", employee_id, {"tenant_id": result["tenant_id"]})
        flash(gettext("تمت إعادة الموظف إلى الخدمة"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    except Exception as e:
        flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
    return redirect(url_for("payroll.employees_list"))
