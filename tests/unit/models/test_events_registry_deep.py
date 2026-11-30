"""models/events listener-group registry deep coverage.

The per-process idempotency set is cleared by the shared models conftest
before/after every test, so calling ``register_all_listeners`` twice inside a
single test deterministically exercises both the first-register and the
duplicate-skip branches of every group.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

from models.events import (
    _LISTENER_GROUPS_REGISTERED,
    _audit_outbox_payload,
    _mark,
    _write_audit_delete_row,
    register_advanced_sale_listener,
    register_all_listeners,
)


class TestListenerGroupRegistry:
    def test_first_call_marks_true(self):
        assert _mark("probe-unique-a") is True

    def test_second_call_skips_and_logs(self, caplog):
        _mark("probe-unique-b")
        with caplog.at_level(logging.INFO):
            assert _mark("probe-unique-b") is False
        assert any("already registered" in r.message for r in caplog.records)


class TestRegisterAllListenersMatrix:
    def test_double_registration_covers_every_group_branch(self):
        register_all_listeners()  # all groups: _mark True path
        # AI listeners stay disabled by default (skip branch already covered);
        # duplicate call drives every `if not _mark(...)` early return.
        register_all_listeners()
        assert "sale" in _LISTENER_GROUPS_REGISTERED

    def test_ai_enabled_warning_path(self, mocker):
        import pytest

        mocker.patch("models.events.ai_orm_listeners_enabled", return_value=True)
        ai = mocker.patch("services.events_ai_service.register_ai_event_listeners")
        neural = mocker.patch("services.events_ai_service.register_neural_event_listeners")
        with pytest.warns(RuntimeWarning):
            register_all_listeners()
        ai.assert_called_once()
        neural.assert_called_once()

    def test_automatic_gl_listeners_skip_logged(self, caplog):
        from models.events import register_automatic_gl_listeners

        with caplog.at_level(logging.INFO):
            register_automatic_gl_listeners()
        assert any("Automatic GL listeners skipped" in r.message for r in caplog.records)

    def test_legacy_advanced_sale_listener_disabled(self, caplog, monkeypatch):
        import models.events as ev

        monkeypatch.setattr(ev, "_ADVANCED_SALE_LISTENER_ALLOWED", False)
        with caplog.at_level(logging.WARNING):
            register_advanced_sale_listener()
        assert any("legacy/disabled" in r.message for r in caplog.records)


class TestAdvancedSaleListenerIdempotency:
    def test_double_registration_does_not_stack_the_legacy_listener(self, mocker):
        """The legacy listener is disabled by default, but when explicitly
        enabled it must still register at most once per process."""
        import models.events as ev

        mocker.patch.object(ev, "_ADVANCED_SALE_LISTENER_ALLOWED", True)
        listens = mocker.patch("sqlalchemy.event.listens_for", return_value=lambda fn: fn)
        from models.events import register_advanced_sale_listener

        register_advanced_sale_listener()
        first_count = listens.call_count
        assert first_count > 0
        register_advanced_sale_listener()
        assert listens.call_count == first_count


class TestAuditDeleteRowWriter:
    def _connection(self, failing=False):
        conn = MagicMock()
        if failing:
            conn.begin_nested.side_effect = RuntimeError("savepoint boom")
        return conn

    def test_writes_audit_row_on_same_transaction(self, caplog):
        target = MagicMock(tenant_id=7, id=42, sale_number="S-1")
        conn = self._connection()
        with caplog.at_level(logging.DEBUG):
            _write_audit_delete_row(conn, target, "sales", "S-1")
        assert conn.execute.called
        ctx = conn.begin_nested.call_args
        assert ctx is not None

    def test_failure_requeues_to_durable_outbox(self, mocker, caplog):
        target = MagicMock(tenant_id=7, id=42)
        conn = self._connection(failing=True)
        queued = mocker.patch("services.logging_core.LoggingCore._append_outbox", return_value=True)
        with caplog.at_level(logging.WARNING):
            _write_audit_delete_row(conn, target, "purchases", None)
        queued.assert_called_once()
        assert queued.call_args.args[0] == "audit"
        assert any("queued to durable audit outbox" in r.message for r in caplog.records)

    def test_failure_without_outbox_reraises(self, mocker, caplog):
        import pytest

        target = MagicMock(tenant_id=7, id=42)
        conn = self._connection(failing=True)
        mocker.patch("services.logging_core.LoggingCore._append_outbox", return_value=False)
        with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match="savepoint boom"):
            _write_audit_delete_row(conn, target, "purchases", None)
        assert any("delete must roll back" in r.message for r in caplog.records)


class TestAuditOutboxPayload:
    def test_payload_uses_target_tenant_and_record_id(self):
        payload = _audit_outbox_payload(MagicMock(tenant_id=7, id=42), "sales", "S-1")
        assert payload["tenant_id"] == 7
        assert payload["record_id"] == 42
        assert payload["action"] == "delete"
        assert payload["table_name"] == "sales"
        assert "S-1" in payload["changes"]

    def test_payload_falls_back_to_request_tenant(self, mocker):
        mocker.patch(
            "services.logging_core._get_request_context",
            return_value={"tenant_id": 9, "user_id": 3, "ip": "1.2.3.4", "ua": "ua"},
        )
        payload = _audit_outbox_payload(MagicMock(tenant_id=None, id=42), "sales", None)
        assert payload["tenant_id"] == 9
        assert payload["user_id"] == 3
        assert payload["ip_address"] == "1.2.3.4"
        assert payload["user_agent"] == "ua"

    def test_request_context_failure_still_builds_payload(self, mocker):
        mocker.patch("services.logging_core._get_request_context", side_effect=RuntimeError("no ctx"))
        payload = _audit_outbox_payload(MagicMock(tenant_id=7, id=42), "sales", None)
        assert payload["tenant_id"] == 7
        assert payload["changes"] is None
