from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from services.budget_service import BudgetService
from utils.api_response import error_response, success_response
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import safe_error

budget_bp = Blueprint("budget", __name__, url_prefix="/budgets")


def _budget_or_redirect(budget_id):
    """Resolve a budget or send the user back to the list with a warning.

    ``BudgetService.get_budget`` raises ValueError for a missing id (the
    documented service behaviour); calling it outside a try turned every
    stale link into a 500. The variance route already handled this — the
    detail/edit/action routes now share the same guard.
    """
    try:
        return BudgetService.get_budget(budget_id, None)
    except ValueError:
        flash(gettext("الميزانية غير موجودة."), "warning")
        return None


@budget_bp.route("/")
@login_required
@permission_required("view_ledger")
def index():
    filters = {k: v for k, v in request.args.items() if v}
    budgets = BudgetService.list_budgets(None, filters)
    return render_template("financials/budget/index.html", budgets=budgets)


@budget_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("budget:create")
def create():
    if request.method == "POST":
        try:
            data = _parse_budget_form(request.form)
            # current_user, not None. BudgetService.create_budget stamps
            # created_by=user.id and approve_budget stamps approved_by=user.id, so
            # passing None raised AttributeError inside the service - which the
            # except clause below does not catch, because it only handles
            # ValueError and KeyError. That is why POST /budgets/create answered
            # 500 instead of showing the validation message the route had already
            # prepared for it.
            with atomic_transaction("budget_create"):
                budget = BudgetService.create_budget(data, current_user)
            flash(gettext("تم إنشاء الميزانية"), "success")
            return redirect(url_for("budget.detail", budget_id=budget.id))
        except (ValueError, KeyError) as e:
            flash(safe_error(e, context=__name__), "danger")
    return render_template("financials/budget/form.html", budget=None)


@budget_bp.route("/<int:budget_id>")
@login_required
@permission_required("view_ledger")
def detail(budget_id):
    budget = _budget_or_redirect(budget_id)
    if budget is None:
        return redirect(url_for("budget.index"))
    return render_template("financials/budget/detail.html", budget=budget)


@budget_bp.route("/<int:budget_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("budget:create")
def edit(budget_id):
    budget = _budget_or_redirect(budget_id)
    if budget is None:
        return redirect(url_for("budget.index"))
    if request.method == "POST":
        try:
            data = _parse_budget_form(request.form)
            with atomic_transaction("budget_update"):
                BudgetService.update_budget(budget, data)
            flash(gettext("تم تحديث الميزانية"), "success")
            return redirect(url_for("budget.detail", budget_id=budget.id))
        except (ValueError, KeyError) as e:
            flash(safe_error(e, context=__name__), "danger")
    return render_template("financials/budget/form.html", budget=budget)


@budget_bp.route("/<int:budget_id>/approve", methods=["POST"])
@login_required
@permission_required("budget:approve")
def approve(budget_id):
    budget = _budget_or_redirect(budget_id)
    if budget is None:
        return redirect(url_for("budget.index"))
    try:
        with atomic_transaction("budget_approve"):
            BudgetService.approve_budget(budget, current_user)
        flash(gettext("تمت الموافقة على الميزانية"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("budget.detail", budget_id=budget.id))


@budget_bp.route("/<int:budget_id>/activate", methods=["POST"])
@login_required
@permission_required("budget:approve")
def activate(budget_id):
    budget = _budget_or_redirect(budget_id)
    if budget is None:
        return redirect(url_for("budget.index"))
    try:
        with atomic_transaction("budget_activate"):
            BudgetService.activate_budget(budget)
        flash(gettext("تم تنشيط الميزانية"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("budget.detail", budget_id=budget.id))


@budget_bp.route("/<int:budget_id>/close", methods=["POST"])
@login_required
@permission_required("budget:approve")
def close(budget_id):
    budget = _budget_or_redirect(budget_id)
    if budget is None:
        return redirect(url_for("budget.index"))
    try:
        with atomic_transaction("budget_close"):
            BudgetService.close_budget(budget)
        flash(gettext("تم إغلاق الميزانية"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("budget.detail", budget_id=budget.id))


@budget_bp.route("/<int:budget_id>/delete", methods=["POST"])
@login_required
@permission_required("budget:create")
def delete(budget_id):
    budget = _budget_or_redirect(budget_id)
    if budget is None:
        return redirect(url_for("budget.index"))
    try:
        with atomic_transaction("budget_delete"):
            BudgetService.delete_budget(budget)
        flash(gettext("تم حذف الميزانية"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("budget.index"))


@budget_bp.route("/<int:budget_id>/variance")
@login_required
@permission_required("view_ledger")
def variance(budget_id):
    # BudgetService.get_budget raises ValueError rather than returning None for a
    # missing id, and variance_report does not catch it, so a stale link - or
    # simply budget 1 not existing - answered 500. The ValueError is the service's
    # documented behaviour and other routes rely on it, so it is handled here.
    try:
        report = BudgetService.variance_report(budget_id, None)
    except ValueError:
        flash(gettext("الميزانية غير موجودة."), "warning")
        return redirect(url_for("budget.index"))
    return render_template("financials/budget/variance.html", report=report)


@budget_bp.route("/api/create", methods=["POST"])
@login_required
@permission_required("budget:create")
def api_create():
    data = request.get_json(silent=True) or {}
    try:
        with atomic_transaction("budget_api_create"):
            budget = BudgetService.create_budget(data, current_user)
        return success_response(
            data={"id": budget.id, "budget_number": budget.budget_number},
            message=gettext("تم إنشاء الميزانية"),
            status_code=201,
        )
    except (ValueError, KeyError) as e:
        return error_response(message=str(e), status_code=400)


def _parse_budget_form(form):
    lines = []
    line_index = 0
    while True:
        code = form.get(f"line_{line_index}_account_code")
        amount = form.get(f"line_{line_index}_budgeted_amount")
        if code is None or code == "":
            break
        lines.append(
            {
                "account_code": code,
                "budgeted_amount": amount or "0",
                "notes": form.get(f"line_{line_index}_notes", ""),
            }
        )
        line_index += 1

    return {
        "name_ar": form.get("name_ar", ""),
        "name_en": form.get("name_en"),
        "fiscal_year": form.get("fiscal_year", date.today().year),
        "period_type": form.get("period_type", "annual"),
        "period_start": form.get("period_start", date.today().isoformat()),
        "period_end": form.get("period_end", date.today().isoformat()),
        "enforcement": form.get("enforcement", "warn"),
        "branch_id": form.get("branch_id"),
        "notes": form.get("notes"),
        "lines": lines,
    }
