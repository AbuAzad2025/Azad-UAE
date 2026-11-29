"""Durable, transaction-safe real-time accounting listeners.

The previous implementation had three defects:

* mapper handlers read through ``db.session`` (``count()``, ``Session.get``,
  ``GLAccount.get_balance()`` and lazy relationships) *during* the ORM flush,
  re-entering the session while it was mid-flush;
* every failure was swallowed by ``print()``, so a lost event left no trace;
* ``accounting_event_stream`` lived only in process memory, so after a restart
  the SSE endpoints stayed empty forever.

Current contract
----------------
* A mapper event never reads through ``db.session``. It builds a JSON payload
  from the flushed object's own columns and writes one ``audit_logs`` row with
  the mapper-event ``connection`` -- the same transaction, so a rollback
  removes the event together with the business work it describes.
* :func:`setup_listeners` registers an explicit ``after_commit`` listener. It
  reads the durable rows back, emits them to ``accounting_event_stream`` and
  derives the notification / statistics / balance projections *after* commit.
* Nothing is printed. Unexpected failures are logged with ``exc_info=True``.
  A durable-write failure is re-raised: committing the business change without
  its event would be a silent loss, so the caller must roll back instead.
  External delivery (stream listeners) stays best-effort.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from flask import g, has_request_context
from flask_babel import gettext
from flask_login import current_user
from sqlalchemy import event, func, insert, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import NoInspectionAvailable

from extensions import db
from models.advanced_accounting import AdvancedExpense
from models.audit import AuditLog
from models.cheque import Cheque
from models.gl import GLAccount, GLJournalEntry, GLJournalLine
from utils.tenanting import apply_tenant_scope

logger = logging.getLogger(__name__)

# AuditLog has no dedicated outbox table yet; a pinned action keeps our rows
# distinguishable from ordinary audit entries without a migration.
REALTIME_EVENT_ACTION = "realtime_accounting_event"
_PERSISTED_FETCH_LIMIT = 200
_STREAM_LIMIT = 1000
_HIGH_BALANCE_THRESHOLD = Decimal("100000")

# Last audit_logs.id already emitted by the after_commit dispatcher. A module
# level cursor is safe here: after_commit only ever runs on a committed row, so
# a rolled back write can never advance it.
_last_seen_event_id = 0

# Set only by a successful durable INSERT. Without it the after_commit hook is
# a no-op, so an ordinary commit in an unrelated request pays no query at all.
_has_pending_durable_events = False


def _number(value):
    """JSON-safe decimal conversion; never let a Decimal reach json.dumps."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _stamp(value):
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else None


def _loaded_attr(obj, name, default=None):
    """Read a relationship only when it is already in the identity map.

    Touching an unloaded relationship inside a flush event would issue a SELECT
    through ``db.session``. Returning the default defers the enrichment to the
    after-commit projection, where a read is safe.
    """
    try:
        if name in sa_inspect(obj).unloaded:
            return default
    except NoInspectionAvailable:
        # Plain objects (unit tests, ad-hoc callers) have no SQLAlchemy state.
        pass
    return getattr(obj, name, default)


def _attribution(target):
    """Resolve (tenant_id, user_id) without a database read.

    The flushed object carries both on every model listened to here. Request
    attribution is used only as a fallback, and reads ``g`` / the login session
    id rather than loading ``current_user`` through the user loader.
    """
    tenant_id = getattr(target, "tenant_id", None)
    user_id = getattr(target, "created_by", None) or getattr(target, "user_id", None)
    if has_request_context():
        if tenant_id is None:
            tenant_id = getattr(g, "active_tenant_id", None)
        if user_id is None:
            raw = current_user.get_id()
            try:
                user_id = int(raw) if raw is not None else None
            except (TypeError, ValueError):
                user_id = None
    return tenant_id, user_id


@contextmanager
def _durable_event(event_type):
    """Log loudly and re-raise when a durable event cannot be written."""
    try:
        yield
    except Exception:
        logger.warning("Failed to persist durable accounting event %s", event_type, exc_info=True)
        raise


def _write_outbox(event_type, payload, *, connection, target=None):
    """INSERT one outbox row on the caller's connection (same transaction).

    ``connection`` is the mapper-event connection supplied by SQLAlchemy during
    a flush. It is deliberately required: using ``db.session`` here would
    re-enter the session while it is flushing, which is the defect being fixed.
    """
    if connection is None:
        raise ValueError("a mapper-event connection is required for a durable event")
    tenant_id, user_id = _attribution(target)
    changes = {
        "schema": 1,
        "event_key": uuid4().hex,
        "event_type": event_type,
        "payload": payload,
    }
    record_id = getattr(target, "id", None)
    values = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "action": REALTIME_EVENT_ACTION,
        "table_name": event_type[:50],
        "record_id": record_id if isinstance(record_id, int) else None,
        "changes": json.dumps(changes, ensure_ascii=False, default=str),
        "created_at": datetime.now(UTC),
    }
    connection.execute(insert(AuditLog.__table__).values(**values))
    global _has_pending_durable_events
    _has_pending_durable_events = True
    return changes["event_key"]


def _decode_changes(raw):
    """AuditLog.changes is JSON; older writers stored a JSON string in it."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    return raw if isinstance(raw, dict) else {}


def _describe(event_type, data):
    labels = {
        "journal_entry_created": gettext("قيد جديد"),
        "journal_entry_updated": gettext("تحديث قيد"),
        "journal_line_created": gettext("سطر قيد جديد"),
        "account_updated": gettext("تحديث حساب"),
        "account_balance_updated": gettext("تحديث رصيد حساب"),
        "expense_created": gettext("مصروف جديد"),
        "cheque_updated": gettext("تحديث شيك"),
        "accounting_statistics": gettext("إحصائيات محاسبية"),
        "notification": gettext("إشعار"),
    }
    specific = data.get("description")
    return specific or labels.get(event_type, event_type)


class RealTimeAccountingListeners:
    """مستمعات لحظية للأحداث المحاسبية"""

    _listeners_registered = False

    @staticmethod
    def setup_listeners():
        """Register mapper + post-commit listeners (idempotent).

        Registration is still triggered at module import because
        ``routes/advanced_ledger.py`` imports ``accounting_event_stream`` as its
        only wiring point and no app-factory hook calls this method. It is
        guarded twice -- by ``_listeners_registered`` and by ``event.contains``
        for each stable handler -- so a reload or a second import cannot add a
        duplicate listener. The post-commit dispatch is registered *here*, by
        an explicit call, never by a module-level decorator side effect.
        """
        if RealTimeAccountingListeners._listeners_registered:
            return

        registrations = (
            (GLJournalEntry, "after_insert", _journal_entry_created),
            (GLJournalEntry, "after_update", _journal_entry_updated),
            (GLJournalLine, "after_insert", _journal_line_created),
            (GLAccount, "after_update", _account_updated),
            (AdvancedExpense, "after_insert", _expense_created),
            (Cheque, "after_update", _cheque_updated),
            (db.session, "after_commit", _after_commit_dispatch),
            (db.session, "after_rollback", _discard_pending_events),
        )
        for target, name, handler in registrations:
            if not event.contains(target, name, handler):
                event.listen(target, name, handler)
        RealTimeAccountingListeners._listeners_registered = True

    @staticmethod
    def _on_journal_entry_created(entry, connection):
        """Persist a durable journal-entry-created event."""
        with _durable_event("journal_entry_created"):
            payload = {
                "entry_id": entry.id,
                "entry_number": entry.entry_number,
                "description": entry.description,
                "amount": _number(entry.total_debit),
                "type": entry.entry_type,
                "date": _stamp(entry.entry_date),
            }
            return _write_outbox("journal_entry_created", payload, connection=connection, target=entry)

    @staticmethod
    def _on_journal_entry_updated(entry, connection):
        """Persist a durable journal-entry-updated event."""
        with _durable_event("journal_entry_updated"):
            payload = {
                "entry_id": entry.id,
                "entry_number": entry.entry_number,
                "is_posted": bool(entry.is_posted),
                "is_reversed": bool(entry.is_reversed),
                "updated_at": _stamp(entry.updated_at),
            }
            return _write_outbox("journal_entry_updated", payload, connection=connection, target=entry)

    @staticmethod
    def _on_journal_line_created(line, connection):
        """Persist a durable journal-line event; enrich the account post-commit."""
        with _durable_event("journal_line_created"):
            account = _loaded_attr(line, "account")
            payload = {
                "line_id": line.id,
                "entry_id": line.entry_id,
                "account_id": line.account_id,
                "account_code": account.code
                if account is not None
                else (str(line.account_id) if line.account_id else "Unknown"),
                "account_name": account.full_name if account is not None else "Unknown",
                "debit": _number(line.debit or 0),
                "credit": _number(line.credit or 0),
                "description": line.description or "",
            }
            return _write_outbox("journal_line_created", payload, connection=connection, target=line)

    @staticmethod
    def _on_account_updated(account, connection):
        """Persist account attributes; the balance is projected after commit."""
        with _durable_event("account_updated"):
            payload = {
                "account_id": account.id,
                "account_code": account.code,
                "account_name": account.full_name,
                "needs_balance_projection": True,
                "updated_at": _stamp(account.updated_at),
            }
            return _write_outbox("account_updated", payload, connection=connection, target=account)

    @staticmethod
    def _on_expense_created(expense, connection):
        """Persist an advanced-expense event from columns only."""
        with _durable_event("expense_created"):
            category = _loaded_attr(expense, "category")
            payload = {
                "expense_id": expense.id,
                "expense_number": expense.expense_number,
                "description": expense.description_ar,
                "amount": _number(expense.amount_aed),
                "category_id": expense.category_id,
                "category": category.name_ar if category is not None else None,
                "approval_limit": _number(category.approval_limit) if category is not None else None,
                "tax_amount": _number(expense.tax_amount),
                "customs_amount": _number(expense.customs_amount),
                "requires_approval": bool(expense.requires_approval),
            }
            return _write_outbox("expense_created", payload, connection=connection, target=expense)

    @staticmethod
    def _on_cheque_updated(cheque, connection):
        """Persist a cheque-status event from columns only."""
        with _durable_event("cheque_updated"):
            payload = {
                "cheque_id": cheque.id,
                "cheque_number": cheque.cheque_bank_number,
                "status": cheque.status,
                "amount": _number(cheque.amount_aed),
                "type": cheque.cheque_type,
                "updated_at": _stamp(cheque.updated_at),
            }
            return _write_outbox("cheque_updated", payload, connection=connection, target=cheque)

    @staticmethod
    def _project_statistics(session):
        """Post-commit statistics projection (a DB read is safe here)."""
        try:
            total = session.execute(select(func.count()).select_from(GLJournalEntry)).scalar_one()
            posted = session.execute(
                select(func.count()).select_from(GLJournalEntry).where(GLJournalEntry.is_posted.is_(True))
            ).scalar_one()
            reversed_count = session.execute(
                select(func.count()).select_from(GLJournalEntry).where(GLJournalEntry.is_reversed.is_(True))
            ).scalar_one()
        except Exception:
            logger.warning("Failed to project accounting statistics", exc_info=True)
            return
        accounting_event_stream.emit_event(
            "accounting_statistics",
            {
                "total_entries": int(total or 0),
                "posted_entries": int(posted or 0),
                "reversed_entries": int(reversed_count or 0),
                "pending_entries": int(total or 0) - int(posted or 0),
                "updated_at": datetime.now(UTC).isoformat(),
            },
        )

    @staticmethod
    def _project_account_balance(session, account_id, tenant_id):
        """Post-commit balance projection, including the high-balance warning."""
        try:
            stmt = (
                select(func.coalesce(func.sum(GLJournalLine.debit - GLJournalLine.credit), Decimal("0")))
                .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
                .where(GLJournalLine.account_id == account_id, GLJournalEntry.status == "posted")
            )
            if tenant_id is not None:
                stmt = stmt.where(GLJournalEntry.tenant_id == tenant_id)
            balance = Decimal(str(session.execute(stmt).scalar_one() or 0))
        except Exception:
            logger.warning("Failed to project account balance for account %s", account_id, exc_info=True)
            return
        accounting_event_stream.emit_event(
            "account_balance_updated",
            {
                "account_id": account_id,
                "tenant_id": tenant_id,
                "new_balance": _number(balance),
            },
        )
        if abs(balance) > _HIGH_BALANCE_THRESHOLD:
            RealTimeAccountingListeners._send_notification(
                gettext("رصيد عالي"),
                gettext("رصيد حساب %s عالي") % account_id,
                "warning",
            )

    @staticmethod
    def _send_notification(title, message, level="info"):
        """Delivery is best-effort: a notification event, never a bare print."""
        try:
            accounting_event_stream.emit_event(
                "notification",
                {"title": title, "message": message, "level": level, "description": title},
            )
        except Exception:
            logger.warning("Failed to deliver accounting notification", exc_info=True)


# Stable, module-level mapper adapters: they let ``event.contains`` prove that
# setup_listeners() never adds a duplicate. Each passes the flush connection so
# no handler needs ``db.session``.
def _journal_entry_created(mapper, connection, target):
    RealTimeAccountingListeners._on_journal_entry_created(target, connection)


def _journal_entry_updated(mapper, connection, target):
    RealTimeAccountingListeners._on_journal_entry_updated(target, connection)


def _journal_line_created(mapper, connection, target):
    RealTimeAccountingListeners._on_journal_line_created(target, connection)


def _account_updated(mapper, connection, target):
    RealTimeAccountingListeners._on_account_updated(target, connection)


def _expense_created(mapper, connection, target):
    RealTimeAccountingListeners._on_expense_created(target, connection)


def _cheque_updated(mapper, connection, target):
    RealTimeAccountingListeners._on_cheque_updated(target, connection)


def _discard_pending_events(session):
    """A rollback never dispatched anything; nothing to clear, but the hook is
    explicit so a future in-memory queue cannot forget it."""
    return None


def _derive_notifications(event_type, data):
    if event_type == "journal_entry_created":
        RealTimeAccountingListeners._send_notification(
            gettext("قيد جديد"),
            gettext("تم إنشاء قيد جديد رقم %s") % (data.get("entry_number") or ""),
            "success",
        )
    elif event_type == "journal_entry_updated":
        if data.get("is_posted"):
            RealTimeAccountingListeners._send_notification(
                gettext("قيد مرحل"),
                gettext("تم ترحيل القيد رقم %s") % (data.get("entry_number") or ""),
                "info",
            )
        elif data.get("is_reversed"):
            RealTimeAccountingListeners._send_notification(
                gettext("قيد معكوس"),
                gettext("تم عكس القيد رقم %s") % (data.get("entry_number") or ""),
                "warning",
            )
    elif event_type == "expense_created":
        RealTimeAccountingListeners._send_notification(
            gettext("مصروف جديد"),
            gettext("تم إنشاء مصروف جديد رقم %s") % (data.get("expense_number") or ""),
            "info",
        )
        if data.get("requires_approval"):
            RealTimeAccountingListeners._send_notification(
                gettext("موافقة مطلوبة"),
                gettext("مصروف رقم %s يحتاج موافقة") % (data.get("expense_number") or ""),
                "warning",
            )
    elif event_type == "cheque_updated":
        messages = {
            "received": gettext("تم استلام شيك وارد"),
            "issued": gettext("تم إصدار شيك صادر"),
            "cleared": gettext("تم صرف شيك"),
            "bounced": gettext("شيك مرتد"),
        }
        title = messages.get(data.get("status"))
        if title:
            level = (
                "success"
                if data.get("status") == "cleared"
                else "warning"
                if data.get("status") == "bounced"
                else "info"
            )
            RealTimeAccountingListeners._send_notification(
                title,
                gettext("شيك رقم %s") % (data.get("cheque_number") or ""),
                level,
            )


def _pending_rows(session):
    """Read durable events not yet dispatched (or seed on first call)."""
    global _last_seen_event_id
    first = _last_seen_event_id == 0
    stmt = select(AuditLog).where(AuditLog.action == REALTIME_EVENT_ACTION)
    if first:
        stmt = stmt.order_by(AuditLog.id.desc()).limit(_PERSISTED_FETCH_LIMIT)
    else:
        stmt = stmt.where(AuditLog.id > _last_seen_event_id).order_by(AuditLog.id)
    rows = list(session.execute(stmt).scalars())
    if rows:
        _last_seen_event_id = max(_last_seen_event_id, max(row.id for row in rows))
    return rows[::-1] if first else rows


def _after_commit_dispatch(session):
    """Dispatch durable events to the in-memory stream after the commit.

    The session passed by ``after_commit`` is in the committed state and must
    not issue further SQL (SQLAlchemy raises InvalidRequestError). Open a
    short-lived scoped session via the same engine instead, so the durable
    rows are read with a fresh transaction. The ORM objects are copied into
    plain dicts before the session closes.
    """
    global _has_pending_durable_events
    if not _has_pending_durable_events:
        return
    try:
        from sqlalchemy.orm import Session as SASession

        # In production `session.bind` is the configured engine. Tests may
        # pass a lightweight session double without one; fall back to the
        # Flask-SQLAlchemy engine so the fresh session is never unbound.
        bind = getattr(session, "bind", None) or db.engine
        dispatch_session = SASession(bind=bind)
        try:
            dispatch_rows = _pending_rows(dispatch_session)
            # Detach the values we need before closing the fresh session.
            rows = [
                {
                    "id": row.id,
                    "tenant_id": row.tenant_id,
                    "user_id": row.user_id,
                    "action": row.action,
                    "table_name": row.table_name,
                    "changes": row.changes,
                }
                for row in dispatch_rows
            ]
        finally:
            dispatch_session.close()
    except Exception:
        logger.warning("Failed to dispatch persisted accounting events", exc_info=True)
        return
    _has_pending_durable_events = False
    for row in rows:
        try:
            changes = _decode_changes(row["changes"])
            event_type = changes.get("event_type") or row["table_name"] or row["action"]
            data = dict(changes.get("payload") or {})
            data.update(
                {
                    "tenant_id": row["tenant_id"],
                    "user_id": row["user_id"],
                    "entry_id": data.get("entry_id"),
                    "created_by": row["user_id"],
                    "description": _describe(event_type, data),
                }
            )
            accounting_event_stream.emit_event(
                event_type,
                data,
                audit_id=row["id"],
                event_key=changes.get("event_key"),
                created_at=data.get("created_at"),
            )
            _derive_notifications(event_type, data)
        except Exception:
            # External delivery stays best-effort; the durable row already exists.
            logger.warning("Failed to emit persisted accounting event", exc_info=True)
    if rows:
        # Projections also need a fresh session — the committing session is
        # unusable after after_commit. Use another short-lived session.
        try:
            projection_session = SASession(bind=getattr(session, "bind", None) or db.engine)
            try:
                RealTimeAccountingListeners._project_statistics(projection_session)
                for row in rows:
                    data = dict(_decode_changes(row["changes"]).get("payload") or {})
                    account_id = data.get("account_id")
                    if account_id is not None and (
                        row["table_name"] in {"journal_line_created", "account_updated", "account_balance_updated"}
                    ):
                        RealTimeAccountingListeners._project_account_balance(
                            projection_session, account_id, row["tenant_id"]
                        )
            finally:
                projection_session.close()
        except Exception:
            logger.warning("Failed to project persisted accounting events", exc_info=True)


class AccountingEventStream:
    """تيار الأحداث المحاسبية — backed by durable ``audit_logs`` rows."""

    def __init__(self):
        self.listeners = []
        self.events = []

    def add_listener(self, callback):
        """إضافة مستمع للأحداث"""
        self.listeners.append(callback)

    def emit_event(self, event_type, data, *, audit_id=None, event_key=None, created_at=None):
        """إرسال حدث لجميع المستمعين (external delivery is best-effort)."""
        now = datetime.now(UTC)
        stamp = created_at or now
        event = {
            "id": audit_id or len(self.events) + 1,
            "audit_id": audit_id,
            "event_key": event_key,
            "timestamp": stamp.isoformat() if hasattr(stamp, "isoformat") else str(stamp),
            "created_at": stamp,
            "type": event_type,
            "event_type": event_type,
            "data": data,
            "description": data.get("description") or "",
            "user": None,
            "journal_entry_id": data.get("entry_id"),
            "tenant_id": data.get("tenant_id"),
            "user_id": data.get("user_id"),
            "level": data.get("level"),
        }
        self.events.append(event)
        if len(self.events) > _STREAM_LIMIT:
            del self.events[:-_STREAM_LIMIT]
        for listener in self.listeners:
            try:
                listener(event)
            except Exception:
                logger.warning("Accounting event stream listener failed", exc_info=True)
        return event

    def _visible(self, events):
        """Never serve another tenant's events through the SSE endpoints."""
        from utils.tenanting import get_active_tenant_id

        try:
            tid = get_active_tenant_id()
        except Exception:
            logger.warning("Could not resolve active tenant for accounting events", exc_info=True)
            return events
        if tid is None:
            return events
        return [e for e in events if e.get("tenant_id") in (None, tid)]

    @staticmethod
    def _row_to_event(row):
        changes = _decode_changes(row.changes)
        payload = dict(changes.get("payload") or {})
        event_type = changes.get("event_type") or row.table_name or row.action
        payload.update(
            {
                "tenant_id": row.tenant_id,
                "user_id": row.user_id,
                "entry_id": payload.get("entry_id"),
                "description": payload.get("description") or _describe(event_type, payload),
            }
        )
        stamp = row.created_at
        return {
            "id": row.id,
            "audit_id": row.id,
            "event_key": changes.get("event_key"),
            "timestamp": stamp.isoformat() if hasattr(stamp, "isoformat") else None,
            "created_at": stamp,
            "type": event_type,
            "event_type": event_type,
            "data": payload,
            "description": payload["description"],
            "user": None,
            "journal_entry_id": payload.get("entry_id"),
            "tenant_id": row.tenant_id,
            "user_id": row.user_id,
        }

    def _persisted_events(self, limit):
        """Hydrate from persisted events so a restart does not empty the SSE."""
        try:
            query = apply_tenant_scope(AuditLog.query, AuditLog)
            rows = (
                query.filter(AuditLog.action == REALTIME_EVENT_ACTION).order_by(AuditLog.id.desc()).limit(limit).all()
            )
        except Exception:
            logger.warning("Failed to load persisted accounting events", exc_info=True)
            return []
        return [self._row_to_event(row) for row in rows]

    def get_recent_events(self, limit=50):
        """الحصول على الأحداث الأخيرة (persisted + undispatched in-memory)."""
        try:
            limit = max(int(limit or 0), 0)
        except (TypeError, ValueError):
            limit = 0
        if not limit:
            return []
        memory = list(reversed(self.events))
        keys = {event.get("event_key") for event in memory if event.get("event_key")}
        combined = list(memory)
        for persisted in self._persisted_events(max(limit, _PERSISTED_FETCH_LIMIT)):
            if persisted.get("event_key") not in keys:
                combined.append(persisted)
        # A single audit row can arrive both from after_commit dispatch and
        # from the persisted read; keep exactly one copy per audit id.
        seen_audit_ids: set[int] = set()
        deduped = []
        for combined_event in combined:
            audit_id = combined_event.get("audit_id")
            if audit_id is not None:
                if audit_id in seen_audit_ids:
                    continue
                seen_audit_ids.add(audit_id)
            deduped.append(combined_event)
        visible = self._visible(deduped)
        visible.sort(key=lambda event: str(event.get("timestamp") or ""), reverse=True)
        return visible[:limit]

    def get_events_by_type(self, event_type):
        """الحصول على الأحداث حسب النوع"""
        return [event for event in self.get_recent_events(_PERSISTED_FETCH_LIMIT) if event["type"] == event_type]


# تيار الأحداث العام
accounting_event_stream = AccountingEventStream()

# See setup_listeners() for why import-time registration remains, and for the
# duplicate-registration guard. Every call is explicit and idempotent.
RealTimeAccountingListeners.setup_listeners()
