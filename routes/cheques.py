"""
مسارات الشيكات - Cheques Routes
إدارة الشيكات الواردة والصادرة
"""

from datetime import date, datetime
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
from models import Cheque, Customer, Supplier
from services.cheque_service import (
    calculate_amount_aed,
    process_cheque_bounce,
    process_cheque_cancel,
    process_cheque_clear,
    process_cheque_deposit,
    process_cheque_issue,
    process_cheque_receive,
)
from services.currency_service import CurrencyService
from services.exchange_rate_service import ExchangeRateService
from services.logging_core import LoggingCore
from utils.api_response import success_response
from utils.branching import should_show_all_branch_columns
from utils.currency_utils import (
    get_system_default_currency,
    resolve_default_currency,
    resolve_tenant_base_currency,
)
from utils.db_safety import atomic_transaction
from utils.decorators import admin_required, branch_scope_id, permission_required
from utils.error_messages import BusinessRuleError, ErrorCategory, ErrorMessages, refuse
from utils.feature_guards import install_feature_gate
from utils.helpers import generate_number
from utils.tenanting import get_active_tenant_id

cheques_bp = Blueprint("cheques", __name__, url_prefix="/cheques")
install_feature_gate(cheques_bp, "cheques")


def _stored_party_id(value):
    """Normalize a stored party id for the posted-cheque comparison.

    Only real integer ids are meaningful here; blank/test placeholders are
    treated as unset so they cannot look like a repointing attempt.
    """
    return value if isinstance(value, int) else None


def _scoped_cheques_query():
    from services.cheque_service import ChequeService

    return ChequeService.scoped_cheques_query(
        tenant_id=get_active_tenant_id(current_user),
        branch_id=branch_scope_id(),
    )


def _ensure_cheque_scope(cheque):
    tid = get_active_tenant_id(current_user)
    if tid is not None and getattr(cheque, "tenant_id", None) != tid:
        return False
    scoped_branch_id = branch_scope_id()
    return scoped_branch_id is None or cheque.branch_id == scoped_branch_id


def _get_cheque_or_404(cheque_id):
    from utils.tenanting import tenant_get_or_404

    return tenant_get_or_404(Cheque, cheque_id)


def _resolve_transaction_rate(currency, user_rate=None):
    from utils.currency_utils import resolve_tenant_base_currency
    from utils.tenanting import get_active_tenant_id

    base = resolve_tenant_base_currency(tenant_id=get_active_tenant_id(current_user))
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


def _scoped_customers_query():
    from services.cheque_service import ChequeService

    return ChequeService.scoped_customers_query(
        tenant_id=get_active_tenant_id(current_user),
        branch_id=branch_scope_id(),
    )


def _scoped_suppliers_query():
    from services.cheque_service import ChequeService

    return ChequeService.scoped_suppliers_query(
        tenant_id=get_active_tenant_id(current_user),
        branch_id=branch_scope_id(),
    )


def _refuse(error, *, context):
    """Flash a refusal and say which kind of failure it was.

    BusinessRuleError is the service's deliberate answer - an invalid field, or
    a state the document may not move from - so its message is shown as written
    and nothing is logged as a crash. Every other exception is a system failure:
    the trace goes to the log with a reference, and the page gets the calm
    sentence from the governance layer.

    The six lifecycle handlers below all raised ValueError and flashed str(e),
    which is what put psycopg2 messages, constraint names and Python exception
    text in front of cheque operators.
    """
    # refuse() is the governance layer's single decision point: a typed
    # business refusal is shown as written and logged at info, while anything
    # else is logged with a reference and shown as a calm system sentence.
    # Calling safe_error() here used to dress a business refusal up as a crash.
    refuse(error, context=context)


@cheques_bp.route("/")
@login_required
@permission_required("manage_payments")
def index():
    """قائمة كل الشيكات"""
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 25, type=int)
    cheque_type = request.args.get("type", "", type=str)
    status = request.args.get("status", "", type=str)
    search = request.args.get("search", "", type=str)

    tid = get_active_tenant_id(current_user)
    scoped_branch_id = branch_scope_id()
    Cheque.update_all_statuses(tenant_id=tid, branch_id=scoped_branch_id)

    query = _scoped_cheques_query()

    if cheque_type:
        query = query.filter_by(cheque_type=cheque_type)

    if status:
        query = query.filter_by(status=status)

    if search:
        search_filter = f"%{search}%"
        query = query.filter(
            db.or_(
                Cheque.cheque_number.ilike(search_filter),
                Cheque.cheque_bank_number.ilike(search_filter),
                Cheque.bank_name.ilike(search_filter),
                Cheque.drawer_name.ilike(search_filter),
                Cheque.payee_name.ilike(search_filter),
            )
        )

    pagination = query.order_by(Cheque.due_date).paginate(page=page, per_page=per_page, error_out=False)

    stats = Cheque.get_statistics(tenant_id=tid, branch_id=scoped_branch_id)

    return render_template(
        "cheques/index.html",
        cheques=pagination.items,
        pagination=pagination,
        stats=stats,
        show_branch_columns=should_show_all_branch_columns(current_user),
    )


@cheques_bp.route("/incoming")
@login_required
@permission_required("manage_payments")
def incoming():
    """الشيكات الواردة"""
    page = request.args.get("page", 1, type=int)
    status = request.args.get("status", "", type=str)

    tid = get_active_tenant_id(current_user)
    scoped_branch_id = branch_scope_id()
    Cheque.update_all_statuses(tenant_id=tid, branch_id=scoped_branch_id)

    query = _scoped_cheques_query().filter_by(cheque_type="incoming")

    if status:
        query = query.filter_by(status=status)

    pagination = query.order_by(Cheque.due_date).paginate(page=page, per_page=25, error_out=False)

    stats = Cheque.get_statistics(tenant_id=tid, branch_id=scoped_branch_id)

    return render_template(
        "cheques/incoming.html",
        cheques=pagination.items,
        pagination=pagination,
        stats=stats,
        is_incoming=True,
    )


@cheques_bp.route("/outgoing")
@login_required
@permission_required("manage_payments")
def outgoing():
    """الشيكات الصادرة"""
    page = request.args.get("page", 1, type=int)
    status = request.args.get("status", "", type=str)

    tid = get_active_tenant_id(current_user)
    scoped_branch_id = branch_scope_id()
    Cheque.update_all_statuses(tenant_id=tid, branch_id=scoped_branch_id)

    query = _scoped_cheques_query().filter_by(cheque_type="outgoing")

    if status:
        query = query.filter_by(status=status)

    pagination = query.order_by(Cheque.due_date).paginate(page=page, per_page=25, error_out=False)

    stats = Cheque.get_statistics(tenant_id=tid, branch_id=scoped_branch_id)

    return render_template(
        "cheques/incoming.html",
        cheques=pagination.items,
        pagination=pagination,
        stats=stats,
        is_incoming=False,
    )


@cheques_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("manage_payments")
@limiter.limit("10 per minute", methods=["POST"])
def create():
    """إضافة شيك جديد"""
    if request.method == "POST":
        try:
            cheque_branch_id = branch_scope_id() or getattr(current_user, "branch_id", None)
            tid = get_active_tenant_id(current_user)
            cheque_number = generate_number("CHQ", Cheque, "cheque_number", branch_id=cheque_branch_id, tenant_id=tid)

            cheque_type = (request.form.get("cheque_type") or "").strip()
            if not cheque_type:
                flash(gettext("⚠️ يرجى اختيار نوع الشيك."), "warning")
                customers = _scoped_customers_query().order_by(Customer.name).all()
                suppliers = _scoped_suppliers_query().order_by(Supplier.name).all()
                try:
                    _dc = resolve_default_currency()
                except Exception:
                    _dc = get_system_default_currency()
                exchange_rates = CurrencyService.get_all_rates(_dc)
                return render_template(
                    "cheques/create.html",
                    customers=customers,
                    suppliers=suppliers,
                    exchange_rates=exchange_rates,
                    today=date.today(),
                )
            amount = Decimal(str(request.form.get("amount") or "0"))
            if not amount or amount <= 0:
                # CHQ-15: amount is required - a cheque for nothing is not a cheque.
                raise BusinessRuleError(
                    gettext("المبلغ يجب أن يكون أكبر من صفر. أدخل المبلغ الفعلي للشيك."),
                    category=ErrorCategory.VALIDATION,
                    field="amount",
                )
            try:
                default_currency = resolve_default_currency()
            except Exception as e:
                # One structured log line with the traceback. stderr bypasses
                # the configured handlers, so this never reached the JSONL
                # sink or the log rotation.
                current_app.logger.warning("create_cheque: tenant default currency unavailable: %s", e, exc_info=True)
                try:
                    LoggingCore.log_error(
                        message=str(e),
                        category="CHEQUES",
                        source="routes.cheques.create_cheque.get_default_currency",
                        level="WARNING",
                        exception=e,
                    )
                except Exception:
                    current_app.logger.exception("Failed to log currency resolution error for cheque creation")
                default_currency = get_system_default_currency()
            currency = request.form.get("currency") or default_currency

            exchange_rate = _resolve_transaction_rate(
                currency,
                request.form.get("exchange_rate", type=float),
            )

            issue_date = datetime.strptime(request.form.get("issue_date") or "", "%Y-%m-%d").date()
            due_date = datetime.strptime(request.form.get("due_date") or "", "%Y-%m-%d").date()
            customer_id = request.form.get("customer_id", type=int) or None
            supplier_id = request.form.get("supplier_id", type=int) or None
            if customer_id and not _scoped_customers_query().filter(Customer.id == customer_id).first():
                flash(gettext("⚠️ العميل المحدد خارج نطاق الفرع الحالي."), "warning")
                customers = _scoped_customers_query().order_by(Customer.name).all()
                suppliers = _scoped_suppliers_query().order_by(Supplier.name).all()
                exchange_rates = CurrencyService.get_all_rates(default_currency)
                return render_template(
                    "cheques/create.html",
                    customers=customers,
                    suppliers=suppliers,
                    exchange_rates=exchange_rates,
                    today=date.today(),
                )
            if supplier_id and not _scoped_suppliers_query().filter(Supplier.id == supplier_id).first():
                flash(gettext("⚠️ المورد المحدد خارج نطاق الفرع الحالي."), "warning")
                customers = _scoped_customers_query().order_by(Customer.name).all()
                suppliers = _scoped_suppliers_query().order_by(Supplier.name).all()
                exchange_rates = CurrencyService.get_all_rates(default_currency)
                return render_template(
                    "cheques/create.html",
                    customers=customers,
                    suppliers=suppliers,
                    exchange_rates=exchange_rates,
                    today=date.today(),
                )

            from services.cheque_service import ChequeService

            cheque = ChequeService.create_cheque(
                cheque_number=cheque_number,
                cheque_bank_number=request.form.get("cheque_bank_number") or "",
                cheque_type=cheque_type,
                bank_name=request.form.get("bank_name") or "",
                bank_branch=request.form.get("bank_branch") or "",
                account_number=request.form.get("account_number") or "",
                amount=amount,
                currency=currency,
                exchange_rate=exchange_rate,
                issue_date=issue_date,
                due_date=due_date,
                drawer_name=request.form.get("drawer_name") or "",
                drawer_id_number=request.form.get("drawer_id_number") or "",
                payee_name=request.form.get("payee_name") or "",
                customer_id=customer_id,
                supplier_id=supplier_id,
                notes=request.form.get("notes") or "",
                user_id=current_user.id,
                branch_id=cheque_branch_id,
                tenant_id=getattr(current_user, "tenant_id", None),
            )

            with atomic_transaction("cheque_create"):
                db.session.flush()
                if cheque.cheque_type == "incoming":
                    process_cheque_receive(cheque)
                elif cheque.cheque_type == "outgoing":
                    process_cheque_issue(cheque)
                LoggingCore.log_audit("create", "cheques", cheque.id)

            flash(
                gettext(f"✅ تم إضافة الشيك {cheque.cheque_bank_number} بنجاح"),
                "success",
            )
            return redirect(url_for("cheques.view", id=cheque.id))

        except Exception as e:
            _refuse(e, context="cheque create")

    try:
        default_currency = resolve_default_currency()
    except Exception:
        default_currency = get_system_default_currency()
    customers = _scoped_customers_query().order_by(Customer.name).all()
    suppliers = _scoped_suppliers_query().order_by(Supplier.name).all()
    exchange_rates = CurrencyService.get_all_rates(default_currency)

    return render_template(
        "cheques/create.html",
        customers=customers,
        suppliers=suppliers,
        exchange_rates=exchange_rates,
        today=date.today(),
    )


@cheques_bp.route("/<int:id>")
@login_required
@permission_required("manage_payments")
def view(**kwargs):
    """عرض تفاصيل الشيك"""
    record_id = kwargs.pop("id")
    cheque = _get_cheque_or_404(record_id)
    if not _ensure_cheque_scope(cheque):
        return render_template("errors/403.html"), 403
    cheque.update_status_based_on_date()

    today = datetime.now().strftime("%Y-%m-%d")

    from models import Tenant

    tenant_default_currency = ""
    tenant = Tenant.get_current(user=current_user)
    if tenant:
        tenant_default_currency = tenant.get_base_currency if tenant else ""
    is_foreign_currency = bool(cheque.currency != tenant_default_currency)

    suggested_rate = None
    if is_foreign_currency:
        suggested_rate = ExchangeRateService.get_latest_rate(
            cheque.currency,
            tenant_default_currency or resolve_tenant_base_currency(tenant_id=getattr(cheque, "tenant_id", None)),
            tenant_id=getattr(cheque, "tenant_id", None),
        )

    return render_template(
        "cheques/view.html",
        cheque=cheque,
        today=today,
        is_foreign_currency=is_foreign_currency,
        suggested_rate=suggested_rate,
    )


@cheques_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("manage_payments")
def edit(**kwargs):
    """تعديل الشيك"""
    record_id = kwargs.pop("id")
    cheque = _get_cheque_or_404(record_id)
    if not _ensure_cheque_scope(cheque):
        return render_template("errors/403.html"), 403

    if cheque.status in ["cleared", "cancelled", "bounced"]:
        flash(
            gettext(
                "⚠️ لا يمكن تعديل شيك تم صرفه أو إلغاؤه.\n💡 الشيكات المصروفة أو الملغاة لا يمكن تعديلها للحفاظ على السجلات."
            ),
            "danger",
        )
        return redirect(url_for("cheques.view", id=record_id))

    if request.method == "POST":
        try:
            # An omitted selector means "keep the current type"; only a
            # supplied, invalid value is a spoof and must be refused.
            cheque_type = request.form.get("cheque_type") or cheque.cheque_type
            if cheque_type not in ("incoming", "outgoing"):
                raise BusinessRuleError(
                    gettext("نوع الشيك غير صالح. اختر شيك وارد أو شيك صادر."),
                    category=ErrorCategory.VALIDATION,
                    field="cheque_type",
                )

            # A branch-scoped operator must not repoint a cheque at a party
            # outside their scope — create() already refuses that, edit()
            # used to accept it straight from the form.
            customer_id = request.form.get("customer_id", type=int) or None
            supplier_id = request.form.get("supplier_id", type=int) or None
            if customer_id and not _scoped_customers_query().filter(Customer.id == customer_id).first():
                raise BusinessRuleError(
                    gettext("⚠️ العميل المحدد خارج نطاق الفرع الحالي."),
                    category=ErrorCategory.VALIDATION,
                    field="customer_id",
                )
            if supplier_id and not _scoped_suppliers_query().filter(Supplier.id == supplier_id).first():
                raise BusinessRuleError(
                    gettext("⚠️ المورد المحدد خارج نطاق الفرع الحالي."),
                    category=ErrorCategory.VALIDATION,
                    field="supplier_id",
                )

            with atomic_transaction("cheque_update"):
                # Once receive/issue has posted a GL entry, the amount, the
                # currency and the parties the control account was posted
                # against are frozen. Only memo fields may change; reverse-
                # and-repost is a separate flow. Check before assigning any
                # of them so a refused edit cannot leave a half-updated row.
                from models import GLJournalEntry
                from utils.gl_reference_types import GLRef

                posted = GLJournalEntry.query.filter(
                    GLJournalEntry.reference_id == cheque.id,
                    GLJournalEntry.reference_type.in_((GLRef.CHEQUE_RECEIVE, GLRef.CHEQUE_ISSUE, GLRef.CHEQUE_CLEAR)),
                    GLJournalEntry.is_reversed.is_(False),
                ).first()
                if posted and (
                    cheque_type != cheque.cheque_type
                    or customer_id != _stored_party_id(cheque.customer_id)
                    or supplier_id != _stored_party_id(cheque.supplier_id)
                    or Decimal(str(request.form.get("amount") or "0")) != cheque.amount
                    or (request.form.get("currency") or cheque.currency) != cheque.currency
                    or request.form.get("exchange_rate", type=float) not in (None, float(cheque.exchange_rate or 1))
                ):
                    raise BusinessRuleError(
                        gettext("لا يمكن تغيير نوع الشيك أو الطرف أو مبلغ أو عملة شيك تم ترحيله."),
                        category=ErrorCategory.STATE,
                        field="amount",
                    )

                # The edit form exposes a type selector; without this assignment
                # changing it was a no-op and the party fields stayed on the
                # stale side of the ledger.
                cheque.cheque_type = cheque_type
                cheque.cheque_bank_number = request.form.get("cheque_bank_number")
                cheque.bank_name = request.form.get("bank_name")
                cheque.bank_branch = request.form.get("bank_branch")
                cheque.account_number = request.form.get("account_number")

                cheque.amount = Decimal(str(request.form.get("amount") or "0"))
                try:
                    default_currency = resolve_default_currency()
                except Exception as e:
                    current_app.logger.warning("edit_cheque: tenant default currency unavailable: %s", e, exc_info=True)
                    try:
                        LoggingCore.log_error(
                            message=str(e),
                            category="CHEQUES",
                            source="routes.cheques.create_cheque.get_default_currency",
                            level="WARNING",
                            exception=e,
                        )
                    except Exception:
                        current_app.logger.exception("Failed to log currency resolution error for cheque update")
                    default_currency = get_system_default_currency()
                cheque.currency = request.form.get("currency") or default_currency

                exchange_rate = _resolve_transaction_rate(
                    cheque.currency,
                    request.form.get("exchange_rate", type=float),
                )
                cheque.exchange_rate = exchange_rate

                cheque.issue_date = datetime.strptime(request.form.get("issue_date") or "", "%Y-%m-%d").date()
                cheque.due_date = datetime.strptime(request.form.get("due_date") or "", "%Y-%m-%d").date()

                drawer_name = (request.form.get("drawer_name") or "").strip()
                payee_name = (request.form.get("payee_name") or "").strip()
                if cheque_type == "incoming":
                    if not drawer_name and not customer_id:
                        raise BusinessRuleError(
                            gettext("الشيك الوارد يحتاج اسم الساحب أو عميلاً محدداً."),
                            category=ErrorCategory.VALIDATION,
                            field="drawer_name",
                        )
                    cheque.drawer_name = drawer_name or None
                    cheque.drawer_id_number = request.form.get("drawer_id_number")
                    cheque.customer_id = customer_id
                    cheque.payee_name = None
                    cheque.supplier_id = None
                else:
                    if not payee_name and not supplier_id:
                        raise BusinessRuleError(
                            gettext("الشيك الصادر يحتاج اسم المستفيد أو مورداً محدداً."),
                            category=ErrorCategory.VALIDATION,
                            field="payee_name",
                        )
                    cheque.payee_name = payee_name or None
                    cheque.supplier_id = supplier_id
                    cheque.drawer_name = None
                    cheque.drawer_id_number = None
                    cheque.customer_id = None
                cheque.notes = request.form.get("notes")

                calculate_amount_aed(cheque)
                cheque.update_status_based_on_date()

                LoggingCore.log_audit("update", "cheques", record_id)

            flash(gettext("✅ تم تحديث الشيك بنجاح"), "success")
            return redirect(url_for("cheques.view", id=record_id))

        except Exception as e:
            _refuse(e, context=f"cheque update {record_id}")

    try:
        default_currency = resolve_default_currency()
    except Exception:
        default_currency = get_system_default_currency()
    customers = _scoped_customers_query().order_by(Customer.name).all()
    suppliers = _scoped_suppliers_query().order_by(Supplier.name).all()
    exchange_rates = CurrencyService.get_all_rates(default_currency)

    return render_template(
        "cheques/edit.html",
        cheque=cheque,
        customers=customers,
        suppliers=suppliers,
        exchange_rates=exchange_rates,
    )


@cheques_bp.route("/<int:id>/deposit", methods=["POST"])
@login_required
@permission_required("manage_payments")
def deposit_cheque(**kwargs):
    """إيداع الشيك في البنك - الخطوة 1"""
    record_id = kwargs.pop("id")
    cheque = _get_cheque_or_404(record_id)
    if not _ensure_cheque_scope(cheque):
        return render_template("errors/403.html"), 403

    try:
        deposit_date_str = request.form.get("deposit_date")
        deposit_date = datetime.strptime(deposit_date_str, "%Y-%m-%d").date() if deposit_date_str else None

        with atomic_transaction("cheque_deposit"):
            process_cheque_deposit(cheque, deposit_date)
            LoggingCore.log_audit(
                "cheque_deposit",
                "cheques",
                record_id,
                {"message": gettext(f"إيداع شيك رقم {cheque.cheque_bank_number} في البنك")},
            )

        flash(
            gettext(f"✅ تم إيداع الشيك {cheque.cheque_bank_number} في البنك"),
            "success",
        )

    except ValueError as e:
        _refuse(e, context=f"cheque deposit {record_id}")
    except Exception as e:
        _refuse(e, context=f"cheque deposit {record_id}")

    return redirect(url_for("cheques.view", id=record_id))


@cheques_bp.route("/<int:id>/clear", methods=["POST"])
@login_required
@permission_required("manage_payments")
def clear_cheque(**kwargs):
    """تأكيد صرف الشيك من البنك - الخطوة 2 - المحاسبة الفعلية"""
    record_id = kwargs.pop("id")
    cheque = _get_cheque_or_404(record_id)
    if not _ensure_cheque_scope(cheque):
        return render_template("errors/403.html"), 403

    try:
        clearance_date_str = request.form.get("clearance_date")
        clearance_date = datetime.strptime(clearance_date_str, "%Y-%m-%d").date() if clearance_date_str else None

        clearance_exchange_rate = request.form.get("clearance_exchange_rate", type=float)

        try:
            default_currency = resolve_default_currency()
        except Exception:
            default_currency = get_system_default_currency()

        with atomic_transaction("cheque_clear"):
            process_cheque_clear(cheque, clearance_date, clearance_exchange_rate)

        if cheque.currency_gain_loss and abs(cheque.currency_gain_loss) > Decimal("0.01"):
            if cheque.currency_gain_loss > 0:
                gain_loss_msg = gettext(
                    f" - تم تحقيق ربح من فرق العملة: +{cheque.currency_gain_loss:.2f} {default_currency}"
                )
            else:
                gain_loss_msg = gettext(f" - خسارة من فرق العملة: {cheque.currency_gain_loss:.2f} {default_currency}")
        else:
            gain_loss_msg = ""

        with atomic_transaction("cheque_clear_log"):
            LoggingCore.log_audit(
                "cheque_clear",
                "cheques",
                record_id,
                {
                    "message": gettext(
                        f"تأكيد صرف شيك رقم {cheque.cheque_bank_number} من البنك - تم تحديث الحسابات{gain_loss_msg}"
                    )
                },
            )

        flash(
            gettext(f"✅ تم تأكيد صرف الشيك {cheque.cheque_bank_number} - تم تحديث الحسابات المالية{gain_loss_msg}"),
            "success",
        )

    except ValueError as e:
        _refuse(e, context=f"cheque clear {record_id}")
    except Exception as e:
        _refuse(e, context=f"cheque clear {record_id}")

    return redirect(url_for("cheques.view", id=record_id))


@cheques_bp.route("/<int:id>/bounce", methods=["POST"])
@login_required
@permission_required("manage_payments")
def bounce_cheque(**kwargs):
    """رفض الشيك من البنك - إرجاع الدين"""
    record_id = kwargs.pop("id")
    cheque = _get_cheque_or_404(record_id)
    if not _ensure_cheque_scope(cheque):
        return render_template("errors/403.html"), 403

    try:
        reason = request.form.get("bounce_reason", gettext("غير محدد"))
        details = request.form.get("bounce_details", "")
        full_reason = f"{reason}. {details}" if details else reason

        with atomic_transaction("cheque_bounce"):
            process_cheque_bounce(cheque, full_reason)
            LoggingCore.log_audit(
                "cheque_bounce",
                "cheques",
                record_id,
                {"message": gettext(f"رفض شيك رقم {cheque.cheque_bank_number}: {full_reason}")},
            )

        flash(
            gettext(f"❌ تم رفض الشيك {cheque.cheque_bank_number} - تم إرجاع الدين للزبون"),
            "warning",
        )

    except ValueError as e:
        _refuse(e, context=f"cheque bounce {record_id}")
    except Exception as e:
        _refuse(e, context=f"cheque bounce {record_id}")

    return redirect(url_for("cheques.view", id=record_id))


@cheques_bp.route("/<int:id>/cancel", methods=["POST"])
@login_required
@admin_required
@permission_required("manage_payments")
def cancel(**kwargs):
    """إلغاء الشيك"""
    record_id = kwargs.pop("id")
    cheque = _get_cheque_or_404(record_id)
    if not _ensure_cheque_scope(cheque):
        return render_template("errors/403.html"), 403

    if cheque.status == "cleared":
        flash(ErrorMessages.cheque_wrong_state("إلغاء", cheque.status_ar, "قيد عكسي محاسبي"), "danger")
        return redirect(url_for("cheques.view", id=record_id))

    try:
        reason = request.form.get("cancel_reason")

        with atomic_transaction("cheque_cancel"):
            process_cheque_cancel(cheque, reason)
            LoggingCore.log_audit("cancel", "cheques", record_id)

        flash(gettext(f"✅ تم إلغاء الشيك {cheque.cheque_bank_number}"), "success")

    except Exception as e:
        _refuse(e, context=f"cheque cancel {record_id}")

    return redirect(url_for("cheques.view", id=record_id))


@cheques_bp.route("/<int:id>/delete", methods=["POST"])
@login_required
@admin_required
@permission_required("manage_payments")
def delete(**kwargs):
    """حذف (أرشفة) الشيك"""
    record_id = kwargs.pop("id")
    cheque = _get_cheque_or_404(record_id)
    if not _ensure_cheque_scope(cheque):
        return render_template("errors/403.html"), 403

    has_links = False

    if cheque.status in [
        "cleared",
        "deposited",
        "bounced",
        "cancelled",
        "under_collection",
    ]:
        has_links = True

    if cheque.receipt_id or cheque.payment_id or cheque.sale_id or cheque.purchase_id or cheque.expense_id:
        has_links = True

    if not has_links:
        from services.cheque_service import ChequeService

        ref_types = [
            "cheque_receive",
            "cheque_issue",
            "cheque_cancel",
            "cheque_clear",
            "cheque_bounce",
            "Cheque",
        ]
        has_links = ChequeService.has_gl_references(cheque, ref_types)

    try:
        if has_links:
            reason = request.form.get("delete_reason", gettext("أرشفة بسبب وجود ارتباطات"))

            with atomic_transaction("cheque_archive"):
                cheque.archive(reason)
                LoggingCore.log_audit("archive", "cheques", record_id)
            flash(
                gettext(f"✅ تم أرشفة الشيك {cheque.cheque_bank_number} (لوجود ارتباطات)"),
                "warning",
            )

        else:
            with atomic_transaction("cheque_delete_hard"):
                db.session.delete(cheque)
                LoggingCore.log_audit("delete", "cheques", record_id)
            flash(
                gettext(f"✅ تم حذف الشيك {cheque.cheque_bank_number} نهائياً"),
                "success",
            )

        return redirect(url_for("cheques.index"))

    except Exception as e:
        _refuse(e, context=f"cheque delete {record_id}")
        return redirect(url_for("cheques.view", id=record_id))


@cheques_bp.route("/<int:id>/restore", methods=["POST"])
@login_required
@admin_required
@permission_required("manage_payments")
def restore(**kwargs):
    """استعادة شيك من الأرشيف"""
    record_id = kwargs.pop("id")
    cheque = _get_cheque_or_404(record_id)
    if not _ensure_cheque_scope(cheque):
        return render_template("errors/403.html"), 403

    try:
        with atomic_transaction("cheque_restore"):
            cheque.restore()
            LoggingCore.log_audit("restore", "cheques", record_id)

        flash(gettext(f"✅ تم استعادة الشيك {cheque.cheque_bank_number}"), "success")

    except Exception as e:
        _refuse(e, context=f"cheque restore {record_id}")

    return redirect(url_for("cheques.view", id=record_id))


@cheques_bp.route("/alerts")
@login_required
@permission_required("manage_payments")
def alerts():
    """تنبيهات الشيكات"""
    tid = get_active_tenant_id(current_user)
    scoped_branch_id = branch_scope_id()
    Cheque.update_all_statuses(tenant_id=tid, branch_id=scoped_branch_id)

    due_soon = Cheque.get_due_soon_cheques(tenant_id=tid, branch_id=scoped_branch_id)
    overdue = Cheque.get_overdue_cheques(tenant_id=tid, branch_id=scoped_branch_id)
    bounced = _scoped_cheques_query().filter_by(status="bounced")
    bounced = bounced.all()

    stats = Cheque.get_statistics(tenant_id=tid, branch_id=scoped_branch_id)

    return render_template(
        "cheques/alerts.html",
        due_soon=due_soon,
        overdue=overdue,
        bounced=bounced,
        stats=stats,
        show_branch_columns=should_show_all_branch_columns(current_user),
    )


@cheques_bp.route("/archived")
@login_required
@admin_required
@permission_required("manage_payments")
def archived():
    """الشيكات المؤرشفة"""
    page = request.args.get("page", 1, type=int)

    query = _scoped_cheques_query().filter_by(is_active=False)

    pagination = query.order_by(Cheque.archived_at.desc()).paginate(page=page, per_page=25, error_out=False)

    return render_template("cheques/archived.html", cheques=pagination.items, pagination=pagination)


@cheques_bp.route("/api/stats")
@login_required
@permission_required("manage_payments")
def api_stats():
    """API للإحصائيات"""
    tid = get_active_tenant_id(current_user)
    scoped_branch_id = branch_scope_id()
    Cheque.update_all_statuses(tenant_id=tid, branch_id=scoped_branch_id)
    stats = Cheque.get_statistics(tenant_id=tid, branch_id=scoped_branch_id)
    return success_response(data=stats)


@cheques_bp.route("/api/alerts")
@login_required
@permission_required("manage_payments")
def api_alerts():
    """API للتنبيهات"""
    tid = get_active_tenant_id(current_user)
    scoped_branch_id = branch_scope_id()
    Cheque.update_all_statuses(tenant_id=tid, branch_id=scoped_branch_id)

    due_soon = Cheque.get_due_soon_cheques(tenant_id=tid, branch_id=scoped_branch_id)
    overdue = Cheque.get_overdue_cheques(tenant_id=tid, branch_id=scoped_branch_id)

    return success_response(
        data={
            "due_soon": len(due_soon),
            "overdue": len(overdue),
            "cheques_due_soon": [c.to_dict() for c in due_soon[:5]],
            "cheques_overdue": [c.to_dict() for c in overdue[:5]],
        }
    )
