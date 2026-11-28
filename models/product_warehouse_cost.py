"""
نموذج تكلفة المخزن الموزعة (MWAC) - Product Warehouse Cost
Phase 3: Moving Weighted Average Cost Data Model
"""

from datetime import UTC, datetime

from extensions import db
from utils.currency_utils import context_aware_default_currency


class ProductWarehouseCost(db.Model):
    """
    تكلفة المنتج في كل مخزن باستخدام نظام المتوسط المتحرك المرجح (MWAC).
    Every product/warehouse pair maintains its own WAC.
    """

    __tablename__ = "product_warehouse_costs"
    __table_args__ = (
        db.UniqueConstraint(
            "tenant_id",
            "product_id",
            "warehouse_id",
            name="uq_pwc_tenant_product_warehouse",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False, index=True)
    warehouse_id = db.Column(
        db.Integer, db.ForeignKey("warehouses.id", ondelete="RESTRICT"), nullable=False, index=True
    )

    # MWAC fields
    average_cost = db.Column(db.Numeric(18, 6), default=0, nullable=False)
    total_quantity = db.Column(db.Numeric(18, 3), default=0, nullable=False)
    total_value = db.Column(db.Numeric(18, 3), default=0, nullable=False)

    currency = db.Column(
        db.String(3), default=context_aware_default_currency, nullable=False
    )  # TODO: use Config.DEFAULT_CURRENCY

    # Lock to prevent concurrent WAC updates
    last_updated = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False)
    updated_by_movement_id = db.Column(
        db.Integer, db.ForeignKey("stock_movements.id", ondelete="RESTRICT"), nullable=True, index=True
    )

    # Audit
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

    product = db.relationship("Product", backref="warehouse_costs")
    warehouse = db.relationship("Warehouse", backref="product_costs")
    tenant = db.relationship("Tenant", backref="product_warehouse_costs", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<ProductWarehouseCost p={self.product_id} w={self.warehouse_id} cost={self.average_cost}>"

    @property
    def is_empty(self):
        return (self.total_quantity or 0) <= 0

    def has_consistent_valuation(self):
        """Sanity-check the MWAC triple before it is mutated further.

        ``total_value`` is the signed book value of ``total_quantity`` units,
        so the two must share a sign (free goods are the one zero-value
        exception) and an empty shelf must carry exactly zero value. A broken
        triple — typically a phantom 0.001 left by an earlier issue — poisons
        every later average cost and the inventory GL, so callers should at
        least log it and refuse to build further valuation on it.
        """
        from decimal import Decimal

        qty = Decimal(str(self.total_quantity or 0))
        value = Decimal(str(self.total_value or 0))
        if qty == 0:
            return value == 0
        if value == 0:
            return True
        return (qty > 0) == (value > 0)
