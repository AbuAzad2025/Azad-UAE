import secrets
from datetime import UTC, datetime

from extensions import db


class APIKey(db.Model):
    __tablename__ = "api_keys"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    key = db.Column(db.String(64), unique=True, nullable=False)
    secret = db.Column(db.String(128))
    service = db.Column(db.String(50), nullable=False)
    scope = db.Column(db.String(20), default="write", index=True)  # 'read' | 'write'
    is_active = db.Column(db.Boolean, default=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)
    last_used = db.Column(db.DateTime(timezone=True))
    usage_count = db.Column(db.Integer, default=0)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=True, index=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)

    tenant = db.relationship("Tenant", backref="api_keys")
    creator = db.relationship("User", backref="api_keys_created")

    @staticmethod
    def generate_key():
        return secrets.token_urlsafe(32)

    @property
    def is_payment_vault_key(self) -> bool:
        """True only for an active, tenant-bound payment-vault credential.

        The public vault APIs must never accept a platform key (NULL
        tenant_id), a credential issued for another service, or an unknown
        scope — those are the three ways a key intended for one surface can be
        replayed against another.
        """
        service = str(getattr(self, "service", "") or "").strip().lower()
        scope = str(getattr(self, "scope", "") or "").strip().lower()
        return (
            service == "payment_vault"
            and scope in ("read", "write")
            and bool(self.is_active)
            and self.tenant_id is not None
        )

    def __repr__(self):
        return f"<APIKey {self.service} - {self.name}>"
