"""Unit tests for utils/maintenance_mode.py - the platform maintenance gate."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from utils.maintenance_mode import is_maintenance_mode, maintenance_denial


def _patch_mode(enabled):
    return patch("utils.maintenance_mode.is_maintenance_mode", return_value=enabled)


def _patch_owner(is_owner):
    user = MagicMock()
    user.is_authenticated = True
    return patch("flask_login.current_user", user), patch(
        "utils.auth_helpers.is_global_owner_user", return_value=is_owner
    )


class TestIsMaintenanceMode:
    def test_disabled(self, app):
        settings = MagicMock(maintenance_mode=False)
        with app.test_request_context("/sales/"), patch("models.system_settings.SystemSettings") as cls:
            cls.query.filter_by.return_value.first.return_value = settings
            assert is_maintenance_mode() is False

    def test_enabled(self, app):
        settings = MagicMock(maintenance_mode=True)
        with app.test_request_context("/sales/"), patch("models.system_settings.SystemSettings") as cls:
            cls.query.filter_by.return_value.first.return_value = settings
            assert is_maintenance_mode() is True

    def test_no_settings_row_is_disabled(self, app):
        with app.test_request_context("/sales/"), patch("models.system_settings.SystemSettings") as cls:
            cls.query.filter_by.return_value.first.return_value = None
            assert is_maintenance_mode() is False

    def test_cached_per_request(self, app):
        settings = MagicMock(maintenance_mode=False)
        with app.test_request_context("/sales/"), patch("models.system_settings.SystemSettings") as cls:
            cls.query.filter_by.return_value.first.return_value = settings
            is_maintenance_mode()
            is_maintenance_mode()
            assert cls.query.filter_by.return_value.first.call_count == 1


class TestMaintenanceDenial:
    def test_disabled_lets_everything_through(self, app):
        with app.test_request_context("/sales/"), _patch_mode(False):
            assert maintenance_denial("sales") is None

    @pytest.mark.parametrize("blueprint", ["auth", "owner", "billing_webhooks", "language"])
    def test_allowed_blueprints_keep_working(self, app, blueprint):
        with app.test_request_context(f"/{blueprint}/"), _patch_mode(True):
            assert maintenance_denial(blueprint) is None

    @pytest.mark.parametrize("path", ["/api/health", "/api/version", "/health"])
    def test_health_endpoints_stay_reachable(self, app, path):
        with app.test_request_context(path), _patch_mode(True):
            assert maintenance_denial("api") is None

    def test_owner_passes(self, app):
        user_patch, owner_patch = _patch_owner(True)
        with app.test_request_context("/sales/"), _patch_mode(True), user_patch, owner_patch:
            assert maintenance_denial("sales") is None

    def test_tenant_blueprint_is_blocked(self, app):
        user_patch, owner_patch = _patch_owner(False)
        with app.test_request_context("/sales/"), _patch_mode(True), user_patch, owner_patch:
            response = maintenance_denial("sales")
        assert response is not None
        body, status = response
        assert status == 503

    def test_api_call_gets_json_503(self, app):
        user_patch, owner_patch = _patch_owner(False)
        with (
            app.test_request_context("/api/v2/stock/sync", headers={"Accept": "application/json"}),
            _patch_mode(True),
            user_patch,
            owner_patch,
        ):
            body, status = maintenance_denial("stock_sync")
        assert status == 503
        assert body.get_json()["error"] == "MAINTENANCE"

    def test_anonymous_tenant_page_is_blocked(self, app):
        with app.test_request_context("/sales/"), _patch_mode(True):
            body, status = maintenance_denial("sales")
        assert status == 503
