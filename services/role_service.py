from flask_babel import gettext
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from extensions import db
from models import Permission, Role, User


class RoleService:
    @staticmethod
    def get_roles_permissions_context(tenant_id=None):
        from models import Tenant
        from utils.constants import PERMISSION_FEATURE_MAP

        # Retired roles stay visible to the owner so they can be reactivated;
        # tenant surfaces use UserService.roles_visible_to_level, which keeps
        # the is_active filter.
        roles = Role.query.options(joinedload(Role.permissions)).order_by(Role.name).all()
        all_permissions = Permission.query.order_by(Permission.category, Permission.name).all()

        tenant = None
        if tenant_id:
            tenant = db.session.get(Tenant, int(tenant_id))

        def _feature_enabled(code: str) -> bool:
            feature = PERMISSION_FEATURE_MAP.get(code)
            if feature is None or tenant is None:
                return True
            return bool(getattr(tenant, feature, True))

        # A tenant only sees the permissions its enabled features grant:
        # a tenant without the maintenance module never sees a maintenance
        # role, and the same applies to every other gated feature. The
        # feature gate on the blueprint is the second line of defence; this
        # is the first.
        permissions = [p for p in all_permissions if _feature_enabled(p.code)]
        visible_codes = {p.code for p in permissions}

        # A role made entirely of disabled features must not appear on this
        # tenant's role page — otherwise the UI offers a role whose every
        # permission the blueprint gate refuses.
        roles = [
            r
            for r in roles
            if not getattr(r, "permissions", None)
            or any(getattr(p, "code", None) in visible_codes for p in r.permissions)
        ]

        perm_categories: dict[str, list[Permission]] = {}
        for p in permissions:
            perm_categories.setdefault(p.category or gettext("عام"), []).append(p)

        # One grouped count for every role (the previous shape counted per role).
        role_user_counts = {r.id: 0 for r in roles}
        if roles:
            count_query = (
                db.session.query(User.role_id, func.count(User.id))
                .filter(User.is_active.is_(True), User.role_id.in_([r.id for r in roles]))
                .group_by(User.role_id)
            )
            if tenant_id:
                count_query = count_query.filter(User.tenant_id == tenant_id)
            for role_id, total in count_query.all():
                role_user_counts[role_id] = total

        return {
            "roles": roles,
            "permissions": permissions,
            "perm_categories": perm_categories,
            "role_user_counts": role_user_counts,
        }
