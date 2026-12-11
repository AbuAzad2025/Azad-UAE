"""Stripe hosted Checkout provider for owner-vault donations.

The secret key alone creates Checkout Sessions through the REST API and
gates the option on the donation form; the publishable key remains an
optional public identifier on the vault row. Completion is verified
by retrieving the session server-side — the return URL alone is never
trusted. Credentials come from the platform vault row, config is fallback.
"""

from decimal import ROUND_HALF_UP, Decimal

import requests
from flask import current_app


class StripeProvider:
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
    def publishable_key(self):
        return self._vault_str("stripe_publishable_key") or (self._cfg("STRIPE_PUBLISHABLE_KEY", "") or "")

    @property
    def secret_key(self):
        return self._vault_str("stripe_secret_key") or (self._cfg("STRIPE_SECRET_KEY", "") or "")

    @property
    def api_base(self):
        return "https://api.stripe.com/v1"

    @property
    def timeout(self):
        return 30

    def is_configured(self):
        # Hosted Checkout is server-side only; the publishable key is not
        # required (it stays an optional public identifier on the vault row).
        return bool(self.secret_key)

    def _headers(self):
        return {"Authorization": f"Bearer {self.secret_key}"}

    def create_checkout_session(self, amount_usd, donation_id, success_url, cancel_url):
        """Create a hosted Checkout Session; return its id and redirect URL."""
        cents = int((Decimal(str(amount_usd)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if cents <= 0:
            raise ValueError("Stripe donation amount must be positive.")
        response = requests.post(
            f"{self.api_base}/checkout/sessions",
            data={
                "mode": "payment",
                "success_url": success_url,
                "cancel_url": cancel_url,
                "line_items[0][quantity]": "1",
                "line_items[0][price_data][currency]": "usd",
                "line_items[0][price_data][unit_amount]": str(cents),
                "line_items[0][price_data][product_data][name]": "Azad donation",
                "metadata[donation_id]": str(int(donation_id)),
            },
            headers=self._headers(),
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json() or {}
        if not payload.get("id") or not payload.get("url"):
            raise ValueError("Stripe session response did not include a redirect URL.")
        return {"id": payload["id"], "url": payload["url"]}

    def retrieve_checkout_session(self, session_id):
        """Fetch a session for server-side payment verification."""
        response = requests.get(
            f"{self.api_base}/checkout/sessions/{session_id}",
            headers=self._headers(),
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json() or {}
        metadata = payload.get("metadata") or {}
        return {
            "id": payload.get("id") or session_id,
            "payment_status": payload.get("payment_status") or "",
            "status": payload.get("status") or "",
            "donation_id": metadata.get("donation_id") or "",
            "amount_total": payload.get("amount_total"),
        }
