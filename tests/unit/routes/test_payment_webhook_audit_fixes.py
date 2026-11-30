"""T-12/T-18 — a failed provisioning must not be cached as a replay success.

The billing webhook routes claim the dedup key *before* writing, because a
replayed success would extend a subscription term. The claim has to be
released when the provisioning write fails: otherwise the gateway's retry is
answered ``200 duplicate`` while no tenant was ever provisioned. These tests
drive the real routes through the test client with an in-memory dedup cache so
the claim lifecycle is observable.
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from services.saas_provisioning_service import SaaSProvisioningError
from utils.db_safety import atomic_transaction as real_atomic_transaction


class _MemoryCache:
    """Minimal cache.add/cache.delete implementation backed by a dict."""

    def __init__(self):
        self.data: dict[str, str] = {}

    def add(self, key, value, timeout=None):
        if key in self.data:
            return False
        self.data[key] = value
        return True

    def delete(self, key):
        return self.data.pop(key, None) is not None


@pytest.fixture
def dedup_cache(mocker):
    cache = _MemoryCache()
    mocker.patch("extensions.cache", cache)
    return cache


def _fake_stripe(mocker, event):
    stripe_mod = MagicMock(name="stripe")
    stripe_mod.error.SignatureVerificationError = type("SignatureVerificationError", (Exception,), {})
    stripe_mod.Webhook.construct_event.return_value = event
    mocker.patch.dict(sys.modules, {"stripe": stripe_mod})
    return stripe_mod


def _checkout_event(event_id):
    return {
        "id": event_id,
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "created": int(datetime.now(UTC).timestamp()),
                "metadata": {
                    "tenant_id": "3",
                    "package_id": "4",
                    "duration_type": "annual",
                },
            }
        },
    }


class TestStripeClaimLifecycle:
    @pytest.fixture(autouse=True)
    def _secret(self, app, monkeypatch):
        monkeypatch.setitem(app.config, "STRIPE_WEBHOOK_SECRET", "whsec-audit-fix")

    def test_provisioning_failure_releases_claim_so_retry_can_succeed(self, client, mocker, dedup_cache):
        event_id = f"evt_audit_{uuid.uuid4().hex[:8]}"
        _fake_stripe(mocker, _checkout_event(event_id))
        provision = mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=[SaaSProvisioningError("package inactive"), {"tenant_id": 3}],
        )
        key = f"webhook:stripe:{event_id}"

        first = client.post("/billing-webhook/stripe", data=b"payload")
        assert first.status_code == 422
        assert key not in dedup_cache.data, "a failed provisioning must not keep the dedup claim"

        second = client.post("/billing-webhook/stripe", data=b"payload")
        assert second.status_code == 200
        assert second.get_json()["data"]["provisioning"] == {"tenant_id": 3}
        assert "idempotent" not in str(second.get_json()).lower()
        assert provision.call_count == 2

    def test_commit_failure_releases_claim_and_retry_provisions(self, client, mocker, dedup_cache):
        event_id = f"evt_commit_{uuid.uuid4().hex[:8]}"
        _fake_stripe(mocker, _checkout_event(event_id))
        mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            return_value={"tenant_id": 3},
        )
        calls = []

        def flaky_boundary(description):
            calls.append(description)
            if len(calls) == 1:
                raise RuntimeError("commit failed")
            return real_atomic_transaction(description)

        mocker.patch("routes.billing_webhooks.atomic_transaction", side_effect=flaky_boundary)
        key = f"webhook:stripe:{event_id}"

        first = client.post("/billing-webhook/stripe", data=b"payload")
        assert first.status_code == 500
        assert key not in dedup_cache.data

        second = client.post("/billing-webhook/stripe", data=b"payload")
        assert second.status_code == 200
        assert len(calls) == 2

    def test_real_duplicate_keeps_the_claim_and_does_not_provision(self, client, app, mocker, dedup_cache):
        event_id = f"evt_dup_{uuid.uuid4().hex[:8]}"
        _fake_stripe(mocker, _checkout_event(event_id))
        provision = mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            return_value={"tenant_id": 3},
        )
        key = f"webhook:stripe:{event_id}"
        # A first accepted event owns this claim; the second is a replay.
        dedup_cache.add(key, "1")

        resp = client.post("/billing-webhook/stripe", data=b"payload")

        assert resp.status_code == 200
        assert resp.get_json()["data"]["status"] == "duplicate"
        assert dedup_cache.data[key] == "1"
        provision.assert_not_called()


class TestGenericClaimLifecycle:
    _SECRET = "generic-audit-secret"

    @pytest.fixture(autouse=True)
    def _secret(self, app, monkeypatch):
        monkeypatch.setitem(app.config, "BILLING_WEBHOOK_SECRET", self._SECRET)

    def _post(self, client, transaction_id):
        return client.post(
            "/billing-webhook/generic",
            json={
                "event": "payment_succeeded",
                "tenant_id": 3,
                "package_id": 4,
                "transaction_id": transaction_id,
            },
            headers={"X-Webhook-Secret": self._SECRET},
        )

    def test_provisioning_failure_releases_claim_so_retry_can_succeed(self, client, mocker, dedup_cache):
        tx = f"audit-{uuid.uuid4().hex[:8]}"
        provision = mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=[SaaSProvisioningError("no purchase"), {"tenant_id": 3}],
        )
        key = f"webhook:generic:{tx}"

        first = self._post(client, tx)
        assert first.status_code == 422
        assert key not in dedup_cache.data

        second = self._post(client, tx)
        assert second.status_code == 200
        assert second.get_json()["data"]["provisioning"] == {"tenant_id": 3}
        assert provision.call_count == 2

    def test_missing_ids_release_the_claim(self, client, mocker, dedup_cache):
        tx = f"audit-bad-{uuid.uuid4().hex[:8]}"
        provision = mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            return_value={"tenant_id": 3},
        )

        first = client.post(
            "/billing-webhook/generic",
            json={"event": "payment_succeeded", "transaction_id": tx},
            headers={"X-Webhook-Secret": self._SECRET},
        )
        assert first.status_code == 400
        assert f"webhook:generic:{tx}" not in dedup_cache.data

        second = self._post(client, tx)
        assert second.status_code == 200
        provision.assert_called_once()

    def test_commit_failure_releases_claim_and_retry_provisions(self, client, mocker, dedup_cache):
        tx = f"audit-commit-{uuid.uuid4().hex[:8]}"
        mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            return_value={"tenant_id": 3},
        )
        calls = []

        def flaky_boundary(description):
            calls.append(description)
            if len(calls) == 1:
                raise RuntimeError("commit failed")
            return real_atomic_transaction(description)

        mocker.patch("routes.billing_webhooks.atomic_transaction", side_effect=flaky_boundary)

        first = self._post(client, tx)
        assert first.status_code == 500
        assert f"webhook:generic:{tx}" not in dedup_cache.data

        second = self._post(client, tx)
        assert second.status_code == 200
        assert len(calls) == 2

    def test_dedup_backend_failure_never_releases_a_foreign_claim(self, client, mocker, dedup_cache):
        tx = f"audit-cache-{uuid.uuid4().hex[:8]}"
        key = f"webhook:generic:{tx}"
        dedup_cache.add(key, "1")
        dedup_cache.add = MagicMock(side_effect=RuntimeError("redis down"))
        deleted = mocker.patch.object(dedup_cache, "delete", wraps=dedup_cache.delete)

        resp = self._post(client, tx)

        assert resp.status_code == 503
        deleted.assert_not_called()
        assert dedup_cache.data[key] == "1"
