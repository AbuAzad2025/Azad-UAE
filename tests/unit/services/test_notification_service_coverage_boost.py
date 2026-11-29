"""Real coverage-boost tests for ``services.notification_service``.

Covers the durable-read recovery paths, channel/config fallbacks, JSON-safe
payload handling, read/purge failure arcs and best-effort external transport
branches that the existing suite does not exercise.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from models import AuditLog
from services.notification_service import NotificationService


@pytest.fixture(autouse=True)
def _notification_state(app, db_session):
    """Deterministic durable state for every notification test."""
    NotificationService._notifications = []
    yield
    NotificationService._notifications = []


def _stored_rows():
    return AuditLog.query.filter_by(action="notification", table_name="notifications").all()


class TestChannelAndContextFallbacks:
    def test_channel_config_without_app_context_falls_back(self, mocker):
        app_proxy = mocker.patch("flask.current_app")
        app_proxy.config.get.side_effect = RuntimeError("outside app context")
        assert NotificationService._channels() == ("audit",)

    def test_json_safe_unserializable_payload(self):
        class Weird:
            def __str__(self):
                return "weird-key"

        result = NotificationService._json_safe({Weird(): "value"})
        assert "_unserializable" in result
        assert "Weird" in result["_unserializable"]

    def test_json_safe_serializes_objects_with_default_str(self):
        class Value:
            def __str__(self):
                return "as-text"

        assert NotificationService._json_safe({"v": Value()}) == {"v": "as-text"}

    def test_context_ids_reads_tenant_and_digit_user(self, mocker):
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value="7")
        # ``flask_login.current_user`` is a LocalProxy; patch it with a plain
        # MagicMock (patch() alone creates an AsyncMock for it) so get_id() is
        # synchronous, exactly like a real authenticated principal.
        principal = MagicMock()
        principal.get_id = MagicMock(return_value="42")
        mocker.patch("flask_login.current_user", principal)
        assert NotificationService._context_ids() == (7, 42)

        principal.get_id.return_value = "anonymous"
        assert NotificationService._context_ids() == (7, None)

    def test_context_ids_survives_lookup_failures(self, mocker):
        mocker.patch("utils.tenanting.get_active_tenant_id", side_effect=RuntimeError("no tenant"))
        principal = MagicMock()
        principal.get_id = MagicMock(side_effect=RuntimeError("no user"))
        mocker.patch("flask_login.current_user", principal)
        assert NotificationService._context_ids() == (None, None)


class TestRowProjection:
    def test_row_without_embedded_notification_uses_envelope(self):
        row = MagicMock()
        row.id = 55
        row.changes = {"title": "Envelope title", "read": True}
        row.created_at = None
        projected = NotificationService._row_to_notification(row)
        assert projected["id"] == 55
        assert projected["title"] == "Envelope title"
        assert projected["message"] == ""
        assert projected["type"] == "info"
        assert projected["read"] is True
        assert projected["timestamp"] is None

    def test_row_with_non_dict_changes_uses_defaults(self):
        row = MagicMock()
        row.id = 56
        row.changes = "corrupt"
        row.created_at = None
        projected = NotificationService._row_to_notification(row)
        assert projected["id"] == 56
        assert projected["data"] == {}
        assert projected["delivery_status"] == "delivered"


class TestDurableReadRecovery:
    def test_invalid_limit_falls_back_to_ten(self):
        for _ in range(12):
            NotificationService.send_notification("Recovery", "body")
        assert len(NotificationService.get_recent_notifications("not-a-number")) == 10

    def test_non_positive_limit_returns_empty(self):
        NotificationService.send_notification("Recovery", "body")
        assert NotificationService.get_recent_notifications(0) == []
        assert NotificationService.get_recent_notifications(-3) == []

    def test_query_failure_returns_empty_instead_of_raising(self, mocker):
        NotificationService.send_notification("Recovery", "body")
        logger = mocker.patch("services.notification_service.logger")
        mocker.patch.object(
            NotificationService,
            "_notification_query",
            side_effect=RuntimeError("durable store down"),
        )
        assert NotificationService.get_recent_notifications(10) == []
        logger.exception.assert_called_once()

    def test_purged_rows_are_filtered_from_the_feed(self):
        NotificationService.send_notification("Keep", "body")
        NotificationService.send_notification("Remove", "body")
        assert NotificationService.purge() == 2
        NotificationService.send_notification("Fresh", "body")
        assert [n["title"] for n in NotificationService.get_recent_notifications(10)] == ["Fresh"]
        assert len(_stored_rows()) == 3  # audit history is never deleted


class TestMarkReadAndPurgeFailureArcs:
    def test_invalid_notification_id_is_a_noop(self):
        n = NotificationService.send_notification("T", "body")
        NotificationService.mark_as_read("not-an-id")
        assert _stored_rows()[0].changes["read"] is False
        assert n["read"] is False

    def test_mark_read_query_failure_is_logged(self, mocker):
        n = NotificationService.send_notification("T", "body")
        logger = mocker.patch("services.notification_service.logger")
        mocker.patch.object(
            NotificationService,
            "_notification_query",
            side_effect=RuntimeError("read failed"),
        )
        NotificationService.mark_as_read(n["id"])
        logger.exception.assert_called_once()

    def test_mark_read_updates_in_memory_projection(self, app, mocker):
        mocker.patch.dict(app.config, {"NOTIFICATION_CHANNELS": "memory"})
        n = NotificationService.send_notification("T", "body")
        NotificationService.mark_as_read(n["id"], actor_id=9)
        assert NotificationService._notifications[0]["read"] is True
        assert _stored_rows()[0].changes["read_by"] == 9

    def test_purge_query_failure_returns_zero(self, mocker):
        NotificationService.send_notification("T", "body")
        logger = mocker.patch("services.notification_service.logger")
        mocker.patch.object(
            NotificationService,
            "_notification_query",
            side_effect=RuntimeError("purge failed"),
        )
        assert NotificationService.purge() == 0
        logger.exception.assert_called_once()


class TestDeliveryChannels:
    def test_memory_channel_updates_projection(self, app, mocker):
        mocker.patch.dict(app.config, {"NOTIFICATION_CHANNELS": "memory"})
        n = NotificationService.send_notification("In memory", "body")
        assert NotificationService._notifications == [n]

    def test_external_channel_is_best_effort(self, app, mocker):
        mocker.patch.dict(app.config, {"NOTIFICATION_CHANNELS": "email,push"})
        logger = mocker.patch("services.notification_service.logger")
        n = NotificationService.send_notification("External", "body")
        assert n["delivery_status"] == "delivered"
        logger.debug.assert_called_once()

    def test_external_transport_failure_does_not_fail_delivery(self, app, mocker):
        mocker.patch.dict(app.config, {"NOTIFICATION_CHANNELS": "sms"})
        logger = mocker.patch("services.notification_service.logger")
        logger.debug.side_effect = RuntimeError("transport down")
        n = NotificationService.send_notification("External", "body")
        assert n["delivery_status"] == "delivered"
        logger.warning.assert_called_once()

    def test_durable_write_failure_does_not_touch_projection(self, mocker):
        app_config = mocker.patch("flask.current_app")
        app_config.config.get.return_value = "memory"
        mocker.patch.object(
            NotificationService,
            "_persist_notification",
            side_effect=RuntimeError("audit down"),
        )
        mocker.patch("services.notification_service.logger")
        n = NotificationService.send_notification("Lost", "body")
        assert n["delivery_status"] == "failed"
        assert NotificationService._notifications == []
