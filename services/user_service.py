from sqlalchemy.orm import joinedload

from extensions import db
from models import Role, Tenant, User
from utils.db_safety import atomic_transaction
from utils.tenanting import scoped_user_query


class UserService:
    @staticmethod
    def available_branches(user):
        """Active branches visible to the user (tenant + branch scope)."""
        from models import Branch
        from utils.branching import branch_scope_id_for
        from utils.tenanting import get_active_tenant_id

        tid = get_active_tenant_id(user)
        query = Branch.query.filter_by(is_active=True)
        if tid is not None:
            query = query.filter(Branch.tenant_id == tid)
        scoped_branch_id = branch_scope_id_for(user)
        if scoped_branch_id is not None:
            query = query.filter(Branch.id == scoped_branch_id)
        return query.order_by(Branch.code, Branch.name).all()

    @staticmethod
    def get_tenant(tenant_id):
        return db.session.get(Tenant, int(tenant_id)) if tenant_id else None

    @staticmethod
    def get_role(role_id):
        from models import Role

        return db.session.get(Role, role_id) if role_id else None

    @staticmethod
    def roles_visible_to_level(max_level, *, user=None, include_platform_roles=False):
        """Active roles whose level does not exceed the given level.

        Tenant surfaces must never offer owner/developer: those roles are
        platform authority and must only be created from the owner panel after
        clearing the account's tenant. ``include_platform_roles=True`` is used
        by the owner panel itself so it can still edit such accounts.

        When a user is supplied, roles whose whole permission set belongs to
        disabled tenant features are hidden as well — the first line of
        defence behind the blueprint feature gate.
        """
        from models import Role
        from utils.auth_helpers import role_level_for
        from utils.constants import PERMISSION_FEATURE_MAP

        roles = Role.query.filter_by(is_active=True).all()
        if not include_platform_roles:
            roles = [r for r in roles if getattr(r, "slug", None) not in ("owner", "developer")]
        roles = [r for r in roles if role_level_for(getattr(r, "slug", None)) <= max_level]

        if user is not None:
            from utils.tenanting import get_active_tenant_id

            tid = get_active_tenant_id(user)
            tenant = UserService.get_tenant(tid) if tid is not None else None
            if tenant is not None:

                def _feature_allows(role) -> bool:
                    codes = [getattr(p, "code", None) for p in (getattr(role, "permissions", None) or [])]
                    if not codes:
                        return True
                    for code in codes:
                        feature = PERMISSION_FEATURE_MAP.get(code or "")
                        if not feature or getattr(tenant, feature, True):
                            return True
                    return False

                roles = [r for r in roles if _feature_allows(r)]
        return roles

    @staticmethod
    def find_username_conflict(username):
        """System-wide username conflict lookup (case-insensitive)."""
        return User.query.filter(User.username.ilike(username)).first()

    @staticmethod
    def get_scoped_non_owner_or_404(record_id, user):
        """Non-owner user by id within the active tenant; 404 when absent."""
        from utils.tenanting import get_active_tenant_id

        tid = get_active_tenant_id(user)
        user_query = User.query.filter_by(id=record_id, is_owner=False)
        if tid is not None:
            user_query = user_query.filter(User.tenant_id == tid)
        return user_query.first_or_404()

    @staticmethod
    def count_sales_for_seller(seller_id, tenant_id) -> int:
        from models import Sale

        sales_query = Sale.query.filter_by(seller_id=seller_id)
        if tenant_id is not None:
            sales_query = sales_query.filter(Sale.tenant_id == tenant_id)
        return sales_query.count()

    @staticmethod
    def create_user(
        username: str,
        full_name: str,
        password: str,
        email: str = "",
        phone: str = "",
        tenant_id: int | None = None,
        role_id: int | None = None,
        *,
        force_password_reset: bool = False,
    ):
        """Create a new user with an explicit password (not yet committed).

        There is deliberately no default password: every caller must supply
        the validated password it collected. ``force_password_reset`` records
        an audit marker in the existing ``audit_logs`` table so the first login
        can require a password change without a new schema column.
        """
        if not password or not str(password).strip():
            raise ValueError("A password is required when creating a user.")
        user = User(username=username, full_name=full_name, email=email, phone=phone, is_active=True)
        if tenant_id is not None:
            user.tenant_id = tenant_id
        if role_id is not None:
            user.role_id = role_id
        user.set_password(password)
        db.session.add(user)
        if force_password_reset:
            from models import AuditLog

            db.session.flush()
            db.session.add(
                AuditLog(
                    action="password_change_required",
                    table_name="users",
                    record_id=user.id,
                    user_id=user.id,
                    tenant_id=user.tenant_id,
                    changes={"reason": "first_login"},
                )
            )
        return user

    @staticmethod
    def password_change_required(user) -> bool:
        """True while a first-login password change is still outstanding.

        The marker lives in audit_logs (no new column/migration): the newest
        ``password_change_required`` row must not be followed by a
        ``password_change_completed`` row.
        """
        if user is None or not getattr(user, "id", None):
            return False
        from models import AuditLog

        def _latest(action):
            return AuditLog.query.filter_by(user_id=user.id, action=action).order_by(AuditLog.id.desc()).first()

        required = _latest("password_change_required")
        if required is None:
            return False
        completed = _latest("password_change_completed")
        return completed is None or completed.id < required.id

    @staticmethod
    def get_users_list_context(tenant_id=None):
        """Get users list with stats and tenants for the users management page."""
        query = (
            scoped_user_query(exclude_owners=True)
            .options(
                joinedload(User.role),
                joinedload(User.branch),
            )
            .order_by(User.created_at.desc())
        )
        users = query.all()

        tenants = Tenant.query.filter_by(is_active=True).order_by(Tenant.name_ar).all()

        base = scoped_user_query(exclude_owners=True)
        stats = {
            "total": base.count(),
            "active": base.filter_by(is_active=True).count(),
            "inactive": base.filter_by(is_active=False).count(),
            "owners": User.query.filter_by(is_owner=True).count(),
            "admins": base.join(Role).filter(Role.slug == "super_admin").count(),
            "managers": base.join(Role).filter(Role.slug == "manager").count(),
            "sellers": base.join(Role).filter(Role.slug == "seller").count(),
        }

        return {
            "users": users,
            "stats": stats,
            "tenants": tenants,
            "active_tenant_id": tenant_id,
        }

    # ── owner panel: user CRUD lookups (routes/owner/users.py) ───────────────

    @staticmethod
    def get_user_or_404(user_id):
        """Platform-wide fetch-by-id for the owner panel (404 when absent)."""
        from models import User

        return User.query.get_or_404(user_id)

    @staticmethod
    def creatable_roles(max_level):
        """Active roles at/below the caller's level, minus owner/developer."""
        from models import Role
        from utils.auth_helpers import role_level_for

        roles = Role.query.filter_by(is_active=True).all()
        roles = [r for r in roles if role_level_for(getattr(r, "slug", None)) <= max_level]
        return [r for r in roles if getattr(r, "slug", None) not in ("owner", "developer")]

    @staticmethod
    def tenant_branches(tid):
        """Active branches of the TARGET tenant, ordered for forms.

        The owner panel may be editing a user in a tenant other than the
        active one; the ORM's automatic tenant scope must not silently hide
        that tenant's branches from the picker.
        """
        from models import Branch
        from utils.tenanting import without_tenant_scope

        with without_tenant_scope():
            query = Branch.query.filter_by(is_active=True)
            if tid:
                query = query.filter_by(tenant_id=tid)
            return query.order_by(Branch.code, Branch.name).all()

    @staticmethod
    def active_tenants():
        from models import Tenant

        return Tenant.query.filter_by(is_active=True).order_by(Tenant.name_ar).all()

    @staticmethod
    def find_username_conflict_in_tenant(username, tenant_id):
        """Username already taken inside the target tenant."""
        from models import User

        return User.query.filter_by(username=username, tenant_id=tenant_id).first()

    @staticmethod
    def user_profile_context(user_id, tid):
        """Sale/payment/audit stats plus recent rows for the profile page.

        Sale/Payment stats are scoped by tenant when one is active.
        """
        from sqlalchemy import func

        from models import AuditLog, Payment, Sale

        sale_q = (
            Sale.query.filter_by(seller_id=user_id, tenant_id=tid) if tid else Sale.query.filter_by(seller_id=user_id)
        )
        payment_q = (
            Payment.query.filter_by(user_id=user_id, tenant_id=tid) if tid else Payment.query.filter_by(user_id=user_id)
        )

        stats = {
            "sales_count": sale_q.count(),
            "sales_total": (
                db.session.query(func.sum(Sale.amount_aed))
                .filter(
                    Sale.status == "confirmed",
                    Sale.seller_id == user_id,
                    Sale.tenant_id == tid,
                )
                .scalar()
                or 0
                if tid
                else db.session.query(func.sum(Sale.amount_aed))
                .filter_by(status="confirmed", seller_id=user_id)
                .scalar()
                or 0
            ),
            "payments_count": payment_q.count(),
            "payments_total": (
                db.session.query(func.sum(Payment.amount_aed)).filter_by(user_id=user_id, tenant_id=tid).scalar() or 0
                if tid
                else db.session.query(func.sum(Payment.amount_aed)).filter_by(user_id=user_id).scalar() or 0
            ),
            "audits_count": (
                AuditLog.query.filter_by(user_id=user_id, tenant_id=tid).count()
                if tid
                else AuditLog.query.filter_by(user_id=user_id).count()
            ),
        }

        recent_sales = sale_q.order_by(Sale.sale_date.desc()).limit(5).all()
        recent_audits = AuditLog.query.filter_by(user_id=user_id)
        if tid:
            recent_audits = recent_audits.filter_by(tenant_id=tid)
        recent_audits = recent_audits.order_by(AuditLog.created_at.desc()).limit(10).all()

        return {
            "stats": stats,
            "recent_sales": recent_sales,
            "recent_audits": recent_audits,
        }

    # ── Two-factor authentication (TOTP) ─────────────────────────────────

    _TOTP_ISSUER = "AZAD ERP"

    @staticmethod
    def two_factor_required(user) -> bool:
        """True when the account is enrolled in TOTP second-factor.

        Strictly boolean: mock/legacy principals without a real flag are
        treated as not enrolled.
        """
        if user is None:
            return False
        return getattr(user, "two_factor_enabled", False) is True

    @staticmethod
    def generate_totp_secret(user) -> str:
        """Generate and persist a fresh TOTP secret for provisioning."""
        import pyotp

        secret = pyotp.random_base32()
        user.totp_secret = secret
        with atomic_transaction("generate_totp_secret"):
            db.session.flush()
        return secret

    @staticmethod
    def totp_provisioning_uri(user):
        """otpauth:// URI for authenticator apps; None when not provisioned."""
        import pyotp

        if not getattr(user, "totp_secret", None):
            return None
        return pyotp.totp.TOTP(user.totp_secret).provisioning_uri(
            name=getattr(user, "email", None) or user.username,
            issuer_name=UserService._TOTP_ISSUER,
        )

    @staticmethod
    def two_factor_qr_data_uri(user):
        """Render the provisioning URI as a self-contained PNG data URI."""
        import base64
        import io

        import qrcode

        uri = UserService.totp_provisioning_uri(user)
        if not uri:
            return None
        buffer = io.BytesIO()
        qrcode.make(uri).save(buffer, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")

    @staticmethod
    def verify_totp(user, code) -> bool:
        """Verify a 6-digit TOTP code (±1 time window for clock drift)."""
        import pyotp

        if user is None or not getattr(user, "totp_secret", None):
            return False
        normalized = str(code or "").strip().replace(" ", "")
        if len(normalized) != 6 or not normalized.isdigit():
            return False
        totp = pyotp.TOTP(user.totp_secret)
        try:
            return bool(totp.verify(normalized, valid_window=1))
        except Exception:
            return False

    @staticmethod
    def enable_two_factor(user):
        with atomic_transaction("enable_two_factor"):
            user.two_factor_enabled = True
            db.session.flush()

    @staticmethod
    def disable_two_factor(user):
        with atomic_transaction("disable_two_factor"):
            user.two_factor_enabled = False
            user.totp_secret = None
            db.session.flush()
