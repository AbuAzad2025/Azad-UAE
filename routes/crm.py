from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from models import CRMActivity
from services.crm_lead_service import CRMLeadService
from utils.api_response import error_response, success_response
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import safe_error
from utils.tenanting import get_active_tenant_id

crm_bp = Blueprint("crm", __name__, url_prefix="/crm")


@crm_bp.route("/pipeline")
@login_required
@permission_required("crm.view")
def pipeline():
    tid = get_active_tenant_id(current_user)
    stages = CRMLeadService.tenant_stages(tid)
    leads = CRMLeadService.search_leads({}, current_user)
    teams = CRMLeadService.teams_for_tenant(tid)
    users = CRMLeadService.tenant_users_ordered(tid)
    return render_template(
        "crm/pipeline.html",
        stages=stages,
        leads=leads,
        teams=teams,
        users=users,
    )


def _bounded_int(value, default=None, minimum=1, maximum=1000000):
    """Query-string integers are untrusted: coerce and cap before querying."""
    if value in (None, ""):
        return default
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return min(max(result, minimum), maximum)


@crm_bp.route("/leads")
@login_required
@permission_required("crm.view")
def leads_list():
    filters = dict(request.args)
    # Unknown or hostile values must never reach an int() conversion or an
    # unbounded query: cap both the id filters and the page size.
    for key in ("stage_id", "assigned_user_id"):
        if key in filters:
            filters[key] = _bounded_int(filters[key])
    if "status" in filters and filters["status"] not in ("", "open", "won", "lost"):
        filters["status"] = ""
    per_page = _bounded_int(request.args.get("per_page"), default=200, minimum=1, maximum=200)
    leads = CRMLeadService.search_leads(filters, current_user, per_page=per_page)
    tid = get_active_tenant_id(current_user)
    stages = CRMLeadService.tenant_stages(tid)
    users = CRMLeadService.tenant_users_ordered(tid) if tid else []
    return render_template(
        "crm/leads_list.html",
        leads=leads,
        stages=stages,
        users=users,
        filters=dict(request.args),
    )


@crm_bp.route("/leads/create", methods=["GET", "POST"])
@login_required
@permission_required("crm.manage")
def create_lead():
    if request.method == "POST":
        try:
            with atomic_transaction("crm_create_lead"):
                CRMLeadService.create_lead(request.form, current_user)
            flash(gettext("تم إنشاء العميل المتوقع بنجاح"), "success")
            return redirect(url_for("crm.leads_list"))
        except Exception as e:
            flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
    tid = get_active_tenant_id(current_user)
    stages = CRMLeadService.tenant_stages(tid)
    customers = CRMLeadService.tenant_customers(tid)
    users = CRMLeadService.tenant_users_ordered(tid) if tid else []
    teams = CRMLeadService.tenant_teams(tid)
    return render_template(
        "crm/lead_form.html",
        stages=stages,
        customers=customers,
        users=users,
        teams=teams,
    )


@crm_bp.route("/leads/<int:lead_id>")
@login_required
@permission_required("crm.view")
def lead_detail(lead_id):
    try:
        lead = CRMLeadService.get_lead(lead_id, current_user)
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("crm.leads_list"))
    tid = get_active_tenant_id(current_user)
    stages = CRMLeadService.tenant_stages(tid)
    users = CRMLeadService.tenant_users(tid)
    activities = (
        CRMActivity.query.filter_by(tenant_id=lead.tenant_id, lead_id=lead.id)
        .order_by(CRMActivity.created_at.desc())
        .limit(50)
        .all()
    )
    customers = CRMLeadService.tenant_customers(tid)
    teams = CRMLeadService.tenant_teams(tid)
    return render_template(
        "crm/lead_form.html",
        lead=lead,
        stages=stages,
        users=users,
        customers=customers,
        teams=teams,
        activities=activities,
        view=True,
    )


@crm_bp.route("/leads/<int:lead_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("crm.manage")
def edit_lead(lead_id):
    try:
        lead = CRMLeadService.get_lead(lead_id, current_user)
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("crm.leads_list"))
    if request.method == "POST":
        try:
            with atomic_transaction("crm_update_lead"):
                CRMLeadService.update_lead(lead_id, request.form, current_user)
            flash(gettext("تم تحديث العميل المتوقع بنجاح"), "success")
            return redirect(url_for("crm.leads_list"))
        except Exception as e:
            flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
    tid = get_active_tenant_id(current_user)
    stages = CRMLeadService.tenant_stages(tid)
    customers = CRMLeadService.tenant_customers(tid)
    users = CRMLeadService.tenant_users(tid)
    teams = CRMLeadService.tenant_teams(tid)
    return render_template(
        "crm/lead_form.html",
        lead=lead,
        stages=stages,
        customers=customers,
        users=users,
        teams=teams,
    )


@crm_bp.route("/leads/<int:lead_id>/delete", methods=["POST"])
@login_required
@permission_required("crm.manage")
def delete_lead(lead_id):
    """Soft-delete a CRM lead so the delete buttons have a real endpoint."""
    try:
        with atomic_transaction("crm_delete_lead"):
            CRMLeadService.soft_delete_lead(lead_id, current_user)
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("crm.leads_list"))

    flash(gettext("تم حذف العميل المتوقع بنجاح"), "success")
    return redirect(url_for("crm.leads_list"))


@crm_bp.route("/leads/<int:lead_id>/restore", methods=["POST"])
@login_required
@permission_required("crm.manage")
def restore_lead(lead_id):
    """Undo a lead soft-delete without bypassing tenant/branch scoping."""
    try:
        with atomic_transaction("crm_restore_lead"):
            CRMLeadService.restore_lead(lead_id, current_user)
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("crm.leads_list"))
    flash(gettext("تمت استعادة العميل المتوقع بنجاح"), "success")
    return redirect(url_for("crm.leads_list"))


@crm_bp.route("/leads/<int:lead_id>/convert", methods=["POST"])
@login_required
@permission_required("crm.manage")
def convert_lead(lead_id):
    """Turn a qualified lead into a customer under crm.manage."""
    try:
        with atomic_transaction("crm_convert_lead"):
            CRMLeadService.convert_to_customer(lead_id, current_user)
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("crm.lead_detail", lead_id=lead_id))
    flash(gettext("تم تحويل العميل المتوقع إلى عميل بنجاح"), "success")
    return redirect(url_for("crm.lead_detail", lead_id=lead_id))


@crm_bp.route("/api/activities/<int:activity_id>/done", methods=["POST"])
@login_required
@permission_required("crm.manage")
def api_mark_activity_done(activity_id):
    try:
        with atomic_transaction("crm_activity_done"):
            activity = CRMLeadService.mark_activity_done(activity_id, current_user)
    except ValueError as e:
        if request.is_json:
            return error_response(message=str(e), status_code=400)
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("crm.leads_list"))
    if request.is_json:
        return success_response(data={"activity_id": activity.id, "is_done": True})
    flash(gettext("تم تسجيل إتمام النشاط."), "success")
    return redirect(url_for("crm.lead_detail", lead_id=activity.lead_id))


@crm_bp.route("/api/move-stage", methods=["POST"])
@login_required
@permission_required("crm.manage")
def api_move_stage():
    data = request.get_json(silent=True) or {}
    try:
        with atomic_transaction("crm_move_stage"):
            CRMLeadService.move_stage(data["lead_id"], data["stage_id"], current_user)
        return success_response()
    except (ValueError, KeyError) as e:
        return error_response(message=str(e), status_code=400)


@crm_bp.route("/api/stats")
@login_required
@permission_required("crm.view")
def api_stats():
    stats = CRMLeadService.get_pipeline_stats(current_user)
    return success_response(data=stats)


@crm_bp.route("/api/activities", methods=["POST"])
@login_required
@permission_required("crm.manage")
def api_add_activity():
    data = request.get_json(silent=True) or {}
    try:
        with atomic_transaction("crm_add_activity"):
            CRMLeadService.add_activity(data["lead_id"], data, current_user)
        return success_response()
    except (ValueError, KeyError) as e:
        return error_response(message=str(e), status_code=400)
