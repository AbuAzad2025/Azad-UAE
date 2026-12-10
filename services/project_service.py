import logging
from datetime import UTC, date, datetime
from decimal import Decimal, DecimalException

from flask_babel import gettext
from sqlalchemy import func

from extensions import db
from models import Project, ProjectMember, Task, TaskStage, Timesheet, User
from utils.auth_helpers import is_global_owner_user
from utils.branching import branch_scope_id_for
from utils.tenanting import get_active_tenant_id, tenant_query

logger = logging.getLogger(__name__)

PROJECT_STATUSES = frozenset({"planning", "active", "done", "cancelled"})
TERMINAL_PROJECT_STATUSES = frozenset({"done", "cancelled"})
TASK_PRIORITIES = frozenset({"low", "medium", "high", "urgent"})
MEMBER_ROLES = frozenset({"member", "manager", "lead", "viewer"})
MANAGER_MEMBER_ROLES = frozenset({"manager", "lead"})
TIMESHEET_STATUSES = frozenset({"pending", "approved", "rejected"})
MAX_NAME_LEN = 200
MAX_DESCRIPTION_LEN = 2000
MAX_TIMESHEET_DESCRIPTION_LEN = 500
MAX_HOURS = Decimal("999999.99")
ZERO_HOURS = Decimal("0")


class ProjectService:
    # ─── Parsing / validation helpers ────────────────────────────────────────

    @staticmethod
    def _as_int(value, field):
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise ValueError(f"{field}: قيمة غير صالحة.")
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{field}: قيمة غير صالحة.") from None

    @staticmethod
    def _required_int(value, field):
        parsed = ProjectService._as_int(value, field)
        if parsed is None:
            raise ValueError(f"{field}: قيمة مطلوبة.")
        return parsed

    @staticmethod
    def _as_decimal(value, field, default="0"):
        raw = default if value is None or value == "" else value
        try:
            parsed = Decimal(str(raw))
        except (DecimalException, TypeError, ValueError):
            raise ValueError(f"{field}: رقم غير صالح.") from None
        if not parsed.is_finite():
            raise ValueError(f"{field}: رقم غير صالح.")
        return parsed

    @staticmethod
    def _as_date(value, field):
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        try:
            return date.fromisoformat(str(value)[:10])
        except (TypeError, ValueError):
            raise ValueError(f"{field}: تاريخ غير صالح.") from None

    @staticmethod
    def _as_datetime(value, field):
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            return value
        if isinstance(value, date):
            return datetime(value.year, value.month, value.day)
        try:
            return datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            raise ValueError(f"{field}: تاريخ غير صالح.") from None

    @staticmethod
    def _text(value, field, limit, *, required=False, required_message=None):
        text = str(value or "").strip()
        if required and not text:
            raise ValueError(required_message or f"{field}: قيمة مطلوبة.")
        if len(text) > limit:
            raise ValueError(f"{field}: طويل جدًا.")
        return text

    @staticmethod
    def _validate_tenant(record, user):
        tid = get_active_tenant_id(user)
        if tid is not None and int(record.tenant_id) != int(tid):
            raise ValueError(gettext("السجل لا ينتمي إلى شركتك النشطة."))

    @staticmethod
    def _validate_branch(record, user):
        """A branch-scoped actor may not act on a record from another branch.

        Global users are exempt; an unbranched record is not owned by any
        branch and therefore stays reachable (legacy projects/tasks).
        """
        if is_global_owner_user(user):
            return
        scoped = branch_scope_id_for(user)
        if scoped is None:
            return
        record_branch = getattr(record, "branch_id", None)
        if record_branch is None:
            return
        if int(record_branch) != int(scoped):
            raise ValueError(gettext("السجل ينتمي إلى فرع آخر."))

    @staticmethod
    def _ensure_mutable(project):
        if project.status in TERMINAL_PROJECT_STATUSES:
            raise ValueError(gettext("لا يمكن تعديل مشروع منجز أو ملغي."))

    @staticmethod
    def _audit(action, table_name, record_id, changes=None):
        """Write an audit row inside the caller's transaction (flush only)."""
        try:
            from utils.helpers import create_audit_log

            create_audit_log(action, table_name, record_id, changes or {})
        except Exception:
            # Audit must never turn a valid business operation into a failure.
            logger.debug("project audit log failed: %s %s", action, record_id, exc_info=True)

    @staticmethod
    def _resolve_tenant_user(user_id, tenant_id, field):
        """Resolve a user id strictly inside the project's tenant."""
        uid = ProjectService._required_int(user_id, field)
        candidate = tenant_query(User).filter_by(id=uid, tenant_id=int(tenant_id), is_active=True).first()
        if candidate is None:
            raise ValueError(gettext("المستخدم غير صالح لهذه الشركة."))
        return candidate

    @staticmethod
    def _load_project(project_id, user, *, include_inactive=False):
        pid = ProjectService._required_int(project_id, "project_id")
        query = tenant_query(Project, user).filter(Project.id == pid)
        if not include_inactive:
            query = query.filter(Project.is_active.is_(True))
        project = query.first()
        if project is None:
            raise ValueError(gettext("المشروع غير موجود."))
        ProjectService._validate_tenant(project, user)
        ProjectService._validate_branch(project, user)
        return project

    @staticmethod
    def _load_task(task_id, user):
        tid = ProjectService._required_int(task_id, "task_id")
        task = tenant_query(Task, user).filter(Task.id == tid, Task.is_active.is_(True)).first()
        if task is None:
            raise ValueError(gettext("المهمة غير موجودة."))
        ProjectService._validate_tenant(task, user)
        ProjectService._validate_branch(task, user)
        return task

    @staticmethod
    def _load_stage(stage_id, project_id, user):
        sid = ProjectService._required_int(stage_id, "stage_id")
        stage = tenant_query(TaskStage, user).filter(TaskStage.id == sid).first()
        if stage is None or int(stage.project_id) != int(project_id):
            raise ValueError(gettext("المرحلة غير صالحة لهذا المشروع."))
        return stage

    @staticmethod
    def _load_timesheet(timesheet_id, user):
        tsid = ProjectService._required_int(timesheet_id, "timesheet_id")
        entry = tenant_query(Timesheet, user).filter(Timesheet.id == tsid).first()
        if entry is None:
            raise ValueError(gettext("سجل الوقت غير موجود."))
        ProjectService._validate_tenant(entry, user)
        task = ProjectService._load_task(entry.task_id, user)
        project = ProjectService.get_project(task.project_id, user)
        ProjectService._ensure_mutable(project)
        return entry, task, project

    # ─── Project lifecycle ───────────────────────────────────────────────────

    @staticmethod
    def create_project(data, user):
        tid = get_active_tenant_id(user)
        if tid is None:
            raise ValueError(gettext("لا توجد شركة نشطة."))
        tid = int(tid)
        if tid == 0:
            raise ValueError(gettext("معرّف الشركة غير صالح."))
        name = ProjectService._text(
            data.get("name"), "name", MAX_NAME_LEN, required=True, required_message=gettext("اسم المشروع مطلوب.")
        )
        status = data.get("status") or "planning"
        if status not in PROJECT_STATUSES:
            raise ValueError(gettext("حالة المشروع غير صالحة."))
        color = data.get("color") or "#10b981"
        if not (isinstance(color, str) and len(color) == 7 and color.startswith("#")):
            color = "#10b981"
        scope = None if is_global_owner_user(user) else branch_scope_id_for(user)
        project = Project(
            tenant_id=tid,
            branch_id=ProjectService._as_int(scope, "branch_id"),
            name=name,
            name_ar=ProjectService._text(data.get("name_ar"), "name_ar", MAX_NAME_LEN),
            description=ProjectService._text(data.get("description"), "description", MAX_DESCRIPTION_LEN),
            customer_id=ProjectService._as_int(data.get("customer_id"), "customer_id"),
            status=status,
            date_start=ProjectService._as_datetime(data.get("date_start"), "date_start"),
            date_end=ProjectService._as_datetime(data.get("date_end"), "date_end"),
            color=color,
        )
        db.session.add(project)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush project creation")
            raise
        default_stages = [
            ("To Do", gettext("للتنفيذ"), 0, "#6b7280"),
            ("In Progress", gettext("قيد التنفيذ"), 1, "#3b82f6"),
            ("Done", gettext("منجز"), 2, "#10b981"),
        ]
        for sname, sname_ar, seq, stage_color in default_stages:
            db.session.add(
                TaskStage(
                    tenant_id=project.tenant_id,
                    project_id=project.id,
                    name=sname,
                    name_ar=sname_ar,
                    sequence=seq,
                    is_closed=(sname == "Done"),
                    color=stage_color,
                )
            )
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush project default stages")
            raise

        # The create form's "first task" fields are real, tenant-validated data.
        task_name = ProjectService._text(data.get("task_name"), "task_name", MAX_NAME_LEN)
        if task_name:
            raw_assignee = data.get("task_user_id")
            assignee = (
                ProjectService._resolve_tenant_user(raw_assignee, tid, "task_user_id")
                if raw_assignee not in (None, "")
                else None
            )
            db.session.add(
                Task(
                    tenant_id=tid,
                    branch_id=project.branch_id,
                    project_id=project.id,
                    name=task_name,
                    assigned_user_id=assignee.id if assignee else None,
                    priority="medium",
                    planned_hours=ZERO_HOURS,
                    effective_hours=ZERO_HOURS,
                )
            )
            try:
                db.session.flush()
            except Exception:
                logger.exception("Failed to flush first project task")
                raise
        ProjectService._audit("create", "projects", project.id, {"name": name, "status": status})
        return project

    @staticmethod
    def get_project(project_id, user):
        return ProjectService._load_project(project_id, user)

    @staticmethod
    def update_project(project_id, data, user):
        project = ProjectService.get_project(project_id, user)
        ProjectService._ensure_mutable(project)
        if "name" in data or "name_ar" in data:
            if "name" in data:
                project.name = ProjectService._text(data["name"], "name", MAX_NAME_LEN, required=True)
            if "name_ar" in data:
                project.name_ar = ProjectService._text(data["name_ar"], "name_ar", MAX_NAME_LEN)
        if "description" in data:
            project.description = ProjectService._text(data["description"], "description", MAX_DESCRIPTION_LEN)
        if "status" in data:
            status = data["status"] or "planning"
            if status not in PROJECT_STATUSES:
                raise ValueError(gettext("حالة المشروع غير صالحة."))
            project.status = status
        if "color" in data:
            color = data["color"]
            if not (isinstance(color, str) and len(color) == 7 and color.startswith("#")):
                raise ValueError(gettext("اللون غير صالح."))
            project.color = color
        if "date_start" in data:
            project.date_start = ProjectService._as_datetime(data["date_start"], "date_start")
        if "date_end" in data:
            project.date_end = ProjectService._as_datetime(data["date_end"], "date_end")
        if "customer_id" in data:
            project.customer_id = ProjectService._as_int(data["customer_id"], "customer_id")
        project.updated_at = datetime.now(UTC)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush project update")
            raise
        ProjectService._audit("update", "projects", project.id, {"status": project.status})
        return project

    @staticmethod
    def archive_project(project_id, user):
        project = ProjectService._load_project(project_id, user, include_inactive=True)
        project.is_active = False
        project.updated_at = datetime.now(UTC)
        db.session.flush()
        ProjectService._audit("archive", "projects", project.id, {})
        return project

    @staticmethod
    def restore_project(project_id, user):
        project = ProjectService._load_project(project_id, user, include_inactive=True)
        project.is_active = True
        project.updated_at = datetime.now(UTC)
        db.session.flush()
        ProjectService._audit("restore", "projects", project.id, {})
        return project

    @staticmethod
    def list_projects(user, archived: bool = False):
        tid = get_active_tenant_id(user)
        # Archived projects are hidden by default, but they must stay reachable:
        # restore used to be impossible from the UI because both the list and
        # the detail page filtered is_active, leaving the restore route
        # unreachable for the rows it exists for.
        query = tenant_query(Project, user).filter(Project.is_active.is_(not archived))
        if tid is not None:
            query = query.filter(Project.tenant_id == int(tid))
        if not is_global_owner_user(user):
            scoped = branch_scope_id_for(user)
            if scoped is not None:
                query = query.filter(Project.branch_id == scoped)
        return query.order_by(Project.created_at.desc()).all()

    # ─── Tasks ───────────────────────────────────────────────────────────────

    @staticmethod
    def create_task(project_id, data, user):
        project = ProjectService.get_project(project_id, user)
        ProjectService._ensure_mutable(project)
        name = ProjectService._text(
            data.get("name"), "name", MAX_NAME_LEN, required=True, required_message=gettext("اسم المهمة مطلوب.")
        )
        stage = ProjectService._load_stage(data.get("stage_id"), project.id, user) if data.get("stage_id") else None
        parent_id = ProjectService._as_int(data.get("parent_id"), "parent_id")
        if parent_id is not None:
            parent = tenant_query(Task, user).filter(Task.id == parent_id).first()
            if parent is None or int(parent.project_id) != int(project.id):
                raise ValueError(gettext("المهمة الأم غير صالحة لهذا المشروع."))
        raw_assignee = data.get("assigned_user_id")
        assignee = (
            ProjectService._resolve_tenant_user(raw_assignee, project.tenant_id, "assigned_user_id")
            if raw_assignee not in (None, "")
            else None
        )
        priority = data.get("priority") or "medium"
        if priority not in TASK_PRIORITIES:
            raise ValueError(gettext("الأولوية غير صالحة."))
        planned_hours = ProjectService._as_decimal(data.get("planned_hours"), "planned_hours")
        if planned_hours < ZERO_HOURS or planned_hours > MAX_HOURS:
            raise ValueError(gettext("الساعات المخططة غير صالحة."))
        scope = None if is_global_owner_user(user) else branch_scope_id_for(user)
        task = Task(
            tenant_id=project.tenant_id,
            branch_id=ProjectService._as_int(scope, "branch_id") or project.branch_id,
            project_id=project.id,
            stage_id=stage.id if stage else None,
            parent_id=parent_id,
            name=name,
            description=ProjectService._text(data.get("description"), "description", MAX_DESCRIPTION_LEN),
            assigned_user_id=assignee.id if assignee else None,
            priority=priority,
            date_deadline=ProjectService._as_datetime(data.get("date_deadline"), "date_deadline"),
            planned_hours=planned_hours,
            effective_hours=ZERO_HOURS,
        )
        db.session.add(task)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush task creation")
            raise
        ProjectService._audit("create", "tasks", task.id, {"name": name, "project_id": project.id})
        return task

    @staticmethod
    def move_task(task_id, stage_id, user):
        task = ProjectService._load_task(task_id, user)
        project = ProjectService.get_project(task.project_id, user)
        ProjectService._ensure_mutable(project)
        stage = ProjectService._load_stage(stage_id, task.project_id, user)
        current_stage = (
            tenant_query(TaskStage, user).filter(TaskStage.id == task.stage_id).first()
            if task.stage_id is not None
            else None
        )
        if current_stage is not None and current_stage.is_closed:
            raise ValueError(gettext("لا يمكن نقل مهمة من مرحلة مغلقة."))
        task.stage_id = stage.id
        task.updated_at = datetime.now(UTC)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush task stage change")
            raise
        ProjectService._audit("update", "tasks", task.id, {"stage_id": stage.id})
        return task

    @staticmethod
    def _recompute_effective_hours(task_id):
        """Sum approved rows under a row lock so concurrent logs cannot lose updates."""
        task = db.session.query(Task).filter(Task.id == task_id).with_for_update(of=Task).first()
        if task is None:
            raise ValueError(gettext("المهمة غير موجودة."))
        total = (
            db.session.query(func.coalesce(func.sum(Timesheet.hours), 0))
            .filter(
                Timesheet.task_id == task_id,
                (Timesheet.status == "approved") | (Timesheet.status.is_(None)),
            )
            .scalar()
        )
        task.effective_hours = ProjectService._as_decimal(total, "effective_hours").quantize(Decimal("0.01"))
        db.session.flush()

    # ─── Timesheets ──────────────────────────────────────────────────────────

    @staticmethod
    def log_timesheet(task_id, data, user):
        task = ProjectService._load_task(task_id, user)
        project = ProjectService.get_project(task.project_id, user)
        ProjectService._ensure_mutable(project)
        hours = ProjectService._as_decimal(data.get("hours"), "hours")
        if hours <= ZERO_HOURS:
            raise ValueError(gettext("عدد الساعات يجب أن يكون أكبر من صفر."))
        if hours > MAX_HOURS:
            raise ValueError(gettext("عدد الساعات غير صالح."))
        ts = Timesheet(
            tenant_id=project.tenant_id,
            branch_id=task.branch_id,
            task_id=task.id,
            user_id=user.id,
            date=ProjectService._as_date(data.get("date"), "date") or date.today(),
            hours=hours,
            description=ProjectService._text(data.get("description"), "description", MAX_TIMESHEET_DESCRIPTION_LEN),
            status="pending",
            approved_by=None,
            approved_at=None,
        )
        db.session.add(ts)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush timesheet entry")
            raise
        ProjectService._audit("create", "timesheets", ts.id, {"task_id": task.id, "hours": str(hours)})
        return ts

    @staticmethod
    def approve_timesheet(timesheet_id, user):
        entry, task, _project = ProjectService._load_timesheet(timesheet_id, user)
        if entry.status == "approved":
            return entry
        if entry.status not in TIMESHEET_STATUSES and entry.status is not None:
            raise ValueError(gettext("حالة سجل الوقت غير صالحة."))
        entry.status = "approved"
        entry.approved_by = user.id
        entry.approved_at = datetime.now(UTC)
        db.session.flush()
        ProjectService._recompute_effective_hours(task.id)
        ProjectService._audit("approve", "timesheets", entry.id, {"task_id": task.id})
        return entry

    @staticmethod
    def reject_timesheet(timesheet_id, user):
        entry, task, _project = ProjectService._load_timesheet(timesheet_id, user)
        if entry.status not in TIMESHEET_STATUSES and entry.status is not None:
            raise ValueError(gettext("حالة سجل الوقت غير صالحة."))
        entry.status = "rejected"
        entry.approved_by = user.id
        entry.approved_at = None
        db.session.flush()
        ProjectService._recompute_effective_hours(task.id)
        ProjectService._audit("reject", "timesheets", entry.id, {"task_id": task.id})
        return entry

    @staticmethod
    def correct_timesheet(timesheet_id, data, user):
        entry, task, _project = ProjectService._load_timesheet(timesheet_id, user)
        if entry.status == "approved":
            raise ValueError(gettext("يجب رفض السجل المعتمد قبل تصحيحه."))
        hours = ProjectService._as_decimal(data.get("hours", entry.hours), "hours")
        if hours <= ZERO_HOURS or hours > MAX_HOURS:
            raise ValueError(gettext("عدد الساعات غير صالح."))
        entry.hours = hours
        entry.date = ProjectService._as_date(data.get("date", entry.date), "date") or entry.date
        if "description" in data:
            entry.description = ProjectService._text(
                data.get("description"), "description", MAX_TIMESHEET_DESCRIPTION_LEN
            )
        entry.status = "pending"
        entry.approved_by = None
        entry.approved_at = None
        db.session.flush()
        ProjectService._recompute_effective_hours(task.id)
        ProjectService._audit("update", "timesheets", entry.id, {"task_id": task.id, "hours": str(hours)})
        return entry

    @staticmethod
    def timesheets_for_project(project_id, user=None):
        from models import Timesheet

        return (
            tenant_query(Timesheet, user)
            .join(Task, Task.id == Timesheet.task_id)
            .filter(Task.project_id == project_id)
            .order_by(Timesheet.date.desc(), Timesheet.id.desc())
            .all()
        )

    # ─── Members ─────────────────────────────────────────────────────────────

    @staticmethod
    def add_member(project_id, user_id, role, user):
        project = ProjectService.get_project(project_id, user)
        ProjectService._ensure_mutable(project)
        member_user = ProjectService._resolve_tenant_user(user_id, project.tenant_id, "user_id")
        role = (role or "member").strip().lower()
        if role not in MEMBER_ROLES:
            raise ValueError(gettext("الدور غير صالح."))
        existing = tenant_query(ProjectMember).filter_by(project_id=project.id, user_id=member_user.id).first()
        if existing:
            raise ValueError(gettext("المستخدم مضاف بالفعل للمشروع."))
        member = ProjectMember(
            tenant_id=project.tenant_id,
            project_id=project.id,
            user_id=member_user.id,
            role=role,
        )
        db.session.add(member)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush project member addition")
            raise
        ProjectService._audit("create", "project_members", member.id, {"user_id": member_user.id, "role": role})
        return member

    @staticmethod
    def _load_member(project_id, member_id, user):
        project = ProjectService.get_project(project_id, user)
        ProjectService._ensure_mutable(project)
        mid = ProjectService._required_int(member_id, "member_id")
        member = tenant_query(ProjectMember).filter_by(id=mid, project_id=project.id).first()
        if member is None:
            raise ValueError(gettext("العضو غير موجود في هذا المشروع."))
        return project, member

    @staticmethod
    def remove_member(project_id, member_id, user):
        project, member = ProjectService._load_member(project_id, member_id, user)
        if member.role in MANAGER_MEMBER_ROLES:
            managers = (
                tenant_query(ProjectMember)
                .filter(
                    ProjectMember.project_id == project.id,
                    ProjectMember.role.in_(MANAGER_MEMBER_ROLES),
                )
                .count()
            )
            if managers <= 1:
                raise ValueError(gettext("لا يمكن إزالة آخر مدير في المشروع."))
        db.session.delete(member)
        db.session.flush()
        ProjectService._audit("delete", "project_members", member.id, {"project_id": project.id})
        return project

    @staticmethod
    def change_member_role(project_id, member_id, role, user):
        project, member = ProjectService._load_member(project_id, member_id, user)
        role = str(role or "").strip().lower()
        if role not in MEMBER_ROLES:
            raise ValueError(gettext("الدور غير صالح."))
        if member.role in MANAGER_MEMBER_ROLES and role not in MANAGER_MEMBER_ROLES:
            managers = (
                tenant_query(ProjectMember)
                .filter(
                    ProjectMember.project_id == project.id,
                    ProjectMember.role.in_(MANAGER_MEMBER_ROLES),
                )
                .count()
            )
            if managers <= 1:
                raise ValueError(gettext("لا يمكن تغيير دور آخر مدير في المشروع."))
        member.role = role
        db.session.flush()
        ProjectService._audit("update", "project_members", member.id, {"role": role})
        return project

    # ─── Detail queries (relocated from routes/projects.py) ──────────────────

    @staticmethod
    def stages_for_project(project_id, user=None):
        return tenant_query(TaskStage, user).filter_by(project_id=project_id).order_by(TaskStage.sequence).all()

    @staticmethod
    def tasks_for_project(project_id, user=None):
        return tenant_query(Task, user).filter_by(project_id=project_id, is_active=True).order_by(Task.sort_order).all()

    @staticmethod
    def members_for_project(project_id, user=None):
        return tenant_query(ProjectMember, user).filter_by(project_id=project_id).all()

    @staticmethod
    def active_users_for_tenant(tenant_id):
        """Active users of the active tenant ordered by full name (empty without tenant)."""
        if not tenant_id:
            return []
        return (
            tenant_query(User)
            .filter(User.tenant_id == int(tenant_id), User.is_active.is_(True))
            .order_by(User.full_name)
            .all()
        )

    @staticmethod
    def get_gantt_data(project_id, user):
        project = ProjectService.get_project(project_id, user)
        stages = (
            tenant_query(TaskStage, user).filter(TaskStage.project_id == project.id).order_by(TaskStage.sequence).all()
        )
        tasks = (
            tenant_query(Task, user)
            .filter(Task.project_id == project.id, Task.is_active.is_(True))
            .order_by(Task.sort_order)
            .all()
        )
        planned = sum((ProjectService._as_decimal(t.planned_hours, "planned_hours") for t in tasks), ZERO_HOURS)
        effective = sum((ProjectService._as_decimal(t.effective_hours, "effective_hours") for t in tasks), ZERO_HOURS)
        return {
            "project": project.to_dict(),
            "stages": [{"id": s.id, "name": s.name} for s in stages],
            "tasks": [
                {
                    "id": t.id,
                    "name": t.name,
                    "stage_id": t.stage_id,
                    "assigned_user_id": t.assigned_user_id,
                    "date_deadline": (t.date_deadline.isoformat() if t.date_deadline else None),
                    "planned_hours": float(t.planned_hours or 0),
                    "effective_hours": float(t.effective_hours or 0),
                    "priority": t.priority,
                }
                for t in tasks
            ],
            # No money columns exist on the project/task tables; effort is the
            # only budget signal available without a schema change.
            "summary": {
                "planned_hours": float(planned),
                "approved_hours": float(effective),
                "variance_hours": float(effective - planned),
            },
        }
