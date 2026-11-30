# ARCH-LATE-IMPORT (allowlist): Celery workers have no request/app context.
# create_app() + app.app_context() is required to bind db/mail/extensions and
# make tenant helpers usable; the import is call-time so importing this module
# does not build the Flask app at worker boot.
import logging
import os
from datetime import UTC
from typing import Any

from celery import Celery
from celery.schedules import crontab
from flask_babel import gettext

from utils.db_safety import atomic_transaction

logger = logging.getLogger(__name__)

celery = Celery(
    "azad_tasks",
    broker=os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0"),
    backend=os.environ.get("CELERY_RESULT_BACKEND", "redis://localhost:6379/0"),
)


def _parse_backup_schedule(schedule_str: str | None):
    """Parse a cron-like string 'M H DoM Mon DoW' into a celery crontab.

    Defaults to 02:00 daily if the string is empty or malformed.
    """
    if not schedule_str:
        return crontab(minute=0, hour=2)
    parts = schedule_str.strip().split()
    if len(parts) != 5:
        return crontab(minute=0, hour=2)
    minute, hour, day_of_month, month, day_of_week = parts
    return crontab(
        minute=minute,
        hour=hour,
        day_of_month=day_of_month,
        month_of_year=month,
        day_of_week=day_of_week,
    )


# Build beat schedule dynamically so BACKUP_METHOD/BACKUP_SCHEDULE are honored.
_beat_schedule = {
    "sync-carrier-tracking": {
        "task": "services.celery_tasks.sync_carrier_tracking",
        "schedule": 1800.0,
    },
    "daily-inventory-reconciliation": {
        "task": "services.celery_tasks.run_inventory_reconciliation",
        "schedule": 86400.0,  # 24 hours in seconds
        "args": (None,),  # tenant_id=None -> reconcile all tenants
    },
    "check-abandoned-carts": {
        "task": "services.celery_tasks.send_abandoned_cart_reminders",
        "schedule": 900.0,  # Every 15 minutes
    },
}

_backup_method = os.environ.get("BACKUP_METHOD", "celery").lower()
_backup_schedule = os.environ.get("BACKUP_SCHEDULE", "0 2 * * *")
if _backup_method not in ("", "disabled", "none"):
    _beat_schedule["daily-auto-backup"] = {
        "task": "services.celery_tasks.auto_backup_database",
        "schedule": _parse_backup_schedule(_backup_schedule),
    }

celery.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Dubai",
    enable_utc=True,
    beat_schedule=_beat_schedule,
)


@celery.task
def run_inventory_reconciliation(tenant_id: int | None = None):
    """Scheduled inventory reconciliation - logs mismatches for admin review."""
    import logging

    from app import create_app
    from extensions import db
    from models import ProductWarehouseCost
    from services.inventory_reconciliation_service import InventoryReconciliationService

    logger = logging.getLogger(__name__)
    app = create_app()
    with app.app_context():
        if tenant_id is None:
            tenant_ids = [
                row[0]
                for row in db.session.query(ProductWarehouseCost.tenant_id)
                .distinct()
                .order_by(ProductWarehouseCost.tenant_id)
                .all()
            ]
        else:
            tenant_ids = [tenant_id]

        results = []
        for tid in tenant_ids:
            report = InventoryReconciliationService.build_warehouse_summary(tenant_id=tid)
            summary = report["summary"]
            qty_ok = summary.get("all_matched_qty", summary.get("all_matched", False))
            value_ok = summary.get("all_matched_value", True)
            all_ok = qty_ok and value_ok

            qty_mismatches = [r for r in report["rows"] if not r["matched_qty"]]
            value_mismatches = [r for r in report.get("warehouse_summary", []) if not r["matched_value"]]

            if all_ok:
                logger.info(
                    f"[Reconciliation] tenant={tid} ALL MATCHED: "
                    f"{summary['record_count']} products, qty={summary['total_pwc_qty']}"
                )
            else:
                logger.warning(
                    f"[Reconciliation] tenant={tid} REVIEW: "
                    f"qty_mismatches={len(qty_mismatches)} "
                    f"value_mismatches={len(value_mismatches)} "
                    f"products={summary['record_count']}"
                )
                for r in qty_mismatches:
                    logger.warning(
                        f"  product={r['product_id']} warehouse={r['warehouse_id']} "
                        f"pwc={r['pwc_qty']:.3f} movement={r['movement_qty']:.3f} diff={r['qty_diff']:+.3f}"
                    )
                for r in value_mismatches:
                    logger.warning(
                        f"  warehouse={r['warehouse_id']} "
                        f"pwc_value={r['pwc_value']:.2f} gl_value={r['gl_value']:.2f} "
                        f"diff={r['value_diff']:+.2f}"
                    )

            results.append(
                {
                    "tenant_id": tid,
                    "all_matched": all_ok,
                    "all_matched_qty": qty_ok,
                    "all_matched_value": value_ok,
                    "record_count": summary["record_count"],
                    "total_pwc_qty": summary["total_pwc_qty"],
                    "total_movement_qty": summary["total_movement_qty"],
                    "total_gl_value": summary.get("total_gl_value", 0),
                    "overall_value_diff": summary.get("overall_value_diff", 0),
                }
            )

        if tenant_id is not None:
            return (
                results[0]
                if results
                else {
                    "tenant_id": tenant_id,
                    "all_matched": True,
                    "record_count": 0,
                }
            )

        return {
            "tenant_id": None,
            "all_matched": all(r["all_matched"] for r in results),
            "tenant_count": len(results),
            "results": results,
        }


@celery.task
def generate_monthly_report(month: int, year: int):
    """! SAFETY-GUARDED: placeholder - no unscoped multi-tenant data access.

    The original implementation imported ``services.report_service.ReportService``
    which does **not exist** in this codebase, and ran an unscoped platform-wide
    query that could leak cross-tenant data.  Until a properly scoped
    per-tenant reporting service is built, this task is a no-op.
    """
    import logging

    logger = logging.getLogger(__name__)
    logger.warning(
        "generate_monthly_report(%d, %d) - disabled. No tenant-scoped ReportService is available yet.",
        month,
        year,
    )
    return {
        "success": False,
        "error": "Disabled: ReportService not implemented - use per-tenant reporting instead.",
    }


@celery.task
def send_invoice_email(sale_id: int, tenant_id: int | None = None):
    """Email an invoice.

    ``tenant_id`` is the tenant the sale belongs to. A Celery task has no
    request context, so the ORM tenant guard is OFF inside it: without an
    explicit predicate this would read (and email) any tenant's sale.
    """
    from flask_mail import Message

    from app import create_app
    from extensions import mail
    from models import Sale

    app = create_app()
    with app.app_context():
        sale_query = Sale.query.filter_by(id=sale_id)
        if tenant_id is not None:
            sale_query = sale_query.filter_by(tenant_id=int(tenant_id))
        sale = sale_query.first()
        if sale and sale.customer and sale.customer.email:
            msg = Message(
                subject=gettext(f"  {sale.sale_number}"),
                recipients=[sale.customer.email],
                body=gettext(f"     {sale.sale_number}"),
            )
            mail.send(msg)
            return {"success": True}
        return {"success": False}


@celery.task
def auto_backup_database():
    from app import create_app
    from services.backup_service import BackupService

    app = create_app()
    with app.app_context():
        backup = BackupService.auto_backup_daily()
        return {"success": bool(backup), "backup": backup}


@celery.task
def update_exchange_rates():
    from app import create_app
    from services.currency_service import CurrencyService

    app = create_app()
    with app.app_context():
        update_all_rates = getattr(CurrencyService, "update_all_rates", None)
        if update_all_rates is None:
            raise AttributeError("CurrencyService.update_all_rates is not implemented")
        result = update_all_rates()
        return result


@celery.task
def train_neural_models():
    from ai_knowledge.neural_engine import get_neural_engine
    from app import create_app

    app = create_app()
    with app.app_context():
        neural = get_neural_engine()
        results = neural.train_all_models()
        return results


@celery.task
def send_payment_reminders():
    from decimal import Decimal

    from app import create_app
    from extensions import db
    from models import Customer
    from services.whatsapp_service import WhatsAppService

    app = create_app()
    with app.app_context():
        from flask import g

        # There is no request context here, so the ORM tenant guard is off
        # and every read has to carry its own tenant predicate. The tenant
        # list is read once; the customers are then read ONE TENANT AT A
        # TIME, so a customer of another tenant can never enter the loop.
        from models import Tenant

        tenant_ids = [row[0] for row in db.session.query(Tenant.id).filter(Tenant.is_active.is_(True)).distinct().all()]

        customers = []
        by_tenant: dict[Any, list[Customer]] = {}
        for tid in tenant_ids:
            g.active_tenant_id = tid
            tenant_customers = Customer.query.filter_by(is_active=True, tenant_id=tid).all()
            customers.extend(tenant_customers)
            by_tenant.setdefault(tid, []).extend(tenant_customers)
        sent = 0

        for tid, tenant_customers in by_tenant.items():
            g.active_tenant_id = tid
            for customer in tenant_customers:
                balance = customer.get_balance_aed()
                if balance > Decimal("1000") and customer.phone:
                    result = WhatsAppService.send_payment_reminder(customer.phone, customer.name, float(balance))
                    if result.get("success"):
                        sent += 1

        return {"sent": sent, "total_checked": len(customers)}


def _send_cart_reminder_batch(now, *, second: bool):
    """One reminder wave; returns (sent, skipped, failed) without fake success."""
    from datetime import timedelta

    from extensions import db
    from models.shop_abandoned_cart import ShopAbandonedCart
    from services.store_service import StoreService

    label = "second" if second else "first"
    sent = skipped = failed = 0
    marked_filter = (
        ShopAbandonedCart.reminder_sent_at.isnot(None) if second else ShopAbandonedCart.reminder_sent_at.is_(None)
    )
    tenant_ids = [
        row[0] for row in db.session.query(ShopAbandonedCart.tenant_id).filter(marked_filter).distinct().all()
    ]
    carts = []
    for tid in tenant_ids:
        filters = [
            ShopAbandonedCart.tenant_id == tid,
            ShopAbandonedCart.recovered.is_(False),
            ShopAbandonedCart.created_at <= now - timedelta(hours=24 if second else 1),
            marked_filter,
        ]
        if second:
            filters.append(ShopAbandonedCart.reminder_count == 1)
        carts.extend(ShopAbandonedCart.query.filter(*filters).all())

    for ac in carts:
        try:
            with atomic_transaction(f"abandoned_cart_{label}_reminder"):
                store = StoreService.get_tenant_store(ac.tenant_id)
                if not store or not store.email:
                    skipped += 1
                    continue
                ac.reminder_sent_at = now
                ac.reminder_count = (ac.reminder_count or 0) + 1
                db.session.flush()
            sent += 1
        except Exception as exc:
            logger.warning(
                "Abandoned cart %s reminder failed for cart %s (tenant %s): %s",
                label,
                getattr(ac, "id", None),
                getattr(ac, "tenant_id", None),
                exc,
                exc_info=True,
            )
            failed += 1
    return sent, skipped, failed


@celery.task
def send_abandoned_cart_reminders():
    """Send reminders for abandoned carts (1h and 24h after creation).

    A missing store or email is a clean skip (counted in ``skipped``). A DB or
    flush failure is logged at WARNING with the exception detail and counted in
    ``failed`` — it must never be reported as a successful reminder.
    """
    from app import create_app

    app = create_app()
    with app.app_context():
        from datetime import datetime

        now = datetime.now(UTC)
        first = _send_cart_reminder_batch(now, second=False)
        second = _send_cart_reminder_batch(now, second=True)
        return {
            "sent": first[0] + second[0],
            "skipped": first[1] + second[1],
            "failed": first[2] + second[2],
        }


@celery.task
def revaluate_open_fx_items(tenant_id: int | None = None):
    """Run month-end FX revaluation for all open foreign-currency AR/AP.

    Idempotent per period.  Safe to call repeatedly.
    """
    from app import create_app
    from services.fx_revaluation_service import revaluate_open_items

    app = create_app()
    with app.app_context():
        # The FX service is flush-only (it opens a savepoint, never a commit).
        # The worker owns the outer boundary: one commit for the whole run.
        with atomic_transaction("revaluate_open_fx_items"):
            result = revaluate_open_items(tenant_id=tenant_id)
        return result


@celery.task
def cleanup_old_cache():
    from extensions import cache

    try:
        cache.clear()
        return {"success": True, "message": "Cache cleared"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@celery.task(name="services.celery_tasks.sync_carrier_tracking")
def sync_carrier_tracking():
    """Sync carrier status for tracked shipments and persist the changes.

    ``sync_shipment`` only mutates the ORM entity (flush-only), so this worker
    owns the real commit boundary: one ``atomic_transaction`` per run. Query
    and per-shipment failures are logged at WARNING with the exception detail
    and reported as structured failure counts instead of a silent success.
    """
    from app import create_app

    app = create_app()
    with app.app_context():
        from extensions import db
        from models.shipment import Shipment
        from models.tenant import Tenant
        from services.carrier_tracking_service import CarrierTrackingService

        # A Celery worker has no request context, so g.active_tenant_id is
        # never populated and the ORM tenant guard is off. Read the tenant
        # list explicitly, then read each tenant's shipments behind a tenant
        # predicate so a shipment of another tenant can never enter the loop.
        try:
            tenant_ids = [
                row[0] for row in db.session.query(Tenant.id).filter(Tenant.is_active.is_(True)).distinct().all()
            ]
            shipments = []
            for tid in tenant_ids:
                shipments.extend(
                    Shipment.query.filter(
                        Shipment.tenant_id == tid,
                        Shipment.status.in_(["pending", "in_transit", "arrived"]),
                        Shipment.tracking_number.isnot(None),
                    ).all()
                )
        except Exception as exc:
            logger.warning("Carrier tracking shipment query failed: %s", exc, exc_info=True)
            return {
                "synced": 0,
                "total": 0,
                "failed": 1,
                "reason": "query failed",
                "error": str(exc),
            }

        synced = 0
        failed = 0
        with atomic_transaction("sync_carrier_tracking"):
            for sh in shipments:
                try:
                    result = CarrierTrackingService.sync_shipment(sh, tenant_id=getattr(sh, "tenant_id", None))
                    if result.get("success"):
                        synced += 1
                    else:
                        failed += 1
                except Exception as exc:
                    logger.warning(
                        "Carrier sync failed for shipment %s (tenant %s): %s",
                        getattr(sh, "id", None),
                        getattr(sh, "tenant_id", None),
                        exc,
                        exc_info=True,
                    )
                    failed += 1
        return {"synced": synced, "total": len(shipments), "failed": failed}
