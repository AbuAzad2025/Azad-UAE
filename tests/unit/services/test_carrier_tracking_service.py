"""Tests for CarrierTrackingService."""

from datetime import UTC, datetime
from unittest.mock import patch

from services.carrier_tracking_service import CarrierTrackingService


class TestCarrierTrackingService:
    def test_supported_carriers(self):
        assert "dhl" in CarrierTrackingService.SUPPORTED_CARRIERS
        assert "fedex" in CarrierTrackingService.SUPPORTED_CARRIERS
        assert "aramex" in CarrierTrackingService.SUPPORTED_CARRIERS

    def test_is_configured_false_without_env(self, monkeypatch):
        for var in (
            "DHL_API_KEY",
            "FEDEX_CLIENT_ID",
            "FEDEX_CLIENT_SECRET",
            "ARAMEX_USERNAME",
            "ARAMEX_PASSWORD",
            "ARAMEX_ACCOUNT_NUMBER",
        ):
            monkeypatch.delenv(var, raising=False)
        assert CarrierTrackingService.is_configured("dhl") is False
        assert CarrierTrackingService.is_configured("fedex") is False
        assert CarrierTrackingService.is_configured("aramex") is False

    def test_track_requires_tracking_number(self):
        res = CarrierTrackingService.track("dhl", "")
        assert res["success"] is False
        assert "tracking_number required" in res["error"]

    def test_track_unsupported_carrier(self):
        res = CarrierTrackingService.track("ups", "123")
        assert res["success"] is False
        assert "unsupported carrier" in res["error"]

    def test_track_dhl_not_configured(self, monkeypatch):
        monkeypatch.delenv("DHL_API_KEY", raising=False)
        res = CarrierTrackingService.track("dhl", "123456")
        assert res["success"] is False
        assert "not configured" in res["error"]

    def test_track_fedex_not_configured(self, monkeypatch):
        monkeypatch.delenv("FEDEX_CLIENT_ID", raising=False)
        monkeypatch.delenv("FEDEX_CLIENT_SECRET", raising=False)
        res = CarrierTrackingService.track("fedex", "123456")
        assert res["success"] is False

    def test_track_aramex_not_configured(self, monkeypatch):
        monkeypatch.delenv("ARAMEX_USERNAME", raising=False)
        res = CarrierTrackingService.track("aramex", "123456")
        assert res["success"] is False

    def test_track_other_returns_manual(self):
        res = CarrierTrackingService.track("other", "ABC123")
        assert res["success"] is False
        assert res["carrier"] == "other"
        assert res["events"] == []

    def test_sync_shipment_no_tracking_number(self):
        class FakeShipment:
            carrier_code = "dhl"
            tracking_number = None
            status = "pending"
            recipient_phone = None

        res = CarrierTrackingService.sync_shipment(FakeShipment())
        assert res["success"] is False
        assert "no tracking_number" in res["error"]

    def test_sync_shipment_updates_state_but_never_commits(self):
        class FakeShipment:
            carrier_code = "dhl"
            tracking_number = "TRK-SYNC-NO-COMMIT"
            status = "in_transit"
            actual_delivery = None

        shipment = FakeShipment()
        delivered = {
            "success": True,
            "status": "delivered",
            "events": [],
            "tracking_number": shipment.tracking_number,
        }
        with (
            patch.object(CarrierTrackingService, "track", return_value=delivered),
            patch("extensions.db.session.commit") as commit,
            patch("extensions.db.session.flush") as flush,
        ):
            res = CarrierTrackingService.sync_shipment(shipment, tenant_id=7)

        assert res["success"] is True
        assert shipment.status == "delivered"
        assert isinstance(shipment.actual_delivery, datetime)
        assert shipment.actual_delivery.tzinfo == UTC
        # The service never owns a boundary: the caller (webhook/sync route)
        # decides where the commit happens.
        commit.assert_not_called()
        flush.assert_not_called()

    def test_dhl_query_exception_is_logged_at_warning(self, monkeypatch):
        monkeypatch.setenv("DHL_API_KEY", "test-key")
        with (
            patch(
                "services.carrier_tracking_service.requests.get",
                side_effect=RuntimeError("dhl network down"),
            ),
            patch("services.carrier_tracking_service.logger") as log,
        ):
            res = CarrierTrackingService.track("dhl", "TRK-1")

        assert res["success"] is False
        assert "dhl network down" in res["error"]
        log.warning.assert_called_once()
        assert log.warning.call_args.kwargs["exc_info"] is True
        assert any("dhl network down" in str(arg) for arg in log.warning.call_args.args)

    def test_aramex_query_exception_is_logged_at_warning(self, monkeypatch):
        for name in ("ARAMEX_USERNAME", "ARAMEX_PASSWORD", "ARAMEX_ACCOUNT_NUMBER"):
            monkeypatch.setenv(name, "value")
        with (
            patch(
                "services.carrier_tracking_service.requests.post",
                side_effect=RuntimeError("aramex network down"),
            ),
            patch("services.carrier_tracking_service.logger") as log,
        ):
            res = CarrierTrackingService.track("aramex", "TRK-2")

        assert res["success"] is False
        assert "aramex network down" in res["error"]
        log.warning.assert_called_once()
        assert log.warning.call_args.kwargs["exc_info"] is True

    def test_fedex_token_exception_is_logged_at_warning(self, monkeypatch):
        monkeypatch.setenv("FEDEX_CLIENT_ID", "client-id")
        monkeypatch.setenv("FEDEX_CLIENT_SECRET", "client-secret")
        with (
            patch(
                "services.carrier_tracking_service.requests.post",
                side_effect=RuntimeError("fedex auth down"),
            ),
            patch("services.carrier_tracking_service.logger") as log,
        ):
            assert CarrierTrackingService._fedex_token() is None

        log.warning.assert_called_once()
        assert log.warning.call_args.kwargs["exc_info"] is True
        assert any("fedex auth down" in str(arg) for arg in log.warning.call_args.args)
