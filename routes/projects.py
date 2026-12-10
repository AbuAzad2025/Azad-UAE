from decimal import DecimalException

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from models import Customer
from services.project_service import ProjectService
from utils.api_response import error_response, success_response
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import ErrorCategory, refuse, safe_error
from utils.tenanting import get_active_tenant_id, tenant_query

projects_bp = Blueprint("projects", __name__, url_prefix="/projects")

_BAD_INPUT = (ValueError, KeyError, TypeError, DecimalException)


def _detail_redirect(project_id):
    try:
        return redirect(url_for("projects.project_detail", project_id=int(project_id)))
    except (TypeError, ValueError):
        return redirect(url_for("projects.list_projects"))


def _timesheet_redirect(entry, posted_project_id):
    """Prefer the task's project over a caller-controlled project_id."""
    task = getattr(entry, "task", None) if entry is not None else None
    project_id = getattr(task, "project_id", None) if task is not None else None
    if not isinstance(project_id, int):
        project_id = posted_project_id
    return _detail_redirect(project_id)


@projects_bp.route("/")
@login_required
@permission_required("project.view")
def list_projects():
    archived = request.args.get("archived") == "1"
    projects = ProjectService.list_projects(current_user, archived=archived)
    return render_template("projects/list.html", projects=projects, archived=archived)


@projects_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("project.manage")
def create_project():
    if request.method == "POST":
        try:
            with atomic_transaction("project_create"):
                project = ProjectService.create_project(request.form, current_user)
            flash(gettext("تم إنشاء المشروع بنجاح"), "success")
            return redirect(url_for("projects.project_detail", project_id=project.id))
        except Exception as e:
            flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
    customers = tenant_query(Customer, current_user).filter_by(is_active=True).order_by(Customer.name).all()
    users = ProjectService.active_users_for_tenant(get_active_tenant_id(current_user))
    return render_template("projects/task_form.html", customers=customers, users=users, form_data=request.form)


@projects_bp.route("/<int:project_id>")
@login_required
@permission_required("project.view")
def project_detail(project_id):
    try:
        project = ProjectService.get_project(project_id, current_user)
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("projects.list_projects"))
    stages = ProjectService.stages_for_project(project.id, current_user)
    tasks = ProjectService.tasks_for_project(project.id, current_user)
    tid = get_active_tenant_id(current_user)
    members = ProjectService.members_for_project(project.id, current_user)
    timesheets = ProjectService.timesheets_for_project(project.id, current_user)
    users = ProjectService.active_users_for_tenant(tid)
    return render_template(
        "projects/detail.html",
        project=project,
        stages=stages,
        tasks=tasks,
        members=members,
        timesheets=timesheets,
        users=users,
    )


@projects_bp.route("/<int:project_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("project.manage")
def edit_project(project_id):
    try:
        project = ProjectService.get_project(project_id, current_user)
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
        return redirect(url_for("projects.list_projects"))
    if request.method == "POST":
        try:
            with atomic_transaction("project_update"):
                ProjectService.update_project(project_id, request.form, current_user)
            flash(gettext("تم تحديث المشروع"), "success")
            return redirect(url_for("projects.project_detail", project_id=project_id))
        except _BAD_INPUT as e:
            refuse(e, context="project update", category=ErrorCategory.VALIDATION)
        except Exception as e:
            flash(gettext(f"حدث خطأ: {safe_error(e, context=__name__)}"), "danger")
    customers = tenant_query(Customer, current_user).filter_by(is_active=True).all()
    users = ProjectService.active_users_for_tenant(get_active_tenant_id(current_user))
    return render_template(
        "projects/task_form.html",
        project=project,
        customers=customers,
        users=users,
        form_data=request.form,
    )


@projects_bp.route("/<int:project_id>/archive", methods=["POST"])
@login_required
@permission_required("project.manage")
def archive_project(project_id):
    try:
        with atomic_transaction("project_archive"):
            ProjectService.archive_project(project_id, current_user)
        flash(gettext("تم أرشفة المشروع"), "success")
    except _BAD_INPUT as e:
        refuse(e, context="project archive", category=ErrorCategory.VALIDATION)
    return _detail_redirect(project_id)


@projects_bp.route("/<int:project_id>/restore", methods=["POST"])
@login_required
@permission_required("project.manage")
def restore_project(project_id):
    try:
        with atomic_transaction("project_restore"):
            ProjectService.restore_project(project_id, current_user)
        flash(gettext("تمت استعادة المشروع"), "success")
    except _BAD_INPUT as e:
        refuse(e, context="project restore", category=ErrorCategory.VALIDATION)
    return _detail_redirect(project_id)


@projects_bp.route("/<int:project_id>/tasks", methods=["POST"])
@login_required
@permission_required("project.manage")
def add_task(project_id):
    try:
        with atomic_transaction("project_add_task"):
            ProjectService.create_task(project_id, request.form, current_user)
        flash(gettext("تم إنشاء المهمة"), "success")
    except _BAD_INPUT as e:
        refuse(e, context="project add task", category=ErrorCategory.VALIDATION)
    return _detail_redirect(project_id)


@projects_bp.route("/api/move-task", methods=["POST"])
@login_required
@permission_required("project.manage")
def api_move_task():
    data = request.get_json(silent=True) or {}
    try:
        with atomic_transaction("project_move_task"):
            ProjectService.move_task(data["task_id"], data["stage_id"], current_user)
        return success_response()
    except _BAD_INPUT as e:
        return error_response(message=str(e), status_code=400)


@projects_bp.route("/api/log-timesheet", methods=["POST"])
@login_required
@permission_required("project.manage")
def api_log_timesheet():
    # The modal posts ordinary form data; API clients keep sending JSON.
    is_form = not request.is_json and bool(request.form)
    data = request.get_json(silent=True) or request.form or {}
    try:
        with atomic_transaction("project_log_timesheet"):
            ts = ProjectService.log_timesheet(data["task_id"], data, current_user)
        if is_form:
            flash(gettext("تم تسجيل الساعات"), "success")
            return _timesheet_redirect(ts, data.get("project_id"))
        status = getattr(ts, "status", None)
        payload = {"id": ts.id, "hours": float(ts.hours)}
        if isinstance(status, str):
            payload["status"] = status
        return success_response(data=payload)
    except _BAD_INPUT as e:
        if is_form:
            refuse(e, context="project log timesheet", category=ErrorCategory.VALIDATION)
            return _timesheet_redirect(None, data.get("project_id"))
        return error_response(message=str(e), status_code=400)


def _timesheet_decision(timesheet_id, action, *, correction=False):
    data = request.get_json(silent=True) or request.form or {}
    try:
        with atomic_transaction(f"project_timesheet_{action}"):
            if correction:
                entry = ProjectService.correct_timesheet(timesheet_id, data, current_user)
            elif action == "approve":
                entry = ProjectService.approve_timesheet(timesheet_id, current_user)
            else:
                entry = ProjectService.reject_timesheet(timesheet_id, current_user)
        return success_response(data={"id": entry.id, "status": entry.status})
    except _BAD_INPUT as e:
        return error_response(message=str(e), status_code=400)


@projects_bp.route("/api/timesheet/<int:timesheet_id>/approve", methods=["POST"])
@login_required
@permission_required("project.manage")
def approve_timesheet(timesheet_id):
    return _timesheet_decision(timesheet_id, "approve")


@projects_bp.route("/api/timesheet/<int:timesheet_id>/reject", methods=["POST"])
@login_required
@permission_required("project.manage")
def reject_timesheet(timesheet_id):
    return _timesheet_decision(timesheet_id, "reject")


@projects_bp.route("/api/timesheet/<int:timesheet_id>/correct", methods=["POST"])
@login_required
@permission_required("project.manage")
def correct_timesheet(timesheet_id):
    return _timesheet_decision(timesheet_id, "correct", correction=True)


@projects_bp.route("/<int:project_id>/gantt")
@login_required
@permission_required("project.view")
def api_gantt(project_id):
    try:
        data = ProjectService.get_gantt_data(project_id, current_user)
        return success_response(data=data)
    except ValueError as e:
        return error_response(message=str(e), status_code=404)


@projects_bp.route("/<int:project_id>/members", methods=["POST"])
@login_required
@permission_required("project.manage")
def add_member(project_id):
    try:
        with atomic_transaction("project_add_member"):
            ProjectService.add_member(
                project_id,
                request.form["user_id"],
                request.form.get("role", "member"),
                current_user,
            )
        flash(gettext("تم إضافة العضو"), "success")
    except _BAD_INPUT as e:
        refuse(e, context="project add member", category=ErrorCategory.VALIDATION)
    return _detail_redirect(project_id)


@projects_bp.route("/<int:project_id>/members/<int:member_id>/remove", methods=["POST"])
@login_required
@permission_required("project.manage")
def remove_member(project_id, member_id):
    try:
        with atomic_transaction("project_remove_member"):
            ProjectService.remove_member(project_id, member_id, current_user)
        flash(gettext("تمت إزالة العضو"), "success")
    except _BAD_INPUT as e:
        refuse(e, context="project remove member", category=ErrorCategory.VALIDATION)
    return _detail_redirect(project_id)


@projects_bp.route("/<int:project_id>/members/<int:member_id>/role", methods=["POST"])
@login_required
@permission_required("project.manage")
def change_member_role(project_id, member_id):
    try:
        with atomic_transaction("project_change_member_role"):
            ProjectService.change_member_role(project_id, member_id, request.form.get("role", "member"), current_user)
        flash(gettext("تم تغيير دور العضو"), "success")
    except _BAD_INPUT as e:
        refuse(e, context="project change member role", category=ErrorCategory.VALIDATION)
    return _detail_redirect(project_id)
