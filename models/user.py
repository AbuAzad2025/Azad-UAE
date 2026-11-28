# User, Role, and Permission models

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from flask_login import UserMixin
from sqlalchemy.orm import Mapped, relationship
from werkzeug.security import check_password_hash, generate_password_hash

from extensions import db
from models.enums import PermissionEnum, RoleEnum

if TYPE_CHECKING:
    from models.branch import Branch

role_permissions = db.Table(
    "role_permissions",
    db.Column("role_id", db.Integer, db.ForeignKey("roles.id"), primary_key=True),
    db.Column("permission_id", db.Integer, db.ForeignKey("permissions.id"), primary_key=True),
)


class Permission(db.Model):
    """Permission model - defines what actions users can perform"""

    __tablename__ = "permissions"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, nullable=False, index=True)  # e.g., 'manage_sales'
    name = db.Column(db.String(100), nullable=False)  # Display name
    name_ar = db.Column(db.String(100))  # Arabic name
    description = db.Column(db.String(255))
    category = db.Column(db.String(50))  # Group permissions: 'sales', 'products', 'reports', etc.
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)

    def __repr__(self):
        return f"<Permission {self.code}>"

    def to_dict(self):
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "name_ar": self.name_ar,
            "category": self.category,
        }


class Role(db.Model):
    """Role model - defines user roles with permissions"""

    __tablename__ = "roles"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)  # Display name
    name_ar = db.Column(db.String(50))  # Arabic name
    slug = db.Column(db.String(50), unique=True, nullable=False, index=True)  # e.g., 'super_admin'
    description = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    permissions: Mapped[list["Permission"]] = relationship(
        "Permission", secondary=role_permissions, backref="roles", lazy="joined"
    )
    users = db.relationship("User", back_populates="role", lazy="dynamic")

    def __repr__(self):
        return f"<Role {self.name}>"

    def has_permission(self, permission_code):
        """Check if role has a specific permission"""
        return any(p.code == permission_code for p in self.permissions)

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "name_ar": self.name_ar,
            "slug": self.slug,
            "permissions": [p.code for p in self.permissions],
        }


class User(UserMixin, db.Model):
    """User model - system users (Super Admin, Manager, Seller)"""

    __tablename__ = "users"

    # The leaderboard reads one tenant's active users ordered by points, so the
    # index is tenant-leading and ends on the sort key: PostgreSQL can walk it
    # in points order and stop after the first page instead of sorting the
    # whole tenant.
    __table_args__ = (db.Index("idx_users_tenant_points", "tenant_id", "points"),)

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False, index=True)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)

    # Profile
    full_name = db.Column(db.String(100))
    full_name_ar = db.Column(db.String(100))
    phone = db.Column(db.String(50))

    role_id = db.Column(db.Integer, db.ForeignKey("roles.id", ondelete="RESTRICT"), nullable=False, index=True)
    role: Mapped["Role | None"] = relationship("Role", back_populates="users")
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    branch_id = db.Column(
        db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True
    )  # User Home Branch
    branch: Mapped["Branch | None"] = relationship("Branch", backref="users", foreign_keys=[branch_id])
    tenant = db.relationship("Tenant", backref="users", foreign_keys=[tenant_id])

    is_owner = db.Column(db.Boolean, default=False, nullable=False, index=True)

    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    email_verified = db.Column(db.Boolean, default=False)

    # Phase 3 — hashed supervisor PIN for POS manager overrides.
    supervisor_pin_hash = db.Column(db.String(255), nullable=True)

    # Two-factor authentication (TOTP)
    totp_secret = db.Column(db.String(64))
    two_factor_enabled = db.Column(db.Boolean, default=False, nullable=False, index=True)

    # Login tracking
    last_login = db.Column(db.DateTime(timezone=True))
    last_seen = db.Column(db.DateTime(timezone=True))
    login_attempts = db.Column(db.Integer, default=0)
    locked_until = db.Column(db.DateTime(timezone=True))

    # Gamification economy - the persisted point balance. Badges are a pure
    # function of this number, and the leaderboard ranks by it.
    points = db.Column(db.Integer, default=0, server_default="0", nullable=False)

    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    sales = db.relationship("Sale", back_populates="seller", lazy="dynamic", foreign_keys="Sale.seller_id")
    audit_logs = db.relationship("AuditLog", back_populates="user", lazy="dynamic")

    def __init__(
        self,
        username=None,
        email=None,
        password_hash=None,
        full_name=None,
        full_name_ar=None,
        phone=None,
        role_id=None,
        tenant_id=None,
        branch_id=None,
        is_owner=False,
        is_active=True,
        email_verified=False,
        **kwargs,
    ):
        super().__init__(
            username=username,
            email=email,
            password_hash=password_hash,
            full_name=full_name,
            full_name_ar=full_name_ar,
            phone=phone,
            role_id=role_id,
            tenant_id=tenant_id,
            branch_id=branch_id,
            is_owner=is_owner,
            is_active=is_active,
            email_verified=email_verified,
            **kwargs,
        )

    # Avoid circular imports - use strings for forward references
    # created_suppliers = db.relationship('Supplier', foreign_keys='Supplier.created_by', lazy='dynamic')
    # created_tenants = db.relationship('Tenant', foreign_keys='Tenant.created_by', lazy='dynamic')

    def __repr__(self):
        return f"<User {self.username}>"

    def set_password(self, password):
        """Hash and set password.

        Uses pbkdf2:sha256 with a fixed, security-appropriate iteration count.
        Older hashes stored with a different count still verify via
        werkzeug's check_password_hash (which reads the count from the hash).
        """
        self.password_hash = generate_password_hash(password, method="pbkdf2:sha256:600000", salt_length=16)

    def check_password(self, password):
        """Verify password"""
        return check_password_hash(self.password_hash, password)

    def set_supervisor_pin(self, pin):
        """Hash and set the POS supervisor override PIN (same pbkdf2 scheme as passwords)."""
        self.supervisor_pin_hash = generate_password_hash(str(pin), method="pbkdf2:sha256:600000", salt_length=16)

    def check_supervisor_pin(self, pin) -> bool:
        """Constant-time verify against the stored supervisor PIN hash."""
        if not self.supervisor_pin_hash or pin is None:
            return False
        return check_password_hash(self.supervisor_pin_hash, str(pin))

    def is_super_admin(self):
        return self.role and self.role.slug == RoleEnum.SUPER_ADMIN.value

    def is_admin(self):
        """Admin = Owner OR Super Admin"""
        return self.is_owner or self.is_super_admin()

    def is_manager(self):
        return self.role and self.role.slug == RoleEnum.MANAGER.value

    def is_seller(self):
        return self.role and self.role.slug == RoleEnum.SELLER.value

    def has_permission(self, permission_code):
        # A retired role grants nothing — not even through the platform-owner
        # bypass. Role.is_active is the soft-retirement flag used by the owner
        # panel; an inactive role must behave exactly like a role with no rows.
        role = getattr(self, "role", None)
        if role is not None and getattr(role, "is_active", True) is False:
            return False
        # Only a platform owner (no tenant) bypasses the plan/feature layer.
        # A tenant-scoped owner must still obey the tenant's enabled modules —
        # otherwise the sidebar promises features the blueprint gate refuses.
        if self.is_owner and self.tenant_id is None:
            return True
        code = permission_code.value if isinstance(permission_code, PermissionEnum) else permission_code
        if not (self.role and self.role.has_permission(code)):
            return False
        # A permission whose feature is disabled is not usable, so a tenant
        # that does not own the maintenance module never sees a maintenance
        # role in the sidebar or in the role management page, even if the
        # role still carries the code. The feature gate on the blueprint is
        # the second line of defence; this is the first.
        from utils.constants import PERMISSION_FEATURE_MAP

        feature = PERMISSION_FEATURE_MAP.get(code)
        if feature is None or self.tenant is None:
            return True
        return bool(getattr(self.tenant, feature, True))

    def can_see_costs(self):
        return self.is_owner or self.is_super_admin() or self.is_manager()

    def can_apply_discount(self):
        """Cashiers cannot apply discounts without supervisor override."""
        if self.is_owner:
            return True
        return self.role and self.role.slug not in RoleEnum.restricted_pricing_values()

    def can_edit_price(self):
        """Cashiers cannot edit prices without supervisor override."""
        if self.is_owner:
            return True
        return self.role and self.role.slug not in RoleEnum.restricted_pricing_values()

    def get_display_name(self, lang="ar"):
        """Get display name in specified language"""
        if lang == "ar" and self.full_name_ar:
            return self.full_name_ar
        return self.full_name or self.username

    def to_dict(self, viewer=None, include_sensitive=False):
        data = {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "full_name": self.full_name,
            "full_name_ar": self.full_name_ar,
            "phone": self.phone,
            "role": self.role.to_dict() if self.role else None,
            "is_active": self.is_active,
            "last_seen": self.last_seen.isoformat() if self.last_seen else None,
            "created_at": self.created_at.isoformat(),
        }

        if self.is_owner and viewer != self:
            data["username"] = "***"
            data["email"] = "***@***.***"

        if include_sensitive and (viewer == self or not self.is_owner):
            data.update(
                {
                    "email_verified": self.email_verified,
                    "login_attempts": self.login_attempts,
                    "locked_until": (self.locked_until.isoformat() if self.locked_until else None),
                    "last_login": (self.last_login.isoformat() if self.last_login else None),
                }
            )

        return data
