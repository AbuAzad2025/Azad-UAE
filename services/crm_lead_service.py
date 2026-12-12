from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask_babel import gettext

from extensions import db
from models import CRMActivity, CRMLead, CRMStage, CRMTeam, Customer, User
from utils.auth_helpers import is_global_owner_user
from utils.branching import branch_scope_id_for, is_global_user
from utils.tenanting import get_active_tenant_id

# Only these activity kinds can be written from a user form. ``system`` is
# reserved for audit rows written by the service itself.
ACTIVITY_TYPES = frozenset({"call", "email", "meeting", "task", "note", "system"})
AUDIT_SUMMARY_LIMIT = 500


class CRMLeadService:
    @staticmethod
    def _safe_int(value, default=None, minimum=1, maximum=1000000):
        """Coerce an untrusted filter value to a bounded integer."""
        if value in (None, ""):
            return default
        try:
            result = int(value)
        except (TypeError, ValueError):
            return default
        return min(max(result, minimum), maximum)

    @staticmethod
    def _default_stage(tid):
        """Lowest-sequence active stage of the tenant, or None if unconfigured."""
        if tid is None:
            return None
        return (
            CRMStage.query.filter(CRMStage.is_active, CRMStage.tenant_id == tid)
            .order_by(CRMStage.sequence, CRMStage.id)
            .first()
        )

    @staticmethod
    def _validate_stage(stage_id, tid, *, required=False):
        """Resolve a stage id, enforcing tenant ownership and the active flag."""
        if stage_id in (None, ""):
            if required:
                raise ValueError(gettext("المرحلة غير صالحة."))
            return CRMLeadService._default_stage(tid)
        try:
            stage_id = int(stage_id)
        except (TypeError, ValueError):
            raise ValueError(gettext("المرحلة غير صالحة.")) from None
        stage = db.session.get(CRMStage, stage_id)
        if not stage:
            raise ValueError(gettext("المرحلة غير صالحة."))
        if tid is not None and int(stage.tenant_id or 0) != int(tid):
            raise ValueError(gettext("المرحلة لا تنتمي إلى شركتك."))
        if not stage.is_active:
            raise ValueError(gettext("المرحلة غير نشطة."))
        return stage

    @staticmethod
    def _apply_stage_status(lead, stage):
        """Status and closing date are derived from the stage, always."""
        if stage.is_won:
            lead.status = "won"
            lead.closed_at = datetime.now(UTC)
        elif stage.is_lost:
            lead.status = "lost"
            lead.closed_at = datetime.now(UTC)
        else:
            lead.status = "open"
            # Reopening a won/lost lead clears the old closure timestamp.
            lead.closed_at = None

    @staticmethod
    def _record_audit(lead, user, summary):
        """System audit row; the caller's atomic_transaction owns the commit."""
        activity = CRMActivity(
            tenant_id=int(lead.tenant_id or 0),
            lead_id=lead.id,
            user_id=getattr(user, "id", None),
            activity_type="system",
            summary=(summary or "")[:AUDIT_SUMMARY_LIMIT],
        )
        db.session.add(activity)
        return activity

    @staticmethod
    def tenant_stages(tid):
        """Active CRM stages ordered by sequence, optionally scoped to the tenant."""
        from models import CRMStage

        q = CRMStage.query.filter(CRMStage.is_active)
        if tid is not None:
            q = q.filter(CRMStage.tenant_id == tid)
        return q.order_by(CRMStage.sequence).all()

    @staticmethod
    def tenant_teams(tid):
        """Active CRM teams, optionally scoped to the tenant."""
        from models import CRMTeam

        q = CRMTeam.query.filter(CRMTeam.is_active)
        if tid is not None:
            q = q.filter(CRMTeam.tenant_id == tid)
        return q.all()

    @staticmethod
    def teams_for_tenant(tid):
        """All CRM teams of the tenant regardless of active flag; empty when no tenant."""
        from models import CRMTeam

        return CRMTeam.query.filter_by(tenant_id=tid).all() if tid else []

    @staticmethod
    def tenant_users_ordered(tid):
        """Active users of the tenant ordered by full name (unconditional query)."""
        from models import User

        return User.query.filter(User.tenant_id == tid, User.is_active).order_by(User.full_name).all()

    @staticmethod
    def tenant_users(tid):
        """Active users of the tenant in default order; empty when no tenant."""
        from models import User

        return User.query.filter(User.tenant_id == tid, User.is_active).all() if tid else []

    @staticmethod
    def tenant_customers(tid):
        """Active customers ordered by name, optionally scoped to the tenant."""
        from models import Customer

        q = Customer.query.filter(Customer.is_active)
        if tid is not None:
            q = q.filter(Customer.tenant_id == tid)
        return q.order_by(Customer.name).all()

    @staticmethod
    def _validate_tenant(lead, user):
        tid = get_active_tenant_id(user)
        if tid is not None and int(lead.tenant_id) != int(tid):
            raise ValueError(gettext("العميل المتوقع لا ينتمي إلى شركتك النشطة."))

    @staticmethod
    def _validate_tenant_ref(model, value, tid, user):
        """Validate a lead FK (customer/team/assigned user) before writing it.

        A form value is an untrusted id: it must resolve to a live row of the
        same tenant. A global owner creating a lead from a branch may carry no
        active tenant, in which case the referenced row's own tenant is used.
        """
        if value in (None, "", 0, "0"):
            return None
        try:
            ref_id = int(value)
        except (TypeError, ValueError):
            raise ValueError(gettext(f"المرجع {model.__name__} غير صالح.")) from None
        row = db.session.get(model, ref_id)
        if not row:
            raise ValueError(gettext(f"المرجع {model.__name__} غير صالح."))
        if not getattr(row, "is_active", True):
            raise ValueError(gettext(f"المرجع {model.__name__} غير نشط."))
        row_tenant = getattr(row, "tenant_id", None)
        if tid is not None and row_tenant is not None and int(row_tenant) != int(tid):
            raise ValueError(gettext(f"المرجع {model.__name__} لا ينتمي إلى شركتك."))
        if tid is None and row_tenant is None and not is_global_owner_user(user):
            raise ValueError(gettext(f"المرجع {model.__name__} لا ينتمي إلى شركتك."))
        return ref_id

    @staticmethod
    def _branch_scope_check(user, branch_id=None):
        if is_global_user(user):
            return
        scoped = branch_scope_id_for(user)
        if scoped is not None and branch_id is not None and int(branch_id) != int(scoped):
            raise ValueError(gettext("لا يمكنك التعامل مع عميل متوقع من فرع آخر."))

    @staticmethod
    def create_lead(data, user):
        tid = get_active_tenant_id(user)
        if not tid and not is_global_owner_user(user):
            raise ValueError(gettext("لا توجد شركة نشطة."))
        from models.branch import Branch

        branch_id = data.get("branch_id")
        CRMLeadService._branch_scope_check(user, branch_id)
        if branch_id:
            branch = db.session.get(Branch, int(branch_id))
            if branch:
                if tid is None:
                    tid = int(branch.tenant_id)
                elif int(branch.tenant_id) != int(tid):
                    raise ValueError(gettext("الفرع لا ينتمي إلى شركتك."))
        # A lead with tenant_id=0 is an orphan no branch or owner can ever
        # see. Derive the tenant from the branch when the owner has none,
        # otherwise refuse the write instead of inventing a tenant.
        if not tid:
            raise ValueError(gettext("لا توجد شركة نشطة."))
        stage = CRMLeadService._validate_stage(data.get("stage_id"), tid)
        customer_id = CRMLeadService._validate_tenant_ref(Customer, data.get("customer_id"), tid, user)
        team_id = CRMLeadService._validate_tenant_ref(CRMTeam, data.get("team_id"), tid, user)
        assigned_user_id = CRMLeadService._validate_tenant_ref(User, data.get("assigned_user_id"), tid, user)
        lead = CRMLead(
            tenant_id=int(tid),
            branch_id=int(branch_id) if branch_id else None,
            name=data.get("name"),
            email=data.get("email"),
            phone=data.get("phone"),
            company=data.get("company"),
            customer_id=customer_id,
            stage_id=stage.id if stage else None,
            team_id=team_id,
            assigned_user_id=assigned_user_id,
            expected_revenue=Decimal(str(data.get("expected_revenue") or 0)),
            priority=data.get("priority", "medium"),
            source=data.get("source"),
            description=data.get("description"),
            status="open",
        )
        db.session.add(lead)
        try:
            db.session.flush()
        except Exception:
            raise
        return lead

    @staticmethod
    def update_lead(lead_id, data, user):
        lead = db.session.get(CRMLead, int(lead_id))
        if not lead:
            raise ValueError(gettext("العميل المتوقع غير موجود."))
        CRMLeadService._validate_tenant(lead, user)
        CRMLeadService._branch_scope_check(user, lead.branch_id)
        tid = int(lead.tenant_id or 0)
        old_assigned = lead.assigned_user_id
        old_stage = lead.stage_id
        old_status = lead.status
        for field in ("name", "email", "phone", "company", "description", "source"):
            if field in data:
                setattr(lead, field, data[field])
        if "expected_revenue" in data:
            lead.expected_revenue = Decimal(str(data.get("expected_revenue") or 0))
        if "priority" in data:
            lead.priority = data["priority"]
        if "customer_id" in data:
            lead.customer_id = CRMLeadService._validate_tenant_ref(Customer, data["customer_id"], tid, user)
        if "team_id" in data:
            lead.team_id = CRMLeadService._validate_tenant_ref(CRMTeam, data["team_id"], tid, user)
        if "assigned_user_id" in data:
            lead.assigned_user_id = CRMLeadService._validate_tenant_ref(User, data["assigned_user_id"], tid, user)
        if data.get("stage_id"):
            stage = CRMLeadService._validate_stage(data["stage_id"], tid)
            lead.stage_id = stage.id
            CRMLeadService._apply_stage_status(lead, stage)
        lead.updated_at = datetime.now(UTC)
        if lead.assigned_user_id != old_assigned:
            CRMLeadService._record_audit(lead, user, "تم تغيير المسؤول عن العميل المتوقع.")
        if lead.stage_id != old_stage or lead.status != old_status:
            CRMLeadService._record_audit(
                lead, user, f"تم تغيير مرحلة العميل المتوقع إلى {lead.stage_id} ({lead.status})."
            )
        try:
            db.session.flush()
        except Exception:
            raise
        return lead

    @staticmethod
    def move_stage(lead_id, stage_id, user):
        lead = db.session.get(CRMLead, int(lead_id))
        if not lead:
            raise ValueError(gettext("العميل المتوقع غير موجود."))
        CRMLeadService._validate_tenant(lead, user)
        CRMLeadService._branch_scope_check(user, lead.branch_id)
        stage = CRMLeadService._validate_stage(stage_id, int(lead.tenant_id or 0), required=True)
        previous_stage = lead.stage_id
        lead.stage_id = stage.id
        CRMLeadService._apply_stage_status(lead, stage)
        lead.updated_at = datetime.now(UTC)
        if previous_stage != lead.stage_id:
            CRMLeadService._record_audit(lead, user, f"تم نقل العميل المتوقع إلى المرحلة {stage.id} ({lead.status}).")
        try:
            db.session.flush()
        except Exception:
            raise
        return lead

    @staticmethod
    def get_lead(lead_id, user):
        lead = db.session.get(CRMLead, int(lead_id))
        if not lead:
            raise ValueError(gettext("العميل المتوقع غير موجود."))
        CRMLeadService._validate_tenant(lead, user)
        CRMLeadService._branch_scope_check(user, lead.branch_id)
        return lead

    @staticmethod
    def soft_delete_lead(lead_id, user):
        """Hide a lead and leave an audit row in the caller's transaction."""
        lead = CRMLeadService.get_lead(lead_id, user)
        if lead.is_active:
            lead.is_active = False
            lead.updated_at = datetime.now(UTC)
            CRMLeadService._record_audit(lead, user, "تم حذف العميل المتوقع (إخفاء).")
            db.session.flush()
        return lead

    @staticmethod
    def restore_lead(lead_id, user):
        """Undo a soft delete; never restores a lead from another tenant."""
        lead = CRMLeadService.get_lead(lead_id, user)
        if not lead.is_active:
            lead.is_active = True
            lead.updated_at = datetime.now(UTC)
            CRMLeadService._record_audit(lead, user, "تمت استعادة العميل المتوقع.")
            db.session.flush()
        return lead

    @staticmethod
    def search_leads(filters, user, *, per_page=None):
        tid = get_active_tenant_id(user)
        query = CRMLead.query.filter(CRMLead.is_active)
        if tid is not None:
            query = query.filter(CRMLead.tenant_id == tid)
        if not is_global_user(user):
            scoped = branch_scope_id_for(user)
            if scoped is not None:
                query = query.filter(CRMLead.branch_id == scoped)
        stage_id = CRMLeadService._safe_int(filters.get("stage_id"))
        if stage_id:
            query = query.filter(CRMLead.stage_id == stage_id)
        if filters.get("status"):
            query = query.filter(CRMLead.status == filters["status"])
        assigned_id = CRMLeadService._safe_int(filters.get("assigned_user_id"))
        if assigned_id:
            query = query.filter(CRMLead.assigned_user_id == assigned_id)
        if filters.get("search"):
            q = f"%{str(filters['search'])[:100]}%"
            query = query.filter(
                db.or_(
                    CRMLead.name.ilike(q),
                    CRMLead.email.ilike(q),
                    CRMLead.phone.ilike(q),
                )
            )
        limit = CRMLeadService._safe_int(per_page or filters.get("per_page"), default=200, minimum=1, maximum=200)
        return query.order_by(CRMLead.created_at.desc()).limit(limit).all()

    @staticmethod
    def get_pipeline_stats(user):
        tid = get_active_tenant_id(user)
        stages = (
            CRMStage.query.filter(
                CRMStage.is_active,
                CRMStage.tenant_id == tid,
            )
            .order_by(CRMStage.sequence)
            .all()
            if tid
            else []
        )
        stats = []
        branch_ids = []
        if not is_global_user(user):
            scoped = branch_scope_id_for(user)
            if scoped is not None:
                branch_ids.append(scoped)
        # Counts and pipeline revenue for every stage in ONE grouped query
        # (the previous shape ran count+sum per stage).
        lead_stats_q = db.session.query(
            CRMLead.stage_id,
            db.func.count(CRMLead.id),
            db.func.sum(CRMLead.expected_revenue),
        ).filter(CRMLead.is_active)
        if tid is not None:
            lead_stats_q = lead_stats_q.filter(CRMLead.tenant_id == tid)
        if branch_ids:
            lead_stats_q = lead_stats_q.filter(CRMLead.branch_id.in_(branch_ids))
        stats_by_stage = {
            stage_id: (total, revenue or 0)
            for stage_id, total, revenue in lead_stats_q.group_by(CRMLead.stage_id).all()
        }
        for stage in stages:
            total, revenue = stats_by_stage.get(stage.id, (0, 0))
            stats.append(
                {
                    "stage": stage.to_dict(),
                    "count": total,
                    "revenue": float(revenue),
                }
            )
        return stats

    @staticmethod
    def convert_to_customer(lead_id, user):
        lead = db.session.get(CRMLead, int(lead_id))
        if not lead:
            raise ValueError(gettext("العميل المتوقع غير موجود."))
        CRMLeadService._validate_tenant(lead, user)
        CRMLeadService._branch_scope_check(user, lead.branch_id)
        if lead.customer_id:
            existing = db.session.get(Customer, int(lead.customer_id))
            if existing:
                return existing
        tenant_id = int(lead.tenant_id)
        dup_filters = [Customer.tenant_id == tenant_id]
        if lead.email:
            dup_filters.append(Customer.email == lead.email)
        if lead.phone:
            dup_filters.append(Customer.phone == lead.phone)
        if len(dup_filters) > 1:
            existing = Customer.query.filter(db.or_(*dup_filters)).first()
            if existing:
                raise ValueError(gettext("يوجد عميل مسجل بالفعل بنفس البريد الإلكتروني أو رقم الهاتف."))
        customer = Customer(
            tenant_id=tenant_id,
            name=lead.name,
            email=lead.email,
            phone=lead.phone,
        )
        db.session.add(customer)
        db.session.flush()
        lead.customer_id = customer.id
        lead.status = "won"
        lead.closed_at = datetime.now(UTC)
        lead.updated_at = datetime.now(UTC)
        activity = CRMActivity(
            tenant_id=tenant_id,
            lead_id=lead.id,
            user_id=user.id,
            activity_type="system",
            summary=f"Lead converted to customer #{customer.id}",
        )
        db.session.add(activity)
        try:
            db.session.flush()
        except Exception:
            raise
        return customer

    @staticmethod
    def compute_conversion_kpi(user, period_start=None, period_end=None):
        tid = get_active_tenant_id(user)
        won = CRMLead.query.filter(
            CRMLead.assigned_user_id == user.id,
            CRMLead.status == "won",
            CRMLead.is_active,
        )
        total_q = CRMLead.query.filter(
            CRMLead.assigned_user_id == user.id,
            CRMLead.is_active,
        )
        if tid is not None:
            won = won.filter(CRMLead.tenant_id == tid)
            total_q = total_q.filter(CRMLead.tenant_id == tid)
        if period_start:
            won = won.filter(CRMLead.closed_at >= period_start)
            total_q = total_q.filter(CRMLead.created_at >= period_start)
        if period_end:
            won = won.filter(CRMLead.closed_at <= period_end)
            total_q = total_q.filter(CRMLead.created_at <= period_end)
        total_converted = won.count()
        total_leads = total_q.count()
        rate = Decimal("0")
        if total_leads > 0:
            rate = (Decimal(str(total_converted)) / Decimal(str(total_leads)) * Decimal("100")).quantize(
                Decimal("0.1"), rounding=ROUND_HALF_UP
            )
        return {
            "total_converted": total_converted,
            "total_leads": total_leads,
            "conversion_rate": float(rate),
        }

    @staticmethod
    def compute_goal_achievement_rating(user, target_conversions, period_start=None, period_end=None):
        kpi = CRMLeadService.compute_conversion_kpi(user, period_start, period_end)
        target = int(target_conversions or 0)
        achieved = kpi["total_converted"]
        if target == 0:
            rating = Decimal("100") if achieved == 0 else Decimal("0")
        else:
            rating = (Decimal(str(achieved)) / Decimal(str(target)) * Decimal("100")).quantize(
                Decimal("0.1"), rounding=ROUND_HALF_UP
            )
        return {
            "target": target,
            "achieved": achieved,
            "rating": float(rating),
        }

    @staticmethod
    def add_activity(lead_id, data, user):
        lead = db.session.get(CRMLead, int(lead_id))
        if not lead:
            raise ValueError(gettext("العميل المتوقع غير موجود."))
        CRMLeadService._validate_tenant(lead, user)
        CRMLeadService._branch_scope_check(user, lead.branch_id)
        activity_type = data.get("activity_type") or "call"
        if activity_type not in ACTIVITY_TYPES:
            raise ValueError(gettext("نوع النشاط غير صالح."))
        activity = CRMActivity(
            tenant_id=lead.tenant_id,
            lead_id=lead.id,
            user_id=user.id,
            activity_type=activity_type,
            summary=data.get("summary"),
            date_deadline=(datetime.fromisoformat(data["date_deadline"]) if data.get("date_deadline") else None),
        )
        db.session.add(activity)
        try:
            db.session.flush()
        except Exception:
            raise
        return activity

    @staticmethod
    def mark_activity_done(activity_id, user):
        """Close an activity row, tenant-scoped through its lead."""
        activity = db.session.get(CRMActivity, int(activity_id))
        if not activity:
            raise ValueError(gettext("النشاط غير موجود."))
        lead = db.session.get(CRMLead, int(activity.lead_id))
        if not lead:
            raise ValueError(gettext("العميل المتوقع غير موجود."))
        CRMLeadService._validate_tenant(lead, user)
        CRMLeadService._branch_scope_check(user, lead.branch_id)
        if activity.tenant_id != lead.tenant_id:
            raise ValueError(gettext("النشاط لا ينتمي إلى شركتك."))
        activity.is_done = True
        activity.done_date = datetime.now(UTC)
        db.session.flush()
        return activity
