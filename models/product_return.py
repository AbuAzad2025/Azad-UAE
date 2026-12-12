from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.orm import Mapped, relationship

from extensions import db
from utils.currency_utils import context_aware_default_currency, convert_and_quantize_aed


class ProductReturn(db.Model):
    __tablename__ = "product_returns"
    __table_args__ = (
        db.UniqueConstraint("tenant_id", "return_number", name="uq_product_returns_tenant_return_number"),
        db.UniqueConstraint("tenant_id", "id", name="uq_product_returns_tenant_id"),
        db.Index("ix_product_returns_tenant_status", "tenant_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    return_number = db.Column(db.String(50), nullable=False, index=True)

    sale_id = db.Column(db.Integer, db.ForeignKey("sales.id", ondelete="RESTRICT"), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True)
    # â”€â”€ Credit Note linkage â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
    # When a return is created as a formal reversal of an invoice,
    # this FK links back to the original invoice for audit traceability.
    reverses_invoice_id = db.Column(
        db.Integer, db.ForeignKey("sales.id", ondelete="RESTRICT"), nullable=True, index=True
    )

    return_date = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    total_amount = db.Column(db.Numeric(15, 3), nullable=False)
    refund_amount = db.Column(db.Numeric(15, 3), default=0)

    currency = db.Column(
        db.String(3), default=context_aware_default_currency, nullable=False
    )  # TODO: use Config.DEFAULT_CURRENCY
    exchange_rate = db.Column(db.Numeric(15, 6), default=1)
    base_currency = db.Column(db.String(3), default=context_aware_default_currency, nullable=False)
    amount_aed = db.Column(db.Numeric(15, 3), nullable=False)

    # Alias for unified currency handling
    @property
    def base_amount(self):
        return self.amount_aed

    @base_amount.setter
    def base_amount(self, value):
        self.amount_aed = value

    return_reason = db.Column(db.String(255))

    @property
    def base_currency_display(self):
        """Alias for templates."""
        return self.base_currency

    status = db.Column(db.String(20), default="pending", index=True)

    notes = db.Column(db.Text)

    processed_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    sale = db.relationship("Sale", backref="returns", foreign_keys=[sale_id])
    customer = db.relationship("Customer", backref="returns")
    branch = db.relationship("Branch", backref="returns", foreign_keys=[branch_id])
    user = db.relationship("User", foreign_keys=[processed_by])
    lines: Mapped[list["ProductReturnLine"]] = relationship(
        "ProductReturnLine",
        back_populates="product_return",
        lazy="joined",
        cascade="all, delete-orphan",
    )
    tenant = db.relationship("Tenant", backref="product_returns", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<ProductReturn {self.return_number}>"

    def calculate_totals(self):
        """Calculate return totals with proper decimal precision."""
        self.total_amount = sum((Decimal(str(line.line_total)) for line in self.lines), Decimal("0"))
        # An explicit zero refund is a real refund decision (e.g. a full
        # manual write-off); only a missing value falls back to the lines.
        refund_value = self.refund_amount if self.refund_amount is not None else self.total_amount
        refund = Decimal(str(refund_value if refund_value is not None else 0))
        from utils.currency_utils import resolve_tenant_base_currency

        base_currency = (
            (self.base_currency or resolve_tenant_base_currency(tenant_id=self.tenant_id) or "").strip().upper()
        )
        # A return always has a transaction currency. A missing rate is parity
        # only when transaction currency == base; invalid rate is rejected.
        txn_currency = (self.currency or "").strip().upper()
        # Centralized FX conversion — single source of truth (D08). Use the
        # original recorded rate; a missing/invalid rate is not silently 1.
        self.amount_aed = convert_and_quantize_aed(
            refund,
            txn_currency,
            self.exchange_rate,
            base_currency=base_currency,
            tenant_id=self.tenant_id,
        )


class ProductReturnLine(db.Model):
    __tablename__ = "product_return_lines"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    return_id = db.Column(
        db.Integer, db.ForeignKey("product_returns.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    sale_line_id = db.Column(db.Integer, db.ForeignKey("sale_lines.id", ondelete="RESTRICT"), index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False, index=True)

    quantity = db.Column(db.Numeric(15, 3), nullable=False)
    unit_price = db.Column(db.Numeric(15, 3), nullable=False)
    line_total = db.Column(db.Numeric(15, 3), nullable=False)

    condition = db.Column(db.String(50))
    notes = db.Column(db.String(255))

    product_return = db.relationship("ProductReturn", back_populates="lines")
    sale_line = db.relationship("SaleLine")
    product = db.relationship("Product")
    tenant = db.relationship("Tenant", backref="product_return_lines", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<ProductReturnLine {self.product_id} x {self.quantity}>"
