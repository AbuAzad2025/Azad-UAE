"""
Billing Gateway Webhooks — processes Stripe/gateway events and provisions
purchased packages onto verified tenants.
"""

from __future__ import annotations

import hmac
import logging
from datetime import UTC, datetime

from flask import Blueprint, current_app, request

from extensions import csrf, limiter
from routes.payment_vault import WebhookDedupUnavailable
from utils.api_response import error_response, success_response
from utils.db_safety import atomic_transaction
from utils.feature_guards import install_feature_gate

logger = logging.getLogger(__name__)

billing_webhook_bp = Blueprint("billing_webhook", __name__, url_prefix="/billing-webhook")

install_feature_gate(billing_webhook_bp, "allow_custom_integrations")

_WEBHOOK_MAX_AGE = 300


def _reject_stale_timestamp(data: dict | None):
    if not data:
        return None
    ts = data.get("timestamp") or data.get("created")
    if ts is None:
        return None
    try:
        event_time = datetime.fromtimestamp(int(ts or 0), tz=UTC)
        if (datetime.now(UTC) - event_time).total_seconds() > _WEBHOOK_MAX_AGE:
            logger.warning("Billing webhook rejected: stale timestamp %s", ts)
            return error_response(message="Stale event", status_code=400)
    except (ValueError, TypeError):
        logger.debug("Could not parse webhook timestamp: %s", ts)
    return None


def _is_duplicate(provider: str, event_id: str | None) -> bool:
    """Read-only replay check. Fail closed when the cache is unavailable.

    The marker is written only after successful processing (see
    ``_mark_processed``), so a rejected/malformed event does not suppress the
    legitimate retry. Reuses the vault webhook dedup backend as the single
    source of truth.
    """
    from routes.payment_vault import _is_duplicate_webhook

    return _is_duplicate_webhook(provider, event_id, fail_closed=True)


def _mark_processed(provider: str, event_id: str | None) -> None:
    from routes.payment_vault import _mark_webhook_processed

    _mark_webhook_processed(provider, event_id)


def _release_dedup_claim(provider: str, event_id: str | None) -> None:
    """Release a claim we made but could not honour.

    ``_is_duplicate`` claims the key before any write so two concurrent copies
    of one event cannot both provision (a replay extends the subscription
    term). If the write then fails, the claim has to be released: otherwise
    the gateway's retry is answered ``200 duplicate`` while no tenant was
    provisioned — a failed provisioning reported as success. A release error
    is logged, never allowed to mask the original failure.
    """
    if not event_id:
        return
    try:
        from extensions import cache

        cache.delete(f"webhook:{provider}:{event_id}")
    except Exception:
        logger.exception("Could not release webhook dedup claim for %s %s", provider, event_id)


@billing_webhook_bp.route("/stripe", methods=["POST"])
@csrf.exempt
@limiter.limit("100 per minute")
def stripe_webhook():
    """Handle Stripe checkout.session.completed / invoice.payment_succeeded."""
    # Only a claim we made ourselves may be released: an event someone else
    # already claimed must keep its marker.
    claimed_event: tuple[str, str | None] | None = None

    def _drop_claim():
        nonlocal claimed_event
        if claimed_event is not None:
            _release_dedup_claim(*claimed_event)
            claimed_event = None

    try:
        payload = request.data
        sig = request.headers.get("Stripe-Signature", "")
        secret = current_app.config.get("STRIPE_WEBHOOK_SECRET")
        if not secret:
            logger.warning("Stripe webhook secret not configured")
            return error_response(message="Webhook not configured", status_code=503)

        import stripe as stripe_lib

        try:
            event = stripe_lib.Webhook.construct_event(payload, sig, secret)
        except stripe_lib.error.SignatureVerificationError:
            logger.warning("Stripe webhook signature verification failed")
            return error_response(message="Invalid signature", status_code=403)

        event_id = event.get("id")
        if _is_duplicate("stripe", event_id):
            return success_response(data={"status": "duplicate"})
        claimed_event = ("stripe", event_id)

        stale = _reject_stale_timestamp(event.get("data", {}).get("object", {}))
        if stale:
            _drop_claim()
            return stale

        event_type = event.get("type", "")
        session = event.get("data", {}).get("object", {})

        if event_type in ("checkout.session.completed", "invoice.payment_succeeded"):
            metadata = session.get("metadata", {})
            tenant_id = metadata.get("tenant_id")
            package_id = metadata.get("package_id")
            duration_type = metadata.get("duration_type", "monthly")
            purchase_id = metadata.get("purchase_id") or metadata.get("package_purchase_id")

            if not tenant_id or not package_id:
                logger.warning(
                    "Stripe webhook missing metadata: tenant_id=%s package_id=%s",
                    tenant_id,
                    package_id,
                )
                _drop_claim()
                return error_response(message="Missing metadata", status_code=400)

            from services.saas_provisioning_service import (
                SaaSProvisioningError,
                SaaSProvisioningService,
            )

            try:
                tenant_pk = int(tenant_id)
                package_pk = int(package_id)
            except (TypeError, ValueError):
                _drop_claim()
                return error_response(message="Invalid metadata ids", status_code=400)

            # The signed event may name any tenant; provisioning is only
            # permitted when a purchase row links that tenant to the package.
            try:
                purchase_pk = int(purchase_id) if purchase_id not in (None, "") else None
            except (TypeError, ValueError):
                _drop_claim()
                return error_response(message="Invalid purchase id", status_code=400)
            purchase_kwargs = {"purchase_id": purchase_pk} if purchase_pk else {"require_purchase": True}

            try:
                # The dedup key was already claimed above (before any write),
                # so the only work left is the provisioning write path. One
                # boundary commits it all; the flush-only service cannot end
                # this request's transaction early.
                with atomic_transaction("billing_webhook_stripe_provision"):
                    result = SaaSProvisioningService.activate_purchased_package(
                        tenant_id=tenant_pk,
                        package_id=package_pk,
                        duration_type=duration_type,
                        commit=False,
                        **purchase_kwargs,
                    )
                logger.info(
                    "Stripe webhook provisioned tenant %s with package %s",
                    tenant_id,
                    package_id,
                )
                _mark_processed("stripe", event_id)
                return success_response(data={"provisioning": result})
            except SaaSProvisioningError as exc:
                _drop_claim()
                logger.error("Stripe provisioning failed: %s", exc)
                return error_response(message="Provisioning failed", status_code=422)

        logger.info("Stripe webhook unhandled event type: %s", event_type)
        _mark_processed("stripe", event_id)
        return success_response(data={"status": "acknowledged"})

    except WebhookDedupUnavailable:
        # The claim was never made — _is_duplicate itself failed.
        logger.error("Stripe billing webhook dedup backend unavailable")
        return error_response(message="Webhook temporarily unavailable", status_code=503)
    except Exception:
        _drop_claim()
        logger.exception("Stripe billing webhook failed")
        return error_response(message="Webhook processing failed", status_code=500)


@billing_webhook_bp.route("/generic", methods=["POST"])
@csrf.exempt
@limiter.limit("100 per minute")
def generic_webhook():
    """Handle generic payment gateway webhook via JSON body.

    Owner manual override flow — after receiving payment via WhatsApp:
    ``curl -X POST /billing-webhook/generic \\
      -H 'Content-Type: application/json' \\
      -H 'X-Webhook-Secret: SHARED_SECRET' \\
      -d '{"event":"payment_succeeded","tenant_id":1,"package_id":2,"duration_type":"monthly","transaction_id":"manual-001"}'``

    Expected payload::
        {
            "event": "payment_succeeded",
            "tenant_id": 1,
            "package_id": 2,
            "duration_type": "monthly",
            "transaction_id": "manual-001"
        }
    """
    from services.saas_provisioning_service import (
        SaaSProvisioningError,
        SaaSProvisioningService,
    )

    claimed_event: tuple[str, str | None] | None = None

    def _drop_claim():
        nonlocal claimed_event
        if claimed_event is not None:
            _release_dedup_claim(*claimed_event)
            claimed_event = None

    try:
        secret = current_app.config.get("BILLING_WEBHOOK_SECRET")
        if not secret:
            logger.warning("Generic webhook rejected: BILLING_WEBHOOK_SECRET not configured")
            return error_response(message="Webhook not configured", status_code=503)
        provided = request.headers.get("X-Webhook-Secret", "")
        if not hmac.compare_digest(provided, secret):
            logger.warning("Generic webhook rejected: invalid secret")
            return error_response(message="Forbidden", status_code=403)

        data = request.get_json(silent=True)
        if not data:
            return error_response(message="Invalid JSON", status_code=400)

        stale = _reject_stale_timestamp(data)
        if stale:
            return stale

        event = data.get("event", "")
        transaction_id = data.get("transaction_id") or data.get("id")
        provider = data.get("provider", "generic")

        if _is_duplicate(provider, transaction_id):
            return success_response(data={"status": "duplicate"})
        claimed_event = (provider, transaction_id)

        if event not in (
            "payment_succeeded",
            "checkout.session.completed",
            "invoice.payment_succeeded",
        ):
            logger.info("Generic webhook unhandled event: %s", event)
            _mark_processed(provider, transaction_id)
            return success_response(data={"status": "acknowledged"})

        tenant_id = data.get("tenant_id")
        package_id = data.get("package_id")
        duration_type = data.get("duration_type", "monthly")
        purchase_id = data.get("purchase_id") or data.get("package_purchase_id")

        if not tenant_id or not package_id:
            _drop_claim()
            return error_response(message="tenant_id and package_id required", status_code=400)

        try:
            tenant_pk = int(tenant_id)
            package_pk = int(package_id)
            purchase_pk = int(purchase_id) if purchase_id not in (None, "") else None
        except (TypeError, ValueError):
            _drop_claim()
            return error_response(message="Invalid tenant_id or package_id", status_code=400)

        purchase_kwargs = {"purchase_id": purchase_pk} if purchase_pk else {"require_purchase": True}
        # Signature and dedup claim are already done above; everything the
        # flush-only provisioning service writes is committed by this single
        # boundary, or rolled back with it on failure.
        with atomic_transaction("billing_webhook_generic_provision"):
            result = SaaSProvisioningService.activate_purchased_package(
                tenant_id=tenant_pk,
                package_id=package_pk,
                duration_type=duration_type,
                commit=False,
                **purchase_kwargs,
            )

        logger.info(
            "Generic webhook provisioned tenant %s with package %s (tx=%s)",
            tenant_id,
            package_id,
            transaction_id,
        )
        _mark_processed(provider, transaction_id)
        return success_response(data={"provisioning": result})

    except SaaSProvisioningError as exc:
        _drop_claim()
        logger.error("Generic webhook provisioning failed: %s", exc)
        return error_response(message="Provisioning failed", status_code=422)
    except WebhookDedupUnavailable:
        # The claim was never made — _is_duplicate itself failed.
        logger.error("Generic billing webhook dedup backend unavailable")
        return error_response(message="Webhook temporarily unavailable", status_code=503)
    except Exception:
        _drop_claim()
        logger.exception("Generic billing webhook failed")
        return error_response(message="Webhook processing failed", status_code=500)


@billing_webhook_bp.route("/api/cron/check-subscriptions", methods=["POST"])
@csrf.exempt
@limiter.limit("10 per minute")
def cron_check_subscriptions():
    """Subscription lifecycle cron — detects expiring tenants, sends WhatsApp reminders, suspends expired ones."""
    from flask import abort

    from utils.billing_scheduler import run_subscription_check

    cron_secret = current_app.config.get("CRON_SECRET")
    if not cron_secret:
        logger.critical("Cron endpoint invoked but CRON_SECRET not configured")
        abort(503)
    # Header only: a secret in the query string lands in the access log, the
    # proxy log and the browser history. Compared with compare_digest so the
    # comparison does not leak the secret's length through its timing.
    import hmac

    provided = request.headers.get("X-Cron-Secret", "")
    if not provided or not hmac.compare_digest(provided, cron_secret):
        abort(403)

    try:
        result = run_subscription_check()
        return success_response(data=result)
    except Exception:
        logger.exception("Subscription cron check failed")
        return error_response(message="Cron check failed", status_code=500)
