import hashlib
import logging
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from flask_babel import gettext

from extensions import db
from models import (
    Attendance,
    Department,
    HRContract,
    LeaveRequest,
    LeaveType,
)
from utils.auth_helpers import is_global_owner_user
from utils.branching import branch_scope_id_for
from utils.tenanting import get_active_tenant_id

logger = logging.getLogger(__name__)


class ImmutableRecordError(Exception):
    """Raised when attempting to modify an immutable (approved/paid) payroll or HR record."""


class HRService:
    @staticmethod
    def _tid(user):
        return get_active_tenant_id(user)

    @staticmethod
    def _require_active_tenant(user):
        """Tenant id for a write, refusing the tenant-less sentinel (id 0).

        A platform owner without a selected tenant can browse, but must not
        stamp attendance or leave requests with ``tenant_id=0``: those rows
        belong to no company and are never visible to any scoped reader.
        """
        tid = HRService._tid(user)
        if tid is None or int(tid) <= 0:
            raise ValueError(gettext("لا توجد شركة نشطة."))
        return int(tid)

    @staticmethod
    def _branch_check(user, branch_id=None):
        if is_global_owner_user(user):
            return
        scoped = branch_scope_id_for(user)
        if scoped is not None and branch_id is not None and int(branch_id) != int(scoped):
            raise ValueError(gettext("لا يمكنك التعامل مع سجل من فرع آخر."))

    @staticmethod
    def _actor_scope_check(actor, user_id=None, tenant_id=None, branch_id=None):
        """One guard for the two questions an approver must answer.

        A person may never decide their own request, and a branch-scoped actor
        may not decide a record from another branch or another tenant.
        """
        if user_id is not None and getattr(actor, "id", None) is not None and int(user_id) == int(actor.id):
            raise ValueError(gettext("لا يمكن للموظف الموافقة على طلبه أو رفضه."))
        tid = HRService._tid(actor)
        if tenant_id is not None and tid is not None and not is_global_owner_user(actor):
            if int(tenant_id) != int(tid):
                raise ValueError(gettext("السجل لا ينتمي إلى شركتك النشطة."))
        HRService._branch_check(actor, branch_id)

    @staticmethod
    def _target_user_check(actor, user_id, *, branch_id=None):
        """The subject of an HR write must live in the actor's tenant/branch."""
        from models import User

        target = db.session.get(User, int(user_id)) if user_id else None
        if not target:
            raise ValueError(gettext("الموظف غير موجود."))
        tid = HRService._tid(actor)
        if tid is not None and not is_global_owner_user(actor) and int(target.tenant_id or 0) != int(tid):
            raise ValueError(gettext("الموظف لا ينتمي إلى شركتك النشطة."))
        HRService._branch_check(actor, branch_id if branch_id is not None else target.branch_id)
        return target

    @staticmethod
    def clock_in(user, branch_id=None):
        tid = HRService._require_active_tenant(user)
        if not branch_id:
            branch_id = branch_scope_id_for(user)
        today_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        existing = Attendance.query.filter(
            Attendance.user_id == user.id,
            Attendance.check_in >= today_start,
            Attendance.check_out.is_(None),
        ).first()
        if existing:
            raise ValueError(gettext("لديك تسجيل حضور مفتوح بالفعل. قم بتسجيل الانصراف أولاً."))
        if branch_id:
            HRService._branch_check(user, branch_id)
        att = Attendance(
            tenant_id=tid,
            branch_id=int(branch_id) if branch_id else None,
            user_id=user.id,
            check_in=datetime.now(UTC),
            state="draft",
        )
        db.session.add(att)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush attendance clock-in record")
            raise
        return att

    @staticmethod
    def clock_out(user):
        today_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        att = (
            Attendance.query.filter(
                Attendance.user_id == user.id,
                Attendance.check_in >= today_start,
                Attendance.check_out.is_(None),
            )
            .order_by(Attendance.check_in.desc())
            .first()
        )
        if not att:
            raise ValueError(gettext("لا يوجد تسجيل حضور مفتوح اليوم."))
        now = datetime.now(UTC)
        check_in = att.check_in
        if check_in.tzinfo is None:
            # Legacy rows carry naive local timestamps. Interpreting them as
            # UTC invented a negative shift equal to the machine's offset.
            check_in = check_in.astimezone(UTC)
        delta = now - check_in
        if delta.total_seconds() < 0:
            raise ValueError(gettext("تاريخ الانصراف قبل تاريخ الحضور."))
        hours = Decimal(str(round(delta.total_seconds() / 3600, 2)))
        # The column stores hundredths of an hour: a very short session still
        # gets the smallest positive unit, so a validated row always carries a
        # positive duration (and an implausible >24h session is refused).
        if hours <= 0:
            hours = Decimal("0.01")
        if hours > Decimal("24"):
            raise ValueError(gettext("عدد ساعات العمل يجب أن يكون بين 0 و 24 ساعة."))
        att.check_out = now
        att.work_hours = hours
        att.state = "validated"
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush attendance clock-out record")
            raise
        return att

    @staticmethod
    def correct_attendance(attendance_id, data, actor):
        """Manager correction of an attendance row (always reason-bearing)."""
        att = db.session.get(Attendance, int(attendance_id))
        if not att:
            raise ValueError(gettext("سجل الحضور غير موجود."))
        tid = HRService._tid(actor)
        if tid is not None and not is_global_owner_user(actor) and int(att.tenant_id or 0) != int(tid):
            raise ValueError(gettext("سجل الحضور لا ينتمي إلى شركتك النشطة."))
        HRService._branch_check(actor, att.branch_id)
        reason = str(data.get("reason") or "").strip()
        if not reason:
            raise ValueError(gettext("سبب التصحيح مطلوب."))
        if data.get("work_hours"):
            hours = Decimal(str(data["work_hours"]))
            if hours <= 0 or hours > Decimal("24"):
                raise ValueError(gettext("عدد ساعات العمل يجب أن يكون بين 0 و 24 ساعة."))
            att.work_hours = hours
            att.state = "validated"
        if data.get("state") in ("draft", "validated"):
            att.state = data["state"]
        att.notes = (f"{att.notes or ''}\n" if att.notes else "") + f"[{actor.id}] {reason}"[:500]
        db.session.flush()
        return att

    @staticmethod
    def get_attendance(user, date_from=None, date_to=None):
        tid = HRService._tid(user)
        query = Attendance.query.filter(Attendance.user_id == user.id)
        if tid is not None:
            query = query.filter(Attendance.tenant_id == tid)
        if date_from:
            query = query.filter(Attendance.check_in >= datetime.fromisoformat(date_from))
        if date_to:
            query = query.filter(Attendance.check_in <= datetime.fromisoformat(date_to).replace(hour=23, minute=59))
        return query.order_by(Attendance.check_in.desc()).all()

    @staticmethod
    def report_attendance(filters, user):
        tid = HRService._tid(user)
        query = Attendance.query
        if tid is not None:
            query = query.filter(Attendance.tenant_id == tid)
        if not is_global_owner_user(user):
            scoped = branch_scope_id_for(user)
            if scoped is not None:
                query = query.filter(Attendance.branch_id == scoped)
        if filters.get("user_id"):
            query = query.filter(Attendance.user_id == int(filters["user_id"]))
        if filters.get("date_from"):
            query = query.filter(Attendance.check_in >= datetime.fromisoformat(filters["date_from"]))
        if filters.get("date_to"):
            query = query.filter(
                Attendance.check_in <= datetime.fromisoformat(filters["date_to"]).replace(hour=23, minute=59)
            )
        return query.order_by(Attendance.check_in.desc()).all()

    @staticmethod
    def request_leave(data, user):
        tid = HRService._require_active_tenant(user)
        if not data.get("leave_type_id"):
            raise ValueError(gettext("نوع الإجازة مطلوب."))
        date_from = datetime.strptime(data["date_from"], "%Y-%m-%d").date()
        date_to = datetime.strptime(data["date_to"], "%Y-%m-%d").date()
        if date_to < date_from:
            raise ValueError(gettext("تاريخ النهاية يجب أن يكون بعد تاريخ البداية."))
        duration = Decimal(str((date_to - date_from).days + 1))
        leave_type = db.session.get(LeaveType, int(data["leave_type_id"]))
        if not leave_type or int(leave_type.tenant_id or 0) != tid:
            raise ValueError(gettext("نوع الإجازة غير صالح."))
        if date_from < date.today():
            raise ValueError(gettext("لا يمكن تقديم إجازة بتاريخ سابق."))
        branch_id = int(user.branch_id) if getattr(user, "branch_id", None) else None
        HRService._branch_check(user, branch_id)
        overlapping = LeaveRequest.query.filter(
            LeaveRequest.tenant_id == tid,
            LeaveRequest.user_id == user.id,
            LeaveRequest.is_active,
            LeaveRequest.state.in_(["draft", "approved"]),
            LeaveRequest.date_from <= date_to,
            LeaveRequest.date_to >= date_from,
        ).first()
        if overlapping:
            raise ValueError(gettext("هناك طلب إجازة آخر يتداخل مع هذه الفترة."))
        manager_id = None
        if data.get("manager_id"):
            manager = HRService._target_user_check(user, int(data["manager_id"]))
            manager_id = manager.id
        balance = LeaveBalanceService.get_or_create_balance(user.id, leave_type.id, date_from.year, tenant_id=tid)
        if duration > (balance.remaining_days or Decimal("0")):
            raise ValueError(gettext("الرصيد المتبقي لا يكفي لطلب الإجازة."))
        balance.pending_days = (balance.pending_days or Decimal("0")) + duration
        balance.recalculate()
        if balance.remaining_days < 0:
            raise ValueError(gettext("الرصيد المتبقي لا يكفي لطلب الإجازة."))
        leave = LeaveRequest(
            tenant_id=tid,
            branch_id=branch_id,
            user_id=user.id,
            leave_type_id=leave_type.id,
            date_from=date_from,
            date_to=date_to,
            duration=duration,
            reason=data.get("reason"),
            state="draft",
            manager_id=manager_id,
        )
        db.session.add(leave)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush leave request")
            raise
        return leave

    @staticmethod
    def approve_leave(leave_id, manager):
        leave = db.session.get(LeaveRequest, int(leave_id))
        if not leave:
            raise ValueError(gettext("طلب الإجازة غير موجود."))
        HRService._actor_scope_check(manager, leave.user_id, leave.tenant_id, leave.branch_id)
        if leave.state != "draft":
            raise ValueError(gettext("يمكن الموافقة على الطلبات في حالة المسودة فقط."))
        duration = Decimal(str(leave.duration or 0))
        balance = LeaveBalanceService.get_or_create_balance(
            leave.user_id, leave.leave_type_id, leave.date_from.year, tenant_id=leave.tenant_id
        )
        pending = Decimal(str(balance.pending_days or 0))
        available = pending + (balance.remaining_days or Decimal("0"))
        if available < duration:
            raise ValueError(gettext("الرصيد المتبقي لا يكفي لاعتماد الإجازة."))
        # Move the reservation into consumed days; a legacy request that was
        # never reserved consumes from the remaining balance instead.
        balance.pending_days = pending - min(pending, duration)
        balance.taken_days = (balance.taken_days or Decimal("0")) + duration
        balance.recalculate()
        if balance.remaining_days < 0:
            raise ValueError(gettext("الرصيد المتبقي لا يكفي لاعتماد الإجازة."))
        leave.state = "approved"
        leave.manager_id = manager.id
        leave.updated_at = datetime.now(UTC)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush leave approval")
            raise
        return leave

    @staticmethod
    def refuse_leave(leave_id, manager, reason=None):
        leave = db.session.get(LeaveRequest, int(leave_id))
        if not leave:
            raise ValueError(gettext("طلب الإجازة غير موجود."))
        HRService._actor_scope_check(manager, leave.user_id, leave.tenant_id, leave.branch_id)
        if leave.state != "draft":
            raise ValueError(gettext("يمكن رفض الطلبات في حالة المسودة فقط."))
        balance = LeaveBalanceService.get_balance(
            leave.user_id, leave.leave_type_id, leave.date_from.year, tenant_id=leave.tenant_id
        )
        if balance:
            balance.pending_days = max(
                Decimal("0"), (balance.pending_days or Decimal("0")) - Decimal(str(leave.duration or 0))
            )
            balance.recalculate()
            if balance.remaining_days < 0:
                raise ValueError(gettext("الرصيد المتبقي لا يكفي لاعتماد الإجازة."))
        leave.state = "refused"
        leave.manager_id = manager.id
        leave.rejected_reason = reason
        leave.updated_at = datetime.now(UTC)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush leave refusal")
            raise
        return leave

    @staticmethod
    def list_leaves(filters, user):
        tid = HRService._tid(user)
        query = LeaveRequest.query.filter(LeaveRequest.is_active)
        if tid is not None:
            query = query.filter(LeaveRequest.tenant_id == tid)
        if not is_global_owner_user(user):
            scoped = branch_scope_id_for(user)
            if scoped is not None:
                query = query.filter(LeaveRequest.branch_id == scoped)
        if filters.get("state"):
            query = query.filter(LeaveRequest.state == filters["state"])
        if filters.get("user_id"):
            query = query.filter(LeaveRequest.user_id == int(filters["user_id"]))
        return query.order_by(LeaveRequest.created_at.desc()).all()

    @staticmethod
    def _check_department_name(tid, name, name_ar, exclude_id=None):
        if not str(name or "").strip():
            raise ValueError(gettext("اسم القسم مطلوب."))
        query = Department.query.filter(Department.tenant_id == int(tid), Department.is_active)
        if exclude_id is not None:
            query = query.filter(Department.id != int(exclude_id))
        for candidate in ("name", "name_ar"):
            value = str(name if candidate == "name" else name_ar or "").strip().casefold()
            if not value:
                continue
            for dept in query.all():
                if str(getattr(dept, candidate) or "").strip().casefold() == value:
                    raise ValueError(gettext("اسم القسم مستخدم بالفعل."))

    @staticmethod
    def create_department(data, user):
        tid = HRService._require_active_tenant(user)
        HRService._check_department_name(tid, data.get("name"), data.get("name_ar"))
        dept = Department(
            tenant_id=tid,
            name=data.get("name"),
            name_ar=data.get("name_ar"),
            manager_id=int(data["manager_id"]) if data.get("manager_id") else None,
            parent_id=int(data["parent_id"]) if data.get("parent_id") else None,
            color=data.get("color", "#3b82f6"),
        )
        db.session.add(dept)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush department creation")
            raise
        return dept

    @staticmethod
    def update_department(department_id, data, user):
        dept = db.session.get(Department, int(department_id))
        if not dept:
            raise ValueError(gettext("القسم غير موجود."))
        tid = HRService._require_active_tenant(user)
        if int(dept.tenant_id or 0) != tid:
            raise ValueError(gettext("القسم لا ينتمي إلى شركتك النشطة."))
        HRService._check_department_name(tid, data.get("name"), data.get("name_ar"), exclude_id=dept.id)
        dept.name = data.get("name")
        dept.name_ar = data.get("name_ar") or None
        dept.color = data.get("color", dept.color) or dept.color
        db.session.flush()
        return dept

    @staticmethod
    def set_department_active(department_id, active, user):
        dept = db.session.get(Department, int(department_id))
        if not dept:
            raise ValueError(gettext("القسم غير موجود."))
        tid = HRService._require_active_tenant(user)
        if int(dept.tenant_id or 0) != tid:
            raise ValueError(gettext("القسم لا ينتمي إلى شركتك النشطة."))
        dept.is_active = bool(active)
        db.session.flush()
        return dept

    @staticmethod
    def create_leave_type(data, user):
        tid = HRService._require_active_tenant(user)
        if not str(data.get("name") or "").strip():
            raise ValueError(gettext("اسم نوع الإجازة مطلوب."))
        from models import LeaveType as LeaveTypeModel

        days_per_year = int(data.get("days_per_year") or 0)
        carry_days = int(data.get("carry_forward_days") or 0)
        max_carry = int(data.get("max_carry_forward") or 0)
        if min(days_per_year, carry_days, max_carry) < 0:
            raise ValueError(gettext("قيم الإجازة لا يمكن أن تكون سالبة."))
        leave_type = LeaveTypeModel(
            tenant_id=tid,
            name=data.get("name"),
            name_ar=data.get("name_ar"),
            color=data.get("color", "#10b981"),
            allocation_type=data.get("allocation_type", "fixed"),
            days_per_year=days_per_year,
            carry_forward_days=carry_days,
            max_carry_forward=max_carry,
            is_active=True,
        )
        db.session.add(leave_type)
        db.session.flush()
        return leave_type

    @staticmethod
    def set_leave_type_active(leave_type_id, active, user):
        tid = HRService._require_active_tenant(user)
        lt = db.session.get(LeaveType, int(leave_type_id))
        if not lt or int(lt.tenant_id or 0) != tid:
            raise ValueError(gettext("نوع الإجازة غير صالح."))
        lt.is_active = bool(active)
        db.session.flush()
        return lt

    @staticmethod
    def list_departments(user):
        tid = HRService._tid(user)
        if not tid:
            return []
        return (
            Department.query.filter(
                Department.tenant_id == tid,
                Department.is_active,
            )
            .order_by(Department.name)
            .all()
        )

    @staticmethod
    def list_active_users(tid):
        """Active users of the tenant ordered by full name (route dropdown data)."""
        if tid is None:
            return []
        from models import User

        return User.query.filter(User.tenant_id == tid, User.is_active).order_by(User.full_name).all()

    @staticmethod
    def create_contract(data, user):
        tid = HRService._require_active_tenant(user)
        if not data.get("user_id"):
            raise ValueError(gettext("الموظف مطلوب لإنشاء العقد."))
        branch_id = data.get("branch_id")
        target = HRService._target_user_check(user, int(data["user_id"]), branch_id=branch_id)
        date_start = (
            datetime.strptime(data["date_start"], "%Y-%m-%d").date() if data.get("date_start") else date.today()
        )
        date_end = datetime.strptime(data["date_end"], "%Y-%m-%d").date() if data.get("date_end") else None
        if date_end and date_end < date_start:
            raise ValueError(gettext("تاريخ نهاية العقد يجب أن يكون بعد تاريخ بدايته."))
        wage = Decimal(str(data.get("wage") or 0))
        if wage < 0:
            raise ValueError(gettext("الأجر لا يمكن أن يكون سالباً."))
        contract = HRContract(
            tenant_id=tid,
            branch_id=int(branch_id) if branch_id else target.branch_id,
            user_id=target.id,
            department_id=(int(data["department_id"]) if data.get("department_id") else None),
            job_id=int(data["job_id"]) if data.get("job_id") else None,
            date_start=date_start,
            date_end=date_end,
            wage=wage,
            state="draft",
        )
        db.session.add(contract)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush HR contract creation")
            raise
        return contract

    CONTRACT_TRANSITIONS = {
        "draft": ("active", "void"),
        "active": ("expired", "terminated"),
    }

    @staticmethod
    def transition_contract(contract_id, new_state, user):
        """Contract lifecycle; clients cannot set ``state`` directly."""
        contract = db.session.get(HRContract, int(contract_id))
        if not contract:
            raise ValueError(gettext("العقد غير موجود."))
        tid = HRService._require_active_tenant(user)
        if int(contract.tenant_id or 0) != tid:
            raise ValueError(gettext("العقد لا ينتمي إلى شركتك النشطة."))
        HRService._branch_check(user, contract.branch_id)
        allowed = HRService.CONTRACT_TRANSITIONS.get(contract.state, ())
        if new_state not in allowed:
            raise ValueError(gettext("انتقال حالة العقد غير مسموح."))
        contract.state = new_state
        contract.updated_at = datetime.now(UTC)
        db.session.flush()
        return contract


class PayrollEngine:
    LOCKED_STATUSES = ("approved", "paid")
    _debt_registry: list[Any] = []

    @staticmethod
    def assert_mutable(transaction):
        if transaction.status in PayrollEngine.LOCKED_STATUSES:
            raise ImmutableRecordError(gettext(f"لا يمكن تعديل معاملة راتب في حالة {transaction.status}."))

    @staticmethod
    def register_employee_debt(employee_id, tenant_id, amount, month, year, reason="payroll_shortfall"):
        entry = {
            "employee_id": int(employee_id),
            "tenant_id": int(tenant_id) if tenant_id is not None else None,
            "amount": Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "month": month,
            "year": year,
            "reason": reason,
            "registered_at": datetime.now(UTC),
        }
        PayrollEngine._debt_registry.append(entry)
        logger.warning(
            "Payroll debt registered: employee=%s amount=%s period=%s/%s",
            employee_id,
            entry["amount"],
            month,
            year,
        )
        return entry

    @staticmethod
    def compute_net_salary(
        basic_salary,
        allowances=0,
        deductions=0,
        unpaid_leave_days=0,
        daily_rate=None,
        days_worked=None,
    ):
        """Pure gross→net estimator — does NOT include statutory withholdings.

        The real payroll posting path (``PayrollService.process_payroll``)
        subtracts the statutory NSSF/GOSI/GPSSA/Bituach Leumi contribution and
        the progressive income-tax withholding (see ``utils/country_tax.py``)
        and persists them on the PayrollTransaction. This helper is used for
        in-memory batch previews only, and will always overstate net pay
        unless the caller subtracts withholdings explicitly.
        """
        allow = Decimal(str(allowances or 0))
        deduct = Decimal(str(deductions or 0))
        leave_days = Decimal(str(unpaid_leave_days or 0))
        raw_basic = Decimal(str(basic_salary or 0))

        if daily_rate is not None:
            rate = Decimal(str(daily_rate))
            if days_worked is not None:
                earned = rate * Decimal(str(days_worked))
            elif 0 < raw_basic <= Decimal("31"):
                earned = rate * raw_basic
            else:
                earned = raw_basic
            leave_penalty = rate * leave_days
        else:
            earned = raw_basic
            rate = (
                (earned / Decimal("30")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if earned > 0
                else Decimal("0")
            )
            leave_penalty = rate * leave_days

        net = earned + allow - deduct - leave_penalty
        return net.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @staticmethod
    def process_with_negative_guard(
        basic_salary,
        allowances=0,
        deductions=0,
        unpaid_leave_days=0,
        daily_rate=None,
        days_worked=None,
        convert_to_debt=False,
        employee_id=None,
        tenant_id=None,
        month=None,
        year=None,
    ):
        net = PayrollEngine.compute_net_salary(
            basic_salary,
            allowances,
            deductions,
            unpaid_leave_days,
            daily_rate,
            days_worked,
        )
        if net >= Decimal("0"):
            return {"net_salary": net, "clamped": False, "debt": Decimal("0")}
        debt = abs(net)
        if employee_id is not None and (convert_to_debt or debt > 0):
            PayrollEngine.register_employee_debt(
                employee_id,
                tenant_id,
                debt,
                month,
                year,
            )
        return {"net_salary": Decimal("0"), "clamped": True, "debt": debt}

    @staticmethod
    def can_edit(transaction):
        try:
            PayrollEngine.assert_mutable(transaction)
            return True
        except ImmutableRecordError:
            return False

    @staticmethod
    def get_unpaid_leave_deduction(employee, month, year):
        from models.payroll import EmployeeLeave

        leaves = EmployeeLeave.query.filter(
            EmployeeLeave.employee_id == employee.id,
            EmployeeLeave.leave_type == "unpaid",
            EmployeeLeave.status == "approved",
        ).all()
        total_days = 0
        for leave in leaves:
            if (
                leave.start_date.year == year
                and leave.start_date.month == month
                or leave.end_date.year == year
                and leave.end_date.month == month
            ):
                total_days += leave.days_taken
        return total_days


class PayrollBatch:
    """In-memory payroll run grouping for approval and GL provisioning."""

    def __init__(
        self,
        transactions,
        status="draft",
        tenant_id=None,
        branch_id=None,
        month=None,
        year=None,
    ):
        self.transactions = list(transactions)
        self.status = status
        self.tenant_id = tenant_id
        self.branch_id = branch_id
        self.month = month
        self.year = year


class PayrollService:
    """HR payroll orchestration — locks, net-salary guards, and GL approval."""

    @staticmethod
    def assert_batch_mutable(batch):
        if batch.status in PayrollEngine.LOCKED_STATUSES:
            raise ImmutableRecordError(gettext(f"لا يمكن تعديل دفعة رواتب في حالة {batch.status}."))

    @staticmethod
    def update_allowances(transaction, new_allowances, batch=None):
        if batch is not None:
            PayrollService.assert_batch_mutable(batch)
        PayrollEngine.assert_mutable(transaction)
        transaction.allowances = Decimal(str(new_allowances))
        return transaction

    @staticmethod
    def delete_transaction(transaction, batch=None):
        if batch is not None:
            PayrollService.assert_batch_mutable(batch)
        PayrollEngine.assert_mutable(transaction)
        db.session.delete(transaction)

    @staticmethod
    def approve_batch(batch, user_id):
        PayrollService.assert_batch_mutable(batch)
        if not batch.transactions:
            raise ValueError(gettext("لا توجد معاملات راتب في الدفعة."))

        from services.gl_posting import post_or_fail
        from services.gl_service import GLService
        from utils.gl_reference_types import GLRef

        tenant_id = batch.tenant_id
        branch_id = batch.branch_id
        GLService.ensure_core_accounts(tenant_id=tenant_id)

        total_expense = Decimal("0")
        total_net = Decimal("0")
        total_deductions = Decimal("0")
        for tx in batch.transactions:
            total_expense += Decimal(str(tx.basic_amount or 0)) + Decimal(str(tx.allowances or 0))
            total_net += Decimal(str(tx.net_salary or 0))
            total_deductions += Decimal(str(tx.deductions or 0))

        expense_acct = GLService.get_account_code_for_concept(
            "PAYROLL_EXPENSE",
            branch_id=branch_id,
            tenant_id=tenant_id,
        )
        payable_acct = GLService.get_account_code_for_concept(
            "PAYROLL_PAYABLE",
            branch_id=branch_id,
            tenant_id=tenant_id,
        )

        lines = [
            {
                "account": expense_acct,
                "concept_code": "PAYROLL_EXPENSE",
                "debit": total_expense,
                "credit": Decimal("0"),
                "description": f"Payroll expense {batch.month}/{batch.year}",
            },
            {
                "account": payable_acct,
                "concept_code": "PAYROLL_PAYABLE",
                "debit": Decimal("0"),
                "credit": total_net,
                "description": f"Payroll payable {batch.month}/{batch.year}",
            },
        ]
        if total_deductions > Decimal("0"):
            lines.append(
                {
                    "account": payable_acct,
                    "concept_code": "PAYROLL_PAYABLE",
                    "debit": Decimal("0"),
                    "credit": total_deductions,
                    "description": f"Payroll deductions {batch.month}/{batch.year}",
                }
            )

        ref_id = batch.transactions[0].id
        gl_entry = post_or_fail(
            lines,
            description=f"Payroll batch approval {batch.month}/{batch.year}",
            reference_type=GLRef.PAYROLL,
            reference_id=ref_id,
            branch_id=branch_id,
            tenant_id=tenant_id,
            user_id=user_id,
        )

        batch.status = "approved"
        for tx in batch.transactions:
            tx.status = "approved"
            tx.gl_entry_id = gl_entry.id

        return gl_entry


class LeaveBalanceService:
    """Flush-only ledger service; the route owns the transaction boundary.

    Accruals and carry-forwards are written through a durable marker in the
    existing ``idempotency_keys`` table. A retried POST replay cannot add the
    same days twice, even across processes, and a rollback removes the marker
    with the balance change it protects.
    """

    @staticmethod
    def _tid(user):
        return get_active_tenant_id(user)

    @staticmethod
    def _current_actor_id():
        """Caller identity for a marker when the route passes none explicitly."""
        try:
            from flask_login import current_user

            return current_user.id if getattr(current_user, "is_authenticated", False) else None
        except Exception:
            return None

    @staticmethod
    def _marker_key(endpoint, parts):
        raw = ":".join(str(p) for p in parts)
        return raw, hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _has_marker(endpoint, key, tenant_id):
        if tenant_id is None or int(tenant_id or 0) <= 0:
            return False
        from models import IdempotencyKey

        return (
            IdempotencyKey.query.filter_by(
                tenant_id=int(tenant_id), endpoint=endpoint, key=key, status=IdempotencyKey.STATUS_COMPLETED
            ).first()
            is not None
        )

    @staticmethod
    def _write_marker(endpoint, key, digest, tenant_id, actor_id=None):
        if tenant_id is None or int(tenant_id or 0) <= 0:
            return None
        from models import IdempotencyKey

        marker = IdempotencyKey(
            tenant_id=int(tenant_id),
            endpoint=endpoint,
            key=key,
            user_id=int(actor_id) if actor_id else None,
            request_hash=digest,
            status=IdempotencyKey.STATUS_COMPLETED,
        )
        db.session.add(marker)
        db.session.flush()
        return marker

    @classmethod
    def get_or_create_balance(cls, user_id, leave_type_id, year, tenant_id=None):
        from models import LeaveBalance

        balance = LeaveBalance.query.filter_by(
            tenant_id=tenant_id,
            user_id=user_id,
            leave_type_id=leave_type_id,
            year=year,
        ).first()
        if not balance:
            from models import LeaveType

            lt = LeaveType.query.filter_by(id=leave_type_id, tenant_id=tenant_id).first()
            entitled = Decimal(str(lt.days_per_year)) if lt else Decimal("0")
            balance = LeaveBalance(
                tenant_id=tenant_id,
                user_id=user_id,
                leave_type_id=leave_type_id,
                year=year,
                entitled_days=entitled,
                carried_forward=Decimal("0"),
                taken_days=Decimal("0"),
                pending_days=Decimal("0"),
                remaining_days=entitled,
            )
            db.session.add(balance)
            db.session.flush()
        return balance

    @classmethod
    def accrue_leave(cls, user_id, leave_type_id, year, days, tenant_id=None, actor_id=None):
        amount = Decimal(str(days or 0))
        if amount < 0:
            raise ValueError(gettext("عدد أيام الإجازة لا يمكن أن يكون سالباً."))
        balance = cls.get_or_create_balance(user_id, leave_type_id, year, tenant_id)
        if amount:
            actor_id = actor_id or cls._current_actor_id()
            key, digest = cls._marker_key(
                "hr:leave-accrual", (tenant_id, user_id, leave_type_id, year, amount, actor_id or 0)
            )
            if cls._has_marker("hr:leave-accrual", key, tenant_id):
                return balance
            # Accrual is an entitlement credit, never a consumption debit.
            balance.entitled_days = (balance.entitled_days or Decimal("0")) + amount
            balance.recalculate()
            cls._write_marker("hr:leave-accrual", key, digest, tenant_id, actor_id)
        db.session.flush()
        return balance

    @classmethod
    def carry_forward_leave(cls, user_id, leave_type_id, from_year, tenant_id=None, actor_id=None):
        from models import LeaveBalance, LeaveType

        from_year = int(from_year)
        if from_year >= date.today().year:
            raise ValueError(gettext("لا يمكن تحويل رصيد سنة حالية أو قادمة."))
        to_year = from_year + 1
        endpoint = "hr:leave-carry-forward"
        actor_id = actor_id or cls._current_actor_id()
        key, digest = cls._marker_key(endpoint, (tenant_id, user_id, leave_type_id, from_year, to_year))
        if cls._has_marker(endpoint, key, tenant_id):
            return cls.get_balance(user_id, leave_type_id, to_year, tenant_id)

        old_balance = LeaveBalance.query.filter_by(
            tenant_id=tenant_id,
            user_id=user_id,
            leave_type_id=leave_type_id,
            year=from_year,
        ).first()
        if not old_balance:
            return None

        remaining = old_balance.remaining_days or Decimal("0")
        if remaining <= 0:
            return None

        lt = LeaveType.query.filter_by(id=leave_type_id, tenant_id=tenant_id).first()
        cap = Decimal("0")
        for candidate in (getattr(lt, "max_carry_forward", 0), getattr(lt, "carry_forward_days", 0)):
            if candidate and Decimal(str(candidate)) > cap:
                cap = Decimal(str(candidate))
        cf_days = min(remaining, cap) if cap > 0 else remaining

        # Additive: another year's carry-forward adds to what is already on
        # the destination balance, and the source is reduced by exactly the
        # days moved so the same entitlement cannot be carried twice.
        new_balance = cls.get_or_create_balance(user_id, leave_type_id, to_year, tenant_id)
        new_balance.carried_forward = (new_balance.carried_forward or Decimal("0")) + cf_days
        new_balance.recalculate()
        old_balance.entitled_days = max(Decimal("0"), (old_balance.entitled_days or Decimal("0")) - cf_days)
        old_balance.recalculate()
        cls._write_marker(endpoint, key, digest, tenant_id, actor_id)
        db.session.flush()
        return new_balance

    @classmethod
    def get_balance(cls, user_id, leave_type_id, year, tenant_id=None):
        from models import LeaveBalance

        return LeaveBalance.query.filter_by(
            tenant_id=tenant_id,
            user_id=user_id,
            leave_type_id=leave_type_id,
            year=year,
        ).first()

    @classmethod
    def list_balances(cls, user_id, year, tenant_id=None):
        from models import LeaveBalance

        return LeaveBalance.query.filter_by(
            tenant_id=tenant_id,
            user_id=user_id,
            year=year,
        ).all()


class OvertimeService:
    @staticmethod
    def _tid(user):
        return get_active_tenant_id(user)

    @classmethod
    def create_entry(cls, data, user):
        tid = HRService._require_active_tenant(user)
        from models import OvertimeEntry

        hours = Decimal(str(data.get("hours") or 0))
        multiplier = Decimal(str(data.get("rate_multiplier") or "1"))
        if hours <= 0:
            raise ValueError(gettext("عدد ساعات العمل الإضافي يجب أن يكون أكبر من صفر."))
        if not (Decimal("0") < multiplier <= Decimal("2")):
            raise ValueError(gettext("معامل الأجر الإضافي يجب أن يكون بين 0 و 2."))
        target = HRService._target_user_check(user, int(data["user_id"]), branch_id=data.get("branch_id"))
        entry = OvertimeEntry(
            tenant_id=tid,
            user_id=target.id,
            branch_id=int(data["branch_id"]) if data.get("branch_id") else target.branch_id,
            overtime_date=data["overtime_date"],
            hours=hours,
            rate_multiplier=multiplier,
            overtime_type=data.get("overtime_type", "standard"),
            notes=data.get("notes"),
        )
        # The client never chooses the starting state, even if it posts one.
        entry.state = "draft"
        db.session.add(entry)
        db.session.flush()
        return entry

    @classmethod
    def transition_status(cls, entry, new_state, user, reason=None):
        """The only way an overtime entry leaves the unapproved state."""
        state = getattr(entry, "state", None)
        if state not in ("draft", "pending"):
            raise ValueError(gettext("طلب إضافي ليس في انتظار المراجعة."))
        if new_state not in ("approved", "rejected"):
            raise ValueError(gettext("حالة العمل الإضافي غير صالحة."))
        HRService._actor_scope_check(user, entry.user_id, entry.tenant_id, entry.branch_id)
        entry.state = new_state
        entry.approved_by = user.id
        entry.approved_at = datetime.now(UTC)
        if new_state == "rejected":
            entry.rejected_reason = reason
        db.session.flush()
        return entry

    @classmethod
    def approve_entry(cls, entry, user):
        return cls.transition_status(entry, "approved", user)

    @classmethod
    def reject_entry(cls, entry, user, reason=""):
        return cls.transition_status(entry, "rejected", user, reason)

    @classmethod
    def list_entries(cls, user, filters=None):
        tid = cls._tid(user)
        from models import OvertimeEntry

        query = OvertimeEntry.query.filter_by(tenant_id=tid)
        if not is_global_owner_user(user):
            scoped = branch_scope_id_for(user)
            if scoped is not None:
                query = query.filter(OvertimeEntry.branch_id == scoped)
        filters = filters or {}
        if filters.get("user_id"):
            query = query.filter_by(user_id=int(filters["user_id"]))
        if filters.get("status"):
            query = query.filter_by(status=filters["status"])
        if filters.get("date_from"):
            query = query.filter(OvertimeEntry.overtime_date >= filters["date_from"])
        if filters.get("date_to"):
            query = query.filter(OvertimeEntry.overtime_date <= filters["date_to"])
        return query.order_by(OvertimeEntry.overtime_date.desc()).all()

    @classmethod
    def calculate_overtime_pay(cls, base_salary, hours, rate_multiplier, working_days_per_month=26):
        daily_rate = Decimal(str(base_salary)) / Decimal(str(working_days_per_month))
        hourly_rate = daily_rate / Decimal("8")
        return (hourly_rate * Decimal(str(hours)) * Decimal(str(rate_multiplier))).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
