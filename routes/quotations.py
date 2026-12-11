import inspect
import re
from decimal import Decimal

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from extensions import db
from models import Tenant, Warehouse
from services.quotation_service import QuotationService
from utils.branching import branch_scope_id
from utils.currency_utils import get_system_default_currency, resolve_default_currency
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import ErrorCategory, refuse
from utils.tenanting import get_active_tenant_id

quotations_bp = Blueprint("quotations", __name__, url_prefix="/quotations")


@quotations_bp.route("/")
@login_required
@permission_required("manage_sales")
def index():
    filters = {k: v for k, v in request.args.items() if v}
    tid = get_active_tenant_id(current_user)
    quotations = QuotationService.list_quotations(tid, filters, branch_id=branch_scope_id())
    return render_template("quotations/index.html", quotations=quotations)


def _call_api_view(view, *args):
    """Run an existing api.py search view without re-applying its decorator.

    The unified search handlers in routes/api.py are guarded by
    ``view_reports``. A sales/quotation picker is available to everybody who
    can manage sales, so the alias below owns that permission check and calls
    the *view body* directly instead of going through its decorator again.
    ``inspect.unwrap`` follows the ``@wraps`` chain to the undecorated function,
    so this is the same query/scoping code the reports UI uses — no second
    search implementation to drift.
    """
    return inspect.unwrap(view)(*args)


@quotations_bp.route("/api/search")
@login_required
@permission_required("manage_sales")
def api_search_alias():
    """Unified product/customer search for sales and quotation line pickers."""
    from routes.api import api_search

    return _call_api_view(api_search)


@quotations_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("manage_sales")
def create():
    if request.method == "POST":
        try:
            data = _parse_quotation_form(request.form)
            with atomic_transaction("quotation_create"):
                q = QuotationService.create_quotation(data, current_user)
            flash(gettext("تم إنشاء عرض السعر"), "success")
            return redirect(url_for("quotations.detail", quotation_id=q.id))
        except KeyError as e:
            refuse(e, context=__name__)
        except ValueError as e:
            # Empty or malformed numbers, a missing product, a bad date: all
            # deliberate refusals with a readable message, not crash reports.
            refuse(e, context=__name__, category=ErrorCategory.BUSINESS)
    tid = get_active_tenant_id(current_user)
    tenant = db.session.get(Tenant, tid) if tid else None
    try:
        default_currency = resolve_default_currency(tenant)
    except Exception:
        default_currency = get_system_default_currency()
    from utils.branching import get_accessible_warehouses_query

    warehouses = get_accessible_warehouses_query(current_user).order_by(Warehouse.name).all()
    return render_template(
        "quotations/form.html",
        quotation=None,
        warehouses=warehouses,
        default_currency=default_currency,
    )


@quotations_bp.route("/<int:quotation_id>")
@login_required
@permission_required("manage_sales")
def detail(quotation_id):
    q = QuotationService.get_quotation(quotation_id, get_active_tenant_id(current_user), branch_id=branch_scope_id())
    return render_template("quotations/detail.html", quotation=q)


@quotations_bp.route("/<int:quotation_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("manage_sales")
def edit(quotation_id):
    q = QuotationService.get_quotation(quotation_id, get_active_tenant_id(current_user), branch_id=branch_scope_id())
    if request.method == "POST":
        try:
            data = _parse_quotation_form(request.form)
            with atomic_transaction("quotation_update"):
                QuotationService.update_quotation(q, data)
            flash(gettext("تم تحديث عرض السعر"), "success")
            return redirect(url_for("quotations.detail", quotation_id=q.id))
        except KeyError as e:
            refuse(e, context=__name__)
        except ValueError as e:
            refuse(e, context=__name__, category=ErrorCategory.BUSINESS)
    tid = get_active_tenant_id(current_user)
    tenant = db.session.get(Tenant, tid) if tid else None
    try:
        default_currency = resolve_default_currency(tenant)
    except Exception:
        default_currency = get_system_default_currency()
    from utils.branching import get_accessible_warehouses_query

    warehouses = get_accessible_warehouses_query(current_user).order_by(Warehouse.name).all()
    return render_template(
        "quotations/form.html",
        quotation=q,
        warehouses=warehouses,
        default_currency=default_currency,
    )


@quotations_bp.route("/<int:quotation_id>/send", methods=["POST"])
@login_required
@permission_required("manage_sales")
def send(quotation_id):
    q = QuotationService.get_quotation(quotation_id, get_active_tenant_id(current_user), branch_id=branch_scope_id())
    try:
        with atomic_transaction("quotation_send"):
            QuotationService.send_quotation(q)
        flash(gettext("تم إرسال عرض السعر"), "success")
    except ValueError as e:
        refuse(e, context="quotation send", category=ErrorCategory.BUSINESS)
    return redirect(url_for("quotations.detail", quotation_id=q.id))


@quotations_bp.route("/<int:quotation_id>/accept", methods=["POST"])
@login_required
@permission_required("manage_sales")
def accept(quotation_id):
    q = QuotationService.get_quotation(quotation_id, get_active_tenant_id(current_user), branch_id=branch_scope_id())
    try:
        with atomic_transaction("quotation_accept"):
            QuotationService.accept_quotation(q)
        flash(gettext("تم قبول عرض السعر"), "success")
    except ValueError as e:
        refuse(e, context="quotation accept", category=ErrorCategory.BUSINESS)
    return redirect(url_for("quotations.detail", quotation_id=q.id))


@quotations_bp.route("/<int:quotation_id>/reject", methods=["POST"])
@login_required
@permission_required("manage_sales")
def reject(quotation_id):
    q = QuotationService.get_quotation(quotation_id, get_active_tenant_id(current_user), branch_id=branch_scope_id())
    try:
        with atomic_transaction("quotation_reject"):
            QuotationService.reject_quotation(q)
        flash(gettext("تم رفض عرض السعر"), "success")
    except ValueError as e:
        refuse(e, context="quotation reject", category=ErrorCategory.BUSINESS)
    return redirect(url_for("quotations.detail", quotation_id=q.id))


@quotations_bp.route("/<int:quotation_id>/convert", methods=["POST"])
@login_required
@permission_required("manage_sales")
def convert(quotation_id):
    q = QuotationService.get_quotation(quotation_id, get_active_tenant_id(current_user), branch_id=branch_scope_id())
    # A quotation carries no warehouse of its own (it is a price offer, not a
    # stock movement). Conversion to a sale needs one, so fall back to the
    # user's first accessible warehouse instead of failing with "no warehouse".
    if q.warehouse_id is None:
        from services.stock_service import StockService
        from utils.branching import get_accessible_warehouse_ids

        # Pick the first accessible shelf that can actually supply the quoted
        # lines. Choosing the first warehouse blindly makes conversion fail
        # the service's stock check even when the goods sit on another shelf
        # the seller can reach.
        quantities = {}
        for line in q.lines:
            pid = line.product_id
            quantities[pid] = quantities.get(pid, Decimal("0")) + Decimal(str(line.quantity or 0))
        for warehouse_id in get_accessible_warehouse_ids(current_user):
            warehouse = Warehouse.query.filter_by(id=int(warehouse_id), tenant_id=q.tenant_id).first()
            if warehouse is None or (q.branch_id is not None and warehouse.branch_id != q.branch_id):
                continue
            if all(
                Decimal(str(StockService.get_product_stock(pid, warehouse_id=warehouse_id, user=current_user) or 0))
                >= required
                for pid, required in quantities.items()
            ):
                q.warehouse_id = warehouse_id
                break
    try:
        if isinstance(q.warehouse_id, int) and q.branch_id is not None:
            selected = Warehouse.query.filter_by(id=q.warehouse_id, tenant_id=q.tenant_id).first()
            if selected is None or selected.branch_id != q.branch_id:
                raise ValueError(gettext("المستودع المختار لا يتبع فرع عرض السعر."))
        with atomic_transaction("quotation_convert_to_sale"):
            sale = QuotationService.convert_to_sale(q, current_user)
        flash(gettext("تم تحويل العرض إلى فاتورة"), "success")
        # sales.detail does not exist. routes/sales.py names its read view
        # `view`, and this was the only reference to sales.detail anywhere in the
        # codebase, so the endpoint never resolved.
        #
        # The failure was nastier than a plain broken link: convert_to_sale had
        # already committed inside its own atomic_transaction, so the sale
        # existed, and only the redirect afterwards raised. The shop saw a 500 on
        # a conversion that had actually worked - and the obvious response to a
        # 500 is to press the button again, which converts the same quotation a
        # second time.
        return redirect(url_for("sales.view", id=sale.id))
    except ValueError as e:
        refuse(e, context="quotation convert", category=ErrorCategory.BUSINESS)
    return redirect(url_for("quotations.detail", quotation_id=q.id))


@quotations_bp.route("/<int:quotation_id>/duplicate", methods=["POST"])
@login_required
@permission_required("manage_sales")
def duplicate(quotation_id):
    q = QuotationService.get_quotation(quotation_id, get_active_tenant_id(current_user), branch_id=branch_scope_id())
    try:
        with atomic_transaction("quotation_duplicate"):
            new_q = QuotationService.duplicate_quotation(q, current_user)
        flash(gettext("تم نسخ عرض السعر"), "success")
        return redirect(url_for("quotations.detail", quotation_id=new_q.id))
    except ValueError as e:
        refuse(e, context="quotation duplicate", category=ErrorCategory.BUSINESS)
    return redirect(url_for("quotations.detail", quotation_id=q.id))


def _parse_quotation_form(form):
    # Deleting a line renumbers the DOM, but a browser can still submit a form
    # with a gap (autofill, a restored draft, two tabs). A ``while`` loop that
    # stops at the first missing index silently dropped every later line, and
    # the quotation was saved with only its first rows. Collect *all* numeric
    # suffixes instead, sort them, and keep the original index as sort_order.
    indexes = sorted({int(match.group(1)) for key in form if (match := re.fullmatch(r"lines-(\d+)-product_id", key))})
    lines = []
    for idx in indexes:
        lines.append(
            {
                "product_id": form.get(f"lines-{idx}-product_id"),
                "description": form.get(f"lines-{idx}-description", ""),
                "quantity": form.get(f"lines-{idx}-quantity", 1),
                "unit_price": form.get(f"lines-{idx}-unit_price", 0),
                "discount_percent": form.get(f"lines-{idx}-discount_percent", 0),
                "tax_rate": form.get(f"lines-{idx}-tax_rate", 0),
                "sort_order": idx,
            }
        )

    return {
        "customer_id": form.get("customer_id"),
        "branch_id": form.get("branch_id") or None,
        "warehouse_id": form.get("warehouse_id") or None,
        "expiry_date": form.get("expiry_date") or None,
        "notes": form.get("notes"),
        "terms": form.get("terms"),
        "currency": form.get("currency") or resolve_default_currency(),
        "exchange_rate": form.get("exchange_rate", 1),
        "base_currency": form.get("base_currency") or resolve_default_currency(),
        "prices_include_vat": form.get("prices_include_vat"),
        "lines": lines,
    }
