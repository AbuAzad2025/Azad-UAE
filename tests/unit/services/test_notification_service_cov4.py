"""Cov4 arcs for notification_service: channel config, projection, SecurityService."""

from __future__ import annotations

import pytest
from flask import g

from services.notification_service import NotificationService, SecurityService


@pytest.fixture(autouse=True)
def _clean_state(app, db_session, mocker):
    def _context_ids():
        tid = getattr(g, "active_tenant_id", None)
        return (int(tid), None) if tid is not None else (None, None)

    g.active_tenant_id = 1
    mocker.patch.object(NotificationService, "_context_ids", side_effect=_context_ids)
    NotificationService._notifications = []
    SecurityService._blacklist = set()
    SecurityService._failed_attempts = {}
    yield
    NotificationService._notifications = []
    SecurityService._blacklist = set()
    SecurityService._failed_attempts = {}


class TestChannelConfig:
    def test_missing_config_defaults_to_durable_audit(self, app):
        app.config.pop("NOTIFICATION_CHANNELS", None)
        assert NotificationService._channels() == ("audit",)

    def test_empty_config_falls_back(self, app):
        for value in (None, "", [], (), " , ", 123):
            app.config["NOTIFICATION_CHANNELS"] = value
            assert NotificationService._channels() == ("audit",)

    def test_invalid_config_falls_back(self, app):
        app.config["NOTIFICATION_CHANNELS"] = ["carrier-pigeon", "smoke-signal"]
        assert NotificationService._channels() == ("audit",)

    def test_valid_config_always_keeps_audit(self, app):
        app.config["NOTIFICATION_CHANNELS"] = "memory,email"
        assert NotificationService._channels() == ("audit", "memory", "email")
        app.config["NOTIFICATION_CHANNELS"] = ["PUSH", " audit "]
        assert NotificationService._channels() == ("audit", "push")

    def test_bad_config_never_drops_the_notification(self, app):
        app.config["NOTIFICATION_CHANNELS"] = ["bogus"]
        n = NotificationService.send_notification("Still delivered", "m")
        assert n["delivery_status"] == "delivered"
        assert n["id"] in {row["id"] for row in NotificationService.get_recent_notifications(10)}


class TestProjectionAndShape:
    def test_send_recent_and_mark_read(self):
        n1 = NotificationService.send_notification("t1", "m1")
        n2 = NotificationService.send_notification("t2", "m2", notification_type="success", data={"k": 1})
        assert n1["id"] < n2["id"]
        assert NotificationService.get_recent_notifications(limit=1) == [n2]
        NotificationService.mark_as_read(n1["id"])
        assert NotificationService.get_recent_notifications(10)[0]["read"] is True
        NotificationService.mark_as_read(999)  # no-match path is a no-op

    def test_projection_is_rebuilt_from_durable_rows(self):
        NotificationService.send_notification("a", "m")
        NotificationService._notifications.clear()
        assert NotificationService._notifications == []
        assert [n["title"] for n in NotificationService.get_recent_notifications(10)] == ["a"]
        assert len(NotificationService._notifications) == 1

    def test_notify_helpers(self):
        assert NotificationService.notify_payment_received(100, "Ali", "cash")["type"] == "success"
        assert NotificationService.notify_security_alert("X", "d")["type"] == "danger"
        assert NotificationService.notify_purchase_activated("P", "C")["type"] == "info"
        assert NotificationService.notify_auto_approval(3, 500)["type"] == "success"


class TestSecurityArcs:
    def test_detect_blacklisted_ip(self):
        SecurityService._blacklist.add("1.2.3.4")
        out = SecurityService.detect_suspicious_activity("1.2.3.4", "Mozilla", "login")
        assert out == {"suspicious": True, "reason": "blacklisted_ip"}

    def test_detect_too_many_failed_attempts(self):
        SecurityService._failed_attempts["5.6.7.8"] = {"count": 5, "first_attempt": None, "last_attempt": None}
        out = SecurityService.detect_suspicious_activity("5.6.7.8", "Mozilla", "login")
        assert out == {"suspicious": True, "reason": "too_many_failed_attempts"}
        assert "5.6.7.8" in SecurityService._blacklist

    def test_detect_suspicious_agent_and_clean(self):
        out = SecurityService.detect_suspicious_activity("9.9.9.9", "GoogleBot crawler", "view")
        assert out == {"suspicious": True, "reason": "suspicious_user_agent"}
        out = SecurityService.detect_suspicious_activity("9.9.9.9", "Mozilla/5.0", "view")
        assert out == {"suspicious": False}
        SecurityService._failed_attempts["2.2.2.2"] = {"count": 2, "first_attempt": None, "last_attempt": None}
        out = SecurityService.detect_suspicious_activity("2.2.2.2", "Mozilla", "view")
        assert out == {"suspicious": False}

    def test_failed_attempt_lifecycle(self):
        SecurityService.log_failed_attempt("3.3.3.3")
        SecurityService.log_failed_attempt("3.3.3.3")
        assert SecurityService._failed_attempts["3.3.3.3"]["count"] == 2
        SecurityService.reset_failed_attempts("3.3.3.3")
        assert "3.3.3.3" not in SecurityService._failed_attempts
        SecurityService.reset_failed_attempts("missing")

    def test_security_status_and_levels(self):
        assert SecurityService.get_security_status()["security_level"] == "high"
        for i in range(11):
            SecurityService._failed_attempts[f"ip-{i}"] = {"count": 1}
        assert SecurityService.get_security_status()["security_level"] == "medium"
        assert SecurityService.get_security_status()["total_failed_count"] == 11
        for i in range(11, 25):
            SecurityService._failed_attempts[f"ip-{i}"] = {"count": 1}
        assert SecurityService._calculate_security_level() == "low"
        SecurityService._failed_attempts.clear()
        for i in range(11):
            SecurityService._blacklist.add(f"b-{i}")
        assert SecurityService._calculate_security_level() == "low"
