"""Email settings must reach flask_mail, and blank secrets must be preserved.

Regression: the page saved SMTP values to SystemSettings + the integration
mirror, but nothing ever loaded them into app.config MAIL_* — flask_mail
kept using boot-time env values, so the page was decorative for sending.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from routes.owner import owner_bp


@contextmanager
def _noop_atomic(*args, **kwargs):
    yield


def _fake_settings():
    return SimpleNamespace(
        smtp_server="old.example.com",
        smtp_port=587,
        smtp_username="old@x.com",
        smtp_password="old-secret",
        smtp_use_tls=True,
        email_from="old@x.com",
    )


def _patches(fake):
    return (
        patch("routes.owner.settings.SystemSettings") ,
        patch("routes.owner.settings._mirror_integration_config"),
        patch("routes.owner.settings._invalidate_owner_changes"),
        patch("routes.owner.settings.atomic_transaction", _noop_atomic),
        patch("utils.db_safety.atomic_transaction", _noop_atomic),
        patch("routes.owner.settings.db", MagicMock()),
    )


class TestEmailSettingsApply:
    def test_save_preserves_blank_password_and_applies_to_flask_mail(self, app_factory, bypass_owner_auth):
        app = app_factory(owner_bp)
        fake = _fake_settings()
        patches = _patches(fake)
        sys_patch = patches[0]
        sys_patch.start().get_current.return_value = fake
        for p in patches[1:]:
            p.start()
        try:
            resp = app.test_client().post(
                "/owner/email-settings",
                data={
                    "smtp_server": "new.example.com",
                    "smtp_port": "2525",
                    "smtp_username": "new@x.com",
                    "email_from": "new@x.com",
                    "smtp_use_tls": "on",
                },
                follow_redirects=False,
            )
        finally:
            for p in patches:
                p.stop()
        assert resp.status_code in (302, 303)
        assert fake.smtp_password == "old-secret"
        assert fake.smtp_port == 2525
        assert app.config.get("MAIL_SERVER") == "new.example.com"
        assert app.config.get("MAIL_PORT") == 2525
        assert app.config.get("MAIL_USERNAME") == "new@x.com"
        assert app.config.get("MAIL_PASSWORD") == "old-secret"
        assert app.config.get("MAIL_USE_TLS") is True

    def test_invalid_port_refused_and_unchanged(self, app_factory, bypass_owner_auth):
        app = app_factory(owner_bp)
        fake = _fake_settings()
        patches = _patches(fake)
        patches[0].start().get_current.return_value = fake
        for p in patches[1:]:
            p.start()
        try:
            resp = app.test_client().post(
                "/owner/email-settings",
                data={"smtp_server": "new.example.com", "smtp_port": "99999"},
                follow_redirects=False,
            )
        finally:
            for p in patches:
                p.stop()
        assert resp.status_code in (302, 303)
        assert fake.smtp_port == 587
