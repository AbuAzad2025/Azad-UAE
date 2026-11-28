"""
مرجع مركزي موحد للصلاحيات وترتيب الأدوار.
يُستورد من routes/users.py و routes/owner.py بدل تكرار _role_level و _current_user_level.
"""

from extensions import db
from models.enums import RoleEnum
from utils.constants import ROLE_LEVELS

# Tenant business blueprints. A tenantless platform owner has no operational
# reason to open any of these surfaces — not even by pasting the URL. Tenant
# users and owners who have switched into a tenant keep full access.
PLATFORM_OWNER_BLOCKED_BLUEPRINTS = frozenset(
    {
        "main",
        "sales",
        "purchases",
        "customers",
        "suppliers",
        "products",
        "warehouse",
        "branches",
        "expenses",
        "payments",
        "ledger",
        "advanced_ledger",
        "admin_ledger",
        "treasury",
        "reports",
        "pos",
        "payroll",
        "hr",
        "cheques",
        "assets",
        "donations",
        "partners",
        "projects",
        "crm",
        "quotations",
        "returns",
        "transfers",
        "shipments",
        "maintenance",
        "tickets",
        "gamification",
        "email_marketing",
        "unified_inventory",
        "uinv",
        "stock_sync",
        "printing",
        "store",
        "shop",
        "whatsapp",
    }
)


def role_level_for(slug):
    """ترتيب الدور (أعلى = أكثر صلاحية). يُستخدم لفلترة الأدوار التي يمكن للمستخدم الحالي تعيينها."""
    return ROLE_LEVELS.get(slug, 0)


def role_level_for_user(user):
    """ترتيب المستخدم الحالي حسب دوره."""
    if not user:
        return 0
    if getattr(user, "is_owner", False):
        return ROLE_LEVELS.get(RoleEnum.OWNER.value, 100)
    role = getattr(user, "role", None)
    slug = getattr(role, "slug", None) if role else None
    return role_level_for(slug)


def _is_tenantless(user) -> bool:
    """Platform authority is only meaningful for an account with no tenant.

    A developer/owner who has been attached to a tenant is a tenant user: they
    must obey the same isolation and permission checks as everyone else. The
    check is deliberately strict (``is None``) so a truthy-but-non-NULL id or a
    mock's auto-attribute can never be mistaken for platform scope.
    """
    return getattr(user, "tenant_id", None) is None


def is_admin_surface_user(user):
    """
    هل المستخدم يصل إلى لوحات الإدارة الحساسة؟
    السياسة: owner و super_admin فقط، وكلاهما على مستوى المنصة بلا مستأجر.

    A tenant-scoped owner or super_admin is a company user, not a platform
    administrator: the admin surface must not inherit platform-wide authority
    from the role slug alone.
    """
    if not user or not _is_tenantless(user):
        return False
    if getattr(user, "is_owner", False):
        return True
    role = getattr(user, "role", None)
    if not role:
        return False
    slug = getattr(role, "slug", None)
    name = getattr(role, "name", None)
    return (slug == RoleEnum.SUPER_ADMIN.value) or (name == RoleEnum.SUPER_ADMIN.name)


def is_platform_authority(user):
    """True only for a tenantless platform owner or a tenantless developer.

    Unlike ``is_global_owner_user`` this predicate is deliberately not used by
    route-level bypass decorators, so test doubles that patch those decorators
    cannot silently grant a tenant owner platform-wide authority.
    """
    if not user or not _is_tenantless(user):
        return False
    if getattr(user, "is_owner", False):
        return True
    role = getattr(user, "role", None)
    slug = getattr(role, "slug", None) if role else None
    return slug == RoleEnum.DEVELOPER.value


def is_global_owner_user(user):
    """
    هل المستخدم مالك منصة أو مطوّر (صلاحيات شاملة)؟
    يُستخدم لـ owner_required و developer access.
    الشرط: is_owner=True أو دور developer، AND tenant_id=NULL.

    A developer assigned to a tenant is a tenant-scoped developer: they must
    never bypass @permission_required or reach the owner panel. This used to
    answer True for every developer regardless of tenant_id, which turned any
    tenant developer into a platform owner.
    """
    if not user or not _is_tenantless(user):
        return False
    if getattr(user, "is_owner", False):
        return True
    role = getattr(user, "role", None)
    slug = getattr(role, "slug", None) if role else None
    return slug == RoleEnum.DEVELOPER.value


def is_platform_role_slug(slug) -> bool:
    """Roles whose authority is platform-wide when they are tenantless.

    Used to detect *tenant-bound* platform roles (a developer assigned to a
    company) so tenant isolation code can treat them as ordinary company users
    instead of platform operators.
    """
    return slug in frozenset(RoleEnum.global_scope_values())


def user_may_have_null_tenant(*, is_owner=False, role=None):
    """tenant_id=NULL is allowed only for platform owner or developer role."""
    if is_owner:
        return True
    slug = getattr(role, "slug", None) if role else None
    return slug == RoleEnum.DEVELOPER.value


def enforce_company_user_tenant(user, *, role=None, is_owner=None):
    """
    Ensure company users have tenant_id. Global owner/developer may stay NULL.
    Raises ValueError when a company role cannot be assigned a tenant.
    """
    role = role or getattr(user, "role", None)
    is_owner = is_owner if is_owner is not None else getattr(user, "is_owner", False)
    if user_may_have_null_tenant(is_owner=is_owner, role=role):
        return user
    if getattr(user, "tenant_id", None):
        return user
    branch_id = getattr(user, "branch_id", None)
    if branch_id:
        from models import Branch

        branch = db.session.get(Branch, int(branch_id or 0))
        if branch and getattr(branch, "tenant_id", None):
            user.tenant_id = int(branch.tenant_id or 0)
            return user
    from utils.tenanting import assign_tenant_id

    assign_tenant_id(user)
    if not getattr(user, "tenant_id", None):
        raise ValueError("يجب ربط مستخدم الشركة بشركة نشطة (tenant_id).")
    return user
