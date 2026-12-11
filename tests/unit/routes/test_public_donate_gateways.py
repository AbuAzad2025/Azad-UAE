"""Public donation gateway redirects: PayPal and Stripe hosted flows.

Provider HTTP is mocked at the provider classes; completion is pinned to
DonationGLService.complete_donation, the single completion entry point.
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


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
    vault.daily_limit = Decimal("0")
    vault.donation_title_ar = "ادعم"
    vault.donation_title_en = "Support"
    vault.donation_intro_ar = ""
    vault.donation_intro_en = ""
    for field, value in overrides.items():
        setattr(vault, field, value)
    return vault


def _vault_patch(vault):
    return patch("models.payment_vault.PaymentVault.get_platform_vault", return_value=vault)


def test_paypal_submit_redirects_to_approve_url(public_client):
    vault = _vault(paypal_client_id="cid", paypal_client_secret="csec")
    with public_client.session_transaction() as sess:
        sess["language"] = "en"
    with (
        _vault_patch(vault),
        patch("extensions.db.session") as mock_session,
        patch("services.payments.paypal_provider.PayPalProvider") as provider_cls,
        patch("routes.public.redirect", side_effect=lambda *a, **k: ("redirect", 302)) as mock_redirect,
    ):
        provider_cls.return_value.create_order.return_value = {
            "id": "O-1",
            "approve_url": "https://paypal.example/approve/O-1",
        }
        resp = public_client.post(
            "/donate/submit",
            data={"amount": "50", "payment_method": "paypal", "donor_name": "Ali"},
        )
    assert resp.status_code == 302
    provider_cls.return_value.create_order.assert_called_once()
    assert mock_redirect.call_args.args[0] == "https://paypal.example/approve/O-1"
    mock_session.add.assert_called_once()


def test_paypal_failure_marks_donation_failed(public_client):
    vault = _vault(paypal_client_id="cid", paypal_client_secret="csec")
    with public_client.session_transaction() as sess:
        sess["language"] = "en"
    with (
        _vault_patch(vault),
        patch("extensions.db.session") as mock_session,
        patch("services.payments.paypal_provider.PayPalProvider") as provider_cls,
        patch("routes.public.flash"),
        patch("routes.public.redirect", side_effect=lambda *a, **k: ("redirect", 302)),
    ):
        provider_cls.return_value.create_order.side_effect = RuntimeError("gateway down")
        resp = public_client.post(
            "/donate/submit",
            data={"amount": "50", "payment_method": "paypal", "donor_name": "Ali"},
        )
    assert resp.status_code == 302
    donation = mock_session.add.call_args.args[0]
    assert donation.status == "failed"


def test_stripe_submit_redirects_to_checkout_url(public_client):
    vault = _vault(stripe_publishable_key="pk_test_x", stripe_secret_key="sk_test_x")
    with public_client.session_transaction() as sess:
        sess["language"] = "en"
    with (
        _vault_patch(vault),
        patch("extensions.db.session") as mock_session,
        patch("services.payments.stripe_provider.StripeProvider") as provider_cls,
        patch("routes.public.redirect", side_effect=lambda *a, **k: ("redirect", 302)) as mock_redirect,
    ):
        provider_cls.return_value.create_checkout_session.return_value = {
            "id": "cs_1",
            "url": "https://checkout.stripe.com/c/pay/cs_1",
        }
        resp = public_client.post(
            "/donate/submit",
            data={"amount": "50", "payment_method": "stripe", "donor_name": "Ali"},
        )
    assert resp.status_code == 302
    provider_cls.return_value.create_checkout_session.assert_called_once()
    assert mock_redirect.call_args.args[0] == "https://checkout.stripe.com/c/pay/cs_1"
    mock_session.add.assert_called_once()


def _donation_row():
    return SimpleNamespace(
        id=7,
        tenant_id=None,
        status="pending",
        amount_usd=Decimal("50"),
        payment_method="paypal",
    )


def test_paypal_return_completed_populates_donation(public_client):
    vault = _vault(paypal_client_id="cid", paypal_client_secret="csec")
    donation = _donation_row()
    with (
        _vault_patch(vault),
        patch("extensions.db.session") as mock_session,
        patch("services.payments.paypal_provider.PayPalProvider") as provider_cls,
        patch("services.donation_gl_service.DonationGLService.complete_donation") as complete,
        patch("routes.public.render_template", return_value="thanks") as render,
    ):
        mock_session.query.return_value.filter_by.return_value.first.return_value = donation
        provider_cls.return_value.capture_order.return_value = {
            "status": "COMPLETED",
            "reference_id": "7",
            "payment_status": "COMPLETED",
        }
        resp = public_client.get("/donate/paypal/return?token=O-1&donation_id=7")
    assert resp.status_code == 200
    complete.assert_called_once()
    assert complete.call_args.kwargs["source"] == "paypal_return"
    assert complete.call_args.kwargs["commit"] is True
    assert render.call_args.args[0] == "public/donate_thanks.html"


def test_stripe_return_unpaid_does_not_complete(public_client):
    vault = _vault(stripe_publishable_key="pk_test_x", stripe_secret_key="sk_test_x")
    donation = _donation_row()
    with (
        _vault_patch(vault),
        patch("extensions.db.session") as mock_session,
        patch("services.payments.stripe_provider.StripeProvider") as provider_cls,
        patch("services.donation_gl_service.DonationGLService.complete_donation") as complete,
        patch("routes.public.flash"),
        patch("routes.public.redirect", side_effect=lambda *a, **k: ("redirect", 302)),
    ):
        mock_session.query.return_value.filter_by.return_value.first.return_value = donation
        provider_cls.return_value.retrieve_checkout_session.return_value = {
            "payment_status": "unpaid",
            "donation_id": "7",
        }
        resp = public_client.get("/donate/stripe/return?session_id=cs_1&donation_id=7")
    assert resp.status_code == 302
    complete.assert_not_called()
