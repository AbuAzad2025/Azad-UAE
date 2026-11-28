import re
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask import (
    session as flask_session,
)
from flask_babel import gettext
from flask_login import current_user, login_required

from extensions import db, limiter
from models import Product
from models.store_provisional_order import StoreProvisionalOrder
from models.tenant import Tenant
from services.azad_platform_fee_service import AzadPlatformFeeService
from services.logging_core import LoggingCore
from services.stock_service import StockService
from services.store_analytics_service import StoreAnalyticsService
from services.store_coupon_service import StoreCouponService
from services.store_order_service import STATUS_LABELS_AR, StoreOrderService
from services.store_payment_method_service import StorePaymentMethodService
from services.store_pricing_service import StorePricingService
from services.store_service import StoreService
from services.store_whatsapp_service import StoreWhatsAppService
from utils.branching import get_branch_stock_map
from utils.currency_utils import convert_and_quantize_aed
from utils.db_safety import atomic_transaction
from utils.decorators import enforce_resource_limit, permission_required
from utils.error_messages import ErrorMessages, safe_error
from utils.feature_guards import install_feature_gate
from utils.helpers import save_uploaded_file
from utils.tenanting import get_active_tenant_id

store_bp = Blueprint("store", __name__, url_prefix="/store")
install_feature_gate(store_bp, "store")


def _tenant_id():
    tid = get_active_tenant_id(current_user)
    if tid is None:
        abort(403)
    return int(tid)


@store_bp.route("/admin")
@login_required
@permission_required("manage_store")
def admin_index():
    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)
    online_wh = StoreService.get_online_warehouse(tenant_id, create=False)
    visible_count = StoreService.count_visible_products(tenant_id) if online_wh else 0
    stock_map = StoreService.online_stock_map(tenant_id) if online_wh else {}
    total_units = sum((qty for qty in stock_map.values()), Decimal("0"))
    platform_stores_on = StoreService.stores_globally_enabled()
    pending_orders = StoreOrderService.order_counts(tenant_id)["pending"]
    low_stock = StoreAnalyticsService.low_stock_products(tenant_id)
    stats = StoreAnalyticsService.order_stats(tenant_id)

    fee_accrued_rows = AzadPlatformFeeService.get_accrued_summary(tenant_id)
    fee_accrued_total = fee_accrued_rows[0]["total_fee_aed"] if fee_accrued_rows else Decimal("0")
    fee_report = AzadPlatformFeeService.get_settlement_report(tenant_id)
    fee_status_counts = {"accrued": 0, "settled": 0, "paid": 0}
    for fee in fee_report["items"]:
        if fee.status in fee_status_counts:
            fee_status_counts[fee.status] += 1

    return render_template(
        "store/admin_index.html",
        store=store,
        online_warehouse=online_wh,
        visible_count=visible_count,
        total_units=total_units,
        platform_stores_on=platform_stores_on,
        pending_orders=pending_orders,
        low_stock=low_stock,
        stats=stats,
        fee_accrued_total=fee_accrued_total,
        fee_status_counts=fee_status_counts,
    )


@store_bp.route("/admin/settings", methods=["GET", "POST"])
@login_required
@permission_required("manage_store")
@enforce_resource_limit("storage")
def admin_settings():
    tenant_id = _tenant_id()
    store = StoreService.ensure_tenant_store(tenant_id)
    online_wh = StoreService.ensure_online_warehouse(tenant_id)
    if store.warehouse_id != online_wh.id:
        store.warehouse_id = online_wh.id

    if request.method == "POST":
        try:
            with atomic_transaction("store_settings"):
                is_enabled = request.form.get("is_enabled") == "on"
                if store.platform_disabled and is_enabled:
                    is_enabled = False
                    flash(
                        gettext("تم تعطيل هذا المتجر من قبل مالك المنصة، ولا يمكنك تفعيله."),
                        "warning",
                    )
                title = (request.form.get("title") or "").strip()
                tagline = (request.form.get("tagline") or "").strip()
                phone = (request.form.get("phone") or "").strip()
                whatsapp = (request.form.get("whatsapp") or "").strip()
                email = (request.form.get("email") or "").strip()
                slug_raw = request.form.get("store_slug") or store.store_slug
                slug = StoreService.validate_slug(slug_raw)
                slug = StoreService.ensure_unique_slug(slug, tenant_id=tenant_id)

                if is_enabled and not title:
                    raise ValueError(gettext("عنوان المتجر مطلوب عند التفعيل."))

                store.is_enabled = is_enabled
                store.store_slug = slug
                store.title = title or store.title
                store.tagline = tagline or None
                store.phone = phone or None
                store.whatsapp = whatsapp or None
                store.email = email or None
                store.warehouse_id = online_wh.id

                min_raw = (request.form.get("min_order_amount") or "").strip()
                if min_raw:
                    try:
                        min_value = Decimal(str(min_raw))
                    except (ArithmeticError, ValueError):
                        raise ValueError(gettext("الحد الأدنى للطلب يجب أن يكون رقماً صالحاً."))
                    if min_value < 0:
                        raise ValueError(gettext("الحد الأدنى للطلب يجب أن يكون رقماً صالحاً."))
                    store.min_order_amount = min_value
                else:
                    store.min_order_amount = None
                dc_raw = (request.form.get("display_currency") or "").strip().upper()[:3]
                store.display_currency = dc_raw or None
                store.delivery_note = (request.form.get("delivery_note") or "").strip() or None

                store.meta_title = (request.form.get("meta_title") or "").strip() or None
                store.meta_description = (request.form.get("meta_description") or "").strip() or None
                store.meta_keywords = (request.form.get("meta_keywords") or "").strip() or None
                store.meta_title_en = (request.form.get("meta_title_en") or "").strip() or None
                store.meta_description_en = (request.form.get("meta_description_en") or "").strip() or None
                store.return_policy_ar = (request.form.get("return_policy_ar") or "").strip() or None
                store.return_policy_en = (request.form.get("return_policy_en") or "").strip() or None
                store.notify_whatsapp_on_order = request.form.get("notify_whatsapp_on_order") == "on"
                store.notify_email_on_order = request.form.get("notify_email_on_order") == "on"

                threshold_raw = (request.form.get("low_stock_threshold") or "").strip()
                if threshold_raw:
                    try:
                        threshold_value = Decimal(str(threshold_raw))
                    except (ArithmeticError, ValueError):
                        raise ValueError(gettext("حد المخزون المنخفض يجب أن يكون رقماً صالحاً."))
                    if threshold_value < 0:
                        raise ValueError(gettext("حد المخزون المنخفض يجب أن يكون رقماً صالحاً."))
                    store.low_stock_threshold = threshold_value
                else:
                    store.low_stock_threshold = Decimal("5")

                subdomain_raw = (request.form.get("subdomain") or "").strip()
                if subdomain_raw:
                    subdomain = StoreService.normalize_subdomain(subdomain_raw)
                    store.subdomain = StoreService.ensure_unique_subdomain(subdomain, tenant_id=tenant_id)
                else:
                    store.subdomain = None

                custom_domain = (request.form.get("custom_domain") or "").strip().lower()
                if custom_domain:
                    clash = StoreService.find_custom_domain_clash(custom_domain, exclude_tenant_id=tenant_id)
                    if clash:
                        raise ValueError(gettext("النطاق المخصص مستخدم من متجر آخر."))
                store.custom_domain = custom_domain or None

                logo_file = request.files.get("logo")
                if logo_file and logo_file.filename:
                    logo_path = save_uploaded_file(
                        logo_file,
                        "uploads/store_logos",
                        {"png", "jpg", "jpeg", "webp", "gif"},
                    )
                    if logo_path:
                        store.logo_path = logo_path

                LoggingCore.log_audit("update", "tenant_stores", store.id)
            flash(gettext("تم حفظ إعدادات المتجر."), "success")
            return redirect(url_for("store.admin_index"))
        except ValueError as exc:
            current_app.logger.warning(f"ValueError in store settings: {exc}")
            flash(safe_error(exc, context=__name__), "warning")
        except Exception as exc:
            current_app.logger.error(f"Error saving store settings: {exc}")
            flash(ErrorMessages.action_failed(gettext("حفظ الإعدادات")), "danger")

    return render_template(
        "store/admin_settings.html",
        store=store,
        online_warehouse=online_wh,
    )


@store_bp.route("/admin/catalog")
@login_required
@permission_required("manage_store")
def admin_catalog():
    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)
    online_wh = StoreService.get_online_warehouse(tenant_id, create=False)
    include_zero = request.args.get("all") == "1"
    search = (request.args.get("search") or "").strip()
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = 20
    products, stock_map = StoreService.get_catalog_products(tenant_id, include_zero=include_zero)

    all_rows = []
    for product in products:
        qty = stock_map.get(product.id, Decimal("0"))
        if search and search.lower() not in (
            f"{product.name or ''} {product.name_ar or ''} {product.sku or ''}".lower()
        ):
            continue
        all_rows.append({"product": product, "quantity": qty})

    total = len(all_rows)
    start = (page - 1) * per_page
    rows = all_rows[start : start + per_page]

    class _Pagination:
        def __init__(self, items, page, per_page, total):
            self.items = items
            self.page = page
            self.per_page = per_page
            self.total = total
            self.pages = (total + per_page - 1) // per_page if per_page else 0
            self.has_prev = page > 1
            self.has_next = page < self.pages
            self.prev_num = page - 1 if self.has_prev else None
            self.next_num = page + 1 if self.has_next else None

        def iter_pages(self, left_edge=2, left_current=2, right_current=3, right_edge=2):
            last = 0
            for num in range(1, self.pages + 1):
                if (
                    num <= left_edge
                    or (self.page - left_current - 1 < num < self.page + right_current)
                    or num > self.pages - right_edge
                ):
                    if last + 1 != num:
                        yield None
                    yield num
                    last = num

    pagination = _Pagination(rows, page, per_page, total)
    tenant = db.session.get(Tenant, tenant_id)
    currency = StorePricingService.resolve_display_currency(store, tenant)

    return render_template(
        "store/admin_catalog.html",
        store=store,
        online_warehouse=online_wh,
        rows=rows,
        include_zero=include_zero,
        search=search,
        pagination=pagination,
        currency=currency,
    )


@store_bp.route("/admin/prices", methods=["GET", "POST"])
@login_required
@permission_required("manage_store")
def admin_prices():
    """Manage per-currency store prices for products.

    GET:  Show the price management table with current StoreProductPrice rows.
    POST: Create or update a StoreProductPrice for a product + currency.
    """
    from models.store_product_price import StoreProductPrice

    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)
    online_wh = StoreService.get_online_warehouse(tenant_id, create=False)

    # Build product -> prices map
    products = Product.query.filter_by(tenant_id=tenant_id, is_active=True).order_by(Product.name.asc()).all()
    prices = StoreProductPrice.query.filter_by(tenant_id=tenant_id).all()
    price_map: dict[int, dict[str, StoreProductPrice]] = {}
    for p in prices:
        price_map.setdefault(p.product_id, {})[p.currency_code] = p

    currencies = ["USD", "AED", "ILS", "SAR"]

    if request.method == "POST":
        try:
            with atomic_transaction("store_price_save"):
                product_id = int(request.form.get("product_id", 0))
                if not product_id:
                    raise ValueError(gettext("المنتج والعملة والسعر مطلوبان."))

                product = Product.query.filter_by(id=product_id, tenant_id=tenant_id).first()
                if not product:
                    raise ValueError(gettext("المنتج غير موجود."))

                # The modal posts one row per currency: price_<CCY>,
                # default_<CCY>, active_<CCY>. Accept the legacy single-
                # currency names as well so older bookmarks keep working.
                entries = []
                for currency_code in currencies:
                    price_raw = (request.form.get(f"price_{currency_code}") or "").strip()
                    if price_raw:
                        entries.append(
                            (
                                currency_code,
                                price_raw,
                                request.form.get(f"default_{currency_code}") == "on",
                                request.form.get(f"active_{currency_code}") == "on",
                            )
                        )
                legacy_price = (request.form.get("price") or "").strip()
                legacy_currency = (request.form.get("currency_code") or "").strip().upper()
                if legacy_price or legacy_currency:
                    entries.append(
                        (
                            legacy_currency,
                            legacy_price,
                            request.form.get("is_default") == "on",
                            request.form.get("is_active") == "on",
                        )
                    )

                for currency_code, price_raw, is_default, is_active in entries:
                    if not currency_code or not price_raw:
                        raise ValueError(gettext("المنتج والعملة والسعر مطلوبان."))
                    try:
                        price_val = Decimal(str(price_raw))
                    except (InvalidOperation, ValueError):
                        raise ValueError(gettext("السعر يجب أن يكون رقماً.")) from None
                    if not price_val.is_finite():
                        raise ValueError(gettext("السعر يجب أن يكون رقماً."))
                    if price_val < 0:
                        raise ValueError(gettext("السعر لا يمكن أن يكون سالباً."))

                    # If setting default, unset other defaults for this product+currency
                    if is_default:
                        StoreProductPrice.query.filter_by(
                            tenant_id=tenant_id,
                            product_id=product_id,
                            currency_code=currency_code,
                            is_default=True,
                        ).update({"is_default": False})

                    existing = StoreProductPrice.query.filter_by(
                        tenant_id=tenant_id,
                        product_id=product_id,
                        currency_code=currency_code,
                    ).first()

                    if existing:
                        existing.price = price_val
                        existing.is_active = is_active
                        existing.is_default = is_default
                        existing.source = "manual"
                    else:
                        new_price = StoreProductPrice(
                            tenant_id=tenant_id,
                            product_id=product_id,
                            currency_code=currency_code,
                            price=price_val,
                            is_active=is_active,
                            is_default=is_default,
                            source="manual",
                        )
                        db.session.add(new_price)
                if not entries:
                    raise ValueError(gettext("السعر مطلوب."))
                db.session.flush()
                LoggingCore.log_audit("update", "store_product_prices", product_id)
            flash(gettext("تم حفظ السعر بنجاح."), "success")
        except ValueError as exc:
            current_app.logger.warning(f"ValueError saving store price: {exc}")
            flash(safe_error(exc, context=__name__), "warning")
        except Exception as exc:
            current_app.logger.error(f"Error saving store price: {exc}")
            flash(ErrorMessages.action_failed(gettext("حفظ السعر")), "danger")
        return redirect(url_for("store.admin_prices"))

    return render_template(
        "store/admin_prices.html",
        store=store,
        online_warehouse=online_wh,
        products=products,
        price_map=price_map,
        currencies=currencies,
    )


@store_bp.route("/admin/transfer", methods=["GET", "POST"])
@login_required
@permission_required("manage_store")
def admin_transfer():
    tenant_id = _tenant_id()
    store = StoreService.ensure_tenant_store(tenant_id)
    online_wh = StoreService.ensure_online_warehouse(tenant_id)
    physical_warehouses = StoreService.get_physical_warehouses(tenant_id, user=current_user)

    products = StoreService.list_active_products(tenant_id)

    if request.method == "POST":
        try:
            with atomic_transaction("stock_transfer"):
                direction = request.form.get("direction", "to_online")
                product_id = request.form.get("product_id", type=int)
                source_id = request.form.get("source_warehouse_id", type=int)
                quantity = request.form.get("quantity", type=float)
                notes = (request.form.get("notes") or "").strip()

                if not product_id or not quantity or quantity <= 0:
                    raise ValueError(gettext("اختر منتجاً وكمية صحيحة."))

                StoreService.get_transfer_product(tenant_id, product_id)

                if direction == "to_online":
                    if not source_id:
                        raise ValueError(gettext("اختر المستودع المصدر."))
                    if source_id not in [w.id for w in physical_warehouses]:
                        raise ValueError(gettext("المستودع المحدد غير صالح أو غير متاح لك."))
                    from_id, to_id = source_id, online_wh.id
                    label = notes or gettext("نشر للمتجر — تحويل إلى مستودع أونلاين")
                else:
                    if not source_id:
                        source_id = online_wh.id
                    if source_id not in [w.id for w in physical_warehouses] and source_id != online_wh.id:
                        raise ValueError(gettext("المستودع المحدد غير صالح أو غير متاح لك."))
                    from_id, to_id = online_wh.id, source_id
                    label = notes or gettext("سحب من المتجر — تحويل من مستودع أونلاين")

                StockService.transfer_stock(
                    product_id=product_id,
                    from_warehouse_id=from_id,
                    to_warehouse_id=to_id,
                    quantity=quantity,
                    notes=label,
                    user=current_user,
                )
                LoggingCore.log_audit("transfer", "stock_movements", product_id)
            flash(gettext("تم تحويل المخزون بنجاح."), "success")
            return redirect(url_for("store.admin_catalog"))
        except ValueError as exc:
            current_app.logger.warning(f"ValueError in stock transfer: {exc}")
            flash(safe_error(exc, context=__name__), "warning")
        except Exception as exc:
            current_app.logger.error(f"Error transferring stock: {exc}")
            flash(ErrorMessages.action_failed(gettext("تحويل المخزون")), "danger")

    online_stock = StoreService.online_stock_map(tenant_id, [p.id for p in products])
    physical_ids = [w.id for w in physical_warehouses]
    physical_stock = {}
    for wh_id in physical_ids:
        physical_stock[wh_id] = get_branch_stock_map(
            product_ids=[p.id for p in products],
            warehouse_ids=[wh_id],
        )

    return render_template(
        "store/admin_transfer.html",
        store=store,
        online_warehouse=online_wh,
        physical_warehouses=physical_warehouses,
        products=products,
        online_stock=online_stock,
        physical_stock=physical_stock,
    )


@store_bp.route("/admin/orders")
@login_required
@permission_required("manage_store")
def admin_orders():
    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)
    page = request.args.get("page", 1, type=int) or 1
    page = max(1, min(page, 1000))
    status_filter = (request.args.get("status") or "").strip().lower()
    per_page = 20
    pagination = StoreService.online_orders_query(tenant_id, status_filter).paginate(
        page=page,
        per_page=per_page,
        error_out=False,
    )
    payment_methods = {m.code: m for m in StorePaymentMethodService.list_all(tenant_id=tenant_id)}
    return render_template(
        "store/admin_orders.html",
        store=store,
        orders=pagination.items,
        pagination=pagination,
        status_filter=status_filter,
        order_counts=StoreOrderService.order_counts(tenant_id),
        payment_methods=payment_methods,
        status_labels=STATUS_LABELS_AR,
    )


@store_bp.route("/admin/orders/<int:order_id>")
@login_required
@permission_required("manage_store")
def admin_order_detail(order_id):
    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)
    sale = StoreOrderService.get_tenant_order(tenant_id, order_id)
    if not sale:
        abort(404)
    pay_method = StorePaymentMethodService.get_by_code(sale.checkout_payment_method or "cod", tenant_id=tenant_id)
    stock_issues = []
    if sale.status == "pending" and not StoreOrderService.is_fulfilled(sale):
        stock_issues = StoreOrderService.validate_stock_for_order(sale)
    from services.store_notification_service import StoreNotificationService

    wa_admin = (
        StoreNotificationService.whatsapp_admin_link(sale, store) if (sale.status == "pending" and store) else None
    )
    return render_template(
        "store/admin_order_detail.html",
        store=store,
        order=sale,
        pay_method=pay_method,
        stock_issues=stock_issues,
        is_fulfilled=StoreOrderService.is_fulfilled(sale),
        status_label=StoreOrderService.status_label(sale.status),
        wa_admin_url=wa_admin,
    )


@store_bp.route("/admin/orders/<int:order_id>/confirm", methods=["POST"])
@login_required
@permission_required("manage_store")
def admin_order_confirm(order_id):
    tenant_id = _tenant_id()
    sale = StoreOrderService.get_tenant_order(tenant_id, order_id)
    if not sale:
        abort(404)
    mark_paid = request.form.get("mark_paid") == "on"
    try:
        with atomic_transaction("order_confirm"):
            StoreOrderService.confirm_order(sale, mark_paid=mark_paid)
            LoggingCore.log_audit("confirm", "store_orders", sale.id)
        flash(gettext(f"تم تأكيد الطلب {sale.sale_number}."), "success")
    except ValueError as exc:
        current_app.logger.warning(f"ValueError confirming order {order_id}: {exc}")
        flash(safe_error(exc, context=__name__), "warning")
    except Exception as exc:
        current_app.logger.error(f"Error confirming order {order_id}: {exc}")
        flash(ErrorMessages.action_failed(gettext("تأكيد الطلب")), "danger")
    return redirect(url_for("store.admin_order_detail", order_id=order_id))


@store_bp.route("/admin/orders/<int:order_id>/cancel", methods=["POST"])
@login_required
@permission_required("manage_store")
def admin_order_cancel(order_id):
    tenant_id = _tenant_id()
    sale = StoreOrderService.get_tenant_order(tenant_id, order_id)
    if not sale:
        abort(404)
    try:
        with atomic_transaction("order_cancel"):
            StoreOrderService.cancel_order(sale)
            LoggingCore.log_audit("cancel", "store_orders", sale.id)
        flash(gettext(f"تم إلغاء الطلب {sale.sale_number}."), "success")
    except ValueError as exc:
        current_app.logger.warning(f"ValueError cancelling order {order_id}: {exc}")
        flash(safe_error(exc, context=__name__), "warning")
    except Exception as exc:
        current_app.logger.error(f"Error cancelling order {order_id}: {exc}")
        flash(ErrorMessages.action_failed(gettext("إلغاء الطلب")), "danger")
    return redirect(url_for("store.admin_order_detail", order_id=order_id))


@store_bp.route("/admin/customers")
@login_required
@permission_required("manage_store")
def admin_customers():
    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)
    accounts = StoreService.list_customer_accounts(tenant_id)
    return render_template("store/admin_customers.html", store=store, accounts=accounts)


@store_bp.route("/admin/stats")
@login_required
@permission_required("manage_store")
def admin_stats():
    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)
    stats = StoreAnalyticsService.order_stats(tenant_id)
    top_products = StoreAnalyticsService.top_products(tenant_id, limit=10)
    chart = StoreAnalyticsService.daily_orders_chart(tenant_id, days=14)
    low_stock = StoreAnalyticsService.low_stock_products(tenant_id)
    return render_template(
        "store/admin_stats.html",
        store=store,
        stats=stats,
        top_products=top_products,
        chart=chart,
        low_stock=low_stock,
    )


@store_bp.route("/admin/coupons", methods=["GET", "POST"])
@login_required
@permission_required("manage_store")
def admin_coupons():
    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)

    if request.method == "POST":
        action = request.form.get("action", "create")
        try:
            with atomic_transaction("coupon_operation"):
                if action == "create":
                    coupon_data = {
                        "code": request.form.get("code"),
                        "description": request.form.get("description"),
                        "discount_percent": request.form.get("discount_percent"),
                        "discount_amount": request.form.get("discount_amount"),
                        "min_order_amount": request.form.get("min_order_amount"),
                        "max_uses": request.form.get("max_uses"),
                        "valid_from": request.form.get("valid_from"),
                        "valid_until": request.form.get("valid_until"),
                        "is_active": request.form.get("is_active") == "on",
                    }
                    # Blank form inputs are absent values, not zero/empty
                    # discounts — the service would otherwise see both
                    # discount fields as "provided" and refuse every create.
                    coupon_data = {
                        key: value
                        for key, value in coupon_data.items()
                        if value is not None and (not isinstance(value, str) or value.strip())
                    }
                    StoreCouponService.create_coupon(tenant_id, coupon_data)
                    flash(gettext("تم إنشاء الكوبون."), "success")
                elif action == "toggle":
                    try:
                        coupon_id = int(request.form.get("coupon_id", 0) or 0)
                    except (TypeError, ValueError):
                        raise ValueError(gettext("كوبون غير صالح."))
                    enabled = request.form.get("enabled") == "1"
                    StoreCouponService.update_coupon(coupon_id, tenant_id, {"is_active": enabled})
                    flash(gettext("تم تحديث الكوبون."), "success")
        except ValueError as exc:
            current_app.logger.warning(f"ValueError in coupon operation: {exc}")
            flash(safe_error(exc, context=__name__), "warning")
        except Exception as exc:
            current_app.logger.error(f"Error in coupon operation: {exc}")
            flash(ErrorMessages.action_failed(gettext("العملية على الكوبون")), "danger")
        return redirect(url_for("store.admin_coupons"))

    coupons = StoreCouponService.list_for_tenant(tenant_id)
    return render_template("store/admin_coupons.html", store=store, coupons=coupons)


# ─── WhatsApp checkout flow ──────────────────────────────────────────────


@store_bp.route("/checkout", methods=["POST"])
@login_required
@permission_required("manage_store")
def whatsapp_checkout():
    """Customer clicks Buy: create a provisional order and redirect to WhatsApp.

    Expects JSON body:
        {
            "customer_name": "...",
            "customer_phone": "...",
            "customer_email": "...",
            "currency_code": "USD",
            "cart": [{"product_id": 1, "quantity": 2}, ...]
        }
    """
    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)
    online_wh = StoreService.get_online_warehouse(tenant_id, create=False)
    if not online_wh:
        flash(gettext("المتجر الإلكتروني غير مفعل بعد."), "danger")
        return redirect(url_for("store.admin_index"))

    data = request.get_json(silent=True) or {}
    customer_name = (data.get("customer_name") or "").strip()
    customer_phone = (data.get("customer_phone") or "").strip()
    customer_email = (data.get("customer_email") or "").strip()
    currency_code = (data.get("currency_code") or "USD").strip().upper()
    cart = data.get("cart") or []

    if not customer_phone:
        flash(gettext("رقم الهاتف مطلوب لإرسال الطلب عبر الواتساب."), "danger")
        return redirect(url_for("store.admin_index"))

    if not cart:
        flash(gettext("السلة فارغة."), "danger")
        return redirect(url_for("store.admin_index"))

    tenant = db.session.get(Tenant, tenant_id)
    base_currency = StorePricingService._base_currency(tenant)

    # Resolve exchange rate
    rate = Decimal("1")
    if currency_code != base_currency:
        stored = StoreOrderService._latest_stored_rate(tenant_id, currency_code, base_currency)
        if stored is not None and Decimal(str(stored)) > 0:
            rate = Decimal(str(stored))

    lines = []
    subtotal_tx = Decimal("0")
    for item in cart:
        pid = item.get("product_id")
        qty = Decimal(str(item.get("quantity", 1)))
        if not pid or qty <= 0:
            continue
        product = Product.query.filter_by(id=int(pid), tenant_id=tenant_id, is_active=True).first()
        if not product:
            continue
        unit_price = StorePricingService.resolve_store_price(product, tenant, currency_code)
        if unit_price is None:
            unit_price = Decimal(str(product.regular_price or 0))
        line_total = (unit_price * qty).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        subtotal_tx += line_total
        lines.append(
            {
                "product_id": int(pid),
                "product_name": product.name or product.name_ar or f"Product {pid}",
                "quantity": str(qty),
                "unit_price": str(unit_price),
                "line_total": str(line_total),
            }
        )

    if not lines:
        flash(gettext("لا توجد منتجات صالحة في السلة."), "danger")
        return redirect(url_for("store.admin_index"))

    subtotal_aed = convert_and_quantize_aed(
        subtotal_tx, currency_code, rate, base_currency=base_currency, tenant_id=tenant_id
    )

    provisional_number = StoreWhatsAppService.generate_provisional_number(tenant_id)

    # The provisional order is a DATABASE WRITE, so it belongs inside the
    # transaction boundary. Without it the row is flushed and then discarded
    # when the request's session is torn down - the customer gets a WhatsApp
    # message about an order the tenant can never see.
    with atomic_transaction("store_whatsapp_checkout"):
        provisional = StoreProvisionalOrder(
            tenant_id=tenant_id,
            provisional_number=provisional_number,
            customer_name=customer_name or None,
            customer_phone=customer_phone or None,
            customer_email=customer_email or None,
            cart_json=lines,
            currency_code=currency_code,
            exchange_rate=rate,
            subtotal_tx_ccy=subtotal_tx,
            subtotal_aed=subtotal_aed,
            status=StoreProvisionalOrder.STATUS_PENDING,
        )
        db.session.add(provisional)
        db.session.flush()

        # Build WhatsApp message
        message = StoreWhatsAppService.build_message(provisional, tenant, store)
        provisional.whatsapp_message = message
        db.session.flush()

    whatsapp_url = StoreWhatsAppService.whatsapp_url(customer_phone, message)

    current_app.logger.info(
        "Provisional order %s created for tenant %s, WhatsApp URL generated",
        provisional_number,
        tenant_id,
    )

    return redirect(whatsapp_url)


@store_bp.route("/admin/provisional/<int:provisional_id>/approve", methods=["POST"])
@login_required
@permission_required("manage_store")
def approve_provisional_order(provisional_id: int):
    """Tenant admin approves a provisional order and converts it to a real Sale."""
    tenant_id = _tenant_id()
    provisional = StoreProvisionalOrder.query.filter_by(id=int(provisional_id), tenant_id=tenant_id).first_or_404()

    # The pending->converted claim is taken inside convert_provisional_to_sale
    # under the caller's transaction. Checking status here would be a TOCTOU
    # race: two admins could both pass this guard and convert twice.
    sale = None
    try:
        with atomic_transaction("approve_provisional_order"):
            sale = StoreOrderService.convert_provisional_to_sale(provisional, current_user)
            LoggingCore.log_audit("approve", "store_provisional_orders", provisional.id)
        flash(gettext("تم اعتماد الطلب وتحويله إلى فاتورة مبيعات: {}").format(sale.sale_number), "success")
    except ValueError as exc:
        current_app.logger.warning(f"ValueError approving provisional {provisional_id}: {exc}")
        flash(safe_error(exc, context=__name__), "warning")
    except Exception as exc:
        current_app.logger.error(f"Error approving provisional {provisional_id}: {exc}")
        flash(ErrorMessages.action_failed(gettext("اعتماد الطلب المؤقت")), "danger")
    # A refused conversion has no sale to show — send the admin back to the
    # order list instead of dereferencing an unbound local (which used to 500).
    if sale is None:
        return redirect(url_for("store.admin_orders"))
    return redirect(url_for("store.admin_order_detail", order_id=sale.id))


@store_bp.route("/admin/provisional/<int:provisional_id>/cancel", methods=["POST"])
@login_required
@permission_required("manage_store")
def cancel_provisional_order(provisional_id: int):
    """Tenant admin cancels a provisional order."""
    tenant_id = _tenant_id()
    provisional = StoreProvisionalOrder.query.filter_by(id=int(provisional_id), tenant_id=tenant_id).first_or_404()

    if provisional.status != StoreProvisionalOrder.STATUS_PENDING:
        flash(gettext("لا يمكن إلغاء طلب بحالة غير الانتظار."), "warning")
        return redirect(url_for("store.admin_orders"))

    with atomic_transaction("cancel_provisional_order"):
        provisional.status = StoreProvisionalOrder.STATUS_CANCELLED
        db.session.flush()
        LoggingCore.log_audit("cancel", "store_provisional_orders", provisional.id)
    flash(gettext("تم إلغاء الطلب المؤقت."), "success")
    return redirect(url_for("store.admin_orders"))


# ─── Public Storefront Routes ─────────────────────────────────────────────
#
# These three pages are the customer-facing window into the tenant's online
# warehouse. They are deliberately UNAUTHENTICATED (a customer has no login),
# which makes them the most abused surface in the blueprint, so:
#   * every endpoint is rate limited;
#   * every POST is CSRF protected (the shop shell ships the meta tag);
#   * the WhatsApp phone number is validated against E.164 before it is used;
#   * the provisional order is written inside ``atomic_transaction``.

# A WhatsApp destination must be a real international number. Without this a
# caller could relay the tenant's paid messages to an arbitrary short code or
# premium number.
_PHONE_RE = re.compile(r"^\+?[1-9]\d{6,14}$")


def _safe_hex_color(value, fallback: str) -> str:
    text = (value or "").strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", text or ""):
        return text
    return fallback


def _storefront_context(store):
    """Template context for the public storefront (mirrors the shop shell)."""
    from utils.shop_i18n import shop_lang
    from utils.shop_i18n import t as shop_t

    tenant = db.session.get(Tenant, store.tenant_id)
    lang = shop_lang()
    store_currency = StorePricingService.resolve_display_currency(store, tenant)
    try:
        cart_count = int(sum(StoreService.get_cart(flask_session, store.tenant_id).values()) or 0)
    except (TypeError, ValueError):
        cart_count = 0
    return {
        "store": store,
        "tenant": tenant,
        "lang": lang,
        "is_rtl": lang == "ar",
        "t": lambda key: shop_t(key, lang),
        "theme_primary": _safe_hex_color(getattr(tenant, "brand_color_primary", None), "#1B7A4E"),
        "theme_secondary": _safe_hex_color(getattr(tenant, "brand_color_secondary", None), "#CE1126"),
        "cart_count": cart_count,
        "shop_account": None,
        "is_shop_logged_in": False,
        "analytics_id": "",
        "store_currency": store_currency,
        "dp": lambda product: StorePricingService.resolve_display_price(product, tenant, store_currency),
        "conv": lambda amount: StorePricingService.convert_amount(amount, tenant, store_currency),
    }


def _resolve_public_store():
    """Resolve the tenant store behind the current request (host, then slug)."""
    host = request.host.split(":")[0]
    store = StoreService.get_store_by_host(host)
    if store is None:
        slug = (request.args.get("store") or "").strip()
        if slug:
            store = StoreService.get_store_by_slug(slug)
    if store is None:
        abort(404)
    if not StoreService.is_store_publicly_available(store):
        abort(403)
    return store


def _parse_int(value, default=None):
    """Parse an int from untrusted input — returns *default* on garbage."""
    try:
        if value is None or (isinstance(value, str) and not value.strip()):
            return default
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


@store_bp.route("/")
@limiter.limit("60 per minute")
def public_catalog():
    """Public storefront catalog — browse products by tenant slug or domain."""
    store = _resolve_public_store()
    tenant_id = store.tenant_id

    category_id = request.args.get("category", type=int)
    search = (request.args.get("q") or "").strip() or None
    page = max(1, min(request.args.get("page", 1, type=int) or 1, 1000))

    ctx = _storefront_context(store)
    catalog = StoreService.get_public_catalog(
        tenant_id=tenant_id,
        category_id=category_id,
        search=search,
        page=page,
        display_currency=ctx["store_currency"],
    )
    categories = StoreService.active_categories(tenant_id)

    return render_template(
        "store/public_catalog.html",
        catalog=catalog,
        categories=categories,
        current_category=category_id,
        search_query=search or "",
        **ctx,
    )


@store_bp.route("/product/<int:product_id>")
@limiter.limit("60 per minute")
def public_product_detail(product_id):
    """Public product detail page."""
    store = _resolve_public_store()
    tenant_id = store.tenant_id

    ctx = _storefront_context(store)
    tenant = ctx["tenant"]
    product = StoreService.active_product_or_404(tenant_id, product_id)

    store_price = StorePricingService.resolve_store_price(product, tenant, ctx["store_currency"])
    related = StoreService.get_related_products(tenant_id, product_id, product.category_id or 0)
    reviews = StoreService.approved_reviews(tenant_id, product_id)
    # The catalog reads the online warehouse; use the same store-scoped stock
    # here instead of the raw product.current_stock so the two pages agree.
    available_stock = StoreService.online_stock_map(tenant_id, [product_id]).get(product_id, Decimal("0"))

    return render_template(
        "store/public_product_detail.html",
        product=product,
        available_stock=available_stock,
        store_price=store_price,
        # store_currency is already in ctx; passing it explicitly as well used
        # to raise a duplicate-keyword TypeError on every product page.
        related=related,
        reviews=reviews,
        **ctx,
    )


@store_bp.route("/cart", methods=["GET"])
@limiter.limit("60 per minute")
def public_cart():
    """View the shopping cart."""
    store = _resolve_public_store()
    tenant_id = store.tenant_id

    ctx = _storefront_context(store)
    cart = StoreService.get_cart(flask_session, tenant_id)
    totals = StoreService.cart_totals(
        tenant_id=tenant_id,
        cart=cart,
        currency_code=ctx["store_currency"],
    )

    return render_template(
        "store/public_cart.html",
        cart=cart,
        totals=totals,
        **ctx,
    )


@store_bp.route("/cart/add", methods=["POST"])
@limiter.limit("30 per minute")
def public_cart_add():
    """Add a product to the shopping cart (session-based)."""
    store = _resolve_public_store()
    tenant_id = store.tenant_id

    data = request.get_json(silent=True) or {}
    product_id = _parse_int(data.get("product_id"))
    quantity = _parse_int(data.get("quantity"), 1)
    if not product_id or not quantity or quantity <= 0 or quantity > 999:
        return jsonify({"success": False, "error": "invalid product or quantity"}), 400

    product = Product.query.filter_by(id=product_id, tenant_id=tenant_id, is_active=True).first()
    if product is None:
        return jsonify({"success": False, "error": "product not found"}), 404

    cart = StoreService.get_cart(flask_session, tenant_id)
    current = int(cart.get(str(product_id), 0) or 0)
    cart[str(product_id)] = current + quantity
    StoreService.save_cart(flask_session, tenant_id, cart)

    return jsonify({"success": True, "cart_count": len(cart)})


@store_bp.route("/cart/set", methods=["POST"])
@limiter.limit("30 per minute")
def public_cart_set():
    """Set (not add to) the quantity of a cart line.

    The cart page's quantity input used to post to ``/cart/add``, which adds to
    the existing quantity — typing ``5`` over ``2`` produced ``7``. This
    endpoint replaces the line's quantity, clamped to the tenant's online
    stock, and never touches stock or cost accounting.
    """
    store = _resolve_public_store()
    tenant_id = store.tenant_id

    data = request.get_json(silent=True) or {}
    product_id = _parse_int(data.get("product_id"))
    quantity = _parse_int(data.get("quantity"), 0)
    if not product_id or quantity is None or quantity < 0 or quantity > 999:
        return jsonify({"success": False, "error": "invalid product or quantity"}), 400

    product = Product.query.filter_by(id=product_id, tenant_id=tenant_id, is_active=True).first()
    if product is None:
        return jsonify({"success": False, "error": "product not found"}), 404

    cart = StoreService.get_cart(flask_session, tenant_id)
    key = str(product_id)
    if quantity <= 0:
        cart.pop(key, None)
        StoreService.save_cart(flask_session, tenant_id, cart)
        return jsonify({"success": True, "cart_count": len(cart), "quantity": 0})

    stock_map = StoreService.online_stock_map(tenant_id, [product_id])
    max_qty = Decimal(str(stock_map.get(product_id, Decimal("0"))))
    if max_qty <= 0:
        cart.pop(key, None)
        StoreService.save_cart(flask_session, tenant_id, cart)
        return jsonify({"success": False, "error": "out_of_stock", "cart_count": len(cart)}), 400

    final_qty = min(Decimal(quantity), max_qty)
    cart[key] = float(final_qty) if final_qty != final_qty.to_integral_value() else int(final_qty)
    StoreService.save_cart(flask_session, tenant_id, cart)

    return jsonify({"success": True, "cart_count": len(cart), "quantity": float(final_qty)})


@store_bp.route("/cart/preview-total", methods=["POST"])
@limiter.limit("30 per minute")
def public_cart_preview_total():
    """Display-only currency conversion for the public cart total.

    This never posts anything; the authoritative total is recomputed by the
    checkout route with the submitted currency.
    """
    store = _resolve_public_store()
    tenant_id = store.tenant_id

    data = request.get_json(silent=True) or {}
    currency_code = (data.get("currency_code") or "").strip().upper()
    if currency_code not in {"USD", "AED", "ILS", "SAR"}:
        return jsonify({"success": False, "error": "invalid currency"}), 400

    cart = StoreService.get_cart(flask_session, tenant_id)
    totals = StoreService.cart_totals(tenant_id=tenant_id, cart=cart, currency_code=currency_code)
    return jsonify(
        {
            "success": True,
            "subtotal": float(totals.store_subtotal),
            "currency": currency_code,
        }
    )


@store_bp.route("/cart/remove", methods=["POST"])
@limiter.limit("30 per minute")
def public_cart_remove():
    """Remove a product from the shopping cart."""
    store = _resolve_public_store()
    tenant_id = store.tenant_id

    data = request.get_json(silent=True) or {}
    product_id = _parse_int(data.get("product_id"))
    if not product_id:
        return jsonify({"success": False, "error": "invalid product"}), 400

    cart = StoreService.get_cart(flask_session, tenant_id)
    cart.pop(str(product_id), None)
    StoreService.save_cart(flask_session, tenant_id, cart)

    return jsonify({"success": True})


@store_bp.route("/public-checkout", methods=["POST"])
@limiter.limit("5 per minute")
def public_checkout():
    """Public checkout — create a provisional order and send the WhatsApp order.

    No money is captured here. The order stays ``pending`` until the tenant's
    store manager approves it, which is when stock is deducted and the ledger
    is posted.
    """
    store = _resolve_public_store()
    tenant_id = store.tenant_id

    data = request.get_json(silent=True) or {}
    customer_name = (data.get("customer_name") or "").strip()[:120]
    customer_phone = (data.get("customer_phone") or "").strip()
    customer_email = (data.get("customer_email") or "").strip()[:180]
    requested_currency = (data.get("currency_code") or "").strip().upper()

    if not _PHONE_RE.match(customer_phone.replace(" ", "").replace("-", "")):
        return (
            jsonify(
                {
                    "success": False,
                    "error": "a valid phone number with the country code is required",
                }
            ),
            400,
        )

    ctx = _storefront_context(store)
    tenant = ctx["tenant"]
    base_currency = StorePricingService._base_currency(tenant)
    currency_code = requested_currency or ctx["store_currency"]

    cart = StoreService.get_cart(flask_session, tenant_id)
    if not cart:
        return jsonify({"success": False, "error": "cart is empty"}), 400

    rate = Decimal("1")
    if currency_code != base_currency:
        stored = StoreOrderService._latest_stored_rate(tenant_id, currency_code, base_currency)
        if stored is not None and Decimal(str(stored)) > 0:
            rate = Decimal(str(stored))

    lines = []
    subtotal_tx = Decimal("0")
    for pid, qty_raw in cart.items():
        qty = Decimal(str(qty_raw))
        if qty == qty.to_integral_value():
            qty = qty.to_integral_value()
        product = Product.query.filter_by(id=int(pid), tenant_id=tenant_id, is_active=True).first()
        if product is None or qty <= 0:
            continue
        unit_price = StorePricingService.resolve_store_price(product, tenant, currency_code)
        if unit_price is None:
            unit_price = Decimal(str(product.regular_price or 0))
        line_total = (unit_price * qty).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        subtotal_tx += line_total
        lines.append(
            {
                "product_id": int(pid),
                "product_name": product.name or product.name_ar or f"Product {pid}",
                "quantity": str(qty),
                "unit_price": str(unit_price),
                "line_total": str(line_total),
            }
        )

    if not lines:
        return jsonify({"success": False, "error": "no valid products in cart"}), 400

    subtotal_base = convert_and_quantize_aed(
        subtotal_tx, currency_code, rate, base_currency=base_currency, tenant_id=tenant_id
    )
    provisional_number = StoreWhatsAppService.generate_provisional_number(tenant_id)

    with atomic_transaction("store_public_checkout"):
        provisional = StoreProvisionalOrder(
            tenant_id=tenant_id,
            provisional_number=provisional_number,
            customer_name=customer_name or None,
            customer_phone=customer_phone or None,
            customer_email=customer_email or None,
            cart_json=lines,
            currency_code=currency_code,
            exchange_rate=rate,
            subtotal_tx_ccy=subtotal_tx,
            subtotal_aed=subtotal_base,
            status=StoreProvisionalOrder.STATUS_PENDING,
        )
        db.session.add(provisional)
        db.session.flush()

        message = StoreWhatsAppService.build_message(provisional, tenant, store)
        provisional.whatsapp_message = message
        db.session.flush()

        whatsapp_sent = StoreWhatsAppService.send_message(customer_phone, message)
        provisional.whatsapp_sent_at = datetime.now(UTC) if whatsapp_sent else None
        db.session.flush()

    # The cart is cleared only after the order is persisted.
    StoreService.save_cart(flask_session, tenant_id, {})

    return jsonify(
        {
            "success": True,
            "provisional_number": provisional_number,
            "whatsapp_sent": whatsapp_sent,
            "message": message,
        }
    )


@store_bp.route("/reports")
@login_required
@permission_required("manage_store")
def public_reports():
    """Store reports — sales by product and time period."""
    tenant_id = _tenant_id()
    store = StoreService.get_tenant_store(tenant_id, create=True)

    stats = StoreAnalyticsService.order_stats(tenant_id)
    top_products = StoreAnalyticsService.top_products(tenant_id, limit=20)
    daily_chart = StoreAnalyticsService.daily_orders_chart(tenant_id, days=30)

    return render_template(
        "store/store_reports.html",
        store=store,
        tenant=db.session.get(Tenant, tenant_id),
        stats=stats,
        top_products=top_products,
        chart=daily_chart,
    )
