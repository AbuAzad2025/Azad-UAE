from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from services.email_marketing_service import EmailMarketingService
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import safe_error

email_marketing_bp = Blueprint("email_marketing", __name__, url_prefix="/marketing")


@email_marketing_bp.route("/")
@login_required
@permission_required("marketing.manage")
def campaigns():
    campaign_list = EmailMarketingService.list_campaigns(current_user)
    list_data = EmailMarketingService.list_lists(current_user)
    template_data = EmailMarketingService.list_templates(current_user)
    return render_template(
        "marketing/campaign_list.html",
        campaigns=campaign_list,
        lists=list_data,
        templates=template_data,
    )


@email_marketing_bp.route("/campaigns/create", methods=["GET", "POST"])
@login_required
@permission_required("marketing.manage")
def create_campaign():
    if request.method == "POST":
        try:
            with atomic_transaction("marketing_create_campaign"):
                EmailMarketingService.create_campaign(request.form, current_user)
            flash(gettext("تم إنشاء الحملة"), "success")
            return redirect(url_for("email_marketing.campaigns"))
        except Exception as e:
            flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
    list_data = EmailMarketingService.list_lists(current_user)
    template_data = EmailMarketingService.list_templates(current_user)
    return render_template(
        "marketing/campaign_form.html", lists=list_data, templates=template_data, form_data=request.form
    )


@email_marketing_bp.route("/campaigns/<int:campaign_id>")
@login_required
@permission_required("marketing.manage")
def campaign_detail(campaign_id):
    try:
        stats = EmailMarketingService.get_campaign_stats(campaign_id, current_user)
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("email_marketing.campaigns"))
    # Review data for the send confirmation step, sourced through the service
    # so the route never reaches into another tenant's rows itself.
    campaign = next(
        (c for c in EmailMarketingService.list_campaigns(current_user) if c.id == stats["campaign"]["id"]),
        None,
    )
    review = None
    if campaign and campaign.status == "draft":
        subscribers = campaign.list.subscribers if campaign.list else []
        review = {
            "list_name": campaign.list.name if campaign.list else "",
            "subject": campaign.template.subject if campaign.template else "",
            "recipient_count": len([s for s in subscribers if s.status == "subscribed"]),
        }
    return render_template("marketing/stats.html", stats=stats, review=review, form_data=request.form)


@email_marketing_bp.route("/campaigns/<int:campaign_id>/send", methods=["POST"])
@login_required
@permission_required("marketing.manage")
def send_campaign(campaign_id):
    if request.form.get("confirm_send") != "1":
        flash(gettext("يرجى مراجعة عدد المستلمين والموضوع ثم تأكيد الإرسال."), "danger")
        return redirect(url_for("email_marketing.campaign_detail", campaign_id=campaign_id))
    try:
        with atomic_transaction("marketing_send_campaign"):
            EmailMarketingService.send_campaign(campaign_id, current_user)
        flash(gettext("تم إرسال الحملة"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("email_marketing.campaign_detail", campaign_id=campaign_id))


@email_marketing_bp.route("/lists")
@login_required
@permission_required("marketing.manage")
def lists():
    list_data = EmailMarketingService.list_lists(current_user)
    return render_template(
        "marketing/campaign_list.html",
        campaigns=EmailMarketingService.list_campaigns(current_user),
        lists=list_data,
        templates=EmailMarketingService.list_templates(current_user),
        tab="lists",
        form_data=request.form,
    )


@email_marketing_bp.route("/lists/create", methods=["POST"])
@login_required
@permission_required("marketing.manage")
def create_list():
    try:
        with atomic_transaction("marketing_create_list"):
            EmailMarketingService.create_list(request.form, current_user)
        flash(gettext("تم إنشاء القائمة"), "success")
    except (ValueError, KeyError) as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("email_marketing.lists"))


@email_marketing_bp.route("/templates")
@login_required
@permission_required("marketing.manage")
def templates():
    template_data = EmailMarketingService.list_templates(current_user)
    return render_template(
        "marketing/campaign_list.html",
        campaigns=EmailMarketingService.list_campaigns(current_user),
        lists=EmailMarketingService.list_lists(current_user),
        templates=template_data,
        tab="templates",
        form_data=request.form,
    )


@email_marketing_bp.route("/templates/create", methods=["POST"])
@login_required
@permission_required("marketing.manage")
def create_template():
    try:
        with atomic_transaction("marketing_create_template"):
            EmailMarketingService.create_template(request.form, current_user)
        flash(gettext("تم إنشاء القالب"), "success")
    except (ValueError, KeyError) as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("email_marketing.templates"))
