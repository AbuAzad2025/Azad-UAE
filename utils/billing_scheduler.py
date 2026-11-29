"""Subscription lifecycle scheduler — expiry detection, WhatsApp reminders, auto-suspension."""

import logging
from datetime import UTC, datetime, timedelta

from extensions import db
from utils.db_safety import atomic_transaction

logger = logging.getLogger(__name__)

REMINDER_WINDOW_DAYS = 3


def run_subscription_check() -> dict:
    """Scan all tenants for subscription expiry and act accordingly.

    The whole per-tenant loop is one ``atomic_transaction("subscription_check")``
    boundary: a failure to suspend one tenant must not leave earlier
    suspensions committed while later ones are skipped. Per-tenant failures
    are logged and returned in the explicit ``failures`` list.

    Returns a summary dict with counts of reminded, suspended, and active
    tenants plus ``failures`` (a list of ``{"tenant_id", "error"}`` entries).
    """
    from models.tenant import Tenant

    now = datetime.now(UTC)
    reminder_cutoff = now + timedelta(days=REMINDER_WINDOW_DAYS)

    tenants = (
        db.session.query(Tenant)
        .filter(Tenant.is_active)
        .filter(~Tenant.is_suspended)
        .filter(Tenant.subscription_plan_duration != "lifetime")
        .filter(Tenant.subscription_end.isnot(None))
        .all()
    )

    reminded = 0
    suspended = 0
    ok = 0
    failures: list[dict] = []

    with atomic_transaction("subscription_check"):
        for tenant in tenants:
            end = tenant.subscription_end
            if end.tzinfo is None:
                end = end.replace(tzinfo=UTC)

            if end <= now:
                try:
                    if _suspend_tenant(tenant):
                        suspended += 1
                except Exception as exc:
                    logger.error("Failed to suspend tenant %s: %s", tenant.id, exc)
                    failures.append({"tenant_id": tenant.id, "error": str(exc)})
            elif end <= reminder_cutoff:
                _send_expiry_reminder(tenant)
                reminded += 1
            else:
                ok += 1

    logger.info(
        "Subscription check complete: %d reminded, %d suspended, %d active, %d failed",
        reminded,
        suspended,
        ok,
        len(failures),
    )
    return {
        "reminded": reminded,
        "suspended": suspended,
        "active": ok,
        "total": len(tenants),
        "failures": failures,
    }


def _suspend_tenant(tenant) -> bool:
    """Mark a tenant as suspended due to subscription expiry. True on success.

    Flush-only: the caller's ``subscription_check`` boundary owns the commit.
    Failures are logged and re-raised so the batch can record them explicitly
    instead of silently counting a tenant as suspended.
    """
    try:
        tenant.is_active = False
        tenant.is_suspended = True
        tenant.suspension_reason = f"Subscription expired on {tenant.subscription_end.isoformat()}"
        db.session.flush()
        return True
    except Exception as exc:
        logger.error("Failed to suspend tenant %s: %s", tenant.id, exc)
        raise


def _send_expiry_reminder(tenant):
    """Queue a WhatsApp reminder for a tenant nearing expiry."""
    try:
        from services.whatsapp_service import WhatsAppService

        admin_email = _get_tenant_admin_email(tenant.id)
        end = tenant.subscription_end
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        days_left = (end - datetime.now(UTC)).days
        wa_number = _resolve_whatsapp_number()

        if not wa_number:
            logger.warning("WhatsApp not configured — skipping reminder for tenant %s", tenant.id)
            return

        message = f"مرحباً، تنبيه: اشتراككم في نظام أزاد ينتهي خلال {days_left} يوم. يرجى التجديد لتجنب تعليق الخدمة."
        result = WhatsAppService.send_custom_message(wa_number, message)
        if result.get("success"):
            logger.info("Expiry reminder sent for tenant %s (%s)", tenant.id, admin_email)
        else:
            logger.warning("Reminder failed for tenant %s: %s", tenant.id, result.get("error"))
    except Exception as exc:
        logger.error("Failed to send reminder for tenant %s: %s", tenant.id, exc)


def _get_tenant_admin_email(tenant_id: int) -> str:
    from models.enums import RoleEnum
    from models.user import Role, User

    admin = (
        db.session.query(User)
        .join(Role, User.role_id == Role.id)
        .filter(
            User.tenant_id == tenant_id,
            Role.slug.in_(RoleEnum.company_admin_values()),
        )
        .order_by(User.id.asc())
        .first()
    )
    return admin.email if admin else ""


def _resolve_whatsapp_number() -> str:
    import re

    from flask import current_app

    raw = current_app.config.get("DEVELOPER_WHATSAPP", "")
    if not raw:
        from models.system_settings import SystemSettings

        try:
            settings = SystemSettings.get_current()
            raw = settings.get_custom_setting("developer_whatsapp") or ""
        except Exception:
            raw = ""
    digits = re.sub(r"\D+", "", raw)
    if digits.startswith("00"):
        digits = digits[2:]
    return digits
