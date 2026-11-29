"""
Notification Service - خدمة الإشعارات
إرسال إشعارات فورية للمستخدمين

Durability model (Wave 4C / T-20 / F-08)
----------------------------------------
``AuditLog`` rows are the durable source of truth. There is no notifications
table, so every notification is persisted as an ``audit_logs`` row carrying
``tenant_id``/``user_id`` on the columns and ``type``/``title``/``payload`` in
the JSON ``changes`` column. The row's primary key is the notification's stable
id: it comes from the database sequence and does not restart when a worker is
replaced. The class-level ``_notifications`` list is only a per-process
projection (a live-view cache); it is never authoritative. Reads go back to
the persisted rows through a tenant-scoped query so the owner panel and the
vault API survive a process restart and never leak another tenant's rows.

Delivery status is explicit. The durable ``audit`` write is strict: a failure
is logged with ``exc_info`` and returned as ``delivery_status="failed"`` rather
than being swallowed. Only external transports (email/push/sms) are
best-effort.
"""

import json
import logging
from datetime import UTC, datetime

from flask_babel import gettext

logger = logging.getLogger(__name__)

# Logical namespace used on audit_logs so notification rows can be told apart
# from ordinary audit history without a new table or migration.
_NOTIFICATION_TABLE = "notifications"
_NOTIFICATION_ACTION = "notification"

# Channels the service knows how to interpret. ``audit`` is always present and
# is the durable path; ``memory`` only maintains the per-process projection;
# the rest are optional, best-effort external transports.
_KNOWN_CHANNELS = frozenset({"audit", "memory", "email", "push", "sms"})

_DELIVERED = "delivered"
_DELIVERY_FAILED = "failed"


class NotificationService:
    """خدمة الإشعارات"""

    # Per-process projection only — never the source of truth. Rebuilt from
    # the AuditLog rows on every read so a restarted worker sees the same feed.
    _notifications: list[dict] = []

    # ── Configuration / context helpers ──────────────────────────────────

    @staticmethod
    def _channels() -> tuple[str, ...]:
        """Enabled delivery channels. Never raises, never drops a notification.

        Missing, empty, malformed or entirely unknown configuration falls back
        to the durable ``audit`` channel. ``audit`` is always included because
        the persisted AuditLog row is the source of truth, not an optional
        transport.
        """
        configured = None
        try:
            from flask import current_app

            configured = current_app.config.get("NOTIFICATION_CHANNELS")
        except RuntimeError:
            configured = None

        raw: list[str] = []
        if isinstance(configured, str):
            raw = [part.strip().lower() for part in configured.split(",") if part.strip()]
        elif isinstance(configured, (list, tuple, set, frozenset)):
            raw = [str(part).strip().lower() for part in configured if str(part).strip()]
        # A scalar/None/bogus value is not a channel list; leave raw empty and
        # fall back to the durable channel rather than raising.

        channels = [channel for channel in raw if channel in _KNOWN_CHANNELS and channel != "audit"]
        # The durable channel is always first, regardless of config order.
        channels.insert(0, "audit")
        return tuple(channels)

    @staticmethod
    def _context_ids() -> tuple[int | None, int | None]:
        """Resolve the tenant/user that owns a notification, best-effort."""
        tenant_id: int | None = None
        user_id: int | None = None
        try:
            from utils.tenanting import get_active_tenant_id

            tid = get_active_tenant_id()
            if tid is not None:
                tenant_id = int(tid)
        except Exception:
            tenant_id = None
        try:
            from flask_login import current_user

            raw = current_user.get_id()
            if raw is not None and str(raw).isdigit():
                user_id = int(raw)
        except Exception:
            user_id = None
        return tenant_id, user_id

    @staticmethod
    def _json_safe(value):
        """Make an arbitrary payload safe for a SQLAlchemy JSON column."""
        try:
            return json.loads(json.dumps(value, default=str))
        except Exception:
            return {"_unserializable": str(value)}

    # ── Durable persistence (AuditLog is the source of truth) ────────────

    @staticmethod
    def _persist_notification(notification: dict) -> dict:
        """Insert the notification as an AuditLog row and assign its stable id.

        Raises on failure — callers must not be allowed to mistake a failed
        durable write for a successful delivery.
        """
        from extensions import db
        from models.audit import AuditLog

        tenant_id, user_id = NotificationService._context_ids()
        changes = {
            "kind": "notification",
            "title": notification.get("title"),
            "message": notification.get("message"),
            "type": notification.get("type"),
            "payload": NotificationService._json_safe(notification.get("data") or {}),
            "notification": NotificationService._json_safe(dict(notification)),
            "read": bool(notification.get("read", False)),
            "delivery_status": notification.get("delivery_status", _DELIVERED),
            "purged": False,
        }
        # Flush only: the caller (route / Celery entry point) owns the commit
        # boundary. Flush raises on a failed durable write, so the failure is
        # never mistaken for a successful delivery.
        row = AuditLog(
            tenant_id=tenant_id,
            user_id=user_id,
            action=_NOTIFICATION_ACTION,
            table_name=_NOTIFICATION_TABLE,
            changes=changes,
        )
        db.session.add(row)
        db.session.flush()
        # The primary key is the stable, database-assigned notification id.
        notification["id"] = row.id
        row.record_id = row.id
        # Assign a fresh dict so SQLAlchemy sees the attribute change and
        # re-serialises the JSON column with the stable id inside it.
        stored = json.loads(json.dumps(changes, default=str))
        stored["notification"]["id"] = row.id
        row.changes = stored
        db.session.flush()
        return notification

    @staticmethod
    def _notification_query():
        """Tenant-scoped query over persisted notification rows."""
        from models.audit import AuditLog
        from utils.tenanting import tenant_query

        return tenant_query(AuditLog).filter(
            AuditLog.action == _NOTIFICATION_ACTION,
            AuditLog.table_name == _NOTIFICATION_TABLE,
        )

    @staticmethod
    def _row_to_notification(row) -> dict:
        """Project a persisted AuditLog row back into the public dict shape."""
        changes = row.changes if isinstance(row.changes, dict) else {}
        stored = changes.get("notification")
        notification = dict(stored) if isinstance(stored, dict) else {}
        # The row id is authoritative: it is the stable id across restarts.
        notification["id"] = row.id
        notification.setdefault("title", changes.get("title"))
        notification.setdefault("message", changes.get("message", ""))
        notification.setdefault("type", changes.get("type", "info"))
        notification.setdefault("data", changes.get("payload") or {})
        notification.setdefault("timestamp", (row.created_at.isoformat() if row.created_at else None))
        notification.setdefault("read", bool(changes.get("read", False)))
        notification.setdefault("delivery_status", changes.get("delivery_status", _DELIVERED))
        return notification

    @staticmethod
    def _deliver_external(notification: dict, channels: tuple[str, ...]) -> None:
        """Best-effort external delivery (email/push/sms).

        Only these transports may fail without failing the notification: the
        durable AuditLog write is strict and always happens first. No external
        transport is configured in this deployment, so this is a logged no-op.
        """
        external = [channel for channel in channels if channel not in ("audit", "memory")]
        if not external:
            return
        try:
            logger.debug(
                "Best-effort external delivery via %s for notification %s",
                ",".join(external),
                notification.get("id"),
            )
        except Exception:
            logger.warning("External notification delivery failed (best-effort)", exc_info=True)

    # ── Public API (signatures and dict shape preserved) ─────────────────

    @staticmethod
    def send_notification(title, message, notification_type="info", data=None):
        """
        إرسال إشعار

        Args:
            title (str): عنوان الإشعار
            message (str): نص الإشعار
            notification_type (str): نوع الإشعار (info, success, warning, danger)
            data (dict): بيانات إضافية

        Returns:
            dict: the notification. ``delivery_status`` is ``"delivered"``
            when the durable AuditLog write succeeded and ``"failed"`` when
            it did not (the failure is also logged with exc_info).
        """
        notification = {
            "id": None,
            "title": title,
            "message": message,
            "type": notification_type,
            "data": data or {},
            "timestamp": datetime.now(UTC).isoformat(),
            "read": False,
            "delivery_status": _DELIVERED,
        }

        channels = NotificationService._channels()
        try:
            NotificationService._persist_notification(notification)
        except Exception as exc:
            # Never swallow the durable write: surface it explicitly and keep
            # the full traceback. Returning the dict (rather than raising)
            # preserves the public contract for existing callers.
            notification["delivery_status"] = _DELIVERY_FAILED
            logger.exception("Durable notification write failed (title=%r): %s", title, exc)
            return notification

        # Per-process projection only — the AuditLog row is the source of truth.
        if "memory" in channels:
            NotificationService._notifications.append(notification)
        NotificationService._deliver_external(notification, channels)
        logger.info("Notification delivered via %s: %s - %s", ",".join(channels), title, message)
        return notification

    @staticmethod
    def get_recent_notifications(limit=10):
        """جلب آخر الإشعارات من السجل الدائم (AuditLog).

        Reads are tenant-scoped. The per-process cache is refreshed from the
        durable rows so a restarted worker sees the same notifications with
        the same stable ids.
        """
        from models.audit import AuditLog

        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 10
        if limit <= 0:
            return []
        try:
            rows = NotificationService._notification_query().order_by(AuditLog.id.desc()).limit(limit).all()
        except Exception:
            logger.exception("Failed to read persisted notifications")
            return []

        rows = [row for row in rows if not (isinstance(row.changes, dict) and row.changes.get("purged"))]
        rows.reverse()
        notifications = [NotificationService._row_to_notification(row) for row in rows]
        NotificationService._notifications = list(notifications)
        return notifications

    @staticmethod
    def mark_as_read(notification_id, *, actor_id: int | None = None):
        """تعليم الإشعار كمقروء في السجل الدائم وبالنطاق المتاح للمستأجر."""
        from extensions import db

        try:
            nid = int(notification_id)
        except (TypeError, ValueError):
            return
        updated = False
        try:
            row = NotificationService._notification_query().filter_by(id=nid).first()
            if row is not None:
                changes = dict(row.changes or {})
                stored = dict(changes.get("notification") or {})
                stored["read"] = True
                changes["notification"] = stored
                changes["read"] = True
                changes["read_by"] = actor_id
                row.changes = changes
                db.session.flush()
                updated = True
        except Exception as exc:
            logger.exception("Failed to mark notification %s as read: %s", notification_id, exc)
            return
        if updated:
            for notif in NotificationService._notifications:
                if notif.get("id") == nid:
                    notif["read"] = True

    @staticmethod
    def purge(*, actor_id: int | None = None) -> int:
        """Mark persisted notifications for the active tenant as purged.

        Audit history is never deleted; ``purged`` is stored on the row so the
        notification feed stops showing it while the durable record remains.
        Returns the number of rows purged (same shape as before).
        """
        from extensions import db

        cleared = 0
        try:
            rows = NotificationService._notification_query().all()
            for row in rows:
                changes = dict(row.changes or {})
                if changes.get("purged"):
                    continue
                changes["purged"] = True
                changes["purged_by"] = actor_id
                row.changes = changes
                db.session.flush()
                cleared += 1
        except Exception as exc:
            logger.exception("Failed to purge persisted notifications: %s", exc)
            return 0
        NotificationService._notifications.clear()
        logger.info("Purged %d persisted notifications (actor_id=%s)", cleared, actor_id)
        return cleared

    # ── Convenience emitters (unchanged public shape) ────────────────────

    @staticmethod
    def notify_payment_received(amount, customer_name, payment_method):
        """إشعار باستلام دفعة"""
        return NotificationService.send_notification(
            title="💰 دفعة جديدة",
            message=gettext(f"تم استلام ${amount} من {customer_name} عبر {payment_method}"),
            notification_type="success",
            data={"amount": amount, "customer": customer_name},
        )

    @staticmethod
    def notify_security_alert(alert_type, details):
        """إشعار بتنبيه أمني"""
        return NotificationService.send_notification(
            title="🚨 تنبيه أمني",
            message=f"{alert_type}: {details}",
            notification_type="danger",
            data={"alert_type": alert_type, "details": details},
        )

    @staticmethod
    def notify_purchase_activated(package_name, customer_name):
        """إشعار بتفعيل باقة"""
        return NotificationService.send_notification(
            title="✅ تفعيل باقة",
            message=gettext(f"تم تفعيل باقة {package_name} للعميل {customer_name}"),
            notification_type="info",
            data={"package": package_name, "customer": customer_name},
        )

    @staticmethod
    def notify_auto_approval(count, total_amount):
        """إشعار بالقبول التلقائي"""
        return NotificationService.send_notification(
            title="⚡ قبول تلقائي",
            message=gettext(f"تم قبول {count} عملية تلقائياً بمبلغ ${total_amount}"),
            notification_type="success",
            data={"count": count, "amount": total_amount},
        )


class SecurityService:
    """خدمة الأمان والتنبيهات"""

    # قائمة سوداء للـ IPs المشبوهة
    _blacklist: set = set()

    # سجل المحاولات الفاشلة
    _failed_attempts: dict = {}

    @staticmethod
    def detect_suspicious_activity(ip_address, user_agent, action):
        """
        كشف النشاط المشبوه

        Args:
            ip_address (str): عنوان IP
            user_agent (str): User Agent
            action (str): الإجراء المنفذ

        Returns:
            dict: نتيجة الفحص
        """
        # فحص القائمة السوداء
        if ip_address in SecurityService._blacklist:
            NotificationService.notify_security_alert(
                gettext("IP محظور"), gettext(f"محاولة وصول من IP محظور: {ip_address}")
            )
            return {"suspicious": True, "reason": "blacklisted_ip"}

        # فحص المحاولات الفاشلة
        if ip_address in SecurityService._failed_attempts:
            attempts = SecurityService._failed_attempts[ip_address]
            if attempts["count"] >= 5:
                SecurityService._blacklist.add(ip_address)
                NotificationService.notify_security_alert(
                    "IP محظور تلقائياً",
                    gettext(f"تم حظر IP {ip_address} بسبب محاولات فاشلة متكررة"),
                )
                return {"suspicious": True, "reason": "too_many_failed_attempts"}

        # فحص User Agent المشبوه
        suspicious_agents = ["bot", "crawler", "scraper", "scanner"]
        if any(agent in user_agent.lower() for agent in suspicious_agents):
            NotificationService.notify_security_alert(
                gettext("User Agent مشبوه"),
                gettext(f"كشف user agent مشبوه: {user_agent[:100]}"),
            )
            return {"suspicious": True, "reason": "suspicious_user_agent"}

        return {"suspicious": False}

    @staticmethod
    def log_failed_attempt(ip_address):
        """تسجيل محاولة فاشلة"""
        if ip_address not in SecurityService._failed_attempts:
            SecurityService._failed_attempts[ip_address] = {
                "count": 0,
                "first_attempt": datetime.now(UTC),
                "last_attempt": None,
            }

        SecurityService._failed_attempts[ip_address]["count"] += 1
        SecurityService._failed_attempts[ip_address]["last_attempt"] = datetime.now(UTC)

    @staticmethod
    def reset_failed_attempts(ip_address):
        """إعادة تعيين المحاولات الفاشلة"""
        if ip_address in SecurityService._failed_attempts:
            del SecurityService._failed_attempts[ip_address]

    @staticmethod
    def get_security_status():
        """الحصول على حالة الأمان"""
        return {
            "blacklisted_ips": len(SecurityService._blacklist),
            "failed_attempts": len(SecurityService._failed_attempts),
            "total_failed_count": sum(data["count"] for data in SecurityService._failed_attempts.values()),
            "security_level": SecurityService._calculate_security_level(),
        }

    @staticmethod
    def _calculate_security_level():
        """حساب مستوى الأمان"""
        failed_count = len(SecurityService._failed_attempts)
        blacklisted = len(SecurityService._blacklist)

        if blacklisted > 10 or failed_count > 20:
            return "low"
        elif blacklisted > 5 or failed_count > 10:
            return "medium"
        else:
            return "high"
