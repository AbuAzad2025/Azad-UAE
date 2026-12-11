"""PayPal Orders v2 provider for owner-vault donations.

Credentials come from the platform vault row (set on the vault settings
page); config values are only a fallback. ``paypal_mode`` on the vault
selects the sandbox or live API host, so the mode field is functional
rather than decorative.
"""

from decimal import Decimal

import requests
from flask import current_app


class PayPalProvider:
    def __init__(self, vault=None, app=None):
        self._vault = vault
        self._app = app

    def _cfg(self, key, default=None):
        app = self._app or current_app
        return app.config.get(key, default)

    def _vault_str(self, name):
        value = getattr(self._vault, name, None) if self._vault is not None else None
        return value.strip() if isinstance(value, str) else ""

    @property
    def client_id(self):
        return self._vault_str("paypal_client_id") or (self._cfg("PAYPAL_CLIENT_ID", "") or "")

    @property
    def client_secret(self):
        return self._vault_str("paypal_client_secret") or (self._cfg("PAYPAL_CLIENT_SECRET", "") or "")

    @property
    def mode(self):
        mode = self._vault_str("paypal_mode") or (self._cfg("PAYPAL_MODE", "sandbox") or "sandbox")
        return "live" if str(mode).strip().lower() == "live" else "sandbox"

    @property
    def api_base(self):
        return "https://api.paypal.com" if self.mode == "live" else "https://api-m.sandbox.paypal.com"

    @property
    def timeout(self):
        return 30

    def is_configured(self):
        return bool(self.client_id and self.client_secret)

    def _access_token(self):
        response = requests.post(
            f"{self.api_base}/v1/oauth2/token",
            data={"grant_type": "client_credentials"},
            auth=(self.client_id, self.client_secret),
            headers={"Accept": "application/json", "Accept-Language": "en_US"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        token = (response.json() or {}).get("access_token")
        if not token:
            raise ValueError("PayPal did not return an access token.")
        return token

    def _headers(self, token):
        return {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}

    def create_order(self, amount_usd, donation_id, return_url, cancel_url):
        """Create a CAPTURE order and return its id plus the approval URL."""
        token = self._access_token()
        response = requests.post(
            f"{self.api_base}/v2/checkout/orders",
            json={
                "intent": "CAPTURE",
                "purchase_units": [
                    {
                        "reference_id": str(int(donation_id)),
                        "amount": {"currency_code": "USD", "value": f"{Decimal(str(amount_usd)):.2f}"},
                    }
                ],
                "application_context": {"return_url": return_url, "cancel_url": cancel_url},
            },
            headers=self._headers(token),
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json() or {}
        approve_url = next(
            (link.get("href") for link in payload.get("links", []) if link.get("rel") == "approve"),
            None,
        )
        if not payload.get("id") or not approve_url:
            raise ValueError("PayPal order response did not include an approval URL.")
        return {"id": payload["id"], "approve_url": approve_url}

    def capture_order(self, order_id):
        """Capture an approved order; return status/reference for verification."""
        token = self._access_token()
        response = requests.post(
            f"{self.api_base}/v2/checkout/orders/{order_id}/capture",
            headers=self._headers(token),
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json() or {}
        units = payload.get("purchase_units") or []
        first = units[0] if units else {}
        payments = ((first.get("payments") or {}).get("payments") or [{}])[0]
        return {
            "id": payload.get("id") or order_id,
            "status": payload.get("status") or "",
            "reference_id": first.get("reference_id") or "",
            "payment_status": payments.get("status") or "",
        }
