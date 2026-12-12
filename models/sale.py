from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING

from sqlalchemy.orm import Mapped, relationship

from extensions import db
from utils.currency_utils import context_aware_default_currency

if TYPE_CHECKING:
    from models.branch import Branch
    from models.customer import Customer
    from models.payment import Payment
    from models.user import User


"""Sale and SaleLine models.

ARCHITECTURE NOTE: USER IDENTITY FIELDS IN SALE
================================================
Sale tracks user identity using distinct fields:

  seller_id (mandatory):  The system user who created/closed this sale.
                          Single source of truth for ownership, branch_scope,
                          tenant isolation and audit. Always = current_user.id.
                          Use: Sale.seller → User.

  sales_rep_id (optional FK):  Sales representative for commission. May be
                          same as seller_id or different. NULL → commission
                          attributed to seller_id.
                          Use: Sale.sales_rep → User.

  sales_rep_name (optional text):  Free-text rep name when no User account
                          exists (external agent). If both sales_rep_id and
                          sales_rep_name are NULL, the rep is the seller.

  Ownership and permissions ALWAYS use seller_id. Commission logic uses
  effective_rep = sales_rep_id or sales_rep_name or seller_id.
"""

# Money is stored to three decimals; a payment is settled within a mill.
_PAYMENT_TOLERANCE = Decimal("0.001")


class Sale(db.Model):
    __tablename__ = "sales"

    __table_args__ = (
        db.UniqueConstraint("tenant_id", "sale_number", name="uq_sales_tenant_sale_number"),
        db.Index("idx_sale_customer_date", "tenant_id", "customer_id", "sale_date"),
        db.Index("idx_sale_status_date", "tenant_id", "status", "sale_date"),
        db.Index("idx_sale_payment_status", "tenant_id", "payment_status", "customer_id"),
        db.Index("idx_sales_tenant_date", "tenant_id", "sale_date"),
        db.UniqueConstraint("tenant_id", "id", name="uq_sales_tenant_id"),
        db.Index("ix_sales_tenant_created_at", "tenant_id", "created_at"),
        db.Index("idx_sales_tenant_pos_session", "tenant_id", "pos_session_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    sale_number = db.Column(db.String(50), nullable=False, index=True)

    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False, index=True)
    seller_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    sales_rep_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    sales_rep_name = db.Column(db.String(200), nullable=True)
    warehouse_id = db.Column(db.Integer, db.ForeignKey("warehouses.id", ondelete="RESTRICT"), nullable=True, index=True)
    branch_id = db.Column(
        db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True
    )  # New Branch ID

    sale_date = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    subtotal = db.Column(db.Numeric(15, 3), default=0)
    discount_amount = db.Column(db.Numeric(15, 3), default=0)
    # Auto-applied promotional discount (Phase 1 promotion engine).
    # Recorded distinctly from the manual discount_amount so GL can post it
    # to CAMPAIGN_DISCOUNT_EXPENSE instead of SALES_DISCOUNT.
    promotion_discount_amount = db.Column(db.Numeric(15, 3), default=0)
    shipping_cost = db.Column(db.Numeric(15, 3), default=0)
    tax_rate = db.Column(db.Numeric(5, 2), default=0)
    tax_amount = db.Column(db.Numeric(15, 3), default=0)
    taxable_amount = db.Column(db.Numeric(15, 3), default=0)
    total_amount = db.Column(db.Numeric(15, 3), nullable=False)

    amount = db.Column(db.Numeric(15, 3), nullable=False)
    paid_amount = db.Column(db.Numeric(15, 3), default=0)
    balance_due = db.Column(db.Numeric(15, 3), default=0)

    currency = db.Column(db.String(3), default=context_aware_default_currency, nullable=False)
    exchange_rate = db.Column(db.Numeric(15, 6), default=1)
    # Provenance of the rate: online_api / user_manual / parity / document_fixed ...
    rate_source = db.Column(db.String(30), nullable=True)
    rate_fetched_at = db.Column(db.DateTime(timezone=True), nullable=True)
    base_currency = db.Column(db.String(3), default=context_aware_default_currency, nullable=False)
    amount_aed = db.Column(db.Numeric(15, 3), nullable=False)
    paid_amount_aed = db.Column(db.Numeric(15, 3), default=0)

    # Pricing Method - هل الأسعار تشمل الضريبة؟
    prices_include_vat = db.Column(db.Boolean, default=False, nullable=False)

    @property
    def amount_base(self):
        return self.amount_aed

    @amount_base.setter
    def amount_base(self, value):
        self.amount_aed = value

    @property
    def paid_amount_base(self):
        return self.paid_amount_aed

    @paid_amount_base.setter
    def paid_amount_base(self, value):
        self.paid_amount_aed = value

    @property
    def base_amount(self):
        return self.amount_aed

    @base_amount.setter
    def base_amount(self, value):
        self.amount_aed = value

    @property
    def base_currency_for_display(self):
        """Return the base currency this transaction's amounts are stored in."""
        return self.base_currency or self.currency

    @property
    def balance_due_base(self):
        return self.balance_due

    @property
    def balance_due_aed(self):
        """Alias: balance_due is always in base currency."""
        return self.balance_due

    @property
    def base_currency_display(self):
        """Alias for templates."""
        return self.base_currency

    payment_status = db.Column(db.String(20), default="unpaid", index=True)
    status = db.Column(db.String(20), default="confirmed", index=True)
    source = db.Column(db.String(30), default="internal", nullable=False, index=True)
    checkout_payment_method = db.Column(db.String(50), nullable=True, index=True)
    checkout_gateway_ref = db.Column(db.String(120), nullable=True)
    coupon_code = db.Column(db.String(50), nullable=True)
    pos_session_id = db.Column(
        db.Integer, db.ForeignKey("pos_sessions.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    order_type = db.Column(db.String(20), nullable=True, index=True)
    table_id = db.Column(db.Integer, db.ForeignKey("pos_tables.id", ondelete="RESTRICT"), nullable=True, index=True)
    shipment_id = db.Column(db.Integer, db.ForeignKey("shipments.id", ondelete="SET NULL"), nullable=True, index=True)

    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)

    notes = db.Column(db.Text)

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

    customer: Mapped["Customer"] = relationship("Customer", back_populates="sales")
    seller: Mapped["User"] = relationship("User", back_populates="sales", foreign_keys=[seller_id])
    sales_rep = db.relationship("User", foreign_keys=[sales_rep_id])

    @property
    def effective_rep_id(self):
        """Commission rep: sales_rep_id if set, else seller_id."""
        return self.sales_rep_id if self.sales_rep_id is not None else self.seller_id

    @property
    def effective_rep_name(self):
        """Display name for rep: sales_rep_name > sales_rep.full_name > seller.full_name."""
        if self.sales_rep_name:
            return self.sales_rep_name
        if self.sales_rep:
            return (
                self.sales_rep.get_display_name()
                if hasattr(self.sales_rep, "get_display_name")
                else self.sales_rep.username
            )
        if self.seller:
            return self.seller.get_display_name() if hasattr(self.seller, "get_display_name") else self.seller.username
        return None

    warehouse = db.relationship("Warehouse", foreign_keys=[warehouse_id])
    branch: Mapped["Branch | None"] = relationship("Branch", backref="sales", foreign_keys=[branch_id])
    shipment = db.relationship("Shipment", foreign_keys=[shipment_id])
    lines: Mapped[list["SaleLine"]] = relationship("SaleLine", back_populates="sale", lazy="joined")
    payments: Mapped[list["Payment"]] = relationship("Payment", back_populates="sale", lazy="dynamic")
    tenant = db.relationship("Tenant", backref="sales", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<Sale {self.sale_number}>"

    def calculate_totals(self):
        """
        Calculate all financial totals with proper decimal precision
        Ensures accurate financial calculations with rounding
        Supports both VAT-inclusive and VAT-exclusive pricing.
        """
        # Calculate subtotal from all lines - ensure Decimal type
        self.subtotal = sum((Decimal(str(line.line_total)) for line in self.lines), Decimal("0"))

        # Ensure all amounts are Decimal
        discount = Decimal(str(self.discount_amount)) if self.discount_amount else Decimal("0")
        promo_discount = (
            Decimal(str(self.promotion_discount_amount)) if self.promotion_discount_amount else Decimal("0")
        )
        shipping = Decimal(str(self.shipping_cost)) if self.shipping_cost else Decimal("0")

        # Per-line VAT categories (standard / zero / exempt) — the single
        # implementation is shared with the basket preview, so the buyer and
        # the books always agree. Zero/exempt lines only differ from standard
        # when the tenant enabled tax categories.
        from utils.tax_categories import compute_amounts

        taxable_base, tax_amount, total_before_extras, after_discount = compute_amounts(
            self.lines,
            tax_rate=self.tax_rate,
            discount_amount=discount,
            promotion_discount=promo_discount,
            shipping_cost=shipping,
            prices_include_vat=self.prices_include_vat,
            tenant_id=self.tenant_id,
        )
        self.tax_amount = tax_amount
        self.total_amount = total_before_extras
        taxable_amount = taxable_base

        self.taxable_amount = taxable_amount

        # Ensure amount in invoice currency matches total_amount
        self.amount = self.total_amount

        # Resolve tenant base currency dynamically and store it at transaction time
        from utils.currency_utils import resolve_tenant_base_currency

        base_currency = resolve_tenant_base_currency(tenant_id=self.tenant_id)
        self.base_currency = base_currency

        # Centralized FX conversion — single source of truth (D08)
        from utils.currency_utils import convert_and_quantize_aed

        self.amount_aed = convert_and_quantize_aed(
            self.total_amount,
            self.currency,
            self.exchange_rate,
            base_currency=base_currency,
            tenant_id=self.tenant_id,
        )

        # Calculate paid amount in tenant base currency
        paid_foreign = Decimal(str(self.paid_amount)) if self.paid_amount else Decimal("0")
        self.paid_amount_aed = convert_and_quantize_aed(
            paid_foreign,
            self.currency,
            self.exchange_rate,
            base_currency=base_currency,
            tenant_id=self.tenant_id,
        )

        # Calculate balance and status using the centralized logic. Totals
        # calculation never posts to the ledger; settlement does that itself.
        self.recalculate_payment_status(post_settlement_adjustments=False)

    def _post_settlement_residual(self, residual):
        """Clear a sub-tolerance balance inside the caller's transaction.

        A fraction of a mill cannot be left as an open receivable on a paid
        invoice: it would keep the sale in the FX revaluation population for
        ever. A positive residue is written off as a miscellaneous expense; a
        negative one is booked as a customer prepayment (suspense liability).
        Both legs are balanced and use the sale's own branch and tenant.
        """
        from services.gl_posting import post_or_fail
        from services.gl_service import GLService
        from utils.gl_reference_types import GLRef

        amount = abs(residual).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if amount <= Decimal("0"):
            return
        receivable = GLService.get_customer_credit_account(
            self.customer,
            branch_id=self.branch_id,
            tenant_id=self.tenant_id,
        )
        if residual > 0:
            lines = [
                {
                    "account": GLService.get_account_code_for_concept(
                        "MISC_EXPENSE", branch_id=self.branch_id, tenant_id=self.tenant_id
                    ),
                    "concept_code": "MISC_EXPENSE",
                    "debit": amount,
                    "credit": Decimal("0"),
                    "description": f"Write-off settlement residual — Sale #{self.sale_number}",
                },
                {
                    "account": receivable,
                    "concept_code": GLService.get_customer_credit_concept(self.customer),
                    "debit": Decimal("0"),
                    "credit": amount,
                    "description": f"Write-off settlement residual — Sale #{self.sale_number}",
                },
            ]
        else:
            lines = [
                {
                    "account": receivable,
                    "concept_code": GLService.get_customer_credit_concept(self.customer),
                    "debit": amount,
                    "credit": Decimal("0"),
                    "description": f"Prepayment settlement residual — Sale #{self.sale_number}",
                },
                {
                    "account": GLService.get_account_code_for_concept(
                        "SUSPENSE", branch_id=self.branch_id, tenant_id=self.tenant_id
                    ),
                    "concept_code": "SUSPENSE",
                    "debit": Decimal("0"),
                    "credit": amount,
                    "description": f"Prepayment settlement residual — Sale #{self.sale_number}",
                },
            ]
        with db.session.begin_nested():
            post_or_fail(
                lines,
                description=f"Settlement residual — Sale #{self.sale_number}",
                reference_type=GLRef.SALE,
                reference_id=self.id,
                date=datetime.now(UTC),
                tenant_id=self.tenant_id,
                branch_id=self.branch_id,
                idempotency_key=f"sale-rounding:{self.tenant_id}:{self.id}",
            )
            db.session.flush()

    @staticmethod
    def _require_finite_decimal(value, field: str) -> Decimal:
        """Convert to Decimal and require a finite value; never silently zero."""
        try:
            d = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"Invalid financial value for {field}: {value!r}") from exc
        if not d.is_finite():
            raise ValueError(f"Non-finite financial value for {field}: {value!r}")
        return d

    def _resolve_paid_amount_rate(self) -> Decimal:
        """Return the positive, finite FX rate for `paid_amount` reconstruction.

        `paid_amount_aed` is in base; `paid_amount` in transaction currency.
        For a base-currency sale no conversion is needed but a provided rate,
        if any, must still be valid. A missing rate may default to parity
        ONLY when transaction currency == base. An invalid/non-positive/
        non-finite rate raises ValueError (never silently becomes 1).
        """
        base_code = (self.base_currency or "").strip().upper()
        txn_code = (self.currency or "").strip().upper()

        raw = self.exchange_rate
        same_currency = txn_code == base_code

        if raw is None or str(raw).strip() == "":
            if same_currency:
                return Decimal("1")
            raise ValueError(
                "Missing exchange rate for foreign-currency sale; "
                "cannot reconstruct paid_amount without a positive rate."
            )

        try:
            ex = Decimal(str(raw))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"Invalid exchange rate for sale: {raw!r}") from exc
        if not ex.is_finite():
            raise ValueError(f"Invalid exchange rate for sale (non-finite): {raw!r}")
        if ex <= Decimal("0"):
            raise ValueError(f"Invalid exchange rate for sale (non-positive): {raw!r}")
        return ex

    def recalculate_payment_status(self, *, post_settlement_adjustments: bool = True):
        """
        Recalculate payment status based on CONFIRMED payments, PENDING CHEQUES, and APPROVED returns
        المعالجة المحاسبية الذكية: خصم المرتجعات من المبلغ المستحق
        States: unpaid, partial, pending_cheque, paid, cancelled

        ``post_settlement_adjustments`` is False for pure total recalculation
        (``calculate_totals``): that method must not post to the ledger. The
        settlement flows call this directly and keep the default, so the
        residual write-off and the unrealized-FX unwind still happen exactly
        once, at settlement.
        """
        if getattr(self, "status", None) == "cancelled":
            # A cancelled invoice has no payment status to recalculate. The
            # cancel flow reverses every GL leg first and then asks for this;
            # re-deriving "partial" from now-rejected payments would flag a
            # cancelled sale as still owing money.
            self.payment_status = "cancelled"
            return

        # 1. Calculate Returns Total
        returns_total_aed = Decimal("0")
        if hasattr(self, "returns"):
            for ret in self.returns:
                if getattr(ret, "status", "approved") in ["approved", "completed"]:
                    returns_total_aed += Sale._require_finite_decimal(ret.amount_aed, "return.amount_aed")

        # 2. Calculate Confirmed Payments
        total_confirmed_paid_aed = Decimal("0")
        total_pending_cheque_aed = Decimal("0")
        for p in self.payments:
            is_confirmed = getattr(p, "payment_confirmed", True)
            amount = Sale._require_finite_decimal(p.amount_aed, "payment.amount_aed")
            if is_confirmed:
                total_confirmed_paid_aed += amount
            elif p.payment_method == "cheque" and not getattr(p, "rejection_reason", None):
                # A bounced/rejected cheque is no longer pending money: it
                # must not keep the invoice open after the reversal.
                total_pending_cheque_aed += amount

        # Update paid amounts (confirmed only) - use stored base_currency
        self.paid_amount_aed = total_confirmed_paid_aed

        # Resolve the FX rate needed to express base-currency payments back in
        # the transaction currency. A missing rate is parity ONLY when the
        # transaction currency IS the base; for a foreign-currency invoice a
        # missing/invalid/non-positive/non-finite rate is a financial error
        # that must propagate (no silent ex=1, no broad exception swallowing).
        # No broad ``except Exception`` here: a bad rate must trigger rollback.
        ex = Sale._resolve_paid_amount_rate(self)

        if (self.currency or "").strip().upper() == (self.base_currency or "").strip().upper():
            self.paid_amount = total_confirmed_paid_aed.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        else:
            # Inverse of convert_and_quantize_aed (base -> foreign); ex > 0.
            self.paid_amount = (total_confirmed_paid_aed / ex).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

        # 3. Calculate Balance Due (Smart Calculation)
        # Balance = Total - Confirmed Paid - Returns
        # (Pending cheques do NOT reduce balance due until cleared)
        total_aed = Sale._require_finite_decimal(self.amount_aed, "sale.amount_aed")
        self.balance_due = (total_aed - total_confirmed_paid_aed - returns_total_aed).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_UP
        )

        # 4. Update Status with pending_cheque support
        if self.balance_due <= _PAYMENT_TOLERANCE:
            was_paid = self.payment_status == "paid"
            residual = self.balance_due
            if abs(residual) <= _PAYMENT_TOLERANCE:
                # Clear the sub-mill residue through the GL (write-off or
                # prepayment) BEFORE the invoice can be called paid. The
                # posting is inside the caller's transaction and idempotent
                # per sale, so a retried settlement cannot post it twice.
                if post_settlement_adjustments and self.id is not None and self.tenant_id is not None and residual != 0:
                    self._post_settlement_residual(residual)
                self.balance_due = Decimal("0")
            # A genuinely overpaid sale keeps its negative balance (a customer
            # prepayment handled by the payment flow), but is still paid.

            # Unwind the unrealized revaluation before declaring the sale paid.
            # A failure here must abort the settlement: swallowing it left the
            # unrealized gain/loss on the books alongside the realized one.
            if post_settlement_adjustments and not was_paid and self.id is not None:
                from services.fx_revaluation_service import revalue_sale_at_settlement

                revalue_sale_at_settlement(self.id, self.tenant_id)
            self.payment_status = "paid"
        elif total_pending_cheque_aed > Decimal("0"):
            # Has pending cheques but not fully paid
            self.payment_status = "pending_cheque"
        elif total_confirmed_paid_aed > Decimal("0") or returns_total_aed > Decimal("0"):
            self.payment_status = "partial"
        else:
            self.payment_status = "unpaid"

    @property
    def pending_cheques_amount(self):
        """مبلغ الشيكات المعلقة (غير المؤكدة)"""
        total = Decimal("0")
        for p in self.payments:
            is_confirmed = getattr(p, "payment_confirmed", True)
            if not is_confirmed and p.payment_method == "cheque" and not getattr(p, "rejection_reason", None):
                total += Sale._require_finite_decimal(p.amount_aed, "payment.amount_aed")
        return total

    @property
    def confirmed_payments_amount(self):
        """المدفوع الفعلي المؤكد فقط"""
        total = Decimal("0")
        for p in self.payments:
            if getattr(p, "payment_confirmed", True):
                total += Sale._require_finite_decimal(p.amount_aed, "payment.amount_aed")
        return total

    def get_profit(self):
        """Calculate total profit with proper decimal precision"""
        if not self.lines:
            return Decimal("0")
        return sum((Decimal(str(line.get_profit())) for line in self.lines), Decimal("0"))

    def to_dict(self, include_lines=False, include_cost=False):
        data = {
            "id": self.id,
            "sale_number": self.sale_number,
            "customer": self.customer.name if self.customer else None,
            "seller": self.seller.username if self.seller else None,
            "sale_date": self.sale_date.isoformat(),
            "total_amount": float(self.total_amount),
            "paid_amount": float(self.paid_amount),
            "balance_due": float(self.balance_due),
            "currency": self.currency,
            "payment_status": self.payment_status,
            "status": self.status,
            "tenant_id": getattr(self, "tenant_id", None),
            "branch_id": getattr(self, "branch_id", None),
            "customer_id": getattr(self, "customer_id", None),
            "sale_id": getattr(self, "sale_id", None),
        }

        if include_lines:
            data["lines"] = [line.to_dict(include_cost=include_cost) for line in self.lines]

        if include_cost:
            data["profit"] = float(self.get_profit())

        return data


class SaleLine(db.Model):
    __tablename__ = "sale_lines"

    __table_args__ = (
        db.Index("idx_sale_lines_tenant_sale", "tenant_id", "sale_id"),
        db.Index("idx_sale_lines_tenant_product", "tenant_id", "product_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    sale_id = db.Column(
        db.Integer,
        db.ForeignKey("sales.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False, index=True)

    quantity = db.Column(db.Numeric(15, 3), nullable=False)
    unit_price = db.Column(db.Numeric(15, 3), nullable=False)
    discount_percent = db.Column(db.Numeric(5, 2), default=0)
    line_total = db.Column(db.Numeric(15, 3), nullable=False)
    amount_aed = db.Column(db.Numeric(15, 3), nullable=False, default=0)

    cost_price = db.Column(db.Numeric(15, 3), default=0)
    warranty_start_date = db.Column(db.DateTime(timezone=True), nullable=True)
    warranty_end_date = db.Column(db.DateTime(timezone=True), nullable=True)
    # Per-line VAT category — copied from the product at line creation.
    tax_category = db.Column(db.String(10), nullable=False, server_default="standard", default="standard")

    notes = db.Column(db.String(255))

    # The serial numbers of the individual units sold, when the product
    # is serial-tracked. Optional: a non-serial product leaves an empty
    # list, and the quantity alone describes what was sold. Kept in
    # parallel with the maintenance module so the two ledgers agree on
    # which physical unit went where.
    serial_numbers = db.Column(db.JSON, nullable=True)  # list[str] of sold serial numbers

    sale = db.relationship("Sale", back_populates="lines")
    product = db.relationship("Product", back_populates="sale_lines")
    tenant = db.relationship("Tenant", backref="sale_lines", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<SaleLine {self.product_id} x {self.quantity}>"

    def calculate_line_total(self):
        """Calculate line total with proper decimal precision and rounding"""
        qty = Decimal(str(self.quantity)) if self.quantity else Decimal("0")
        price = Decimal(str(self.unit_price)) if self.unit_price else Decimal("0")
        discount = Decimal(str(self.discount_percent)) if self.discount_percent else Decimal("0")

        discount_multiplier = (Decimal("100") - discount) / Decimal("100")
        self.line_total = (qty * price * discount_multiplier).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    def get_profit(self):
        """Calculate line profit with proper decimal precision"""
        unit_price = Decimal(str(self.unit_price)) if self.unit_price else Decimal("0")
        cost_price = Decimal(str(self.cost_price)) if self.cost_price else Decimal("0")
        qty = Decimal(str(self.quantity)) if self.quantity else Decimal("0")
        discount = Decimal(str(self.discount_percent)) if self.discount_percent else Decimal("0")

        discount_multiplier = (Decimal("100") - discount) / Decimal("100")
        profit = (unit_price - cost_price) * qty * discount_multiplier
        return profit.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    def to_dict(self, include_cost=False):
        data = {
            "id": self.id,
            "product": self.product.name if self.product else None,
            "quantity": float(self.quantity),
            "unit_price": float(self.unit_price),
            "discount_percent": float(self.discount_percent),
            "line_total": float(self.line_total),
        }

        if include_cost:
            data["cost_price"] = float(self.cost_price)
            data["profit"] = float(self.get_profit())

        return data
