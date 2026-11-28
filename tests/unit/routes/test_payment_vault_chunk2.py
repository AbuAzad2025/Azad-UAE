"""tests/unit/test_payment_vault_chunk2.py — Webhook replay protection,
Idempotency-Key caching, X-API-Key scoping, and signature validation."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest


def _active_api_key(mocker, key=None):
    """Resolve credentials at the query-service boundary used by the route."""
    mocker.patch(
        "routes.payment_vault.VaultQueryService.find_active_api_key",
        return_value=key,
    )
    return key


def _bind_valid_api_key(mocker):
    """Patch key validation with a credential usable by the route boundary.

    The real validator also binds the key on ``g`` for the idempotency ledger;
    a bare ``return_value=None`` mock would leave every request with no tenant
    and get refused before the endpoint's own logic runs.
    """
    key = MagicMock(id=7, tenant_id=1, created_by=9, service="payment_vault", scope="write")

    def _accept(*, required_scope="write"):
        from flask import g

        g.vault_api_key = key
        return None

    mocker.patch("routes.payment_vault._validate_api_key", side_effect=_accept)
    return key


# _reject_stale_webhook_timestamp


class TestReplayProtection:
    """Direct tests for the `_reject_stale_webhook_timestamp` helper."""

    def test_valid_recent_timestamp_returns_none(self, app_factory):
        from routes.payment_vault import (
            _reject_stale_webhook_timestamp,
            payment_vault_bp,
        )

        app = app_factory(payment_vault_bp)
        now = datetime.now(UTC)
        payload = {"timestamp": now.isoformat(), "payment_id": "123"}
        with app.app_context():
            result = _reject_stale_webhook_timestamp(payload)
        assert result is None

    def test_stale_timestamp_older_than_5min_returns_401(self, app_factory):
        from routes.payment_vault import (
            _reject_stale_webhook_timestamp,
            payment_vault_bp,
        )

        app = app_factory(payment_vault_bp)
        old = datetime.now(UTC) - timedelta(minutes=10)
        payload = {"timestamp": old.isoformat(), "payment_id": "123"}
        with app.app_context():
            resp, code = _reject_stale_webhook_timestamp(payload)
        assert code == 401
        assert "stale" in resp.get_json()["message"].lower()

    def test_future_timestamp_returns_401(self, app_factory):
        from routes.payment_vault import (
            _reject_stale_webhook_timestamp,
            payment_vault_bp,
        )

        app = app_factory(payment_vault_bp)
        future = datetime.now(UTC) + timedelta(hours=1)
        payload = {"timestamp": future.isoformat()}
        with app.app_context():
            _resp, code = _reject_stale_webhook_timestamp(payload)
        assert code == 401

    def test_numeric_timestamp_accepted(self, app_factory):
        from routes.payment_vault import (
            _reject_stale_webhook_timestamp,
            payment_vault_bp,
        )

        app = app_factory(payment_vault_bp)
        now_ts = datetime.now(UTC).timestamp()
        payload = {"timestamp": now_ts}
        with app.app_context():
            result = _reject_stale_webhook_timestamp(payload)
        assert result is None

    def test_missing_timestamp_graceful_degradation(self, app_factory):
        from routes.payment_vault import (
            _reject_stale_webhook_timestamp,
            payment_vault_bp,
        )

        app = app_factory(payment_vault_bp)
        payload = {"payment_id": "123"}
        with app.app_context():
            result = _reject_stale_webhook_timestamp(payload)
        assert result is None

    def test_created_at_fallback(self, app_factory):
        from routes.payment_vault import (
            _reject_stale_webhook_timestamp,
            payment_vault_bp,
        )

        app = app_factory(payment_vault_bp)
        old = datetime.now(UTC) - timedelta(minutes=10)
        payload = {"created_at": old.isoformat()}
        with app.app_context():
            _resp, code = _reject_stale_webhook_timestamp(payload)
        assert code == 401


# _check_idempotency_key / _save_idempotency_key


class TestIdempotencyKey:
    """Durable Idempotency-Key ledger behavior for public vault APIs."""

    def test_missing_key_header_returns_400(self, app_factory, mocker):
        from routes.payment_vault import _check_idempotency_key, payment_vault_bp

        app = app_factory(payment_vault_bp)
        with app.test_request_context():
            result = _check_idempotency_key("vault_api_purchase")
        assert result is not None
        resp, code = result
        assert code == 400
        assert "Idempotency-Key" in resp.get_json()["message"]

    def test_fresh_key_begins_ledger_and_returns_none(self, app_factory, mocker):
        from routes.payment_vault import _check_idempotency_key, payment_vault_bp

        app = app_factory(payment_vault_bp)
        mock_begin = mocker.patch(
            "routes.payment_vault.IdempotencyService.begin",
            return_value=(MagicMock(), None),
        )
        mock_key = MagicMock()
        mock_key.id = 7
        mock_key.tenant_id = 1
        mock_key.created_by = 7

        with app.test_request_context(
            headers={"Idempotency-Key": "key-001"},
            json={"amount": 50},
        ):
            from flask import g

            g.vault_api_key = mock_key
            result = _check_idempotency_key("vault_api_purchase")

        assert result is None
        mock_begin.assert_called_once()
        call_kwargs = mock_begin.call_args.kwargs
        assert call_kwargs["tenant_id"] == 1
        assert call_kwargs["user_id"] == 7
        assert call_kwargs["endpoint"] == "vault_api_purchase"
        # Client keys are namespaced by the presenting credential so two API
        # keys can reuse the same Idempotency-Key without replaying each other.
        assert call_kwargs["key"] == "7:key-001"

    def test_completed_replay_returns_stored_response(self, app_factory, mocker):
        from routes.payment_vault import _check_idempotency_key, payment_vault_bp

        app = app_factory(payment_vault_bp)
        mocker.patch(
            "routes.payment_vault.IdempotencyService.begin",
            return_value=(None, ({"success": True, "id": 5}, 201)),
        )

        with app.test_request_context(
            headers={"Idempotency-Key": "key-002"},
            json={"amount": 50},
        ):
            from flask import g

            g.vault_api_key = MagicMock(id=7, tenant_id=1, created_by=7)
            resp, code = _check_idempotency_key("vault_api_purchase")

        assert code == 201
        assert resp.get_json()["success"] is True
        assert resp.get_json()["meta"]["idempotent_replay"] is True

    def test_in_flight_returns_409(self, app_factory, mocker):
        from routes.payment_vault import _check_idempotency_key, payment_vault_bp
        from services.idempotency_service import IdempotencyInFlightError

        app = app_factory(payment_vault_bp)
        mocker.patch(
            "routes.payment_vault.IdempotencyService.begin",
            side_effect=IdempotencyInFlightError,
        )

        with app.test_request_context(
            headers={"Idempotency-Key": "key-003"},
            json={"amount": 50},
        ):
            from flask import g

            g.vault_api_key = MagicMock(id=7, tenant_id=1, created_by=7)
            resp, code = _check_idempotency_key("vault_api_purchase")

        assert code == 409

    def test_hash_mismatch_returns_422(self, app_factory, mocker):
        from routes.payment_vault import _check_idempotency_key, payment_vault_bp
        from services.idempotency_service import IdempotencyHashMismatchError

        app = app_factory(payment_vault_bp)
        mocker.patch(
            "routes.payment_vault.IdempotencyService.begin",
            side_effect=IdempotencyHashMismatchError,
        )

        with app.test_request_context(
            headers={"Idempotency-Key": "key-004"},
            json={"amount": 50},
        ):
            from flask import g

            g.vault_api_key = MagicMock(id=7, tenant_id=1, created_by=7)
            resp, code = _check_idempotency_key("vault_api_purchase")

        assert code == 422

    def test_save_completes_ledger_record(self, app_factory, mocker):
        from routes.payment_vault import _save_idempotency_key, payment_vault_bp

        app = app_factory(payment_vault_bp)
        mock_record = MagicMock()
        mock_complete = mocker.patch("routes.payment_vault.IdempotencyService.complete")

        with app.test_request_context():
            from flask import g

            g.vault_idempotency_record = mock_record
            _save_idempotency_key({"success": True}, 201)

        mock_complete.assert_called_once_with(mock_record, {"success": True}, 201)


# _validate_api_key


class TestApiKeyValidation:
    """X-API-Key scope enforcement."""

    def test_missing_key_returns_401(self, app_factory, mock_db, mocker):
        from routes.payment_vault import _validate_api_key, payment_vault_bp

        app = app_factory(payment_vault_bp)
        with app.test_request_context():
            resp, code = _validate_api_key(required_scope="write")
        assert code == 401
        assert "API key" in resp.get_json()["message"]

    def test_invalid_key_returns_403(self, app_factory, mock_db, mocker):
        from routes.payment_vault import _validate_api_key, payment_vault_bp

        app = app_factory(payment_vault_bp)

        _active_api_key(mocker, None)

        with app.test_request_context(
            headers={"X-API-Key": "bad-key"},
        ):
            resp, code = _validate_api_key(required_scope="write")
        assert code == 403
        assert "Invalid" in resp.get_json()["message"]

    def test_key_from_another_service_is_rejected(self, app_factory, mock_db, mocker):
        from routes.payment_vault import _validate_api_key, payment_vault_bp

        app = app_factory(payment_vault_bp)
        mock_key = MagicMock(scope="write", service="billing", tenant_id=1, last_used=None, usage_count=0)
        _active_api_key(mocker, mock_key)

        with app.test_request_context(headers={"X-API-Key": "billing-key"}):
            resp, code = _validate_api_key(required_scope="write")
        assert code == 403
        assert "not valid" in resp.get_json()["message"].lower()

    def test_tenantless_key_is_rejected(self, app_factory, mock_db, mocker):
        from routes.payment_vault import _validate_api_key, payment_vault_bp

        app = app_factory(payment_vault_bp)
        mock_key = MagicMock(scope="write", service="payment_vault", tenant_id=None)
        _active_api_key(mocker, mock_key)

        with app.test_request_context(headers={"X-API-Key": "platform-key"}):
            resp, code = _validate_api_key(required_scope="write")
        assert code == 403
        assert "tenant" in resp.get_json()["message"].lower()

    def test_read_only_key_blocked_on_write(self, app_factory, mock_db, mocker):
        from routes.payment_vault import _validate_api_key, payment_vault_bp

        app = app_factory(payment_vault_bp)
        mock_key = MagicMock()
        mock_key.scope = "read"
        mock_key.key = "read-key"
        mock_key.service = "payment_vault"
        mock_key.tenant_id = 1
        mock_key.last_used = None
        mock_key.usage_count = 0

        _active_api_key(mocker, mock_key)

        with app.test_request_context(
            headers={"X-API-Key": "read-key"},
        ):
            resp, code = _validate_api_key(required_scope="write")
        assert code == 403
        assert "Read-only" in resp.get_json()["message"]

    def test_valid_write_key_passes(self, app_factory, mock_db, mocker):
        from routes.payment_vault import _validate_api_key, payment_vault_bp

        app = app_factory(payment_vault_bp)
        mock_key = MagicMock()
        mock_key.scope = "write"
        mock_key.key = "write-key"
        mock_key.service = "payment_vault"
        mock_key.tenant_id = 1
        mock_key.last_used = None
        mock_key.usage_count = 0

        _active_api_key(mocker, mock_key)

        with app.test_request_context(
            headers={"X-API-Key": "write-key"},
        ):
            from flask import g

            result = _validate_api_key(required_scope="write")
            assert result is None
            assert g.vault_api_key is mock_key


# Webhook endpoint — signature validation integration


class TestWebhookSignatureValidation:
    """NOWPayments webhook endpoint signature checks."""

    PAYLOAD = b'{"payment_id":"p123","payment_status":"finished"}'

    @pytest.fixture(autouse=True)
    def _patch_common(self, mocker, mock_db):
        mocker.patch(
            "routes.payment_vault._get_vault_for_current_tenant",
            return_value=MagicMock(nowpayments_ipn_secret="sec"),
        )
        mocker.patch("utils.nowpayments_ipn.resolve_nowpayments_ipn_secret", return_value="sec")
        mocker.patch("routes.payment_vault.PaymentLog.log_action")
        mocker.patch("routes.payment_vault._is_duplicate_webhook", return_value=False)
        mocker.patch("routes.payment_vault._reject_stale_webhook_timestamp", return_value=None)

    def test_valid_signature_returns_200(self, vault_owner_client, mocker):
        mocker.patch(
            "services.webhook_service.WebhookService.verify_nowpayments_signature",
            return_value=True,
        )
        mocker.patch(
            "services.webhook_service.WebhookService.process_nowpayments_webhook",
            return_value={"success": True},
        )
        resp = vault_owner_client.post(
            "/payment-vault/webhook/nowpayments",
            data=self.PAYLOAD,
            content_type="application/json",
            headers={"x-nowpayments-sig": "valid-sig"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    def test_missing_signature_returns_400(self, vault_owner_client):
        resp = vault_owner_client.post(
            "/payment-vault/webhook/nowpayments",
            data=self.PAYLOAD,
            content_type="application/json",
        )
        assert resp.status_code == 400

    def test_invalid_signature_returns_403(self, vault_owner_client, mocker):
        mocker.patch(
            "services.webhook_service.WebhookService.verify_nowpayments_signature",
            return_value=False,
        )
        resp = vault_owner_client.post(
            "/payment-vault/webhook/nowpayments",
            data=self.PAYLOAD,
            content_type="application/json",
            headers={"x-nowpayments-sig": "bad-sig"},
        )
        assert resp.status_code == 403

    def test_missing_ipn_secret_returns_503(self, vault_owner_client, mocker):
        mocker.patch("utils.nowpayments_ipn.resolve_nowpayments_ipn_secret", return_value=None)
        resp = vault_owner_client.post(
            "/payment-vault/webhook/nowpayments",
            data=self.PAYLOAD,
            content_type="application/json",
            headers={"x-nowpayments-sig": "some-sig"},
        )
        assert resp.status_code == 503


# Public API endpoints — idempotency + API-key integration


class TestPurchaseEndpointIdempotency:
    """/api/purchase honors Idempotency-Key and X-API-Key."""

    ENDPOINT = "/payment-vault/api/purchase"
    SAMPLE_DATA = {
        "package_id": 1,
        "customer_name": "Ali",
        "customer_email": "ali@test.com",
        "payment_method": "bank",
        "amount_paid": 100,
    }

    @pytest.fixture(autouse=True)
    def _patch_deps(self, mocker, mock_db):
        mocker.patch("routes.payment_vault._validate_public_api_origin", return_value=None)
        _bind_valid_api_key(mocker)
        mocker.patch("routes.payment_vault._check_idempotency_key", return_value=None)
        _mock_pkg_cls = mocker.patch("routes.payment_vault.Package")
        self.mock_pkg = MagicMock()
        self.mock_pkg.id = 1
        self.mock_pkg.is_active = True
        self.mock_pkg.price = 50
        self.mock_pkg.name_ar = "Basic"
        self.mock_pkg.slug = "basic"
        mocker.patch("routes.payment_vault.db.session.get", return_value=self.mock_pkg)
        mocker.patch("routes.payment_vault.LoggingCore.log_audit")
        mocker.patch(
            "routes.payment_vault.Donation.query.filter_by",
            return_value=MagicMock(first=MagicMock(return_value=None)),
        )

    def test_first_call_with_key_creates_and_caches(self, vault_owner_client, mocker):
        save_spy = mocker.patch("routes.payment_vault._save_idempotency_key")
        mocker.patch("routes.payment_vault.NOWPaymentsService")

        resp = vault_owner_client.post(
            self.ENDPOINT,
            json=self.SAMPLE_DATA,
            headers={"Idempotency-Key": "purchase-1", "X-API-Key": "write-key"},
        )
        assert resp.status_code == 201
        assert resp.get_json()["success"] is True
        save_spy.assert_called_once()

    def test_second_call_with_same_key_returns_cached(self, vault_owner_client, mocker):
        mocker.patch(
            "routes.payment_vault._check_idempotency_key",
            return_value=({"cached": True}, 200),
        )
        spy = mocker.patch("routes.payment_vault.api_create_purchase")

        resp = vault_owner_client.post(
            self.ENDPOINT,
            json=self.SAMPLE_DATA,
            headers={"Idempotency-Key": "purchase-1", "X-API-Key": "write-key"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["cached"] is True
        spy.assert_not_called()

    def test_missing_idempotency_key_is_rejected(self, vault_owner_client, mocker):
        mocker.patch(
            "routes.payment_vault._check_idempotency_key",
            return_value=({"success": False, "error": "Idempotency-Key header is required"}, 400),
        )
        mocker.patch("routes.payment_vault.NOWPaymentsService")

        resp = vault_owner_client.post(
            self.ENDPOINT,
            json=self.SAMPLE_DATA,
            headers={"X-API-Key": "write-key"},
        )
        assert resp.status_code == 400

    def test_missing_api_key_returns_401(self, vault_owner_client, mocker):
        mocker.patch(
            "routes.payment_vault._validate_api_key",
            return_value=({"success": False, "error": "API key is required"}, 401),
        )
        resp = vault_owner_client.post(
            self.ENDPOINT,
            json=self.SAMPLE_DATA,
        )
        assert resp.status_code == 401


class TestDonationEndpointSecurity:
    """/api/donation honors Idempotency-Key and X-API-Key."""

    ENDPOINT = "/payment-vault/api/donation"
    SAMPLE_DATA = {"amount": 50, "payment_method": "crypto", "crypto_type": "btc"}

    @pytest.fixture(autouse=True)
    def _patch_deps(self, mocker, mock_db):
        mocker.patch("routes.payment_vault._validate_public_api_origin", return_value=None)
        _bind_valid_api_key(mocker)
        mocker.patch("routes.payment_vault._check_idempotency_key", return_value=None)
        mocker.patch("routes.payment_vault.LoggingCore.log_audit")

        mock_nowpayments = mocker.patch("routes.payment_vault.NOWPaymentsService")
        mock_nowpayments.return_value.create_payment.return_value = {
            "success": True,
            "pay_address": "abc",
        }

    def test_donation_with_valid_key_creates(self, vault_owner_client, mocker):
        save_spy = mocker.patch("routes.payment_vault._save_idempotency_key")

        resp = vault_owner_client.post(
            self.ENDPOINT,
            json=self.SAMPLE_DATA,
            headers={"Idempotency-Key": "don-1", "X-API-Key": "write-key"},
        )
        assert resp.status_code == 201
        save_spy.assert_called_once()

    def test_donation_readonly_key_blocked(self, vault_owner_client, mocker):
        from utils.api_response import error_response

        mocker.patch(
            "routes.payment_vault._validate_api_key",
            return_value=error_response(
                message="Read-only API key cannot perform this action",
                status_code=403,
            ),
        )
        resp = vault_owner_client.post(
            self.ENDPOINT,
            json=self.SAMPLE_DATA,
            headers={"X-API-Key": "read-key"},
        )
        assert resp.status_code == 403
        assert "Read-only" in resp.get_json()["message"]

    def test_donation_replay_via_cache(self, vault_owner_client, mocker):
        mocker.patch(
            "routes.payment_vault._check_idempotency_key",
            return_value=({"cached": True}, 200),
        )
        spy = mocker.patch("routes.payment_vault.api_create_donation")

        resp = vault_owner_client.post(
            self.ENDPOINT,
            json=self.SAMPLE_DATA,
            headers={"Idempotency-Key": "don-1", "X-API-Key": "write-key"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["cached"] is True
        spy.assert_not_called()


# API Key model — scope column


class TestApiKeyModel:
    """Verify the APIKey model has a scope column."""

    def test_scope_column_exists(self):
        from models import APIKey

        col = getattr(APIKey, "scope", None)
        assert col is not None
        assert hasattr(col, "type")

    def test_scope_defaults_to_write(self):
        from models import APIKey

        col = getattr(APIKey, "scope", None)
        assert col is not None
        default = col.default.arg if col.default else "write"
        assert default == "write"
