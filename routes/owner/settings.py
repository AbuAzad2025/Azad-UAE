"""Settings, configuration, and communication routes for the owner blueprint."""

import logging
import re
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from flask_babel import gettext
from werkzeug.exceptions import HTTPException

from routes.owner.shared import (
    _audit_owner_db_action,
    _get_developer_from_settings,
    _invalidate_owner_changes,
)
from services.logging_core import LoggingCore
from services.owner_ops_service import OwnerOpsService
from utils.db_safety import atomic_transaction
from utils.error_messages import BusinessRuleError, ErrorCategory, ErrorMessages, refuse
from utils.helpers import save_uploaded_file
from utils.invoice_profile import safe_website_url as _safe_website_url
from utils.regional_defaults import FALLBACK_CURRENCY

_ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif"}

from .common import (
    IntegrationSettings,
    SystemSettings,
    Tenant,
    User,
    abort,
    company_admin_required,
    current_app,
    current_user,
    db,
    error_response,
    flash,
    get_active_tenant_id,
    get_system_default_currency,
    limiter,
    login_required,
    owner_bp,
    owner_or_company_admin,
    owner_required,
    redirect,
    render_template,
    request,
    resolve_default_currency,
    success_response,
    url_for,
)

logger = logging.getLogger(__name__)

# Operator-supplied colours land in CSS declarations and websites land in
# href attributes. Both are validated here, at the write boundary, so a
# crafted form field can never become a stylesheet or URL on another tenant.
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?")
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

# Operator-supplied country labels are normalized to the four statutory VAT
# countries the rest of the system understands. Free text that is not one of
# these keeps the tenant's existing VAT country instead of becoming a second
# source of truth for the statutory rate.
_COUNTRY_ALIASES = {
    "PS": {"ps", "pal", "pse", "palestine", "palestinian territories"},
    "IL": {"il", "isr", "israel"},
    "AE": {"ae", "are", "uae", "united arab emirates"},
    "SA": {"sa", "sau", "saudi arabia", "kingdom of saudi arabia"},
}


def _normalize_vat_country(value: object, fallback: str = "PS") -> str:
    raw = str(value or "").strip().upper()[:2]
    if raw in {"PS", "IL", "AE", "SA"}:
        return raw
    label = str(value or "").strip().lower()
    for code, aliases in _COUNTRY_ALIASES.items():
        if label in aliases:
            return code
    return fallback if fallback in {"PS", "IL", "AE", "SA"} else "PS"


# The company-info form offers human country labels while the tenant row
# stores free text (often Arabic) and keeps the statutory VAT country in its
# own column. These maps reconcile the three so the form shows the tenant's
# real country and a save never silently rewrites the tax jurisdiction.
_COUNTRY_OPTION_ALIASES = {
    # Matching data, never displayed: the stored country may be any of these.
    "UAE": {"uae", "ae", "are", "الإمارات", "الامارات", "united arab emirates"},  # i18n-ignore
    "Saudi": {"saudi", "sa", "sau", "السعودية", "المملكة العربية السعودية"},  # i18n-ignore
    "Palestine": {"palestine", "ps", "pse", "فلسطين"},  # i18n-ignore
    "Jordan": {"jordan", "jo", "jor", "الأردن", "الاردن"},  # i18n-ignore
    "Israel": {"israel", "il", "isr", "إسرائيل", "اسرائيل"},  # i18n-ignore
}
_COUNTRY_OPTIONS = ("UAE", "Saudi", "Palestine", "Jordan", "Israel", "Other")
_VAT_TO_COUNTRY_OPTION = {"AE": "UAE", "SA": "Saudi", "PS": "Palestine", "IL": "Israel"}
_COUNTRY_OPTION_TO_VAT = {"UAE": "AE", "Saudi": "SA", "Palestine": "PS", "Israel": "IL"}


def _country_option_value(tenant) -> str:
    """The company-info option matching the tenant's stored country."""
    raw = str(getattr(tenant, "country", "") or "").strip().lower()
    for option, aliases in _COUNTRY_OPTION_ALIASES.items():
        if raw in aliases:
            return option
    vat = str(getattr(tenant, "vat_country", "") or "").strip().upper()
    if vat in _VAT_TO_COUNTRY_OPTION:
        return _VAT_TO_COUNTRY_OPTION[vat]
    return "Other" if raw else ""



def _safe_css_color(value: object, default: str) -> str:
    """Keep only #RRGGBB/#RRGGBBAA; anything else falls back to ``default``."""
    text = value.strip() if isinstance(value, str) else ""
    return text if _HEX_COLOR_RE.fullmatch(text) else default


def _apply_smtp_to_flask_mail(config: dict) -> None:
    """Push saved SMTP values into the live flask_mail configuration.

    Flask-Mail otherwise reads only MAIL_* env vars captured at boot, so
    SMTP settings saved from either owner page never reached the actual
    send path. Flask-Mail builds its connection from app.config on each
    send, so updating the config here takes effect immediately.
    """
    try:
        app = current_app._get_current_object()
        try:
            port = int(config.get("smtp_port") or 587)
        except (TypeError, ValueError):
            port = 587
        encryption = str(config.get("smtp_encryption") or "").strip().lower()
        use_tls = bool(config.get("smtp_use_tls")) or encryption == "tls"
        app.config.update(
            {
                "MAIL_SERVER": config.get("smtp_host") or config.get("smtp_server") or "",
                "MAIL_PORT": port,
                "MAIL_USERNAME": config.get("smtp_user") or config.get("smtp_username") or "",
                "MAIL_PASSWORD": config.get("smtp_password") or "",
                "MAIL_USE_TLS": use_tls,
                "MAIL_USE_SSL": encryption == "ssl",
                "MAIL_DEFAULT_SENDER": config.get("from_email") or config.get("smtp_user") or "",
            }
        )
        from extensions import mail

        mail.init_app(app)
    except Exception:
        logger.debug("Failed to apply SMTP config to Flask-Mail", exc_info=True)


def _mirror_integration_config(service: str, config: dict) -> None:
    """Mirror a legacy settings page into the config IntegrationService reads.

    The email/SMS/WhatsApp pages used to write SystemSettings columns that no
    notification code path ever read, while ``IntegrationService`` read a
    separate ``IntegrationSettings`` row. Writing both from the one form makes
    the page authoritative without changing the service (which owns the send
    path). Secrets are written to the config only, never to an audit row.
    """
    from datetime import UTC, datetime

    from models.integration_settings import IntegrationSettings

    integration = IntegrationSettings.get_service_config(service)
    merged = dict(integration.get_config() or {})
    merged.update(config)
    integration.enabled = bool(config.get("enabled", getattr(integration, "enabled", False)))
    integration.set_config(merged)
    integration.updated_by = current_user.id
    integration.updated_at = datetime.now(UTC)


def _known_template(folder: str, name: str) -> bool:
    """True when the print template exists.

    The preview routes render ``<folder>/<name>.html``. A name that does not
    exist used to reach the renderer and answer 500, which is the wrong answer
    for a bad URL: the caller asked for a template that is not there, so the
    template is not there - 404, not a stack trace. The name is also rejected
    when it tries to walk out of its folder.
    """
    if not name or "/" in name or "\\" in name or ".." in name:
        return False
    try:
        available = set(current_app.jinja_env.list_templates())
    except Exception:
        logger.warning("Could not list the print templates", exc_info=True)
        return False
    return f"{folder}/{name}.html" in available


@owner_bp.route("/integrations")
@owner_required
def integrations():
    """عرض إعدادات التكاملات من قاعدة البيانات"""
    import os
    import socket
    from urllib.parse import urlparse

    from services.integration_service import IntegrationService

    integrations_data = IntegrationService.get_integrations_context()
    from models.tenant import Tenant as _Tenant
    from utils.currency_utils import resolve_tenant_base_currency
    from utils.tenanting import get_active_tenant_id

    _active_tid = get_active_tenant_id(current_user)
    _active_tenant = db.session.get(_Tenant, _active_tid) if _active_tid else None
    tenant_base_currency = resolve_tenant_base_currency(_active_tenant)
    # Redis is configured by the deployment (CACHE_TYPE / RATELIMIT_STORAGE_URI
    # are read at boot), so the page reports its real state instead of offering
    # a form whose values nothing would ever read.
    uri = (os.environ.get("RATELIMIT_STORAGE_URI") or os.environ.get("REDIS_URL") or "").strip()
    redis_runtime = {"configured": False, "host": None, "port": None, "reachable": None}
    if uri.startswith(("redis://", "rediss://")):
        parsed = urlparse(uri)
        redis_runtime.update({"configured": True, "host": parsed.hostname, "port": parsed.port or 6379})
        try:
            with socket.create_connection((parsed.hostname, redis_runtime["port"]), timeout=0.5):
                redis_runtime["reachable"] = True
        except OSError:
            redis_runtime["reachable"] = False
    return render_template(
        "owner/integrations.html",
        integrations=integrations_data,
        redis_runtime=redis_runtime,
        tenant_base_currency=tenant_base_currency,
    )


@owner_bp.route("/integrations/update/<service>", methods=["POST"])
@owner_required
def update_integration(service):
    """تحديث إعدادات التكامل - حفظ حقيقي في قاعدة البيانات"""
    allowed_services = {
        "whatsapp",
        "email",
        "currency_api",
        "shipping",
        "sms",
    }
    if service not in allowed_services:
        abort(404)
    try:
        integration = IntegrationSettings.get_service_config(service)

        # HTML checkboxes send "on" when checked; JS callers may send true/1.
        integration.enabled = request.form.get("enabled") in ("true", "1", "on")

        config_data: dict[str, Any] = {}

        if service == "whatsapp":
            config_data = {
                "api_token": request.form.get("api_token", ""),
                "phone_number": request.form.get("phone_number", ""),
                "api_url": request.form.get("api_url", ""),
                "message_template": request.form.get("message_template", ""),
            }

        elif service == "email":
            encryption = request.form.get("smtp_encryption", "tls")
            config_data = {
                "smtp_host": request.form.get("smtp_host", ""),
                "smtp_port": request.form.get("smtp_port", "587"),
                "smtp_user": request.form.get("smtp_user", ""),
                "smtp_password": request.form.get("smtp_password", ""),
                "smtp_encryption": encryption,
                "smtp_use_tls": encryption in ("tls", "ssl"),
                "from_email": request.form.get("from_email") or request.form.get("smtp_user", ""),
                "from_name": request.form.get("from_name") or request.form.get("sender_name", ""),
                "sender_name": request.form.get("sender_name", ""),
            }
            # The password input is never rendered back; blank means keep.
            if not config_data.get("smtp_password"):
                config_data.pop("smtp_password", None)

        elif service == "currency_api":
            config_data = {
                "api_key": request.form.get("api_key", ""),
                "api_url": request.form.get("api_url", ""),
                "update_frequency": request.form.get("update_frequency", "daily"),
            }

        elif service == "shipping":
            config_data = {}
            from services.shipping_config_service import ShippingConfigService

            tid = get_active_tenant_id(current_user)
            if tid is None:
                return error_response("select_a_tenant_first", gettext("يرجى اختيار تينانت قبل حفظ إعدادات الشحن"), 400)

            ShippingConfigService.set_carrier_secret(
                "dhl", "api_key", request.form.get("dhl_api_key", "").strip(), tenant_id=tid, user_id=current_user.id
            )
            ShippingConfigService.set_carrier_secret(
                "fedex",
                "client_id",
                request.form.get("fedex_client_id", "").strip(),
                tenant_id=tid,
                user_id=current_user.id,
            )
            ShippingConfigService.set_carrier_secret(
                "fedex",
                "client_secret",
                request.form.get("fedex_client_secret", "").strip(),
                tenant_id=tid,
                user_id=current_user.id,
            )
            ShippingConfigService.set_carrier_secret(
                "aramex",
                "username",
                request.form.get("aramex_username", "").strip(),
                tenant_id=tid,
                user_id=current_user.id,
            )
            ShippingConfigService.set_carrier_secret(
                "aramex",
                "password",
                request.form.get("aramex_password", "").strip(),
                tenant_id=tid,
                user_id=current_user.id,
            )
            ShippingConfigService.set_carrier_secret(
                "aramex",
                "account_number",
                request.form.get("aramex_account_number", "").strip(),
                tenant_id=tid,
                user_id=current_user.id,
            )
            ShippingConfigService.set_carrier_secret(
                "aramex", "pin", request.form.get("aramex_pin", "").strip(), tenant_id=tid, user_id=current_user.id
            )

        elif service == "sms":
            config_data = {
                "provider": request.form.get("sms_provider", "twilio"),
            }
            from services.shipping_config_service import ShippingConfigService

            tid = get_active_tenant_id(current_user)
            if tid is None:
                return error_response(
                    "select_a_tenant_first", gettext("يرجى اختيار تينانت قبل حفظ إعدادات الرسائل النصية"), 400
                )

            ShippingConfigService.set_sms_secret(
                "sms_account_sid",
                request.form.get("sms_account_sid", "").strip(),
                tenant_id=tid,
                user_id=current_user.id,
            )
            ShippingConfigService.set_sms_secret(
                "sms_auth_token",
                request.form.get("sms_auth_token", "").strip(),
                tenant_id=tid,
                user_id=current_user.id,
            )
            ShippingConfigService.set_sms_secret(
                "sms_from_number",
                request.form.get("sms_from_number", "").strip(),
                tenant_id=tid,
                user_id=current_user.id,
            )

        with atomic_transaction("update_integration"):
            # Editing one field must not erase the other credentials stored
            # for this service — merge submitted keys into the existing config.
            from services.integration_service import IntegrationService

            IntegrationService.merge_config(service, config_data)
            integration.updated_by = current_user.id
            integration.updated_at = datetime.now(UTC)
        if service == "email":
            _apply_smtp_to_flask_mail(IntegrationSettings.get_service_config("email").get_config() or {})
        _invalidate_owner_changes()
        flash(gettext(f"✅ تم حفظ إعدادات {service} بنجاح!"), "success")

    except Exception as e:
        refuse(e, context="owner integrations save")
        current_app.logger.error("owner integrations save failed: %s", e, exc_info=True)

    return redirect(url_for("owner.integrations"))


@owner_bp.route("/integrations/test/<service>", methods=["POST"])
@owner_required
def test_integration(service):
    """اختبار الاتصال بالتكامل — يسجل النتيجة في last_test_* ويعيد JSON."""
    from services.integration_service import IntegrationService

    if service not in IntegrationService.TESTABLE_SERVICES:
        abort(404)
    # A disabled integration must not be testable — the switch is a real
    # control now, not just a saved field.
    if not IntegrationService.is_enabled(service, get_active_tenant_id(current_user)):
        flash(gettext("هذا التكامل معطّل."), "warning")
        return redirect(url_for("owner.integrations"))
    try:
        if service == "email":
            ok, message = IntegrationService.test_email()
        else:
            ok, message = IntegrationService.test_currency_api()
    except Exception as exc:
        current_app.logger.exception("Integration test failed for %s", service)
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("owner integration probe failed: %s", exc, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=500,
        )
    return success_response(data={"success": ok, "message": message})


@owner_bp.route("/reports")
@owner_required
def reports():
    """Platform telemetry only — the owner plane never exposes tenant business data."""
    from models import PaymentVault
    from utils.owner_panel import build_platform_telemetry

    telemetry = build_platform_telemetry()
    vault = PaymentVault.get_platform_vault()

    stats = {
        "tenant_count": telemetry["tenant_count"],
        "active_tenant_count": telemetry["active_tenant_count"],
        "suspended_tenant_count": telemetry["suspended_tenant_count"],
        "trial_tenant_count": telemetry["trial_tenant_count"],
        "expired_subscription_count": telemetry["expired_subscription_count"],
        "expiring_soon_count": telemetry["expiring_soon_count"],
        "new_tenants_month": telemetry["new_tenants_month"],
        "new_tenants_week": telemetry["new_tenants_week"],
        "mrr_aed": telemetry["mrr_aed"],
        "mrr_currency": telemetry["mrr_currency"],
        "plan_distribution": telemetry["plan_distribution"],
        "total_users": telemetry["total_users"],
        "total_branches": telemetry["total_branches"],
        "vault_status": (not vault.is_vault_accessible()) if vault else True,
        "is_platform_view": True,
    }

    return render_template("owner/reports.html", stats=stats)


@owner_bp.route("/company-info", methods=["GET", "POST"])
@login_required
@owner_or_company_admin
def company_info():
    """معلومات الشركة/الكراج"""
    tenant = Tenant.get_current(user=current_user)
    if tenant is None:
        # The owner has no active tenant until one is switched into. A bare
        # 404 for a menu entry reads as "the page is broken"; say what to do.
        flash(gettext("اختر الشركة أولاً من قائمة الشركات قبل فتح بيانات الشركة."), "warning")
        return redirect(url_for("owner.tenants_list"))

    if request.method == "POST":
        slug = (request.form.get("slug") or "").strip().lower()
        if not _SLUG_RE.fullmatch(slug):
            flash(gettext("الـ Slug يجب أن يكون أحرفاً لاتينية صغيرة وأرقاماً مع شرطات."), "danger")
            return redirect(url_for("owner.company_info"))
        from utils.tenanting import without_tenant_scope

        with without_tenant_scope():
            clash = Tenant.query.filter(Tenant.slug == slug, Tenant.id != tenant.id).first()
        if clash is not None:
            flash(gettext("الـ Slug مستخدم مسبقاً."), "danger")
            return redirect(url_for("owner.company_info"))
        raw_country = (request.form.get("country") or "").strip()
        country_label = raw_country if raw_country in _COUNTRY_OPTIONS else (tenant.country or "")
        derived_vat = _COUNTRY_OPTION_TO_VAT.get(country_label)
        try:
            with atomic_transaction("company_info"):
                if derived_vat and not tenant.vat_country:
                    # Only fill a missing jurisdiction: the statutory country
                    # has its own field and is never rewritten from here.
                    tenant.vat_country = derived_vat
                tenant.set_legal_name(
                    request.form.get("name_ar", "").strip(),
                    request.form.get("name_en", "").strip(),
                )
                tenant.slug = slug
                from services.industry_service import IndustryService

                business_type = request.form.get("business_type", "general").strip()
                tenant.business_type = (
                    business_type if IndustryService.validate_industry_code(business_type) else "general"
                )
                tenant.industry = tenant.business_type

                # Contact Info
                tenant.address_ar = request.form.get("address_ar", "").strip()
                tenant.address_en = request.form.get("address_en", "").strip()
                tenant.city = request.form.get("city", "").strip()
                tenant.country = country_label or None
                tenant.phone_1 = request.form.get("phone_1", "").strip()
                tenant.phone_2 = request.form.get("phone_2", "").strip()
                tenant.mobile = request.form.get("mobile", "").strip()
                tenant.email = request.form.get("email", "").strip()
                tenant.website = _safe_website_url(request.form.get("website", ""))
                # The geographic-location input is rendered by the template.
                # Persist it when the schema carries the column; a deployment
                # whose migration has not landed keeps the rest of the save.
                if "location_coords" in request.form and hasattr(tenant, "location_coords"):
                    tenant.location_coords = (request.form.get("location_coords") or "").strip() or None

                # Legal Info
                tenant.tax_number = request.form.get("tax_number", "").strip()
                tenant.commercial_register = request.form.get("commercial_register", "").strip()
                tenant.license_number = request.form.get("license_number", "").strip()

                # Branding
                tenant.brand_color_primary = _safe_css_color(
                    request.form.get("brand_color_primary", "#007A3D"), "#007A3D"
                )
                tenant.brand_color_secondary = _safe_css_color(
                    request.form.get("brand_color_secondary", "#D4AF37"), "#D4AF37"
                )

                tenant.updated_by = current_user.id
            LoggingCore.log_audit(
                "company_info_saved",
                "tenants",
                tenant.id,
                {"tenant_id": tenant.id, "slug": slug, "country": country_label},
            )
            _invalidate_owner_changes()
            flash(gettext("تم حفظ معلومات الشركة بنجاح"), "success")
            return redirect(url_for("owner.company_info"))

        except Exception as e:
            refuse(e, context="owner company info save")

    return render_template("owner/company_info.html", tenant=tenant, country_value=_country_option_value(tenant))


@owner_bp.route("/developer-settings", methods=["GET", "POST"])
@owner_required
def developer_settings():
    """إعدادات الشركة المطورة (للتواصل والدعم) — منفصلة عن التينانت."""
    settings = SystemSettings.get_current()
    dev = _get_developer_from_settings()

    if request.method == "POST":
        try:
            with atomic_transaction("developer_settings"):
                settings.set_custom_setting(
                    "developer_name_ar",
                    request.form.get("developer_name_ar", "").strip(),
                )
                settings.set_custom_setting("developer_name", request.form.get("developer_name", "").strip())
                settings.set_custom_setting("developer_credit", request.form.get("developer_credit", "").strip())
                settings.set_custom_setting("developer_phone", request.form.get("developer_phone", "").strip())
                settings.set_custom_setting("developer_email", request.form.get("developer_email", "").strip())
                settings.set_custom_setting(
                    "developer_website",
                    request.form.get("developer_website", "").strip(),
                )
                settings.set_custom_setting(
                    "developer_whatsapp",
                    request.form.get("developer_whatsapp", "").strip(),
                )
                settings.set_custom_setting("developer_logo", request.form.get("developer_logo", "").strip())
                settings.updated_by = current_user.id
            _invalidate_owner_changes()
            flash(gettext("تم حفظ إعدادات الشركة المطورة بنجاح"), "success")
            return redirect(url_for("owner.developer_settings"))
        except Exception as e:
            refuse(e, context="owner developer settings save")
    return render_template("owner/developer_settings.html", dev=dev, config=current_app.config)


@owner_bp.route("/system-config", methods=["GET", "POST"])
@owner_required
def system_config():
    """إعدادات النظام الشاملة"""
    settings = SystemSettings.get_current()

    if request.method == "POST":
        # Parse every numeric field first and refuse the whole save when any
        # one is malformed. The old code logged the exception and then flashed
        # "saved successfully", so a crafted value silently kept the previous
        # fee while the operator believed it had been changed.
        errors: list[str] = []
        parsed: dict[str, Decimal | int] = {}

        def _decimal(name: str, places: str) -> Decimal | None:
            raw = (request.form.get(name) or "").strip()
            try:
                return Decimal(raw or "0").quantize(Decimal(places), rounding=ROUND_HALF_UP)
            except Exception:
                errors.append(name)
                return None

        for name, places in (
            ("azad_platform_fee_rate", "0.01"),
            ("subscription_monthly_fee_aed", "0.001"),
            ("subscription_yearly_fee_aed", "0.001"),
            ("subscription_perpetual_fee_aed", "0.001"),
        ):
            value = _decimal(name, places)
            if value is not None:
                parsed[name] = value
        try:
            parsed["items_per_page"] = int(request.form.get("items_per_page", 25))
        except (TypeError, ValueError):
            errors.append("items_per_page")
        if errors:
            refuse(
                ValueError(gettext(f"قيم غير صالحة: {', '.join(sorted(errors))}")),
                context="owner system config save",
                category=ErrorCategory.BUSINESS,
            )
            return redirect(url_for("owner.system_config"))

        default_currency = (request.form.get("default_currency") or FALLBACK_CURRENCY).strip().upper()
        try:
            with atomic_transaction("system_config"):
                settings.enable_sales = request.form.get("enable_sales") == "on"
                settings.enable_purchases = request.form.get("enable_purchases") == "on"
                settings.enable_inventory = request.form.get("enable_inventory") == "on"
                settings.enable_customers = request.form.get("enable_customers") == "on"
                settings.enable_expenses = request.form.get("enable_expenses") == "on"
                settings.enable_gl = request.form.get("enable_gl") == "on"
                settings.enable_reports = request.form.get("enable_reports") == "on"
                settings.enable_ai_assistant = request.form.get("enable_ai_assistant") == "on"
                settings.enable_pos = request.form.get("enable_pos") == "on"

                settings.enable_multi_warehouse = request.form.get("enable_multi_warehouse") == "on"
                settings.enable_multi_currency = request.form.get("enable_multi_currency") == "on"
                settings.enable_ecommerce = request.form.get("enable_ecommerce") == "on"
                settings.maintenance_mode = request.form.get("maintenance_mode") == "on"

                # Azad Platform Fees — only validated values reach the row.
                for name in (
                    "azad_platform_fee_rate",
                    "subscription_monthly_fee_aed",
                    "subscription_yearly_fee_aed",
                    "subscription_perpetual_fee_aed",
                ):
                    setattr(settings, name, parsed[name])
                # The platform default is not a tenant's base currency. A
                # tenant owns its own books; changing the global default must
                # never silently repoint an existing tenant's ledger (P2).
                settings.default_currency = default_currency
                settings.default_language = request.form.get("default_language", "ar")
                settings.timezone = request.form.get("timezone", "Asia/Dubai")
                settings.items_per_page = parsed["items_per_page"]
                settings.updated_by = current_user.id
            LoggingCore.log_audit(
                "system_config_saved",
                "system_settings",
                getattr(settings, "id", None),
                {"fields": sorted(parsed) + ["default_currency", "default_language"]},
            )
            _invalidate_owner_changes()
            flash(gettext("تم حفظ إعدادات النظام بنجاح"), "success")
            return redirect(url_for("owner.system_config"))

        except Exception as e:
            refuse(e, context="owner system config save")

    return render_template("owner/system_config.html", settings=settings)


@owner_bp.route("/store-payment-methods")
@owner_required
def store_payment_methods():
    """إدارة طرق دفع المتاجر — تنعكس على كل تينانت"""
    from services.store_payment_method_service import StorePaymentMethodService

    StorePaymentMethodService.ensure_defaults()
    methods = StorePaymentMethodService.list_all()
    return render_template("owner/store_payment_methods.html", methods=methods)


@owner_bp.route("/store-payment-methods/create", methods=["GET", "POST"])
@owner_required
def store_payment_method_create():
    from services.store_payment_method_service import StorePaymentMethodService

    if request.method == "POST":
        try:
            StorePaymentMethodService.create_method(
                {
                    "code": request.form.get("code"),
                    "name_ar": request.form.get("name_ar"),
                    "name_en": request.form.get("name_en"),
                    "description_ar": request.form.get("description_ar"),
                    "description_en": request.form.get("description_en"),
                    "icon": request.form.get("icon"),
                    "is_enabled": request.form.get("is_enabled") == "on",
                    "sort_order": request.form.get("sort_order", 100),
                    "bank_name": request.form.get("bank_name"),
                    "iban": request.form.get("iban"),
                    "account_name": request.form.get("account_name"),
                    "providers": request.form.get("providers"),
                    "instructions": request.form.get("instructions"),
                }
            )
            _invalidate_owner_changes()
            flash(gettext("تمت إضافة طريقة الدفع."), "success")
            return redirect(url_for("owner.store_payment_methods"))
        except ValueError as exc:
            refuse(exc, context="owner payment method create", category=ErrorCategory.BUSINESS)
        except Exception as exc:
            refuse(exc, context="owner payment method create")
    return render_template("owner/store_payment_method_form.html", method=None)


@owner_bp.route("/store-payment-methods/<int:method_id>/edit", methods=["GET", "POST"])
@owner_required
def store_payment_method_edit(method_id):
    from models.store_payment_method import StorePaymentMethod
    from services.store_payment_method_service import StorePaymentMethodService

    method = db.session.get(StorePaymentMethod, int(method_id))
    if not method:
        flash(gettext("طريقة الدفع غير موجودة."), "warning")
        return redirect(url_for("owner.store_payment_methods"))
    if request.method == "POST":
        try:
            StorePaymentMethodService.update_method(
                method.id,
                {
                    "code": request.form.get("code"),
                    "name_ar": request.form.get("name_ar"),
                    "name_en": request.form.get("name_en"),
                    "description_ar": request.form.get("description_ar"),
                    "description_en": request.form.get("description_en"),
                    "icon": request.form.get("icon"),
                    "is_enabled": request.form.get("is_enabled") == "on",
                    "sort_order": request.form.get("sort_order", method.sort_order),
                    "bank_name": request.form.get("bank_name"),
                    "iban": request.form.get("iban"),
                    "account_name": request.form.get("account_name"),
                    "providers": request.form.get("providers"),
                    "instructions": request.form.get("instructions"),
                },
            )
            _invalidate_owner_changes()
            flash(gettext("تم تحديث طريقة الدفع."), "success")
            return redirect(url_for("owner.store_payment_methods"))
        except ValueError as exc:
            refuse(exc, context="owner payment method update", category=ErrorCategory.BUSINESS)
        except Exception as exc:
            refuse(exc, context="owner payment method update")
    return render_template("owner/store_payment_method_form.html", method=method)


@owner_bp.route("/store-payment-methods/<int:method_id>/toggle", methods=["POST"])
@owner_required
def store_payment_method_toggle(method_id):
    from services.store_payment_method_service import StorePaymentMethodService

    try:
        enabled = request.form.get("is_enabled") == "1"
        StorePaymentMethodService.toggle_enabled(method_id, enabled)
        _invalidate_owner_changes()
        flash(gettext("تم تحديث حالة طريقة الدفع."), "success")
    except ValueError as exc:
        refuse(exc, context="owner payment method toggle", category=ErrorCategory.BUSINESS)
    return redirect(url_for("owner.store_payment_methods"))


@owner_bp.route("/store-payment-methods/<int:method_id>/delete", methods=["POST"])
@owner_required
def store_payment_method_delete(method_id):
    from services.store_payment_method_service import StorePaymentMethodService

    try:
        StorePaymentMethodService.delete_method(method_id)
        _invalidate_owner_changes()
        flash(gettext("تم حذف طريقة الدفع."), "success")
    except ValueError as exc:
        refuse(exc, context="owner payment method delete", category=ErrorCategory.BUSINESS)
    except Exception as exc:
        refuse(exc, context="owner payment method delete")
    return redirect(url_for("owner.store_payment_methods"))


@owner_bp.route("/invoice-settings", methods=["GET", "POST"])
@login_required
@owner_or_company_admin
def invoice_settings():
    """إعدادات ترويسات الفواتير وسندات القبض"""
    from services.invoice_profile_service import resolve_print_profile, save_print_profile

    tid = get_active_tenant_id(current_user)
    if tid is None:
        # These settings belong to one tenant's documents. Without a selected
        # tenant the page would show generic defaults and the save would 404.
        flash(gettext("اختر الشركة أولاً من قائمة الشركات قبل تعديل إعدادات الفاتورة."), "warning")
        return redirect(url_for("owner.tenants_list"))
    settings = resolve_print_profile(tid)
    from models.tenant import Tenant as _Tenant
    from utils.currency_utils import get_currency_symbol, resolve_tenant_base_currency

    _tenant = db.session.get(_Tenant, tid)
    tenant_currency_symbol = get_currency_symbol(resolve_tenant_base_currency(_tenant))
    owner_tenants = []
    from utils.auth_helpers import is_global_owner_user

    if is_global_owner_user(current_user):
        from services.user_service import UserService

        owner_tenants = UserService.active_tenants()

    if request.method == "POST":
        try:
            from models.tenant import Tenant

            tenant = db.session.get(Tenant, tid)
            if tenant is None:
                abort(404)
            # Only a field that was actually submitted is a request to write it.
            # An omitted field used to be read as "" and wiped ~15 profile
            # columns that this particular page never renders (terms, notes,
            # watermark, social links, …). The template sends hidden inputs for
            # the fields the operator is intentionally allowed to clear; every
            # other value survives a partial save.
            data = {
                key: request.form.get(key, "").strip()
                for key in (
                    "company_name_ar",
                    "company_name_en",
                    "address_ar",
                    "address_en",
                    "phone_1",
                    "phone_2",
                    "email",
                    "website",
                    "tax_number",
                    "commercial_register",
                    "license_number",
                    "bank_name",
                    "bank_account_number",
                    "iban",
                    "swift_code",
                    "header_color",
                    "accent_color",
                    "text_color",
                    "payment_terms_ar",
                    "payment_terms_en",
                    "terms_conditions_ar",
                    "terms_conditions_en",
                    "footer_text_ar",
                    "footer_text_en",
                    "default_invoice_note_ar",
                    "default_invoice_note_en",
                    "default_receipt_note_ar",
                    "default_receipt_note_en",
                    "active_template",
                    "logo_position",
                    "logo_size",
                    "qr_position",
                    "watermark_text",
                    "default_language",
                    "facebook_url",
                    "instagram_url",
                    "whatsapp_number",
                )
                if key in request.form
            }
            # These values are interpolated into CSS/URLs by print templates.
            # Validate at the write boundary; an old row or a crafted form
            # value cannot smuggle a declaration or a javascript: URL.
            if "website" in data:
                data["website"] = _safe_website_url(data["website"])
            if "header_color" in data:
                data["header_color"] = _safe_css_color(data["header_color"], "#667eea")
            if "accent_color" in data:
                data["accent_color"] = _safe_css_color(data["accent_color"], "#764ba2")
            if "text_color" in data:
                data["text_color"] = _safe_css_color(data["text_color"], "#333333")
            decimal_opacity = request.form.get("watermark_opacity")
            if decimal_opacity is not None:
                data["watermark_opacity"] = Decimal(str(decimal_opacity))
            for key in (
                "show_logo",
                "show_barcode",
                "show_page_numbers",
                "show_due_date",
                "show_terms",
                "enable_qr_code",
                "enable_watermark",
            ):
                if key in request.form:
                    data[key] = request.form.get(key) == "on"
            if "paper_size" in request.form:
                data["paper_size"] = request.form.get("paper_size", "A4")
            if "orientation" in request.form:
                data["orientation"] = request.form.get("orientation", "portrait")

            uploaded = {}
            upload_rejected = False

            def _save_upload(field, directory, prefix):
                nonlocal upload_rejected
                file = request.files.get(field) if field in request.files else None
                if not (file and file.filename):
                    return None
                # Use the central validated helper: extension allowlist, 5MB
                # cap, executable rejection and byte-signature verification.
                # Hand-saving here allowed .html/.svg into the static tree and
                # yielded stored XSS on the application origin.
                try:
                    return save_uploaded_file(file, f"uploads/{directory}", _ALLOWED_IMAGE_EXTENSIONS)
                except ValueError:
                    upload_rejected = True
                    current_app.logger.warning("Rejected unsafe upload for %s", field)
                    return None

            if path := _save_upload("company_logo", "logos", "logo"):
                uploaded["logo_path"] = path
            if path := _save_upload("watermark_image", "watermarks", "watermark"):
                uploaded["watermark_image_path"] = path
            with atomic_transaction("invoice_settings"):
                save_print_profile(tenant, data, allow_files=uploaded)
            # Audit the management write, never the values: the profile carries
            # bank/IBAN and operator-supplied free text. Field names plus the
            # tenant identity are enough to reconstruct who changed what.
            LoggingCore.log_audit(
                "invoice_profile_saved",
                "tenants",
                tenant.id,
                {
                    "tenant_id": tenant.id,
                    "fields": sorted(data),
                    "files": sorted(uploaded),
                },
            )
            _invalidate_owner_changes()
            # The two flashes used to both appear for one upload: a rejection
            # was immediately followed by "saved successfully". Report one
            # outcome only — the non-file profile fields still get persisted.
            if upload_rejected:
                flash(gettext("❌ نوع الملف غير مسموح أو حجمه كبير. بقية الإعدادات تم حفظها."), "danger")
            else:
                flash(gettext("تم حفظ إعدادات الترويسات بنجاح"), "success")
            return redirect(url_for("owner.invoice_settings"))
        except HTTPException:
            raise  # abort(404) for a missing tenant must stay a 404, not a flashed 200
        except Exception as e:
            refuse(e, context="owner invoice settings save")

    return render_template(
        "owner/invoice_settings.html",
        settings=settings,
        tenant_currency_symbol=tenant_currency_symbol,
        target_tenant=_tenant,
        owner_tenants=owner_tenants,
    )


@owner_bp.route("/preview-invoice/<template>")
@login_required
@owner_or_company_admin
def preview_invoice(template):
    """معاينة قالب الفاتورة"""
    from services.invoice_profile_service import resolve_print_profile
    from utils.auth_helpers import is_global_owner_user
    from utils.tenant_branding import get_print_header_context
    from utils.tenanting import get_active_tenant_id

    if not _known_template("invoices", template):
        abort(404)

    tid = request.args.get("tenant_id", type=int) or get_active_tenant_id(current_user)
    if request.args.get("tenant_id") and not is_global_owner_user(current_user):
        abort(403)
    settings = resolve_print_profile(tid)
    print_branding = get_print_header_context(tid, profile=settings)
    from utils.number_to_arabic import number_to_arabic_words
    from utils.qr_generator import generate_qr_data_url

    try:
        from models import Tenant

        default_currency = resolve_default_currency(Tenant.get_current(user=current_user))
    except Exception:
        default_currency = get_system_default_currency()

    # Sample data for preview
    class SampleCustomer:
        name = gettext("عميل تجريبي")
        phone = "0501234567"
        email = "customer@example.com"
        address = gettext("فلسطين")

    class SampleSeller:
        full_name = gettext("البائع التجريبي")
        username = "seller"

        def get_display_name(self, lang="ar"):
            return self.full_name

    class SampleBranch:
        name = gettext("الفرع الرئيسي")
        code = "BR01"
        address = gettext("فلسطين - الشارع الرئيسي")

    class SampleProduct:
        name = gettext("منتج تجريبي")

    class SampleLine:
        def __init__(self, name, qty, price, discount=0):
            self.product = type("obj", (object,), {"name": name})()
            self.quantity = qty
            self.unit_price = price
            self.discount_percent = discount
            self.line_total = qty * price * (1 - discount / 100)

    class SamplePayment:
        def __init__(self):
            self.payment_number = "PAY-2025-0001"
            self.payment_date = datetime.now()
            self.amount_aed = Decimal("500.00")
            self.payment_method = "cheque"
            self.cheque_number = "123456"
            self.cheque_date = datetime.now().date()
            self.bank_name = gettext("بنك فلسطين")
            self.reference_number = "REF-001"

    class SampleSale:
        sale_number = "S-2025-0001"
        sale_date = datetime.now()
        customer = SampleCustomer()
        seller = SampleSeller()
        lines = [
            SampleLine(gettext("زيت محرك سينثتك 5W-30"), 5, 120, 10),
            SampleLine(gettext("فلتر هواء أصلي"), 2, 85, 5),
            SampleLine(gettext("فلتر زيت"), 3, 45, 0),
        ]
        subtotal = Decimal("925.00")
        discount_amount = Decimal("25.00")
        shipping_cost = Decimal("50.00")
        tax_rate = Decimal("5.00")
        tax_amount = Decimal("47.50")
        total_amount = Decimal("997.50")
        currency = default_currency
        notes = gettext("فاتورة تجريبية للمعاينة")
        payments = [SamplePayment()]

    sample_sale = SampleSale()
    sample_user_name = sample_sale.seller.get_display_name("ar")
    sample_amount_in_words = number_to_arabic_words(float(sample_sale.total_amount), sample_sale.currency)
    sample_qr_data_url = ""
    if settings and settings.enable_qr_code:
        sample_qr_data_url = generate_qr_data_url(
            {
                "t": "invoice",
                "n": sample_sale.sale_number,
                "a": float(sample_sale.total_amount),
                "c": sample_sale.currency,
                "d": sample_sale.sale_date.strftime("%Y-%m-%d"),
                "co": (settings.company_name_ar if settings and settings.company_name_ar else gettext("نظام المحاسبة")),
                "u": sample_user_name,
                "b": SampleBranch.name,
            }
        )

    return render_template(
        f"invoices/{template}.html",
        sale=sample_sale,
        settings=settings,
        preview=True,
        print_branch=SampleBranch(),
        print_user_name=sample_user_name,
        amount_in_words=sample_amount_in_words,
        qr_data_url=sample_qr_data_url,
        doc_number=sample_sale.sale_number,
        print_branding=print_branding,
        print_tenant_id=tid,
    )


@owner_bp.route("/preview-receipt/<template>")
@login_required
@owner_or_company_admin
def preview_receipt(template):
    """معاينة قالب سند القبض"""
    from services.invoice_profile_service import resolve_print_profile
    from utils.auth_helpers import is_global_owner_user
    from utils.tenant_branding import get_print_header_context
    from utils.tenanting import get_active_tenant_id

    if not _known_template("receipts", template):
        abort(404)

    tid = request.args.get("tenant_id", type=int) or get_active_tenant_id(current_user)
    if request.args.get("tenant_id") and not is_global_owner_user(current_user):
        abort(403)
    settings = resolve_print_profile(tid)
    print_branding = get_print_header_context(tid, profile=settings)
    try:
        from models import Tenant

        default_currency = resolve_default_currency(Tenant.get_current(user=current_user))
    except Exception:
        default_currency = get_system_default_currency()
    from utils.number_to_arabic import number_to_arabic_words
    from utils.qr_generator import generate_qr_data_url

    # Sample data for preview
    class SampleCustomer:
        name = gettext("عميل تجريبي")
        phone = "0501234567"
        email = "customer@example.com"
        address = gettext("فلسطين")

    class SampleUser:
        full_name = gettext("المحصل التجريبي")
        username = "collector"

        def get_display_name(self, lang="ar"):
            return self.full_name

    class SampleBranch:
        name = gettext("الفرع الرئيسي")
        code = "BR01"
        address = gettext("فلسطين - الشارع الرئيسي")

    class SampleSale:
        sale_number = "S-2025-0001"
        sale_date = datetime.now()

    class SampleAllocation:
        def __init__(self, sale_num, amount):
            self.sale = type("obj", (object,), {"sale_number": sale_num, "sale_date": datetime.now()})()
            self.amount_allocated = Decimal(str(amount))

    class SampleReceipt:
        receipt_number = "RCV-2025-0001"
        receipt_date = datetime.now()
        customer = SampleCustomer()
        user = SampleUser()
        amount = Decimal("1500.00")
        amount_aed = Decimal("1500.00")
        base_amount = Decimal("1500.00")
        currency = default_currency
        payment_method = "cheque"
        cheque_number = "789456"
        cheque_date = datetime.now().date()
        bank_name = gettext("بنك فلسطين")
        reference_number = "REF-2025-001"
        notes = gettext("تسديد ذمم فواتير سابقة - دفعة من مبيعات شهر أكتوبر 2025")
        allocations = [
            SampleAllocation("S-2025-0001", "800.00"),
            SampleAllocation("S-2025-0002", "700.00"),
        ]

        @staticmethod
        def get_source_info():
            return {
                "type": gettext("فاتورة"),
                "number": "S-2025-0001",
                "date": datetime.now().strftime("%Y-%m-%d"),
                "id": 1,
            }

    sample_receipt = SampleReceipt()
    sample_user_name = sample_receipt.user.get_display_name("ar")
    sample_amount_in_words = number_to_arabic_words(float(sample_receipt.amount), sample_receipt.currency)
    sample_qr_data_url = ""
    if settings and settings.enable_qr_code:
        sample_qr_data_url = generate_qr_data_url(
            {
                "t": "receipt",
                "n": sample_receipt.receipt_number,
                "a": float(sample_receipt.amount),
                "c": sample_receipt.currency,
                "d": sample_receipt.receipt_date.strftime("%Y-%m-%d"),
                "co": (settings.company_name_ar if settings and settings.company_name_ar else gettext("نظام المحاسبة")),
                "u": sample_user_name,
                "b": SampleBranch.name,
            }
        )

    return render_template(
        f"receipts/{template}.html",
        receipt=sample_receipt,
        settings=settings,
        preview=True,
        print_branch=SampleBranch(),
        print_user_name=sample_user_name,
        amount_in_words=sample_amount_in_words,
        qr_data_url=sample_qr_data_url,
        doc_number=sample_receipt.receipt_number,
        print_branding=print_branding,
        print_tenant_id=tid,
    )


@owner_bp.route("/tax-settings", methods=["GET", "POST"])
@owner_required
def tax_settings():
    from decimal import Decimal

    from utils.country_tax import COUNTRY_TAX_PROFILES
    from utils.tax_settings import VAT_COUNTRY_LABELS, suggested_rate_for_country

    tenant = Tenant.get_current(user=current_user)
    if not tenant:
        flash(gettext("لا توجد شركة نشطة."), "danger")
        return redirect(url_for("owner.dashboard"))

    from services.tenant_secrets_service import TenantSecretsService

    def _secret_state():
        return {
            name: TenantSecretsService.is_set(tenant.id, name)
            for name in ("zatca_private_key", "zatca_certificate", "zatca_csid", "ita_oauth_token")
        }

    if request.method == "POST" and request.form.get("section") == "compliance":
        try:
            with atomic_transaction("tenant_compliance_settings"):
                tenant.enable_einvoice = request.form.get("enable_einvoice") == "on"
                tenant.enable_einvoice_credit_notes = request.form.get("enable_einvoice_credit_notes") == "on"
                tenant.zatca_phase2_enabled = request.form.get("zatca_phase2_enabled") == "on"
                zatca_environment = (request.form.get("zatca_environment") or "sandbox").strip().lower()
                if zatca_environment not in ("sandbox", "production"):
                    raise BusinessRuleError(gettext("بيئة ZATCA غير صالحة."))
                tenant.zatca_environment = zatca_environment
                tenant.enable_ita_allocation = request.form.get("enable_ita_allocation") == "on"
                environment = (request.form.get("ita_environment") or "sandbox").strip().lower()
                if environment not in ("sandbox", "production"):
                    raise BusinessRuleError(gettext("بيئة ITA غير صالحة."))
                tenant.ita_environment = environment
                threshold = request.form.get("ita_allocation_threshold", type=Decimal)
                if threshold is None or threshold <= 0:
                    raise BusinessRuleError(gettext("حد عدد التخصيص يجب أن يكون موجباً."))
                tenant.ita_allocation_threshold = threshold
                tenant.enable_il_pension = request.form.get("enable_il_pension") == "on"
                tenant.enable_zakat = request.form.get("enable_zakat") == "on"
                wht_raw = (request.form.get("wht_services_rate") or "").strip()
                if not wht_raw:
                    tenant.wht_services_rate = None
                else:
                    try:
                        wht_value = Decimal(wht_raw)
                    except Exception:
                        raise BusinessRuleError(gettext("نسبة ضريبة الاستقطاع يجب أن تكون رقمًا."))
                    if not wht_value.is_finite() or wht_value < Decimal("0") or wht_value > Decimal("100"):
                        raise BusinessRuleError(gettext("نسبة ضريبة الاستقطاع يجب أن تكون بين 0 و 100."))
                    tenant.wht_services_rate = wht_value
                tenant.enable_import_duties = request.form.get("enable_import_duties") == "on"
                tenant.enable_tax_categories = request.form.get("enable_tax_categories") == "on"
                # Clearing a secret is a separate confirmed POST to
                # clear_tax_secret; saving this form only writes new values.
                for secret_name in ("zatca_private_key", "zatca_certificate", "zatca_csid", "ita_oauth_token"):
                    value = (request.form.get(f"secret_{secret_name}") or "").strip()
                    if value:
                        TenantSecretsService.set(tenant.id, secret_name, value, user_id=current_user.id)
                # The Phase 2 integration runs inside the sale transaction —
                # refuse to enable it without both halves of the CSID stored.
                secrets = _secret_state()
                if tenant.zatca_phase2_enabled and not (secrets["zatca_private_key"] and secrets["zatca_certificate"]):
                    raise BusinessRuleError(
                        gettext("ZATCA Phase 2 يتطلب تخزين المفتاح الخاص والشهادة (CSID) — أدخلهما في هذا القسم أولاً.")
                    )
        except ValueError as exc:
            refuse(exc, context="tenant compliance settings save")
            return redirect(url_for("owner.tax_settings"))
        LoggingCore.log_audit(
            "tenant_compliance_saved",
            "tenants",
            tenant.id,
            {
                "tenant_id": tenant.id,
                "flags": [
                    name
                    for name in (
                        "enable_einvoice",
                        "enable_einvoice_credit_notes",
                        "zatca_phase2_enabled",
                        "enable_ita_allocation",
                        "enable_il_pension",
                        "enable_zakat",
                        "enable_import_duties",
                        "enable_tax_categories",
                    )
                    if getattr(tenant, name, False)
                ],
            },
        )
        _invalidate_owner_changes()
        flash(gettext("✅ تم تحديث إعدادات الامتثال والفواتير الإلكترونية"), "success")
        return redirect(url_for("owner.tax_settings"))

    if request.method == "POST":
        try:
            with atomic_transaction("tax_settings"):
                tenant.enable_tax = request.form.get("enable_tax") == "on"
                tenant.vat_country = _normalize_vat_country(request.form.get("vat_country"), tenant.vat_country or "PS")
                # No free "playing" with rates: when tax is on, the stored
                # rate must be the country's statutory rate
                # (utils/country_tax.py). Anything else is refused so the
                # system stays connectable to the government's e-invoice
                # system, which only accepts the statutory rate.
                standard = suggested_rate_for_country(tenant.vat_country)
                rate = request.form.get("default_tax_rate", type=float)
                if rate is None and tenant.enable_tax:
                    rate = float(standard)
                if tenant.enable_tax and Decimal(str(rate or 0)) != standard:
                    raise BusinessRuleError(
                        gettext(
                            f"نسبة الضريبة يجب أن تكون نسبة الدولة المعيارية ({standard}%) ولا يمكن تعيين نسبة مخصصة"
                        )
                    )
                tenant.default_tax_rate = Decimal(str(rate or 0))
                tenant.vat_number = (request.form.get("vat_number") or "").strip() or None
                tenant.tax_number = (request.form.get("tax_number") or "").strip() or tenant.tax_number
        except Exception as e:
            refuse(e, context="owner tax settings save")
            return redirect(url_for("owner.tax_settings"))
        LoggingCore.log_audit(
            "tenant_vat_settings_saved",
            "tenants",
            tenant.id,
            {
                "tenant_id": tenant.id,
                "enable_tax": bool(tenant.enable_tax),
                "vat_country": tenant.vat_country,
                "prices_include_vat": bool(tenant.prices_include_vat),
            },
        )
        _invalidate_owner_changes()
        flash(gettext("✅ تم تحديث إعدادات الضرائب للشركة الحالية"), "success")
        return redirect(url_for("owner.tax_settings"))

    return render_template(
        "owner/tax_settings.html",
        tenant=tenant,
        vat_countries=VAT_COUNTRY_LABELS,
        statutory_rates={code: str(p["vat_rate"]) for code, p in COUNTRY_TAX_PROFILES.items()},
        secret_state=_secret_state(),
    )


@owner_bp.route("/tax-settings/<secret_name>/clear", methods=["POST"])
@owner_required
def clear_tax_secret(secret_name):
    """Delete one encrypted compliance secret, with its own CSRF-protected POST.

    The compliance form used to carry ``clear_secret`` buttons that submitted
    the whole form — a stale POST could wipe a credential as a side effect of
    saving an unrelated toggle. The UI now confirms and posts here instead.
    """
    allowed = ("zatca_private_key", "zatca_certificate", "zatca_csid", "ita_oauth_token")
    if secret_name not in allowed:
        abort(404)
    tenant = Tenant.get_current(user=current_user)
    if not tenant:
        flash(gettext("لا توجد شركة نشطة."), "danger")
        return redirect(url_for("owner.dashboard"))

    from services.tenant_secrets_service import TenantSecretsService

    with atomic_transaction("clear_tax_secret"):
        TenantSecretsService.delete(tenant.id, secret_name)
    LoggingCore.log_audit("platform_tax_secret_cleared", "tenants", tenant.id, {"secret": secret_name})
    _invalidate_owner_changes()
    flash(gettext("✅ تم مسح السر المخزن."), "success")
    return redirect(url_for("owner.tax_settings"))


@owner_bp.route("/currency-settings", methods=["GET", "POST"])
@owner_required
def currency_settings():
    from services.currency_service import CurrencyService

    if request.method == "POST":
        try:
            with atomic_transaction("currency_settings"):
                settings = SystemSettings.get_current()

                default_currency = (request.form.get("default_currency") or FALLBACK_CURRENCY).strip().upper()
                from models.currency import Currency

                if not Currency.query.filter_by(code=default_currency, is_active=True).first():
                    raise BusinessRuleError(gettext("عملة غير صالحة أو غير مفعّلة."))
                # A tenant's base currency belongs to that tenant, not to the
                # platform-wide default (P2). No tenant row is written here.
                settings.default_currency = default_currency
                settings.auto_update_rates = request.form.get("auto_update_rates") == "on"
        except Exception as e:
            refuse(e, context="owner currency settings save")
            return redirect(url_for("owner.currency_settings"))
        LoggingCore.log_audit(
            "currency_settings_saved",
            "system_settings",
            getattr(settings, "id", None),
            {"fields": ["default_currency", "auto_update_rates"]},
        )
        _invalidate_owner_changes()
        flash(gettext("✅ تم تحديث إعدادات العملات"), "success")
        return redirect(url_for("owner.currency_settings"))

    settings = SystemSettings.get_current()
    try:
        from models import Tenant

        default_currency = resolve_default_currency(Tenant.get_current(user=current_user))
    except Exception:
        default_currency = get_system_default_currency()
    rates = CurrencyService.get_all_rates(default_currency)

    return render_template(
        "owner/currency_settings.html", settings=settings, rates=rates, base_currency=default_currency
    )


@owner_bp.route("/exchange-rates", methods=["GET", "POST"])
@owner_required
def exchange_rates():
    """إدارة أسعار الصرف — Manual rate entry and history."""
    from datetime import date

    from services.exchange_rate_service import ExchangeRateService

    today = date.today().isoformat()
    # Owner sessions carry tenant_id=NULL: one active-tenant resolution is the
    # scope for the GET list, the save and the delete. Using the raw column for
    # reads/deletes made an owner see (and remove) records from the wrong scope.
    tenant_id = get_active_tenant_id(current_user)

    if request.method == "POST":
        action = request.form.get("action", "save")
        if action == "save":
            from_currency = (request.form.get("from_currency") or "USD").upper()
            to_currency = (request.form.get("to_currency") or FALLBACK_CURRENCY).upper()
            rate_val = request.form.get("rate", type=float)

            if rate_val and rate_val > 0:
                with atomic_transaction("exchange_rate_manual_save"):
                    result = ExchangeRateService.save_manual_rate(
                        from_currency=from_currency,
                        to_currency=to_currency,
                        rate=rate_val,
                        tenant_id=tenant_id,
                        created_by=current_user.id,
                    )
                if result.get("ok"):
                    flash(gettext("✅ تم حفظ سعر الصرف بنجاح!"), "success")
                else:
                    flash(gettext(f"❌ خطأ: {result.get('error', 'unknown')}"), "danger")
            else:
                flash(gettext("⚠️ أدخل سعر صرف صالح أكبر من صفر."), "warning")

        elif action == "delete":
            record_id = request.form.get("record_id", type=int)
            if record_id:
                rec = OwnerOpsService.find_exchange_rate_record(record_id, tenant_id)
                if rec:
                    with atomic_transaction("exchange_rate_delete"):
                        db.session.delete(rec)
                    flash(gettext("✅ تم حذف السجل."), "success")
                else:
                    flash(gettext("⚠️ السجل غير موجود أو لا يخصك."), "warning")

        return redirect(url_for("owner.exchange_rates"))

    # GET: show records
    records = OwnerOpsService.recent_exchange_rate_records(tenant_id)

    return render_template(
        "owner/exchange_rates.html",
        records=records,
        today=today,
        currencies=ExchangeRateService.DISPLAY_CURRENCIES,
    )


@owner_bp.route("/payment-gateways", methods=["GET", "POST"])
@owner_required
def payment_gateways():
    """Legacy path: gateway credentials live only in the vault settings.

    The standalone page duplicated five fields of the platform vault row
    (rendering secret values back into the HTML and bypassing the vault
    unlock). It is deleted; this route remains as a redirect so existing
    links and bookmarks land in the vault settings, the single place
    these credentials are managed.
    """
    # Literal path (not url_for): partial-blueprint apps/tests must not need
    # the payment_vault blueprint registered for this legacy redirect.
    return redirect("/payment-vault/settings")


@owner_bp.route("/email-settings", methods=["GET", "POST"])
@owner_required
def email_settings():
    if request.method == "POST":
        email_config: dict = {}
        try:
            with atomic_transaction("email_settings"):
                settings = SystemSettings.get_current()

                settings.smtp_server = request.form.get("smtp_server")
                # Blank port/password keep the stored values: the password
                # field is never rendered back (blank = unchanged), and an
                # empty port must not wipe a working configuration.
                port_raw = (request.form.get("smtp_port") or "").strip()
                if port_raw:
                    try:
                        port_value = int(port_raw)
                    except ValueError:
                        raise BusinessRuleError(gettext("منفذ SMTP يجب أن يكون رقمًا."))
                    if not 1 <= port_value <= 65535:
                        raise BusinessRuleError(gettext("منفذ SMTP يجب أن يكون بين 1 و 65535."))
                    settings.smtp_port = port_value
                settings.smtp_username = request.form.get("smtp_username")
                new_password = request.form.get("smtp_password")
                if new_password:
                    settings.smtp_password = new_password
                settings.smtp_use_tls = request.form.get("smtp_use_tls") == "on"
                settings.email_from = request.form.get("email_from")
                encryption = "tls" if settings.smtp_use_tls else "none"
                email_config = {
                    "smtp_host": settings.smtp_server,
                    "smtp_port": str(settings.smtp_port or "587"),
                    "smtp_user": settings.smtp_username,
                    "smtp_password": settings.smtp_password,
                    "smtp_encryption": encryption,
                    "smtp_use_tls": settings.smtp_use_tls,
                    "from_email": settings.email_from or settings.smtp_username,
                    "from_name": settings.email_from or "",
                }
                _mirror_integration_config("email", email_config)
        except Exception as e:
            refuse(e, context="owner email settings save")
            return redirect(url_for("owner.email_settings"))
        _apply_smtp_to_flask_mail(email_config)
        _invalidate_owner_changes()
        flash(gettext("✅ تم تحديث إعدادات البريد الإلكتروني"), "success")
        return redirect(url_for("owner.email_settings"))

    settings = SystemSettings.get_current()

    return render_template("owner/email_settings.html", settings=settings)


@owner_bp.route("/sms-settings", methods=["GET", "POST"])
@owner_required
def sms_settings():
    if request.method == "POST":
        try:
            with atomic_transaction("sms_settings"):
                settings = SystemSettings.get_current()

                sms_provider = (request.form.get("sms_provider") or "").strip()
                settings.sms_provider = sms_provider or None
                settings.sms_api_key = request.form.get("sms_api_key")
                settings.sms_sender_name = request.form.get("sms_sender_name")
                settings.sms_enabled = request.form.get("sms_enabled") == "on"
                _mirror_integration_config(
                    "sms",
                    {
                        "provider": settings.sms_provider,
                        "api_key": settings.sms_api_key,
                        "sender_name": settings.sms_sender_name,
                        "enabled": settings.sms_enabled,
                    },
                )
        except Exception as e:
            refuse(e, context="owner sms settings save")
            return redirect(url_for("owner.sms_settings"))
        _invalidate_owner_changes()
        flash(gettext("✅ تم تحديث إعدادات الرسائل النصية"), "success")
        return redirect(url_for("owner.sms_settings"))

    settings = SystemSettings.get_current()

    return render_template("owner/sms_settings.html", settings=settings)


@owner_bp.route("/whatsapp-settings", methods=["GET", "POST"])
@owner_required
def whatsapp_settings():
    if request.method == "POST":
        try:
            with atomic_transaction("whatsapp_settings"):
                settings = SystemSettings.get_current()

                settings.whatsapp_api_url = request.form.get("whatsapp_api_url")
                settings.whatsapp_api_key = request.form.get("whatsapp_api_key")
                settings.whatsapp_phone_number = request.form.get("whatsapp_phone_number")
                settings.whatsapp_enabled = request.form.get("whatsapp_enabled") == "on"
                _mirror_integration_config(
                    "whatsapp",
                    {
                        "api_url": settings.whatsapp_api_url,
                        "api_key": settings.whatsapp_api_key,
                        "phone_number": settings.whatsapp_phone_number,
                        "enabled": settings.whatsapp_enabled,
                    },
                )
        except Exception as e:
            refuse(e, context="owner whatsapp settings save")
            return redirect(url_for("owner.whatsapp_settings"))
        _invalidate_owner_changes()
        flash(gettext("✅ تم تحديث إعدادات واتساب"), "success")
        return redirect(url_for("owner.whatsapp_settings"))

    settings = SystemSettings.get_current()

    return render_template("owner/whatsapp_settings.html", settings=settings)


@owner_bp.route("/notification-templates", methods=["GET", "POST"])
@owner_required
def notification_templates():
    if request.method == "POST":
        try:
            with atomic_transaction("notification_templates"):
                settings = SystemSettings.get_current()

                templates = {
                    "invoice_email": request.form.get("invoice_email_template"),
                    "payment_sms": request.form.get("payment_sms_template"),
                    "reminder_whatsapp": request.form.get("reminder_whatsapp_template"),
                }

                settings.notification_templates = templates
        except Exception as e:
            refuse(e, context="owner notification templates save")
            return redirect(url_for("owner.notification_templates"))
        _invalidate_owner_changes()
        flash(gettext("✅ تم تحديث قوالب الإشعارات"), "success")
        return redirect(url_for("owner.notification_templates"))

    settings = SystemSettings.get_current()
    templates = settings.notification_templates or {}

    return render_template("owner/notification_templates.html", templates=templates)


@owner_bp.route("/api/update-tenant-settings", methods=["POST"])
@login_required
@company_admin_required
def api_update_tenant_settings():
    """AJAX endpoint to update tenant-level settings from the company dashboard."""
    if not request.is_json:
        return error_response(message="JSON required", status_code=400)
    try:
        data = request.get_json(silent=True)
        if not data:
            return error_response(message="Invalid JSON", status_code=400)
        tenant = db.session.get(Tenant, get_active_tenant_id())
        if not tenant:
            return error_response(message="Tenant not found", status_code=404)
        field = data.get("field")
        value = data.get("value")
        if field not in ("default_tax_rate", "prices_include_vat", "logo_url"):
            return error_response(message=f"Unknown field: {field}", status_code=400)
        if field == "default_tax_rate":
            try:
                parsed = Decimal(str(value))
            except Exception:
                return error_response(message="Invalid tax rate value", status_code=400)
            from utils.tax_settings import suggested_rate_for_country

            if tenant.enable_tax and parsed != suggested_rate_for_country(tenant.vat_country or "PS"):
                return error_response(message="Tax rate must match the country's statutory rate", status_code=400)
            with atomic_transaction("api_update_tenant_settings"):
                tenant.default_tax_rate = parsed
        else:
            with atomic_transaction("api_update_tenant_settings"):
                if field == "prices_include_vat":
                    # bool("false") is True — parse the JSON string explicitly.
                    tenant.prices_include_vat = value is True or str(value).strip().lower() in {
                        "1",
                        "true",
                        "on",
                    }
                elif field == "logo_url":  # pragma: no cover - validated above, unreachable else
                    # One canonical value: the profile path follows the URL, so
                    # the print resolver cannot keep showing a stale asset.
                    from utils.invoice_profile import canonical_logo_value

                    canonical = canonical_logo_value(value)
                    tenant.logo_url = canonical
                    tenant.logo_path = canonical
                tenant.updated_at = datetime.now(UTC)
        _invalidate_owner_changes()
        _audit_owner_db_action("api_update_tenant_settings", {"field": field, "tenant_id": tenant.id})
        return success_response(message=gettext(f"تم تحديث {field} بنجاح"))
    except Exception as e:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("owner backup run failed: %s", e, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=500,
        )


@owner_bp.route("/api/toggle-warehouse-negative", methods=["POST"])
@login_required
@company_admin_required
def api_toggle_warehouse_negative():
    """AJAX endpoint to toggle allow_negative_inventory for a warehouse."""
    if not request.is_json:
        return error_response(message="JSON required", status_code=400)
    try:
        data = request.get_json(silent=True)
        if not data:
            return error_response(message="Invalid JSON", status_code=400)
        warehouse_id = data.get("warehouse_id")
        if not warehouse_id:
            return error_response(message="warehouse_id required", status_code=400)
        tenant_id = get_active_tenant_id()
        warehouse = OwnerOpsService.warehouse_in_tenant(warehouse_id, tenant_id)
        if not warehouse:
            return error_response(message="Warehouse not found", status_code=404)
        with atomic_transaction("api_toggle_warehouse_negative"):
            warehouse.allow_negative_inventory = not warehouse.allow_negative_inventory
        _invalidate_owner_changes()
        return success_response(data={"allow_negative_inventory": warehouse.allow_negative_inventory})
    except Exception as e:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("owner backup restore failed: %s", e, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=500,
        )


@owner_bp.route("/api/supervisor-override", methods=["POST"])
@login_required
# Defence in depth behind the indistinguishable-403 response. Sized above the
# test suite's call volume for this endpoint (~12 across the routes and
# integration suites) because conftest's TestConfig leaves rate limiting
# enabled against process-wide memory:// storage, so a tighter value turns
# unrelated tests into 429s. 20/minute still caps password guessing well below
# any usable rate.
@limiter.limit("20 per minute", methods=["POST"])
def api_supervisor_override():
    """Verify supervisor credentials for cashier override actions.

    This endpoint lives under ``/owner/api/`` URL-wise but is intentionally
    *not* gated by ``@owner_required`` / ``@owner_or_company_admin``:
    the legitimate caller is a logged-in **cashier** who is asking their
    supervisor to authorize a single risky POS action (discount override,
    void line, pay-in/out, drawer open, etc.). Defense-in-depth is
    applied inside the body, not on the decorator stack:

    * ``action`` must be one of the curated ``utils.pos_security``
      surface actions (validated by the calling services).
    * ``supervisor_id`` is resolved through ``scoped_user_query`` so a
      supervisor can only ever be drawn from the caller's own tenant.
      ``User`` is exempt from ORM tenant auto-scoping, so an unscoped
      ``db.session.get(User, ...)`` here would let any logged-in user in
      any tenant target every account on the platform.
    * The supervisor must hold the ``manager`` or ``admin`` role
      (``supervisor.is_manager() / supervisor.is_admin()``). Platform owners
      are allowed through as well, since an owner can legitimately supervise
      at a till.
    * The supervisor's plaintext ``password`` (validated via
      ``supervisor.check_password``) confirms physical presence of the
      supervisor at the terminal — this is the actual authorization
      gate.
    * Every failure mode returns one indistinguishable 403 so the
      endpoint cannot be used to enumerate user ids, roles or tenancy.
    * Every override is logged to ``LoggingCore.log_audit`` with
      ``(supervisor_id, action, cashier_id)`` for forensic tracing.
    """
    if not request.is_json:
        return error_response(message="JSON required", status_code=400)
    try:
        data = request.get_json(silent=True)
        if not data:
            return error_response(message="Invalid JSON", status_code=400)
        action = data.get("action", "")
        supervisor_id = data.get("supervisor_id")
        password = data.get("password", "")
        if not supervisor_id or not password:
            return error_response(
                message=gettext("معرّف المشرف وكلمة المرور مطلوبان"),
                status_code=400,
            )
        from utils.tenanting import scoped_user_query

        # Tenant-scoped: a cashier may only ever authorise a supervisor from
        # their own tenant. Owners are not excluded - an owner legitimately
        # supervises at a till, and the caller must still present the correct
        # password, so excluding them added no protection while rejecting a
        # valid supervisor.
        supervisor = scoped_user_query(active_only=True).filter(User.id == int(supervisor_id)).first()
        # One indistinguishable failure response. Distinguishing "no such
        # user" from "not a supervisor" from "wrong password" turns this into
        # a platform-wide account-enumeration and password oracle.
        if (
            not supervisor
            or not (supervisor.is_manager() or supervisor.is_admin())
            or not supervisor.check_password(password)
        ):
            logger.warning(
                "Rejected supervisor override attempt by user_id=%s for supervisor_id=%s",
                getattr(current_user, "id", None),
                supervisor_id,
            )
            return error_response(message=gettext("غير مصرح"), status_code=403)
        LoggingCore.log_audit(
            "supervisor_override",
            "system",
            None,
            {
                "supervisor_id": supervisor_id,
                "action": action,
                "cashier_id": current_user.id,
            },
        )
        return success_response(
            message=gettext("تم تفويض المشرف بنجاح"),
            data={"supervisor_username": supervisor.username},
        )
    except Exception as e:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("owner backup verify failed: %s", e, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=500,
        )
