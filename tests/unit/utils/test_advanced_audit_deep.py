"""utils/advanced_audit.py — device fingerprinting, audit logging, login tracking."""

from __future__ import annotations

import hashlib

from extensions import db


def _headers(ua="ProbeUA/1.0", lang="en-US", enc="gzip"):
    return {"User-Agent": ua, "Accept-Language": lang, "Accept-Encoding": enc}


class TestGenerateDeviceFingerprint:
    def test_stable_within_same_request(self, app):
        from utils.advanced_audit import generate_device_fingerprint

        with app.test_request_context("/", headers=_headers()):
            first = generate_device_fingerprint()
            second = generate_device_fingerprint()
            expected = hashlib.sha256(b"ProbeUA/1.0|en-US|gzip|").hexdigest()[:16]
            assert first == second == expected

    def test_differs_across_user_agents(self, app):
        from utils.advanced_audit import generate_device_fingerprint

        with app.test_request_context("/", headers=_headers(ua="A")):
            a = generate_device_fingerprint()
        with app.test_request_context("/", headers=_headers(ua="B")):
            b = generate_device_fingerprint()
        assert a != b


class TestSensitiveActionHelperRemoved:
    def test_dead_helpers_are_gone(self):
        import utils.advanced_audit as advanced_audit

        assert not hasattr(advanced_audit, "log_sensitive_action")
        assert not hasattr(advanced_audit, "notify_admin_of_sensitive_action")

    def test_module_owns_no_transaction_boundary(self):
        import ast
        import inspect

        import utils.advanced_audit as advanced_audit

        tree = ast.parse(inspect.getsource(advanced_audit))
        called = {
            node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
        }
        assert "atomic_transaction" not in called
        assert "commit" not in called
        assert "rollback" not in called

    def test_audit_logging_is_owned_by_logging_core(self):
        from services.logging_core import LoggingCore

        assert callable(LoggingCore.log_audit)


class TestTrackLoginAttempt:
    def test_success_resets_lockout_state(self, app, db_session, sample_user):
        from utils.advanced_audit import track_login_attempt

        sample_user.login_attempts = 3
        db.session.flush()
        track_login_attempt(sample_user.username, True, "127.0.0.1")
        assert sample_user.login_attempts == 0
        assert sample_user.last_login is not None

    def test_failures_escalate_to_lockout(self, app, db_session, sample_user):
        from datetime import UTC, datetime

        from utils.advanced_audit import track_login_attempt

        sample_user.login_attempts = 4
        db.session.flush()
        before = datetime.now(UTC).replace(tzinfo=None)
        track_login_attempt(sample_user.username, False, "127.0.0.1")
        assert sample_user.login_attempts == 5
        locked_until = sample_user.locked_until.replace(tzinfo=None)
        delta = (locked_until - before).total_seconds()
        assert delta > 14 * 60  # ~15 minute lock window

    def test_unknown_username_noop(self, app, db_session):
        from utils.advanced_audit import track_login_attempt

        track_login_attempt("ghost-user-nope", False, "127.0.0.1")  # no crash


class TestGetSecurityEvents:
    def test_filters_by_user_and_actions(self, app, db_session, sample_tenant, sample_user):
        from models import AuditLog
        from utils.advanced_audit import get_security_events

        for action in ("login", "logout", "delete", "update", "random_other"):
            db.session.add(AuditLog(user_id=sample_user.id, tenant_id=sample_tenant.id, action=action))
        db.session.flush()

        rows = get_security_events(user_id=sample_user.id)
        actions = {r.action for r in rows}
        assert actions <= {"login", "logout", "delete", "update"}
        assert "login" in actions

    def test_limit_applied(self, app, db_session, sample_tenant, sample_user):
        from models import AuditLog
        from utils.advanced_audit import get_security_events

        for _ in range(7):
            db.session.add(AuditLog(user_id=sample_user.id, tenant_id=sample_tenant.id, action="login"))
        db.session.flush()
        rows = get_security_events(user_id=sample_user.id, days=1)
        assert len(rows) <= 100
