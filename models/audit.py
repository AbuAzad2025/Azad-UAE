"""Audit log model and its explicit invariants.

A NULL ``tenant_id`` is legal only for platform-level actions — an action in
:data:`AuditLog.PLATFORM_LEVEL_ACTIONS`.  A tenant action with no tenant is a
P0 isolation defect.  The rule is checked in Python
(:meth:`AuditLog.validate_invariants`) rather than with a database CHECK
constraint, because adding one would need a migration.

``changes`` is operator-facing JSON and ``action`` is rendered in the UI;
neither may carry raw exception text into a user-facing message.
"""

from datetime import UTC, datetime

from extensions import db


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    # Only these actions are platform-level; every other action names a tenant.
    PLATFORM_LEVEL_ACTIONS = frozenset({"system_init", "platform_maintenance"})

    __table_args__ = (db.Index("idx_audit_logs_tenant_created", "tenant_id", "created_at"), db.Index("idx_audit_logs_tenant_table_created", "tenant_id", "table_name", "created_at"), db.Index("idx_audit_logs_tenant_action_created", "tenant_id", "action", "created_at"),)

    id = db.Column(db.Integer, primary_key=True)

    # Tenant isolation
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=True,
    )

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)

    action = db.Column(db.String(50), nullable=False, index=True)

    table_name = db.Column(db.String(50), index=True)
    record_id = db.Column(db.Integer)

    changes = db.Column(db.JSON)

    ip_address = db.Column(db.String(50))
    user_agent = db.Column(db.String(255))

    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    user = db.relationship("User", back_populates="audit_logs")

    def __repr__(self):
        return f"<AuditLog {self.action} on {self.table_name}>"

    @classmethod
    def tenant_is_optional(cls, action: str | None) -> bool:
        """Whether a NULL tenant_id is legal for this action."""
        return (action or "") in cls.PLATFORM_LEVEL_ACTIONS

    @property
    def user_facing_action(self) -> str:
        """Never let a raw exception string become a displayed action."""
        action = self.action or ""
        if "Traceback (most recent call last)" in action or "\n  File " in action:
            return "error"
        return action[:50]

    def validate_invariants(self) -> list[str]:
        """Return every violated invariant; an empty list means valid."""
        problems: list[str] = []
        if self.tenant_id is None and not self.tenant_is_optional(self.action):
            problems.append(f"action {self.action!r} is tenant-level and cannot have a NULL tenant_id")
        if self.user_facing_action != (self.action or ""):
            problems.append("action contains raw exception text")
        return problems

    def assert_invariants(self) -> None:
        """Raise ValueError when a model invariant is broken."""
        problems = self.validate_invariants()
        if problems:
            raise ValueError("; ".join(problems))

    def get_action_display(self, lang="ar"):
        actions = {
            "create": {"ar": "إضافة", "en": "Create"},
            "update": {"ar": "تعديل", "en": "Update"},
            "delete": {"ar": "حذف", "en": "Delete"},
            "login": {"ar": "تسجيل دخول", "en": "Login"},
            "logout": {"ar": "تسجيل خروج", "en": "Logout"},
            "view": {"ar": "عرض", "en": "View"},
            "export": {"ar": "تصدير", "en": "Export"},
            "print": {"ar": "طباعة", "en": "Print"},
        }
        return actions.get(self.action, {}).get(lang, self.action)

    def to_dict(self):
        return {
            "id": self.id,
            "user": self.user.username if self.user else "System",
            "action": self.action,
            "table_name": self.table_name,
            "record_id": self.record_id,
            "created_at": self.created_at.isoformat(),
            "ip_address": self.ip_address,
        }
