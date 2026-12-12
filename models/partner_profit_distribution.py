"""
Partner Profit / Loss Distribution

Represents one distribution period for one partner.
Created per period (monthly / quarterly) by PartnerService.
"""

from datetime import UTC, datetime

from extensions import db


class PartnerProfitDistribution(db.Model):
    __tablename__ = "partner_profit_distributions"
    __table_args__ = (
        db.Index("ix_partner_profit_distributions_tenant_status", "tenant_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    partner_id = db.Column(db.Integer, db.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=False, index=True)

    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)

    # Revenue scope
    scope_type = db.Column(db.String(20), default="company")  # company / branch / warehouse
    scope_id = db.Column(db.Integer, nullable=True)

    # Financials (in base currency — unified)
    total_revenue = db.Column(db.Numeric(15, 3), default=0)
    total_cogs = db.Column(db.Numeric(15, 3), default=0)
    total_expenses = db.Column(db.Numeric(15, 3), default=0)
    # Product-level commissions accrued for the scope in this period (net of
    # return reversals) — deducted from the distributable net profit.
    total_commissions = db.Column(db.Numeric(15, 3), default=0, nullable=False, server_default="0")
    net_profit = db.Column(db.Numeric(15, 3), default=0)

    share_percentage = db.Column(db.Numeric(5, 2), default=0)
    share_amount = db.Column(db.Numeric(15, 3), default=0)

    # Historical contract percentage. New distributions do not deduct the
    # expense a second time: it is already included in net_profit.
    expense_share_percentage = db.Column(db.Numeric(5, 2), default=0)
    expense_share_amount = db.Column(db.Numeric(15, 3), default=0)

    # Loss (if net_profit < 0)
    loss_share_percentage = db.Column(db.Numeric(5, 2), default=0)
    loss_share_amount = db.Column(db.Numeric(15, 3), default=0)

    # Fixed amount (if partner has fixed monthly)
    fixed_amount = db.Column(db.Numeric(15, 3), default=0)

    # Final net amount due to partner
    net_due = db.Column(db.Numeric(15, 3), default=0)
    # formula: share_amount - expense_share_amount - loss_share_amount + fixed_amount

    status = db.Column(db.String(20), default="draft", index=True)  # draft / approved / paid / cancelled

    # Audit
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True, index=True)
    approved_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True, index=True)
    approved_at = db.Column(db.DateTime(timezone=True), nullable=True)

    notes = db.Column(db.Text)

    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    tenant = db.relationship("Tenant", foreign_keys=[tenant_id])
    creator = db.relationship("User", foreign_keys=[created_by])
    approver = db.relationship("User", foreign_keys=[approved_by])

    def __repr__(self):
        return (
            f"<Distribution P{self.partner_id} "
            f"{self.period_start}–{self.period_end} "
            f"@{self.share_percentage}% = {self.net_due}>"
        )

    @property
    def status_label(self):
        labels = {
            "draft": "مسودة",
            "approved": "معتمد",
            "paid": "مدفوع",
            "cancelled": "ملغي",
        }
        return labels.get(self.status, self.status)

    @property
    def payment_audit(self):
        """Who paid and when, stored in notes so no schema change is needed."""
        marker = "\nPAYMENT_AUDIT|"
        text = self.notes or ""
        if marker not in text:
            return {}
        result = {}
        for part in text.split(marker, 1)[1].split("|"):
            key, sep, value = part.partition("=")
            if sep:
                result[key] = value
        return result

    @property
    def paid_by(self) -> int | None:
        value = self.payment_audit.get("paid_by")
        return int(value) if value and value.isdigit() else None

    @property
    def paid_at(self) -> datetime | None:
        value = self.payment_audit.get("paid_at")
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
