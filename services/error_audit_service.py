"""Error Audit Service — logs errors independently of the main db.session.

Design principle: even if db.session is in a broken / rolled-back state,
this service MUST still be able to persist error records.

It uses db.engine.connect() directly (fresh connection) and performs an
explicit INSERT / UPDATE, bypassing the ORM session entirely. Every commit()
and rollback() below is issued on that *isolated* connection, never on
db.session: an error-audit write can therefore neither commit nor abort a
business write the caller has pending. Failed writes are logged with exc_info
and reported through ErrorAuditDelivery instead of being raised into a
successful business operation.

Features:
- Deduplication: same fingerprint within 10 min → updates occurrence_count.
- Fingerprint: SHA-256 of category + exception_type + source + endpoint.
- Request ID: carried across app logs, error logs, and response headers.
- Sanitization: passwords, tokens, API keys redacted.

Concurrency contract (wave 4B)
------------------------------
The find/bump/insert sequence runs under one PostgreSQL transaction-scoped
advisory lock keyed by the fingerprint (plus ``SELECT … FOR UPDATE`` on the
candidate row), so concurrent reporters for the same fingerprint can never
both insert a row.  The lock is held on a single ``db.engine.connect()``
connection that is acquired inside ``_find_duplicate`` and reused by
``_bump_duplicate`` / the fresh insert; no sleep/backoff is performed on a
request path.  A durable ``UNIQUE (fingerprint, bucket_start)`` constraint
would be a stronger second line of defence, but adding a column or a
constraint needs a migration and is deliberately not part of this change.

The original reporter's ``user_id`` / ``tenant_id`` / ``username`` are never
overwritten by a later reporter.  Per-occurrence history lives in the
existing ``request_data`` JSON column: the last ``_MAX_OCCURRENCE_HISTORY``
entries are kept and every dropped entry is counted in the explicit
``occurrence_overflow`` counter, so truncation is never silent.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import traceback
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import Any, NamedTuple
from urllib.parse import urlparse

from flask import current_app, g, has_request_context
from flask_login import current_user
from sqlalchemy import text

from extensions import db
from models.error_audit_log import ErrorAuditLog

logger = logging.getLogger(__name__)

# ── Limits ──────────────────────────────────────────────────────
_MAX_MESSAGE_LEN = 4000
_MAX_TRACE_LEN = 4000  # smaller for client-side
_MAX_URL_LEN = 500
_MAX_UA_LEN = 255
_DEDUP_WINDOW_MINUTES = 10

# Occurrence history is kept in the existing ``request_data`` JSON column.
# A child table would be the ideal, but adding one needs a migration; the cap
# below is explicit and every discarded entry increments a counter, so a
# saturating history can never be mistaken for a complete one.
_MAX_OCCURRENCE_HISTORY = 20
_HISTORY_OVERFLOW_KEY = "occurrence_overflow"

# Dedup lock namespace.  A transaction-scoped advisory lock lets a
# fingerprint be serialised without adding a column or a unique constraint.
_ADVISORY_LOCK_NAMESPACE = "error_audit_dedup"


class ErrorAuditDelivery(NamedTuple):
    """Delivery status for one error-audit write.

    ``status`` is one of ``persisted``, ``deduplicated``,
    ``recovered_after_bump_failure`` or ``failed``.  Callers that only need
    the row id keep using :meth:`ErrorAuditService.log`; callers that must not
    lose a write silently use :meth:`ErrorAuditService.log_with_status`.
    """

    log_id: int | None
    status: str
    detail: str = ""


_DELIVERY: ContextVar[ErrorAuditDelivery | None] = ContextVar("error_audit_delivery", default=None)


@dataclass
class _DedupLease:
    """One connection holding the advisory lock for a fingerprint."""

    conn: Any
    ctx: Any
    fingerprint: str
    dup_id: int | None


_LEASE: ContextVar[_DedupLease | None] = ContextVar("error_audit_dedup_lease", default=None)

# Sensitive field patterns (case-insensitive) — canonical set lives in
# services.logging_core so the two audit surfaces cannot drift apart.
from services.logging_core import _SECRET_KEYS


class ErrorAuditService:
    """Unified error logger with deduplication and fingerprinting."""

    @staticmethod
    def _release_lease() -> None:
        """Close a connection still holding a dedup advisory lock."""
        lease = _LEASE.get()
        if lease is None:
            return
        _LEASE.set(None)
        # A held lease was never committed by its caller; rolling back is
        # what releases the transaction-scoped advisory lock. These calls are
        # on the service's own connection, so a failure here can never end the
        # caller's transaction — but it is still logged, never swallowed.
        ErrorAuditService._best_effort_cleanup(
            lambda: lease.conn.rollback(), "Failed to roll back error-audit dedup connection"
        )
        ErrorAuditService._best_effort_cleanup(
            lambda: lease.ctx.__exit__(None, None, None), "Failed to close error-audit dedup context"
        )
        ErrorAuditService._best_effort_cleanup(
            lambda: lease.conn.close(), "Failed to close error-audit dedup connection"
        )

    @staticmethod
    def _advisory_lock_key(fingerprint: str) -> int:
        """Map a fingerprint to a signed 64-bit advisory-lock key."""
        digest = hashlib.sha256(f"{_ADVISORY_LOCK_NAMESPACE}:{fingerprint}".encode()).digest()[:8]
        return int.from_bytes(digest, "big", signed=True)

    @staticmethod
    def _set_delivery(delivery: ErrorAuditDelivery) -> None:
        try:
            _DELIVERY.set(delivery)
        except Exception:  # pragma: no cover - contextvars cannot fail in practice
            logger.warning("Failed to record error-audit delivery status", exc_info=True)

    @staticmethod
    def _best_effort_cleanup(cleanup, message: str) -> None:
        """Run a best-effort cleanup on this service's isolated connection.

        Every connection here comes from ``db.engine.connect()``, never from
        the caller's ``db.session``, so a failure cannot corrupt the business
        transaction. It must still be logged with ``exc_info``, never silently
        swallowed, and must never mask the error that brought us here.
        """
        try:
            cleanup()
        except Exception:
            with contextlib.suppress(Exception):  # a broken handler cannot mask the DB failure
                logger.warning(message, exc_info=True)

    @staticmethod
    def _safe_message(message: str, exc_type: str | None = None, source: str = "unknown") -> str:
        """Keep raw exception text out of user-facing rows.

        The exception's own text and traceback remain available to operators
        in ``stack_trace``; ``message`` is rendered in owner panels and
        exports, so it must stay generic when an exception is involved.
        """
        raw = (message or "").strip()
        if exc_type:
            return f"{exc_type[:100]} in {(source or 'unknown')[:100]} (details in stack trace)"
        if "Traceback (most recent call last)" in raw or "\n  File " in raw:
            return f"Error in {(source or 'unknown')[:100]} (details in stack trace)"
        return raw[:_MAX_MESSAGE_LEN]

    @staticmethod
    def _append_occurrence(data: dict[str, Any], occurrence: dict[str, Any]) -> dict[str, Any]:
        """Append to the bounded history, counting every silently dropped entry."""
        clean = ErrorAuditService._sanitize_dict(occurrence)
        occurrences = data.get("occurrences")
        occurrences = occurrences if isinstance(occurrences, list) else []
        occurrences.append(clean)
        overflow = data.get(_HISTORY_OVERFLOW_KEY) or 0
        try:
            overflow = int(overflow)
        except (TypeError, ValueError):
            overflow = 0
        if len(occurrences) > _MAX_OCCURRENCE_HISTORY:
            dropped = len(occurrences) - _MAX_OCCURRENCE_HISTORY
            overflow += dropped
            occurrences = occurrences[-_MAX_OCCURRENCE_HISTORY:]
        data["occurrences"] = occurrences
        data[_HISTORY_OVERFLOW_KEY] = overflow
        return data

    @staticmethod
    def get_logs_query(
        category: str = "",
        level: str = "",
        is_resolved: str = "",
        source: str = "",
        from_date: str = "",
        to_date: str = "",
        search: str = "",
    ):
        query = ErrorAuditLog.query
        if category:
            query = query.filter_by(category=category)
        if level:
            query = query.filter_by(level=level)
        if is_resolved == "1":
            query = query.filter_by(is_resolved=True)
        elif is_resolved == "0":
            query = query.filter_by(is_resolved=False)
        if source:
            query = query.filter(ErrorAuditLog.source.ilike(f"%{source}%"))
        if from_date:
            try:
                fd = datetime.strptime(from_date, "%Y-%m-%d")
                query = query.filter(ErrorAuditLog.created_at >= fd)
            except Exception:
                logger.debug(
                    "Invalid from_date format '%s' in error audit logs query, ignoring filter",
                    from_date,
                    exc_info=True,
                )
        if to_date:
            try:
                td = datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)
                query = query.filter(ErrorAuditLog.created_at < td)
            except Exception:
                logger.debug(
                    "Invalid to_date format '%s' in error audit logs query, ignoring filter",
                    to_date,
                    exc_info=True,
                )
        if search:
            query = query.filter(
                db.or_(
                    ErrorAuditLog.message.ilike(f"%{search}%"),
                    ErrorAuditLog.exception_type.ilike(f"%{search}%"),
                    ErrorAuditLog.url.ilike(f"%{search}%"),
                )
            )
        return query.order_by(ErrorAuditLog.created_at.desc())

    @staticmethod
    def get_dropdowns():
        categories = [
            r[0] for r in db.session.query(ErrorAuditLog.category).distinct().order_by(ErrorAuditLog.category).all()
        ]
        levels = [r[0] for r in db.session.query(ErrorAuditLog.level).distinct().order_by(ErrorAuditLog.level).all()]
        return categories, levels

    @staticmethod
    def get_stats():
        return {
            "total": ErrorAuditLog.query.count(),
            "unresolved": ErrorAuditLog.query.filter_by(is_resolved=False).count(),
            "critical": ErrorAuditLog.query.filter_by(level="CRITICAL").count(),
        }

    @staticmethod
    def get_export_payload(
        category="", level="", is_resolved="", fmt="json", *, source="", from_date="", to_date="", search=""
    ):
        query = ErrorAuditService.get_logs_query(
            category, level, is_resolved, source=source, from_date=from_date, to_date=to_date, search=search
        )
        logs = query.all()

        if fmt == "json":
            data = [log.to_dict() for log in logs]
            return (
                json.dumps(data, ensure_ascii=False, indent=2, default=str),
                "application/json",
                "error_audit_logs.json",
            )

        buf = StringIO()
        buf.write("=" * 80 + "\n")
        buf.write("Error Audit Logs Export\n")
        buf.write("Generated: " + datetime.now(UTC).isoformat() + "\n")
        buf.write("Count: " + str(len(logs)) + "\n")
        buf.write("=" * 80 + "\n\n")

        for log in logs:
            buf.write(f"ID:         {log.id}\n")
            buf.write(f"Level:      {log.level}\n")
            buf.write(f"Category:   {log.category}\n")
            buf.write(f"Source:     {log.source}\n")
            buf.write(f"Time:       {log.created_at.isoformat() if log.created_at else '-'}\n")
            buf.write(f"URL:        {log.url or '-'}\n")
            buf.write(f"User:       {log.user_id or '-'} | Tenant: {log.tenant_id or '-'}\n")
            buf.write(f"Resolved:   {'YES' if log.is_resolved else 'NO'}\n")
            buf.write(f"Message:\n  {log.message}\n")
            if log.stack_trace:
                buf.write(f"Stack Trace:\n  {log.stack_trace[:500]}\n")
            if log.request_data:
                buf.write(f"Request Data:\n  {log.request_data}\n")
            buf.write("-" * 80 + "\n\n")

        return (
            buf.getvalue().encode("utf-8"),
            "text/plain; charset=utf-8",
            "error_audit_logs.txt",
        )

    # ── Public API ──────────────────────────────────────────────

    @staticmethod
    def log(
        message: str,
        *,
        category: str = "BACKEND",
        level: str = "ERROR",
        source: str = "unknown",
        exception: BaseException | None = None,
        extra: dict[str, Any] | None = None,
    ) -> int | None:
        """Persist one error record (or bump existing fingerprint)."""
        row_id = ErrorAuditService._persist(
            message=message,
            category=category,
            level=level,
            source=source,
            exception=exception,
            extra=extra,
        )
        try:
            if row_id is None:
                # _persist already logged the underlying exception with
                # exc_info via logger.exception; this marks the failed
                # delivery in the request log as well.
                logger.error("[ErrorAuditLog %s] delivery failed | source=%s", category, source)
            else:
                logger.error(
                    "[ErrorAuditLog %s] %s | source=%s | id=%s",
                    category,
                    message[:200],
                    source,
                    row_id,
                )
        except Exception:
            logger.warning("Failed to log error audit entry to logger", exc_info=True)
        return row_id

    @staticmethod
    def log_with_status(
        message: str,
        *,
        category: str = "BACKEND",
        level: str = "ERROR",
        source: str = "unknown",
        exception: BaseException | None = None,
        extra: dict[str, Any] | None = None,
    ) -> ErrorAuditDelivery:
        """Like :meth:`log`, but never reports a failed write as a success."""
        token = _DELIVERY.set(None)
        try:
            row_id = ErrorAuditService.log(
                message=message,
                category=category,
                level=level,
                source=source,
                exception=exception,
                extra=extra,
            )
            delivery = _DELIVERY.get()
            if delivery is None or delivery.log_id != row_id:
                delivery = ErrorAuditDelivery(row_id, "persisted" if row_id is not None else "failed")
            return delivery
        finally:
            _DELIVERY.reset(token)

    @staticmethod
    def log_exception(
        exc: BaseException,
        *,
        category: str = "BACKEND",
        source: str = "unknown",
        extra: dict[str, Any] | None = None,
    ) -> int | None:
        message = str(exc) or f"{type(exc).__name__} (no message)"
        return ErrorAuditService.log(
            message=message,
            category=category,
            level="ERROR",
            source=source,
            exception=exc,
            extra=extra,
        )

    @staticmethod
    def log_frontend(
        message: str,
        *,
        level: str = "ERROR",
        source: str = "frontend.browser",
        url: str | None = None,
        user_agent: str | None = None,
        stack: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> int | None:
        """Called by the JS-error endpoint (pre-validated payload)."""
        if stack and len(stack) > _MAX_TRACE_LEN:
            stack = stack[:_MAX_TRACE_LEN] + "\n...[truncated]"
        return ErrorAuditService._persist(
            message=message,
            category="FRONTEND",
            level=level,
            source=source,
            url=url,
            user_agent=user_agent,
            stack_trace=stack,
            extra=extra,
        )

    @staticmethod
    def mark_resolved(log_id: int, user_id: int, note: str = "", tenant_id: int | None = None) -> bool:
        """Mark one audit row resolved.

        ``tenant_id`` is optional only for a platform-wide row; when the row
        belongs to a tenant the statement carries that tenant in its WHERE
        clause, because raw SQL is invisible to the ORM tenant guard.
        """
        try:
            sql = text("""
                UPDATE error_audit_logs
                SET is_resolved = true,
                    resolved_at = :now,
                    resolved_by = :user_id,
                    resolution_note = :note
                WHERE id = :log_id
                  AND (:tenant_id IS NULL OR tenant_id = :tenant_id)
                """)
            with db.engine.connect() as conn:
                conn.execute(
                    sql,
                    {
                        "now": datetime.now(UTC),
                        "user_id": user_id,
                        "note": note[:500],
                        "log_id": log_id,
                        "tenant_id": tenant_id,
                    },
                )
                conn.commit()
            return True
        except Exception:
            with contextlib.suppress(Exception):  # pragma: no cover - broken handler
                logger.exception("Error-audit write failed")
            return False

    @staticmethod
    def mark_resolved_with_status(log_id: int, user_id: int, note: str = "", tenant_id: int | None = None):
        """Resolution write with an explicit delivery status."""
        token = _DELIVERY.set(None)
        try:
            ok = ErrorAuditService.mark_resolved(log_id, user_id, note=note, tenant_id=tenant_id)
            delivery = ErrorAuditDelivery(log_id if ok else None, "resolved" if ok else "failed")
            ErrorAuditService._set_delivery(delivery)
            return delivery
        finally:
            _DELIVERY.reset(token)

    # ── Request ID ──────────────────────────────────────────────

    @staticmethod
    def get_or_create_request_id() -> str:
        """Return existing request_id or generate a new UUID-4."""
        if has_request_context():
            rid = getattr(g, "request_id", None)
            if rid:
                return str(rid)
            rid = str(uuid.uuid4())
            g.request_id = rid
            return rid
        return str(uuid.uuid4())

    # ── Internal persistence with dedup ───────────────────────────

    @staticmethod
    def _persist(
        message: str,
        *,
        category: str,
        level: str,
        source: str,
        exception: BaseException | None = None,
        url: str | None = None,
        method: str | None = None,
        user_agent: str | None = None,
        ip_address: str | None = None,
        stack_trace: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> int | None:
        exc_type = type(exception).__name__ if exception else None
        trace: str | None = stack_trace
        if exception and not trace:
            trace_list = traceback.format_exception(type(exception), exception, exception.__traceback__)
            trace = "".join(trace_list)

        from flask import request

        # Request context
        _url = url
        _method = method
        _ua = user_agent
        _ip = ip_address
        if has_request_context() and request:
            _url = _url or request.url[:_MAX_URL_LEN]
            _method = _method or request.method
            _ua = _ua or (request.headers.get("User-Agent", "")[:_MAX_UA_LEN])
            _ip = _ip or (request.headers.get("X-Forwarded-For", request.remote_addr) or "")

        # User / tenant — captured once, on the reporter's first occurrence.
        # A later reporter never overwrites this attribution on a dedup hit.
        user_id = None
        tenant_id = None
        username = None
        try:
            if has_request_context() and getattr(current_user, "is_authenticated", False):
                user_id = int(current_user.get_id())
                tenant_id = getattr(current_user, "tenant_id", None)
                username = getattr(current_user, "username", None)
        except Exception:
            logger.warning(
                "Failed to resolve user/tenant from request context for error audit",
                exc_info=True,
            )

        # Request ID
        request_id = ErrorAuditService.get_or_create_request_id()

        environment = "production"
        app_version = ""
        try:
            environment = current_app.config.get("APP_ENV") or current_app.config.get("FLASK_ENV", "production")
            app_version = current_app.config.get("APP_VERSION", "")
        except Exception:
            logger.warning("Failed to read app config for error audit context", exc_info=True)

        # Sanitize
        request_data = None
        if extra:
            request_data = ErrorAuditService._sanitize_dict(extra)
        elif has_request_context() and request:
            payload: dict[str, Any] = {}
            try:
                if request.is_json:
                    payload = request.get_json(silent=True) or {}
                else:
                    payload = request.form.to_dict() if request.form else {}
            except Exception:  # pragma: no cover - silent get_json/form reads never raise in tests
                logger.warning("Failed to parse request payload for error audit", exc_info=True)
            request_data = ErrorAuditService._sanitize_dict(payload)

        endpoint_path = ""
        try:
            if category == "FRONTEND" and _url:
                endpoint_path = urlparse(_url).path or _url[:200]
            elif has_request_context() and request:
                endpoint_path = request.path or ""
        except Exception:  # pragma: no cover - request proxy failure is defensive only
            logger.debug("Failed to resolve endpoint path for error audit", exc_info=True)

        # Fingerprint
        fingerprint_message = message
        if category == "FRONTEND" and isinstance(request_data, dict):
            fingerprint_message = str(request_data.get("fingerprint_key") or message)
        fingerprint = ErrorAuditService._make_fingerprint(
            category, exc_type or "", source, endpoint_path, fingerprint_message
        )

        stored_message = ErrorAuditService._safe_message(message, exc_type, source)
        occurrence = {
            "at": datetime.now(UTC).isoformat(),
            "message": stored_message,
            "stack_trace": (trace or "")[:_MAX_TRACE_LEN] if trace else None,
            "request_id": request_id,
            "url": (_url or "")[:_MAX_URL_LEN],
            "method": (_method or "")[:10],
            "ip_address": (_ip or "")[:50],
            "user_id": user_id,
            "username": username,
            "tenant_id": tenant_id,
            "level": (level or "ERROR")[:20],
        }
        request_data = {**request_data} if isinstance(request_data, dict) else {}
        request_data = ErrorAuditService._append_occurrence(request_data, occurrence)

        # ── Deduplication check ────────────────────────────────
        # _find_duplicate holds one transaction and the fingerprint's
        # advisory lock for the whole find/bump-or-insert sequence.
        bump_failed = False
        dup_id = ErrorAuditService._find_duplicate(fingerprint)
        if dup_id:
            updated = ErrorAuditService._bump_duplicate(dup_id, stored_message, trace, occurrence=occurrence)
            if updated:
                ErrorAuditService._set_delivery(ErrorAuditDelivery(dup_id, "deduplicated"))
                return dup_id
            # A failed bump must never be reported as a success id.  Discard
            # the broken transaction and insert a fresh row on a new
            # connection; the id returned below is then a real persisted id.
            bump_failed = True
            ErrorAuditService._release_lease()

        # ── Fresh INSERT (same locked connection when available) ─
        sql = text("""
            INSERT INTO error_audit_logs (
                fingerprint, occurrence_count, first_seen_at, last_seen_at,
                level, category, source, message, exception_type,
                stack_trace, request_id, url, method, ip_address, user_agent,
                environment, app_version, user_id, username, tenant_id, request_data,
                is_resolved, created_at
            ) VALUES (
                :fingerprint, 1, :now, :now,
                :level, :category, :source, :message, :exception_type,
                :stack_trace, :request_id, :url, :method, :ip_address, :user_agent,
                :environment, :app_version, :user_id, :username, :tenant_id, :request_data,
                false, :now
            ) RETURNING id
            """)

        params = {
            "fingerprint": fingerprint,
            "level": (level or "ERROR")[:20],
            "category": (category or "BACKEND")[:30],
            "source": (source or "unknown")[:100],
            "message": stored_message,
            "exception_type": (exc_type or "")[:200],
            "stack_trace": (trace or "")[:_MAX_TRACE_LEN],
            "request_id": request_id,
            "url": (_url or "")[:_MAX_URL_LEN],
            "method": (_method or "")[:10],
            "ip_address": (_ip or "")[:50],
            "user_agent": (_ua or "")[:_MAX_UA_LEN],
            "environment": environment[:20],
            "app_version": (app_version or "")[:30],
            "user_id": user_id,
            "username": (username or "")[:100] if username else None,
            "tenant_id": tenant_id,
            "request_data": json.dumps(request_data, ensure_ascii=False, default=str),
            "now": datetime.now(UTC),
        }

        lease = _LEASE.get()
        use_lease = lease is not None and lease.fingerprint == fingerprint and lease.dup_id is None
        ctx = lease.ctx if use_lease and lease is not None else None
        conn = lease.conn if use_lease and lease is not None else None
        if use_lease:
            # The advisory lock is already held by this connection; reusing
            # it is what makes find/bump/insert one atomic decision.
            _LEASE.set(None)
        try:
            if conn is None:
                ErrorAuditService._release_lease()
                ctx = db.engine.connect()
                conn = ctx.__enter__()
            result = conn.execute(sql, params)
            conn.commit()
            row = result.fetchone()
            row_id = row[0] if row else None
            ErrorAuditService._set_delivery(
                ErrorAuditDelivery(
                    row_id,
                    "recovered_after_bump_failure" if bump_failed else "persisted",
                )
            )
            return row_id
        except Exception as engine_exc:
            # Only this service's isolated connection is rolled back; the
            # caller's db.session transaction is never touched.
            if conn is not None:
                ErrorAuditService._best_effort_cleanup(
                    conn.rollback, "Failed to roll back error-audit insert connection"
                )
            # exc_info is mandatory: a swallowed error write must never be
            # indistinguishable from a successful one in the request logs.
            with contextlib.suppress(Exception):  # a broken log handler must not mask the DB failure
                logger.exception("Error-audit insert failed")
            try:
                import sys

                sys.stderr.write(f"[ERROR_AUDIT_FALLBACK] {category} | {message[:200]} | engine_error={engine_exc}\n")
            except Exception:
                logger.warning("Failed to write error audit fallback to stderr", exc_info=True)
            ErrorAuditService._set_delivery(ErrorAuditDelivery(None, "failed", str(engine_exc)[:500]))
            return None
        finally:
            ErrorAuditService._release_lease()
            if ctx is not None:
                ErrorAuditService._best_effort_cleanup(
                    lambda: ctx.__exit__(None, None, None), "Failed to close error-audit insert context"
                )
            if conn is not None:
                ErrorAuditService._best_effort_cleanup(conn.close, "Failed to close error-audit insert connection")

    # ── Deduplication helpers ─────────────────────────────────────

    @staticmethod
    def _make_fingerprint(
        category: str,
        exc_type: str,
        source: str,
        endpoint: str,
        message: str = "",
    ) -> str:
        message_key = " ".join((message or "").split())[:160]
        raw = f"{category}::{exc_type}::{source}::{endpoint}::{message_key}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def _find_duplicate(fingerprint: str) -> int | None:
        """Lock the fingerprint and look for a row inside the dedup window.

        A transaction-scoped advisory lock is used because the schema has no
        ``bucket_start`` column and no unique constraint, and adding either
        would need a migration.  Every reporter of the same fingerprint
        therefore serialises on this lock from here through the bump or the
        fresh insert.
        """
        ErrorAuditService._release_lease()
        ctx = None
        conn = None
        try:
            cutoff = datetime.now(UTC) - timedelta(minutes=_DEDUP_WINDOW_MINUTES)
            ctx = db.engine.connect()
            conn = ctx.__enter__()
            _LEASE.set(_DedupLease(conn=conn, ctx=ctx, fingerprint=fingerprint, dup_id=None))
            if db.engine.dialect.name == "postgresql":
                conn.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": ErrorAuditService._advisory_lock_key(fingerprint)},
                )
            sql = text("""
                SELECT id FROM error_audit_logs
                WHERE fingerprint = :fp
                  AND is_resolved = false
                  AND last_seen_at > :cutoff
                ORDER BY last_seen_at DESC
                LIMIT 1
                FOR UPDATE
                """)
            row = conn.execute(sql, {"fp": fingerprint, "cutoff": cutoff}).fetchone()
            dup_id = row[0] if row else None
            _LEASE.set(_DedupLease(conn=conn, ctx=ctx, fingerprint=fingerprint, dup_id=dup_id))
            return dup_id
        except Exception:
            with contextlib.suppress(Exception):  # pragma: no cover - broken handler
                logger.exception("Error-audit occurrence query failed")
            ErrorAuditService._release_lease()
            if conn is not None and _LEASE.get() is None:
                ErrorAuditService._best_effort_cleanup(conn.close, "Failed to close error-audit dedup connection")
            return None

    @staticmethod
    def _bump_duplicate(
        log_id: int,
        new_message: str,
        new_trace: str | None,
        *,
        occurrence: dict[str, Any] | None = None,
    ) -> bool:
        """Increment a dedup row without changing its original attribution.

        ``user_id``, ``tenant_id`` and ``username`` are deliberately absent
        from the UPDATE: the first reporter owns them forever.  The bounded
        per-occurrence history and its overflow counter live in the existing
        ``request_data`` JSON column.
        """
        lease = _LEASE.get()
        if lease is not None and lease.dup_id != log_id:
            ErrorAuditService._release_lease()
            lease = None
        ctx = lease.ctx if lease is not None else None
        conn = lease.conn if lease is not None else None
        active_conn: Any = conn
        try:
            if lease is None:
                ctx = db.engine.connect()
                active_conn = ctx.__enter__()
                # Standalone callers have no fingerprint lock, so lock the row.
                active_conn.execute(
                    text("SELECT id FROM error_audit_logs WHERE id = :log_id FOR UPDATE"),
                    {"log_id": log_id},
                )
            _LEASE.set(None)
            current = active_conn.execute(
                text("SELECT request_data FROM error_audit_logs WHERE id = :log_id"),
                {"log_id": log_id},
            ).fetchone()
            raw_data = current[0] if current else None
            # psycopg2 already decodes a JSON column into a dict; a plain
            # string/bytes happens with other drivers or mocked results.
            if isinstance(raw_data, dict):
                data = dict(raw_data)
            else:
                try:
                    data = json.loads(raw_data) if raw_data else {}
                except (TypeError, ValueError):
                    data = {}
            if not isinstance(data, dict):
                data = {}
            if occurrence is not None:
                data = ErrorAuditService._append_occurrence(data, occurrence)
            sql = text("""
                UPDATE error_audit_logs
                SET occurrence_count = occurrence_count + 1,
                    last_seen_at = :now,
                    message = :message,
                    stack_trace = COALESCE(:stack_trace, stack_trace),
                    request_data = :request_data
                WHERE id = :log_id
                """)
            active_conn.execute(
                sql,
                {
                    "now": datetime.now(UTC),
                    "message": (new_message or "")[:_MAX_MESSAGE_LEN],
                    "stack_trace": ((new_trace or "")[:_MAX_TRACE_LEN] if new_trace else None),
                    "request_data": json.dumps(data, ensure_ascii=False, default=str),
                    "log_id": log_id,
                },
            )
            active_conn.commit()
            return True
        except Exception:
            # Aborted transaction on this service's own connection; never the
            # caller's db.session.
            ErrorAuditService._best_effort_cleanup(
                lambda: active_conn.rollback(), "Failed to roll back error-audit bump connection"
            )
            with contextlib.suppress(Exception):  # pragma: no cover - broken handler
                logger.exception("Error-audit write failed")
            return False
        finally:
            if ctx is not None:
                ErrorAuditService._best_effort_cleanup(
                    lambda: ctx.__exit__(None, None, None), "Failed to close error-audit bump context"
                )
            if conn is not None:
                ErrorAuditService._best_effort_cleanup(conn.close, "Failed to close error-audit bump connection")

    # ── Sanitization helpers ──────────────────────────────────────

    # Extended secret patterns to catch values that contain secrets
    _SECRET_VALUE_PATTERNS = [
        r"sk_[a-zA-Z0-9]{24,}",  # Stripe secret keys
        r"pk_[a-zA-Z0-9]{24,}",  # Stripe publishable keys
        r"sk_live_[a-zA-Z0-9]{24,}",  # Stripe live keys
        r"sk_test_[a-zA-Z0-9]{24,}",  # Stripe test keys
        r"rk_live_[a-zA-Z0-9]{24,}",  # Stripe restricted keys
        r"rk_test_[a-zA-Z0-9]{24,}",  # Stripe test restricted keys
        r"gh[pousr]_[a-zA-Z0-9]{36,}",  # GitHub tokens
        r"ghu_[a-zA-Z0-9]{36,}",  # GitHub user tokens
        r"gho_[a-zA-Z0-9]{36,}",  # GitHub OAuth tokens
        r"ghs_[a-zA-Z0-9]{36,}",  # GitHub server tokens
        r"ghr_[a-zA-Z0-9]{36,}",  # GitHub refresh tokens
        r"AIza[0-9A-Za-z_-]{35}",  # Google API keys
        r"ya29\.[a-zA-Z0-9_-]{30,}",  # Google OAuth tokens
        r"ya29\.[a-zA-Z0-9_-]{30,}",  # Google OAuth tokens (alt)
        r"xox[baprs]-[0-9]{11}-[0-9]{11}-[a-zA-Z0-9]{24}",  # Slack tokens
        r"xox[baprs]-[0-9]{12}-[0-9]{12}-[a-zA-Z0-9]{24}",  # Slack tokens (new)
        r"xapp-[0-9]{12}-[a-zA-Z0-9]{24}",  # Slack app tokens
        r"sk-[a-zA-Z0-9]{48}",  # AI provider API keys
        r"sk-ant-[a-zA-Z0-9_-]{95,}",  # AI provider API keys (long form)
        r"Bearer\s+[a-zA-Z0-9._-]{20,}",  # Bearer tokens
        r"Basic\s+[a-zA-Z0-9+/=]{20,}",  # Basic auth
        r"[a-zA-Z0-9+/]{20,}={0,2}",  # Base64 encoded secrets (generic)
    ]

    @staticmethod
    def _contains_secret_value(value: str) -> bool:
        """Check if a string value contains patterns that look like secrets."""
        if not isinstance(value, str):
            return False
        return any(re.search(pattern, value, re.IGNORECASE) for pattern in ErrorAuditService._SECRET_VALUE_PATTERNS)

    # ── Sanitization helpers ──────────────────────────────────────

    @staticmethod
    def _sanitize_dict(data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            return {}
        clean: dict[str, Any] = {}
        for key, value in data.items():
            k_lower = str(key).lower()
            # Check for secret keys
            if any(sk in k_lower for sk in _SECRET_KEYS):
                clean[key] = "***REDACTED***"
                continue
            # Check for sensitive headers
            if any(
                h in k_lower
                for h in (
                    "authorization",
                    "cookie",
                    "set-cookie",
                    "x-csrf-token",
                    "x-xsrf-token",
                    "x-csrf-token",
                    "x-requested-with",
                )
            ):
                clean[key] = "***REDACTED***"
                continue
            try:
                tname = type(value).__name__
            except Exception:  # pragma: no cover - type()/.__name__ is not raisable for live objects
                tname = ""
            if tname == "Undefined":
                clean[key] = None
                continue
            if isinstance(value, dict):
                clean[key] = ErrorAuditService._sanitize_dict(value)
                continue
            if isinstance(value, list):
                clean[key] = [
                    (
                        ErrorAuditService._sanitize_dict(v)
                        if isinstance(v, dict)
                        else (None if type(v).__name__ == "Undefined" else v)
                    )
                    for v in value
                ]
                continue
            # Check for secret patterns in string values
            if isinstance(value, str) and ErrorAuditService._contains_secret_value(value):
                clean[key] = "***REDACTED***"
                continue
            clean[key] = value
        return clean
