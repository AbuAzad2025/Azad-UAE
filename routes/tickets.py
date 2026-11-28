from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from services.ticket_service import TicketService
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import safe_error
from utils.tenanting import get_active_tenant_id

tickets_bp = Blueprint("tickets", __name__, url_prefix="/tickets")


@tickets_bp.route("/")
@login_required
@permission_required("support.view")
def list_tickets():
    filters = {k: v for k, v in request.args.items() if v}
    tickets = TicketService.search_tickets(filters, current_user)
    # Priority is a small post-filter over the same tenant-scoped result set.
    if filters.get("priority_id"):
        tickets = [t for t in tickets if str(t.priority_id) == str(filters["priority_id"])]
    tid = get_active_tenant_id(current_user)
    categories = TicketService.tenant_categories(tid)
    priorities = TicketService.tenant_priorities(tid)
    users = TicketService.tenant_users(tid)
    statuses = ["open", "waiting", "resolved", "closed"]
    return render_template(
        "tickets/list.html",
        tickets=tickets,
        categories=categories,
        priorities=priorities,
        users=users,
        statuses=statuses,
    )


@tickets_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("support.manage")
def create_ticket():
    if request.method == "POST":
        try:
            if not request.form.get("body"):
                raise ValueError(gettext("وصف التذكرة مطلوب."))
            with atomic_transaction("ticket_create"):
                ticket = TicketService.create_ticket(request.form, current_user)
            flash(gettext("تم إنشاء التذكرة بنجاح"), "success")
            return redirect(url_for("tickets.ticket_detail", ticket_id=ticket.id))
        except Exception as e:
            flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
    tid = get_active_tenant_id(current_user)
    categories = TicketService.tenant_categories(tid)
    priorities = TicketService.tenant_priorities(tid)
    customers = TicketService.tenant_customers(tid)
    users = TicketService.tenant_users(tid)
    return render_template(
        "tickets/detail.html",
        categories=categories,
        priorities=priorities,
        customers=customers,
        users=users,
        form_data=request.form,
    )


@tickets_bp.route("/<int:ticket_id>")
@login_required
@permission_required("support.view")
def ticket_detail(ticket_id):
    try:
        ticket = TicketService.get_ticket(ticket_id, current_user)
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("tickets.list_tickets"))
    tid = get_active_tenant_id(current_user)
    categories = TicketService.tenant_categories(tid)
    priorities = TicketService.tenant_priorities(tid)
    users = TicketService.tenant_users(tid)
    return render_template(
        "tickets/detail.html",
        ticket=ticket,
        categories=categories,
        priorities=priorities,
        users=users,
    )


@tickets_bp.route("/<int:ticket_id>/comment", methods=["POST"])
@login_required
@permission_required("support.manage")
def add_comment(ticket_id):
    try:
        with atomic_transaction("ticket_comment"):
            TicketService.add_comment(ticket_id, request.form, current_user)
        flash(gettext("تم إضافة التعليق"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("tickets.ticket_detail", ticket_id=ticket_id))


@tickets_bp.route("/<int:ticket_id>/assign", methods=["POST"])
@login_required
@permission_required("support.manage")
def assign_ticket(ticket_id):
    user_id = request.form.get("assigned_user_id")
    try:
        with atomic_transaction("ticket_assign"):
            TicketService.assign_ticket(ticket_id, user_id, current_user)
        flash(gettext("تم تعيين التذكرة"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("tickets.ticket_detail", ticket_id=ticket_id))


@tickets_bp.route("/<int:ticket_id>/resolve", methods=["POST"])
@login_required
@permission_required("support.manage")
def resolve_ticket(ticket_id):
    try:
        with atomic_transaction("ticket_resolve"):
            TicketService.resolve_ticket(ticket_id, current_user)
        flash(gettext("تم حل التذكرة"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("tickets.ticket_detail", ticket_id=ticket_id))


@tickets_bp.route("/<int:ticket_id>/close", methods=["POST"])
@login_required
@permission_required("support.manage")
def close_ticket(ticket_id):
    try:
        with atomic_transaction("ticket_close"):
            TicketService.close_ticket(ticket_id, current_user)
        flash(gettext("تم إغلاق التذكرة"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("tickets.ticket_detail", ticket_id=ticket_id))


@tickets_bp.route("/<int:ticket_id>/reopen", methods=["POST"])
@login_required
@permission_required("support.manage")
def reopen_ticket(ticket_id):
    try:
        with atomic_transaction("ticket_reopen"):
            TicketService.reopen_ticket(ticket_id, current_user)
        flash(gettext("تم إعادة فتح التذكرة"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("tickets.ticket_detail", ticket_id=ticket_id))
