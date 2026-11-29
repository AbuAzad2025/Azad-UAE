"""Notification durability: AuditLog is the source of truth (Wave 4C / T-20 / F-08)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from flask import g

from services.notification_service import NotificationService, SecurityService


@pytest.fixture(autouse=True)
def _notification_env(app, db_session, mocker):
    """Deterministic tenant context for the notification tests."""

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


def _persisted_rows():
    from models.audit import AuditLog

    return AuditLog.query.filter_by(action="notification", table_name="notifications").order_by(AuditLog.id.asc()).all()


class TestNotificationPersistence:
    def test_send_notification_assigns_stable_id_and_defaults(self):
        with patch("services.notification_service.logger") as log:
            n = NotificationService.send_notification("Title", "Body")

        assert isinstance(n["id"], int) and n["id"] > 0
        assert n["title"] == "Title"
        assert n["message"] == "Body"
        assert n["type"] == "info"
        assert n["data"] == {}
        assert n["read"] is False
        assert n["delivery_status"] == "delivered"
        log.info.assert_called_once()

        rows = _persisted_rows()
        assert len(rows) == 1
        row = rows[0]
        assert row.id == n["id"]
        assert row.record_id == n["id"]
        assert row.tenant_id == 1
        assert row.changes["title"] == "Title"
        assert row.changes["type"] == "info"
        assert row.changes["payload"] == {}

    def test_data_is_persisted_as_payload(self):
        n = NotificationService.send_notification("T", "m", notification_type="warning", data={"k": [1, 2]})
        row = _persisted_rows()[0]
        assert n["id"] == row.id
        assert row.changes["type"] == "warning"
        assert row.changes["payload"] == {"k": [1, 2]}
        assert row.changes["notification"]["id"] == n["id"]

    def test_ids_survive_worker_restart(self):
        ids = [NotificationService.send_notification(f"T{i}", "m")["id"] for i in range(3)]
        assert ids == sorted(ids) and len(set(ids)) == 3

        # A fresh worker starts with an empty in-memory projection.
        NotificationService._notifications = []
        assert NotificationService._notifications == []
        restored = NotificationService.get_recent_notifications(10)
        assert [n["id"] for n in restored] == ids
        assert [n["title"] for n in restored] == ["T0", "T1", "T2"]
        assert NotificationService._notifications == restored

    def test_get_recent_notifications_limits(self):
        for i in range(15):
            NotificationService.send_notification(f"T{i}", "m")
        recent = NotificationService.get_recent_notifications(limit=5)
        assert len(recent) == 5
        assert [n["title"] for n in recent] == ["T10", "T11", "T12", "T13", "T14"]

    def test_tenant_isolation(self, db_session):
        from models import Tenant

        other = Tenant(
            name="Other Tenant",
            name_ar="مستأجر آخر",
            slug="notification-other-tenant",
            email="other-notify@example.com",
            phone_1="0500000000",
            country="AE",
            subscription_plan="basic",
            default_currency="AED",
            base_currency="AED",
        )
        db_session.add(other)
        db_session.flush()

        first = NotificationService.send_notification("Tenant-1", "m")
        g.active_tenant_id = other.id
        second = NotificationService.send_notification("Tenant-2", "m")
        assert first["id"] != second["id"]

        seen_by_other = NotificationService.get_recent_notifications(10)
        assert [n["title"] for n in seen_by_other] == ["Tenant-2"]

        g.active_tenant_id = 1
        seen_by_first = NotificationService.get_recent_notifications(10)
        assert [n["title"] for n in seen_by_first] == ["Tenant-1"]

    def test_mark_as_read_updates_persisted_record(self):
        n = NotificationService.send_notification("T", "m")
        NotificationService.mark_as_read(n["id"], actor_id=42)

        rows = _persisted_rows()
        assert rows[0].changes["read"] is True
        assert rows[0].changes["notification"]["read"] is True
        assert rows[0].changes["read_by"] == 42

        # Rebuild the projection from durable rows (simulating a restart).
        NotificationService._notifications = []
        assert NotificationService.get_recent_notifications(10)[0]["read"] is True

    def test_mark_as_read_unknown_id_is_a_noop(self):
        NotificationService.send_notification("T", "m")
        NotificationService.mark_as_read(999999)
        assert _persisted_rows()[0].changes["read"] is False

    def test_purge_updates_persisted_rows(self):
        n1 = NotificationService.send_notification("T1", "m")
        n2 = NotificationService.send_notification("T2", "m")
        assert NotificationService.purge(actor_id=42) == 2

        rows = _persisted_rows()
        assert len(rows) == 2  # audit history is never deleted
        assert all(row.changes["purged"] is True for row in rows)
        assert all(row.changes["purged_by"] == 42 for row in rows)
        assert NotificationService._notifications == []
        assert NotificationService.get_recent_notifications(10) == []
        assert {n1["id"], n2["id"]} == {rows[0].id, rows[1].id}

    def test_purge_is_idempotent_and_tenant_scoped(self, db_session):
        from models import Tenant

        NotificationService.send_notification("Mine", "m")
        other = Tenant(
            name="Purge Other",
            name_ar="حذف آخر",
            slug="notification-purge-other",
            email="purge-other@example.com",
            phone_1="0500000000",
            country="AE",
            subscription_plan="basic",
            default_currency="AED",
            base_currency="AED",
        )
        db_session.add(other)
        db_session.flush()
        g.active_tenant_id = other.id
        NotificationService.send_notification("Theirs", "m")

        g.active_tenant_id = 1
        assert NotificationService.purge() == 1
        assert NotificationService.purge() == 0

        g.active_tenant_id = other.id
        assert [n["title"] for n in NotificationService.get_recent_notifications(10)] == ["Theirs"]


class TestDeliveryStatus:
    def test_durable_write_failure_is_surfaced(self, mocker):
        logger = mocker.patch("services.notification_service.logger")
        mocker.patch.object(
            NotificationService,
            "_persist_notification",
            side_effect=RuntimeError("audit table down"),
        )

        n = NotificationService.send_notification("Security alert", "body")

        assert n["delivery_status"] == "failed"
        assert n["title"] == "Security alert"
        logger.exception.assert_called_once()
        assert "audit table down" in str(logger.exception.call_args)
        assert _persisted_rows() == []

    def test_successful_write_reports_delivered(self):
        n = NotificationService.send_notification("T", "m")
        assert n["delivery_status"] == "delivered"
        assert _persisted_rows()[0].changes["delivery_status"] == "delivered"


class TestNotifyHelpers:
    def test_notify_payment_received(self):
        n = NotificationService.notify_payment_received(100, "Ali", "cash")
        assert n["type"] == "success"
        assert n["data"]["amount"] == 100
        assert n["delivery_status"] == "delivered"

    def test_notify_security_alert(self):
        n = NotificationService.notify_security_alert("Brute force", "5 fails")
        assert n["type"] == "danger"
        assert n["data"]["alert_type"] == "Brute force"

    def test_notify_purchase_activated(self):
        n = NotificationService.notify_purchase_activated("Gold", "Sara")
        assert n["type"] == "info"
        assert "Gold" in n["message"]

    def test_notify_auto_approval(self):
        n = NotificationService.notify_auto_approval(3, 500)
        assert n["type"] == "success"
        assert n["data"]["count"] == 3


class TestSecurityService:
    def test_blacklisted_ip_is_suspicious(self):
        SecurityService._blacklist.add("1.2.3.4")
        with patch.object(NotificationService, "notify_security_alert") as alert:
            result = SecurityService.detect_suspicious_activity("1.2.3.4", "Mozilla", "login")
        assert result["suspicious"] is True
        assert result["reason"] == "blacklisted_ip"
        alert.assert_called_once()

    def test_too_many_failed_attempts_blacklists(self):
        ip = "9.9.9.9"
        SecurityService._failed_attempts[ip] = {"count": 5, "first_attempt": None, "last_attempt": None}
        with patch.object(NotificationService, "notify_security_alert"):
            result = SecurityService.detect_suspicious_activity(ip, "Mozilla", "login")
        assert result["reason"] == "too_many_failed_attempts"
        assert ip in SecurityService._blacklist

    def test_suspicious_user_agent(self):
        with patch.object(NotificationService, "notify_security_alert"):
            result = SecurityService.detect_suspicious_activity("8.8.8.8", "Googlebot crawler", "scan")
        assert result["reason"] == "suspicious_user_agent"

    def test_clean_activity(self):
        result = SecurityService.detect_suspicious_activity("8.8.8.8", "Mozilla/5.0", "login")
        assert result == {"suspicious": False}

    def test_log_and_reset_failed_attempts(self):
        SecurityService.log_failed_attempt("1.1.1.1")
        SecurityService.log_failed_attempt("1.1.1.1")
        assert SecurityService._failed_attempts["1.1.1.1"]["count"] == 2
        SecurityService.reset_failed_attempts("1.1.1.1")
        assert "1.1.1.1" not in SecurityService._failed_attempts

    def test_get_security_status_levels(self):
        SecurityService._blacklist = {"a", "b", "c", "d", "e", "f"}
        SecurityService._failed_attempts = {f"ip{i}": {"count": 1} for i in range(12)}
        status = SecurityService.get_security_status()
        assert status["blacklisted_ips"] == 6
        assert status["security_level"] == "medium"
        SecurityService._blacklist = {f"ip{i}" for i in range(15)}
        assert SecurityService.get_security_status()["security_level"] == "low"

    def test_security_level_high(self):
        SecurityService._blacklist = set()
        SecurityService._failed_attempts = {}
        assert SecurityService.get_security_status()["security_level"] == "high"
