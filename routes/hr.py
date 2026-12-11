from datetime import date

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from models import Department, HRContract, LeaveRequest, LeaveType, OvertimeEntry
from services.hr_service import HRService, LeaveBalanceService, OvertimeService
from services.logging_core import LoggingCore
from utils.branching import branch_scope_id_for
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import ErrorCategory, refuse, safe_error
from utils.tenanting import get_active_tenant_id, tenant_get_or_404, tenant_query

hr_bp = Blueprint("hr", __name__, url_prefix="/hr")


@hr_bp.route("/attendance")
@login_required
@permission_required("hr.view")
def attendance():
    filters = {}
    if request.args.get("user_id"):
        filters["user_id"] = request.args["user_id"]
    if request.args.get("date_from"):
        filters["date_from"] = request.args["date_from"]
    if request.args.get("date_to"):
        filters["date_to"] = request.args["date_to"]
    records = HRService.report_attendance(filters, current_user)
    tid = get_active_tenant_id(current_user)
    departments = HRService.list_departments(current_user)
    users = HRService.list_active_users(tid)
    return render_template(
        "hr/attendance.html",
        records=records,
        departments=departments,
        users=users,
    )


@hr_bp.route("/attendance/clock-in", methods=["POST"])
@login_required
@permission_required("hr.view")
def clock_in():
    try:
        # A clock-in belongs to a branch even when the form does not send one.
        branch_id = request.form.get("branch_id") or branch_scope_id_for(current_user)
        with atomic_transaction("hr_clock_in"):
            att = HRService.clock_in(current_user, branch_id)
        flash(
            gettext(f"تم تسجيل الحضور الساعة {att.check_in.strftime('%H:%M')}"),
            "success",
        )
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.attendance"))


@hr_bp.route("/attendance/clock-out", methods=["POST"])
@login_required
@permission_required("hr.view")
def clock_out():
    try:
        with atomic_transaction("hr_clock_out"):
            att = HRService.clock_out(current_user)
        flash(gettext(f"تم تسجيل الانصراف. عدد ساعات العمل: {att.work_hours}"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.attendance"))


@hr_bp.route("/attendance/<int:attendance_id>/correct", methods=["POST"])
@login_required
@permission_required("hr.manage")
def correct_attendance(attendance_id):
    from models import Attendance

    tenant_get_or_404(Attendance, attendance_id)
    reason = request.form.get("reason", "")
    try:
        with atomic_transaction("hr_correct_attendance"):
            att = HRService.correct_attendance(attendance_id, request.form, current_user)
        LoggingCore.log_audit(
            "correct",
            "attendances",
            att.id,
            {"reason": reason, "work_hours": str(att.work_hours), "actor_id": current_user.id},
        )
        flash(gettext("تم تصحيح سجل الحضور"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.attendance"))


@hr_bp.route("/leaves")
@login_required
@permission_required("hr.view")
def leaves_list():
    filters = {k: v for k, v in request.args.items() if v}
    leaves = HRService.list_leaves(filters, current_user)
    tid = get_active_tenant_id(current_user)
    leave_types = tenant_query(LeaveType).filter_by(is_active=True).all() if tid else []
    users = HRService.list_active_users(tid)
    return render_template(
        "hr/leave_list.html",
        leaves=leaves,
        leave_types=leave_types,
        users=users,
    )


@hr_bp.route("/leaves/request", methods=["GET", "POST"])
@login_required
@permission_required("hr.view")
def request_leave():
    if request.method == "POST":
        try:
            with atomic_transaction("hr_request_leave"):
                leave = HRService.request_leave(request.form, current_user)
            LoggingCore.log_audit(
                "request",
                "leave_requests",
                leave.id,
                {"user_id": leave.user_id, "duration": str(leave.duration), "state": leave.state},
            )
            flash(gettext("تم تقديم طلب الإجازة"), "success")
            return redirect(url_for("hr.leaves_list"))
        except Exception as e:
            refuse(e, context=__name__, category=ErrorCategory.BUSINESS)
    leave_types = tenant_query(LeaveType).filter_by(is_active=True).all() if get_active_tenant_id(current_user) else []
    return render_template("hr/leave_form.html", leave_types=leave_types, form_data=request.form)


@hr_bp.route("/leaves/<int:leave_id>/approve", methods=["POST"])
@login_required
@permission_required("hr.manage")
def approve_leave(leave_id):
    tenant_get_or_404(LeaveRequest, leave_id)
    try:
        with atomic_transaction("hr_approve_leave"):
            leave = HRService.approve_leave(leave_id, current_user)
        LoggingCore.log_audit("approve", "leave_requests", leave.id, {"state": "approved", "actor_id": current_user.id})
        flash(gettext("تم الموافقة على طلب الإجازة"), "success")
    except ValueError as e:
        refuse(e, context=__name__, category=ErrorCategory.BUSINESS)
    return redirect(url_for("hr.leaves_list"))


@hr_bp.route("/leaves/<int:leave_id>/refuse", methods=["POST"])
@login_required
@permission_required("hr.manage")
def refuse_leave(leave_id):
    tenant_get_or_404(LeaveRequest, leave_id)
    reason = request.form.get("rejected_reason", "")
    try:
        with atomic_transaction("hr_refuse_leave"):
            leave = HRService.refuse_leave(leave_id, current_user, reason)
        LoggingCore.log_audit(
            "refuse", "leave_requests", leave.id, {"state": "refused", "reason": reason, "actor_id": current_user.id}
        )
        flash(gettext("تم رفض طلب الإجازة"), "success")
    except ValueError as e:
        refuse(e, context=__name__, category=ErrorCategory.BUSINESS)
    return redirect(url_for("hr.leaves_list"))


@hr_bp.route("/departments")
@login_required
@permission_required("hr.view")
def departments_list():
    departments = HRService.list_departments(current_user)
    return render_template("hr/attendance.html", departments=departments, tab="departments")


@hr_bp.route("/departments/create", methods=["POST"])
@login_required
@permission_required("hr.manage")
def create_department():
    try:
        with atomic_transaction("hr_create_department"):
            dept = HRService.create_department(request.form, current_user)
        LoggingCore.log_audit("create", "departments", dept.id, {"name": dept.name})
        flash(gettext("تم إنشاء القسم"), "success")
    except (ValueError, KeyError) as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.departments_list"))


@hr_bp.route("/departments/<int:department_id>/edit", methods=["POST"])
@login_required
@permission_required("hr.manage")
def edit_department(department_id):
    tenant_get_or_404(Department, department_id)
    try:
        with atomic_transaction("hr_edit_department"):
            dept = HRService.update_department(department_id, request.form, current_user)
        LoggingCore.log_audit("update", "departments", dept.id, {"name": dept.name})
        flash(gettext("تم تحديث القسم"), "success")
    except (ValueError, KeyError) as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.departments_list"))


@hr_bp.route("/departments/<int:department_id>/toggle", methods=["POST"])
@login_required
@permission_required("hr.manage")
def toggle_department(department_id):
    tenant_get_or_404(Department, department_id)
    active = request.form.get("is_active", "1").lower() in ("1", "true", "on", "yes")
    try:
        with atomic_transaction("hr_toggle_department"):
            dept = HRService.set_department_active(department_id, active, current_user)
        LoggingCore.log_audit("toggle_active", "departments", dept.id, {"is_active": active})
        flash(gettext("تم تحديث حالة القسم"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.departments_list"))


@hr_bp.route("/contracts/create", methods=["POST"])
@login_required
@permission_required("hr.manage")
def create_contract():
    try:
        with atomic_transaction("hr_create_contract"):
            contract = HRService.create_contract(request.form, current_user)
        LoggingCore.log_audit("create", "hr_contracts", contract.id, {"user_id": contract.user_id, "state": "draft"})
        flash(gettext("تم إنشاء العقد"), "success")
    except (ValueError, KeyError) as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.departments_list"))


@hr_bp.route("/contracts/<int:contract_id>/transition", methods=["POST"])
@login_required
@permission_required("hr.manage")
def transition_contract(contract_id):
    tenant_get_or_404(HRContract, contract_id)
    try:
        with atomic_transaction("hr_transition_contract"):
            contract = HRService.transition_contract(contract_id, request.form.get("state"), current_user)
        LoggingCore.log_audit("transition", "hr_contracts", contract.id, {"state": contract.state})
        flash(gettext("تم تحديث حالة العقد"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.departments_list"))


# Leave Balance Ledger
@hr_bp.route("/leave-ledger")
@login_required
@permission_required("hr:leave_manage")
def leave_ledger():
    tid = get_active_tenant_id(current_user)
    year = request.args.get("year", date.today().year, type=int)
    user_id = request.args.get("user_id", type=int)
    users = HRService.list_active_users(tid)
    # With no user selected show every active user's balance for the year —
    # an empty ledger with balances on file was a dead end for the operator.
    if user_id:
        balances = LeaveBalanceService.list_balances(user_id, year, tid)
    else:
        balances = []
        for u in users:
            balances.extend(LeaveBalanceService.list_balances(u.id, year, tid))
    leave_types = tenant_query(LeaveType).all() if tid else []
    return render_template(
        "hr/leave_ledger.html",
        balances=balances,
        users=users,
        leave_types=leave_types,
        selected_year=year,
        selected_user_id=user_id,
    )


@hr_bp.route("/leave-ledger/accrue", methods=["POST"])
@login_required
@permission_required("hr:leave_manage")
def accrue_leave():
    # Initialised before the try: an invalid POST must still be able to
    # redirect back to the ledger with a usable year.
    year = request.args.get("year", date.today().year, type=int)
    user_id = request.form.get("user_id", type=int)
    try:
        user_id = int(request.form["user_id"])
        leave_type_id = int(request.form["leave_type_id"])
        # The form submits `entitled_days`; `days` is kept as a legacy fallback.
        days = request.form.get("entitled_days", request.form.get("days", "1"))
        year = int(request.form.get("year") or request.args.get("year", date.today().year))
        tid = get_active_tenant_id(current_user)
        with atomic_transaction("hr_accrue_leave"):
            balance = LeaveBalanceService.accrue_leave(user_id, leave_type_id, year, float(days), tid)
        LoggingCore.log_audit(
            "accrue",
            "leave_balances",
            balance.id,
            {"user_id": user_id, "leave_type_id": leave_type_id, "year": year, "days": str(days)},
        )
        flash(gettext("تم احتساب أيام الإجازة"), "success")
    except (ValueError, KeyError) as e:
        flash(safe_error(e, context=__name__), "danger")
    if user_id is not None:
        return redirect(url_for("hr.leave_ledger", user_id=user_id, year=year))
    return redirect(url_for("hr.leave_ledger", year=year))


@hr_bp.route("/leave-ledger/carry-forward", methods=["POST"])
@login_required
@permission_required("hr:leave_manage")
def carry_forward_leave():
    try:
        user_id = int(request.form["user_id"])
        leave_type_id = int(request.form["leave_type_id"])
        from_year = int(request.form["from_year"])
        tid = get_active_tenant_id(current_user)
        with atomic_transaction("hr_carry_forward_leave"):
            balance = LeaveBalanceService.carry_forward_leave(user_id, leave_type_id, from_year, tid)
        LoggingCore.log_audit(
            "carry_forward",
            "leave_balances",
            balance.id if balance else None,
            {"user_id": user_id, "leave_type_id": leave_type_id, "from_year": from_year},
        )
        flash(gettext("تم تحويل الرصيد إلى السنة الجديدة"), "success")
    except (ValueError, KeyError) as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.leave_ledger"))


# Overtime Management
@hr_bp.route("/overtime")
@login_required
@permission_required("hr.manage")
def overtime_list():
    filters = {k: v for k, v in request.args.items() if v}
    entries = OvertimeService.list_entries(current_user, filters)
    # The service filters user/status/date range; hours is a small post-filter
    # over the same result set so the list and the filter stay consistent.
    min_hours = request.args.get("min_hours", type=float)
    if min_hours is not None:
        entries = [e for e in entries if float(e.hours or 0) >= min_hours]
    tid = get_active_tenant_id(current_user)
    users = HRService.list_active_users(tid)
    return render_template("hr/overtime.html", entries=entries, users=users, filters=filters)


@hr_bp.route("/overtime/create", methods=["POST"])
@login_required
@permission_required("hr.view")
def create_overtime():
    try:
        data = {
            "user_id": request.form["user_id"],
            "branch_id": request.form.get("branch_id"),
            "overtime_date": request.form["overtime_date"],
            "hours": request.form["hours"],
            "rate_multiplier": request.form.get("rate_multiplier", "1.0"),
            "overtime_type": request.form.get("overtime_type", "standard"),
            "notes": request.form.get("notes"),
        }
        with atomic_transaction("hr_create_overtime"):
            entry = OvertimeService.create_entry(data, current_user)
        LoggingCore.log_audit("create", "overtime_entries", entry.id, {"user_id": entry.user_id, "state": entry.state})
        flash(gettext("تم إنشاء سجل العمل الإضافي"), "success")
        return redirect(url_for("hr.overtime_list"))
    except (ValueError, KeyError) as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.overtime_list"))


@hr_bp.route("/overtime/<int:entry_id>/approve", methods=["POST"])
@login_required
@permission_required("hr.manage")
def approve_overtime(entry_id):
    entry = tenant_get_or_404(OvertimeEntry, entry_id)
    try:
        with atomic_transaction("hr_approve_overtime"):
            entry = OvertimeService.approve_entry(entry, current_user)
        LoggingCore.log_audit(
            "approve", "overtime_entries", entry.id, {"state": "approved", "actor_id": current_user.id}
        )
        flash(gettext("تمت الموافقة على العمل الإضافي"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.overtime_list"))


@hr_bp.route("/overtime/<int:entry_id>/reject", methods=["POST"])
@login_required
@permission_required("hr.manage")
def reject_overtime(entry_id):
    entry = tenant_get_or_404(OvertimeEntry, entry_id)
    reason = request.form.get("reason", "")
    try:
        with atomic_transaction("hr_reject_overtime"):
            entry = OvertimeService.reject_entry(entry, current_user, reason)
        LoggingCore.log_audit("reject", "overtime_entries", entry.id, {"reason": reason, "actor_id": current_user.id})
        flash(gettext("تم رفض العمل الإضافي"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.overtime_list"))


# Leave type management — the policy rows the ledger and request form read.
@hr_bp.route("/leave-types/create", methods=["POST"])
@login_required
@permission_required("hr.manage")
def create_leave_type():
    try:
        with atomic_transaction("hr_create_leave_type"):
            leave_type = HRService.create_leave_type(request.form, current_user)
        LoggingCore.log_audit("create", "leave_types", leave_type.id, {"name": leave_type.name})
        flash(gettext("تم إنشاء نوع الإجازة"), "success")
    except (ValueError, KeyError) as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.leave_ledger"))


@hr_bp.route("/leave-types/<int:leave_type_id>/toggle", methods=["POST"])
@login_required
@permission_required("hr.manage")
def toggle_leave_type(leave_type_id):
    tenant_get_or_404(LeaveType, leave_type_id)
    active = request.form.get("is_active", "1").lower() in ("1", "true", "on", "yes")
    try:
        with atomic_transaction("hr_toggle_leave_type"):
            leave_type = HRService.set_leave_type_active(leave_type_id, active, current_user)
        LoggingCore.log_audit("toggle_active", "leave_types", leave_type.id, {"is_active": active})
        flash(gettext("تم تحديث حالة نوع الإجازة"), "success")
    except ValueError as e:
        flash(safe_error(e, context=__name__), "danger")
    return redirect(url_for("hr.leave_ledger"))
