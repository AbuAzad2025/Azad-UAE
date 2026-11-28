"""
Notification Service - خدمة الإشعارات
إرسال إشعارات فورية للمستخدمين
"""

import logging
from datetime import UTC, datetime

from flask_babel import gettext

logger = logging.getLogger(__name__)


class NotificationService:
    """خدمة الإشعارات"""

    # There is no notifications table yet, so the in-memory list is only a
    # live-view cache. Every notification is also persisted as an audit row
    # (a real DB write) and can be marked read/purged from the owner panel.
    _notifications: list[dict] = []

    @staticmethod
    def _channels() -> tuple[str, ...]:
        """Enabled delivery channels. Empty configuration fails closed."""
        try:
            from flask import current_app

            configured = current_app.config.get("NOTIFICATION_CHANNELS", ("audit",))
        except RuntimeError:
            configured = ("audit",)
        if isinstance(configured, str):
            configured = tuple(part.strip() for part in configured.split(",") if part.strip())
        channels = tuple(str(channel).strip().lower() for channel in (configured or ()) if str(channel).strip())
        # Unknown channels are ignored rather than silently treated as audit.
        known = tuple(channel for channel in channels if channel in ("audit", "memory"))
        if not known:
            raise RuntimeError("No supported notification channel configured (audit/memory)")
        return known

    @staticmethod
    def _audit_notification(notification: dict, action: str = "notification") -> None:
        from services.logging_core import LoggingCore

        severity = {"danger": "high", "warning": "medium"}.get(str(notification.get("type") or "info"), "low")
        LoggingCore.log_audit(
            action=action,
            table_name="notifications",
            record_id=int(notification["id"]),
            changes={
                "title": notification.get("title"),
                "message": notification.get("message"),
                "type": notification.get("type"),
                "data": notification.get("data") or {},
                "channels": list(NotificationService._channels()),
                "timestamp": notification.get("timestamp"),
            },
            severity=severity,
        )

    @staticmethod
    def send_notification(title, message, notification_type="info", data=None):
        """
        إرسال إشعار

        Args:
            title (str): عنوان الإشعار
            message (str): نص الإشعار
            notification_type (str): نوع الإشعار (info, success, warning, danger)
            data (dict): بيانات إضافية
        """
        notification = {
            "id": len(NotificationService._notifications) + 1,
            "title": title,
            "message": message,
            "type": notification_type,
            "data": data or {},
            "timestamp": datetime.now(UTC).isoformat(),
            "read": False,
        }

        channels = NotificationService._channels()
        if "memory" in channels:
            NotificationService._notifications.append(notification)
        # The audit channel is the durable delivery path. A failure is not
        # swallowed: no channel may silently drop a security notification.
        NotificationService._audit_notification(notification)
        logger.info("Notification delivered via %s: %s - %s", ",".join(channels), title, message)

        return notification

    @staticmethod
    def get_recent_notifications(limit=10):
        """جلب آخر الإشعارات"""
        return NotificationService._notifications[-limit:]

    @staticmethod
    def mark_as_read(notification_id, *, actor_id: int | None = None):
        """تعليم الإشعار كمقروء"""
        for notif in NotificationService._notifications:
            if notif["id"] == notification_id:
                notif["read"] = True
                NotificationService._audit_notification(notif, action="notification_read")
                break

    @staticmethod
    def purge(*, actor_id: int | None = None) -> int:
        """Clear the in-memory cache and leave a durable purge audit record."""
        from services.logging_core import LoggingCore

        cleared = len(NotificationService._notifications)
        NotificationService._notifications.clear()
        LoggingCore.log_audit(
            action="notification_purge",
            table_name="notifications",
            record_id=None,
            changes={"cleared": cleared, "actor_id": actor_id},
            severity="medium",
        )
        return cleared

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
                gettext("User Agent مشبوه"), gettext(f"كشف user agent مشبوه: {user_agent[:100]}")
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
