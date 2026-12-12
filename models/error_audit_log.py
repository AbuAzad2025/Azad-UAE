"""Error Audit Log — independent from AuditLog.

Records all system errors (backend, DB, frontend, system-init, API).
This table is NOT tenant-scoped; it stores tenant_id as metadata only
so errors can be traced to the tenant where they occurred.

Model invariants (wave 4B)
--------------------------
* ``tenant_id`` may be NULL **only** for a platform-level event, i.e. a
  category in :data:`ErrorAuditLog.PLATFORM_LEVEL_CATEGORIES`.  A tenant
  event with a NULL tenant is a P0 tenant-isolation defect.  Enforcement is
  via :meth:`ErrorAuditLog.validate_invariants` rather than a database CHECK
  constraint, because adding one would need a migration.
* ``message`` is rendered in owner panels and exports.  The service stores a
  generic, safe message there (exception text and tracebacks stay in the
  operator-only ``stack_trace``); :attr:`user_facing_message` is the explicit
  read-side guard.
* ``request_data`` carries the bounded per-occurrence history
  (``occurrences``) plus ``occurrence_overflow``.  Entries beyond the cap are
  counted, never silently dropped.
"""

from datetime import UTC, datetime

from extensions import db


class ErrorAuditLog(db.Model):
    __tablename__ = "error_audit_logs"
    __table_args__ = (
        db.Index("ix_error_audit_logs_tenant_created_at", "tenant_id", "created_at"),
    )

    # Categories whose events are platform-level: a NULL tenant_id is legal
    # only for these.  Everything else must name the tenant it belongs to.
    PLATFORM_LEVEL_CATEGORIES = frozenset({"SYSTEM_INIT", "SECURITY", "RATE_LIMIT"})

    id = db.Column(db.Integer, primary_key=True)

    # ── Deduplication ────────────────────────────────────────────
    fingerprint = db.Column(db.String(64), nullable=False, index=True)
    # SHA-256 hex of: category + exception_type + source + endpoint_path

    occurrence_count = db.Column(db.Integer, nullable=False, default=1)
    first_seen_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )
    last_seen_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    # ── Classification ─────────────────────────────────────────
    level = db.Column(db.String(20), nullable=False, default="ERROR", index=True)
    # CRITICAL, ERROR, WARNING, INFO

    category = db.Column(db.String(30), nullable=False, index=True)
    # BACKEND, DATABASE, FRONTEND, SYSTEM_INIT, API, SECURITY, RATE_LIMIT

    source = db.Column(db.String(100), nullable=False, index=True)

    # ── Content (never store secrets here) ──────────────────────
    message = db.Column(db.Text, nullable=False)
    exception_type = db.Column(db.String(200))
    stack_trace = db.Column(db.Text)

    # ── Request context ────────────────────────────────────────
    request_id = db.Column(db.String(36), index=True)
    url = db.Column(db.String(500))
    method = db.Column(db.String(10))
    ip_address = db.Column(db.String(50))
    user_agent = db.Column(db.String(255))

    # ── Environment ────────────────────────────────────────────
    environment = db.Column(db.String(20), default="production")
    # production, staging, development
    app_version = db.Column(db.String(30))

    # ── User / tenant context ──────────────────────────────────
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    username = db.Column(db.String(100), index=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id", ondelete="CASCADE"))

    # Sanitized request data (no passwords, tokens, secrets)
    request_data = db.Column(db.JSON)

    # ── Resolution tracking ────────────────────────────────────
    is_resolved = db.Column(db.Boolean, default=False, index=True)
    resolved_at = db.Column(db.DateTime(timezone=True))
    resolved_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    resolution_note = db.Column(db.Text)

    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    def __repr__(self):
        return f"<ErrorAuditLog {self.category} {self.level}: {self.message[:60]}>"

    @classmethod
    def tenant_is_optional(cls, category: str | None) -> bool:
        """Whether a NULL tenant_id is legal for this category."""
        return (category or "") in cls.PLATFORM_LEVEL_CATEGORIES

    @property
    def user_facing_message(self) -> str:
        """A message safe to show to a user.

        Raw exception text and tracebacks belong in ``stack_trace`` only.
        """
        message = self.message or ""
        if "Traceback (most recent call last)" in message or "\n  File " in message:
            return f"Error in {self.source or 'the application'} (details in the audit trail)"
        if self.exception_type:
            return f"Error ({self.exception_type[:100]}) — details in the audit trail"
        return message

    def validate_invariants(self) -> list[str]:
        """Return every violated invariant; an empty list means valid."""
        problems: list[str] = []
        if self.tenant_id is None and not self.tenant_is_optional(self.category):
            problems.append(f"category {self.category!r} is tenant-level and cannot have a NULL tenant_id")
        if self.user_facing_message != (self.message or "") and self.exception_type is None:
            problems.append("message contains raw exception text")
        return problems

    def assert_invariants(self) -> None:
        """Raise ValueError when a model invariant is broken."""
        problems = self.validate_invariants()
        if problems:
            raise ValueError("; ".join(problems))

    def to_dict(self):
        return {
            "id": self.id,
            "fingerprint": self.fingerprint,
            "occurrence_count": self.occurrence_count,
            "first_seen_at": (self.first_seen_at.isoformat() if self.first_seen_at else None),
            "last_seen_at": (self.last_seen_at.isoformat() if self.last_seen_at else None),
            "level": self.level,
            "category": self.category,
            "source": self.source,
            "message": self.message,
            "user_facing_message": self.user_facing_message,
            "exception_type": self.exception_type,
            "stack_trace": self.stack_trace,
            "request_id": self.request_id,
            "url": self.url,
            "method": self.method,
            "ip_address": self.ip_address,
            "environment": self.environment,
            "app_version": self.app_version,
            "user_id": self.user_id,
            "username": self.username,
            "tenant_id": self.tenant_id,
            "is_resolved": self.is_resolved,
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "resolution_note": self.resolution_note,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
