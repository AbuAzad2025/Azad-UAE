import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import gettext
from flask_login import current_user, login_required

from extensions import db
from models import Cheque, GLAccount, GLJournalEntry, PaymentVault
from services.aging_analysis_service import AgingAnalysisService
from services.cash_flow_service import CashFlowService
from services.gl_posting import GlPostingError
from services.gl_service import GLService
from services.logging_core import LoggingCore
from services.print_service import PrintService
from utils.api_response import error_response, success_response
from utils.branching import get_accessible_branches, user_can_access_branch
from utils.currency_utils import get_system_default_currency, resolve_default_currency
from utils.db_safety import atomic_transaction
from utils.decorators import (
    branch_scope_id,
    finance_admin_required,
    permission_required,
    report_branch_scope_id,
)
from utils.error_messages import ErrorCategory, refuse, safe_error
from utils.feature_guards import install_feature_gate
from utils.gl_tenant import active_tenant_id
from utils.tenanting import get_active_tenant_id

ledger_bp = Blueprint("ledger", __name__, url_prefix="/ledger")

install_feature_gate(ledger_bp, "gl")

# Mirrors the posting tolerance in services/advanced_journal_manager.py and
# services.gl_posting.py. The manual-entry form enables Save at the same
# threshold, so what the browser accepts is what the server will post.
MANUAL_ENTRY_BALANCE_TOLERANCE = "0.001"


class ManualEntryFieldError(ValueError):
    """A form-field validation error whose message is safe to flash verbatim."""


def _effective_branch_id():
    scoped_branch_id = branch_scope_id()
    requested_branch_id_str = request.args.get("branch_id")
    requested_branch_id = None
    try:
        if requested_branch_id_str:
            requested_branch_id = int(requested_branch_id_str)
    except ValueError:
        requested_branch_id = None
    if scoped_branch_id is not None:
        return scoped_branch_id
    if requested_branch_id and user_can_access_branch(requested_branch_id, current_user):
        return requested_branch_id
    return None


@ledger_bp.route("/")
@login_required
@permission_required("view_ledger")
def index():
    accounts = GLService.list_active_accounts()
    return render_template(
        "ledger/index.html",
        accounts=accounts,
        selected_branch=_effective_branch_id(),
        branches=get_accessible_branches(current_user),
    )


@ledger_bp.route("/account/<int:account_id>")
@login_required
@permission_required("view_ledger")
def account_ledger(account_id):
    account = GLService.get_scoped_account_or_404(account_id)

    date_from = request.args.get("date_from", type=str)
    date_to = request.args.get("date_to", type=str)
    branch_id = _effective_branch_id()

    # Use GLService for optimized query with branch support
    result = GLService.get_account_statement(account_id, date_from, date_to, branch_id)

    branches = get_accessible_branches(current_user)

    return render_template(
        "ledger/account_ledger.html",
        account=account,
        transactions=result["transactions"],
        summary={
            "total_debit": result["total_debit"],
            "total_credit": result["total_credit"],
            "final_balance": result["closing_balance"],
            "opening_balance": result["opening_balance"],
        },
        branches=branches,
        selected_branch=branch_id,
        date_from=date_from,
        date_to=date_to,
    )


@ledger_bp.route("/trial-balance")
@login_required
@permission_required("view_ledger")
def trial_balance():
    date_from = request.args.get("date_from", type=str)
    date_to = request.args.get("date_to", type=str)
    branch_id = _effective_branch_id()

    result = GLService.get_trial_balance(date_from, date_to, branch_id)

    branches = get_accessible_branches(current_user)

    return render_template(
        "ledger/trial_balance.html",
        trial_balance=result["lines"],
        total_debit=result["total_debit"],
        total_credit=result["total_credit"],
        branches=branches,
        selected_branch=branch_id,
        date_from=date_from,
        date_to=date_to,
    )


@ledger_bp.route("/journal-entries")
@login_required
@permission_required("view_ledger")
def journal_entries():
    page = request.args.get("page", 1, type=int)
    branch_id = _effective_branch_id()
    pagination = GLService.paginate_journal_entries(branch_id=branch_id, page=page, per_page=50)
    branches = get_accessible_branches(current_user)
    return render_template(
        "ledger/journal_entries.html",
        entries=pagination.items,
        pagination=pagination,
        branches=branches,
        selected_branch=branch_id,
    )


@ledger_bp.route("/vat-report")
@login_required
@permission_required("view_ledger")
def vat_report():
    from models.tenant import Tenant
    from utils.tax_settings import is_tax_enabled
    from utils.tax_settings import vat_country as tenant_vat_country

    tenant = Tenant.get_current(user=current_user)
    if tenant and not is_tax_enabled(tenant.id):
        flash(
            gettext("الضريبة غير مفعّلة لهذه الشركة. فعّلها من إعدادات الضرائب إن لزم."),
            "info",
        )
        return redirect(url_for("ledger.index"))

    date_from = request.args.get("date_from", type=str)
    date_to = request.args.get("date_to", type=str)
    branch_id = _effective_branch_id()
    report = GLService.get_vat_report(date_from, date_to, branch_id)
    branches = get_accessible_branches(current_user)
    return render_template(
        "ledger/vat_report.html",
        report=report,
        branches=branches,
        selected_branch=branch_id,
        date_from=date_from,
        date_to=date_to,
        vat_country=tenant_vat_country(tenant.id if tenant else None),
    )


@ledger_bp.route("/periods", methods=["GET", "POST"])
@login_required
@permission_required("view_ledger")
def gl_periods():
    from datetime import datetime

    from utils.tenanting import require_active_tenant_id

    tenant_id = require_active_tenant_id()
    if request.method == "POST":
        if not current_user.has_permission("manage_ledger"):
            abort(403)
        year = request.form.get("year", type=int)
        month = request.form.get("month", type=int)
        action = request.form.get("action", "close")
        if not year or not month or not 1 <= month <= 12:
            flash(gettext("سنة أو شهر الفترة المحاسبية غير صالح."), "warning")
            return redirect(url_for("ledger.gl_periods"))
        if action != "close":
            # A fiscal-year closing entry moves the year's P&L into retained
            # earnings. Reopening any month of that year would put the result
            # back into the P&L without reversing the closing entry — a second
            # close would then double the retained earnings.
            from models.tenant import Tenant
            from services.gl_service import FiscalYearService

            tenant = db.session.get(Tenant, tenant_id)
            try:
                start_month = int(getattr(tenant, "fiscal_year_start", 1) or 1)
            except (TypeError, ValueError):
                start_month = 1
            if not 1 <= start_month <= 12:
                start_month = 1
            fiscal_year = year if month >= start_month else year - 1
            if FiscalYearService.has_posted_closing_entry(tenant_id, fiscal_year):
                flash(
                    gettext(
                        f"لا يمكن إعادة فتح الفترة: السنة المالية {fiscal_year} مُقفلة بقيد إقفال مرحّل. "
                        "عكس قيد الإقفال أولاً."
                    ),
                    "warning",
                )
                return redirect(url_for("ledger.gl_periods"))
        with atomic_transaction("update_gl_period"):
            period = GLService.get_gl_period(tenant_id, year, month)
            if not period:
                from models.gl import GLPeriod

                period = GLPeriod(tenant_id=tenant_id, year=year, month=month)
                db.session.add(period)
            period.is_closed = action == "close"
            period.closed_at = datetime.now(UTC) if period.is_closed else None
            period.closed_by = current_user.id if period.is_closed else None
        period_label = f"{year}/{month:02d}" if month is not None else str(year)
        if action == "close":
            flash(gettext(f"تم إقفال الفترة المحاسبية {period_label} بنجاح."), "success")
        else:
            flash(gettext(f"تم فتح الفترة المحاسبية {period_label} بنجاح."), "success")
        return redirect(url_for("ledger.gl_periods"))

    periods = GLService.list_gl_periods(tenant_id, limit=24)
    return render_template("ledger/periods.html", periods=periods, tenant_id=tenant_id)


@ledger_bp.route("/run-depreciation", methods=["POST"])
@login_required
@permission_required("manage_ledger")
def run_depreciation():
    from services.depreciation_service import DepreciationService
    from utils.tenanting import require_active_tenant_id

    tenant_id = require_active_tenant_id()
    year = request.form.get("year", type=int)
    month = request.form.get("month", type=int)
    with atomic_transaction("depreciation_run_monthly"):
        result = DepreciationService.run_monthly(tenant_id=tenant_id, period_year=year, period_month=month)
    if result["errors"]:
        flash(
            gettext(f"استهلاك: {result['posted']} أصل، أخطاء: {'; '.join(result['errors'][:3])}"),
            "warning",
        )
    else:
        flash(
            gettext(f"تم ترحيل استهلاك {result['posted']} أصل (تخطي {result['skipped']})."),
            "success",
        )
    return redirect(url_for("ledger.gl_periods"))


@ledger_bp.route("/fx-revaluation", methods=["POST"])
@login_required
@permission_required("manage_ledger")
def run_fx_revaluation():
    """Month-end unrealized FX revaluation for open foreign AR/AP.

    Real-work flow: at month end the accountant revalues open items to the
    current rate; settlement later unwinds the revaluation via
    revalue_*_at_settlement. This is the caller the revaluation service had
    none of.
    """
    from utils.tenanting import require_active_tenant_id

    tenant_id = require_active_tenant_id()
    from services.fx_revaluation_service import revaluate_open_items

    data = request.get_json(silent=True) or {}
    period_month = data.get("period_month") or request.form.get("period_month") or request.args.get("period_month")
    with atomic_transaction("fx_revaluation"):
        summary = revaluate_open_items(tenant_id=tenant_id, period_month=period_month)
        db.session.flush()
    return success_response(
        data={
            "period": summary.get("period"),
            "reversed_periods": summary.get("reversed_periods") or [],
            "ar_count": summary.get("ar_count", 0),
            "ap_count": summary.get("ap_count", 0),
            "ar_diff": float(summary.get("ar_diff") or 0),
            "ap_diff": float(summary.get("ap_diff") or 0),
            "entry_ids": summary.get("entry_ids") or [],
            "errors": summary.get("errors") or [],
            "skipped_existing_period": bool(summary.get("skipped_existing_period")),
        }
    )


@ledger_bp.route("/income-tax-accrual", methods=["POST"])
@login_required
@permission_required("manage_ledger")
def run_income_tax_accrual():
    """Accrue the corporate income-tax provision for a fiscal year.

    Idempotent per (tenant, fiscal_year): a second call for the same year
    returns the existing entry instead of double-accruing. ``taxable_profit``
    is optional — when omitted the FY accounting profit is used.
    """
    from utils.tenanting import require_active_tenant_id

    tenant_id = require_active_tenant_id()
    from services.income_tax_service import IncomeTaxService

    data = request.get_json(silent=True) or {}
    fiscal_year = data.get("fiscal_year") or request.form.get("fiscal_year", type=int)
    taxable_profit = data.get("taxable_profit")
    if taxable_profit is not None:
        from decimal import Decimal

        taxable_profit = Decimal(str(taxable_profit or 0))
    with atomic_transaction("income_tax_accrual"):
        result = IncomeTaxService.accrue(
            tenant_id,
            int(fiscal_year) if fiscal_year is not None else None,
            taxable_profit=taxable_profit,
            branch_id=_effective_branch_id(),
            user_id=current_user.id,
        )
        db.session.flush()
    tax = result.get("tax")
    return success_response(
        data={
            "already_accrued": bool(result.get("already_accrued")),
            "tax": float(tax) if tax is not None else None,
            "entry_id": result["entry"].id if result.get("entry") else None,
        }
    )


@ledger_bp.route("/zakat-accrual", methods=["POST"])
@login_required
@permission_required("manage_ledger")
def run_zakat_accrual():
    """Accrue the yearly zakat provision (enable_zakat tenants only).

    Idempotent per (tenant, fiscal_year) — same semantics as the income-tax
    accrual: a second call returns the existing entry instead of double-accruing.
    """
    from utils.tenanting import require_active_tenant_id

    tenant_id = require_active_tenant_id()
    from services.zakat_service import ZakatService

    data = request.get_json(silent=True) or {}
    fiscal_year = data.get("fiscal_year") or request.form.get("fiscal_year", type=int)
    if fiscal_year is None:
        return error_response(message="fiscal_year is required", status_code=400)
    with atomic_transaction("zakat_accrual"):
        result = ZakatService.accrue(
            tenant_id,
            int(fiscal_year),
            branch_id=_effective_branch_id(),
            user_id=current_user.id,
        )
        db.session.flush()
    zakat = result.get("zakat")
    estimate = result.get("estimate") or {}
    return success_response(
        data={
            "already_accrued": bool(result.get("already_accrued")),
            "zakat": float(zakat) if zakat is not None else None,
            "entry_id": result["entry"].id if result.get("entry") else None,
            "zakat_base": float(estimate["zakat_base"]) if estimate.get("zakat_base") is not None else None,
        }
    )


@ledger_bp.route("/income-statement")
@login_required
@permission_required("view_ledger")
def income_statement():
    from utils.tenanting import get_active_tenant_id

    tid = get_active_tenant_id(current_user)
    date_from = request.args.get("date_from", type=str)
    date_to = request.args.get("date_to", type=str)
    branch_id = _effective_branch_id()

    result = GLService.build_income_statement(tid, date_from, date_to, branch_id)

    return render_template(
        "ledger/income_statement.html",
        revenues=result["revenues"],
        expenses=result["expenses"],
        total_revenue=float(result["total_revenue"]),
        total_expense=float(result["total_expense"]),
        net_profit=float(result["net_profit"]),
        branches=get_accessible_branches(current_user),
        selected_branch=branch_id,
        date_from=date_from,
        date_to=date_to,
    )


@ledger_bp.route("/balance-sheet")
@login_required
@permission_required("view_ledger")
def balance_sheet():
    from utils.tenanting import get_active_tenant_id

    tid = get_active_tenant_id(current_user)
    branch_id = _effective_branch_id()
    date_to = request.args.get("date_to", type=str)

    result = GLService.build_balance_sheet(tid, branch_id, date_to)

    return render_template(
        "ledger/balance_sheet.html",
        assets=result["assets"],
        liabilities=result["liabilities"],
        equity=result["equity"],
        total_assets=float(result["total_assets"]),
        total_liabilities=float(result["total_liabilities"]),
        total_equity=float(result["total_equity"]),
        branches=get_accessible_branches(current_user),
        selected_branch=branch_id,
        date_to=date_to,
    )


@ledger_bp.route("/accounts-tree")
@login_required
@permission_required("view_ledger")
def accounts_tree():
    """عرض شجرة الحسابات"""
    from utils.tenanting import (
        get_active_tenant_id,
        is_platform_owner,
        require_active_tenant_id,
    )

    tenant_id = get_active_tenant_id()
    if tenant_id is None:
        if is_platform_owner() and GLService.count_active_tenants() == 0:
            flash(
                gettext("لا يوجد مستأجرون بعد. أنشئ شركة من لوحة المالك أولاً."),
                "warning",
            )
            return render_template("ledger/accounts_tree.html", accounts_tree=[])
        tenant_id = require_active_tenant_id()

    tree = GLService.get_accounts_tree(tenant_id=tenant_id)
    return render_template("ledger/accounts_tree.html", accounts_tree=tree)


@ledger_bp.route("/account/<int:account_id>/statement")
@login_required
@permission_required("view_ledger")
def account_statement(account_id):
    """كشف حساب تفصيلي - مع فلترة اختيارية حسب الفرع للعزل"""
    date_from = request.args.get("date_from", type=str)
    date_to = request.args.get("date_to", type=str)
    branch_id = _effective_branch_id()
    statement = GLService.get_account_statement(account_id, date_from, date_to, branch_id)
    if statement is None:
        # get_account_statement answers None for an account that does not exist.
        # Rendering it anyway handed the template a None and every statement page
        # opened on a stale id died with 'None' has no attribute 'account' - a 500
        # where the id simply does not resolve. Resolve the account first so the
        # tenant scoping is the same one account_ledger uses.
        GLService.get_scoped_account_or_404(account_id)
        abort(404)
    branches = get_accessible_branches(current_user)
    return render_template(
        "ledger/account_statement.html",
        statement=statement,
        date_from=date_from,
        date_to=date_to,
        branches=branches,
        selected_branch=branch_id,
    )


def _manual_entry_lines_from_form(form):
    """Parse repeated line_N_* fields into posting lines.

    The client counts every DOM row when it computes its totals, so stopping at
    the first empty account silently discarded every later row. A gap is now a
    validation error naming the field, which the route flashes back to the user.
    """
    indices = sorted({int(match.group(1)) for key in form if (match := re.fullmatch(r"line_(\d+)_account", key))})
    populated = [i for i in indices if (form.get(f"line_{i}_account") or "").strip()]
    if not populated:
        return []

    lines = []
    # Only trailing rows may be empty. An empty row before the last populated
    # one is a gap: the client would have counted it, the server cannot post it.
    for i in range(max(populated) + 1):
        account_code = (form.get(f"line_{i}_account") or "").strip()
        debit = form.get(f"line_{i}_debit") or ""
        credit = form.get(f"line_{i}_credit") or ""
        description = form.get(f"line_{i}_description", "")
        if not account_code:
            raise ManualEntryFieldError(
                gettext(f"خطأ في الحقل line_{i}_account: الحساب مطلوب للسطر {i + 1} قبل إدخال السطور التالية.")
            )
        try:
            debit_value = Decimal(debit.strip()) if debit.strip() else Decimal("0")
            credit_value = Decimal(credit.strip()) if credit.strip() else Decimal("0")
        except (ValueError, ArithmeticError, AttributeError):
            debit_value = Decimal("0")
            credit_value = Decimal("0")
        if debit_value > 0 or credit_value > 0:
            lines.append(
                {
                    "account_code": account_code,
                    "debit": debit_value,
                    "credit": credit_value,
                    "description": description,
                }
            )
    return lines


def _validate_and_post_manual_entry(entry, user):
    """Validate and post a draft within the caller's transaction."""
    from services.advanced_journal_manager import AdvancedJournalEntryManager

    entry_tenant_id = entry.tenant_id
    active_tenant_id = get_active_tenant_id(user)
    if entry_tenant_id is None or (active_tenant_id is not None and int(entry_tenant_id) != int(active_tenant_id)):
        raise ValueError("Journal entry tenant does not match the active tenant.")
    AdvancedJournalEntryManager.validate_entry(entry.id, validated_by=user.id, tenant_id=entry_tenant_id, commit=False)
    AdvancedJournalEntryManager.post_entry(entry.id, posted_by=user.id, tenant_id=entry_tenant_id, commit=False)
    LoggingCore.log_audit("create", "gl_journal_entries", entry.id)


@ledger_bp.route("/manual-entry", methods=["GET", "POST"])
@login_required
@permission_required("manage_ledger")
def manual_entry():
    """إضافة قيد يدوي"""
    if request.method == "POST":
        try:
            description = request.form.get("description")
            entry_date_raw = request.form.get("entry_date")
            notes = request.form.get("notes")

            entry_date: datetime | None = None
            if entry_date_raw:
                entry_date = datetime.strptime(entry_date_raw, "%Y-%m-%d")

            lines = _manual_entry_lines_from_form(request.form)

            try:
                requested_branch_id = int(request.form.get("branch_id") or 0) or None
                if branch_scope_id() is not None:
                    branch_id = branch_scope_id()
                elif requested_branch_id and user_can_access_branch(requested_branch_id, current_user):
                    branch_id = requested_branch_id
                else:
                    branch_id = getattr(current_user, "branch_id", None)
            except (ValueError, TypeError):
                branch_id = branch_scope_id() or getattr(current_user, "branch_id", None)
            with atomic_transaction("create_manual_entry"):
                entry = GLService.create_manual_entry(
                    description=description,
                    lines=lines,
                    entry_date=entry_date,
                    notes=notes,
                    created_by=current_user.id,
                    branch_id=branch_id,
                )
                _validate_and_post_manual_entry(entry, current_user)

            flash(gettext(f"✅ تم إنشاء القيد {entry.entry_number} بنجاح"), "success")
            return redirect(url_for("ledger.view_entry", entry_id=entry.id))

        except ManualEntryFieldError as e:
            # A named field error is the user's mistake, not a system failure:
            # show its translated message instead of hiding it behind a reference.
            refuse(e, context="ledger.manual_entry", category=ErrorCategory.VALIDATION)
        except ValueError as e:
            # A closed period or a refused amount carries an Arabic reason
            # written for the user; a crash reference would hide it.
            refuse(e, context="ledger.manual_entry", category=ErrorCategory.VALIDATION)
        except GlPostingError as e:
            # The posting gateway refuses with a readable Arabic reason (an
            # unbalanced entry, a header account, a closed period). It is a
            # GlPostingError - not a ValueError - so without this branch the
            # reason was buried under a generic "technical error" reference.
            refuse(e, context="ledger.manual_entry", category=ErrorCategory.BUSINESS)
        except Exception as e:
            flash(
                gettext(
                    f"❌ خطأ: {safe_error(e, context='ledger.manual_entry')}\n💡 تحقق من البيانات المدخلة وحاول مرة أخرى."
                ),
                "danger",
            )

    accounts = GLService.list_postable_accounts()
    accounts_json = [
        {
            "id": a.id,
            "code": a.code,
            "name_ar": a.name_ar,
            "name_en": a.name,
        }
        for a in accounts
    ]
    branches = get_accessible_branches(current_user)
    return render_template(
        "ledger/manual_entry.html",
        accounts=accounts,
        accounts_json=accounts_json,
        branches=branches,
        today=date.today(),
        journal_tolerance=MANUAL_ENTRY_BALANCE_TOLERANCE,
    )


@ledger_bp.route("/entry/<int:entry_id>")
@login_required
@permission_required("view_ledger")
def view_entry(entry_id):
    """عرض تفاصيل القيد"""
    entry = GLService.get_entry_or_404(entry_id)
    selected_branch_id = _effective_branch_id()
    if selected_branch_id is not None and entry.branch_id != selected_branch_id:
        return render_template("errors/403.html"), 403
    lines = entry.lines.all()

    return render_template("ledger/view_entry.html", entry=entry, lines=lines)


@ledger_bp.route("/entry/<int:entry_id>/reverse", methods=["POST"])
@login_required
@permission_required("manage_ledger")
def reverse_entry(entry_id):
    """عكس القيد"""
    try:
        entry = GLService.get_entry_or_404(entry_id)
        selected_branch_id = _effective_branch_id()
        if selected_branch_id is not None and entry.branch_id != selected_branch_id:
            return render_template("errors/403.html"), 403

        description = request.form.get("description")
        with atomic_transaction("reverse_entry"):
            reversed_entry = entry.reverse_entry(description)
            LoggingCore.log_audit(
                "create",
                "gl_journal_entries",
                reversed_entry.id,
                changes={"reversed_from": entry.entry_number},
            )

        flash(
            gettext(f"✅ تم عكس القيد بنجاح - القيد الجديد: {reversed_entry.entry_number}"),
            "success",
        )
        return redirect(url_for("ledger.view_entry", entry_id=reversed_entry.id))

    except ValueError as e:
        flash(gettext(f"❌ خطأ: {safe_error(e, context=__name__)}"), "danger")
        return redirect(url_for("ledger.view_entry", entry_id=entry_id))
    except Exception as e:
        flash(gettext(f"❌ خطأ: {safe_error(e, context=__name__)}"), "danger")
        return redirect(url_for("ledger.view_entry", entry_id=entry_id))


@ledger_bp.route("/api/accounts/search")
@login_required
@permission_required("view_ledger")
def api_search_accounts():
    """API للبحث عن الحسابات"""
    from services.gl_service import GLService

    query = request.args.get("q", "").strip()
    accounts = GLService.search_accounts(query)

    return success_response(
        data=[
            {
                "id": acc.id,
                "code": acc.code,
                "name": acc.name,
                "name_ar": acc.name_ar,
                "full_name": acc.full_name,
                "type": acc.type,
                "balance": float(acc.get_balance()),
            }
            for acc in accounts
        ]
    )


@ledger_bp.route("/api/calculate-journal-balance", methods=["POST"])
@login_required
@permission_required("view_ledger")
def api_calculate_journal_balance():
    """API لحساب توازن القيد اليدوي - Backend Calculation"""
    try:
        data = request.get_json(silent=True)
        if not data:
            return error_response(message="No data provided", status_code=400)

        lines = data.get("lines", [])

        total_debit = Decimal("0")
        total_credit = Decimal("0")

        for line in lines:
            debit = Decimal(str(line.get("debit", 0) or 0))
            credit = Decimal(str(line.get("credit", 0) or 0))
            total_debit += debit
            total_credit += credit

        from utils.balance_tolerance import balance_tolerance

        difference = abs(total_debit - total_credit)
        is_balanced = difference < balance_tolerance() and total_debit > 0 and total_credit > 0

        return success_response(
            data={
                "total_debit": float(total_debit),
                "total_credit": float(total_credit),
                "difference": float(difference),
                "is_balanced": is_balanced,
            }
        )
    except Exception as e:
        return error_response(message=safe_error(e, context="ledger.api"), status_code=400)


@ledger_bp.route("/cash-flow")
@login_required
@permission_required("view_ledger")
def cash_flow():
    """قائمة التدفقات النقدية"""
    today = date.today()
    default_start = (today - timedelta(days=30)).strftime("%Y-%m-%d")
    default_end = today.strftime("%Y-%m-%d")

    date_from = request.args.get("date_from", default_start, type=str)
    date_to = request.args.get("date_to", default_end, type=str)
    branch_id = _effective_branch_id()

    try:
        # Pass the caller's tenant explicitly so the service can never fall
        # back to an unscoped aggregation across every company.
        report = CashFlowService.generate_cash_flow(
            date_from,
            date_to,
            branch_id=branch_id,
            tenant_id=get_active_tenant_id(current_user),
        )

        return render_template(
            "ledger/cash_flow.html",
            report=report,
            date_from=date_from,
            date_to=date_to,
            branches=get_accessible_branches(current_user),
            selected_branch=branch_id,
        )
    except Exception as e:
        flash(
            gettext(
                f"❌ فشل إنشاء قائمة التدفقات: {safe_error(e, context='ledger.cash_flow')}\n💡 تحقق من الفترة المحددة وحاول مرة أخرى."
            ),
            "danger",
        )
        return redirect(url_for("ledger.index"))


@ledger_bp.route("/aging-analysis")
@login_required
@permission_required("view_ledger")
def aging_analysis():
    """تحليل عمر الذمم"""
    analysis_type = request.args.get("type", "receivables", type=str)  # receivables or payables
    as_of_date = request.args.get("as_of_date", type=str)
    branch_id = _effective_branch_id()
    tenant_id = get_active_tenant_id(current_user)

    try:
        if analysis_type == "receivables":
            report = AgingAnalysisService.get_receivables_aging(as_of_date, branch_id=branch_id, tenant_id=tenant_id)
            title = gettext("تحليل عمر الذمم المدينة")
            gl_verify = AgingAnalysisService.verify_receivables_with_gl(
                as_of_date, branch_id=branch_id, tenant_id=tenant_id
            )
        else:
            report = AgingAnalysisService.get_payables_aging(as_of_date, branch_id=branch_id, tenant_id=tenant_id)
            title = gettext("تحليل عمر الذمم الدائنة")
            gl_verify = AgingAnalysisService.verify_payables_with_gl(
                as_of_date, branch_id=branch_id, tenant_id=tenant_id
            )

        return render_template(
            "ledger/aging_analysis.html",
            report=report,
            analysis_type=analysis_type,
            title=title,
            gl_verify=gl_verify,
            as_of_date=as_of_date or date.today().strftime("%Y-%m-%d"),
            branches=get_accessible_branches(current_user),
            selected_branch=branch_id,
        )
    except Exception as e:
        flash(
            gettext(
                f"❌ فشل إنشاء تحليل الأعمار: {safe_error(e, context='ledger.ageing')}\n💡 تحقق من البيانات وحاول مرة أخرى."
            ),
            "danger",
        )
        return redirect(url_for("ledger.index"))


@ledger_bp.route("/aging-analysis/export")
@login_required
@permission_required("view_ledger")
def aging_analysis_export():
    """تصدير تحليل عمر الذمم كملف PDF حقيقي."""
    analysis_type = request.args.get("type", "payables", type=str)
    as_of_date = request.args.get("as_of_date", type=str)
    branch_id = _effective_branch_id()
    tenant_id = get_active_tenant_id(current_user)

    if analysis_type not in ("receivables", "payables"):
        flash(gettext("نوع التحليل غير صالح."), "danger")
        return redirect(url_for("ledger.aging_analysis"))

    try:
        if analysis_type == "receivables":
            report = AgingAnalysisService.get_receivables_aging(as_of_date, branch_id=branch_id)
            title = gettext("تحليل عمر الذمم المدينة")
            gl_verify = AgingAnalysisService.verify_receivables_with_gl(
                as_of_date, branch_id=branch_id, tenant_id=tenant_id
            )
        else:
            report = AgingAnalysisService.get_payables_aging(as_of_date, branch_id=branch_id)
            title = gettext("تحليل عمر الذمم الدائنة")
            gl_verify = AgingAnalysisService.verify_payables_with_gl(
                as_of_date, branch_id=branch_id, tenant_id=tenant_id
            )

        context = {
            "report": report,
            "analysis_type": analysis_type,
            "title": title,
            "gl_verify": gl_verify,
            "as_of_date": as_of_date or date.today().strftime("%Y-%m-%d"),
            "selected_branch": branch_id,
        }
        pdf_bytes = PrintService.render_pdf(
            "ledger/aging_analysis_pdf.html",
            extra_context=context,
            filename=f"aging_analysis_{analysis_type}_{as_of_date or date.today().strftime('%Y%m%d')}.pdf",
        )
        from flask import Response

        return Response(
            pdf_bytes,
            mimetype="application/pdf",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=aging_analysis_{analysis_type}_"
                    f"{as_of_date or date.today().strftime('%Y%m%d')}.pdf"
                )
            },
        )
    except Exception as e:
        current_app.logger.error("Aging analysis PDF export failed: %s", e)
        flash(
            gettext(f"❌ فشل تصدير PDF: {safe_error(e, context='ledger.pdf_export')}\n💡 حاول مرة أخرى."),
            "danger",
        )
        return redirect(url_for("ledger.aging_analysis", type=analysis_type, as_of_date=as_of_date))


@ledger_bp.route("/admin-dashboard")
@login_required
@finance_admin_required
def admin_dashboard():
    """لوحة تحكم شاملة لدفتر الأستاذ"""
    from utils.gl_tenant import gl_account_query, gl_entry_query, scoped_model_query
    from utils.tenanting import tenant_query

    def _accounts():
        return gl_account_query()

    def _entries():
        return gl_entry_query()

    total_accounts = _accounts().count()
    active_accounts = _accounts().filter_by(is_active=True).count()
    total_entries = _entries().count()
    posted_entries = _entries().filter_by(status="posted").count()

    from services.gl_service import GLService

    _all_balances = GLService.get_all_account_balances()

    cash_accounts = _accounts().filter(GLAccount.code.like("11%")).all()
    total_cash = sum(_all_balances.get(a.id, 0) for a in cash_accounts)

    recent_entries = _entries().order_by(GLJournalEntry.created_at.desc()).limit(10).all()

    high_balance_accounts = []
    for account in _accounts().filter_by(is_active=True, is_header=False).all():
        balance = _all_balances.get(account.id, 0)
        if abs(balance) > 1000:
            high_balance_accounts.append({"account": account, "balance": balance})

    high_balance_accounts.sort(key=lambda x: abs(x["balance"]), reverse=True)

    total_cheques = tenant_query(Cheque).count()
    pending_cheques = tenant_query(Cheque).filter_by(status="pending").count()
    cleared_cheques = tenant_query(Cheque).filter_by(status="cleared").count()

    total_vaults = scoped_model_query(PaymentVault).count()
    active_vaults = scoped_model_query(PaymentVault).filter_by(is_locked=False).count()

    return render_template(
        "admin/ledger/dashboard.html",
        total_accounts=total_accounts,
        active_accounts=active_accounts,
        total_entries=total_entries,
        posted_entries=posted_entries,
        total_cash=total_cash,
        recent_entries=recent_entries,
        high_balance_accounts=high_balance_accounts[:10],
        total_cheques=total_cheques,
        pending_cheques=pending_cheques,
        cleared_cheques=cleared_cheques,
        total_vaults=total_vaults,
        active_vaults=active_vaults,
    )


@ledger_bp.route("/admin-accounts")
@login_required
@finance_admin_required
def admin_accounts():
    """إدارة الحسابات المحاسبية"""
    from utils.gl_tenant import gl_account_query

    accounts = gl_account_query().order_by(GLAccount.code).all()
    return render_template("admin/ledger/accounts.html", accounts=accounts)


@ledger_bp.route("/admin-accounts/add", methods=["GET", "POST"])
@login_required
@finance_admin_required
def admin_add_account():
    """إضافة حساب محاسبي جديد"""
    from utils.gl_tenant import active_tenant_id, gl_account_query

    if request.method == "POST":
        try:
            try:
                default_currency = resolve_default_currency()
            except Exception:
                default_currency = get_system_default_currency()
            code = request.form.get("code")
            name = request.form.get("name")
            name_ar = request.form.get("name_ar")
            account_type = request.form.get("type")
            parent_id = request.form.get("parent_id") or None
            currency = request.form.get("currency") or default_currency
            is_header = bool(request.form.get("is_header"))
            description = request.form.get("description")
            bank_name = request.form.get("bank_name")
            bank_account_number = request.form.get("bank_account_number")
            bank_iban = request.form.get("bank_iban")
            bank_swift_code = request.form.get("bank_swift_code")

            existing = gl_account_query().filter_by(code=code).first()
            if existing:
                flash(
                    gettext("⚠️ كود الحساب موجود مسبقاً.\n💡 استخدم كود فريد أو اختر كود آخر."),
                    "danger",
                )
                return redirect(url_for("ledger.admin_add_account"))

            level = 0
            if parent_id:
                parent = gl_account_query().filter_by(id=parent_id).first()
                level = parent.level + 1 if parent else 0

            account = GLAccount(
                code=code,
                name=name,
                name_ar=name_ar,
                type=account_type,
                parent_id=parent_id,
                currency=currency,
                is_header=is_header,
                level=level,
                description=description,
                tenant_id=active_tenant_id(),
                bank_name=bank_name,
                bank_account_number=bank_account_number,
                bank_iban=bank_iban,
                bank_swift_code=bank_swift_code,
            )

            with atomic_transaction("create_gl_account"):
                db.session.add(account)
            LoggingCore.log_audit("create", "gl_accounts", account.id)
            flash(gettext(f"✅ تم إنشاء الحساب {account.full_name} بنجاح"), "success")
            return redirect(url_for("ledger.admin_accounts"))

        except Exception as e:
            flash(
                gettext(
                    f"❌ خطأ: {safe_error(e, context='ledger.manual_entry')}\n💡 تحقق من البيانات المدخلة وحاول مرة أخرى."
                ),
                "danger",
            )

    parent_accounts = gl_account_query().filter_by(is_header=True).order_by(GLAccount.code).all()
    return render_template("admin/ledger/add_account.html", parent_accounts=parent_accounts)


@ledger_bp.route("/admin-vaults")
@login_required
@finance_admin_required
def admin_vaults():
    """إدارة الصناديق والمحافظ"""
    from utils.gl_tenant import scoped_model_query

    vaults = scoped_model_query(PaymentVault).all()
    return render_template("admin/ledger/vaults.html", vaults=vaults)


@ledger_bp.route("/admin-journals")
@login_required
@finance_admin_required
def admin_journals():
    """إدارة القيود المحاسبية"""
    from utils.gl_tenant import gl_entry_query

    page = request.args.get("page", 1, type=int)
    per_page = 20

    base_query = gl_entry_query()
    posted_count = base_query.filter(GLJournalEntry.is_posted.is_(True)).count()
    draft_count = base_query.filter(GLJournalEntry.is_posted.is_(False)).count()
    reversed_count = base_query.filter(GLJournalEntry.is_reversed.is_(True)).count()
    entries = base_query.order_by(GLJournalEntry.created_at.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    return render_template(
        "admin/ledger/journals.html",
        entries=entries,
        posted_count=posted_count,
        draft_count=draft_count,
        reversed_count=reversed_count,
    )


@ledger_bp.route("/admin-reports")
@login_required
@finance_admin_required
def admin_reports():
    """التقارير المالية المتقدمة"""
    return render_template("admin/ledger/reports.html")


@ledger_bp.route("/admin-trial-balance")
@login_required
@finance_admin_required
def admin_trial_balance():
    """ميزان المراجعة"""
    date_from_raw = request.args.get("date_from", date.today().strftime("%Y-%m-%d"))
    date_to_raw = request.args.get("date_to", date.today().strftime("%Y-%m-%d"))

    try:
        date_from = datetime.strptime(date_from_raw, "%Y-%m-%d").date()
        date_to = datetime.strptime(date_to_raw, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        current_app.logger.warning("Invalid date format in trial balance, falling back to today")
        date_from = date_to = date.today()

    from services.gl_service import GLService
    from utils.gl_tenant import gl_account_query

    accounts = gl_account_query().filter_by(is_active=True, is_header=False).order_by(GLAccount.code).all()
    _all_balances = GLService.get_all_account_balances(start_date=date_from, end_date=date_to)
    trial_balance_data = []

    total_debit = total_credit = 0

    for account in accounts:
        balance = _all_balances.get(account.id, 0)
        if balance != 0:
            trial_balance_data.append(
                {
                    "account": account,
                    "debit": balance if balance > 0 else 0,
                    "credit": abs(balance) if balance < 0 else 0,
                }
            )
            total_debit += balance if balance > 0 else 0
            total_credit += abs(balance) if balance < 0 else 0

    return render_template(
        "admin/ledger/trial_balance.html",
        trial_balance_data=trial_balance_data,
        total_debit=total_debit,
        total_credit=total_credit,
        date_from=date_from,
        date_to=date_to,
    )


@ledger_bp.route("/admin-balance-sheet")
@login_required
@finance_admin_required
def admin_balance_sheet():
    """الميزانية العمومية"""
    as_of_date_raw = request.args.get("as_of_date", date.today().strftime("%Y-%m-%d"))

    try:
        as_of_date = datetime.strptime(as_of_date_raw, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        current_app.logger.warning("Invalid date format in balance sheet, falling back to today")
        as_of_date = date.today()

    from services.gl_service import GLService
    from utils.gl_tenant import gl_account_query

    _all_balances = GLService.get_all_account_balances(as_of_date=as_of_date)

    assets = gl_account_query().filter_by(type="asset", is_active=True, is_header=False).order_by(GLAccount.code).all()
    assets_total = sum(_all_balances.get(a.id, 0) for a in assets)

    liabilities = (
        gl_account_query().filter_by(type="liability", is_active=True, is_header=False).order_by(GLAccount.code).all()
    )
    liabilities_total = sum(abs(_all_balances.get(a.id, 0)) for a in liabilities)

    equity = gl_account_query().filter_by(type="equity", is_active=True, is_header=False).order_by(GLAccount.code).all()
    equity_total = sum(abs(_all_balances.get(a.id, 0)) for a in equity)

    return render_template(
        "admin/ledger/balance_sheet.html",
        assets=assets,
        assets_total=assets_total,
        liabilities=liabilities,
        liabilities_total=liabilities_total,
        equity=equity,
        equity_total=equity_total,
        as_of_date=as_of_date,
    )


@ledger_bp.route("/budget-vs-actual")
@login_required
@permission_required("view_ledger")
def budget_vs_actual():
    """Budget vs Actual Report - compares budgeted amounts with GL actuals"""
    from services.gl_service import GLService
    from utils.tenanting import require_active_tenant_id

    tenant_id = require_active_tenant_id()
    branch_id = _effective_branch_id()

    # Get active budgets
    budgets = GLService.list_active_budgets(tenant_id, branch_id=branch_id)

    with atomic_transaction("budget_update_actuals"):
        for budget in budgets:
            # Update actuals from GL
            budget.update_actuals()

    budget_data = []
    for budget in budgets:
        lines_data = []
        for line in budget.lines:
            lines_data.append(
                {
                    "account": line.account,
                    "budgeted": float(line.budgeted_amount or 0),
                    "actual": float(line.actual_amount or 0),
                    "variance": float(line.variance or 0),
                    "variance_pct": float(line.variance_percentage or 0),
                    "status": line.variance_status,
                    "status_ar": line.variance_status_ar,
                }
            )

        budget_data.append(
            {
                "budget": budget,
                "lines": lines_data,
                "total_budgeted": float(budget.total_budgeted or 0),
                "total_actual": float(budget.total_actual or 0),
                "total_variance": float(budget.total_variance or 0),
                "variance_pct": float(budget.variance_percentage or 0),
            }
        )

    return render_template(
        "ledger/budget_vs_actual.html",
        budgets=budget_data,
        branches=get_accessible_branches(current_user),
        selected_branch=branch_id,
    )


@ledger_bp.route("/admin-income-statement")
@login_required
@finance_admin_required
def admin_income_statement():
    """قائمة الدخل"""
    date_from_raw = request.args.get("date_from", (date.today() - timedelta(days=30)).strftime("%Y-%m-%d"))
    date_to_raw = request.args.get("date_to", date.today().strftime("%Y-%m-%d"))

    try:
        date_from = datetime.strptime(date_from_raw, "%Y-%m-%d").date()
        date_to = datetime.strptime(date_to_raw, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        current_app.logger.warning("Invalid date format in income statement, falling back to defaults")
        date_from = date.today() - timedelta(days=30)
        date_to = date.today()

    # Use the same builder as /ledger/income-statement: the old abs()-on-revenue
    # totals disagreed with the shared statement template and hid ordinary
    # revenue rows. The template now reads revenues/expenses/net_profit.
    scoped_branch_id = report_branch_scope_id()
    requested_branch_id = request.args.get("branch_id", type=int)
    if scoped_branch_id is not None:
        branch_id = scoped_branch_id
    elif requested_branch_id is not None and user_can_access_branch(requested_branch_id, current_user):
        branch_id = requested_branch_id
    else:
        branch_id = None

    result = GLService.build_income_statement(active_tenant_id(), date_from, date_to, branch_id)

    return render_template(
        "admin/ledger/income_statement.html",
        revenues=result["revenues"],
        expenses=result["expenses"],
        total_revenue=float(result["total_revenue"]),
        total_expense=float(result["total_expense"]),
        net_profit=float(result["net_profit"]),
        branches=get_accessible_branches(current_user),
        selected_branch=branch_id,
        date_from=date_from,
        date_to=date_to,
    )


@ledger_bp.route("/admin-settings", methods=["GET", "POST"])
@login_required
@finance_admin_required
def admin_settings():
    """إعدادات النظام المحاسبي"""
    if request.method == "POST":
        from utils.ledger_settings import save_ledger_settings

        saved = save_ledger_settings(request.form)
        flash(gettext("تم حفظ الإعدادات: %(n)d حقلاً.", n=saved), "success")
        return redirect(url_for("ledger.admin_settings"))
    return render_template("admin/ledger/settings.html")


@ledger_bp.route("/close-fiscal-year", methods=["POST"])
@login_required
@permission_required("admin")
def close_fiscal_year():
    """إغلاق السنة المالية — ينشئ قيد إغلاق وينقل أرباح المرحلة لحساب retained earnings."""
    from services.gl_service import FiscalYearService
    from utils.tenanting import get_active_tenant_id

    tenant_id = get_active_tenant_id(current_user)
    if not tenant_id:
        flash(gettext("يجب تحديد المستأجر."), "danger")
        return redirect(url_for("ledger.index"))

    fiscal_year = request.form.get("fiscal_year", type=int)
    if not fiscal_year:
        flash(gettext("يجب إدخال السنة المالية."), "danger")
        return redirect(url_for("ledger.trial_balance"))

    try:
        with atomic_transaction("fiscal_year_close"):
            closing_entry = FiscalYearService.close_fiscal_year(
                tenant_id=tenant_id,
                fiscal_year=fiscal_year,
                user_id=current_user.id,
            )
        flash(
            gettext(f"تم إغلاق السنة المالية {fiscal_year} بنجاح. القيد: {closing_entry.entry_number}"),
            "success",
        )
    except ValueError as exc:
        flash(safe_error(exc, context=__name__), "warning")
    except Exception:
        current_app.logger.exception("Fiscal year close failed")
        flash(gettext("فشل إغلاق السنة المالية."), "danger")

    return redirect(url_for("ledger.trial_balance"))


@ledger_bp.route("/fiscal-year-preview")
@login_required
@permission_required("admin")
def fiscal_year_preview():
    """معاينة إغلاق السنة المالية — يعرض الأرصدة قبل الإغلاق."""
    from services.gl_service import FiscalYearService
    from utils.tenanting import get_active_tenant_id

    tenant_id = get_active_tenant_id(current_user)
    if not tenant_id:
        return error_response(message="tenant required", status_code=400)

    fiscal_year = request.args.get("fiscal_year", type=int)
    if not fiscal_year:
        return error_response(message="fiscal_year required", status_code=400)

    try:
        preview = FiscalYearService.calculate_pl_balance(tenant_id, fiscal_year)
        return success_response(
            data={
                "fiscal_year": fiscal_year,
                "total_revenue": str(preview["total_revenue"]),
                "total_expense": str(preview["total_expense"]),
                "net_income": str(preview["net_income"]),
                "line_count": len(preview["lines"]),
            }
        )
    except Exception as exc:
        return error_response(message=safe_error(exc, context="ledger.api"), status_code=400)
