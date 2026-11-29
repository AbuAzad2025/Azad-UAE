"""Wave 3D — payment-vault webhook audit rows and session cleanup.

``PaymentLog.log_action`` is flush-only. Without an owning boundary the audit
row is dropped at teardown, and a broad except that swallowed a failed DB
statement left the shared session aborted for the next request.
"""

from __future__ import annotations

import uuid
from contextlib import suppress

import pytest
from sqlalchemy import text

from extensions import db
from models.payment_vault import PaymentLog, PaymentVault


@pytest.fixture
def real_vault(db_session, mocker):
    """A persisted vault returned by the route's tenant-vault helper."""
    vault = PaymentVault(
        tenant_id=None,
        vault_name=f"W3D Vault {uuid.uuid4().hex[:8]}",
        vault_password_hash="test-hash",
        is_locked=False,
        nowpayments_ipn_secret="ipn-secret",
        stripe_webhook_secret="whsec-secret",
    )
    db_session.add(vault)
    db_session.flush()
    mocker.patch("routes.payment_vault._get_vault_for_current_tenant", return_value=vault)
    mocker.patch("routes.payment_vault._is_duplicate_webhook", return_value=False)
    # A real test database has no IntegrationSettings row, and the helper
    # fails closed. Signature verification is patched in each test, so the
    # rotated-secret candidates are irrelevant here.
    mocker.patch(
        "services.integration_service.IntegrationService.webhook_secret_candidates",
        return_value=[],
    )
    return vault


def _post(app, path, payload, headers):
    with app.test_client() as client:
        return client.post(
            path,
            data=payload,
            content_type="application/json",
            headers=headers,
        )


class TestWebhookAuditPersisted:
    def test_nowpayments_audit_row_committed(self, app, db_session, real_vault, mocker):
        mocker.patch(
            "services.webhook_service.WebhookService.verify_nowpayments_signature",
            return_value=True,
        )
        mocker.patch(
            "services.webhook_service.WebhookService.process_nowpayments_webhook",
            return_value={"success": True, "message": "ok"},
        )

        response = _post(
            app,
            "/payment-vault/webhook/nowpayments",
            b'{"payment_id":"w3d-np-1","payment_status":"finished"}',
            {"x-nowpayments-sig": "sig"},
        )

        assert response.status_code == 200
        db_session.expire_all()
        rows = PaymentLog.query.filter_by(
            vault_id=real_vault.id,
            action="nowpayments_webhook_received",
        ).all()
        assert len(rows) == 1
        assert rows[0].transaction_id == "w3d-np-1"

    def test_stripe_audit_row_committed(self, app, db_session, real_vault, mocker):
        mocker.patch(
            "services.webhook_service.WebhookService.verify_stripe_signature",
            return_value=True,
        )
        mocker.patch(
            "services.webhook_service.WebhookService.process_stripe_webhook",
            return_value={"success": True, "message": "ok"},
        )

        response = _post(
            app,
            "/payment-vault/webhook/stripe",
            b'{"id":"evt-w3d-1","type":"payment_intent.succeeded"}',
            {"Stripe-Signature": "sig"},
        )

        assert response.status_code == 200
        db_session.expire_all()
        rows = PaymentLog.query.filter_by(
            vault_id=real_vault.id,
            action="stripe_webhook_received",
        ).all()
        assert len(rows) == 1
        assert "payment_intent.succeeded" in rows[0].description


class TestWebhookFailureLeavesCleanSession:
    @pytest.mark.parametrize(
        ("path", "payload", "headers", "verify_target"),
        [
            (
                "/payment-vault/webhook/nowpayments",
                b'{"payment_id":"w3d-np-fail","payment_status":"finished"}',
                {"x-nowpayments-sig": "sig"},
                "services.webhook_service.WebhookService.verify_nowpayments_signature",
            ),
            (
                "/payment-vault/webhook/stripe",
                b'{"id":"evt-w3d-fail","type":"payment_intent.succeeded"}',
                {"Stripe-Signature": "sig"},
                "services.webhook_service.WebhookService.verify_stripe_signature",
            ),
        ],
    )
    def test_failed_audit_write_is_rolled_back(
        self, app, db_session, real_vault, mocker, caplog, path, payload, headers, verify_target
    ):
        mocker.patch(verify_target, return_value=True)

        def _boom(**_kwargs):
            with suppress(Exception):
                db.session.execute(text("SELECT 1/0"))  # abort the transaction
            raise RuntimeError("audit boom")

        mocker.patch("routes.payment_vault.PaymentLog.log_action", side_effect=_boom)

        response = _post(app, path, payload, headers)

        assert response.status_code == 500
        assert "audit boom" in caplog.text
        assert db.session.execute(text("SELECT 1")).scalar() == 1
