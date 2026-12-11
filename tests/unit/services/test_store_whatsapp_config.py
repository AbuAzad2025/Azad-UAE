"""WhatsApp send path must read the Integrations config (owner-managed),
with env vars as fallback — previously it read env only, so saving the
WhatsApp settings pages changed nothing about actual sending.
"""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.store_whatsapp_service import StoreWhatsAppService


def _row(enabled=True, cfg=None):
    row = SimpleNamespace(enabled=enabled)
    row.get_config = lambda: dict(cfg or {})
    return row


def _patch_row(monkeypatch, row):
    from models.integration_settings import IntegrationSettings

    query = MagicMock()
    query.filter_by.return_value.first.return_value = row
    monkeypatch.setattr(IntegrationSettings, "query", query, raising=False)
    monkeypatch.setattr("utils.tenanting.without_tenant_scope", lambda *a, **k: nullcontext())


class TestConfiguredWhatsappApi:
    def test_integrations_config_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_API_URL", "https://env.example/hook")
        monkeypatch.setenv("WHATSAPP_API_TOKEN", "envtok")
        _patch_row(monkeypatch, _row(True, {"api_url": "https://cfg.example/hook", "api_token": "cfgtok"}))
        assert StoreWhatsAppService._configured_whatsapp_api() == ("https://cfg.example/hook", "cfgtok")

    def test_disabled_row_falls_back_to_env(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_API_URL", "https://env.example/hook")
        monkeypatch.setenv("WHATSAPP_API_TOKEN", "envtok")
        _patch_row(monkeypatch, _row(False, {"api_url": "https://cfg.example/hook", "api_token": "cfgtok"}))
        assert StoreWhatsAppService._configured_whatsapp_api() == ("https://env.example/hook", "envtok")

    def test_no_row_falls_back_to_env(self, monkeypatch):
        monkeypatch.setenv("WHATSAPP_API_URL", "https://env.example/hook")
        monkeypatch.setenv("WHATSAPP_API_TOKEN", "envtok")
        _patch_row(monkeypatch, None)
        assert StoreWhatsAppService._configured_whatsapp_api() == ("https://env.example/hook", "envtok")


class TestSendMessageUsesConfig:
    def test_business_api_branch_posts_to_configured_url(self, app, monkeypatch):
        monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
        monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
        with (
            patch.object(
                StoreWhatsAppService,
                "_configured_whatsapp_api",
                return_value=("https://cfg.example/hook", "cfgtok"),
            ),
            patch("requests.post") as post,
        ):
            assert StoreWhatsAppService.send_message("+970599000000", "hello") is True
        post.assert_called_once()
        assert post.call_args.args[0] == "https://cfg.example/hook"
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer cfgtok"
