"""
Package model for system packages
"""

from datetime import UTC, datetime

from extensions import db


def _utc_now():
    return datetime.now(UTC)


# Limit columns copied from a package onto the tenant on activation / plan sync.
TENANT_LIMIT_COLUMNS = (
    "max_users",
    "max_branches",
    "max_products",
    "max_customers",
    "max_suppliers",
    "max_warehouses",
    "max_storage_mb",
    "max_invoices_per_month",
    "max_sales_per_month",
)

# Feature-flag columns shared by Package and Tenant (same name on both).
TENANT_FLAG_COLUMNS = (
    "enable_payroll",
    "enable_expenses",
    "enable_cheques",
    "enable_reports",
    "enable_ai",
    "enable_store",
    "enable_gl",
    "enable_api",
    "enable_maintenance",
    "enable_partners",
    "enable_campaigns",
    "enable_warranty_tracking",
    "enable_fixed_assets",
    "enable_shipments",
    "allow_custom_integrations",
)


class Package(db.Model):
    """Package model for system subscription packages"""

    __tablename__ = "packages"
    id = db.Column(db.Integer, primary_key=True)
    name_ar = db.Column(db.String(100), nullable=False)  # اسم الباقة بالعربية
    name_en = db.Column(db.String(100), nullable=False)  # اسم الباقة بالإنجليزية
    slug = db.Column(db.String(50), unique=True, nullable=False)  # للرابط
    icon = db.Column(db.String(50), default="📦")  # أيقونة الباقة
    price = db.Column(db.Numeric(14, 3), nullable=False)  # السعر بالدولار
    currency = db.Column(db.String(10), default="USD")

    # وصف الباقة
    description_ar = db.Column(db.Text)
    description_en = db.Column(db.Text)

    # الميزات (JSON array) — marketing display text for the pricing page only.
    # Enforcement comes from the explicit limit/flag columns below.
    features = db.Column(db.JSON, default=list)  # قائمة بالميزات

    # الإعدادات
    is_active = db.Column(db.Boolean, default=True, index=True)  # هل الباقة نشطة
    is_featured = db.Column(db.Boolean, default=False)  # باقة مميزة
    badge_text = db.Column(db.String(50))  # نص الشارة (مثل: الأكثر شعبية)
    badge_color = db.Column(db.String(20), default="primary")  # لون الشارة

    # الترتيب والأولوية
    sort_order = db.Column(db.Integer, default=0)  # ترتيب العرض

    # مدة الدعم الفني
    support_duration_months = db.Column(db.Integer, default=3)

    # الصلاحيات والحدود
    tier_level = db.Column(db.Integer, default=10)  # basic=10, pro=20, enterprise=30
    max_users = db.Column(db.Integer)  # عدد المستخدمين (-1 = غير محدود)
    max_branches = db.Column(db.Integer)  # عدد الفروع (-1 = غير محدود)
    max_products = db.Column(db.Integer)
    max_customers = db.Column(db.Integer)
    max_suppliers = db.Column(db.Integer)
    max_warehouses = db.Column(db.Integer)
    max_storage_mb = db.Column(db.Integer)
    max_invoices_per_month = db.Column(db.Integer)
    max_sales_per_month = db.Column(db.Integer)
    has_ai = db.Column(db.Boolean, default=False)  # ذكاء اصطناعي
    # Display/quote metadata only. These legacy `has_*` columns (except has_ai
    # and has_pos, which map to real tenant flags) are returned by to_dict for
    # the pricing page and activation snapshot but are NOT copied to Tenant and
    # are NOT enforced by any route. Do not add Tenant columns or migrations for
    # them: there is no active whatsapp/training/priority-support entitlement
    # subsystem in the codebase. `has_advanced_reports` is likewise metadata —
    # advanced ledger routes are gated by `enable_gl`, not by this column.
    has_whatsapp = db.Column(db.Boolean, default=False)
    has_pos = db.Column(db.Boolean, default=False)  # نقاط البيع — copied to Tenant.enable_pos
    has_advanced_reports = db.Column(db.Boolean, default=False)
    has_customization = db.Column(db.Boolean, default=False)
    has_training = db.Column(db.Boolean, default=False)
    has_priority_support = db.Column(db.Boolean, default=False)

    # Feature flags copied to the tenant on activation
    enable_payroll = db.Column(db.Boolean, default=False)
    enable_expenses = db.Column(db.Boolean, default=True)
    enable_cheques = db.Column(db.Boolean, default=True)
    enable_reports = db.Column(db.Boolean, default=True)
    enable_ai = db.Column(db.Boolean, default=False)
    enable_store = db.Column(db.Boolean, default=False)
    enable_gl = db.Column(db.Boolean, default=True)
    enable_api = db.Column(db.Boolean, default=False)
    # Module entitlements that are enforced in production code and were
    # previously tenant-only switches, so no package could grant or withhold
    # them. Same names on Package and Tenant; copied by apply_to_tenant().
    enable_maintenance = db.Column(db.Boolean, default=False)
    enable_partners = db.Column(db.Boolean, default=False)
    enable_campaigns = db.Column(db.Boolean, default=False)
    enable_warranty_tracking = db.Column(db.Boolean, default=False)
    enable_fixed_assets = db.Column(db.Boolean, default=False)
    enable_shipments = db.Column(db.Boolean, default=True)
    allow_custom_integrations = db.Column(db.Boolean, default=False)

    created_at = db.Column(db.DateTime(timezone=True), default=_utc_now, index=True)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)

    def __repr__(self):
        return f"<Package {self.name_ar}>"

    def apply_to_tenant(self, tenant):
        """Copy this package's limits + feature flags onto a tenant.

        Pure ORM — the caller wraps in an atomic transaction. ``None`` package
        limits/flags keep the tenant's current value (manual overrides survive
        when the package leaves a dimension unconfigured).

        Feature flags are copied exactly as declared on the package: the
        owner-panel checkboxes and the seeded template are the single source
        of truth. A tier map used to silently override values that happened to
        equal a column default (e.g. pro's ``enable_ai=False`` became ``True``),
        which made the UI promise disagree with the enforced backend state.
        """
        # ‑‑‑ limits (unchanged)
        for col in TENANT_LIMIT_COLUMNS:
            value = getattr(self, col, None)
            if value is not None:
                setattr(tenant, col, value)

        # ‑‑ feature flags (exact copy: UI and template agree with enforcement)
        for col in TENANT_FLAG_COLUMNS:
            value = getattr(self, col, None)
            if value is not None:
                setattr(tenant, col, bool(value))

        # POS is set from the explicit has_pos field; every other entitlement
        # above is copied exactly. Legacy has_* fields are display metadata
        # only and must not silently override a checkbox the owner set.
        tenant.enable_pos = bool(self.has_pos)
        return tenant

    def to_dict(self):
        """Convert package to dictionary"""
        return {
            "id": self.id,
            "name_ar": self.name_ar,
            "name_en": self.name_en,
            "slug": self.slug,
            "icon": self.icon,
            "price": float(self.price) if self.price is not None else None,
            "currency": self.currency,
            "description_ar": self.description_ar,
            "description_en": self.description_en,
            "features": self.features,
            "is_active": self.is_active,
            "is_featured": self.is_featured,
            "badge_text": self.badge_text,
            "badge_color": self.badge_color,
            "sort_order": self.sort_order,
            "support_duration_months": self.support_duration_months,
            "max_users": self.max_users,
            "max_branches": self.max_branches,
            "max_products": self.max_products,
            "max_customers": self.max_customers,
            "max_suppliers": self.max_suppliers,
            "max_warehouses": self.max_warehouses,
            "max_storage_mb": self.max_storage_mb,
            "max_invoices_per_month": self.max_invoices_per_month,
            "max_sales_per_month": self.max_sales_per_month,
            "tier_level": self.tier_level,
            "has_ai": self.has_ai,
            "has_whatsapp": self.has_whatsapp,
            "has_pos": self.has_pos,
            "has_advanced_reports": self.has_advanced_reports,
            "has_customization": self.has_customization,
            "has_training": self.has_training,
            "has_priority_support": self.has_priority_support,
            "enable_payroll": self.enable_payroll,
            "enable_expenses": self.enable_expenses,
            "enable_cheques": self.enable_cheques,
            "enable_reports": self.enable_reports,
            "enable_ai": self.enable_ai,
            "enable_store": self.enable_store,
            "enable_gl": self.enable_gl,
            "enable_api": self.enable_api,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class PackagePurchase(db.Model):
    """Model for package purchases"""

    __tablename__ = "package_purchases"
    __table_args__ = (
        db.Index("ix_package_purchases_tenant_created_at", "tenant_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    package_id = db.Column(db.Integer, db.ForeignKey("packages.id", ondelete="RESTRICT"), nullable=False, index=True)

    # بيانات المشتري
    customer_name = db.Column(db.String(200), nullable=False)
    customer_email = db.Column(db.String(200), nullable=False)
    customer_phone = db.Column(db.String(50))
    company_name = db.Column(db.String(200))

    # بيانات الدفع
    payment_method = db.Column(db.String(50), nullable=False)  # crypto, card, paypal, bank
    payment_status = db.Column(db.String(50), default="pending")  # pending, completed, failed, refunded
    amount_paid = db.Column(db.Numeric(14, 3), nullable=False)
    currency = db.Column(db.String(10), default="USD")

    # معلومات إضافية للدفع
    transaction_id = db.Column(db.String(200))
    payment_details = db.Column(db.JSON)  # تفاصيل إضافية

    # الحالة
    activation_status = db.Column(db.String(50), default="pending")  # pending, activated, expired
    activation_date = db.Column(db.DateTime(timezone=True))
    expiry_date = db.Column(db.DateTime(timezone=True))

    # ملاحظات
    notes = db.Column(db.Text)

    # ربط العملية المالية بالمستأجر
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=True)

    created_at = db.Column(db.DateTime(timezone=True), default=_utc_now, index=True)
    updated_at = db.Column(db.DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)

    # العلاقات
    package = db.relationship("Package", backref="purchases")
    tenant = db.relationship("Tenant", backref="package_purchases")

    @property
    def gateway_status(self):
        """Signed gateway status carried in ``payment_details`` (no new column)."""
        details = self.payment_details or {}
        return details.get("gateway_status")

    @gateway_status.setter
    def gateway_status(self, value):
        details = dict(self.payment_details or {})
        details["gateway_status"] = value
        self.payment_details = details

    @property
    def duration_type(self):
        """Buyer's chosen billing term, also carried in ``payment_details``."""
        details = self.payment_details or {}
        return details.get("duration_type")

    def __repr__(self):
        return f"<PackagePurchase {self.customer_email} - {self.package.name_ar if self.package else 'N/A'}>"

    def to_dict(self):
        """Convert purchase to dictionary"""
        return {
            "id": self.id,
            "package_id": self.package_id,
            "tenant_id": self.tenant_id,
            "package_name": self.package.name_ar if self.package else None,
            "customer_name": self.customer_name,
            "customer_email": self.customer_email,
            "customer_phone": self.customer_phone,
            "company_name": self.company_name,
            "payment_method": self.payment_method,
            "payment_status": self.payment_status,
            "amount_paid": float(self.amount_paid) if self.amount_paid is not None else None,
            "currency": self.currency,
            "transaction_id": self.transaction_id,
            "activation_status": self.activation_status,
            "activation_date": (self.activation_date.isoformat() if self.activation_date else None),
            "expiry_date": self.expiry_date.isoformat() if self.expiry_date else None,
            "notes": self.notes,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
