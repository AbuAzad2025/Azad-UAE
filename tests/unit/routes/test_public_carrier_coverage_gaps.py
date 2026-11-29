"""Public tracking webhook and page branches absent from the public route suites."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def carrier_secret(app, monkeypatch):
    monkeypatch.setitem(app.config, "CARRIER_WEBHOOK_SECRET", "shared-secret")
    return "shared-secret"


def _delivered_result(tracking_number="T1"):
    return {
        "success": True,
        "carrier": "dhl",
        "tracking_number": tracking_number,
        "status": "delivered",
        "events": [],
    }


def _shipment_query(found):
    query = MagicMock()
    query.filter_by.return_value.first.return_value = found
    return query


class TestCarrierWebhook:
    def test_missing_secret_is_401(self, client, app, monkeypatch):
        monkeypatch.setitem(app.config, "CARRIER_WEBHOOK_SECRET", "")
        resp = client.post("/webhooks/carrier/dhl", json={"tracking_number": "T1"})
        assert resp.status_code == 401
        assert resp.get_json()["error"] == "unauthorized"

    def test_wrong_secret_is_401(self, client, carrier_secret):
        resp = client.post(
            "/webhooks/carrier/dhl",
            json={"tracking_number": "T1"},
            headers={"X-Webhook-Secret": "wrong"},
        )
        assert resp.status_code == 401

    def test_missing_tracking_number_is_400(self, client, carrier_secret):
        resp = client.post(
            "/webhooks/carrier/dhl",
            json={},
            headers={"X-Webhook-Secret": carrier_secret},
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "no tracking number"

    def test_unknown_shipment_is_404(self, client, carrier_secret):
        with patch("models.shipment.Shipment.query", _shipment_query(None)):
            resp = client.post(
                "/webhooks/carrier/dhl",
                json={"trackingNumber": "T1"},
                headers={"X-Webhook-Secret": carrier_secret},
            )
        assert resp.status_code == 404

    def test_successful_sync(self, client, carrier_secret):
        shipment = MagicMock()
        shipment.tenant_id = 4
        shipment.status = "delivered"
        with (
            patch("models.shipment.Shipment.query", _shipment_query(shipment)),
            patch(
                "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
                return_value={"success": True},
            ),
            patch("extensions.db.session.flush"),
        ):
            resp = client.post(
                "/webhooks/carrier/dhl",
                json={"TrackingResults": [{"Key": "T1"}]},
                headers={"X-Webhook-Secret": carrier_secret},
            )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert resp.get_json()["status"] == "delivered"

    def test_sync_failure_is_500(self, client, carrier_secret):
        shipment = MagicMock()
        shipment.tenant_id = 4
        with (
            patch("models.shipment.Shipment.query", _shipment_query(shipment)),
            patch(
                "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
                side_effect=RuntimeError("carrier down"),
            ),
        ):
            resp = client.post(
                "/webhooks/carrier/dhl",
                json={"tracking_no": "T1"},
                headers={"X-Webhook-Secret": carrier_secret},
            )
        assert resp.status_code == 500
        assert "carrier down" not in resp.get_data(as_text=True)

    def test_nested_tracking_number(self, client, carrier_secret):
        shipment = MagicMock()
        shipment.tenant_id = 4
        shipment.status = "in_transit"
        with (
            patch("models.shipment.Shipment.query", _shipment_query(shipment)),
            patch(
                "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
                return_value={"success": True},
            ),
            patch("extensions.db.session.flush"),
        ):
            resp = client.post(
                "/webhooks/carrier/dhl",
                json={"shipment": {"trackingNumber": "T1"}},
                headers={"X-Webhook-Secret": carrier_secret},
            )
        assert resp.status_code == 200

    def test_webhook_is_csrf_exempt(self, app, carrier_secret, monkeypatch):
        """A machine client has only the shared secret, never a session CSRF token."""
        monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
        resp = app.test_client().post(
            "/webhooks/carrier/dhl",
            json={"tracking_number": "T-NO-SUCH"},
            headers={"X-Webhook-Secret": carrier_secret},
        )
        # Without @csrf.exempt this POST is rejected as 400 before the view runs.
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "shipment not found"

    def test_webhook_persists_shipment_state(self, client, carrier_secret, db_session):
        from models.shipment import Shipment

        shipment = Shipment(
            tenant_id=1,
            source_type="delivery",
            source_id=0,
            tracking_number="TRK-WEBHOOK-PERSIST",
            carrier_name="DHL",
            carrier_code="dhl",
            status="in_transit",
            destination_name="Test Site",
            recipient_phone="971501234567",
        )
        db_session.add(shipment)
        db_session.flush()

        with patch(
            "services.carrier_tracking_service.CarrierTrackingService.track",
            return_value=_delivered_result(shipment.tracking_number),
        ):
            resp = client.post(
                "/webhooks/carrier/dhl",
                json={"tracking_number": shipment.tracking_number},
                headers={"X-Webhook-Secret": carrier_secret},
            )

        assert resp.status_code == 200
        assert resp.get_json()["status"] == "delivered"
        assert resp.get_json()["carrier_result"] is True

        # Force a database read: without atomic_transaction()'s commit the
        # teardown rollback would discard the flush and the row would still
        # say "in_transit" here.
        db_session.expire_all()
        stored = db_session.query(Shipment).filter_by(tracking_number=shipment.tracking_number).one()
        assert stored.status == "delivered"
        assert stored.actual_delivery is not None

    def test_bad_secret_writes_nothing(self, client, carrier_secret, db_session):
        from models.shipment import Shipment

        shipment = Shipment(
            tenant_id=1,
            source_type="delivery",
            source_id=0,
            tracking_number="TRK-WEBHOOK-UNAUTH",
            carrier_name="DHL",
            carrier_code="dhl",
            status="in_transit",
            destination_name="Test Site",
            recipient_phone="971501234567",
        )
        db_session.add(shipment)
        db_session.flush()

        with patch(
            "services.carrier_tracking_service.CarrierTrackingService.track",
            return_value=_delivered_result(shipment.tracking_number),
        ) as track:
            resp = client.post(
                "/webhooks/carrier/dhl",
                json={"tracking_number": shipment.tracking_number},
                headers={"X-Webhook-Secret": "wrong"},
            )

        assert resp.status_code == 401
        track.assert_not_called()
        db_session.expire_all()
        stored = db_session.query(Shipment).filter_by(tracking_number=shipment.tracking_number).one()
        assert stored.status == "in_transit"
        assert stored.actual_delivery is None


class TestTrackShipmentPage:
    def test_blank_tracking_number_404(self, client):
        resp = client.get("/track/   ")
        assert resp.status_code == 404

    def test_unknown_shipment_404(self, client):
        with patch("models.shipment.Shipment.query", _shipment_query(None)):
            resp = client.get("/track/T-404")
        assert resp.status_code == 404

    def test_anonymous_get_never_calls_carrier_sync(self, client):
        shipment = MagicMock()
        shipment.tenant_id = 4
        with (
            patch("models.shipment.Shipment.query", _shipment_query(shipment)),
            patch(
                "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
                side_effect=AssertionError("anonymous GET must not trigger a carrier sync"),
            ) as sync,
            patch("routes.public.render_template", return_value="ok") as render,
        ):
            resp = client.get("/track/T-1")
        assert resp.status_code == 200
        sync.assert_not_called()
        assert render.call_args.kwargs["carrier_result"] is None
        assert render.call_args.kwargs["events"] == []

    def test_tracking_page_shows_stored_state_only(self, client):
        shipment = MagicMock()
        shipment.tenant_id = 4
        with (
            patch("models.shipment.Shipment.query", _shipment_query(shipment)),
            patch(
                "services.carrier_tracking_service.CarrierTrackingService.track",
                side_effect=AssertionError("anonymous GET must not query the carrier"),
            ) as track,
            patch("routes.public.render_template", return_value="ok") as render,
        ):
            resp = client.get("/track/T-2")
        assert resp.status_code == 200
        track.assert_not_called()
        assert render.call_args.kwargs["shipment"] is shipment
        assert render.call_args.kwargs["events"] == []
