from datetime import UTC, date, datetime
from decimal import Decimal

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import gettext
from flask_login import current_user, login_required

from extensions import db, limiter
from models import Expense, ExpenseCategory
from services.cheque_service import ChequeService, process_cheque_issue
from services.currency_service import CurrencyService
from services.exchange_rate_service import ExchangeRateService
from services.expense_service import ExpenseService
from services.gl_posting import GlPostingError, post_or_fail
from services.gl_service import GLService
from services.logging_core import LoggingCore
from utils.api_response import error_response, success_response
from utils.branching import should_show_all_branch_columns
from utils.currency_utils import convert_and_quantize_aed, get_system_default_currency, resolve_default_currency
from utils.db_safety import atomic_transaction
from utils.decorators import branch_scope_id, permission_required
from utils.error_messages import ErrorCategory, ErrorMessages, refuse
from utils.feature_guards import install_feature_gate
from utils.gl_reference_types import GLRef
from utils.helpers import generate_number
from utils.tenanting import (
    get_active_tenant_id,
    require_active_tenant_id,
    tenant_get_or_404,
    tenant_query,
)

expenses_bp = Blueprint("expenses", __name__, url_prefix="/expenses")
install_feature_gate(expenses_bp, "expenses")


def _expense_in_scope(expense):
    scoped_branch_id = branch_scope_id()
    return scoped_branch_id is None or expense.branch_id == scoped_branch_id


def _resolve_transaction_rate(currency, user_rate=None):
    from utils.currency_utils import resolve_tenant_base_currency
    from utils.tenanting import get_active_tenant_id

    base = resolve_tenant_base_currency(tenant_id=get_active_tenant_id(current_user))
    # The create form's rate field is read-only and defaults to 1.000000; a
    # leftover 1 for a foreign currency means the lookup never landed, not a
    # manual override — resolve a real rate instead of converting at parity.
    if user_rate is not None and str(currency).upper() != str(base).upper():
        try:
            parsed_rate = Decimal(str(user_rate))
        except Exception:
            parsed_rate = None
        if parsed_rate == Decimal("1"):
            user_rate = None
    rate_info = ExchangeRateService.resolve_exchange_rate_for_transaction(
        currency,
        base,
        user_rate=user_rate,
    )
    if rate_info.get("rate_mode") == "needs_input" or not rate_info.get("rate"):
        raise ValueError(
            gettext(
                "⚠️ سعر الصرف غير متوفر.\n"
                "💡 أدخل سعراً في حقل «سعر الصرف» بالمستند، "
                "أو أضِف سعراً يدوياً من إعدادات المالك ← أسعار الصرف."
            )
        )
    return Decimal(str(rate_info["rate"]))


def _build_expense_gl_lines(expense, tenant_id):
    from services.gl_service import GLService

    misc_expense_account = GLService.get_account_code_for_concept("MISC_EXPENSE", tenant_id=tenant_id)
    category = expense.category
    expense_account = category.gl_account_code if category and category.gl_account_code else misc_expense_account
    expense_concept = None if category and category.gl_account_code else "MISC_EXPENSE"

    tid = tenant_id
    acc_check = ExpenseService.find_gl_account(expense_account, tid)
    if acc_check and acc_check.is_header:
        expense_account = misc_expense_account
        expense_concept = "MISC_EXPENSE"
    if expense.payment_method == "cheque":
        payment_account = GLService.get_account_code_for_concept("DEFERRED_CHEQUES_PAYABLE", tenant_id=tid)
        payment_concept = "DEFERRED_CHEQUES_PAYABLE"
    else:
        payment_account = GLService.get_payment_credit_account(
            expense.payment_method,
            branch_id=expense.branch_id,
            tenant_id=tid,
        )
        payment_concept = GLService.get_payment_credit_concept(expense.payment_method)

    wht_amount = Decimal(str(expense.wht_amount or 0))
    gross_amount = Decimal(str(expense.amount))
    if not wht_amount.is_finite() or wht_amount < 0 or wht_amount > gross_amount:
        raise ValueError(gettext("نسبة أو مبلغ ضريبة الاستقطاع غير صالح."))
    net_payment = gross_amount - wht_amount

    lines = [
        {
            "account": expense_account,
            "concept_code": expense_concept,
            "explicit_account_allowed": expense_concept is None,
            "debit": expense.amount,
            "description": expense.description or "",
        }
    ]
    if net_payment > 0:
        lines.append(
            {
                "account": payment_account,
                "concept_code": payment_concept,
                "credit": net_payment,
                "description": gettext(f"دفع {expense.payment_method}"),
            }
        )
    if wht_amount > 0:
        lines.append(
            {
                "account": GLService.get_account_code_for_concept("WITHHOLDING_TAX_PAYABLE", tenant_id=tid),
                "concept_code": "WITHHOLDING_TAX_PAYABLE",
                "credit": wht_amount,
                "description": gettext(f"ضريبة استقطاع (WHT) — {expense.description or ''}"),
            }
        )
    return lines


@expenses_bp.route("/")
@login_required
@permission_required("manage_expenses")
def index():
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)
    category_id = request.args.get("category", type=int)

    query = tenant_query(Expense).filter_by(status="confirmed")

    from sqlalchemy import select

    from models import ArchivedRecord
    from utils.tenanting import get_active_tenant_id

    _tid = get_active_tenant_id(current_user)
    archived_filters = [ArchivedRecord.table_name == "expenses"]
    if _tid is not None:
        archived_filters.append(ArchivedRecord.tenant_id == _tid)
    archived_expenses = select(ArchivedRecord.record_id).filter(*archived_filters).scalar_subquery()
    query = query.filter(~Expense.id.in_(archived_expenses))

    if category_id:
        query = query.filter_by(category_id=category_id)
    from utils.decorators import branch_scope_id

    branch_id = branch_scope_id()
    if branch_id is not None:
        query = query.filter(Expense.branch_id == branch_id)
    pagination = query.order_by(Expense.expense_date.desc()).paginate(page=page, per_page=per_page, error_out=False)

    expense_categories = tenant_query(ExpenseCategory).filter_by(is_active=True).all()

    return render_template(
        "expenses/index.html",
        expenses=pagination.items,
        pagination=pagination,
        categories=expense_categories,
        show_branch_columns=should_show_all_branch_columns(current_user),
    )


@expenses_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("manage_expenses")
@limiter.limit("10 per minute", methods=["POST"])
def create():
    if request.method == "POST":
        try:
            expense_branch_id = (
            request.form.get("branch_id", type=int)
            or branch_scope_id()
            or getattr(current_user, "branch_id", None)
        )
            tenant_id = require_active_tenant_id(current_user)
            expense_number = generate_number(
                "EXP",
                Expense,
                "expense_number",
                branch_id=expense_branch_id,
                tenant_id=tenant_id,
            )

            try:
                default_currency = resolve_default_currency()
            except Exception:
                default_currency = get_system_default_currency()
            currency = request.form.get("currency") or default_currency
            user_exchange_rate = request.form.get("exchange_rate", type=float)

            exchange_rate = _resolve_transaction_rate(currency, user_exchange_rate)

            amount_str = request.form.get("amount")
            if not amount_str:
                raise ValueError(gettext("المبلغ مطلوب."))
            amount = Decimal(str(amount_str))

            expense_date_str = request.form.get("expense_date")
            expense_date_obj = None
            if expense_date_str:
                try:
                    expense_date_obj = datetime.strptime(expense_date_str, "%Y-%m-%d").date()
                except ValueError:
                    raise ValueError(gettext("تاريخ المصروف غير صالح.")) from None

            cheque_date_str = request.form.get("cheque_date")
            cheque_date_obj = None
            if cheque_date_str:
                try:
                    cheque_date_obj = datetime.strptime(cheque_date_str, "%Y-%m-%d").date()
                except ValueError:
                    current_app.logger.debug("Invalid cheque date format: %s", cheque_date_str)

            warehouse_raw = (request.form.get("warehouse_id") or "").strip()
            warehouse_id = None
            if warehouse_raw:
                try:
                    warehouse_id = int(warehouse_raw)
                except ValueError:
                    raise ValueError(gettext("المستودع غير متاح ضمن نطاق الشركة والفرع.")) from None
                warehouse = ExpenseService.resolve_warehouse(warehouse_id, tenant_id, expense_branch_id)
                if expense_branch_id is None:
                    expense_branch_id = warehouse.branch_id

            payment_method = request.form.get("payment_method") or ""
            if expense_branch_id is None and payment_method:
                # A tenant-wide poster has no branch, but the only cash/bank
                # account may be branch-scoped: the money has exactly one
                # drawer, so stamp its branch on the expense and the entry
                # (the same rule the payment voucher applies). GLService is the
                # module-level import - a local import here would shadow it
                # for the whole function and break later uses.
                liquidity_kind = {"cash": "cash", "bank_transfer": "bank", "card": "bank"}.get(payment_method.lower())
                if liquidity_kind:
                    expense_branch_id = GLService.resolve_liquidity_branch(liquidity_kind, None, tenant_id)

            applies_wht = request.form.get("is_service_to_nonresident") == "on"
            if applies_wht and payment_method == "cheque":
                raise ValueError(gettext("الاستقطاع على مصروف مدفوع بشيك غير متاح حالياً."))

            with atomic_transaction("expense_create"):
                expense = Expense(
                    tenant_id=tenant_id,
                    expense_number=expense_number,
                    expense_date=expense_date_obj or datetime.now(UTC).date(),
                    category_id=request.form.get("category_id", type=int),
                    description=request.form.get("description"),
                    description_ar=request.form.get("description_ar"),
                    amount=amount,
                    currency=currency,
                    exchange_rate=exchange_rate,
                    amount_aed=convert_and_quantize_aed(amount, currency, exchange_rate, tenant_id=tenant_id),
                    payment_method=payment_method,
                    reference_number=request.form.get("reference_number"),
                    cheque_number=request.form.get("cheque_number"),
                    cheque_date=cheque_date_obj,
                    bank_name=request.form.get("bank_name"),
                    supplier_name=request.form.get("supplier_name"),
                    warehouse_id=warehouse_id,
                    is_service_to_nonresident=applies_wht,
                    notes=request.form.get("notes"),
                    user_id=current_user.id,
                    branch_id=expense_branch_id,
                )
                db.session.add(expense)
                db.session.flush()

                from models import Tenant

                tenant = db.session.get(Tenant, tenant_id) if applies_wht else None
                expense.wht_amount = ExpenseService.calculate_withholding(
                    amount, getattr(tenant, "wht_services_rate", None), applies_wht
                )

                cheque = None
                if expense.payment_method == "cheque":
                    cheque_date_str = request.form.get("cheque_date")
                    cheque_date_val = (
                        datetime.strptime(cheque_date_str, "%Y-%m-%d").date()
                        if cheque_date_str
                        else datetime.now().date()
                    )
                    cheque = ChequeService.create_cheque(
                        cheque_number=expense.cheque_number or f"CHQ-{expense.expense_number}",
                        cheque_bank_number=expense.cheque_number or f"CHQ-{expense.expense_number}",
                        cheque_type="outgoing",
                        bank_name=expense.bank_name or "Unknown",
                        amount=expense.amount,
                        currency=expense.currency,
                        exchange_rate=expense.exchange_rate,
                        due_date=cheque_date_val,
                        status="pending",
                        payee_name=expense.supplier_name or "Expense Payment",
                        expense_id=expense.id,
                        notes=expense.notes,
                        user_id=current_user.id,
                        branch_id=expense.branch_id,
                        tenant_id=getattr(current_user, "tenant_id", None),
                    )
                    db.session.flush()

                GLService.ensure_core_accounts(
                    tenant_id=getattr(expense, "tenant_id", None) or get_active_tenant_id(current_user)
                )
                tid = getattr(expense, "tenant_id", None) or get_active_tenant_id(current_user)

                db.session.flush()

                # Build the posting lines first, then enforce the budget on the
                # exact account those lines will post to. Using a separate
                # "6500" fallback here used to check one account and post to the
                # tenant's mapped MISC_EXPENSE account.
                lines = _build_expense_gl_lines(expense, tid)

                from services.budget_enforcement import check_budget_for_account

                expense_acct = next((line.get("account") for line in lines if line.get("account")), None)
                if expense_acct is None:
                    # No line account is available yet (e.g. a caller that has
                    # not built the lines); keep the legacy check account so a
                    # budget denial is still enforced instead of skipped.
                    cat = ExpenseService.get_category(expense.category_id)
                    expense_acct = getattr(cat, "gl_account_code", None) or "6500"
                if expense_acct:
                    budget_check = check_budget_for_account(
                        tenant_id=tid,
                        account_code=expense_acct,
                        amount=expense.amount,
                        branch_id=expense_branch_id,
                    )
                    if budget_check and not budget_check.get("allowed", True):
                        raise ValueError(budget_check["message"])

                post_or_fail(
                    lines,
                    description=f"Expense {expense.expense_number}",
                    reference_type=GLRef.EXPENSE,
                    reference_id=expense.id,
                    currency=expense.currency,
                    exchange_rate=expense.exchange_rate,
                    branch_id=expense.branch_id,
                    tenant_id=tid,
                )
                if cheque:
                    process_cheque_issue(cheque)

            LoggingCore.log_audit("create", "expenses", expense.id)

            flash(gettext("✅ تم إضافة المصروف بنجاح!"), "success")
            return redirect(url_for("expenses.view", id=expense.id))

        except ValueError as e:
            refuse(e, context="expense create", category=ErrorCategory.VALIDATION)
        except GlPostingError as e:
            # A closed accounting period or an unmapped account is a business
            # state with an Arabic explanation - not a crash reference.
            refuse(e, context="expense create", category=ErrorCategory.BUSINESS)
        except Exception as e:
            refuse(e, context="expense create")

    try:
        _dc = resolve_default_currency()
    except Exception:
        _dc = get_system_default_currency()
    expense_categories = tenant_query(ExpenseCategory).filter_by(is_active=True).all()
    exchange_rates = CurrencyService.get_all_rates(_dc)
    from models import Warehouse

    warehouse_query = tenant_query(Warehouse).filter_by(is_active=True)
    scoped_branch = branch_scope_id() or getattr(current_user, "branch_id", None)
    if scoped_branch is not None:
        warehouse_query = warehouse_query.filter(Warehouse.branch_id == scoped_branch)
    expense_warehouses = warehouse_query.all()
    from models import Branch

    expense_branches = tenant_query(Branch).filter_by(is_active=True).all()

    return render_template(
        "expenses/create.html",
        categories=expense_categories,
        exchange_rates=exchange_rates,
        warehouses=expense_warehouses,
        branches=expense_branches,
        today=date.today(),
    )


@expenses_bp.route("/<int:id>")
@login_required
@permission_required("manage_expenses")
def view(**kwargs):
    record_id = kwargs.pop("id")
    expense = tenant_get_or_404(Expense, record_id)
    if not _expense_in_scope(expense):
        return render_template("errors/403.html"), 403
    return render_template("expenses/view.html", expense=expense)


@expenses_bp.route("/<int:id>/print")
@login_required
@permission_required("manage_expenses")
def print_expense(**kwargs):
    """طباعة سند مصروف — موحد عبر printing facade."""
    from routes.printing import print_expense as facade_print_expense

    record_id = kwargs.pop("id")
    return facade_print_expense(record_id)


@expenses_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("manage_expenses")
def edit(**kwargs):
    """تعديل مصروف"""
    record_id = kwargs.pop("id")
    expense = tenant_get_or_404(Expense, record_id)
    if not _expense_in_scope(expense):
        return render_template("errors/403.html"), 403

    is_archived = ExpenseService.is_expense_archived("expenses", expense.id)
    if is_archived:
        flash(gettext("⚠️ لا يمكن تعديل مصروف مؤرشف."), "warning")
        return redirect(url_for("expenses.view", id=record_id))

    expense_categories = tenant_query(ExpenseCategory).filter_by(is_active=True).all()

    if request.method == "POST":
        try:
            from services.gl_helpers import assert_period_open

            new_expense_date_str = request.form.get("expense_date")
            new_expense_date = None
            if new_expense_date_str:
                try:
                    new_expense_date = datetime.strptime(new_expense_date_str, "%Y-%m-%d").date()
                except ValueError:
                    raise ValueError(gettext("تاريخ المصروف غير صالح.")) from None

            assert_period_open(new_expense_date or expense.expense_date, expense.tenant_id)

            try:
                default_currency = resolve_default_currency()
            except Exception:
                default_currency = get_system_default_currency()

            new_category_id = request.form.get("category_id", type=int)
            new_amount_str = request.form.get("amount")
            if not new_amount_str:
                raise ValueError(gettext("المبلغ مطلوب."))
            new_amount = Decimal(str(new_amount_str))
            new_currency = (request.form.get("currency") or default_currency).strip()
            new_description = request.form.get("description", "").strip()
            new_supplier_name = request.form.get("supplier_name", "").strip()
            new_notes = request.form.get("notes", "").strip()

            financial_change = (
                new_amount != expense.amount
                or new_currency != expense.currency
                or new_category_id != expense.category_id
            )
            if financial_change and expense.is_service_to_nonresident is True:
                raise ValueError(gettext("لا يمكن تعديل مبلغ مصروف الاستقطاع؛ ألغِ المصروف وأنشئه مجدداً."))

            with atomic_transaction("expense_edit"):
                expense.category_id = new_category_id
                expense.description = new_description
                expense.description_ar = request.form.get("description_ar")
                expense.expense_date = new_expense_date or expense.expense_date
                expense.amount = new_amount
                expense.currency = new_currency
                expense.supplier_name = new_supplier_name
                expense.notes = new_notes

                if financial_change:
                    exchange_rate = _resolve_transaction_rate(expense.currency)
                    expense.exchange_rate = exchange_rate
                    expense.amount_aed = convert_and_quantize_aed(
                        new_amount, expense.currency, exchange_rate, tenant_id=expense.tenant_id
                    )

                if financial_change and expense.status == "confirmed":
                    from utils.gl_tenant import reverse_document_gl

                    reverse_document_gl(
                        GLRef.EXPENSE,
                        expense.id,
                        f"Reverse Expense {expense.expense_number} (Edit)",
                        tenant_id=expense.tenant_id,
                    )
                    expense.is_reversed = True
                    db.session.flush()

                    GLService.ensure_core_accounts(tenant_id=expense.tenant_id or get_active_tenant_id(current_user))
                    tid = expense.tenant_id or get_active_tenant_id(current_user)
                    lines = _build_expense_gl_lines(expense, tid)
                    from services.gl_posting import post_or_fail

                    post_or_fail(
                        lines,
                        description=f"Expense {expense.expense_number} (Amended)",
                        reference_type=GLRef.EXPENSE,
                        reference_id=expense.id,
                        currency=expense.currency,
                        exchange_rate=expense.exchange_rate,
                        branch_id=expense.branch_id,
                        tenant_id=tid,
                    )
                    expense.is_reversed = False

            LoggingCore.log_audit("update", "expenses", record_id)
            flash(gettext("✅ تم تحديث المصروف بنجاح!"), "success")
            return redirect(url_for("expenses.view", id=record_id))

        except ValueError as e:
            refuse(e, context=f"expense edit {record_id}", category=ErrorCategory.VALIDATION)
        except Exception as e:
            refuse(e, context=f"expense edit {record_id}")

    return render_template("expenses/edit.html", expense=expense, categories=expense_categories)


@expenses_bp.route("/<int:id>/delete", methods=["POST"])
@login_required
@permission_required("manage_expenses")
def delete(**kwargs):
    """حذف (أرشفة) المصروف"""
    from services.archive_service import ArchiveService

    record_id = kwargs.pop("id")
    expense = tenant_get_or_404(Expense, record_id)
    if not _expense_in_scope(expense):
        return render_template("errors/403.html"), 403

    has_links = False

    cheque = ExpenseService.get_expense_cheque(expense.id, expense.tenant_id)
    if cheque and cheque.status in ["cleared", "deposited", "bounced", "cancelled"]:
        has_links = True

    try:
        if has_links:
            with atomic_transaction("expense_archive_with_links"):
                archive_service = ArchiveService()
                archive_service.archive_record(
                    "expenses",
                    expense,
                    reason=gettext("تم أرشفة المصروف لوجود ارتباطات"),
                )
                if cheque:
                    archive_service.archive_record(
                        "cheques",
                        cheque,
                        reason=gettext("تم أرشفة الشيك لارتباطه بمصروف مؤرشف"),
                    )
                LoggingCore.log_audit("archive", "expenses", record_id)
            flash(
                gettext(f'✅ تم أرشفة المصروف "{expense.expense_number}" (لوجود ارتباطات)'),
                "warning",
            )

        else:
            with atomic_transaction("expense_archive"):
                archive_service = ArchiveService()
                archive_service.archive_record(
                    "expenses",
                    expense,
                    reason=gettext("تم أرشفة المصروف"),
                )
                if cheque:
                    archive_service.archive_record(
                        "cheques",
                        cheque,
                        reason=gettext("تم أرشفة الشيك لارتباطه بمصروف مؤرشف"),
                    )
                LoggingCore.log_audit("archive", "expenses", record_id)
            flash(
                gettext(f'✅ تم أرشفة المصروف "{expense.expense_number}"'),
                "success",
            )

        return redirect(url_for("expenses.index"))

    except Exception as e:
        refuse(e, context=f"expense delete {record_id}")
    return redirect(url_for("expenses.view", id=record_id))


@expenses_bp.route("/<int:id>/cancel", methods=["POST"])
@login_required
@permission_required("manage_expenses")
def cancel(**kwargs):
    """إلغاء مصروف — عكس القيد المحاسبي وتحديث حالة الشيك"""
    from utils.gl_tenant import reverse_document_gl

    record_id = kwargs.pop("id")
    expense = tenant_get_or_404(Expense, record_id)
    if not _expense_in_scope(expense):
        return render_template("errors/403.html"), 403
    if expense.is_reversed:
        flash(gettext("المصروف معكوس أو يتطلب مراجعة قيوده."), "warning")
        return redirect(url_for("expenses.view", id=record_id))

    try:
        from services.gl_helpers import assert_period_open

        assert_period_open(expense.expense_date, expense.tenant_id)

        cheque = ExpenseService.get_expense_cheque(expense.id, expense.tenant_id)

        with atomic_transaction("expense_cancel"):
            if cheque and cheque.status not in ("cancelled",):
                from services.cheque_service import process_cheque_cancel

                process_cheque_cancel(
                    cheque,
                    reason=gettext(f"إلغاء المصروف {expense.expense_number}"),
                    create_gl=True,
                )
            else:
                reverse_document_gl(
                    GLRef.EXPENSE,
                    expense.id,
                    f"Cancel Expense {expense.expense_number}",
                    tenant_id=getattr(expense, "tenant_id", None),
                )
            expense.is_reversed = True
        LoggingCore.log_audit("cancel", "expenses", record_id)
        flash(
            gettext(f'✅ تم إلغاء المصروف "{expense.expense_number}" وعكس القيد المحاسبي.'),
            "success",
        )
    except Exception as e:
        refuse(e, context=f"expense cancel {record_id}")

    return redirect(url_for("expenses.view", id=record_id))


@expenses_bp.route("/categories")
@login_required
@permission_required("manage_expenses")
def categories():
    expense_categories = tenant_query(ExpenseCategory).filter_by(is_active=True).order_by(ExpenseCategory.name).all()
    return render_template("expenses/categories.html", categories=expense_categories)


def _validate_gl_account_code(gl_account_code, tenant_id):
    """التحقق من صحة حساب الأستاذ لفئة المصروف"""

    if not gl_account_code:
        return True

    account = ExpenseService.find_gl_account(gl_account_code, tenant_id)
    if not account:
        raise ValueError(gettext(f'⚠️ حساب الأستاذ "{gl_account_code}" غير موجود.'))
    if account.is_header:
        raise ValueError(gettext(f'⚠️ حساب "{account.name}" هو حساب رئيسي ولا يمكن الترحيل إليه.'))
    if not account.is_active:
        raise ValueError(gettext(f'⚠️ حساب "{account.name}" غير نشط.'))
    # الحسابات الأصولية والخصومية والحقوقية والإيرادية لا تُستخدم كمصروفات
    if account.type in ("asset", "liability", "equity", "revenue"):
        raise ValueError(gettext(f'⚠️ حساب "{account.name}" هو حساب "{account.type}" ولا يمكن استخدامه كمصروف.'))
    # السماح فقط بحسابات المصروفات (5xxx، 6xxx) أو الاستثناء الموثق (فروقات صندوق نقاط البيع)
    if account.type != "expense" and account.code != "6500":
        raise ValueError(gettext(f'⚠️ حساب "{account.name}" ليس حساب مصروفات. استخدم حساب من فئة 5xxx أو 6xxx.'))
    return True


@expenses_bp.route("/categories/create", methods=["POST"])
@login_required
@permission_required("manage_expenses")
def create_category():
    try:
        data = request.get_json(silent=True) or {} if request.is_json else request.form

        tenant_id = require_active_tenant_id(current_user)

        gl_account_code = data.get("gl_account_code")
        _validate_gl_account_code(gl_account_code, tenant_id)

        category = ExpenseCategory(
            tenant_id=tenant_id,
            name=data.get("name"),
            name_ar=data.get("name_ar"),
            gl_account_code=gl_account_code,
        )
        with atomic_transaction("expense_category_create"):
            db.session.add(category)
            db.session.flush()

        if request.is_json:
            return success_response(
                data={
                    "category": {
                        "id": category.id,
                        "name": category.name,
                        "name_ar": category.name_ar,
                    },
                },
                message=gettext("تم إضافة الفئة بنجاح"),
            )

        flash(gettext("✅ تم إضافة فئة المصروف بنجاح!"), "success")
        return redirect(url_for("expenses.categories"))

    except Exception as e:
        if request.is_json:
            # Governed: an untyped Exception echoed verbatim to an API client.
            current_app.logger.error("expense api write failed: %s", e, exc_info=True)
            return error_response(
                message=ErrorMessages.unexpected_error(),
                status_code=400,
            )

        error_category = ErrorCategory.VALIDATION if isinstance(e, ValueError) else None
        refuse(e, context="expense category write", category=error_category)
        return redirect(url_for("expenses.categories"))


def _archived_expense_row(archived):
    from datetime import datetime

    data = archived.data or {}
    raw_date = data.get("expense_date")
    expense_date = datetime.fromisoformat(raw_date.replace("Z", "+00:00")) if isinstance(raw_date, str) else raw_date
    return {
        "id": archived.record_id,
        "expense_number": data.get("expense_number"),
        "expense_date": expense_date,
        "category_name": data.get("category_name"),
        "description": data.get("description"),
        "amount": float(data.get("amount", 0) or 0),
        "currency": data.get("currency"),
        "payment_method": data.get("payment_method"),
        "archived_at": archived.archived_at,
    }


@expenses_bp.route("/archived")
@login_required
@permission_required("manage_expenses")
def archived():
    """عرض المصروفات المؤرشفة"""
    tid = get_active_tenant_id(current_user)
    archived_records = ExpenseService.list_archived_expenses(tid)

    archived_items = [_archived_expense_row(archived) for archived in archived_records]
    archived_items.sort(key=lambda x: x["archived_at"], reverse=True)

    return render_template("expenses/archived.html", expenses=archived_items)


@expenses_bp.route("/<int:id>/archive", methods=["POST"])
@login_required
@permission_required("manage_expenses")
def archive(**kwargs):
    """أرشفة مصروف"""
    from services.archive_service import ArchiveService

    record_id = kwargs.pop("id")
    expense = tenant_get_or_404(Expense, record_id)
    if not _expense_in_scope(expense):
        return render_template("errors/403.html"), 403

    try:
        with atomic_transaction("expense_archive"):
            archive_service = ArchiveService()
            archive_service.archive_record("expenses", expense, reason=gettext("تم أرشفة المصروف"))
            LoggingCore.log_audit("archive", "expenses", expense.id)
    except Exception as exc:
        current_app.logger.error("Failed to archive expense %s: %s", expense.id, exc)
        flash(gettext("تعذر أرشفة المصروف. يرجى المحاولة مرة أخرى."), "danger")
        return redirect(url_for("expenses.index"))

    flash(gettext("تم أرشفة المصروف بنجاح."), "success")
    return redirect(url_for("expenses.index"))


@expenses_bp.route("/<int:id>/restore", methods=["POST"])
@login_required
@permission_required("manage_expenses")
def restore(**kwargs):
    """استعادة مصروف من الأرشيف"""
    record_id = kwargs.pop("id")
    tid = get_active_tenant_id(current_user)
    archived_record = ExpenseService.get_archived_expense_record(record_id, tid)

    try:
        with atomic_transaction("expense_restore"):
            db.session.delete(archived_record)
            db.session.flush()
        LoggingCore.log_audit("restore", "expenses", record_id)
    except Exception as e:
        refuse(e, context=f"expense restore {record_id}")
    return redirect(url_for("expenses.archived"))
