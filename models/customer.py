from datetime import UTC, datetime

from extensions import db
from utils.currency_utils import context_aware_default_currency


class Customer(db.Model):
    __tablename__ = "customers"

    __table_args__ = (
        db.Index("idx_customer_active_type", "tenant_id", "is_active", "customer_type"),
        db.Index("idx_customer_balance", "balance"),
        db.Index("idx_customers_tenant_name", "tenant_id", "name"),
        db.UniqueConstraint("tenant_id", "id", name="uq_customers_tenant_id"),
        db.UniqueConstraint("tenant_id", "email", name="uq_customers_tenant_email"),
        db.Index("ix_customers_tenant_created_at", "tenant_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    name = db.Column(db.String(200), nullable=False, index=True)
    name_ar = db.Column(db.String(200))

    customer_type = db.Column(db.String(20), nullable=False, default="regular", index=True)

    customer_classification = db.Column(db.String(20), default="regular", index=True)

    phone = db.Column(db.String(50))
    email = db.Column(db.String(120))
    address = db.Column(db.Text)
    tax_number = db.Column(db.String(50))
    country = db.Column(db.String(2))  # ISO country code for fiscal position matching
    fiscal_position_id = db.Column(
        db.Integer, db.ForeignKey("fiscal_positions.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    # Optional dual-role link: when this customer is a product-level partner
    # for the same human as a company-level Partner, point here so both
    # earnings (per-line commissions + profit distributions) report together.
    # Same-tenant enforced by PartnerService.link_product_partner.
    partner_id = db.Column(
        db.Integer,
        db.ForeignKey("partners.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    preferred_currency = db.Column(
        db.String(3), default=context_aware_default_currency
    )  # TODO: use Config.DEFAULT_CURRENCY

    credit_limit = db.Column(db.Numeric(15, 3), default=0)
    total_purchases = db.Column(db.Numeric(15, 3), default=0)

    # Customer balance (credit balance: positive = customer has credit with us, negative = customer owes us)
    balance = db.Column(db.Numeric(15, 3), default=0, nullable=False)

    notes = db.Column(db.Text)

    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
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

    sales = db.relationship("Sale", back_populates="customer", lazy="dynamic")
    receipts = db.relationship("Receipt", back_populates="customer", lazy="dynamic")
    tenant = db.relationship("Tenant", backref="customers", foreign_keys=[tenant_id])
    fiscal_position = db.relationship("FiscalPosition", foreign_keys=[fiscal_position_id])
    partner_profile = db.relationship("Partner", foreign_keys=[partner_id])

    def __repr__(self):
        return f"<Customer {self.name}>"

    def get_balance_aed(self):
        # الرصيد التراكمي الرسمي بالدرهم
        from decimal import Decimal

        return Decimal(str(self.balance or 0))

    def get_balance_base(self):
        """Alias for get_balance_aed — returns balance in tenant base currency."""
        return self.get_balance_aed()

    # دوال مساعدة لتحديث الرصيد بشكل تراكمي وسريع
    # الدلالة: موجب = رصيد/ائتمان للعميل، سالب = ذمة على العميل
    #
    # These were previously a plain read-modify-write on `self.balance`, so two
    # concurrent sales for the same customer both read the same opening
    # balance and both wrote the decremented value - one transaction's
    # receivable was lost and the AR sub-ledger disagreed with the GL
    # permanently. The lock lives here rather than at each of the ~20 call
    # sites so no caller can forget it.
    def _locked(self):
        # A transient instance has no row yet, so there is nothing for another
        # transaction to be holding: no lock is needed and none is possible.
        if self.id is None:
            return self
        from utils.db_safety import lock_row_for_update

        return lock_row_for_update(type(self), self.id, label=f"Customer({self.id})")

    def apply_sale(self, amount_aed):
        """فاتورة بيع: العميل يدين لنا أكثر -> الرصيد ينقص (أكثر سالباً)."""
        from decimal import Decimal

        self._locked()
        self.balance = (self.balance or Decimal("0")) - Decimal(str(amount_aed or 0))

    def apply_receipt(self, amount_aed):
        """سند قبض: العميل يدفع لنا -> الرصيد يزيد (أكثر موجبة)."""
        from decimal import Decimal

        self._locked()
        self.balance = (self.balance or Decimal("0")) + Decimal(str(amount_aed or 0))

    def apply_return(self, amount_aed):
        """مرتجع مبيعات: العميل يحصل ائتمان -> الرصيد يزيد (أكثر موجبة)."""
        from decimal import Decimal

        self._locked()
        self.balance = (self.balance or Decimal("0")) + Decimal(str(amount_aed or 0))

    def adjust_balance(self, delta_aed):
        """تعديل الرصيد: delta موجب = زيادة رصيد العميل، delta سالب = زيادة ذمته."""
        from decimal import Decimal

        self._locked()
        self.balance = (self.balance or Decimal("0")) + Decimal(str(delta_aed or 0))

    def set_balance(self, new_balance_aed):
        """تعيين رصيد العميل مباشرة (لعمليات التصحيح/الإدارة)."""
        from decimal import Decimal

        self._locked()
        self.balance = Decimal(str(new_balance_aed or 0))

    def get_display_name(self, lang="ar"):
        if lang == "ar" and self.name_ar:
            return self.name_ar
        return self.name

    def get_type_display(self, lang="ar"):
        types = {
            "regular": {"ar": "عادي", "en": "Regular"},
            "merchant": {"ar": "تاجر", "en": "Merchant"},
            "partner": {"ar": "شريك", "en": "Partner"},
        }
        return types.get(self.customer_type, {}).get(lang, self.customer_type)

    def get_classification_display(self, lang="ar"):
        classifications = {
            "vip": {"ar": "VIP - عميل مميز", "en": "VIP"},
            "premium": {"ar": "ممتاز", "en": "Premium"},
            "regular": {"ar": "عادي", "en": "Regular"},
            "inactive": {"ar": "غير نشط", "en": "Inactive"},
        }
        return classifications.get(self.customer_classification, {}).get(lang, self.customer_classification)

    def update_classification(self):
        from decimal import Decimal

        total = self.total_purchases or Decimal("0")

        if total >= Decimal("100000"):
            self.customer_classification = "vip"
        elif total >= Decimal("50000"):
            self.customer_classification = "premium"
        else:
            self.customer_classification = "regular"

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "name_ar": self.name_ar,
            "customer_type": self.customer_type,
            "customer_classification": self.customer_classification,
            "phone": self.phone,
            "email": self.email,
            "balance": float(self.get_balance_aed()),
            "balance_aed": float(self.get_balance_aed()),
            "total_purchases": float(self.total_purchases or 0),
            "is_active": self.is_active,
            "tenant_id": getattr(self, "tenant_id", None),
            "branch_id": getattr(self, "branch_id", None),
        }
