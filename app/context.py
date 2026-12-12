"""Context processors and template globals for Azad Intelligent Systems ERP."""

import re
import secrets
from datetime import datetime
from typing import Any

from flask import current_app, g, has_request_context, request
from flask_login import current_user

from services.logging_core import LoggingCore
from utils.currency_utils import (
    get_currency_name_ar,
    get_currency_symbol,
    get_system_default_currency,
)
from utils.static_assets import dist_url, static_v


def plan_near_limit(usage):
    """Return the single most-constrained resource above its plan threshold.

    The shell used to derive this state independently in three places (the
    dashboard alert, the dashboard meters and the upgrade banner), so the same
    warning could appear three times. Every surface now reads this one view.
    """
    best = None
    if not isinstance(usage, dict):
        # Route context may carry the legacy list of usage rows; normalise it
        # once so the dashboard never crashes on a shape mismatch.
        usage = {row.get("key"): row for row in (usage or []) if isinstance(row, dict) and row.get("key")}
    for key, row in usage.items():
        if not isinstance(row, dict):
            continue
        try:
            maximum = int(row.get("max") or 0)
            percent = int(row.get("percent") or 0)
        except (TypeError, ValueError):
            continue
        if maximum <= 0:
            continue
        if percent < 80:
            continue
        if best is None or percent > (best.get("percent") or 0):
            best = {
                "key": key,
                "current": row.get("current", 0),
                "limit": maximum,
                "percent": percent,
                "unlimited": bool(row.get("unlimited")),
            }
    return best


def nav_active(target, mode="prefix"):
    """Shared active-endpoint state for navbar, sidebar and mobile navigation.

    One algorithm for all three shells: ``exact`` for a single endpoint,
    ``prefix`` for a blueprint, ``contains`` for the sidebar's tree groups.
    """
    current = (request.endpoint or "") if has_request_context() else ""
    target = target or ""
    if mode == "exact":
        active = bool(target) and current == target
    elif mode == "contains":
        active = bool(target) and target in current
    else:
        package = target.split(".", 1)[0]
        active = bool(package) and (current == target or current.startswith(package + "."))
    return {"active": active, "current": "page" if active else None}


def sale_status_label(status):
    """Translate a sale status, including values outside the core enum."""
    from utils.i18n import t

    labels = {
        "confirmed": "Confirmed",
        "cancelled": "cancelled",
        "draft": "Draft",
        "pending": "Pending Orders",
    }
    key = str(status or "").strip().lower()
    if key in labels:
        return t(labels[key])
    return f"{t('Unknown')} ({status or ''})"


def register_context_processors(app):
    """Register context processors and template globals on the Flask app."""

    @app.template_global()
    def tenant_document_logo(settings=None, tenant_id=None):
        from utils.tenant_branding import document_logo_relative_path

        return document_logo_relative_path(settings, tenant_id)

    app.jinja_env.globals.setdefault("static_v", static_v)
    app.jinja_env.globals.setdefault("dist_url", dist_url)
    # One active-endpoint algorithm for navbar, sidebar and the mobile nav.
    app.jinja_env.globals.setdefault("nav_active", nav_active)
    app.jinja_env.globals.setdefault("sale_status_label", sale_status_label)

    @app.template_global()
    def active_currencies():
        """Currency select options from the Currency table (never a hardcoded list)."""
        from services.currency_service import CurrencyService

        return CurrencyService.list_active_currencies()

    @app.template_global()
    def csp_nonce():
        """Return a cryptographically random nonce for the current request.

        The nonce is generated once per request and used both in the
        Content-Security-Policy header and inline script/style tags.
        """
        if not hasattr(g, "csp_nonce"):
            g.csp_nonce = secrets.token_urlsafe(16)
        return g.csp_nonce

    # make t() available as a Jinja2 global so macros can use it
    from utils.i18n import t as _t

    app.jinja_env.globals.setdefault("t", _t)

    # ``_()`` and ``{% trans %}`` are Jinja2's own names, and they resolve
    # through ``environment.gettext``. Nothing in this app ever installed
    # the i18n translator onto that hook, so the alias silently fell back to a
    # null translator: ``{{ _('Save') }}`` returned "Save" unchanged, and
    # ``{% trans %}`` did the same. 2022 call sites across 82 templates - every
    # one of them a page that looks translated in the source and renders
    # English in Arabic. The parity test could not see it either, because the
    # key existed in the catalogue; the call simply never consulted it.
    #
    # Pointing both at utils.i18n.t makes every one of those call sites do what
    # its author intended, and makes a missing key fail the new gate below
    # rather than shipping English.
    app.jinja_env.globals["_"] = _t
    app.jinja_env.globals["gettext"] = _t
    if not hasattr(app.jinja_env, "install_gettext_callables"):
        # The jinja2 i18n extension is not necessarily loaded - the Flask
        # Jinja environment enables it only when the i18n integration is initialised,
        # and this app translates through utils.i18n instead. install_* is an
        # attribute the extension *adds*, so calling it unguarded raised
        # AttributeError on any environment built without the extension.
        app.jinja_env.add_extension("jinja2.ext.i18n")
    app.jinja_env.install_gettext_callables(
        _t,
        newstyle=False,
        ngettext=lambda singular, plural, n: singular if n == 1 else plural,
    )
    app.jinja_env.policies["ext.i18n.trimmed"] = False
    app.jinja_env.policies["ext.i18n.newstyle"] = False

    # The same helpers are injected per-request as callable globals below; also
    # register them as real filters so `value|format_currency` compiles too.
    from utils.helpers import format_currency, format_date, format_datetime, format_number, format_time, timeago

    # Imported Jinja2 macros run in their own namespace and cannot see the
    # context-processor globals above — register format_currency as a real
    # environment global too so print macros (invoices/*, receipts/*,
    # customers/suppliers statement_print) can render currency amounts.
    app.jinja_env.globals.setdefault("format_currency", format_currency)
    app.jinja_env.filters.setdefault("format_currency", format_currency)
    app.jinja_env.filters.setdefault("format_date", format_date)
    app.jinja_env.filters.setdefault("format_datetime", format_datetime)
    app.jinja_env.filters.setdefault("format_number", format_number)
    app.jinja_env.filters.setdefault("format_time", format_time)
    app.jinja_env.filters.setdefault("timeago", timeago)
    # Saved tenant/stage colours are interpolated into inline CSS. HTML
    # autoescaping cannot stop `;`/`}` from injecting extra rules, so every
    # such value must pass through this allow-list at render time.
    from utils.color_validation import normalize_hex_color

    app.jinja_env.filters.setdefault("hex_color", normalize_hex_color)

    # XSS-safe rich-text filter: keeps a whitelist of basic formatting tags only
    from utils.sanitizer import InputSanitizer

    def _sanitize_rich(value):
        from markupsafe import Markup

        return Markup(InputSanitizer.sanitize_html(value, allow_tags=True))  # nosec B704

    app.jinja_env.filters.setdefault("sanitize", _sanitize_rich)

    # "PlanLimit" filter: render a tenant max_* value as the human symbol.
    #   -1 or "unlimited" -> "∞"
    #   None or 0         -> "—" (no limit set / not applicable)
    #   positive int      -> the value itself
    def _plan_limit(value):
        if value is None:
            return "—"
        try:
            v = int(value)
        except (TypeError, ValueError):
            return "—"
        if v == -1:
            return "∞"
        if v <= 0:
            return "—"
        return str(v)

    app.jinja_env.filters.setdefault("plan_limit", _plan_limit)

    @app.context_processor
    def inject_has_endpoint():
        return {"has_endpoint": lambda endpoint: endpoint in current_app.view_functions}

    @app.context_processor
    def utility_processor() -> dict[str, Any]:
        from utils.helpers import format_currency, format_date, format_datetime, format_number, format_time, timeago
        from utils.i18n import TRANSLATIONS, get_current_language, is_rtl, js_translation_dict, t
        from utils.number_to_arabic import number_to_arabic_words
        from utils.report_registry import (
            REPORT_CATEGORIES,
            REPORT_REGISTRY,
            get_reports_by_category,
        )

        tenant_name_ar = ""
        tenant_name = ""
        tenant_phone = ""
        tenant_email = ""
        tenant_address = ""
        tenant_logo_url = ""
        tenant_logo_dark_url = ""
        tenant_favicon_url = ""
        tenant_default_currency = ""
        tenant_enable_tax = None
        tenant_default_tax_rate = None
        tenant_enable_pos = True
        try:
            from models import Tenant

            tenant = Tenant.get_current(current_user)
            if tenant:
                tenant_name_ar = (tenant.name_ar or "").strip()
                tenant_name = (tenant.name_en or tenant.name or "").strip()
                tenant_phone = (tenant.phone_1 or tenant.mobile or "").strip()
                tenant_email = (tenant.email or "").strip()
                tenant_address = (tenant.address_ar or tenant.address_en or "").strip()
                tenant_logo_url = (tenant.logo_url or "").strip()
                tenant_logo_dark_url = (tenant.logo_dark_url or "").strip()
                tenant_favicon_url = (tenant.favicon_url or "").strip()
                # get_base_currency is a property on Tenant (models/tenant.py),
                # so it is read, not called.
                tenant_default_currency = tenant.get_base_currency if tenant else ""
                tenant_enable_tax = bool(getattr(tenant, "enable_tax", True))
                stored_rate = getattr(tenant, "default_tax_rate", None)
                statutory_rate = None
                try:
                    from utils.country_tax import vat_rate_for_country

                    statutory_rate = float(vat_rate_for_country(getattr(tenant, "country", None)))
                except Exception:
                    statutory_rate = None
                # The backend locks the POS tax rate to the statutory rate for
                # the tenant's country (or 0 for exempt). A stale stored value
                # such as 5% for a PS tenant would otherwise block checkout.
                if stored_rate is None or (
                    statutory_rate is not None and float(stored_rate) not in (statutory_rate, 0.0)
                ):
                    tenant_default_tax_rate = statutory_rate if statutory_rate is not None else stored_rate
                else:
                    tenant_default_tax_rate = stored_rate
                tenant_enable_pos = bool(getattr(tenant, "enable_pos", True))
            if tenant:
                from utils.tenant_branding import resolve_tenant_branding

                branding = resolve_tenant_branding(tenant.id)
                tenant_logo_url = branding.get("logo_url") or tenant_logo_url
                tenant_logo_dark_url = branding.get("logo_dark_url") or tenant_logo_dark_url
                tenant_favicon_url = branding.get("favicon_url") or tenant_favicon_url
        except Exception as e:
            try:
                LoggingCore.log_error(
                    message=str(e) or "Failed to load tenant/invoice settings",
                    category="FRONTEND",
                    level="WARNING",
                    source="app.context_processor.tenant_settings",
                    exception=e,
                )
            except Exception:
                try:
                    LoggingCore.log_error(
                        message="Context processor tenant_settings inner guard failed",
                        category="SYSTEM",
                        level="WARNING",
                        source="app.context_processor.tenant_settings",
                    )
                except Exception:
                    current_app.logger.debug("LoggingCore inner guard failed", exc_info=True)

        try:
            from models.system_settings import SystemSettings

            sys_settings = SystemSettings.get_current()
            developer_name_ar = (sys_settings.get_custom_setting("developer_name_ar") or "").strip() or app.config.get(
                "DEVELOPER_NAME_AR", ""
            )
            developer_name = (sys_settings.get_custom_setting("developer_name") or "").strip() or app.config.get(
                "DEVELOPER_NAME", ""
            )
            developer_credit = (sys_settings.get_custom_setting("developer_credit") or "").strip() or app.config.get(
                "DEVELOPER_CREDIT", ""
            )
            developer_phone = (sys_settings.get_custom_setting("developer_phone") or "").strip() or app.config.get(
                "DEVELOPER_PHONE", ""
            )
            developer_email = (sys_settings.get_custom_setting("developer_email") or "").strip() or app.config.get(
                "DEVELOPER_EMAIL", ""
            )
            developer_website = (sys_settings.get_custom_setting("developer_website") or "").strip() or app.config.get(
                "DEVELOPER_WEBSITE", ""
            )
            developer_whatsapp = (
                sys_settings.get_custom_setting("developer_whatsapp") or ""
            ).strip() or app.config.get("DEVELOPER_WHATSAPP", "")
            developer_logo_raw = (sys_settings.get_custom_setting("developer_logo") or "").strip()
            if developer_logo_raw and (":\\" in developer_logo_raw or ":/" in developer_logo_raw):
                developer_logo_raw = ""
            if developer_logo_raw.startswith("/static/"):
                developer_logo_raw = developer_logo_raw[len("/static/") :]
            if developer_logo_raw.startswith("static/"):
                developer_logo_raw = developer_logo_raw[len("static/") :]
            developer_logo = developer_logo_raw or app.config.get(
                "DEVELOPER_LOGO", "assets/platform/azad/logos/logo.png"
            )
            system_default_currency = (sys_settings.default_currency or "").strip() or get_system_default_currency()
            system_currency_symbol = (sys_settings.currency_symbol or "").strip() or system_default_currency
            system_currency_position = (sys_settings.currency_position or "").strip() or "after"
            system_decimal_places = sys_settings.decimal_places if isinstance(sys_settings.decimal_places, int) else 2
            system_enable_tax = bool(getattr(sys_settings, "enable_tax", True))
            system_default_tax_rate = getattr(sys_settings, "default_tax_rate", None)
            system_enable_pos = bool(getattr(sys_settings, "enable_pos", False))
        except Exception as e:
            try:
                LoggingCore.log_error(
                    message=str(e) or "Failed to load system settings",
                    category="FRONTEND",
                    level="WARNING",
                    source="app.context_processor.system_settings",
                    exception=e,
                )
            except Exception:
                try:
                    LoggingCore.log_error(
                        message="Context processor system_settings inner guard failed",
                        category="SYSTEM",
                        level="WARNING",
                        source="app.context_processor.system_settings",
                    )
                except Exception:
                    current_app.logger.debug("LoggingCore inner guard failed", exc_info=True)
            developer_name_ar = app.config.get("DEVELOPER_NAME_AR", "")
            developer_name = app.config.get("DEVELOPER_NAME", "")
            developer_credit = app.config.get("DEVELOPER_CREDIT", "")
            developer_phone = app.config.get("DEVELOPER_PHONE", "")
            developer_email = app.config.get("DEVELOPER_EMAIL", "")
            developer_website = app.config.get("DEVELOPER_WEBSITE", "")
            developer_whatsapp = app.config.get("DEVELOPER_WHATSAPP", "")
            developer_logo = app.config.get("DEVELOPER_LOGO", "assets/platform/azad/logos/logo.png")
            system_default_currency = get_system_default_currency()
            system_currency_symbol = get_system_default_currency()
            system_currency_position = "after"
            system_decimal_places = 2
            system_enable_tax = True
            system_default_tax_rate = None
            system_enable_pos = False
            tenant_enable_pos = True

        def _normalize_whatsapp_link(value):
            digits = re.sub(r"\D+", "", value or "")
            if digits.startswith("00"):
                digits = digits[2:]
            return digits

        developer_whatsapp_link = _normalize_whatsapp_link(developer_whatsapp or developer_phone)

        from utils.branching import get_active_branch, get_active_branch_mode
        from utils.constants import (
            CUSTOMER_TYPES,
            PAYMENT_METHODS,
            PAYMENT_STATUSES,
            PERMISSION_CODES,
            PERMISSIONS,
            SALE_STATUSES,
            USER_ROLES,
        )

        current_user_permissions = []
        if current_user.is_authenticated and getattr(current_user, "has_permission", None):
            current_user_permissions = [c for c in PERMISSION_CODES if current_user.has_permission(c)]
        active_branch = get_active_branch(current_user) if current_user.is_authenticated else None
        active_branch_mode = get_active_branch_mode() if current_user.is_authenticated else "single"

        available_tenants = []
        active_tenant_id = None
        try:
            from utils.tenanting import get_active_tenant_id, is_global_tenant_user

            if current_user.is_authenticated and is_global_tenant_user(current_user):
                active_tenant_id = get_active_tenant_id(current_user)
                from models.tenant import Tenant as TenantModel

                available_tenants = (
                    TenantModel.query.filter_by(is_active=True).order_by(TenantModel.id.desc()).limit(200).all()
                )
        except Exception as e:
            try:
                LoggingCore.log_error(
                    message=str(e) or "Failed to load available tenants",
                    category="FRONTEND",
                    level="WARNING",
                    source="app.context_processor.available_tenants",
                    exception=e,
                )
            except Exception:
                try:
                    LoggingCore.log_error(
                        message="Context processor available_tenants inner guard failed",
                        category="SYSTEM",
                        level="WARNING",
                        source="app.context_processor.available_tenants",
                    )
                except Exception:
                    current_app.logger.debug("LoggingCore inner guard failed", exc_info=True)
        app_enums = {
            "permissions": PERMISSIONS,
            "permission_codes": PERMISSION_CODES,
            "customer_types": CUSTOMER_TYPES,
            "payment_statuses": PAYMENT_STATUSES,
            "sale_statuses": SALE_STATUSES,
            "payment_methods": PAYMENT_METHODS,
            "user_roles": USER_ROLES,
        }
        from utils.ai_access import get_ai_access_state

        ai_access_state = get_ai_access_state(current_user if current_user.is_authenticated else None)

        # ── Tenant usage vs limits (for upgrade banners / usage meters) ──
        tenant_usage = {}
        tenant_subscription = {}
        wa_upgrade_link = ""
        _t = None
        try:
            from sqlalchemy import func, select

            from extensions import db
            from models import (
                Branch,
                Customer,
                Product,
                Supplier,
                User,
                Warehouse,
            )
            from models import (
                Tenant as Tn,
            )

            _t = Tn.get_current()
            if _t:
                _res_models = {
                    "users": (User, (User.tenant_id == _t.id, User.is_active)),
                    "branches": (Branch, (Branch.tenant_id == _t.id,)),
                    "warehouses": (Warehouse, (Warehouse.tenant_id == _t.id,)),
                    "products": (Product, (Product.tenant_id == _t.id, Product.is_active)),
                    "customers": (Customer, (Customer.tenant_id == _t.id, Customer.is_active)),
                    "suppliers": (Supplier, (Supplier.tenant_id == _t.id, Supplier.is_active)),
                }
                # One round-trip: all usage counters as scalar subqueries in a
                # single SELECT (was 6 separate count() queries per page).
                _count_cols = [
                    select(func.count()).select_from(model).where(*conds).scalar_subquery().label(key)
                    for key, (model, conds) in _res_models.items()
                ]
                _counts = db.session.query(*_count_cols).one()
                for idx, key in enumerate(_res_models):
                    max_val = getattr(_t, f"max_{key}", None)  # type: int | None
                    cur_val = int(_counts[idx])
                    tenant_usage[key] = {
                        "current": cur_val,
                        "max": max_val,
                        "percent": round((cur_val / max_val * 100) if max_val and max_val > 0 else 0),
                    }
                tenant_subscription = {
                    "plan": _t.subscription_plan or "basic",
                    "is_trial": getattr(_t, "is_trial", False),
                    "is_active": _t.is_active,
                    "is_suspended": getattr(_t, "is_suspended", False),
                    "expiry_date": (_t.subscription_end.isoformat() if getattr(_t, "subscription_end", None) else None),
                }
                wa_upgrade_link = developer_whatsapp_link or _normalize_whatsapp_link(
                    developer_whatsapp or developer_phone
                )
        except Exception:
            try:
                LoggingCore.log_error(
                    message="Context processor WhatsApp upgrade link resolution failed",
                    category="SYSTEM",
                    level="WARNING",
                    source="app.context_processor.whatsapp_link",
                )
            except Exception:
                current_app.logger.debug("LoggingCore inner guard failed (whatsapp_link)", exc_info=True)

        # A single server-side near-limit state. All UI surfaces read this
        # instead of each recomputing (and re-showing) the same warning.
        plan_near_limit_state = plan_near_limit(tenant_usage)
        plan_usage_labels = {
            "users": t("Users"),
            "branches": t("Branches"),
            "warehouses": t("Warehouses"),
            "products": t("Products"),
            "customers": t("customers"),
            "suppliers": t("Suppliers"),
        }
        if plan_near_limit_state:
            plan_near_limit_state["label"] = plan_usage_labels.get(
                plan_near_limit_state["key"], plan_near_limit_state["key"]
            )

        return {
            "format_currency": format_currency,
            "format_date": format_date,
            "format_datetime": format_datetime,
            "format_number": format_number,
            "format_time": format_time,
            "timeago": timeago,
            "t": t,
            "is_rtl": is_rtl(),
            "is_rtl_fn": is_rtl,
            "current_language": get_current_language(),
            "get_current_language": get_current_language,
            "get_currency_symbol": get_currency_symbol,
            "number_to_arabic_words": number_to_arabic_words,
            "current_user_permissions": current_user_permissions,
            # Exact tenant module flags for UI gating. The sidebar used to
            # infer them from permissions, which diverges from blueprint
            # gates (e.g. cheques used manage_payments but the route checks
            # enable_cheques), producing links that always 403.
            "tenant_flags": {
                flag: bool(getattr(_t, flag, True)) if _t is not None else True
                for flag in (
                    "enable_ai",
                    "enable_api",
                    "enable_bank_reconciliation",
                    "enable_campaigns",
                    "enable_cheques",
                    "enable_donations",
                    "enable_expenses",
                    "enable_fixed_assets",
                    "enable_gl",
                    "enable_maintenance",
                    "enable_multi_currency",
                    "enable_multi_warehouse",
                    "enable_partners",
                    "enable_payroll",
                    "enable_pos",
                    "enable_reports",
                    "enable_shipments",
                    "enable_store",
                    "enable_warranty_tracking",
                    "enable_azad_platform",
                )
            },
            "app_enums": app_enums,
            "role_enum": {
                "OWNER": "owner",
                "DEVELOPER": "developer",
                "SUPER_ADMIN": "super_admin",
                "MANAGER": "manager",
                "BRANCH_MANAGER": "branch_manager",
                "ACCOUNTANT": "accountant",
                "SELLER": "seller",
                "CASHIER": "cashier",
                "global_scope": list(__import__("models.enums", fromlist=["RoleEnum"]).RoleEnum.global_scope_values()),
                "company_admin": list(
                    __import__("models.enums", fromlist=["RoleEnum"]).RoleEnum.company_admin_values()
                ),
            },
            "tenant_name_ar": tenant_name_ar,
            "tenant_name": tenant_name,
            "tenant_phone": tenant_phone,
            "tenant_email": tenant_email,
            "tenant_address": tenant_address,
            "tenant_logo_url": tenant_logo_url,
            "tenant_logo_dark_url": tenant_logo_dark_url,
            "tenant_favicon_url": tenant_favicon_url,
            "tenant_default_currency": tenant_default_currency
            or system_default_currency
            or get_system_default_currency(),
            "tenant_base_currency": tenant_default_currency or system_default_currency or get_system_default_currency(),
            "FX_BASE_CURRENCY": tenant_default_currency or system_default_currency or get_system_default_currency(),
            "FX_BASE_LABEL": get_currency_name_ar(
                tenant_default_currency or system_default_currency or get_system_default_currency()
            ),
            "tenant_currency_symbol": get_currency_symbol(
                tenant_default_currency or system_default_currency or get_system_default_currency()
            ),
            "tenant_currency_name_ar": get_currency_name_ar(
                tenant_default_currency or system_default_currency or get_system_default_currency()
            ),
            "tenant_enable_tax": (tenant_enable_tax if tenant_enable_tax is not None else system_enable_tax),
            "tenant_default_tax_rate": (
                tenant_default_tax_rate if tenant_default_tax_rate is not None else system_default_tax_rate
            ),
            "company_name": tenant_name or "ERP System",
            "company_name_ar": tenant_name_ar or "نظام المحاسبة",
            "company_phone": tenant_phone,
            "company_email": tenant_email,
            "company_address": tenant_address,
            "company_default_currency": tenant_default_currency or system_default_currency,
            "company_enable_tax": (tenant_enable_tax if tenant_enable_tax is not None else system_enable_tax),
            "company_default_tax_rate": (
                tenant_default_tax_rate if tenant_default_tax_rate is not None else system_default_tax_rate
            ),
            "system_default_currency": system_default_currency,
            "system_currency_symbol": system_currency_symbol,
            "system_currency_position": system_currency_position,
            "system_decimal_places": system_decimal_places,
            "system_enable_tax": system_enable_tax,
            "system_default_tax_rate": system_default_tax_rate,
            "system_enable_pos": system_enable_pos,
            "tenant_enable_pos": tenant_enable_pos,
            "developer_name_ar": developer_name_ar,
            "developer_name": developer_name,
            "developer_credit": developer_credit,
            "developer_phone": developer_phone,
            "developer_email": developer_email,
            "developer_website": developer_website,
            "developer_whatsapp": developer_whatsapp,
            "developer_whatsapp_link": developer_whatsapp_link,
            "developer_logo": developer_logo,
            "active_branch": active_branch,
            "active_branch_mode": active_branch_mode,
            "available_tenants": available_tenants,
            "active_tenant_id": active_tenant_id,
            "current_year": datetime.now().year,
            "now": datetime.now,
            "ai_enabled": "ai" in app.blueprints,
            "ai_access_state": ai_access_state,
            "ai_nav_visible": bool(ai_access_state.get("allowed")),
            "ai_effective_enabled": bool(
                ai_access_state.get("allowed")
                and ai_access_state.get("global_enabled")
                and (ai_access_state.get("tenant_enabled") is not False)
            ),
            "report_categories": REPORT_CATEGORIES,
            "report_registry_by_category": get_reports_by_category(current_user),
            "report_registry": REPORT_REGISTRY,
            "tenant_usage": tenant_usage,
            "tenant_subscription": tenant_subscription,
            "plan_near_limit": plan_near_limit_state,
            "plan_usage_labels": plan_usage_labels,
            "wa_upgrade_link": wa_upgrade_link,
            "translation_dict": TRANSLATIONS,
            # Only the keys JavaScript actually calls through window.t(); the
            # full 660 KB server dictionary would be a render-blocking payload.
            "js_translation_dict": js_translation_dict(),
            # Read from the request cache the before_request gate filled, so the
            # login banner and the gate cost one query together.
            "maintenance_mode": bool(getattr(g, "_azad_maintenance_mode", False)),
        }
