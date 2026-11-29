"""Real coverage-boost tests for ``services.integration_service``.

Covers the enable gate, webhook-secret rotation/overlap window, partial config
merges, and the disabled / SSRF / redirect branches of the two test probes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from models.integration_settings import IntegrationSettings
from services.integration_service import IntegrationService


@pytest.fixture(autouse=True)
def _ctx(app, db_session):
    with app.app_context():
        yield
        db_session.rollback()


def _config_row(service_name, config, *, enabled=True):
    row = MagicMock()
    row.service_name = service_name
    row.enabled = enabled
    row.get_config.return_value = config
    return row


class TestEnableGate:
    def test_missing_row_defaults_to_enabled(self, db_session):
        name = f"never-saved-{uuid.uuid4().hex[:8]}"
        assert IntegrationService.is_enabled(name) is True
        assert IntegrationService.is_enabled(name, tenant_id=999) is True

    def test_saved_disabled_row_is_refused(self, db_session):
        name = f"disabled-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, enabled=False)
        db_session.add(row)
        db_session.flush()
        assert IntegrationService.is_enabled(name) is False

    def test_tenant_row_does_not_leak_into_platform_scope(self, db_session, sample_tenant):
        name = f"tenant-only-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, tenant_id=sample_tenant.id, enabled=False)
        db_session.add(row)
        db_session.flush()
        assert IntegrationService.is_enabled(name, tenant_id=sample_tenant.id) is False
        # The platform-global lookup is strictly NULL-tenant scoped.
        assert IntegrationService.is_enabled(name) is True


class TestWebhookSecretCandidates:
    def test_missing_row_raises(self):
        name = f"no-webhook-{uuid.uuid4().hex[:8]}"
        with pytest.raises(RuntimeError, match="No .* integration configured"):
            IntegrationService.webhook_secret_candidates(name)

    def test_ipn_secret_is_accepted(self, db_session):
        name = f"ipn-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, enabled=True)
        row.set_config({"ipn_secret": "ipn-value"})
        db_session.add(row)
        db_session.flush()
        assert IntegrationService.webhook_secret_candidates(name) == ["ipn-value"]

    def test_api_secret_is_accepted(self, db_session):
        name = f"api-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, enabled=True)
        row.set_config({"api_secret": "api-value"})
        db_session.add(row)
        db_session.flush()
        assert IntegrationService.webhook_secret_candidates(name) == ["api-value"]

    def test_active_previous_secret_is_kept(self, db_session):
        name = f"overlap-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, enabled=True)
        rotated = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        row.set_config(
            {
                "webhook_secret": "new-secret",
                "previous_webhook_secret": "old-secret",
                "webhook_secret_rotated_at": rotated,
            }
        )
        db_session.add(row)
        db_session.flush()
        assert IntegrationService.webhook_secret_candidates(name) == ["new-secret", "old-secret"]

    def test_naive_rotation_timestamp_is_treated_as_utc(self, db_session):
        name = f"naive-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, enabled=True)
        rotated = (datetime.now(UTC) - timedelta(hours=1)).replace(tzinfo=None).isoformat()
        row.set_config(
            {
                "webhook_secret": "new-secret",
                "previous_webhook_secret": "old-secret",
                "webhook_secret_rotated_at": rotated,
            }
        )
        db_session.add(row)
        db_session.flush()
        assert IntegrationService.webhook_secret_candidates(name) == ["new-secret", "old-secret"]

    def test_expired_previous_secret_is_dropped(self, db_session):
        name = f"expired-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, enabled=True)
        rotated = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
        row.set_config(
            {
                "webhook_secret": "new-secret",
                "previous_webhook_secret": "old-secret",
                "webhook_secret_rotated_at": rotated,
            }
        )
        db_session.add(row)
        db_session.flush()
        assert IntegrationService.webhook_secret_candidates(name) == ["new-secret"]

    def test_malformed_rotation_timestamp_drops_previous(self, db_session):
        name = f"malformed-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, enabled=True)
        row.set_config(
            {
                "webhook_secret": "new-secret",
                "previous_webhook_secret": "old-secret",
                "webhook_secret_rotated_at": "not-a-date",
            }
        )
        db_session.add(row)
        db_session.flush()
        assert IntegrationService.webhook_secret_candidates(name) == ["new-secret"]

    def test_no_configured_secret_fails_closed(self, db_session):
        name = f"secretless-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, enabled=True)
        row.set_config({})
        db_session.add(row)
        db_session.flush()
        with pytest.raises(RuntimeError, match="No active webhook secret"):
            IntegrationService.webhook_secret_candidates(name)


class TestRotationAndMerge:
    def test_empty_secret_is_refused(self):
        with pytest.raises(ValueError, match="cannot be empty"):
            IntegrationService.rotate_webhook_secret("webhook", "   ")

    def test_rotation_keeps_old_secret_and_audits(self, mocker):
        mocker.patch.object(IntegrationService, "webhook_secret_candidates", return_value=["old-secret"])
        merge = mocker.patch.object(IntegrationService, "merge_config")
        audit = mocker.patch("services.logging_core.LoggingCore.log_audit")

        assert IntegrationService.rotate_webhook_secret("webhook", "  new-secret  ", actor_id=7) is True
        updates = merge.call_args.args[1]
        assert updates["previous_webhook_secret"] == "old-secret"
        assert updates["webhook_secret"] == "new-secret"
        assert updates["webhook_secret_rotated_at"]
        audit.assert_called_once()
        assert audit.call_args.kwargs["severity"] == "high"

    def test_merge_config_ignores_keep_and_none_values(self, db_session):
        name = f"merge-{uuid.uuid4().hex[:8]}"
        row = IntegrationSettings(service_name=name, enabled=True)
        row.set_config({"original": "kept"})
        db_session.add(row)
        db_session.flush()

        merged = IntegrationService.merge_config(
            name,
            {
                "original": "__keep__",
                "ignored": None,
                "added": "new-value",
            },
        )
        assert merged == {"original": "kept", "added": "new-value"}
        assert row.get_config() == merged


class TestDisabledAndGuardedProbes:
    def test_disabled_email_probe_short_circuits(self, app, mocker):
        row = _config_row("email", {"from_email": "ops@test.local"}, enabled=False)
        mocker.patch.object(IntegrationSettings, "get_service_config", return_value=row)
        mocker.patch.object(IntegrationService, "is_enabled", return_value=False)
        send = mocker.patch("services.integration_service.mail.send")

        ok, message = IntegrationService.test_email()

        assert ok is False
        assert "معطلة" in message
        send.assert_not_called()
        assert row.last_test_status == "failed"

    def test_disabled_currency_probe_short_circuits(self, mocker):
        row = _config_row("currency_api", {"api_key": "key"}, enabled=False)
        mocker.patch.object(IntegrationSettings, "get_service_config", return_value=row)
        mocker.patch.object(IntegrationService, "is_enabled", return_value=False)
        get = mocker.patch("services.integration_service.requests.get")

        ok, message = IntegrationService.test_currency_api()

        assert ok is False
        assert "معطلة" in message
        get.assert_not_called()
        assert row.last_test_status == "failed"

    def test_currency_probe_rejects_private_url(self, mocker):
        row = _config_row("currency_api", {"api_key": "key"})
        mocker.patch.object(IntegrationSettings, "get_service_config", return_value=row)
        mocker.patch.object(IntegrationService, "is_enabled", return_value=True)
        mocker.patch(
            "ai_knowledge.expansion.knowledge_expansion.is_public_http_url",
            return_value=False,
        )
        get = mocker.patch("services.integration_service.requests.get")

        ok, message = IntegrationService.test_currency_api()

        assert ok is False
        assert "غير مسموح" in message
        get.assert_not_called()

    def test_currency_probe_rejects_redirect(self, mocker):
        row = _config_row("currency_api", {"api_key": "key"})
        mocker.patch.object(IntegrationSettings, "get_service_config", return_value=row)
        mocker.patch.object(IntegrationService, "is_enabled", return_value=True)
        mocker.patch(
            "ai_knowledge.expansion.knowledge_expansion.is_public_http_url",
            return_value=True,
        )
        mocker.patch(
            "services.integration_service.requests.get",
            return_value=MagicMock(status_code=302),
        )

        ok, message = IntegrationService.test_currency_api()

        assert ok is False
        assert "أعاد توجيهاً" in message
        assert row.last_test_status == "failed"
