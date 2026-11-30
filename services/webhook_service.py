"""Payment gateway webhook verification and processing."""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import UTC, datetime

from flask_babel import gettext
from sqlalchemy import or_

from extensions import db
from models import Donation, PackagePurchase
from services.notification_service import NotificationService
from utils.db_safety import atomic_transaction, release_session

logger = logging.getLogger(__name__)

# NOWPayments calls a settled payment "finished"; every internal record uses
# the canonical "completed" value. The raw gateway status is preserved for the
# audit trail and for the verified-payment guard.
_SETTLED_GATEWAY_STATUSES = frozenset(
    {"finished", "completed", "confirmed", "paid", "succeeded", "success", "approved", "captured"}
)
_FAILED_GATEWAY_STATUSES = frozenset({"failed", "expired", "refunded", "cancelled", "canceled"})


def normalize_gateway_status(value) -> str:
    """Normalise a signed gateway payload status into our own status vocabulary."""
    status = str(value or "").strip().lower()
    if status in _SETTLED_GATEWAY_STATUSES:
        return "completed"
    if status in _FAILED_GATEWAY_STATUSES:
        return "failed"
    return status


def _stamp_purchase_gateway_status(purchase, raw_status, normalized) -> None:
    """PackagePurchase has no gateway_status column; keep the signed status in its JSON."""
    details = dict(getattr(purchase, "payment_details", None) or {})
    details["gateway_status"] = normalized
    details["gateway_raw_status"] = str(raw_status or "").strip()
    purchase.payment_details = details


class WebhookService:
    @staticmethod
    def verify_nowpayments_signature(payload, signature, ipn_secret):
        # Accept the active secret and the previous one during a rotation
        # overlap window. Passing a list keeps older single-secret callers
        # working unchanged.
        secrets = ipn_secret if isinstance(ipn_secret, (list, tuple, set)) else [ipn_secret]
        secrets = [secret for secret in secrets if secret]
        if not secrets:
            logger.warning("NOWPayments IPN secret not configured")
            return False

        return any(
            hmac.compare_digest(
                hmac.new(secret.encode("utf-8"), payload, hashlib.sha512).hexdigest(),
                signature,
            )
            for secret in secrets
        )

    @staticmethod
    def process_nowpayments_webhook(data):
        try:
            payment_id = data.get("payment_id")
            payment_status = data.get("payment_status")
            order_id = data.get("order_id", "")

            logger.info("NOWPayments webhook received: %s - %s", payment_id, payment_status)

            if order_id.startswith("PURCHASE_"):
                return WebhookService._process_purchase_webhook(data)
            if order_id.startswith("DONATION_"):
                return WebhookService._process_donation_webhook(data)
            if order_id.startswith("STORE_"):
                return WebhookService._process_store_order_webhook(data)

            logger.warning("Unknown order type: %s", order_id)
            return {"success": False, "error": "Unknown order type"}

        except Exception as exc:
            # Each handler owns a boundary that rolls back its own work, but a
            # statement that failed *before* a boundary was reached can leave
            # the shared session aborted. Clear it here so the next webhook on
            # this session cannot surface as PendingRollbackError, and keep the
            # original exception in the log rather than swallowing it.
            logger.exception("Webhook processing error: %s", exc)
            release_session("nowpayments_webhook_failure")
            return {"success": False, "error": "Webhook processing failed"}

    @staticmethod
    def _process_purchase_webhook(data):
        payment_status = data.get("payment_status")
        payment_id = data.get("payment_id")
        normalized_status = normalize_gateway_status(payment_status)

        purchase = PackagePurchase.query.filter_by(transaction_id=payment_id).first()

        if not purchase:
            logger.warning("Purchase not found for payment_id: %s", payment_id)
            return {"success": False, "error": "Purchase not found"}

        # One boundary covers the whole handler: the signed status stamp, the
        # status flip, provisioning, the notification and the replay
        # short-circuit. The stamp must be inside it, because an idempotent
        # replay returns before the old trailing boundary and would otherwise
        # leave the stored gateway status older than the verified IPN.
        with atomic_transaction("webhook_process_purchase"):
            # The payload is signature-verified by the route: its status is the
            # only trustworthy evidence of settlement for this purchase.
            _stamp_purchase_gateway_status(purchase, payment_status, normalized_status)
            db.session.flush()

            if (
                payment_status == "finished"
                and purchase.payment_status == "completed"
                and purchase.activation_status == "activated"
            ):
                logger.info("Purchase %s already activated and provisioned (idempotent)", purchase.id)
                return {
                    "success": True,
                    "message": "Purchase already activated (idempotent)",
                }

            if payment_status == "finished":
                purchase.payment_status = "completed"
                purchase.activation_status = "activated"
                if purchase.activation_date is None:
                    purchase.activation_date = datetime.now(UTC)

                # Provisioning sets subscription_start/end and the package
                # limits; flipping the purchase status alone never activated
                # the tenant. commit=False leaves this handler's boundary as
                # the only commit, so a partial failure cannot strand a
                # provisioned tenant next to an unactivated purchase.
                WebhookService._provision_purchase(purchase, source="webhook")

                NotificationService.notify_purchase_activated(
                    purchase.package.name_ar if purchase.package else "N/A",
                    purchase.customer_name,
                )

                logger.info("Purchase %s completed and activated", purchase.id)

            elif normalized_status == "failed":
                purchase.payment_status = "failed"
                logger.warning("Purchase %s failed", purchase.id)

            db.session.flush()

        return {"success": True, "message": f"Purchase updated to {payment_status}"}

    @staticmethod
    def _provision_purchase(purchase, *, source: str) -> bool:
        """Bind a verified purchase to its tenant with an ownership check."""
        from services.saas_provisioning_service import SaaSProvisioningService

        tenant_id = getattr(purchase, "tenant_id", None)
        package_id = getattr(purchase, "package_id", None)
        if not tenant_id or not package_id:
            # Returning False here used to be ignored by the caller, which went
            # on to mark the purchase "completed"/"activated" and answer the
            # signed IPN with success even though nothing was provisioned. That
            # is a false success: raise inside the caller's boundary instead,
            # so the status flip rolls back and the dispatcher reports failure.
            raise RuntimeError(f"Purchase {getattr(purchase, 'id', None)} cannot be provisioned: no tenant/package")
        details = getattr(purchase, "payment_details", None) or {}
        duration_type = details.get("duration_type") or getattr(purchase, "duration_type", None) or "monthly"
        try:
            SaaSProvisioningService.activate_purchased_package(
                tenant_id=int(tenant_id),
                package_id=int(package_id),
                duration_type=str(duration_type),
                purchase_id=int(purchase.id),
                commit=False,
            )
            return True
        except Exception:
            logger.exception("Purchase %s provisioning failed (%s)", purchase.id, source)
            raise

    @staticmethod
    def _process_donation_webhook(data):
        from services.donation_gl_service import DonationGLService

        payment_status = data.get("payment_status")
        payment_id = data.get("payment_id")
        normalized_status = normalize_gateway_status(payment_status)

        donation = Donation.query.filter(
            or_(
                Donation.transaction_hash == payment_id,
                Donation.gateway_transaction_id == payment_id,
            ),
        ).first()

        if not donation:
            logger.warning("Donation not found for payment_id: %s", payment_id)
            return {"success": False, "error": "Donation not found"}

        # One boundary for every path, including the replay short-circuit. The
        # signed status is stamped inside it so a completed replay can never
        # return with a stale gateway_status still in the session.
        with atomic_transaction("webhook_process_donation"):
            # Signed payload: stamp it before any status decision, including on
            # a replay, so the stored gateway state can never be older than the
            # IPN.
            donation.gateway_status = normalized_status
            db.session.flush()

            if normalized_status == "completed" and donation.status == "completed":
                return {
                    "success": True,
                    "message": "Donation already completed (idempotent)",
                }

            if normalized_status == "completed":
                # complete_donation() opens its own boundary; nested boundaries
                # are SAVEPOINTs, so the single outer commit still owns this.
                DonationGLService.complete_donation(donation, source="webhook")

                NotificationService.notify_payment_received(
                    float(donation.amount_usd),
                    donation.donor_name or gettext("مجهول"),
                    donation.payment_method,
                )

                logger.info("Donation %s completed", donation.id)

            elif normalized_status == "failed":
                donation.status = "failed"
                logger.warning("Donation %s failed", donation.id)

            db.session.flush()

        return {"success": True, "message": f"Donation updated to {payment_status}"}

    @staticmethod
    def _process_store_order_webhook(data):
        from models import Sale
        from services.store_online_payment_service import StoreOnlinePaymentService
        from services.store_order_service import StoreOrderService

        payment_status = data.get("payment_status")
        payment_id = str(data.get("payment_id", ""))
        order_id = data.get("order_id", "")

        parsed = StoreOnlinePaymentService.parse_store_order_id(order_id)
        if not parsed:
            return {"success": False, "error": "Invalid store order id"}

        sale_id, tenant_id = parsed
        sale = Sale.query.filter_by(
            id=sale_id,
            tenant_id=tenant_id,
            source="online_store",
        ).first()
        if not sale:
            return {"success": False, "error": "Store sale not found"}

        if payment_id and sale.checkout_gateway_ref and sale.checkout_gateway_ref != payment_id:
            logger.warning("Gateway ref mismatch for sale %s", sale.sale_number)

        if payment_status == "finished" and sale.status == "confirmed":
            from services.azad_platform_fee_service import AzadPlatformFeeService

            AzadPlatformFeeService.record_store_online_fee(
                sale,
                gateway_reference=payment_id or getattr(sale, "checkout_gateway_ref", None),
            )
            with atomic_transaction("webhook_process_store_order"):
                db.session.flush()

            return {
                "success": True,
                "message": "Store order already confirmed (idempotent)",
            }

        if payment_status == "finished":
            if sale.status != "confirmed":  # pragma: no cover - finished+confirmed returns above
                try:
                    with atomic_transaction("webhook_confirm_store_order"):
                        StoreOrderService.confirm_order(sale, mark_paid=True)
                except ValueError as exc:
                    logger.warning("Store order confirm skipped: %s", exc)
            logger.info("Store order %s paid via gateway", sale.sale_number)
        elif payment_status in ("failed", "expired", "refunded"):
            if sale.status == "pending":
                with atomic_transaction("webhook_cancel_store_order"):
                    StoreOrderService.cancel_order(sale)
            logger.warning("Store order %s payment %s", sale.sale_number, payment_status)

        return {"success": True, "message": f"Store order updated to {payment_status}"}

    @staticmethod
    def verify_stripe_signature(payload, signature, webhook_secret):
        secrets = webhook_secret if isinstance(webhook_secret, (list, tuple, set)) else [webhook_secret]
        secrets = [secret for secret in secrets if secret]
        if not secrets:
            logger.warning("Stripe webhook secret not configured")
            return False

        for secret in secrets:
            try:
                # The SDK is optional — import inside the guarded block so a
                # missing dependency fails closed instead of raising a 500.
                import stripe

                stripe.Webhook.construct_event(payload, signature, secret)
                return True
            except Exception as e:
                logger.error("Stripe signature verification failed: %s", e)
        return False

    @staticmethod
    def process_stripe_webhook(data):
        try:
            event_type = data.get("type")
            event_data = data.get("data", {}).get("object", {})

            logger.info("Stripe webhook received: %s", event_type)

            if event_type == "payment_intent.succeeded":
                return WebhookService._process_stripe_payment_success(event_data)
            if event_type == "payment_intent.payment_failed":
                return WebhookService._process_stripe_payment_failed(event_data)

            logger.info("Unhandled Stripe event: %s", event_type)
            return {"success": True, "message": "Event acknowledged"}

        except Exception as exc:
            # No Stripe branch writes here yet, but keep the session usable if
            # a handler fails after an aborted statement and preserve the
            # original exception in the log.
            logger.exception("Stripe webhook processing error: %s", exc)
            release_session("stripe_webhook_failure")
            return {"success": False, "error": "Webhook processing failed"}

    @staticmethod
    def _process_stripe_payment_success(payment_intent):
        amount = payment_intent.get("amount") / 100
        customer_email = payment_intent.get("receipt_email")

        logger.info("Stripe payment succeeded: $%s from %s", amount, customer_email)

        NotificationService.notify_payment_received(
            amount,
            customer_email or "Unknown",
            "Stripe",
        )

        return {"success": True, "message": "Payment processed"}

    @staticmethod
    def _process_stripe_payment_failed(payment_intent):
        customer_email = payment_intent.get("receipt_email")
        error_message = payment_intent.get("last_payment_error", {}).get("message", "Unknown error")

        logger.warning("Stripe payment failed for %s: %s", customer_email, error_message)

        NotificationService.notify_security_alert(
            gettext("فشل دفعة Stripe"),
            gettext(f"فشلت دفعة من {customer_email}: {error_message}"),
        )

        return {"success": True, "message": "Payment failure processed"}
