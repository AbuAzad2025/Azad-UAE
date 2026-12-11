"""
🏪 Suppliers Routes - مسارات الموردين
إدارة الموردين: عرض، إضافة، تعديل، تقارير
"""

import re
from urllib.parse import urlparse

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
from sqlalchemy import desc, func

from extensions import db, limiter
from models import Payment, Purchase, PurchaseReturn, Supplier
from services.logging_core import LoggingCore
from services.supplier_service import SupplierService
from utils.api_response import success_response
from utils.branching import should_show_all_branch_columns
from utils.currency_utils import (
    get_system_default_currency,
    resolve_default_currency,
    resolve_tenant_base_currency,
)
from utils.db_safety import atomic_transaction
from utils.decorators import admin_required, branch_scope_id, permission_required
from utils.error_messages import ErrorMessages, safe_error
from utils.structured_logging import log_mutation
from utils.tenanting import get_active_tenant_id, tenant_get_or_404

suppliers_bp = Blueprint("suppliers", __name__, url_prefix="/suppliers")


def safe_float(value, default=0.0):
    """Parse a float from form data — returns *default* on empty/invalid input."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return default
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


_WEBSITE_SCHEME_RE = re.compile(r"https?")


def _safe_website_url(value: object) -> str:
    """Keep only http(s) URLs; a javascript:/data: URL is cleared."""
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return ""
    try:
        scheme = urlparse(text).scheme.lower()
    except ValueError:
        return ""
    return text if _WEBSITE_SCHEME_RE.fullmatch(scheme) else ""


def _scoped_supplier_query():
    return SupplierService.scoped_suppliers_query(branch_id=branch_scope_id())


def _supplier_in_scope(supplier_id):
    return SupplierService.supplier_in_branch_scope(supplier_id, branch_id=branch_scope_id())


def _supplier_scoped_totals(supplier_id):
    return SupplierService.supplier_scoped_totals(
        supplier_id,
        tenant_id=get_active_tenant_id(current_user),
        branch_id=branch_scope_id(),
    )


def _attach_supplier_branch_labels(suppliers):
    """Annotate suppliers with branch labels aggregated from purchases/payments."""
    if not suppliers:
        return

    label_map = SupplierService.supplier_branch_labels([s.id for s in suppliers])

    for supplier in suppliers:
        supplier.branch_labels = label_map.get(supplier.id, [])


@suppliers_bp.route("/")
@login_required
@permission_required("manage_suppliers")
def index():
    """قائمة الموردين"""
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)
    search = request.args.get("search", "", type=str)
    supplier_type = request.args.get("type", "", type=str)
    verified_filter = request.args.get("verified", "", type=str)
    include_inactive = request.args.get("include_inactive", "0") in {"1", "true", "yes", "on"}

    query = _scoped_supplier_query()
    if not include_inactive:
        query = query.filter_by(is_active=True)

    if search:
        search_filter = f"%{search}%"
        query = query.filter(
            db.or_(
                Supplier.name.ilike(search_filter),
                Supplier.company_name.ilike(search_filter),
                Supplier.phone.ilike(search_filter),
                Supplier.email.ilike(search_filter),
            )
        )

    if supplier_type:
        query = query.filter_by(supplier_type=supplier_type)
    if verified_filter == "verified":
        query = query.filter_by(is_verified=True)

    pagination = query.order_by(Supplier.name).paginate(page=page, per_page=per_page, error_out=False)

    scoped_stats_query = _scoped_supplier_query().filter_by(is_active=True)
    stats = {
        "total": scoped_stats_query.count(),
        "verified": scoped_stats_query.filter_by(is_verified=True).count(),
        "parts": scoped_stats_query.filter_by(supplier_type="parts").count(),
        "equipment": scoped_stats_query.filter_by(supplier_type="equipment").count(),
    }

    show_branch_columns = should_show_all_branch_columns(current_user)
    if show_branch_columns:
        _attach_supplier_branch_labels(pagination.items)

    return render_template(
        "suppliers/index.html",
        suppliers=pagination.items,
        pagination=pagination,
        stats=stats,
        show_branch_columns=show_branch_columns,
        search=search,
        type_filter=supplier_type,
        verified_filter=verified_filter,
        include_inactive=include_inactive,
    )


@suppliers_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("manage_suppliers")
@limiter.limit("10 per minute", methods=["POST"])
def create():
    """إضافة مورد جديد"""
    if request.method == "POST":
        try:
            supplier_type_value = (request.form.get("supplier_type") or "").strip()
            if not supplier_type_value:
                flash(gettext("⚠️ يرجى اختيار نوع المورد."), "warning")
                return render_template("suppliers/create.html")

            rating_value = (request.form.get("rating") or "").strip()
            rating = None
            if rating_value:
                try:
                    rating = int(rating_value)
                except ValueError:
                    flash(gettext("⚠️ قيمة التقييم غير صحيحة."), "warning")
                    return render_template("suppliers/create.html")

            from utils.field_validators import (
                normalize_phone_optional,
                validate_currency_code,
            )

            try:
                default_currency = resolve_default_currency()
            except Exception:
                default_currency = get_system_default_currency()

            initial_balance = safe_float(request.form.get("initial_balance"))

            # Check tenant supplier limit
            from utils.tenant_limits import TenantLimitError, check_suppliers_limit

            try:
                check_suppliers_limit()
            except TenantLimitError as e:
                flash(safe_error(e, context=__name__), "warning")
                return redirect(url_for("suppliers.create"))

            tid = get_active_tenant_id(current_user)
            from services.supplier_service import SupplierService

            supplier = SupplierService.create_supplier(
                tenant_id=tid,
                name=request.form.get("name") or "",
                name_en=request.form.get("name_en") or "",
                company_name=request.form.get("company_name") or "",
                phone=normalize_phone_optional(request.form.get("phone")) or "",
                phone2=normalize_phone_optional(request.form.get("phone2"), field_label="phone2") or "",
                email=request.form.get("email") or "",
                website=_safe_website_url(request.form.get("website")),
                address=request.form.get("address") or "",
                city=request.form.get("city") or "",
                country=request.form.get("country", "PS"),
                tax_number=request.form.get("tax_number") or "",
                commercial_registration=request.form.get("commercial_registration") or "",
                supplier_type=supplier_type_value,
                rating=rating if rating is not None else None,
                credit_limit=safe_float(request.form.get("credit_limit")),
                payment_terms_days=request.form.get("payment_terms_days", type=int, default=30),
                preferred_currency=validate_currency_code(request.form.get("preferred_currency", default_currency)),
                total_purchases_aed=initial_balance,
                total_paid_aed=0,
                notes=request.form.get("notes") or "",
                tags=request.form.get("tags") or "",
                is_verified=request.form.get("is_verified") == "on",
                created_by=current_user.id,
            )

            with atomic_transaction("supplier_creation"):
                db.session.flush()

                if initial_balance and initial_balance > 0:
                    from services.gl_posting import post_or_fail
                    from services.gl_service import GLService

                    GLService.ensure_core_accounts(tenant_id=tid)
                    opening_equity_account = GLService.get_account_code_for_concept(
                        "OPENING_BALANCE_EQUITY", tenant_id=tid
                    )
                    ap_account = GLService.get_account_code_for_concept("AP", tenant_id=tid)
                    post_or_fail(
                        lines=[
                            {
                                "account": opening_equity_account,
                                "concept_code": "OPENING_BALANCE_EQUITY",
                                "debit": initial_balance,
                                "credit": 0,
                                "description": gettext(f"رصيد افتتاحي للمورد {supplier.name}"),
                            },
                            {
                                "account": ap_account,
                                "concept_code": "AP",
                                "debit": 0,
                                "credit": initial_balance,
                                "description": gettext(f"رصيد افتتاحي للمورد {supplier.name}"),
                            },
                        ],
                        description=gettext(f"رصيد افتتاحي للمورد {supplier.name}"),
                        reference_type="supplier_opening",
                        reference_id=supplier.id,
                        tenant_id=tid,
                    )

                LoggingCore.log_audit("create", "suppliers", supplier.id)

            log_mutation("create", "Supplier", supplier.id, {"name": supplier.name})
            flash(gettext("✅ تم إضافة المورد بنجاح!"), "success")
            return redirect(url_for("suppliers.view", id=supplier.id))

        except Exception as e:
            current_app.logger.error(f"Error in supplier operation: {e}")
            flash(ErrorMessages.create_failed("supplier"), "danger")

    return render_template("suppliers/create.html")


@suppliers_bp.route("/<int:id>")
@login_required
@permission_required("manage_suppliers")
def view(**kwargs):
    """عرض تفاصيل المورد"""
    record_id = kwargs.pop("id")
    supplier = tenant_get_or_404(Supplier, record_id)
    if not _supplier_in_scope(record_id):
        return render_template("errors/403.html"), 403

    recent_purchases_query = supplier.purchases.filter_by(status="confirmed")
    if branch_scope_id() is not None:
        recent_purchases_query = recent_purchases_query.filter(Purchase.branch_id == branch_scope_id())
    recent_purchases = recent_purchases_query.order_by(desc(Purchase.purchase_date)).limit(10).all()
    _, total_amount, total_paid = _supplier_scoped_totals(record_id)

    stats = {
        "total_purchases": recent_purchases_query.count(),
        "total_amount": float(total_amount or 0),
        "balance": float((total_amount or 0) - (total_paid or 0)),
        "avg_purchase": 0,
    }

    if stats["total_purchases"] > 0:
        stats["avg_purchase"] = stats["total_amount"] / stats["total_purchases"]

    return render_template(
        "suppliers/view.html",
        supplier=supplier,
        recent_purchases=recent_purchases,
        stats=stats,
    )


@suppliers_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("manage_suppliers")
def edit(**kwargs):
    """تعديل المورد"""
    record_id = kwargs.pop("id")
    supplier = tenant_get_or_404(Supplier, record_id)
    if not _supplier_in_scope(record_id):
        return render_template("errors/403.html"), 403

    if request.method == "POST":
        try:
            supplier.name = request.form.get("name")
            supplier.name_en = request.form.get("name_en")
            supplier.company_name = request.form.get("company_name")
            from utils.field_validators import (
                normalize_phone_optional,
                validate_currency_code,
            )

            supplier.phone = normalize_phone_optional(request.form.get("phone"))
            supplier.phone2 = normalize_phone_optional(request.form.get("phone2"), field_label="phone2")
            supplier.email = request.form.get("email")
            supplier.website = _safe_website_url(request.form.get("website"))
            supplier.address = request.form.get("address")
            supplier.city = request.form.get("city")
            supplier.country = request.form.get("country")
            supplier.tax_number = request.form.get("tax_number")
            supplier.commercial_registration = request.form.get("commercial_registration")
            supplier_type_value = (request.form.get("supplier_type") or "").strip()
            supplier.supplier_type = supplier_type_value or None

            rating_value = (request.form.get("rating") or "").strip()
            supplier.rating = int(rating_value) if rating_value else None
            try:
                default_currency = resolve_default_currency()
            except Exception:
                default_currency = get_system_default_currency()
            supplier.credit_limit = request.form.get("credit_limit", type=float)
            supplier.payment_terms_days = request.form.get("payment_terms_days", type=int)
            supplier.preferred_currency = validate_currency_code(
                request.form.get("preferred_currency") or supplier.preferred_currency or default_currency
            )
            supplier.notes = request.form.get("notes")
            supplier.tags = request.form.get("tags")
            supplier.is_verified = request.form.get("is_verified") == "on"

            with atomic_transaction("supplier_edit"):
                db.session.flush()

            LoggingCore.log_audit("update", "suppliers", supplier.id)

            flash(gettext("✅ تم تحديث المورد بنجاح!"), "success")
            return redirect(url_for("suppliers.view", id=supplier.id))

        except Exception as e:
            current_app.logger.error(f"Error updating supplier {record_id}: {e}")
            flash(ErrorMessages.update_failed("supplier"), "danger")

    return render_template("suppliers/edit.html", supplier=supplier)


@suppliers_bp.route("/<int:id>/delete", methods=["POST"])
@login_required
@permission_required("manage_suppliers")
def delete(**kwargs):
    """حذف (إلغاء تفعيل) المورد"""
    record_id = kwargs.pop("id")
    supplier = tenant_get_or_404(Supplier, record_id)
    if not _supplier_in_scope(record_id):
        return render_template("errors/403.html"), 403

    try:
        # Check for related records preventing deletion
        tid = get_active_tenant_id(current_user)
        linked_counts = SupplierService.supplier_linked_counts(
            record_id,
            tenant_id=tid,
            branch_id=branch_scope_id(),
        )
        purchases_count = linked_counts["purchases"]
        payments_count = linked_counts["payments"]

        if purchases_count > 0 or payments_count > 0:
            supplier.is_active = False
            with atomic_transaction("supplier_soft_delete"):
                db.session.flush()
            flash(
                gettext(
                    f'⚠️ تم إلغاء تفعيل المورد "{supplier.name}" بدلاً من حذفه لوجود ({purchases_count} فاتورة شراء، {payments_count} دفعة) مرتبطة به.'
                ),
                "warning",
            )
        else:
            with atomic_transaction("supplier_hard_delete"):
                db.session.delete(supplier)
                db.session.flush()
            flash(gettext(f'✅ تم حذف المورد "{supplier.name}" نهائياً!'), "success")

        LoggingCore.log_audit("delete", "suppliers", supplier.id)

    except Exception as e:
        current_app.logger.error(f"Error deleting supplier {record_id}: {e}")
        try:
            supplier.is_active = False
            with atomic_transaction("supplier_delete_fallback"):
                db.session.flush()
            flash(
                gettext(
                    f'⚠️ تعذر الحذف النهائي للمورد "{supplier.name}" بسبب ارتباطات في قاعدة البيانات. تم إلغاء تفعيله بدلاً من ذلك.'
                ),
                "warning",
            )
        except Exception as inner_e:
            current_app.logger.error(f"Error falling back to soft delete for supplier {record_id}: {inner_e}")
            flash(ErrorMessages.delete_failed("supplier"), "danger")

    return redirect(url_for("suppliers.index"))


@suppliers_bp.route("/<int:id>/statement/print")
@login_required
@admin_required
def print_statement(**kwargs):
    """طباعة كشف حساب المورد — موحد عبر printing facade."""
    from routes.printing import print_supplier_statement

    record_id = kwargs.pop("id")
    return print_supplier_statement(record_id)


@suppliers_bp.route("/<int:id>/statement")
@login_required
@admin_required
def statement(**kwargs):
    """كشف حساب المورد مع الرصيد الجاري والتصفية حسب التاريخ"""
    from datetime import datetime

    from models.maintenance import MaintenancePurchaseOrder

    record_id = kwargs.pop("id")
    supplier = tenant_get_or_404(Supplier, record_id)
    if not _supplier_in_scope(record_id):
        return render_template("errors/403.html"), 403

    date_from = request.args.get("date_from", type=str)
    date_to = request.args.get("date_to", type=str)
    if date_from and date_to and date_from > date_to:
        flash(
            gettext("⚠️ تاريخ البداية بعد تاريخ النهاية — تم تبديلهما تلقائياً."),
            "warning",
        )
        date_from, date_to = date_to, date_from

    tid = get_active_tenant_id(current_user)
    _statement_base_currency = resolve_tenant_base_currency(tenant_id=tid)
    purchases_q = supplier.purchases.filter_by(status="confirmed", tenant_id=tid)
    # Include both outgoing payments (credit) and incoming refunds (debit) so
    # the statement balance matches the supplier's ledger balance.
    payments_q, returns_q = SupplierService.statement_ledger_queries(
        record_id,
        tenant_id=tid,
        branch_id=branch_scope_id(),
    )
    # Spare parts bought by the workshop are payables to this same supplier.
    maintenance_q = SupplierService.maintenance_purchase_query(
        record_id,
        tenant_id=tid,
        branch_id=branch_scope_id(),
    )

    # الرصيد الافتتاحي من استعلامات مستقلة لما قبل الفترة — الاستعلامات
    # الرئيسية ستُصفّى على >= date_from فلا يمكن استخلاصه منها.
    def _payment_affects_balance(pm):
        return bool(pm.payment_confirmed) or (pm.payment_method == "cheque" and not pm.rejection_reason)

    opening_balance = SupplierService.preperiod_opening_balance(
        record_id,
        date_from,
        tenant_id=tid,
        branch_id=branch_scope_id(),
    )

    _maintenance_date = func.date(
        func.coalesce(MaintenancePurchaseOrder.received_at, MaintenancePurchaseOrder.order_date)
    )
    if date_from:
        purchases_q = purchases_q.filter(func.date(Purchase.purchase_date) >= date_from)
        payments_q = payments_q.filter(func.date(Payment.payment_date) >= date_from)
        returns_q = returns_q.filter(func.date(PurchaseReturn.return_date) >= date_from)
        maintenance_q = maintenance_q.filter(_maintenance_date >= date_from)
    if date_to:
        purchases_q = purchases_q.filter(func.date(Purchase.purchase_date) <= date_to)
        payments_q = payments_q.filter(func.date(Payment.payment_date) <= date_to)
        returns_q = returns_q.filter(func.date(PurchaseReturn.return_date) <= date_to)
        maintenance_q = maintenance_q.filter(_maintenance_date <= date_to)

    purchases = purchases_q.order_by(Purchase.purchase_date.asc()).all()
    payments = payments_q.order_by(Payment.payment_date.asc()).all()
    returns_list = returns_q.order_by(PurchaseReturn.return_date.asc()).all()
    maintenance_orders = maintenance_q.order_by(_maintenance_date.asc()).all()

    transactions = []
    for p in purchases:
        transactions.append(
            {
                "date": p.purchase_date,
                "type": "purchase",
                "reference": p.purchase_number,
                "debit": float(p.base_amount or 0),
                "credit": 0,
                "balance": 0,
                "currency": p.currency or _statement_base_currency,
                "exchange_rate": float(p.exchange_rate or 1),
                "description": gettext("فاتورة شراء"),
                "amount": float(p.total_amount or 0),
                "base_amount": float(p.base_amount or 0),
            }
        )
    for mo in maintenance_orders:
        base_amount = SupplierService.maintenance_purchase_base_amount(mo)
        transactions.append(
            {
                "date": mo.received_at or mo.order_date,
                "type": "maintenance_purchase",
                "reference": mo.po_number,
                "debit": base_amount,
                "credit": 0,
                "balance": 0,
                "currency": mo.currency or _statement_base_currency,
                "exchange_rate": float(mo.exchange_rate or 1),
                "description": gettext("فاتورة شراء قطع صيانة"),
                "amount": float(mo.total_amount or 0),
                "base_amount": base_amount,
            }
        )
    for pm in payments:
        pm_amount = float(pm.amount_aed or 0)
        # A payment affects the balance when it is confirmed, or when it is a
        # still-pending cheque (issuing an outgoing cheque reduces AP
        # immediately). Bounced/cancelled cheques carry a rejection_reason and
        # have had their AP restored, so they have no effect.
        affects_balance = _payment_affects_balance(pm)
        # Outgoing payments reduce the balance owed (credit); incoming refunds
        # from the supplier offset AP and increase the balance owed (debit).
        is_refund = pm.direction == "incoming"
        transactions.append(
            {
                "date": pm.payment_date,
                "type": "refund" if is_refund else "payment",
                "reference": pm.payment_number or pm.reference_number or "",
                "debit": (pm_amount if affects_balance else 0) if is_refund else 0,
                "credit": 0 if is_refund else (pm_amount if affects_balance else 0),
                "balance": 0,
                "currency": pm.currency or _statement_base_currency,
                "exchange_rate": float(pm.exchange_rate or 1),
                "description": (
                    gettext(f"استرداد من المورد - {pm.payment_method}")
                    if is_refund
                    else gettext(f"دفعة - {pm.payment_method}")
                ),
                "amount": float(pm.amount or 0),
                "base_amount": pm_amount,
                "payment_method": pm.payment_method,
                "payment_confirmed": pm.payment_confirmed,
                "payment_number": pm.payment_number,
                "payment_date": pm.payment_date,
                "cheque_number": pm.cheque_number,
                "cheque_bank": pm.bank_name,
                "cheque_due_date": pm.cheque_date,
                "notes": pm.notes or "",
            }
        )

    # مرتجعات المشتريات: دائن يقلل المستحق للمورد.
    # المبالغ بالعملة الأساسية (amount_aed) — لا جمع لعملات مختلفة.
    for pr in returns_list:
        transactions.append(
            {
                "date": pr.return_date,
                "type": "return",
                "reference": pr.return_number,
                "debit": 0,
                "credit": float(pr.amount_aed or 0),
                "balance": 0,
                "currency": pr.currency or _statement_base_currency,
                "exchange_rate": float(pr.exchange_rate or 1),
                "description": gettext("مرتجع مشتريات"),
                "amount": float(pr.total_amount or 0),
                "base_amount": float(pr.amount_aed or 0),
            }
        )

    # توحيد التواريخ قبل الفرز — المرتجعات aware والمشتريات من قاعدة
    # البيانات naive، والمقارنة المختلطة تفشل.
    def _sort_key(trans):
        d = trans.get("date")
        if d is None:
            return datetime.min
        if isinstance(d, datetime):
            return d.replace(tzinfo=None) if d.tzinfo else d
        return datetime(d.year, d.month, d.day)

    transactions.sort(key=_sort_key)

    if date_from:
        # Insert opening balance entry
        transactions.insert(
            0,
            {
                "date": date_from,
                "type": "opening",
                "reference": "",
                "debit": 0,
                "credit": 0,
                "balance": opening_balance,
                "currency": _statement_base_currency,
                "exchange_rate": 1,
                "description": gettext("الرصيد الافتتاحي"),
            },
        )

    running_balance = opening_balance if date_from else 0
    for t in transactions:
        if t["type"] != "opening":
            running_balance += t["debit"] - t["credit"]
        t["balance"] = running_balance

    # KPIs must describe the period actually shown, not the lifetime totals
    # stored on the supplier row (which ignore both date filters and branch
    # scope).
    period_purchases_total = sum(t["debit"] for t in transactions if t["type"] in {"purchase", "maintenance_purchase"})

    return render_template(
        "suppliers/statement.html",
        supplier=supplier,
        transactions=transactions,
        final_balance=running_balance,
        period_purchases_total=period_purchases_total,
        filters={"date_from": date_from or "", "date_to": date_to or ""},
    )


@suppliers_bp.route("/api/search")
@login_required
@permission_required("manage_suppliers")
def api_search():
    """API endpoint للبحث عن الموردين"""
    try:
        query = request.args.get("q", "")
        request.args.get("page", 1, type=int)
        per_page = 20

        if query and len(query) >= 1:
            suppliers = (
                _scoped_supplier_query()
                .filter(
                    Supplier.is_active,
                    db.or_(
                        Supplier.name.ilike(f"%{query}%"),
                        Supplier.phone.ilike(f"%{query}%"),
                        Supplier.email.ilike(f"%{query}%"),
                    ),
                )
                .order_by(Supplier.name)
                .limit(per_page)
                .all()
            )
        else:
            suppliers = _scoped_supplier_query().filter_by(is_active=True).order_by(Supplier.name).limit(per_page).all()

        results = []
        for s in suppliers:
            _, total_purchases, total_paid = _supplier_scoped_totals(s.id)
            results.append(
                {
                    "id": s.id,
                    "name": s.name,
                    "phone": s.phone or "",
                    "text": f"{s.name} - {s.phone}" if s.phone else s.name,
                    "supplier_type": s.supplier_type,
                    "balance": float((total_purchases or 0) - (total_paid or 0)),
                }
            )

        return success_response(data=results)
    except Exception as e:
        print(f"Error in supplier search API: {e}")
        return success_response(data=[])


# ── Optional identity linking to a separate, independent Customer ─────
# This is NOT a financial link: it creates no journal, balance, payment,
# commission or distribution. Customer.partner_id (commission) is untouched.


def _supplier_for_link(id):
    supplier = tenant_get_or_404(Supplier, id)
    if not _supplier_in_scope(id):
        return None
    return supplier


@suppliers_bp.route("/<int:id>/link-customer", methods=["POST"])
@login_required
@permission_required("manage_suppliers")
def link_customer(id):
    """ربط بعميل موجود"""
    from services import customer_linking_service

    supplier = _supplier_for_link(id)
    if supplier is None:
        return render_template("errors/403.html"), 403
    raw = request.form.get("customer_id")
    if raw is None and request.is_json:
        raw = (request.get_json(silent=True) or {}).get("customer_id")
    try:
        with atomic_transaction("supplier_link_customer"):
            customer_linking_service.link_existing_customer(supplier, raw)
        flash(gettext("تم ربط العميل بنجاح."), "success")
    except customer_linking_service.CustomerLinkingError as exc:
        flash(gettext("تعذّر ربط العميل: %(error)s", error=safe_error(exc, context=__name__)), "danger")
    return redirect(url_for("suppliers.view", id=id))


@suppliers_bp.route("/<int:id>/create-linked-customer", methods=["POST"])
@login_required
@permission_required("manage_suppliers")
def create_linked_customer(id):
    """إنشاء عميل مرتبط"""
    from services import customer_linking_service

    supplier = _supplier_for_link(id)
    if supplier is None:
        return render_template("errors/403.html"), 403
    name = (request.form.get("name") or "").strip()
    if request.is_json:
        body = request.get_json(silent=True) or {}
        name = (body.get("name") or name or "").strip()
    try:
        with atomic_transaction("supplier_create_linked_customer"):
            customer_linking_service.create_linked_customer(supplier, name=name)
        flash(gettext("تم إنشاء عميل مرتبط بنجاح."), "success")
    except customer_linking_service.CustomerLinkingError as exc:
        flash(gettext("تعذّر إنشاء العميل المرتبط: %(error)s", error=safe_error(exc, context=__name__)), "danger")
    return redirect(url_for("suppliers.view", id=id))


@suppliers_bp.route("/<int:id>/unlink-customer", methods=["POST"])
@login_required
@permission_required("manage_suppliers")
def unlink_customer(id):
    """إلغاء ربط العميل (يتطلب تأكيداً صريحاً)."""
    from services import customer_linking_service

    supplier = _supplier_for_link(id)
    if supplier is None:
        return render_template("errors/403.html"), 403
    confirm = (request.form.get("confirm") or "").strip() == "1"
    if not confirm:
        flash(gettext("تأكيد فك الربط مطلوب."), "warning")
        return redirect(url_for("suppliers.view", id=id))
    with atomic_transaction("supplier_unlink_customer"):
        customer_linking_service.unlink_customer(supplier)
    flash(gettext("تم إلغاء ربط العميل."), "success")
    return redirect(url_for("suppliers.view", id=id))
