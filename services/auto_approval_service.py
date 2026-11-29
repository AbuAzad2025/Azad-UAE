"""
Auto Approval Service
خدمة القبول التلقائي للتبرعات والمشتريات بعد ساعة
"""

import logging
import time
import weakref
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from flask_babel import gettext

from models import Donation, PackagePurchase
from services.logging_core import LoggingCore
from utils.db_safety import atomic_transaction

logger = logging.getLogger(__name__)

# A pending row is not evidence of payment. Elapsed time alone must never
# promote it to "completed" — a gateway reference with a settled status is
# required, whether the approval came from the scheduler or the owner's manual
# trigger.
VERIFIED_GATEWAY_STATUSES = frozenset(
    {"finished", "completed", "confirmed", "paid", "succeeded", "success", "approved", "captured"}
)


def _clean_text(value) -> str:
    return str(value or "").strip()


def _gateway_reference(record) -> str:
    """The reference that can actually be re-queried at the gateway."""
    reference = _clean_text(getattr(record, "gateway_transaction_id", None))
    if not reference:
        reference = _clean_text(getattr(record, "transaction_hash", None))
    if not reference:
        reference = _clean_text(getattr(record, "transaction_id", None))
    return reference


def has_verified_gateway_payment(record, *, status=None) -> bool:
    """Return True only when a gateway reference *and* a settled status exist.

    ``gateway_transaction_id`` (or a gateway transaction hash / purchase id)
    proves the row was tied to a real payment attempt; the status proves the
    attempt settled. A client-supplied ``transaction_id`` on its own is not
    proof, and neither is a locally-written ``status`` — the only acceptable
    status is one stamped from a signed gateway response.
    """
    reference = _gateway_reference(record)
    current = _clean_text(status if status is not None else getattr(record, "gateway_status", None)).lower()
    return bool(reference) and current in VERIFIED_GATEWAY_STATUSES


def requery_gateway_status(record) -> str:
    """Ask the gateway for the *current* status, outside any transaction.

    The local ``gateway_status`` may be hours old. A scheduler must never
    promote a pending row on elapsed time alone, so it re-reads the payment
    first. An unreachable gateway fails closed: no status, no approval.
    """
    from services.nowpayments_service import NOWPaymentsService

    reference = _gateway_reference(record)
    if not reference:
        return ""
    try:
        result = NOWPaymentsService().get_payment_status(reference)
    except Exception:
        logger.warning("Gateway re-query failed for %s", reference, exc_info=True)
        return ""
    if not result or not result.get("success"):
        return ""
    payload = result.get("data") or {}
    raw = payload.get("payment_status") or payload.get("status") or ""
    from services.webhook_service import normalize_gateway_status

    return normalize_gateway_status(raw)


def apply_gateway_status(record, status) -> str:
    """Stamp a normalised gateway status on the record and return it."""
    from services.webhook_service import normalize_gateway_status

    normalized = normalize_gateway_status(status)
    if getattr(record, "gateway_status", None) != normalized:
        record.gateway_status = normalized
    return normalized


@contextmanager
def _approval_boundary(description: str):
    """The single commit boundary for one auto-approval batch.

    Gateway re-queries happen per item inside this boundary, but no row is
    written until the item's evidence has been verified. The helpers called
    from here (``complete_donation``, ``activate_purchased_package``) are
    flush-only by default, so a batch can no longer be committed one item at
    a time by an inner boundary.
    """
    with atomic_transaction(description):
        yield


def _failure_entries(items: list[dict]) -> dict:
    """Backward-compatible error field plus explicit per-item failures."""
    return {
        "error": "; ".join(f"{item['kind']} {item['id']}: {item['error']}" for item in items),
    }


class AutoApprovalService:
    """خدمة القبول التلقائي"""

    @staticmethod
    def approve_pending_donations(hours_threshold=1):
        """
        قبول التبرعات المعلقة بعد ساعة واحدة

        Args:
            hours_threshold (int): عدد الساعات قبل القبول التلقائي (افتراضي: 1)

        Returns:
            dict: نتائج العملية. A failed row is logged and reported in
            ``failed_items`` (and in the backward-compatible ``error`` field);
            it never aborts the rest of the batch. A batch-level failure
            propagates to the caller (the scheduler owns the top-level catch).
        """
        threshold_time = datetime.now(UTC) - timedelta(hours=hours_threshold)

        # جلب التبرعات المعلقة الأقدم من ساعة
        pending_donations = Donation.query.filter(
            Donation.status == "pending",
            Donation.transaction_type == "donation",
            Donation.created_at <= threshold_time,
        ).all()

        approved_count = 0
        approved_amount: float = 0
        skipped_unverified = 0
        failed_items: list[dict] = []

        from services.donation_gl_service import DonationGLService

        # One boundary for the whole batch. The gateway is re-queried per item
        # before any write for that item, and complete_donation is flush-only.
        with _approval_boundary("auto_approve_donations"):
            for donation in pending_donations:
                try:
                    live_status = requery_gateway_status(donation)
                    if live_status:
                        apply_gateway_status(donation, live_status)
                    if not has_verified_gateway_payment(donation):
                        skipped_unverified += 1
                        logger.info("Auto-approval skipped donation %s: no verified gateway payment", donation.id)
                        continue

                    # Status + GL + platform receipt flush into this batch; the
                    # gateway evidence was verified before any write.
                    DonationGLService.complete_donation(donation, source="auto_approval")

                    # تسجيل في Audit Log
                    LoggingCore.log_audit(
                        action=f"auto_approved_donation: ${donation.amount_usd}",
                        table_name="donations",
                        record_id=donation.id,
                        changes={
                            "old_status": "pending",
                            "new_status": "completed",
                            "auto": True,
                        },
                    )

                    approved_count += 1
                    approved_amount += float(donation.amount_usd or 0)
                except Exception as exc:
                    logger.exception("Auto-approval failed for donation %s", getattr(donation, "id", None))
                    failed_items.append({"kind": "donation", "id": getattr(donation, "id", None), "error": str(exc)})

        if approved_count > 0:
            logger.info(f"✅ Auto-approved {approved_count} donations, total: ${approved_amount}")

        result = {
            "success": not failed_items,
            "approved_count": approved_count,
            "approved_amount": approved_amount,
            "skipped_unverified": skipped_unverified,
            "failed_items": failed_items,
            "message": gettext(f"تم قبول {approved_count} تبرع تلقائياً"),
        }
        if failed_items:
            result.update(_failure_entries(failed_items))
        return result

    @staticmethod
    def approve_pending_purchases(hours_threshold=1):
        """
        قبول المشتريات المعلقة بعد ساعة واحدة

        Args:
            hours_threshold (int): عدد الساعات قبل القبول التلقائي

        Returns:
            dict: نتائج العملية. Per-item failures are logged and reported in
            ``failed_items`` without committing half the batch; a batch-level
            error propagates to the caller.
        """
        threshold_time = datetime.now(UTC) - timedelta(hours=hours_threshold)

        # جلب المشتريات المعلقة الأقدم من ساعة
        pending_purchases = PackagePurchase.query.filter(
            PackagePurchase.payment_status == "pending",
            PackagePurchase.created_at <= threshold_time,
        ).all()

        approved_count = 0
        approved_amount: float = 0
        skipped_unverified = 0
        failed_items: list[dict] = []

        from services.donation_gl_service import DonationGLService
        from services.saas_provisioning_service import SaaSProvisioningService

        # One boundary for the whole batch. Both helpers below default to
        # flush-only, so no item commits independently of its neighbours.
        with _approval_boundary("auto_approve_purchases"):
            for purchase in pending_purchases:
                try:
                    # تحديث التبرع المرتبط
                    related_donation = Donation.query.filter(
                        Donation.transaction_type == "purchase",
                        Donation.customer_email == purchase.customer_email,
                        Donation.package == purchase.package.slug,
                    ).first()

                    # A purchase is only auto-activated when its gateway
                    # reference can be matched to a settled donation. An
                    # email/package match alone is not proof: any caller can
                    # create a pending purchase with someone else's email.
                    purchase_reference = _clean_text(getattr(purchase, "transaction_id", None))
                    donation_reference = ""
                    if related_donation is not None:
                        donation_reference = _clean_text(
                            getattr(related_donation, "gateway_transaction_id", None)
                        ) or _clean_text(getattr(related_donation, "transaction_hash", None))

                    # Re-query before any status change: an external call must
                    # never decide an approval on elapsed time alone.
                    live_status = requery_gateway_status(related_donation or purchase)
                    if live_status:
                        if related_donation is not None:
                            apply_gateway_status(related_donation, live_status)
                        details = dict(getattr(purchase, "payment_details", None) or {})
                        details["gateway_status"] = live_status
                        purchase.payment_details = details

                    verified = (
                        bool(purchase_reference)
                        and related_donation is not None
                        and purchase_reference == donation_reference
                        and has_verified_gateway_payment(related_donation)
                    )
                    if not verified:
                        skipped_unverified += 1
                        logger.info("Auto-approval skipped purchase %s: no verified gateway payment", purchase.id)
                        continue

                    purchase.payment_status = "completed"
                    purchase.activation_status = "activated"
                    if purchase.activation_date is None:
                        purchase.activation_date = datetime.now(UTC)

                    # Provision the tenant: status changes alone never set the
                    # subscription dates or the package's limits. The service
                    # defaults to flush-only so it joins this batch boundary.
                    details = getattr(purchase, "payment_details", None) or {}
                    duration_type = (
                        details.get("duration_type") or getattr(purchase, "duration_type", None) or "monthly"
                    )
                    if getattr(purchase, "tenant_id", None) and getattr(purchase, "package_id", None):
                        SaaSProvisioningService.activate_purchased_package(
                            tenant_id=int(purchase.tenant_id),
                            package_id=int(purchase.package_id),
                            duration_type=str(duration_type),
                            purchase_id=int(purchase.id),
                        )

                    DonationGLService.complete_donation(related_donation, source="auto_approval_purchase")

                    # تسجيل
                    LoggingCore.log_audit(
                        action=f"auto_approved_purchase: {purchase.package.name_ar if purchase.package else 'N/A'}",
                        table_name="package_purchases",
                        record_id=purchase.id,
                        changes={
                            "old_status": "pending",
                            "new_status": "completed",
                            "auto": True,
                        },
                    )

                    approved_count += 1
                    approved_amount += float(purchase.amount_paid or 0)
                except Exception as exc:
                    logger.exception("Auto-approval failed for purchase %s", getattr(purchase, "id", None))
                    failed_items.append({"kind": "purchase", "id": getattr(purchase, "id", None), "error": str(exc)})

        if approved_count > 0:
            logger.info(f"✅ Auto-approved {approved_count} purchases, total: ${approved_amount}")

        result = {
            "success": not failed_items,
            "approved_count": approved_count,
            "approved_amount": approved_amount,
            "skipped_unverified": skipped_unverified,
            "failed_items": failed_items,
            "message": gettext(f"تم قبول {approved_count} مشترية تلقائياً"),
        }
        if failed_items:
            result.update(_failure_entries(failed_items))
        return result

    @staticmethod
    def run_auto_approval():
        """
        تشغيل القبول التلقائي لكل من التبرعات والمشتريات

        Returns:
            dict: نتائج العملية الكاملة
        """
        logger.info("🔄 Running auto-approval service...")

        # قبول التبرعات
        donations_result = AutoApprovalService.approve_pending_donations(hours_threshold=1)

        # قبول المشتريات
        purchases_result = AutoApprovalService.approve_pending_purchases(hours_threshold=1)

        return {
            "donations": donations_result,
            "purchases": purchases_result,
            "total_approved": donations_result.get("approved_count", 0) + purchases_result.get("approved_count", 0),
            "total_amount": donations_result.get("approved_amount", 0) + purchases_result.get("approved_amount", 0),
            "skipped_unverified": donations_result.get("skipped_unverified", 0)
            + purchases_result.get("skipped_unverified", 0),
        }


# One scheduler per application instance. create_app() is called by the web
# process *and* by each Celery task, so the guard keeps a second worker thread
# from being spawned when the same app object is scheduled more than once.
_auto_approval_schedulers: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def schedule_auto_approval(app, stop_event=None, *, skip_if_scheduled=False):
    """Start the hourly auto-approval worker.

    Returns a handle ``{"thread": ..., "stop_event": ...}``. Passing a
    ``threading.Event`` lets the owner (the factory / web process) stop the
    worker cleanly on shutdown. Deployment callers pass
    ``skip_if_scheduled=True`` so a second call for the same app reuses the
    existing handle instead of spawning a duplicate thread.
    """
    import threading

    existing = _auto_approval_schedulers.get(app)
    if skip_if_scheduled and existing is not None:
        logger.info("Auto-approval scheduler already started for this app — skipping duplicate")
        return existing

    if stop_event is None:
        stop_event = threading.Event()

    def approval_task():
        # create_app() may run before the migration chain has been applied
        # (boot provisioning, Celery tasks). Give the schema time to come up
        # instead of querying it immediately at process start.
        if not stop_event.is_set():
            time.sleep(60)
        while not stop_event.is_set():
            try:
                with app.app_context():
                    result = AutoApprovalService.run_auto_approval()
                    logger.info(f"✅ Auto-approval completed: {result}")

            except Exception:
                logger.exception("Error in auto-approval task")
            finally:
                if not stop_event.is_set():
                    # الانتظار ساعة واحدة قبل التشغيل التالي
                    time.sleep(3600)  # 3600 ثانية = 1 ساعة

    thread = threading.Thread(target=approval_task, daemon=True)
    thread.start()
    handle = {"thread": thread, "stop_event": stop_event}
    _auto_approval_schedulers[app] = handle
    logger.info("✅ Auto-approval scheduler started")
    return handle
