from datetime import UTC, datetime, timedelta

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from extensions import db
from models import Campaign, Shipment, WarrantyClaim
from services.logging_core import LoggingCore
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required, require_subscription_feature
from utils.error_messages import safe_error
from utils.numeric_input import parse_decimal_field
from utils.tenanting import get_active_tenant_id

uinv_bp = Blueprint("unified_inventory", __name__, url_prefix="/uinv")


@uinv_bp.route("/campaigns")
@login_required
@permission_required("manage_products")
@require_subscription_feature("campaigns")
def campaigns_index():
    tid = get_active_tenant_id(current_user)
    from services.campaign_service import CampaignService

    campaigns = CampaignService.list_active_campaigns(tid)
    return render_template("unified_inventory/campaigns.html", campaigns=campaigns)


@uinv_bp.route("/campaigns", methods=["POST"])
@login_required
@permission_required("manage_products")
@require_subscription_feature("campaigns")
def campaigns_create():
    tid = get_active_tenant_id(current_user)
    if not tid:
        flash(gettext("لا توجد شركة نشطة."), "warning")
        return redirect(url_for("unified_inventory.campaigns_index"))
    try:
        c = Campaign(
            tenant_id=tid,
            name=request.form.get("name"),
            campaign_type=request.form.get("campaign_type", "percentage"),
            coupon_code=request.form.get("coupon_code"),
            discount_value=parse_decimal_field(request.form.get("discount_value"), field="discount_value"),
            min_order_amount=parse_decimal_field(request.form.get("min_order_amount"), field="min_order_amount"),
            start_date=datetime.now(UTC),
            end_date=datetime.now(UTC) + timedelta(days=30),
            is_active=True,
        )
        with atomic_transaction("campaign_create"):
            db.session.add(c)
            LoggingCore.log_audit("create", "campaigns", c.id)
        flash(gettext("تم إنشاء الحملة."), "success")
    except Exception as e:
        flash(gettext("تعذر إنشاء الحملة: %(error)s", error=safe_error(e, context=__name__)), "danger")
    return redirect(url_for("unified_inventory.campaigns_index"))


@uinv_bp.route("/warranty")
@login_required
@permission_required("manage_products")
@require_subscription_feature("warranty_tracking")
def warranty_index():
    tid = get_active_tenant_id(current_user)
    from services.warranty_service import WarrantyService

    claims = WarrantyService.list_claims(tid)
    return render_template("unified_inventory/warranty.html", claims=claims)


@uinv_bp.route("/warranty", methods=["POST"])
@login_required
@permission_required("manage_products")
@require_subscription_feature("warranty_tracking")
def warranty_create():
    tid = get_active_tenant_id(current_user)
    if not tid:
        flash(gettext("لا توجد شركة نشطة."), "warning")
        return redirect(url_for("unified_inventory.warranty_index"))
    try:
        claim = WarrantyClaim(
            tenant_id=tid,
            sale_id=int(request.form.get("sale_id") or 0),
            sale_line_id=int(request.form.get("sale_line_id") or 0) or None,
            product_id=int(request.form.get("product_id") or 0),
            claim_type=request.form.get("claim_type", "repair"),
            description=request.form.get("description"),
            status="open",
        )
        with atomic_transaction("warranty_claim_create"):
            db.session.add(claim)
            LoggingCore.log_audit("create", "warranty_claims", claim.id)
        flash(gettext("تم إنشاء مطالبة الضمان."), "success")
    except Exception as e:
        flash(gettext("تعذر إتمام العملية: %(error)s", error=safe_error(e, context=__name__)), "danger")
    return redirect(url_for("unified_inventory.warranty_index"))


@uinv_bp.route("/shipments")
@login_required
@permission_required("manage_warehouse")
def shipments_index():
    tid = get_active_tenant_id(current_user)
    from services.shipment_service import ShipmentService

    shipments = ShipmentService.list_shipments(tid)
    return render_template("unified_inventory/shipments.html", shipments=shipments)


@uinv_bp.route("/shipments", methods=["POST"])
@login_required
@permission_required("manage_warehouse")
def shipments_create():
    tid = get_active_tenant_id(current_user)
    if not tid:
        flash(gettext("لا توجد شركة نشطة."), "warning")
        return redirect(url_for("unified_inventory.shipments_index"))
    try:
        s = Shipment(
            tenant_id=tid,
            carrier_name=request.form.get("carrier_name"),
            tracking_number=request.form.get("tracking_number"),
            source_type="sale",
            source_id=int(request.form.get("source_id") or 0),
            shipping_cost=parse_decimal_field(request.form.get("shipping_cost"), field="shipping_cost"),
            customs_duty=parse_decimal_field(request.form.get("customs_duty"), field="customs_duty"),
            insurance=parse_decimal_field(request.form.get("insurance"), field="insurance"),
            status="pending",
        )
        with atomic_transaction("shipment_create"):
            db.session.add(s)
            LoggingCore.log_audit("create", "shipments", s.id)
        flash(gettext("تم إنشاء الشحنة."), "success")
    except Exception as e:
        flash(gettext("تعذر إتمام العملية: %(error)s", error=safe_error(e, context=__name__)), "danger")
    return redirect(url_for("unified_inventory.shipments_index"))
