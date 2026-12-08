"""
Partners Routes — إدارة الشركاء والمساهمين

Endpoints:
  • /partners/               — قائمة الشركاء
  • /partners/create         — إضافة شريك جديد
  • /partners/<id>           — تفاصيل الشريك
  • /partners/<id>/edit      — تعديل الشريك
  • /partners/<id>/statement — كشف حساب الشريك
  • /partners/distribute     — توزيع أرباح فترة
  • /partners/distributions  — قائمة التوزيعات
  • /partners/<id>/tx        — إضافة حركة يدوية
"""

from datetime import UTC, date, datetime, timedelta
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

from extensions import db
from models import Partner, PartnerProfitDistribution
from services.partner_service import (
    DISTRIBUTION_RESTRICTED_TYPES,
    MANUAL_TRANSACTION_TYPES,
    PartnerService,
)
from utils.api_response import success_response
from utils.auth_helpers import is_global_owner_user
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import ErrorCategory, refuse, safe_error
from utils.feature_guards import install_feature_gate
from utils.tenanting import get_active_tenant_id, tenant_query

partners_bp = Blueprint("partners", __name__, url_prefix="/partners")
# Partner data and commission reporting belong to the partners module.
install_feature_gate(partners_bp, "partners")

SCOPE_TYPES = frozenset({"company", "branch", "warehouse"})
PARTNER_TYPES = frozenset({"investor", "working_partner", "silent_partner", "branch_partner", "warehouse_partner"})


# ── Helpers ───────────────────────────────────────────────────


def _tenant_id():
    return get_active_tenant_id(current_user)


def _flash_operation_error(exc: Exception) -> None:
    """Log the real failure, show a translated, non-leaking message to the user."""
    current_app.logger.error("Partner operation failed: %s", exc)
    flash(gettext("❌ خطأ: تعذر إتمام العملية. يرجى المحاولة مرة أخرى."), "danger")


def _parse_date(s: str | None) -> date:
    if not s:
        return datetime.now(UTC).date()
    return datetime.strptime(s, "%Y-%m-%d").date()


def _bounded_int(value, default=None, minimum=1, maximum=1000000):
    """Untrusted query/form integers must be coerced and capped."""
    if value in (None, ""):
        return default
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return min(max(result, minimum), maximum)


def _parse_optional_date(raw) -> date | None:
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ValueError(gettext("تاريخ غير صالح.")) from None


def _scope_validation_error(tid, scope_type, scope_id, partner_type):
    """Allow-list scope/type and check ids against the tenant's own sets."""
    from models import Branch, Warehouse

    if scope_type not in SCOPE_TYPES:
        return gettext("❌ مستوى الشراكة غير صالح.")
    if partner_type not in PARTNER_TYPES:
        return gettext("❌ نوع الشريك غير صالح.")
    if scope_type == "company":
        return None
    if not tid or not scope_id:
        return gettext("❌ حدّد الفرع أو المستودع لهذا النطاق.")
    model = Branch if scope_type == "branch" else Warehouse
    row = tenant_query(model).filter_by(id=int(scope_id)).first()
    if row is None:
        # The tenant query and the session must agree: a row the scoped query
        # cannot see but the identity map can is still checked by tenant id.
        row = db.session.get(model, int(scope_id))
    if row is None:
        return gettext("❌ الفرع أو المستودع لا ينتمي إلى شركتك.")
    row_tenant = getattr(row, "tenant_id", None)
    if isinstance(row_tenant, int) and row_tenant != int(tid):
        return gettext("❌ الفرع أو المستودع لا ينتمي إلى شركتك.")
    return None


def _may_approve_partner_distribution() -> bool:
    """Approval is a separate authority from drafting and from paying."""
    return is_global_owner_user(current_user) or current_user.has_permission("manage_approvals")


def _parse_partner_financials(form, existing=None):
    """Parse and range-check the financial columns of a partner.

    The tenant super admin (or the owner) may set any percentage, but a
    share must stay a percentage: each of profit share, expense share and
    loss share sits in [0, 100]; investment, fixed and threshold are
    non-negative amounts. ``existing`` lets edits re-read untouched fields.
    """

    def _field(name, default="0"):
        raw = form.get(name, None)
        if raw is not None and raw != "":
            # A value typed by the user must be a valid number - silently
            # coercing it to zero would let a typo become a 0% share.
            return Decimal(str(raw))
        if existing is not None:
            try:
                return Decimal(str(getattr(existing, name, default)))
            except Exception:
                return Decimal(default)
        return Decimal(default)

    try:
        investment = _field("investment_amount")
        share = _field("share_percentage")
        fixed = _field("fixed_monthly_amount")
        expense = _field("expense_share_percentage")
        loss = _field("loss_share_percentage")
        threshold = _field("min_profit_threshold")
    except Exception:
        return None, gettext("قيمة مالية غير صحيحة.")
    if not (Decimal("0") <= share <= Decimal("100")):
        return None, gettext("نسبة الربح يجب أن تكون بين 0 و 100.")
    if not (Decimal("0") <= expense <= Decimal("100")):
        return None, gettext("نسبة تحمل المصاريف يجب أن تكون بين 0 و 100.")
    if not (Decimal("0") <= loss <= Decimal("100")):
        return None, gettext("نسبة تحمل الخسارة يجب أن تكون بين 0 و 100.")
    if investment < Decimal("0") or fixed < Decimal("0") or threshold < Decimal("0"):
        return None, gettext("المبالغ يجب ألا تكون سالبة.")
    return {
        "investment_amount": investment,
        "share_percentage": share,
        "fixed_monthly_amount": fixed,
        "expense_share_percentage": expense,
        "loss_share_percentage": loss,
        "min_profit_threshold": threshold,
    }, None


def _scope_share_total_exceeds(tenant_id, scope_type, scope_id, new_share, exclude_id=None) -> bool:
    """True when one more partner would push a scope's shares past 100%."""
    q = Partner.query.filter_by(tenant_id=tenant_id, is_active=True, scope_type=scope_type)
    if scope_type in ("company",):
        q = q.filter(Partner.scope_id.is_(None))
    elif scope_id is not None:
        q = q.filter_by(scope_id=scope_id)
    if exclude_id is not None:
        q = q.filter(Partner.id != exclude_id)
    total = sum(Decimal(str(p.share_percentage or 0)) for p in q.all())
    return total + Decimal(str(new_share or 0)) > Decimal("100")


# ── List ─────────────────────────────────────────────────────


@partners_bp.route("/")
@login_required
@permission_required("view_reports")
def index():
    """قائمة الشركاء"""
    q = tenant_query(Partner)
    scope = request.args.get("scope", "")
    if scope in SCOPE_TYPES:
        q = q.filter_by(scope_type=scope)
    search = request.args.get("search", "", type=str)
    if search:
        term = f"%{search}%"
        q = q.filter(
            db.or_(
                Partner.name.ilike(term),
                Partner.name_en.ilike(term),
                Partner.code.ilike(term),
            )
        )
    page = _bounded_int(request.args.get("page"), default=1)
    per_page = _bounded_int(request.args.get("per_page"), default=20, minimum=1, maximum=100)
    pagination = q.order_by(Partner.is_active.desc(), Partner.name).paginate(
        page=page, per_page=per_page, error_out=False
    )
    return render_template("partners/index.html", partners=pagination.items, pagination=pagination)


# ── Create ────────────────────────────────────────────────────


@partners_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("manage_users")
def create():
    """إضافة شريك جديد"""
    tid = _tenant_id()
    from models import Branch, Warehouse

    branches = tenant_query(Branch).all() if tid else []
    warehouses = tenant_query(Warehouse).all() if tid else []

    if request.method == "POST":
        try:
            financials, error = _parse_partner_financials(request.form)
            if error:
                flash(error, "danger")
                return render_template("partners/create.html", branches=branches, warehouses=warehouses)
            scope_type = request.form.get("scope_type", "company")
            scope_id = _bounded_int(request.form.get("scope_id"))
            partner_type = request.form.get("partner_type", "investor")
            if scope_type == "company":
                scope_id = None
            error = _scope_validation_error(tid, scope_type, scope_id, partner_type)
            if error:
                flash(error, "danger")
                return render_template("partners/create.html", branches=branches, warehouses=warehouses)
            try:
                start_date = _parse_optional_date(request.form.get("start_date")) or datetime.now(UTC).date()
                end_date = _parse_optional_date(request.form.get("end_date"))
            except ValueError as exc:
                refuse(exc, context="partners.create", category=ErrorCategory.VALIDATION)
                return render_template("partners/create.html", branches=branches, warehouses=warehouses)
            if end_date and end_date < start_date:
                flash(gettext("❌ تاريخ نهاية الشراكة قبل تاريخ بدايتها."), "danger")
                return render_template("partners/create.html", branches=branches, warehouses=warehouses)
            if _scope_share_total_exceeds(tid, scope_type, scope_id, financials["share_percentage"]):
                flash(gettext("❌ مجموع نسب أرباح الشركاء في هذا النطاق يتجاوز 100%."), "danger")
                return render_template("partners/create.html", branches=branches, warehouses=warehouses)

            partner = Partner(
                tenant_id=tid,
                name=request.form.get("name", "").strip(),
                name_en=request.form.get("name_en", "").strip() or None,
                code=request.form.get("code", "").strip() or None,
                scope_type=scope_type,
                scope_id=scope_id,
                partner_type=partner_type,
                start_date=start_date,
                end_date=end_date,
                phone=request.form.get("phone", "").strip() or None,
                email=request.form.get("email", "").strip() or None,
                address=request.form.get("address", "").strip() or None,
                id_number=request.form.get("id_number", "").strip() or None,
                investment_amount=financials["investment_amount"],
                share_percentage=financials["share_percentage"],
                fixed_monthly_amount=financials["fixed_monthly_amount"],
                expense_share_percentage=financials["expense_share_percentage"],
                loss_share_percentage=financials["loss_share_percentage"],
                min_profit_threshold=financials["min_profit_threshold"],
                notes=request.form.get("notes", "").strip() or None,
                is_active=True,
            )
            with atomic_transaction("partner_create"):
                db.session.add(partner)
            flash(gettext("✅ تم إضافة الشريك بنجاح."), "success")
            return redirect(url_for("partners.index"))
        except Exception as e:
            _flash_operation_error(e)

    return render_template("partners/create.html", branches=branches, warehouses=warehouses)


# ── Detail & Edit ─────────────────────────────────────────────


@partners_bp.route("/<int:id>")
@login_required
@permission_required("view_reports")
def view(**kwargs):
    record_id = kwargs.pop("id")
    partner = tenant_query(Partner).filter_by(id=record_id).first_or_404()
    tid = _tenant_id()

    latest_dists, latest_txs = PartnerService.get_partner_activity(record_id, tid)
    linkable_customers = PartnerService.list_linkable_customers(tid)
    linked_customers = PartnerService.list_linked_customers(record_id, tid)
    distributable = [d for d in latest_dists if getattr(d, "status", "") in ("approved", "paid")]

    return render_template(
        "partners/view.html",
        partner=partner,
        latest_distributions=latest_dists,
        latest_transactions=latest_txs,
        balance_summary=partner.get_balance_summary(),
        linkable_customers=linkable_customers,
        linked_customers=linked_customers,
        distributable_distributions=distributable,
    )


@partners_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("manage_users")
def edit(**kwargs):
    record_id = kwargs.pop("id")
    partner = tenant_query(Partner).filter_by(id=record_id).first_or_404()
    tid = _tenant_id()
    from models import Branch, Warehouse

    branches = tenant_query(Branch).all()
    warehouses = tenant_query(Warehouse).all()

    if request.method == "POST":
        try:
            financials, error = _parse_partner_financials(request.form, existing=partner)
            if error:
                flash(error, "danger")
                return render_template("partners/edit.html", partner=partner, branches=branches, warehouses=warehouses)
            existing_scope = getattr(partner, "scope_type", None)
            scope_type = request.form.get("scope_type") or (
                existing_scope if isinstance(existing_scope, str) else "company"
            )
            scope_id = _bounded_int(request.form.get("scope_id"))
            existing_type = getattr(partner, "partner_type", None)
            partner_type = request.form.get("partner_type") or (
                existing_type if isinstance(existing_type, str) else "investor"
            )
            if scope_type == "company":
                scope_id = None
            error = _scope_validation_error(tid, scope_type, scope_id, partner_type)
            if error:
                flash(error, "danger")
                return render_template("partners/edit.html", partner=partner, branches=branches, warehouses=warehouses)
            try:
                start_date = _parse_optional_date(request.form.get("start_date")) or partner.start_date
                end_date = _parse_optional_date(request.form.get("end_date"))
            except ValueError as exc:
                refuse(exc, context="partners.edit", category=ErrorCategory.VALIDATION)
                return render_template("partners/edit.html", partner=partner, branches=branches, warehouses=warehouses)
            if end_date and start_date and end_date < start_date:
                flash(gettext("❌ تاريخ نهاية الشراكة قبل تاريخ بدايتها."), "danger")
                return render_template("partners/edit.html", partner=partner, branches=branches, warehouses=warehouses)
            if _scope_share_total_exceeds(
                tid, scope_type, scope_id, financials["share_percentage"], exclude_id=record_id
            ):
                flash(gettext("❌ مجموع نسب أرباح الشركاء في هذا النطاق يتجاوز 100%."), "danger")
                return render_template("partners/edit.html", partner=partner, branches=branches, warehouses=warehouses)

            partner.name = request.form.get("name", partner.name).strip()
            partner.name_en = request.form.get("name_en", partner.name_en).strip() or None
            partner.code = request.form.get("code", partner.code).strip() or None
            partner.scope_type = scope_type
            partner.scope_id = scope_id
            partner.partner_type = partner_type
            partner.start_date = start_date
            partner.end_date = end_date
            partner.phone = request.form.get("phone", "").strip() or None
            partner.email = request.form.get("email", "").strip() or None
            partner.address = request.form.get("address", "").strip() or None
            partner.id_number = request.form.get("id_number", "").strip() or None
            partner.investment_amount = financials["investment_amount"]
            partner.share_percentage = financials["share_percentage"]
            partner.fixed_monthly_amount = financials["fixed_monthly_amount"]
            partner.expense_share_percentage = financials["expense_share_percentage"]
            partner.loss_share_percentage = financials["loss_share_percentage"]
            partner.min_profit_threshold = financials["min_profit_threshold"]
            partner.is_active = request.form.get("is_active") == "on"
            partner.notes = request.form.get("notes", "").strip() or None
            partner.updated_at = datetime.now(UTC)

            with atomic_transaction("partner_edit"):
                db.session.flush()
            flash(gettext("✅ تم تحديث بيانات الشريك."), "success")
            return redirect(url_for("partners.view", id=record_id))
        except Exception as e:
            _flash_operation_error(e)

    return render_template("partners/edit.html", partner=partner, branches=branches, warehouses=warehouses)


# ── Statement ─────────────────────────────────────────────────


@partners_bp.route("/<int:id>/statement")
@login_required
@permission_required("view_reports")
def statement(**kwargs):
    record_id = kwargs.pop("id")
    partner = tenant_query(Partner).filter_by(id=record_id).first_or_404()

    end_date = _parse_date(request.args.get("end_date"))
    start_date = _parse_date(request.args.get("start_date"))
    if not request.args.get("start_date"):
        start_date = end_date.replace(day=1)

    stmt = PartnerService.get_partner_statement(partner.id, start_date, end_date)
    return render_template(
        "partners/statement.html",
        partner=partner,
        statement=stmt,
        start_date=start_date,
        end_date=end_date,
    )


# ── Distributions ─────────────────────────────────────────────


@partners_bp.route("/distributions")
@login_required
@permission_required("view_reports")
def distributions():
    tid = _tenant_id()
    status = request.args.get("status", "")
    kwargs = {"status": status}
    page = 1
    per_page = 20
    if request.args.get("page"):
        page = _bounded_int(request.args.get("page"), default=1)
        per_page = _bounded_int(request.args.get("per_page"), default=20, minimum=1, maximum=100)
        kwargs.update(page=page, per_page=per_page)
    dists = PartnerService.list_distributions(tid, **kwargs)
    total = PartnerService.count_distributions(tid, status) if "page" in kwargs else len(dists)
    pagination = {
        "page": page,
        "per_page": per_page,
        "total": int(total or 0),
        "pages": max(1, (int(total or 0) + per_page - 1) // per_page),
        "status": status,
    }
    return render_template("partners/distributions.html", distributions=dists, pagination=pagination)


@partners_bp.route("/distribute", methods=["GET", "POST"])
@login_required
@permission_required("manage_users")
def distribute():
    """توزيع أرباح فترة"""
    tid = _tenant_id()

    if request.method == "POST":
        start_raw = request.form.get("period_start")
        end_raw = request.form.get("period_end")
        if not start_raw or not end_raw:
            flash(gettext("❌ يجب تحديد تاريخي بداية ونهاية الفترة."), "danger")
        else:
            try:
                period_start = _parse_date(start_raw)
                period_end = _parse_date(end_raw)
                with atomic_transaction("partner_distribute"):
                    dist_ids = PartnerService.create_distributions(
                        tenant_id=int(tid or 0),
                        period_start=period_start,
                        period_end=period_end,
                        created_by=current_user.id,
                    )
                flash(
                    gettext("✅ تم إنشاء %(count)d توزيع مسودة.", count=len(dist_ids)),
                    "success",
                )
                return redirect(url_for("partners.distributions"))
            except Exception as e:
                _flash_operation_error(e)

    today = datetime.now(UTC).date()
    last_month_end = today.replace(day=1) - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)
    return render_template(
        "partners/distribute.html",
        default_start=last_month_start,
        default_end=last_month_end,
    )


@partners_bp.route("/distributions/<int:dist_id>/approve", methods=["POST"])
@login_required
@permission_required("manage_approvals")
def approve_distribution(dist_id):
    tid = _tenant_id()
    try:
        dist = tenant_query(PartnerProfitDistribution).filter_by(id=dist_id).first()
        owner = is_global_owner_user(current_user)
        if dist and not owner and dist.created_by == current_user.id:
            flash(gettext("❌ لا يمكن لمن أنشأ التوزيع اعتماده."), "danger")
            return redirect(url_for("partners.distributions"))
        with atomic_transaction("partner_approve_distribution"):
            if owner:
                ok = PartnerService.approve_distribution(dist_id, current_user.id, tenant_id=tid, approver=current_user)
            else:
                ok = PartnerService.approve_distribution(dist_id, current_user.id, tenant_id=tid)
        if ok:
            flash(gettext("✅ تم اعتماد التوزيع."), "success")
        else:
            flash(gettext("❌ لم يتم اعتماد التوزيع لتعارضه مع قاعدة الفصل بين المهام."), "danger")
    except Exception as e:
        _flash_operation_error(e)
    return redirect(url_for("partners.distributions"))


@partners_bp.route("/distributions/<int:dist_id>/pay", methods=["POST"])
@login_required
@permission_required("manage_payments")
def pay_distribution(dist_id):
    try:
        with atomic_transaction("partner_pay_distribution"):
            PartnerService.bind_actor(current_user.id)
            ok = PartnerService.pay_distribution(dist_id, tenant_id=_tenant_id())
        if ok:
            flash(gettext("✅ تم تسجيل الدفع."), "success")
        else:
            flash(gettext("❌ لم يتم تسجيل الدفع."), "danger")
    except Exception as e:
        _flash_operation_error(e)
    return redirect(url_for("partners.distributions"))


@partners_bp.route("/distributions/<int:dist_id>/cancel", methods=["POST"])
@login_required
@permission_required("manage_payments")
def cancel_distribution(dist_id):
    """Cancel a draft or reverse an approved distribution and its GL leg."""
    try:
        with atomic_transaction("partner_cancel_distribution"):
            PartnerService.bind_actor(current_user.id)
            ok = PartnerService.cancel_distribution(dist_id, tenant_id=_tenant_id(), cancelled_by=current_user.id)
        if ok:
            flash(gettext("✅ تم إلغاء التوزيع وعكس أثره المحاسبي."), "success")
        else:
            flash(gettext("❌ تعذر إلغاء التوزيع."), "danger")
    except Exception as e:
        _flash_operation_error(e)
    return redirect(url_for("partners.distributions"))


@partners_bp.route("/distributions/<int:dist_id>/reverse", methods=["POST"])
@login_required
@permission_required("manage_payments")
def reverse_distribution(dist_id):
    """Explicit reversal endpoint for an approved (unpaid) distribution."""
    try:
        with atomic_transaction("partner_reverse_distribution"):
            PartnerService.bind_actor(current_user.id)
            ok = PartnerService.reverse_distribution(dist_id, tenant_id=_tenant_id(), reversed_by=current_user.id)
        if ok:
            flash(gettext("✅ تم عكس التوزيع."), "success")
        else:
            flash(gettext("❌ تعذر عكس التوزيع."), "danger")
    except Exception as e:
        _flash_operation_error(e)
    return redirect(url_for("partners.distributions"))


# ── Manual Transaction ──────────────────────────────────────


@partners_bp.route("/<int:id>/tx", methods=["POST"])
@login_required
@permission_required("manage_payments")
def add_transaction(**kwargs):
    """إضافة حركة يدوية (مسحوبات / استثمار إضافي / تسوية)"""
    record_id = kwargs.pop("id")
    try:
        tx_type = request.form.get("transaction_type")
        amount = Decimal(str(request.form.get("amount", "0") or "0"))
        notes = request.form.get("notes", "").strip()
        distribution_id = None

        if tx_type in DISTRIBUTION_RESTRICTED_TYPES:
            # This authority is deliberately separate from manage_payments:
            # a cashier may move cash, but only an approver may create an
            # entitlement, and only against a real approved distribution.
            if not _may_approve_partner_distribution():
                flash(gettext("❌ صلاحية إنشاء حصة الأرباح غير متاحة."), "danger")
                return redirect(url_for("partners.view", id=record_id))
            distribution_id = _bounded_int(request.form.get("distribution_id"))
            dist = None
            if distribution_id:
                dist = (
                    tenant_query(PartnerProfitDistribution).filter_by(id=distribution_id, partner_id=record_id).first()
                )
            if not dist or dist.status not in ("approved", "paid"):
                flash(gettext("❌ الحصة يجب أن تكون مرتبطة بتوزيع معتمد."), "danger")
                return redirect(url_for("partners.view", id=record_id))
        elif tx_type not in MANUAL_TRANSACTION_TYPES:
            flash(gettext("❌ نوع الحركة غير مسموح."), "danger")
            return redirect(url_for("partners.view", id=record_id))

        if tx_type == "withdrawal":
            amount = -abs(amount)

        with atomic_transaction("partner_add_transaction"):
            tx_id = PartnerService.add_transaction(
                partner_id=record_id,
                transaction_type=tx_type or "",
                amount=amount,
                notes=notes,
                created_by=current_user.id,
                tenant_id=_tenant_id(),
                distribution_id=distribution_id,
            )
        if tx_id is None:
            flash(gettext("❌ الشريك غير موجود أو خارج نطاق المستأجر."), "danger")
            return redirect(url_for("partners.index"))
        flash(gettext("✅ تم تسجيل الحركة."), "success")
    except Exception as e:
        _flash_operation_error(e)
    return redirect(url_for("partners.view", id=record_id))


# ── API: Scope P&L preview ──────────────────────────────────


@partners_bp.route("/api/preview-pnl")
@login_required
@permission_required("view_reports")
def api_preview_pnl():
    """AJAX: preview P&L for a scope + period."""
    tid = _tenant_id()
    start = _parse_date(request.args.get("start"))
    end = _parse_date(request.args.get("end"))
    scope = request.args.get("scope_type", "company")
    if scope not in SCOPE_TYPES:
        scope = "company"
    scope_id = _bounded_int(request.args.get("scope_id"))
    if scope == "company":
        scope_id = None

    pnl = PartnerService.calculate_scope_profit(int(tid or 0), start, end, scope, scope_id)
    return success_response(data=pnl)


# ── API: dual-role (company partner + product partner) ────────


@partners_bp.route("/<int:id>/unified")
@login_required
@permission_required("view_reports")
def api_unified(**kwargs):
    """Combined one-person statement: company distributions + product commissions."""
    record_id = kwargs.pop("id")
    partner = tenant_query(Partner).filter_by(id=record_id).first_or_404()
    tid = _tenant_id()
    unified = PartnerService.get_unified_statement(partner.id, tid)
    payload = {
        "partner_id": unified["partner"].id,
        "partner_name": unified["partner"].name,
        "current_balance": unified["current_balance"],
        "company_total": unified["company_total"],
        "product_commissions_total": unified["product_commissions_total"],
        "combined_total": unified["combined_total"],
        "linked_customers": unified["linked_customers"],
        "distributions": [
            {
                "id": d.id,
                "period_start": str(d.period_start),
                "period_end": str(d.period_end),
                "scope_type": d.scope_type,
                "net_profit": float(d.net_profit or 0),
                "share_amount": float(d.share_amount or 0),
                "net_due": float(d.net_due or 0),
                "status": d.status,
            }
            for d in unified["distributions"]
        ],
    }
    return success_response(data=payload)


@partners_bp.route("/<int:id>/link-customer", methods=["POST"])
@login_required
@permission_required("manage_users")
def link_customer(**kwargs):
    """Link a product-level partner (Customer) to this company-level Partner."""
    record_id = kwargs.pop("id")
    partner = tenant_query(Partner).filter_by(id=record_id).first_or_404()
    customer_id = request.form.get("customer_id", type=int) or request.get_json(silent=True, force=False)
    if isinstance(customer_id, dict):
        customer_id = customer_id.get("customer_id")
    if not customer_id:
        flash(gettext("❌ حدّد العميل الشريك أولاً."), "danger")
        return redirect(url_for("partners.view", id=record_id))
    try:
        with atomic_transaction("partner_link_customer"):
            ok = PartnerService.link_product_partner(partner.id, int(customer_id), tenant_id=_tenant_id())
        if ok:
            flash(gettext("✅ تم ربط الشريك المنتجي بشريك الشركة."), "success")
        else:
            flash(gettext("❌ تعذر الربط (النطاق أو النوع غير صالح)."), "danger")
    except Exception as e:
        _flash_operation_error(e)
    return redirect(url_for("partners.view", id=record_id))


@partners_bp.route("/<int:id>/unlink-customer", methods=["POST"])
@login_required
@permission_required("manage_users")
def unlink_customer(**kwargs):
    """Remove a product-level partner link (documents stay untouched)."""
    record_id = kwargs.pop("id")
    tenant_query(Partner).filter_by(id=record_id).first_or_404()
    customer_id = request.form.get("customer_id", type=int)
    if not customer_id:
        flash(gettext("❌ حدّد العميل الشريك أولاً."), "danger")
        return redirect(url_for("partners.view", id=record_id))
    try:
        with atomic_transaction("partner_unlink_customer"):
            ok = PartnerService.unlink_product_partner(int(customer_id), partner_id=record_id, tenant_id=_tenant_id())
        if ok:
            flash(gettext("✅ تم فك الربط."), "success")
        else:
            flash(gettext("❌ تعذر فك الربط."), "danger")
    except Exception as e:
        _flash_operation_error(e)
    return redirect(url_for("partners.view", id=record_id))


# ── Optional identity linking to a separate, independent Customer ─────
# NOT a financial link; no journal/balance/payment/commission/distribution.
# Customer.partner_id (commission) and partner_id semantics are untouched.


def _partner_for_link(id):
    return tenant_query(Partner).filter_by(id=id).first_or_404()


@partners_bp.route("/<int:id>/link-identity-customer", methods=["POST"])
@login_required
@permission_required("manage_users")
def link_identity_customer(id):
    """ربط بعميل موجود (هوية فقط، منفصل عن العمولة)."""
    from services import customer_linking_service

    partner = _partner_for_link(id)
    raw = request.form.get("customer_id")
    if raw is None and request.is_json:
        raw = (request.get_json(silent=True) or {}).get("customer_id")
    try:
        with atomic_transaction("partner_link_identity_customer"):
            customer_linking_service.link_existing_customer(partner, raw)
        flash(gettext("تم ربط العميل بنجاح."), "success")
    except customer_linking_service.CustomerLinkingError as exc:
        flash(gettext("تعذّر ربط العميل: %(error)s", error=safe_error(exc, context=__name__)), "danger")
    return redirect(url_for("partners.view", id=id))


@partners_bp.route("/<int:id>/create-linked-identity-customer", methods=["POST"])
@login_required
@permission_required("manage_users")
def create_linked_identity_customer(id):
    """إنشاء عميل مرتبط (هوية فقط، منفصل عن العمولة)."""
    from services import customer_linking_service

    partner = _partner_for_link(id)
    name = (request.form.get("name") or "").strip()
    if request.is_json:
        body = request.get_json(silent=True) or {}
        name = (body.get("name") or name or "").strip()
    try:
        with atomic_transaction("partner_create_linked_identity_customer"):
            customer_linking_service.create_linked_customer(partner, name=name)
        flash(gettext("تم إنشاء عميل مرتبط بنجاح."), "success")
    except customer_linking_service.CustomerLinkingError as exc:
        flash(gettext("تعذّر إنشاء العميل المرتبط: %(error)s", error=safe_error(exc, context=__name__)), "danger")
    return redirect(url_for("partners.view", id=id))


@partners_bp.route("/<int:id>/unlink-identity-customer", methods=["POST"])
@login_required
@permission_required("manage_users")
def unlink_identity_customer(id):
    """إلغاء ربط العميل (الهوية فقط، لا يغيّر التاريخ المحاسبي، يتطلب تأكيداً صريحاً)."""
    from services import customer_linking_service

    partner = _partner_for_link(id)
    confirm = (request.form.get("confirm") or "").strip() == "1"
    if not confirm:
        flash(gettext("تأكيد فك الربط مطلوب."), "warning")
        return redirect(url_for("partners.view", id=id))
    with atomic_transaction("partner_unlink_identity_customer"):
        customer_linking_service.unlink_customer(partner)
    flash(gettext("تم إلغاء ربط العميل."), "success")
    return redirect(url_for("partners.view", id=id))
