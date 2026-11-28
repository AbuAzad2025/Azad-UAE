from datetime import UTC, datetime, timedelta

import requests
from flask import current_app
from flask_babel import gettext
from flask_mail import Message

from extensions import mail
from models.integration_settings import IntegrationSettings
from utils.db_safety import atomic_transaction


class IntegrationService:
    TESTABLE_SERVICES = ("email", "currency_api")

    @staticmethod
    def is_enabled(service_name: str, tenant_id: int | None = None) -> bool:
        """Single gate for every send/test path.

        A row that exists with ``enabled=False`` is refused. A service with no
        saved row yet is allowed, so a fresh install is not locked out before
        the owner saves the form; once saved, the flag is authoritative.
        """
        from utils.tenanting import without_tenant_scope

        with without_tenant_scope():
            query = IntegrationSettings.query.filter_by(service_name=service_name)
            if tenant_id is not None:
                query = query.filter_by(tenant_id=tenant_id)
            else:
                query = query.filter(IntegrationSettings.tenant_id.is_(None))
            row = query.first()
        return True if row is None else bool(row.enabled)

    # A rotated secret stays valid for a bounded overlap window so an in-flight
    # webhook signed with the old value is not rejected mid-deployment.
    WEBHOOK_OVERLAP_HOURS = 24

    @staticmethod
    def webhook_secret_candidates(service_name: str, tenant_id: int | None = None) -> list[str]:
        """Active + still-valid previous secret, newest first."""
        from utils.tenanting import without_tenant_scope

        with without_tenant_scope():
            query = IntegrationSettings.query.filter_by(service_name=service_name)
            if tenant_id is not None:
                query = query.filter_by(tenant_id=tenant_id)
            else:
                query = query.filter(IntegrationSettings.tenant_id.is_(None))
            row = query.first()
        if row is None:
            raise RuntimeError(f"No {service_name} integration configured for webhook verification")
        config = row.get_config()
        current = (config.get("webhook_secret") or config.get("ipn_secret") or config.get("api_secret") or "").strip()
        previous = (config.get("previous_webhook_secret") or config.get("previous_ipn_secret") or "").strip()
        rotated_at = config.get("webhook_secret_rotated_at")
        if previous and rotated_at:
            try:
                rotated = datetime.fromisoformat(str(rotated_at))
                if rotated.tzinfo is None:
                    rotated = rotated.replace(tzinfo=UTC)
                if datetime.now(UTC) - rotated > timedelta(hours=IntegrationService.WEBHOOK_OVERLAP_HOURS):
                    previous = ""
            except ValueError:
                previous = ""
        candidates = [secret for secret in (current, previous) if secret]
        # Fail closed: a missing secret must never be treated as a valid signer.
        if not candidates:
            raise RuntimeError(f"No active webhook secret configured for {service_name}")
        return candidates

    @staticmethod
    def rotate_webhook_secret(
        service_name: str,
        new_secret: str,
        *,
        actor_id: int | None = None,
        tenant_id: int | None = None,
    ) -> bool:
        """Rotate with overlap and an audit record; refuse an empty secret."""
        if not new_secret or not str(new_secret).strip():
            raise ValueError("webhook secret cannot be empty")
        from services.logging_core import LoggingCore

        updates = {
            "previous_webhook_secret": IntegrationService.webhook_secret_candidates(service_name, tenant_id)[0],
            "webhook_secret": str(new_secret).strip(),
            "webhook_secret_rotated_at": datetime.now(UTC).isoformat(),
        }
        IntegrationService.merge_config(service_name, updates, tenant_id)
        LoggingCore.log_audit(
            action="rotate_webhook_secret",
            table_name="integration_settings",
            record_id=None,
            changes={"service": service_name, "actor_id": actor_id, "tenant_id": tenant_id},
            severity="high",
        )
        return True

    @staticmethod
    def merge_config(service_name: str, updates: dict, tenant_id: int | None = None) -> dict:
        """Merge submitted keys into the saved config instead of replacing it.

        Partial form posts must not silently erase keys such as a saved secret
        or provider template. No commit here — the route owns the boundary.
        """
        integration = IntegrationSettings.get_service_config(service_name, tenant_id)
        merged = integration.get_config()
        merged.update({key: value for key, value in (updates or {}).items() if value not in (None, "__keep__")})
        integration.set_config(merged)
        return merged

    _CURRENCY_PROVIDER_URLS = {
        "exchangerate": "https://v6.exchangerate-api.com/v6/{api_key}/latest/{base}",
        "fixer": "https://data.fixer.io/api/latest?access_key={api_key}&base={base}",
        "currencyapi": "https://api.currencyapi.com/v3/latest?apikey={api_key}&base_currency={base}",
    }

    @staticmethod
    def get_integrations_context():
        whatsapp = IntegrationSettings.get_service_config("whatsapp")
        email = IntegrationSettings.get_service_config("email")
        redis = IntegrationSettings.get_service_config("redis")
        currency_api = IntegrationSettings.get_service_config("currency_api")
        shipping = IntegrationSettings.get_service_config("shipping")
        sms = IntegrationSettings.get_service_config("sms")

        return {
            "whatsapp": {
                "enabled": whatsapp.enabled,
                "config": whatsapp.get_config(),
                "last_tested": whatsapp.last_tested_at,
                "status": whatsapp.last_test_status or "not_configured",
            },
            "email": {
                "enabled": email.enabled,
                "config": email.get_config(),
                "last_tested": email.last_tested_at,
                "status": email.last_test_status or "not_configured",
            },
            "redis": {
                "enabled": redis.enabled,
                "config": redis.get_config(),
                "last_tested": redis.last_tested_at,
                "status": redis.last_test_status or "not_configured",
            },
            "currency_api": {
                "enabled": currency_api.enabled,
                "config": currency_api.get_config(),
                "last_tested": currency_api.last_tested_at,
                "status": currency_api.last_test_status or "not_configured",
            },
            "shipping": {
                "enabled": shipping.enabled,
                "config": shipping.get_config(),
                "last_tested": shipping.last_tested_at,
                "status": shipping.last_test_status or "not_configured",
            },
            "sms": {
                "enabled": sms.enabled,
                "config": sms.get_config(),
                "last_tested": sms.last_tested_at,
                "status": sms.last_test_status or "not_configured",
            },
        }

    @staticmethod
    def _record_test_result(integration, ok, message):
        """تسجيل نتيجة الاختبار في السجل — كتابة واحدة ذرية."""
        with atomic_transaction(f"integration_test_{integration.service_name}"):
            integration.last_tested_at = datetime.now(UTC)
            integration.last_test_status = "success" if ok else "failed"
            integration.last_test_message = message

    @staticmethod
    def test_email():
        """إرسال رسالة اختبار عبر flask_mail إلى البريد المهيأ. Returns (ok, message)."""
        integration = IntegrationSettings.get_service_config("email")
        if not IntegrationService.is_enabled("email"):
            message = gettext("خدمة البريد الإلكتروني معطلة — فعّلها أولاً من إعدادات التكاملات")
            IntegrationService._record_test_result(integration, False, message)
            return False, message
        config = integration.get_config()
        sender_email = (config.get("from_email") or config.get("smtp_user") or "").strip()
        sender_name = (config.get("from_name") or config.get("sender_name") or "").strip()
        if not sender_email:
            message = gettext("البريد الإلكتروني غير مهيأ — أدخل SMTP Username أو بريد المُرسل أولاً")
            IntegrationService._record_test_result(integration, False, message)
            return False, message
        try:
            msg = Message(
                subject=gettext("اختبار الاتصال بالبريد الإلكتروني"),
                recipients=[sender_email],
                body=gettext("هذه رسالة اختبار من لوحة المالك للتحقق من إعدادات البريد الإلكتروني (SMTP)."),
                sender=(sender_name, sender_email) if sender_name else sender_email,
            )
            mail.send(msg)
        except Exception as exc:
            current_app.logger.exception("Integration email test failed")
            IntegrationService._record_test_result(integration, False, str(exc))
            return False, gettext(f"فشل إرسال رسالة الاختبار: {exc}")
        message = gettext(f"تم إرسال رسالة اختبار إلى {sender_email} بنجاح")
        IntegrationService._record_test_result(integration, True, message)
        return True, message

    @staticmethod
    def _build_currency_test_url(config):
        """بناء رابط الاختبار من الرابط المخزن أو من قالب المزود مع المفتاح والعملة الأساسية."""
        api_url = (config.get("api_url") or "").strip()
        api_key = (config.get("api_key") or "").strip()
        base = (config.get("base_currency") or "USD").strip().upper() or "USD"
        if api_url:
            return api_url.replace("{api_key}", api_key).replace("{base}", base)
        if not api_key:
            return None
        provider = (config.get("api_provider") or "exchangerate").strip()
        template = IntegrationService._CURRENCY_PROVIDER_URLS.get(provider)
        if not template:
            return None
        return template.format(api_key=api_key, base=base)

    @staticmethod
    def test_currency_api():
        """طلب GET خفيف ضد API أسعار الصرف المهيأ. Returns (ok, message)."""
        integration = IntegrationSettings.get_service_config("currency_api")
        if not IntegrationService.is_enabled("currency_api"):
            message = "خدمة أسعار الصرف معطلة — فعّلها أولاً من إعدادات التكاملات"
            IntegrationService._record_test_result(integration, False, message)
            return False, message
        config = integration.get_config()
        url = IntegrationService._build_currency_test_url(config)
        if not url:
            message = "API أسعار الصرف غير مهيأ — أدخل API Key أو رابط API أولاً"
            IntegrationService._record_test_result(integration, False, message)
            return False, message
        try:
            # Owner-configured URLs are still untrusted input: never follow a
            # redirect to an unvalidated host (SSRF guard), as with the AI
            # knowledge import path.
            from ai_knowledge.expansion.knowledge_expansion import is_public_http_url

            if not is_public_http_url(url):
                message = "رابط API غير مسموح — يجب أن يكون http(s) عاماً"
                IntegrationService._record_test_result(integration, False, message)
                return False, message
            response = requests.get(url, timeout=8, allow_redirects=False)
            if 300 <= response.status_code < 400:
                message = "رابط API أعاد توجيهاً — يُرفض لأسباب أمنية"
                IntegrationService._record_test_result(integration, False, message)
                return False, message
        except Exception as exc:
            current_app.logger.exception("Currency API test request failed")
            IntegrationService._record_test_result(integration, False, str(exc))
            return False, gettext(f"فشل الاتصال بخدمة أسعار الصرف: {exc}")
        if response.status_code != 200:
            message = gettext(f"استجابة غير ناجحة من الخدمة (HTTP {response.status_code})")
            current_app.logger.warning("Currency API test got HTTP %s", response.status_code)
            IntegrationService._record_test_result(integration, False, message)
            return False, message
        try:
            response.json()
        except ValueError:
            message = gettext("الرد من الخدمة ليس JSON صالحاً")
            current_app.logger.warning("Currency API test returned non-JSON body")
            IntegrationService._record_test_result(integration, False, message)
            return False, message
        message = gettext("تم الاتصال بخدمة أسعار الصرف بنجاح")
        IntegrationService._record_test_result(integration, True, message)
        return True, message
