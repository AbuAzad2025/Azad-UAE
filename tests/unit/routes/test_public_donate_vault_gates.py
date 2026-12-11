"""Owner-vault donation gates: daily limit and the public safe-field list."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from routes.public import _safe_vault_for_public


@pytest.fixture
def public_client(app_factory):
    from routes.public import public_bp

    app = app_factory(public_bp)
    return app.test_client()


def _vault(**overrides):
    vault = MagicMock()
    vault.donations_enabled = True
    vault.donation_page_enabled = True
    vault.min_donation_amount = 10
    vault.max_donation_amount = 10000
    vault.daily_limit = Decimal("50000")
    vault.donation_title_ar = "ادعم"
    vault.donation_title_en = "Support"
    vault.donation_intro_ar = ""
    vault.donation_intro_en = ""
    for field, value in overrides.items():
        setattr(vault, field, value)
    return vault


def _vault_patch(vault):
    return patch("models.payment_vault.PaymentVault.get_platform_vault", return_value=vault)


def test_safe_vault_exposes_wallet_and_bank_fields(public_client):
    vault = SimpleNamespace(
        donation_title_ar="t",
        donation_title_en="t",
        donation_intro_ar="",
        donation_intro_en="",
        min_donation_amount=Decimal("10"),
        max_donation_amount=Decimal("1000"),
        bitcoin_address="bc1",
        ethereum_address="0xabc",
        usdt_address="Txyz",
        bank_iban="PS54 XXXX",
        bank_account_number="123",
        paypal_business_email="pay@test.com",
        bank_name="Test Bank",
        bank_country="Palestine",
        bank_currency="ILS",
        donations_enabled=True,
        donation_page_enabled=True,
    )
    safe = _safe_vault_for_public(vault)
    assert safe["ethereum_address"] == "0xabc"
    assert safe["usdt_address"] == "Txyz"
    assert safe["bank_country"] == "Palestine"
    assert safe["bank_currency"] == "ILS"
    # Secrets must never cross to the public page.
    assert "nowpayments_api_key" not in safe
    assert "stripe_secret_key" not in safe


def test_daily_limit_rejects_over_limit(public_client):
    vault = _vault(daily_limit=Decimal("15"))
    with public_client.session_transaction() as sess:
        sess["language"] = "en"
    with (
        _vault_patch(vault),
        patch("extensions.db.session") as mock_session,
        patch("utils.error_messages.flash") as flash,
        patch("routes.public.render_template", return_value="thanks") as render,
        patch("routes.public.redirect", side_effect=lambda *a, **k: ("redirect", 302)),
    ):
        resp = public_client.post("/donate/submit", data={"amount": "50", "donor_name": "Ali"})
    assert resp.status_code == 302
    flash.assert_called_once()
    assert "Daily donation limit" in flash.call_args[0][0]
    mock_session.add.assert_not_called()
    render.assert_not_called()


def test_daily_limit_allows_under_limit(public_client):
    vault = _vault(daily_limit=Decimal("10000"))
    with public_client.session_transaction() as sess:
        sess["language"] = "en"
    with (
        _vault_patch(vault),
        patch("extensions.db.session") as mock_session,
        patch("routes.public.render_template", return_value="thanks") as render,
    ):
        resp = public_client.post(
            "/donate/submit",
            data={"amount": "50", "payment_method": "bank_transfer", "donor_name": "Ali"},
        )
    assert resp.status_code == 200
    mock_session.add.assert_called_once()
    render.assert_called_once()
