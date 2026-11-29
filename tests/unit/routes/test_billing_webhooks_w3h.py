"""Wave 3H — billing webhooks own the single commit boundary.

W3E made ``activate_purchased_package`` flush-only. The webhook routes are
entry points: they claim the dedup key before any write, then commit the whole
provisioning path exactly once. These tests pin the ordering, the single
commit, the rollback on failure and the persistence of a flush-only write.
"""

from __future__ import annotations

import sys
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from extensions import db
from services.saas_provisioning_service import SaaSProvisioningError
from utils.db_safety import atomic_transaction as real_atomic_transaction


def _fake_stripe(mocker, event):
    stripe_mod = MagicMock(name="stripe")
    stripe_mod.error.SignatureVerificationError = type("SignatureVerificationError", (Exception,), {})
    stripe_mod.Webhook.construct_event.return_value = event
    mocker.patch.dict(sys.modules, {"stripe": stripe_mod})
    return stripe_mod


def _checkout_event(**overrides):
    event = {
        "id": f"evt_w3h_{uuid.uuid4().hex[:8]}",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "created": int(datetime.now(UTC).timestamp()),
                "metadata": {
                    "tenant_id": "3",
                    "package_id": "4",
                    "duration_type": "annual",
                    "purchase_id": "17",
                },
            }
        },
    }
    event.update(overrides)
    return event


@pytest.fixture
def session_spy(mocker):
    """Replace the scoped session so commit/rollback are directly countable."""
    session = MagicMock(name="w3h-session")
    mocker.patch.object(db, "session", session)
    return session


@pytest.fixture
def boundary_spy(mocker):
    """Wrap the route's boundary and record enter/commit/rollback in order."""
    events: list[tuple[str, str]] = []

    @contextmanager
    def spy(description):
        events.append(("enter", description))
        with real_atomic_transaction(description):
            try:
                yield
            except Exception:
                events.append(("rollback", description))
                raise
            else:
                events.append(("commit", description))

    mocker.patch("routes.billing_webhooks.atomic_transaction", spy)
    return events


class TestStripeBoundary:
    def test_single_boundary_after_dedup_claim_and_before_audit(self, client, app, mocker, session_spy, boundary_spy):
        app.config["STRIPE_WEBHOOK_SECRET"] = "whsec_w3h"
        _fake_stripe(mocker, _checkout_event())
        order: list[str] = []
        mocker.patch(
            "routes.billing_webhooks._is_duplicate",
            side_effect=lambda _provider, _event: order.append("dedup") or False,
        )
        provision = mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=lambda **_kwargs: order.append("provision") or {"tenant_id": 3},
        )

        def mark_after_commit(*_args):
            assert session_spy.commit.call_count == 1
            order.append("mark")

        mocker.patch("routes.billing_webhooks._mark_processed", side_effect=mark_after_commit)

        resp = client.post("/billing-webhook/stripe", data=b"payload")

        assert resp.status_code == 200
        assert boundary_spy == [
            ("enter", "billing_webhook_stripe_provision"),
            ("commit", "billing_webhook_stripe_provision"),
        ]
        assert session_spy.commit.call_count == 1
        assert session_spy.rollback.call_count == 0
        assert provision.call_args.kwargs["commit"] is False
        # Dedup is claimed before any write; the marker runs only after the
        # boundary committed successfully.
        assert order == ["dedup", "provision", "mark"]

    def test_provisioning_failure_rolls_back_once(self, client, app, mocker, session_spy, boundary_spy):
        app.config["STRIPE_WEBHOOK_SECRET"] = "whsec_w3h"
        _fake_stripe(mocker, _checkout_event())
        mocker.patch("routes.billing_webhooks._is_duplicate", return_value=False)
        mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=SaaSProvisioningError("no purchase"),
        )
        audit = mocker.patch("routes.billing_webhooks._mark_processed")

        resp = client.post("/billing-webhook/stripe", data=b"payload")

        assert resp.status_code == 422
        assert boundary_spy == [
            ("enter", "billing_webhook_stripe_provision"),
            ("rollback", "billing_webhook_stripe_provision"),
        ]
        assert session_spy.rollback.call_count == 1
        assert session_spy.commit.call_count == 0
        audit.assert_not_called()


class TestGenericBoundary:
    _SECRET = "w3h-generic-secret"

    @pytest.fixture(autouse=True)
    def _secret(self, app):
        app.config["BILLING_WEBHOOK_SECRET"] = self._SECRET

    def test_single_boundary_and_flush_only_service(self, client, mocker, session_spy, boundary_spy):
        order: list[str] = []
        mocker.patch(
            "routes.billing_webhooks._is_duplicate",
            side_effect=lambda _provider, _event: order.append("dedup") or False,
        )
        provision = mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=lambda **_kwargs: order.append("provision") or {"tenant_id": 3},
        )

        def mark_after_commit(*_args):
            assert session_spy.commit.call_count == 1
            order.append("mark")

        mocker.patch("routes.billing_webhooks._mark_processed", side_effect=mark_after_commit)

        resp = client.post(
            "/billing-webhook/generic",
            json={
                "event": "payment_succeeded",
                "tenant_id": 3,
                "package_id": 4,
                "transaction_id": f"w3h-{uuid.uuid4().hex[:8]}",
            },
            headers={"X-Webhook-Secret": self._SECRET},
        )

        assert resp.status_code == 200
        assert boundary_spy == [
            ("enter", "billing_webhook_generic_provision"),
            ("commit", "billing_webhook_generic_provision"),
        ]
        assert session_spy.commit.call_count == 1
        assert session_spy.rollback.call_count == 0
        assert provision.call_args.kwargs["commit"] is False
        assert order == ["dedup", "provision", "mark"]

    def test_provisioning_failure_rolls_back_once(self, client, mocker, session_spy, boundary_spy):
        mocker.patch("routes.billing_webhooks._is_duplicate", return_value=False)
        mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=SaaSProvisioningError("package inactive"),
        )
        audit = mocker.patch("routes.billing_webhooks._mark_processed")

        resp = client.post(
            "/billing-webhook/generic",
            json={"event": "payment_succeeded", "tenant_id": 3, "package_id": 4},
            headers={"X-Webhook-Secret": self._SECRET},
        )

        assert resp.status_code == 422
        assert boundary_spy == [
            ("enter", "billing_webhook_generic_provision"),
            ("rollback", "billing_webhook_generic_provision"),
        ]
        assert session_spy.rollback.call_count == 1
        assert session_spy.commit.call_count == 0
        audit.assert_not_called()

    def test_flush_only_write_survives_request_completion(self, client, app, db_session):
        """A real flush inside the request is committed by the route boundary.

        Read it back through a *separate* connection: an uncommitted flush
        would be discarded at request teardown and be invisible here.
        """
        from models import Tenant

        unique = uuid.uuid4().hex[:8]
        tenant = Tenant(
            name=f"W3H Webhook {unique}",
            name_ar="و3 اتش",
            slug=f"w3h-webhook-{unique}",
            email=f"w3h-{unique}@example.com",
            phone_1="0500000000",
            country="AE",
            subscription_plan="before-w3h",
            default_currency="AED",
        )
        db_session.add(tenant)
        db_session.commit()
        tenant_id = tenant.id
        expected = f"after-w3h-{unique}"

        def flush_only_provision(**_kwargs):
            row = db.session.get(Tenant, tenant_id)
            row.subscription_plan = expected
            db.session.flush()  # deliberately no commit — the route owns it
            return {"tenant_id": tenant_id}

        try:
            from unittest.mock import patch

            with patch(
                "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
                side_effect=flush_only_provision,
            ):
                resp = client.post(
                    "/billing-webhook/generic",
                    json={
                        "event": "payment_succeeded",
                        "tenant_id": tenant_id,
                        "package_id": 999999,
                        "transaction_id": f"w3h-real-{unique}",
                    },
                    headers={"X-Webhook-Secret": self._SECRET},
                )
            assert resp.status_code == 200

            with db.engine.connect() as conn:
                stored = conn.execute(
                    text("SELECT subscription_plan FROM tenants WHERE id = :tid"),
                    {"tid": tenant_id},
                ).scalar()
            assert stored == expected
        finally:
            tenant.subscription_plan = "before-w3h"
            db_session.commit()
            db_session.delete(tenant)
            db_session.commit()
