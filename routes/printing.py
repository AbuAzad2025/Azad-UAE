"""
Printing Routes — Unified Professional Printing
طباعة احترافية مع دعم PDF ومعاينة وطباعة جماعية
"""

from decimal import Decimal
from io import BytesIO
from typing import Any, cast

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_babel import gettext
from flask_login import current_user, login_required

from extensions import db
from services.invoice_profile_service import resolve_print_profile
from services.logging_core import LoggingCore
from services.print_service import PrintService
from utils.api_response import error_response, success_response
from utils.branching import branch_scope_id
from utils.color_validation import (
    DEFAULT_ACCENT_COLOR,
    DEFAULT_HEADER_COLOR,
    normalize_hex_color,
    normalize_orientation,
    normalize_paper_size,
)
from utils.db_safety import atomic_transaction
from utils.decorators import admin_required, permission_required
from utils.tenanting import get_active_tenant_id

printing_bp = Blueprint("printing", __name__, url_prefix="/printing")


def _normalize_doc_type(doc_type):
    """Normalize URL-friendly hyphenated doc types to registry keys (underscores)."""
    return doc_type.replace("-", "_")


def _check_branch_scope(doc):
    """Check if the document's branch_id is within the user's branch scope."""
    scoped_branch_id = branch_scope_id()
    return bool(scoped_branch_id is not None and getattr(doc, "branch_id", None) != scoped_branch_id)


def _get_filename(entry, doc, doc_type, record_id):
    """Build a meaningful PDF filename from the registry entry and document."""
    attr = entry.get("filename_attr")
    if attr:
        val = getattr(doc, attr, None)
        if val:
            return f"{entry.get('filename_prefix', doc_type)}_{val}.pdf"
    return f"{entry.get('filename_prefix', doc_type)}_{record_id}.pdf"


@printing_bp.route("/<doc_type>/<int:id>")
@login_required
def print_document(doc_type, **kwargs):
    """Generic print handler — dispatches to the correct template via PRINTABLE_DOCUMENTS registry."""
    record_id = kwargs.pop("id")
    doc_type = _normalize_doc_type(doc_type)
    registry = cast("dict[str, Any]", PrintService.PRINTABLE_DOCUMENTS)
    entry = registry.get(doc_type)
    if not entry:
        current_app.logger.warning("Unknown doc_type requested for print: %s", doc_type)
        return render_template("errors/404.html"), 404

    if not current_user.has_permission(entry["permission"]):
        flash(gettext("ليس لديك صلاحية للوصول لهذه الصفحة"), "danger")
        return render_template("errors/403.html"), 403

    tid = get_active_tenant_id(current_user)
    model_cls = PrintService._get_model(entry["model"])

    if doc_type == "packing_slip":
        return _handle_packing_slip(record_id, tid)

    doc = PrintService.get_document(model_cls, record_id, tid)
    if doc is None:
        abort(404)

    if _check_branch_scope(doc):
        return render_template("errors/403.html"), 403

    eff_tid = tid or getattr(doc, "tenant_id", None)
    with atomic_transaction("print_snapshot"):
        PrintService.create_snapshot(eff_tid, doc_type, record_id, reason="print", document=doc)
        PrintService.audit_print(eff_tid, doc_type, record_id, action="print")

    template = entry["template"]
    requested = (request.args.get("template") or "").strip().lower()
    if template is None:
        template = PrintService.resolve_template(doc_type, tenant_id=eff_tid, requested_template=requested)

    current_template = requested
    if not current_template:
        s = resolve_print_profile(eff_tid)
        current_template = s.active_template if s and s.active_template else "modern"

    return PrintService.render_print(
        template,
        {
            entry["context_key"]: doc,
            "available_templates": sorted(
                PrintService.INVOICE_TEMPLATES if doc_type == "sale" else PrintService.RECEIPT_TEMPLATES
            ),
            "current_template": current_template,
        },
        tenant_id=eff_tid,
    )


@printing_bp.route("/<doc_type>/<int:id>/pdf")
@login_required
def print_document_pdf(doc_type, **kwargs):
    """Generic PDF handler — renders a document as PDF download via the PRINTABLE_DOCUMENTS registry."""
    record_id = kwargs.pop("id")
    doc_type = _normalize_doc_type(doc_type)
    registry = cast("dict[str, Any]", PrintService.PRINTABLE_DOCUMENTS)
    entry = registry.get(doc_type)
    if not entry:
        current_app.logger.warning("Unknown doc_type requested for PDF: %s", doc_type)
        return render_template("errors/404.html"), 404

    if not current_user.has_permission(entry["permission"]):
        flash(gettext("ليس لديك صلاحية للوصول لهذه الصفحة"), "danger")
        return render_template("errors/403.html"), 403

    tid = get_active_tenant_id(current_user)
    model_cls = PrintService._get_model(entry["model"])

    if doc_type == "packing_slip":
        return _handle_packing_slip_pdf(record_id, tid)

    doc = PrintService.get_document(model_cls, record_id, tid)
    if doc is None:
        abort(404)

    if _check_branch_scope(doc):
        return render_template("errors/403.html"), 403

    eff_tid = tid or getattr(doc, "tenant_id", None)
    filename = _get_filename(entry, doc, doc_type, record_id)
    template = entry["template"]
    if template is None:
        requested = (request.args.get("template") or "").strip().lower()
        template = PrintService.resolve_template(doc_type, tenant_id=eff_tid, requested_template=requested)

    pdf = PrintService.render_pdf(
        template,
        {entry["context_key"]: doc},
        tenant_id=eff_tid,
        filename=filename,
    )
    with atomic_transaction("print_pdf_snapshot"):
        PrintService.create_snapshot(eff_tid, doc_type, record_id, reason="pdf_download", document=doc)
        PrintService.audit_print(eff_tid, doc_type, record_id, action="pdf_download")

    return send_file(
        BytesIO(pdf),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
    )


def _handle_packing_slip(sale_id, tid):
    """Build packing slip context (sale + delivery info) and render."""
    from models import Sale

    sale = PrintService.get_document(Sale, sale_id, tid)
    if sale is None:
        abort(404)

    if _check_branch_scope(sale):
        return render_template("errors/403.html"), 403

    delivery = _resolve_delivery(sale, tid)
    lines = sale.lines if hasattr(sale, "lines") else []

    eff_tid = tid or getattr(sale, "tenant_id", None)
    with atomic_transaction("packing_slip_snapshot"):
        PrintService.create_snapshot(eff_tid, "packing_slip", sale_id, reason="print", document=sale)
        PrintService.audit_print(eff_tid, "packing_slip", sale_id, action="print")

    return PrintService.render_print(
        "printing/packing_slip.html",
        {"sale": sale, "delivery": delivery, "lines": lines, "notes": None},
        tenant_id=eff_tid,
    )


def _handle_packing_slip_pdf(sale_id, tid):
    """Render packing slip as PDF."""
    from models import Sale

    sale = PrintService.get_document(Sale, sale_id, tid)
    if sale is None:
        abort(404)

    if _check_branch_scope(sale):
        return render_template("errors/403.html"), 403

    delivery = _resolve_delivery(sale, tid)
    lines = sale.lines if hasattr(sale, "lines") else []
    filename = f"packing_slip_{sale.sale_number}.pdf"
    eff_tid = tid or getattr(sale, "tenant_id", None)

    pdf = PrintService.render_pdf(
        "printing/packing_slip.html",
        {"sale": sale, "delivery": delivery, "lines": lines, "notes": None},
        tenant_id=eff_tid,
        filename=filename,
    )
    with atomic_transaction("packing_slip_pdf_snapshot"):
        PrintService.create_snapshot(eff_tid, "packing_slip", sale_id, reason="pdf_download", document=sale)
        PrintService.audit_print(eff_tid, "packing_slip", sale_id, action="pdf_download")

    return send_file(
        BytesIO(pdf),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
    )


from dataclasses import dataclass


@dataclass
class DeliveryInfo:
    """Delivery/shipping info for packing slip rendering.

    Populated from a Shipment when one is linked to the sale, otherwise
    falls back to sale/customer data so the packing slip still renders.
    """

    number: str | None = None
    date: Any = None
    method: str | None = None
    status: str | None = None
    shipping_method: str | None = None
    tracking_number: str | None = None
    address: str | None = None
    customer_name: str | None = None
    customer_phone: str | None = None


def _resolve_delivery(sale, tid):
    """Resolve delivery info from shipment or fall back to sale/customer data."""
    shipment = None
    try:
        shipment = PrintService.get_shipment_for_sale(sale.id, tid)
    except Exception:
        shipment = None
    if shipment:
        return shipment

    return DeliveryInfo(
        number=sale.sale_number,
        date=sale.sale_date,
        address=sale.customer.address if sale.customer else "",
        customer_name=sale.customer.name if sale.customer else "",
        customer_phone=sale.customer.phone if sale.customer else "",
    )


@printing_bp.route("/bulk-print", methods=["POST"])
@login_required
@permission_required("manage_sales")
def bulk_print():
    doc_ids = (request.get_json(silent=True) or {}).get("ids", [])
    doc_type = (request.get_json(silent=True) or {}).get("type", "sale")
    doc_type = _normalize_doc_type(doc_type)
    registry = cast("dict[str, Any]", PrintService.PRINTABLE_DOCUMENTS)
    entry = registry.get(doc_type)
    if not entry:
        return error_response(message=f"Unknown document type: {doc_type}", status_code=400)

    tid = get_active_tenant_id(current_user)
    model_cls = PrintService._get_model(entry["model"])

    documents = []
    for doc_id in doc_ids:
        doc = PrintService.get_tenant_document(model_cls, doc_id, tid)
        if doc:
            eff_tid = tid or getattr(doc, "tenant_id", None)
            documents.append({"type": doc_type, "context": {entry["context_key"]: doc}})
            with atomic_transaction("bulk_print_snapshot"):
                PrintService.create_snapshot(eff_tid, doc_type, doc_id, reason="bulk_print", document=doc)
                PrintService.audit_print(eff_tid, f"{doc_type}_bulk", doc_id, action="bulk_print")

    template_map = {}
    for d in documents:
        dt = d.get("type", doc_type)
        ent = registry.get(dt)
        tmpl = ent["template"] if ent else None
        if tmpl is None:
            tmpl = PrintService.resolve_template(dt, tenant_id=tid)
        template_map[dt] = tmpl
    html = PrintService.bulk_print_documents(documents, template_map, tid)
    return html, 200, {"Content-Type": "text/html; charset=utf-8"}


@printing_bp.route("/history")
@login_required
@permission_required("view_reports")
def print_history():
    tid = get_active_tenant_id(current_user)
    page = request.args.get("page", 1, type=int)
    pagination = PrintService.history_query(tid).paginate(page=page, per_page=50, error_out=False)
    return render_template("printing/history.html", history=pagination.items, pagination=pagination)


@printing_bp.route("/api/preview", methods=["POST"])
@login_required
@permission_required("view_reports")
def print_preview_api():
    doc_type = (request.get_json(silent=True) or {}).get("type")
    doc_id = (request.get_json(silent=True) or {}).get("id")
    if not doc_type or not doc_id:
        return error_response(message="Missing type or id", status_code=400)

    doc_type = _normalize_doc_type(doc_type)
    registry = cast("dict[str, Any]", PrintService.PRINTABLE_DOCUMENTS)
    entry = registry.get(doc_type)
    if not entry:
        return error_response(message=f"Unsupported type: {doc_type}", status_code=400)

    tid = get_active_tenant_id(current_user)
    model_cls = PrintService._get_model(entry["model"])

    obj = PrintService.get_tenant_document(model_cls, doc_id, tid)
    if not obj:
        return error_response(message="Document not found", status_code=404)

    # sale/receipt entries deliberately carry template=None so the generic
    # print route can resolve the tenant's active template. Passing that None
    # straight to the renderer made the preview endpoint answer 500; resolve
    # the same way the print route does, honouring an explicit ?template=.
    requested = (request.args.get("template") or "").strip().lower()
    template = entry["template"]
    if template is None:
        template = PrintService.resolve_template(doc_type, tenant_id=tid, requested_template=requested)
    html = PrintService.render_print(template, {entry["context_key"]: obj}, tenant_id=tid)
    return success_response(data={"html": html})


@printing_bp.route("/api/print-history", methods=["GET"])
@login_required
@permission_required("view_reports")
def api_print_history():
    tid = get_active_tenant_id(current_user)
    limit = request.args.get("limit", 20, type=int)
    records = PrintService.list_recent_history(tid, limit=limit)
    return success_response(
        data=[
            {
                "id": r.id,
                "document_type": r.document_type,
                "document_id": r.document_id,
                "action": r.action,
                "created_at": (r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else None),
                "user_name": r.user.full_name if r.user else "—",
            }
            for r in records
        ]
    )


# CONSOLIDATED PRINT ROUTES — Unified entry points for all document printing


@printing_bp.route("/customer-statement/<int:id>")
@login_required
@permission_required("manage_customers")
def print_customer_statement(id):
    """Print customer statement from the same source as the on-screen one."""
    from models import Customer
    from services.customer_statement_service import CustomerStatementService
    from utils.currency_utils import get_system_default_currency, resolve_default_currency
    from utils.tenanting import tenant_get_or_404

    record_id = id
    customer = tenant_get_or_404(Customer, record_id)
    # Use the same scope check as legacy customers route
    from routes.customers import _customer_in_scope

    if not _customer_in_scope(record_id):
        return render_template("errors/403.html"), 403

    date_from = request.args.get("date_from", type=str)
    date_to = request.args.get("date_to", type=str)
    tid = get_active_tenant_id(current_user)
    try:
        default_currency = resolve_default_currency()
    except Exception:
        default_currency = get_system_default_currency()

    # One source of truth. The printable statement must carry exactly the
    # movements the customer sees on screen - including maintenance invoices,
    # receipts, returns and refunds - and the same closing balance. The old
    # bespoke path used CustomerService.statement_records, which silently
    # dropped every maintenance movement.
    context = CustomerStatementService.build_statement_context(
        record_id=record_id,
        date_from=date_from,
        date_to=date_to,
        transaction_type=request.args.get("transaction_type", "all"),
        default_currency=default_currency,
        tenant_id=tid,
        branch_id=branch_scope_id(),
    )
    transactions = context["transactions"]
    final_balance = context["final_balance"]

    from services.invoice_profile_service import get_company_print_context
    from utils.tenant_branding import get_print_header_context

    eff_tid = tid or getattr(customer, "tenant_id", None)
    tenant, settings, company = get_company_print_context(tenant_id=eff_tid)
    branding = get_print_header_context(eff_tid, profile=settings)
    with atomic_transaction("customer_statement_snapshot"):
        PrintService.create_snapshot(eff_tid, "customer_statement", record_id, reason="print", document=customer)
        PrintService.audit_print(eff_tid, "customer_statement", record_id, action="print")

    return PrintService.render_print(
        "customers/statement_print.html",
        {
            "customer": customer,
            "transactions": transactions,
            "final_balance": final_balance,
            "filters": {"date_from": date_from or "", "date_to": date_to or ""},
            "settings": settings,
            "company": company,
            "print_branding": branding,
            "print_tenant_id": eff_tid,
            "tenant": tenant,
        },
        tenant_id=eff_tid,
    )


@printing_bp.route("/supplier-statement/<int:id>")
@login_required
@permission_required("manage_suppliers")
def print_supplier_statement(id):
    """Print supplier statement — unified facade with full transaction logic."""
    from datetime import datetime

    from sqlalchemy import func

    from models import Payment, Purchase, PurchaseReturn, Supplier
    from models.maintenance import MaintenancePurchaseOrder
    from services.supplier_service import SupplierService
    from utils.tenanting import tenant_get_or_404

    record_id = id
    supplier = tenant_get_or_404(Supplier, record_id)
    from routes.suppliers import _supplier_in_scope

    if not _supplier_in_scope(record_id):
        return render_template("errors/403.html"), 403

    date_from = request.args.get("date_from", type=str)
    date_to = request.args.get("date_to", type=str)
    tid = get_active_tenant_id(current_user)

    purchases_q, payments_q, returns_q = SupplierService.print_statement_queries(
        record_id, tenant_id=tid, branch_id=branch_scope_id()
    )
    maintenance_q = SupplierService.maintenance_purchase_query(record_id, tenant_id=tid, branch_id=branch_scope_id())

    opening_balance = SupplierService.preperiod_opening_balance(
        record_id, date_from, tenant_id=tid, branch_id=branch_scope_id()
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

    transactions = []
    for p_ in purchases_q.order_by(Purchase.purchase_date.asc()).all():
        transactions.append(
            {
                "date": p_.purchase_date,
                "type": "purchase",
                "reference": p_.purchase_number,
                "debit": float(p_.amount_aed or 0),
                "credit": 0,
                "description": gettext("فاتورة شراء"),
            }
        )
    for mo in maintenance_q.order_by(_maintenance_date.asc()).all():
        transactions.append(
            {
                "date": mo.received_at or mo.order_date,
                "type": "maintenance_purchase",
                "reference": mo.po_number,
                "debit": SupplierService.maintenance_purchase_base_amount(mo),
                "credit": 0,
                "description": gettext("فاتورة شراء قطع صيانة"),
            }
        )
    for pm in payments_q.order_by(Payment.payment_date.asc()).all():
        amt = float(pm.amount_aed or 0)
        affects_balance = bool(pm.payment_confirmed or (pm.payment_method == "cheque" and not pm.rejection_reason))
        is_refund = pm.direction == "incoming"
        # Emit every movement like the on-screen statement; a rejected payment
        # is still a document the accountant must see, with a zero effect.
        transactions.append(
            {
                "date": pm.payment_date,
                "type": "refund" if is_refund else "payment",
                "reference": pm.payment_number or "",
                "debit": (amt if affects_balance else 0) if is_refund else 0,
                "credit": 0 if is_refund else (amt if affects_balance else 0),
                "description": (gettext("استرداد من المورد") if is_refund else gettext("دفعة")),
            }
        )
    for pr in returns_q.order_by(PurchaseReturn.return_date.asc()).all():
        transactions.append(
            {
                "date": pr.return_date,
                "type": "return",
                "reference": pr.return_number,
                "debit": 0,
                "credit": float(pr.amount_aed or 0),
                "description": gettext("مرتجع مشتريات"),
            }
        )

    def _sort_key(t):
        d = t.get("date")
        if d is None:
            return datetime.min
        if isinstance(d, datetime):
            return d.replace(tzinfo=None) if d.tzinfo else d
        return datetime(d.year, d.month, d.day)

    transactions.sort(key=_sort_key)

    if date_from:
        transactions.insert(
            0,
            {
                "date": date_from,
                "type": "opening",
                "reference": "",
                "debit": 0,
                "credit": 0,
                "balance": opening_balance,
                "description": gettext("الرصيد الافتتاحي"),
            },
        )

    running = opening_balance if date_from else 0
    for t in transactions:
        if t["type"] != "opening":
            running += t["debit"] - t["credit"]
        t["balance"] = running

    from services.invoice_profile_service import get_company_print_context
    from utils.tenant_branding import get_print_header_context

    eff_tid = tid or getattr(supplier, "tenant_id", None)
    tenant, settings, company = get_company_print_context(tenant_id=eff_tid)
    branding = get_print_header_context(eff_tid, profile=settings)
    with atomic_transaction("supplier_statement_snapshot"):
        PrintService.create_snapshot(eff_tid, "supplier_statement", record_id, reason="print", document=supplier)
        PrintService.audit_print(eff_tid, "supplier_statement", record_id, action="print")

    return PrintService.render_print(
        "suppliers/statement_print.html",
        {
            "supplier": supplier,
            "transactions": transactions,
            "final_balance": running,
            "filters": {"date_from": date_from or "", "date_to": date_to or ""},
            "settings": settings,
            "company": company,
            "print_branding": branding,
            "print_tenant_id": eff_tid,
            "tenant": tenant,
        },
        tenant_id=eff_tid,
    )


@printing_bp.route("/expense/<int:id>")
@login_required
@permission_required("manage_expenses")
def print_expense(id):
    """Print expense voucher (delegates to unified print handler)."""
    return print_document("expense", id=id)


@printing_bp.route("/advanced-ledger/professional-printing")
@login_required
@permission_required("view_ledger")
def print_advanced_ledger():
    """Print advanced ledger trial balance (professional printing)."""
    from datetime import date, timedelta

    from models import GLAccount
    from services.invoice_profile_service import resolve_print_profile
    from utils.tenant_branding import get_print_header_context

    tid = get_active_tenant_id(current_user)
    settings = resolve_print_profile(tid)

    accounts = GLAccount.query.filter_by(tenant_id=tid, is_active=True, is_header=False).limit(20).all()

    trial_balance_data = []
    for account in accounts:
        balance = account.get_balance()
        if balance != 0:
            trial_balance_data.append(
                {
                    "account": account,
                    "debit": balance if balance > 0 else 0,
                    "credit": abs(balance) if balance < 0 else 0,
                }
            )

    total_debit = sum((row["debit"] for row in trial_balance_data), Decimal("0"))
    total_credit = sum((row["credit"] for row in trial_balance_data), Decimal("0"))
    trial_balance_json = [
        {
            "code": row["account"].code,
            "full_name": row["account"].name,
            "type_ar": row["account"].name_ar or "",
            "debit": float(row["debit"]),
            "credit": float(row["credit"]),
            "balance": float(row["debit"] - row["credit"]),
        }
        for row in trial_balance_data
    ]
    return PrintService.render_print(
        "ledger/professional_printing.html",
        {
            "trial_balance_data": trial_balance_data,
            "trial_balance_json": trial_balance_json,
            "total_debit": total_debit,
            "total_credit": total_credit,
            "date_from": date.today() - timedelta(days=30),
            "date_to": date.today(),
            "print_branding": get_print_header_context(tid, profile=settings),
            "settings": settings,
        },
        tenant_id=tid,
    )


# SETTINGS
@printing_bp.route("/settings", methods=["GET", "POST"])
@login_required
@admin_required
def print_settings():
    from models.tenant import Tenant

    tid = get_active_tenant_id(current_user)
    settings = resolve_print_profile(tid)

    if request.method == "POST":
        from services.invoice_profile_service import save_print_overlay

        tenant = db.session.get(Tenant, tid)
        if tenant is None:
            abort(404)
        with atomic_transaction("print_settings"):
            # Print settings are free-text form fields interpolated into CSS.
            # Validate against the allow-lists so an unexpected token falls
            # back to the model default instead of breaking a rendered sheet.
            values = {
                "paper_size": normalize_paper_size(request.form.get("paper_size")),
                "orientation": normalize_orientation(request.form.get("orientation")),
                "active_invoice_template": request.form.get("active_template", "modern"),
                "invoice_header_color": normalize_hex_color(request.form.get("header_color"), DEFAULT_HEADER_COLOR),
                "invoice_accent_color": normalize_hex_color(request.form.get("accent_color"), DEFAULT_ACCENT_COLOR),
            }
            for key, value in values.items():
                setattr(tenant, key, value)
            save_print_overlay(
                tenant,
                show_logo=request.form.get("show_logo") == "on",
                enable_qr_code=request.form.get("enable_qr_code") == "on",
                enable_watermark=request.form.get("enable_watermark") == "on",
                show_terms=request.form.get("show_terms") == "on",
            )
            db.session.flush()
            LoggingCore.log_audit(
                "print_overlay_saved",
                "tenants",
                tenant.id,
                {"tenant_id": tenant.id, "fields": sorted(values)},
            )
            flash(gettext("تم حفظ إعدادات الطباعة"), "success")
            return redirect(url_for("printing.print_settings"))

    return render_template("printing/settings.html", settings=settings)
