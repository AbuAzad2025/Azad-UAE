from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask


@pytest.fixture
def flask_app():
    return Flask(__name__)


class TestGenerateDeviceFingerprint:
    def test_hashes_request_headers(self, flask_app):
        with flask_app.test_request_context(
            "/",
            headers={
                "User-Agent": "TestAgent/1.0",
                "Accept-Language": "en-US",
                "Accept-Encoding": "gzip",
                "Sec-Ch-Ua-Platform": "Windows",
            },
        ):
            from utils.advanced_audit import generate_device_fingerprint

            fp1 = generate_device_fingerprint()
            fp2 = generate_device_fingerprint()

        assert len(fp1) == 16
        assert fp1 == fp2

    def test_handles_missing_headers(self, flask_app):
        with flask_app.test_request_context("/"):
            from utils.advanced_audit import generate_device_fingerprint

            fp = generate_device_fingerprint()

        assert len(fp) == 16
        assert all(c in "0123456789abcdef" for c in fp)


class TestRemovedSensitiveAuditHelpers:
    """W6B: the deleted helpers must stay gone; LoggingCore.log_audit is the path."""

    _REMOVED = ("log_sensitive_action", "notify_admin_of_sensitive_action")

    @pytest.mark.parametrize("helper", _REMOVED)
    def test_removed_helper_is_not_exposed(self, helper):
        import utils.advanced_audit as advanced_audit

        assert not hasattr(advanced_audit, helper)

    def test_removed_helpers_are_absent_from_module_source(self):
        import inspect

        import utils.advanced_audit as advanced_audit

        source = inspect.getsource(advanced_audit)
        for helper in self._REMOVED:
            assert helper not in source

    def test_log_audit_is_the_supported_audit_path(self):
        from services.logging_core import LoggingCore

        ctx = {"tenant_id": 1, "user_id": 9, "ip": "10.0.0.1", "ua": "pytest"}
        with (
            patch.object(LoggingCore, "_flush_audit_outbox"),
            patch.object(LoggingCore, "_session_has_pending_work", return_value=True),
            patch("services.logging_core._get_request_context", return_value=ctx),
            patch("extensions.db.session") as session,
            patch("models.audit.AuditLog") as audit_ctor,
        ):
            LoggingCore.log_audit(
                "update", table_name="users", record_id=3, changes={"role": "admin"}, severity="medium"
            )

        audit_ctor.assert_called_once()
        values = audit_ctor.call_args.kwargs
        assert values["action"] == "update"
        assert values["table_name"] == "users"
        assert values["record_id"] == 3
        assert values["tenant_id"] == 1
        assert values["user_id"] == 9
        assert json.loads(values["changes"])["_meta"]["severity"] == "medium"
        session.add.assert_called_once_with(audit_ctor.return_value)
        session.flush.assert_called_once()


class TestTrackLoginAttempt:
    def test_success_resets_attempts_and_sets_last_login(self):
        user = MagicMock()
        user.login_attempts = 4
        user.last_login = None
        user.locked_until = None
        query = MagicMock()
        query.filter_by.return_value.first.return_value = user
        session = MagicMock()

        with (
            patch("models.User") as user_model,
            patch("utils.advanced_audit.db.session", session),
        ):
            user_model.query = query
            from utils.advanced_audit import track_login_attempt

            track_login_attempt("alice", success=True, ip_address="1.2.3.4")

        assert user.login_attempts == 0
        assert user.last_login is not None
        session.flush.assert_called_once()

    def test_failed_attempt_increments_without_lock_below_threshold(self):
        user = MagicMock()
        user.login_attempts = 2
        user.locked_until = None
        query = MagicMock()
        query.filter_by.return_value.first.return_value = user
        session = MagicMock()

        with (
            patch("models.User") as user_model,
            patch("utils.advanced_audit.db.session", session),
        ):
            user_model.query = query
            from utils.advanced_audit import track_login_attempt

            track_login_attempt("bob", success=False, ip_address="1.2.3.4")

        assert user.login_attempts == 3
        assert user.locked_until is None
        session.flush.assert_called_once()

    def test_failed_attempt_locks_account_at_threshold(self):
        user = MagicMock()
        user.login_attempts = 4
        user.locked_until = None
        query = MagicMock()
        query.filter_by.return_value.first.return_value = user

        with (
            patch("models.User") as user_model,
            patch("utils.advanced_audit.db.session"),
        ):
            user_model.query = query
            from utils.advanced_audit import track_login_attempt

            before = datetime.now(UTC)
            track_login_attempt("carol", success=False, ip_address="5.6.7.8")
            after = datetime.now(UTC)

        assert user.login_attempts == 5
        assert user.locked_until is not None
        assert before + timedelta(minutes=14) < user.locked_until < after + timedelta(minutes=16)

    def test_unknown_user_is_noop(self):
        query = MagicMock()
        query.filter_by.return_value.first.return_value = None
        session = MagicMock()

        with (
            patch("models.User") as user_model,
            patch("utils.advanced_audit.db.session", session),
        ):
            user_model.query = query
            from utils.advanced_audit import track_login_attempt

            track_login_attempt("missing", success=False, ip_address="9.9.9.9")

        session.flush.assert_not_called()


class TestGetSecurityEvents:
    @staticmethod
    def _build_query(rows):
        query = MagicMock()
        query.filter.return_value = query
        query.filter_by.return_value = query
        query.order_by.return_value.limit.return_value.all.return_value = rows
        return query

    def test_returns_recent_security_actions(self):
        rows = [MagicMock(action="login"), MagicMock(action="delete")]
        query = self._build_query(rows)
        created_at = MagicMock()
        created_at.__ge__ = MagicMock(return_value="since_filter")

        with patch("models.AuditLog") as audit_log:
            audit_log.query = query
            audit_log.created_at = created_at
            audit_log.action = MagicMock()
            from utils.advanced_audit import get_security_events

            result = get_security_events(days=7)

        assert result == rows
        assert query.filter.call_count == 2
        query.filter.assert_any_call("since_filter")
        query.order_by.assert_called_once()
        query.order_by.return_value.limit.assert_called_once_with(100)

    def test_filters_by_user_when_provided(self):
        query = self._build_query([])
        created_at = MagicMock()
        created_at.__ge__ = MagicMock(return_value="since_filter")

        with patch("models.AuditLog") as audit_log:
            audit_log.query = query
            audit_log.created_at = created_at
            audit_log.action = MagicMock()
            from utils.advanced_audit import get_security_events

            get_security_events(user_id=15, days=30)

        query.filter_by.assert_called_once_with(user_id=15)
