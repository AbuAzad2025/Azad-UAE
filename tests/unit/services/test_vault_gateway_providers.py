"""Vault gateway providers: PayPal Orders v2 and Stripe Checkout sessions.

HTTP is mocked at the provider boundary; expectations are computed from the
vault settings contract (credentials, mode, amounts, references).
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.payments.paypal_provider import PayPalProvider
from services.payments.stripe_provider import StripeProvider


def _resp(json_data):
    response = MagicMock(status_code=200)
    response.json.return_value = json_data
    response.raise_for_status.return_value = None
    return response


def _paypal_vault(**overrides):
    values = {"paypal_client_id": "cid", "paypal_client_secret": "csec", "paypal_mode": "sandbox"}
    values.update(overrides)
    return SimpleNamespace(**values)


class TestPayPalProvider:
    def test_create_order_uses_sandbox_and_reference(self):
        provider = PayPalProvider(_paypal_vault())
        token_resp = _resp({"access_token": "tok-1", "expires_in": 3600})
        order_resp = _resp(
            {"id": "O-1", "links": [{"rel": "approve", "href": "https://paypal.example/approve/O-1"}]}
        )
        with patch("services.payments.paypal_provider.requests.post", side_effect=[token_resp, order_resp]) as post:
            result = provider.create_order(
                Decimal("25.00"), 7, "https://example/return", "https://example/cancel"
            )
        assert result == {"id": "O-1", "approve_url": "https://paypal.example/approve/O-1"}
        token_call = post.call_args_list[0]
        assert token_call.args[0].startswith("https://api-m.sandbox.paypal.com/v1/oauth2/token")
        assert token_call.kwargs["auth"] == ("cid", "csec")
        order_call = post.call_args_list[1]
        assert order_call.args[0].endswith("/v2/checkout/orders")
        unit = order_call.kwargs["json"]["purchase_units"][0]
        assert unit["reference_id"] == "7"
        assert unit["amount"] == {"currency_code": "USD", "value": "25.00"}

    def test_capture_returns_status_and_reference(self):
        provider = PayPalProvider(_paypal_vault())
        token_resp = _resp({"access_token": "tok-1", "expires_in": 3600})
        capture_resp = _resp(
            {
                "id": "O-1",
                "status": "COMPLETED",
                "purchase_units": [
                    {"reference_id": "7", "payments": {"payments": [{"status": "COMPLETED"}]}}
                ],
            }
        )
        with patch("services.payments.paypal_provider.requests.post", side_effect=[token_resp, capture_resp]):
            result = provider.capture_order("O-1")
        assert result["status"] == "COMPLETED"
        assert result["reference_id"] == "7"
        assert result["payment_status"] == "COMPLETED"

    def test_live_mode_selects_production_host(self):
        provider = PayPalProvider(_paypal_vault(paypal_mode="live"))
        assert provider.mode == "live"
        assert provider.api_base == "https://api.paypal.com"

    def test_not_configured_without_secret(self):
        provider = PayPalProvider(_paypal_vault(paypal_client_secret=""))
        assert provider.is_configured() is False


def _stripe_vault(**overrides):
    values = {"stripe_publishable_key": "pk_test_x", "stripe_secret_key": "sk_test_x"}
    values.update(overrides)
    return SimpleNamespace(**values)


class TestStripeProvider:
    def test_create_checkout_session_form_and_metadata(self):
        provider = StripeProvider(_stripe_vault())
        session_resp = _resp({"id": "cs_1", "url": "https://checkout.stripe.com/c/pay/cs_1"})
        with patch("services.payments.stripe_provider.requests.post", return_value=session_resp) as post:
            result = provider.create_checkout_session(
                Decimal("50"), 7, "https://example/ok", "https://example/no"
            )
        assert result == {"id": "cs_1", "url": "https://checkout.stripe.com/c/pay/cs_1"}
        call = post.call_args
        assert call.args[0].endswith("/checkout/sessions")
        assert call.kwargs["headers"]["Authorization"] == "Bearer sk_test_x"
        assert call.kwargs["data"]["mode"] == "payment"
        assert call.kwargs["data"]["line_items[0][price_data][unit_amount]"] == "5000"
        assert call.kwargs["data"]["line_items[0][price_data][currency]"] == "usd"
        assert call.kwargs["data"]["metadata[donation_id]"] == "7"

    def test_retrieve_checkout_session_returns_payment_status(self):
        provider = StripeProvider(_stripe_vault())
        session_resp = _resp(
            {
                "id": "cs_1",
                "payment_status": "paid",
                "status": "complete",
                "amount_total": 5000,
                "metadata": {"donation_id": "7"},
            }
        )
        with patch("services.payments.stripe_provider.requests.get", return_value=session_resp):
            result = provider.retrieve_checkout_session("cs_1")
        assert result["payment_status"] == "paid"
        assert result["donation_id"] == "7"

    def test_configured_with_secret_only(self):
        # Hosted Checkout needs only the secret key; the publishable key is
        # an optional public identifier, not an enablement requirement.
        provider = StripeProvider(_stripe_vault(stripe_publishable_key=""))
        assert provider.is_configured() is True

    def test_not_configured_without_secret_key(self):
        provider = StripeProvider(_stripe_vault(stripe_secret_key=""))
        assert provider.is_configured() is False
