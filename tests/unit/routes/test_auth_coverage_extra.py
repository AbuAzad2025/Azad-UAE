"""Focused coverage for routes/auth.py uncovered branches.

Targets: invalid payment-status token id (67), the fail-closed generic token
exception handler (81-84), both break-glass master-login refusal paths
(210-211 disabled in the master helper, 214-216 helper raising), the forced
password-reset redirect from _perform_login (362-363), and the
/force-change-password route itself (596).

Reuses the mock builders and app fixture from the existing auth coverage
suite so the route boundary is prepared identically.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from tests.unit.routes.conftest import _chain_query
from tests.unit.routes.test_auth_routes import _login_patches, _mock_user


@pytest.fixture
def auth_app(app_factory, auth_config):
    from routes.auth import auth_bp
    from routes.public import public_bp

    return app_factory(auth_bp, public_bp, config_overrides=auth_config)


@pytest.fixture
def auth_config():
    return {
        "MASTER_LOGIN_ENABLED": True,
        "NOWPAYMENTS_IP_WHITELIST": ["127.0.0.1", "185.71.76.0/24"],
    }


@pytest.fixture(autouse=True)
def _patch_db(mock_db):
    pass


class TestPaymentStatusTokens:
    def test_invalid_payment_id_is_rejected(self, auth_app):
        from routes.auth import issue_payment_status_token

        with auth_app.app_context(), pytest.raises(ValueError, match="Invalid payment id"):
            issue_payment_status_token("bad id with spaces")

    def test_unexpected_serializer_error_fails_closed(self, auth_app):
        from routes.auth import verify_payment_status_token

        serializer = MagicMock()
        serializer.loads.side_effect = RuntimeError("serializer backend down")
        with (
            auth_app.app_context(),
            patch("routes.auth._payment_status_token_serializer", return_value=serializer),
        ):
            assert verify_payment_status_token("pay-1", "valid-looking-token") is False
        serializer.loads.assert_called_once()


class TestMasterLoginRefusalBranches:
    def _owner(self):
        return _mock_user(is_owner=True, tenant_id=None, password_ok=False)

    def test_master_helper_disabled_returns_disabled_reason(self, auth_app):
        auth_app.config["MASTER_LOGIN_ENABLED"] = True
        with (
            auth_app.test_request_context("/auth/login"),
            patch("models.User.query", _chain_query(first=self._owner())),
            patch("routes.auth.is_global_owner_user", return_value=True),
            patch("utils.master_login.is_master_login_enabled", return_value=False),
        ):
            from routes.auth import _validate_credentials

            user, master_used, meta = _validate_credentials("owner", "wrong")

        assert user is not None
        assert master_used is False
        assert meta == {"reason": "disabled"}

    def test_master_helper_exception_fails_closed(self, auth_app):
        auth_app.config["MASTER_LOGIN_ENABLED"] = True
        with (
            auth_app.test_request_context("/auth/login"),
            patch("models.User.query", _chain_query(first=self._owner())),
            patch("routes.auth.is_global_owner_user", return_value=True),
            patch("utils.master_login.is_master_login_enabled", return_value=True),
            patch(
                "utils.master_login.try_master_login",
                side_effect=RuntimeError("master backend down"),
            ),
        ):
            from routes.auth import _validate_credentials

            user, master_used, meta = _validate_credentials("owner", "wrong")

        assert user is not None
        assert master_used is False
        assert meta == {}


class TestForcedPasswordResetRedirect:
    def test_perform_login_redirects_to_force_change(self, auth_app):
        from utils.decorators import FORCE_PASSWORD_RESET_SESSION_KEY

        user = _mock_user()
        patches = _login_patches(user=user)
        atomic_cm = MagicMock()
        atomic_cm.__enter__ = MagicMock()
        atomic_cm.__exit__ = MagicMock(return_value=False)
        patches.append(patch("routes.auth.atomic_transaction", return_value=atomic_cm))
        patches.append(patch("routes.auth.UserService.password_change_required", return_value=True))
        for item in patches:
            item.start()
        try:
            with auth_app.test_request_context("/auth/login", environ_base={"REMOTE_ADDR": "127.0.0.1"}):
                from flask import session

                from routes.auth import _perform_login

                resp = _perform_login(user, False, 1, None, "users", False, {})
                assert session.get(FORCE_PASSWORD_RESET_SESSION_KEY) == user.id
        finally:
            for item in reversed(patches):
                item.stop()
        assert resp.status_code == 302
        assert "force-change-password" in resp.headers["Location"]


class TestForceChangePasswordRoute:
    def _client(self, auth_app):
        from extensions import login_manager
        from routes.main import main_bp

        app = auth_app
        if "main" not in app.blueprints:
            app.register_blueprint(main_bp)
        login_manager.init_app(app)
        return app.test_client()

    def test_wrong_session_owner_is_redirected(self, auth_app):
        from utils.decorators import FORCE_PASSWORD_RESET_SESSION_KEY

        client = self._client(auth_app)
        user = _mock_user(id=1)
        with (
            patch("flask_login.utils._get_user", return_value=user),
            patch("routes.auth.render_template", return_value="ok"),
        ):
            with client.session_transaction() as sess:
                sess[FORCE_PASSWORD_RESET_SESSION_KEY] = 999
            resp = client.get("/auth/force-change-password")
        assert resp.status_code == 302

    def test_get_renders_for_forced_user(self, auth_app):
        from utils.decorators import FORCE_PASSWORD_RESET_SESSION_KEY

        client = self._client(auth_app)
        user = _mock_user(id=1)
        with patch("flask_login.utils._get_user", return_value=user):
            with client.session_transaction() as sess:
                sess[FORCE_PASSWORD_RESET_SESSION_KEY] = 1
            resp = client.get("/auth/force-change-password")
        assert resp.status_code == 200
        assert b"password" in resp.data.lower()

    def test_post_valid_password_clears_marker(self, auth_app, mocker):
        from utils.decorators import FORCE_PASSWORD_RESET_SESSION_KEY

        client = self._client(auth_app)
        user = _mock_user(id=1)
        mocker.patch("utils.password_validator.PasswordValidator.validate", return_value=(True, []))
        audit = mocker.patch("routes.auth.LoggingCore.log_audit")
        with patch("flask_login.utils._get_user", return_value=user):
            with client.session_transaction() as sess:
                sess[FORCE_PASSWORD_RESET_SESSION_KEY] = 1
            resp = client.post(
                "/auth/force-change-password",
                data={"new_password": "StrongPass123!", "confirm_password": "StrongPass123!"},
            )
            with client.session_transaction() as sess:
                assert FORCE_PASSWORD_RESET_SESSION_KEY not in sess
        assert resp.status_code == 302
        user.set_password.assert_called_once_with("StrongPass123!")
        audit.assert_called_once()

    def test_post_mismatched_password_shows_error(self, auth_app, mocker):
        from utils.decorators import FORCE_PASSWORD_RESET_SESSION_KEY

        client = self._client(auth_app)
        user = _mock_user(id=1)
        mocker.patch("utils.password_validator.PasswordValidator.validate", return_value=(True, []))
        with patch("flask_login.utils._get_user", return_value=user):
            with client.session_transaction() as sess:
                sess[FORCE_PASSWORD_RESET_SESSION_KEY] = 1
            resp = client.post(
                "/auth/force-change-password",
                data={"new_password": "StrongPass123!", "confirm_password": "different"},
            )
        assert resp.status_code == 200
        assert b"password" in resp.data.lower()
        user.set_password.assert_not_called()
