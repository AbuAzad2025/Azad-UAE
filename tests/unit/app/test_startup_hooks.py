"""Factory startup hooks executed when SKIP_SYSTEM_INTEGRITY is absent."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest


@contextmanager
def _boot_with_integrity(integrity_mock):
    from app.factory import create_app
    from tests.conftest import TestConfig

    patches = [
        patch("bootstrap.blueprints.register_blueprints"),
        patch("app.factory.register_error_handlers"),
        patch("app.factory.register_context_processors"),
        patch("app.factory.LoggingCore.setup"),
        patch("app.factory.LoggingCore.schedule_cleanup"),
        patch("app.factory.run_system_integrity_check", integrity_mock),
        # These tests are about the integrity and maintenance hooks firing, so
        # they need the boot to believe the schema is there. Without this the
        # boot correctly refuses to seed an unmigrated database and skips both
        # hooks - which is the behaviour, but not what is under test here.
        patch(
            "app.factory.run_boot_provisioning",
            side_effect=lambda app, phase="pre": app.extensions.__setitem__("schema_ready", True),
        ),
        patch("cli_commands.register_cli_commands"),
    ]
    for p in patches:
        p.start()
    try:
        yield create_app(TestConfig)
    finally:
        for p in reversed(patches):
            p.stop()


@pytest.fixture
def allow_hooks(monkeypatch):
    monkeypatch.delenv("SKIP_SYSTEM_INTEGRITY", raising=False)


@contextmanager
def _capture_logger(caplog, name):
    """Capture records from a logger configured with propagate=False.

    LoggingCore deliberately sets propagate=False on application loggers so
    production output is not duplicated. caplog listens at the root, so those
    records never reach it; attaching caplog's handler to the logger captures
    them without changing production logging behaviour.
    """
    logger = logging.getLogger(name)
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        logger.removeHandler(caplog.handler)
        logger.setLevel(old_level)


class TestFactoryStartupHooks:
    def test_integrity_and_maintenance_hooks_run(self, allow_hooks, mocker):
        from services.maintenance_service import run_default_tenant_maintenance_api as _real_svc  # noqa: F401

        integrity = MagicMock()
        svc = mocker.patch(
            "services.maintenance_service.run_default_tenant_maintenance_api",
            return_value={"action_needed": False},
        )
        with _boot_with_integrity(integrity) as app:
            assert app is not None
        integrity.assert_called_once()
        assert svc.call_count == 1

    def test_maintenance_no_action_branch_logged(self, allow_hooks, mocker, caplog):
        mocker.patch(
            "services.maintenance_service.run_default_tenant_maintenance_api",
            return_value={"action_needed": False},
        )
        with caplog.at_level(logging.INFO), _capture_logger(caplog, "app.factory"), _boot_with_integrity(MagicMock()):
            pass
        assert any("no action needed" in r.getMessage() for r in caplog.records)

    def test_runtime_role_check_runs_when_boot_provisioning_is_skipped(self, monkeypatch, mocker):
        """SKIP_BOOT_PROVISIONING is optional provisioning; the security check is mandatory."""
        monkeypatch.setenv("SKIP_BOOT_PROVISIONING", "1")
        guard = mocker.patch("app.factory.assert_runtime_role_least_privilege")
        with _boot_with_integrity(MagicMock()):
            pass
        guard.assert_called_once()

    def test_runtime_role_check_failure_aborts_startup_even_when_skipping(self, monkeypatch, mocker):
        monkeypatch.setenv("SKIP_BOOT_PROVISIONING", "1")
        mocker.patch(
            "app.factory.assert_runtime_role_least_privilege",
            side_effect=RuntimeError("over-privileged runtime role"),
        )
        with pytest.raises(RuntimeError, match="over-privileged"):
            with _boot_with_integrity(MagicMock()):
                pass
