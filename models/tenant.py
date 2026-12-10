"""
Tenant Model - Multi-Tenant System
نموذج المستأجر - نظام متعدد المستأجرين
"""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import text

from extensions import db
from utils.currency_utils import context_aware_default_currency
from utils.regional_defaults import (
    FALLBACK_COUNTRY,
    FALLBACK_CURRENCY,
    FALLBACK_TIMEZONE,
    FALLBACK_VAT_COUNTRY,
)


class Tenant(db.Model):
    """
    معلومات الكراج/الشركة المستأجرة للنظام
    """

    __tablename__ = "tenants"

    id = db.Column(db.Integer, primary_key=True)

    name = db.Column(db.String(200), nullable=False, unique=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200))
    slug = db.Column(db.String(100), unique=True, nullable=False, index=True)

    business_type = db.Column(db.String(50), default="general")  # retail, wholesale, services, etc.
    industry = db.Column(db.String(100))  # automotive, heavy_equipment, etc.

    # Contact Info - معلومات التواصل
    address_ar = db.Column(db.Text)
    address_en = db.Column(db.Text)
    city = db.Column(db.String(100))
    country = db.Column(db.String(100), default=FALLBACK_COUNTRY)

    phone_1 = db.Column(db.String(50))
    phone_2 = db.Column(db.String(50))
    mobile = db.Column(db.String(50))
    email = db.Column(db.String(120))
    website = db.Column(db.String(200))

    # Legal Info - معلومات قانونية
    tax_number = db.Column(db.String(100), index=True)  # TRN
    commercial_register = db.Column(db.String(100))
    license_number = db.Column(db.String(100))
    license_expiry = db.Column(db.Date)

    # Branding - العلامة التجارية
    logo_url = db.Column(db.String(500))
    logo_path = db.Column(db.String(500))
    stamp_url = db.Column(db.String(500))
    signature_url = db.Column(db.String(500))
    logo_dark_url = db.Column(db.String(500))
    favicon_url = db.Column(db.String(500))
    brand_color_primary = db.Column(db.String(20), default="#007A3D")
    brand_color_secondary = db.Column(db.String(20), default="#D4AF37")

    # Invoice constants — the Tenant row is the single source of truth.
    # Every document (invoice/receipt/statement) reads these attributes from
    # the pinned tenant; there is no separate settings row to drift away.
    bank_name = db.Column(db.String(200))
    bank_account_number = db.Column(db.String(100))
    iban = db.Column(db.String(100))
    swift_code = db.Column(db.String(50))
    invoice_header_color = db.Column(db.String(20), default="#667eea")
    invoice_accent_color = db.Column(db.String(20), default="#764ba2")
    payment_terms_ar = db.Column(db.Text)
    payment_terms_en = db.Column(db.Text)
    default_invoice_note_ar = db.Column(db.Text)
    default_invoice_note_en = db.Column(db.Text)
    default_receipt_note_ar = db.Column(db.Text)
    default_receipt_note_en = db.Column(db.Text)
    active_invoice_template = db.Column(db.String(50), default="modern")

    # Print presentation belongs to the same pinned tenant profile. These are
    # written only by the print-settings flow, not inferred from other tenants.
    paper_size = db.Column(db.String(20), default="A4")
    orientation = db.Column(db.String(20), default="portrait")
    show_logo = db.Column(db.Boolean, default=True, nullable=False)
    logo_position = db.Column(db.String(20), default="left")
    logo_size = db.Column(db.String(20), default="medium")
    text_color = db.Column(db.String(20), default="#333333")
    terms_conditions_ar = db.Column(db.Text)
    terms_conditions_en = db.Column(db.Text)
    footer_text_ar = db.Column(db.Text)
    footer_text_en = db.Column(db.Text)
    enable_qr_code = db.Column(db.Boolean, default=True, nullable=False)
    qr_position = db.Column(db.String(20), default="bottom-right")
    enable_watermark = db.Column(db.Boolean, default=False, nullable=False)
    watermark_text = db.Column(db.String(200))
    watermark_image_path = db.Column(db.String(500))
    watermark_opacity = db.Column(db.Numeric(3, 2), default=Decimal("0.10"))
    show_barcode = db.Column(db.Boolean, default=True, nullable=False)
    show_page_numbers = db.Column(db.Boolean, default=True, nullable=False)
    show_due_date = db.Column(db.Boolean, default=True, nullable=False)
    facebook_url = db.Column(db.String(200))
    instagram_url = db.Column(db.String(200))
    whatsapp_number = db.Column(db.String(50))
    show_terms = db.Column(db.Boolean, default=True, nullable=False)

    # Subscription - الاشتراك
    subscription_plan = db.Column(db.String(50), default="basic")  # basic, pro, enterprise
    subscription_plan_duration = db.Column(db.String(20), default="monthly")  # monthly, annual, lifetime
    subscription_start = db.Column(db.DateTime(timezone=True))
    subscription_end = db.Column(db.DateTime(timezone=True))
    is_trial = db.Column(db.Boolean, default=False)
    trial_days_remaining = db.Column(db.Integer, default=0)

    max_users = db.Column(db.Integer, default=5)
    max_products = db.Column(db.Integer, default=1000)
    max_customers = db.Column(db.Integer, default=500)
    max_suppliers = db.Column(db.Integer, default=200)
    max_branches = db.Column(db.Integer, default=3)
    max_warehouses = db.Column(db.Integer, default=2)
    max_storage_mb = db.Column(db.Integer, default=1024)  # 1GB
    max_invoices_per_month = db.Column(db.Integer, default=1000)
    max_sales_per_month = db.Column(db.Integer, default=5000)
    data_retention_days = db.Column(db.Integer, default=365)

    enable_multi_warehouse = db.Column(db.Boolean, default=True)
    enable_multi_currency = db.Column(db.Boolean, default=True)
    enable_gl = db.Column(db.Boolean, default=True)
    enable_ai = db.Column(db.Boolean, default=True)
    # AI Privacy — عند False تُجرد البرومبتات المُرسلة إلى مزودي LLM الخارجيين
    # (Groq/OpenAI/Gemini) من البيانات المالية التفصيلية (مبيعات/مصروفات/شيكات)
    # ويُعتمد على المحرك المحلي فقط. الافتراضي True يحافظ على السلوك الحالي.
    ai_external_sharing_enabled = db.Column(db.Boolean, default=True, nullable=False, server_default="1")
    enable_reports = db.Column(db.Boolean, default=True)
    enable_api = db.Column(db.Boolean, default=False)
    enable_pos = db.Column(db.Boolean, default=True)
    enable_payroll = db.Column(db.Boolean, default=True)
    enable_cheques = db.Column(db.Boolean, default=True)
    enable_expenses = db.Column(db.Boolean, default=True)
    enable_store = db.Column(db.Boolean, default=False)
    # ── Statutory compliance switches (every compliance feature is opt-out) ──
    enable_einvoice = db.Column(db.Boolean, nullable=False, server_default=text("true"), default=True)
    enable_einvoice_credit_notes = db.Column(db.Boolean, nullable=False, server_default=text("true"), default=True)
    zatca_phase2_enabled = db.Column(db.Boolean, nullable=False, server_default=text("false"), default=False)
    zatca_environment = db.Column(db.String(12), nullable=False, server_default="sandbox", default="sandbox")
    enable_ita_allocation = db.Column(db.Boolean, nullable=False, server_default=text("false"), default=False)
    ita_environment = db.Column(db.String(12), nullable=False, server_default="sandbox", default="sandbox")
    ita_allocation_threshold = db.Column(
        db.Numeric(15, 3), nullable=False, server_default=text("5000"), default=Decimal("5000")
    )
    enable_import_duties = db.Column(db.Boolean, nullable=False, server_default=text("true"), default=True)
    enable_tax_categories = db.Column(db.Boolean, nullable=False, server_default=text("false"), default=False)
    enable_il_pension = db.Column(db.Boolean, nullable=False, server_default=text("false"), default=False)
    enable_zakat = db.Column(db.Boolean, nullable=False, server_default=text("false"), default=False)
    # NULL = withholding disabled; a set value is the tenant-configured
    # percentage of non-resident service payments withheld at source (WHT).
    wht_services_rate = db.Column(db.Numeric(5, 2), nullable=True)
    # POS Phase 4 — SaaS sub-feature flags. NULL means "inherit from the
    # subscription plan" (pro/enterprise tiers enable them, basic does not);
    # an explicit True/False is a per-tenant override (utils/pos_features.py).
    enable_pos_promotions = db.Column(db.Boolean, nullable=True)
    enable_pos_multi_tender = db.Column(db.Boolean, nullable=True)
    enable_pos_returns = db.Column(db.Boolean, nullable=True)
    enable_pos_shifts = db.Column(db.Boolean, nullable=True)
    allow_data_export = db.Column(db.Boolean, default=True)
    allow_custom_integrations = db.Column(db.Boolean, default=False)
    enable_auto_backup = db.Column(db.Boolean, default=True)

    # Module switches for dynamic GL provisioning.
    # services/gl_provisioning_service.py provisions a non-core GL module's
    # concept mappings only when the module's feature flag is on, and it reads
    # the flag off the tenant with getattr(tenant, flag, False). A flag with no
    # column here is therefore always False, the module is never provisioned,
    # and under ENABLE_DYNAMIC_GL_MAPPING=True the posting that needs one of
    # its concepts is refused outright.
    # Default True: the postings these modules make (a shipment's revenue, a
    # campaign discount, a partner commission, a depreciation, a donation, a
    # platform fee) happen on ordinary operations, so a tenant that has not
    # switched a module off must never have its posting refused. The flag is
    # the tenant's switch to turn a module off knowingly - not a gate that
    # silently breaks a normal operation.
    enable_shipments = db.Column(db.Boolean, default=True, nullable=False, server_default="1")
    enable_campaigns = db.Column(db.Boolean, default=True, nullable=False, server_default="1")
    enable_partners = db.Column(db.Boolean, default=True, nullable=False, server_default="1")
    enable_fixed_assets = db.Column(db.Boolean, default=True, nullable=False, server_default="1")
    enable_donations = db.Column(db.Boolean, default=True, nullable=False, server_default="1")
    enable_warranty_tracking = db.Column(db.Boolean, default=True, nullable=False, server_default="1")
    enable_bank_reconciliation = db.Column(db.Boolean, default=True, nullable=False, server_default="1")
    enable_azad_platform = db.Column(db.Boolean, default=True, nullable=False, server_default="1")
    enable_maintenance = db.Column(db.Boolean, default=True, nullable=False, server_default="1")

    # Preferences - التفضيلات
    # NOTE: `context_aware_default_currency` already ends at
    # `get_system_default_currency()` -> `Config.DEFAULT_CURRENCY` ->
    # `FALLBACK_CURRENCY`, so no separate `Config.DEFAULT_CURRENCY` default is
    # needed; it additionally prefers the current request tenant, which a bare
    # column default must keep. The tenant-creation route requires an explicit
    # currency and never relies on this default.
    default_currency = db.Column(db.String(3), default=context_aware_default_currency)
    default_language = db.Column(db.String(10), default="ar")
    timezone = db.Column(db.String(50), default=FALLBACK_TIMEZONE)
    date_format = db.Column(db.String(20), default="%Y-%m-%d")
    time_format = db.Column(db.String(20), default="%H:%M")

    # Financial Settings - إعدادات مالية
    fiscal_year_start = db.Column(db.Integer, default=1)  # Month: 1-12
    enable_tax = db.Column(db.Boolean, default=True)
    default_tax_rate = db.Column(db.Numeric(5, 2), default=Decimal("5.00"))
    vat_country = db.Column(db.String(2), default=FALLBACK_VAT_COUNTRY)  # PS, IL, AE, ...

    # Dynamic Base Currency - العملة الأساسية الديناميكية للمستأجر
    base_currency = db.Column(db.String(3), default=FALLBACK_CURRENCY)  # ILS, AED, USD, JOD, etc.

    # Pricing Method - هل الأسعار تشمل الضريبة؟
    prices_include_vat = db.Column(db.Boolean, default=False, nullable=False)

    @property
    def get_base_currency(self):
        """Return the tenant's base currency.

        Single order, matching ``resolve_tenant_base_currency`` /
        ``get_tenant_base_currency``: ``base_currency`` -> ``default_currency``
        -> system default (``get_system_default_currency`` ->
        ``Config.DEFAULT_CURRENCY`` -> ``FALLBACK_CURRENCY``). Values are
        stripped before checking, so a blank/whitespace value is never returned.
        """
        from utils.currency_utils import get_system_default_currency

        for value in (self.base_currency, self.default_currency):
            if value is None:
                continue
            val = str(value).strip().upper()
            if val:
                return val
        return get_system_default_currency().strip().upper()

    def get_currency_for_display(self):
        """Return the currency symbol for the tenant's base currency."""
        from utils.currency_utils import get_currency_symbol

        return get_currency_symbol(self.get_base_currency)

    vat_number = db.Column(db.String(100))

    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    is_suspended = db.Column(db.Boolean, default=False, index=True)
    suspension_reason = db.Column(db.Text)

    # Meta
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True, index=True)

    created_by_user = db.relationship("User", foreign_keys=[created_by])

    def business_type_label(self, lang="ar"):
        from services.industry_service import BUSINESS_TYPE_LABELS

        code = self.business_type or "general"
        labels = BUSINESS_TYPE_LABELS.get(code)
        if not labels:
            return code
        ar, en = labels
        if lang == "both":
            return f"{ar} / {en}"
        if str(lang or "").lower().startswith("en"):
            return en
        return ar

    def __repr__(self):
        return f"<Tenant {self.name}>"

    def set_legal_name(self, name_ar=None, name_en=None) -> str:
        """Set the legal names and derive ``name`` from them.

        Three rules, shared by every write surface (company info, invoice
        profile, owner tenant edit): ``name`` is always derived, never assigned
        directly; the English legal name wins and Arabic is the fallback; and a
        blank submission keeps the current value so the non-null unique column
        is never erased by an emptied <input>.
        """
        if name_ar is not None:
            ar = str(name_ar).strip()
            if ar:
                self.name_ar = ar
        if name_en is not None:
            en = str(name_en).strip()
            if en:
                self.name_en = en
        self.name = (self.name_en or "").strip() or (self.name_ar or "").strip() or (self.name or "").strip()
        return self.name

    def set_logo(self, value) -> str | None:
        """Write the one canonical logo value and mirror it onto both columns.

        ``logo_url`` is the source of truth. ``logo_path`` used to keep an old
        asset while ``logo_url`` was updated elsewhere, and the print resolver
        prefers ``logo_path`` — so a document showed the stale logo. Both are
        written together here. http(s) URLs and already-validated relative
        upload paths are accepted; every other scheme is rejected.
        """
        from utils.invoice_profile import canonical_logo_value

        canonical = canonical_logo_value(value)
        self.logo_url = canonical
        self.logo_path = canonical
        return canonical

    @staticmethod
    def get_current(user=None):
        """Current tenant for branding/settings — never leaks another company to logged-in users.

        Pure query — memoization belongs in the service layer.
        Accepts optional user for tenant resolution.
        """
        return Tenant._get_current_uncached(user=user)

    @staticmethod
    def _get_current_uncached(user=None):
        """Current tenant for branding/settings — never leaks another company to logged-in users."""
        try:
            from utils.tenanting import get_active_tenant_id, is_platform_owner

            if user and getattr(user, "is_authenticated", False):
                active_tid = get_active_tenant_id(user)
                if active_tid:
                    tenant = Tenant.query.filter_by(id=int(active_tid), is_active=True).first()
                    if tenant:
                        return tenant
                if not is_platform_owner(user):
                    rel = getattr(user, "tenant", None)
                    if rel and getattr(rel, "is_active", False):
                        return rel
                    return None
            else:
                # No explicit user: callers such as format_currency(), the
                # WhatsApp upgrade link and print helpers ask for "the current
                # tenant" from inside a request. Without this fallback they
                # always got None and every amount they formatted silently used
                # the platform default currency instead of the tenant's own.
                request_tid = get_active_tenant_id(None)
                if request_tid:
                    tenant = Tenant.query.filter_by(id=int(request_tid), is_active=True).first()
                    if tenant:
                        return tenant
        except Exception:
            import logging

            logger = logging.getLogger("azad.security")
            logger.debug("Failed to resolve active tenant from user relationship", exc_info=True)

        import logging

        logger = logging.getLogger("azad.security")
        logger.warning("Tenant.get_current() returned None — unauthenticated or no active tenant resolved")
        return None

    @property
    def is_lifetime(self):
        return self.subscription_plan_duration == "lifetime"

    def is_subscription_active(self):
        if self.is_lifetime:
            return True
        end = self.subscription_end
        if end:
            if end.tzinfo is None:
                end = end.replace(tzinfo=UTC)
            return datetime.now(UTC) < end
        return True

    def get_remaining_days(self):
        if self.is_lifetime:
            return 9999
        end = self.subscription_end
        if end:
            if end.tzinfo is None:
                end = end.replace(tzinfo=UTC)
            delta = end - datetime.now(UTC)
            return max(0, delta.days)
        return 9999

    def get_subscription_duration_display(self, lang="ar"):
        labels = {"monthly": "شهري", "annual": "سنوي", "lifetime": "مدى الحياة", "trial": "تجريبي"}
        if lang == "en":
            labels = {"monthly": "Monthly", "annual": "Annual", "lifetime": "Lifetime", "trial": "Trial"}
        return labels.get(self.subscription_plan_duration, self.subscription_plan_duration)

    def extend_subscription(self, days: int) -> "Tenant":
        """Extend (or set, if unset) the subscription end date by ``days``.

        Pure ORM mutation — the caller must wrap this in an atomic transaction.
        A negative ``days`` value shortens the subscription.
        """
        from datetime import timedelta

        if days == 0:
            return self
        now = datetime.now(UTC)
        base = self.subscription_end
        if not isinstance(base, datetime):
            base = now
        else:
            if base.tzinfo is None:
                base = base.replace(tzinfo=UTC)
            if base < now:
                base = now
        self.subscription_end = base + timedelta(days=days)
        self.updated_at = now
        return self

    def set_subscription_end(self, end_value) -> "Tenant":
        """Set an explicit subscription end. ``end_value`` may be a datetime,
        ISO string, or None (clear). Pure ORM — caller wraps in a transaction.
        """
        if end_value is None or end_value == "":
            self.subscription_end = None
        elif isinstance(end_value, str):
            from datetime import datetime as _dt

            self.subscription_end = _dt.fromisoformat(end_value)
        else:
            self.subscription_end = end_value
        self.updated_at = datetime.now(UTC)
        return self

    def apply_subscription_plan(
        self,
        plan: str | None,
        duration: str | None = None,
        is_trial: bool | None = None,
    ) -> "Tenant":
        """Update the subscription plan label / duration / trial flag.

        Pure ORM — caller wraps in an atomic transaction.
        """
        if plan is not None:
            self.subscription_plan = plan
        if duration is not None:
            self.subscription_plan_duration = duration
        if is_trial is not None:
            self.is_trial = bool(is_trial)
        self.updated_at = datetime.now(UTC)
        return self

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "name_ar": self.name_ar,
            "slug": self.slug,
            "business_type": self.business_type,
            "country": self.country,
            "default_currency": self.default_currency,
            "is_active": self.is_active,
            "subscription_plan": self.subscription_plan,
            "subscription_plan_duration": self.subscription_plan_duration,
            "subscription_end": (self.subscription_end.isoformat() if self.subscription_end else None),
            "enable_auto_backup": self.enable_auto_backup,
            "is_trial": self.is_trial,
        }
