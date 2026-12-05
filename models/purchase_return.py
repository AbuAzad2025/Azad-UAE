from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.orm import Mapped, relationship

from extensions import db
from utils.currency_utils import context_aware_default_currency, convert_and_quantize_aed


class PurchaseReturn(db.Model):
    __tablename__ = "purchase_returns"
    __table_args__ = (
        db.UniqueConstraint(
            "tenant_id",
            "return_number",
            name="uq_purchase_returns_tenant_return_number",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    return_number = db.Column(db.String(50), nullable=False, index=True)

    purchase_id = db.Column(db.Integer, db.ForeignKey("purchases.id", ondelete="RESTRICT"), nullable=False, index=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id", ondelete="RESTRICT"), nullable=False, index=True)
    warehouse_id = db.Column(db.Integer, db.ForeignKey("warehouses.id", ondelete="RESTRICT"), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True)

    return_date = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    subtotal = db.Column(db.Numeric(15, 3), nullable=False, default=0)
    tax_amount = db.Column(db.Numeric(15, 3), default=0)
    total_amount = db.Column(db.Numeric(15, 3), nullable=False, default=0)

    currency = db.Column(db.String(3), default=context_aware_default_currency, nullable=False)
    base_currency = db.Column(db.String(3), default=context_aware_default_currency, nullable=False)
    exchange_rate = db.Column(db.Numeric(15, 6), default=1)
    amount_aed = db.Column(db.Numeric(15, 3), nullable=False, default=0)

    @property
    def base_amount(self):
        return self.amount_aed

    @base_amount.setter
    def base_amount(self, value):
        self.amount_aed = value

    reason = db.Column(db.String(500))
    notes = db.Column(db.Text)

    processed_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    purchase = db.relationship("Purchase", backref="returns")
    supplier = db.relationship("Supplier", backref="purchase_returns")
    warehouse = db.relationship("Warehouse", foreign_keys=[warehouse_id])
    branch = db.relationship("Branch", backref="purchase_returns", foreign_keys=[branch_id])
    user = db.relationship("User", foreign_keys=[processed_by])
    lines: Mapped[list["PurchaseReturnLine"]] = relationship(
        "PurchaseReturnLine",
        back_populates="purchase_return",
        lazy="joined",
        cascade="all, delete-orphan",
    )

    def calculate_totals(self, recalculate_tax: bool = True):
        """
        Calculate totals for the purchase return.

        Args:
            recalculate_tax: If True, recalculate tax and total based on tax_rate.
                           If False, preserve existing tax_amount and total_amount
                           (used when tax was calculated proportionally from the
                           original purchase and total is VAT-exclusive based).
        """
        self.subtotal = sum((Decimal(str(line.line_total)) for line in self.lines), Decimal("0"))

        # Calculate tax amount only if recalculate_tax is True or tax_amount not set
        if recalculate_tax or self.tax_amount is None:
            # PurchaseReturn has no persisted tax_rate column - the service
            # computes tax proportionally from the source purchase. Reading a
            # missing attribute here used to raise AttributeError on a plain
            # calculate_totals() call.
            tax_rate_decimal = Decimal(str(getattr(self, "tax_rate", 0) or 0))
            self.tax_amount = (self.subtotal * (tax_rate_decimal / Decimal("100"))).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
            self.total_amount = (self.subtotal + (self.tax_amount or Decimal("0"))).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
        # If recalculate_tax is False, preserve existing tax_amount and total_amount
        # (service already set total = inventory_credit (VAT-exclusive) + tax)

        from utils.currency_utils import resolve_tenant_base_currency

        base_currency = (resolve_tenant_base_currency(tenant_id=self.tenant_id) or "").strip().upper()
        self.base_currency = base_currency
        # A return always has a transaction currency. A missing rate is parity
        # only when transaction currency == base; invalid rate is rejected.
        txn_currency = (self.currency or "").strip().upper()
        # Centralized FX conversion — single source of truth (D08). Use the
        # original recorded rate; a missing/invalid rate is not silently 1.
        self.amount_aed = convert_and_quantize_aed(
            self.total_amount,
            txn_currency,
            self.exchange_rate,
            base_currency=base_currency,
            tenant_id=self.tenant_id,
        )


class PurchaseReturnLine(db.Model):
    __tablename__ = "purchase_return_lines"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    return_id = db.Column(
        db.Integer, db.ForeignKey("purchase_returns.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    purchase_line_id = db.Column(db.Integer, db.ForeignKey("purchase_lines.id", ondelete="RESTRICT"), index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False, index=True)

    quantity = db.Column(db.Numeric(15, 3), nullable=False)
    unit_cost = db.Column(db.Numeric(15, 3), nullable=False)
    line_total = db.Column(db.Numeric(15, 3), nullable=False)

    reason = db.Column(db.String(255))
    notes = db.Column(db.String(255))

    purchase_return = db.relationship("PurchaseReturn", back_populates="lines")
    purchase_line = db.relationship("PurchaseLine")
    product = db.relationship("Product")
