"""NOWPayments integration for crypto donations and purchases."""

import hashlib
import hmac
import json
import logging
from decimal import Decimal

import requests
from flask import current_app
from flask_babel import gettext

from extensions import db
from models import Donation
from services.payments.nowpayments_provider import NowPaymentsProvider
from utils.db_safety import atomic_transaction
from utils.nowpayments_ipn import get_nowpayments_ipn_url


class NOWPaymentsService:
    def __init__(self):
        self.provider = NowPaymentsProvider()
        self.api_key = self.provider.api_key
        self.api_url = self.provider.api_base
        self.ipn_secret = self.provider.ipn_secret

    def create_payment(
        self,
        amount,
        currency="USD",
        crypto_currency="btc",
        order_id=None,
        customer_email=None,
        description=None,
        transaction_type="donation",
        package=None,
        customer_name=None,
        customer_phone=None,
        donor_name=None,
        donor_email=None,
        donor_message=None,
        tenant_id=None,
    ):
        try:
            if amount < 1:
                return {
                    "success": False,
                    "error": gettext("الحد الأدنى للتبرع هو $1"),
                }

            data = {
                "price_amount": float(amount),
                "price_currency": currency.lower(),
                "pay_currency": crypto_currency.lower(),
                "order_description": description or gettext(f"تبرع لمشروع Azad Systems - ${amount}"),
                "ipn_callback_url": get_nowpayments_ipn_url(),
            }
            if order_id:
                data["order_id"] = order_id
            if customer_email:
                data["customer_email"] = customer_email

            headers = {
                "x-api-key": self.api_key,
                "Content-Type": "application/json",
            }

            response = requests.post(
                f"{self.api_url}/payment",
                json=data,
                headers=headers,
                timeout=30,
            )

            if response.status_code == 201:
                payment_data = response.json()

                donation = Donation(
                    tenant_id=tenant_id,
                    amount_usd=Decimal(str(amount)),
                    payment_method="crypto",
                    crypto_type=crypto_currency,
                    wallet_address=payment_data.get("pay_address"),
                    transaction_hash=payment_data.get("payment_id"),
                    status="pending",
                    gateway_name="nowpayments",
                    gateway_transaction_id=payment_data.get("payment_id"),
                    gateway_status="pending",
                    transaction_type=transaction_type,
                    package=package,
                    customer_name=(customer_name if transaction_type == "purchase" else donor_name),
                    customer_email=(customer_email if transaction_type == "purchase" else donor_email),
                    customer_phone=customer_phone,
                    donor_name=donor_name,
                    donor_email=donor_email,
                    donor_message=donor_message,
                )

                db.session.add(donation)
                with atomic_transaction("nowpayments_create_payment"):
                    db.session.flush()

                return {
                    "success": True,
                    "payment_id": payment_data.get("payment_id"),
                    "payment_address": payment_data.get("pay_address"),
                    "payment_amount": payment_data.get("pay_amount"),
                    "payment_url": payment_data.get("payment_url"),
                    "order_id": payment_data.get("order_id"),
                    "expires_at": payment_data.get("expires_at"),
                }

            current_app.logger.warning(
                "NOWPayments create_payment failed: status=%s body=%s",
                response.status_code,
                response.text[:500],
            )
            return {
                "success": False,
                "error": gettext("تعذر إنشاء دفعة NOWPayments حالياً"),
            }

        except requests.exceptions.RequestException:
            current_app.logger.exception("NOWPayments create_payment request failed")
            return {
                "success": False,
                "error": gettext("تعذر الاتصال بخدمة NOWPayments حالياً"),
            }
        except Exception:
            current_app.logger.exception("NOWPayments create_payment failed")
            return {
                "success": False,
                "error": gettext("تعذر إنشاء دفعة NOWPayments حالياً"),
            }

    def get_payment_status(self, payment_id):
        try:
            headers = {
                "x-api-key": self.api_key,
                "Content-Type": "application/json",
            }

            response = requests.get(
                f"{self.api_url}/payment/{payment_id}",
                headers=headers,
                timeout=30,
            )

            if response.status_code == 200:
                return {
                    "success": True,
                    "data": response.json(),
                }

            current_app.logger.warning(
                "NOWPayments get_payment_status failed: status=%s",
                response.status_code,
            )
            return {
                "success": False,
                "error": gettext("تعذر جلب حالة الدفعة حالياً"),
            }

        except Exception:
            current_app.logger.exception("NOWPayments get_payment_status failed")
            return {
                "success": False,
                "error": gettext("تعذر جلب حالة الدفعة حالياً"),
            }

    def get_available_currencies(self):
        try:
            response = requests.get(
                f"{self.api_url}/currencies",
                timeout=30,
            )

            if response.status_code == 200:
                return {
                    "success": True,
                    "currencies": response.json(),
                }

            current_app.logger.warning(
                "NOWPayments get_available_currencies failed: status=%s",
                response.status_code,
            )
            return {
                "success": False,
                "error": gettext("تعذر جلب العملات المتاحة حالياً"),
            }

        except Exception:
            current_app.logger.exception("NOWPayments get_available_currencies failed")
            return {
                "success": False,
                "error": gettext("تعذر جلب العملات المتاحة حالياً"),
            }

    def get_estimated_amount(self, amount, from_currency="usd", to_currency="btc"):
        try:
            params = {
                "amount": amount,
                "currency_from": from_currency,
                "currency_to": to_currency,
            }

            response = requests.get(
                f"{self.api_url}/estimate",
                params=params,
                timeout=30,
            )

            if response.status_code == 200:
                return {
                    "success": True,
                    "data": response.json(),
                }

            current_app.logger.warning(
                "NOWPayments get_estimated_amount failed: status=%s",
                response.status_code,
            )
            return {
                "success": False,
                "error": gettext("تعذر تقدير المبلغ حالياً"),
            }

        except Exception:
            current_app.logger.exception("NOWPayments get_estimated_amount failed")
            return {
                "success": False,
                "error": gettext("تعذر تقدير المبلغ حالياً"),
            }

    def verify_ipn(self, request_data, signature):
        """Verify a NOWPayments IPN signature.

        NOWPayments signs the **raw request body** with HMAC-SHA512. Pass
        ``request.data`` (bytes) from the webhook route. The legacy dict path
        (HMAC-SHA256 over re-serialized JSON) is retained only for older
        in-process callers; it is never used by an HTTP handler because
        re-serializing the payload changes the bytes that were signed.
        """
        try:
            secret = (self.ipn_secret or "").encode("utf-8")
            if not secret:
                return False

            if isinstance(request_data, (bytes, bytearray, memoryview)):
                signed_bytes = bytes(request_data)
                digest = hashlib.sha512
            else:
                # Legacy compatibility: old callers passed a parsed dict. The
                # correct network path above always passes the raw body.
                signed_bytes = json.dumps(request_data, sort_keys=True).encode("utf-8")
                digest = hashlib.sha256

            expected_signature = hmac.new(secret, signed_bytes, digest).hexdigest()
            return hmac.compare_digest(signature, expected_signature)

        except Exception:
            logging.getLogger(__name__).warning("NOWPayments signature verification failed", exc_info=True)
            return False

    @staticmethod
    def process_payment_callback(payment_data):
        try:
            payment_id = payment_data.get("payment_id")
            status = payment_data.get("payment_status")

            if not payment_id:
                return False

            donation = (
                Donation.query.filter(
                    db.or_(
                        Donation.transaction_hash == payment_id,
                        Donation.gateway_transaction_id == payment_id,
                    ),
                    Donation.status == "pending",
                )
                .order_by(Donation.id.desc())
                .first()
            )

            if not donation:
                return False

            from services.donation_gl_service import DonationGLService
            from services.webhook_service import normalize_gateway_status

            normalized_status = normalize_gateway_status(status)
            # The callback payload came from the signed gateway channel: keep
            # its own status, independent of the local record's status.
            donation.gateway_status = normalized_status
            db.session.flush()

            if normalized_status == "completed":
                # This static method is a genuine entry point: the verified
                # /auth/payment/callback route calls it without opening a
                # boundary of its own. Keep complete_donation flush-only for
                # every other caller and let this one call own the single
                # commit — no outer atomic_transaction here, so there is no
                # nested commit.
                DonationGLService.complete_donation(donation, source="nowpayments_callback", commit=True)
            else:
                if status == "failed":
                    donation.status = "failed"
                elif status == "refunded":
                    donation.status = "refunded"
                with atomic_transaction("nowpayments_process_callback"):
                    db.session.flush()

            return True

        except Exception as e:
            current_app.logger.error(gettext(f"خطأ في معالجة callback: {str(e)}"))
            return False
