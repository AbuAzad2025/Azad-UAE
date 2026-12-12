"""
نموذج الموازنة التخطيطية - Budget Model
"""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.orm import Mapped, relationship

from extensions import db


class Budget(db.Model):
    """
    الموازنة السنوية/الشهرية
    """

    __tablename__ = "budgets"
    __table_args__ = (db.UniqueConstraint("tenant_id", "budget_number", name="uq_budgets_tenant_budget_number"), db.Index("ix_budgets_tenant_status", "tenant_id", "status"),)

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    budget_number = db.Column(db.String(50), nullable=False, index=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200))

    # الفترة
    fiscal_year = db.Column(db.Integer, nullable=False, index=True)  # 2025, 2026
    period_type = db.Column(db.String(20), default="annual")  # annual, quarterly, monthly
    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)

    # الإجماليات
    total_budgeted = db.Column(db.Numeric(18, 3), default=0)
    total_actual = db.Column(db.Numeric(18, 3), default=0)
    total_variance = db.Column(db.Numeric(18, 3), default=0)
    variance_percentage = db.Column(db.Numeric(5, 2), default=0)

    # الحالة
    status = db.Column(db.String(20), default="draft", index=True)  # draft, active, closed
    enforcement = db.Column(db.String(20), default="warn")  # warn, hard, off

    notes = db.Column(db.Text)

    # Meta
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    approved_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    branch_id = db.Column(
        db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True
    )  # New Branch ID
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
    approved_at = db.Column(db.DateTime(timezone=True))

    tenant = db.relationship("Tenant", backref="budgets", foreign_keys=[tenant_id])
    lines: Mapped[list["BudgetLine"]] = relationship(
        "BudgetLine", back_populates="budget", cascade="all, delete-orphan"
    )
    creator = db.relationship("User", foreign_keys=[created_by])
    approver = db.relationship("User", foreign_keys=[approved_by])
    branch = db.relationship("Branch", backref="budgets", foreign_keys=[branch_id])

    def __repr__(self):
        return f"<Budget {self.budget_number} - {self.fiscal_year}>"

    @property
    def status_ar(self):
        """الحالة بالعربي"""
        statuses = {"draft": "مسودة", "active": "نشطة", "closed": "مغلقة"}
        return statuses.get(self.status, self.status)

    @property
    def period_type_ar(self):
        """نوع الفترة بالعربي"""
        types = {"annual": "سنوية", "quarterly": "ربع سنوية", "monthly": "شهرية"}
        return types.get(self.period_type, self.period_type)

    def check_budget(self, account_id, amount):
        """
        Check if a proposed expense exceeds the budget for an account.

        Returns:
            dict with keys:
                - allowed: bool
                - budgeted: Decimal
                - actual: Decimal
                - remaining: Decimal
                - message: str (warning/error)
                - enforcement: str (warn/hard/off)
        """
        if self.status != "active":
            return {
                "allowed": True,
                "budgeted": Decimal("0"),
                "actual": Decimal("0"),
                "remaining": Decimal("0"),
                "message": "",
                "enforcement": "off",
            }

        if self.enforcement == "off":
            return {
                "allowed": True,
                "budgeted": Decimal("0"),
                "actual": Decimal("0"),
                "remaining": Decimal("0"),
                "message": "",
                "enforcement": "off",
            }

        line = BudgetLine.query.filter_by(
            budget_id=self.id,
            account_id=account_id,
            tenant_id=self.tenant_id,
        ).first()

        if not line:
            return {
                "allowed": True,
                "budgeted": Decimal("0"),
                "actual": Decimal("0"),
                "remaining": Decimal("0"),
                "message": "",
                "enforcement": self.enforcement,
            }

        from sqlalchemy import func

        from models import GLJournalEntry, GLJournalLine

        entry_filters = [
            GLJournalEntry.tenant_id == self.tenant_id,
            func.date(GLJournalEntry.entry_date).between(self.period_start, self.period_end),
        ]
        if self.branch_id is not None:
            entry_filters.append(GLJournalEntry.branch_id == self.branch_id)

        actual_debits = (
            db.session.query(func.coalesce(func.sum(GLJournalLine.debit), Decimal("0")))
            .filter(GLJournalLine.account_id == account_id)
            .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
            .filter(*entry_filters)
            .scalar()
        )

        actual_credits = (
            db.session.query(func.coalesce(func.sum(GLJournalLine.credit), Decimal("0")))
            .filter(GLJournalLine.account_id == account_id)
            .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
            .filter(*entry_filters)
            .scalar()
        )

        account = line.account
        if account.type in ["asset", "expense"]:
            current_actual = actual_debits - actual_credits
        else:
            current_actual = actual_credits - actual_debits

        budgeted = Decimal(str(line.budgeted_amount))
        remaining = budgeted - current_actual - Decimal(str(amount))

        message = ""
        allowed = True
        if remaining < Decimal("0"):
            if self.enforcement == "hard":
                allowed = False
                message = f"تجاوز الموازنة: المخطط {budgeted}، الفعلي {current_actual}، المطلوب {amount}"
            else:
                message = f"تحذير: هذا الإجراء سيتجاوز الموازنة بقيمة {abs(remaining)}"

        return {
            "allowed": allowed,
            "budgeted": budgeted,
            "actual": current_actual,
            "remaining": remaining,
            "message": message,
            "enforcement": self.enforcement,
        }

    def update_actuals(self):
        """تحديث الأرقام الفعلية من دفتر الأستاذ"""
        from sqlalchemy import func

        from models import GLJournalEntry, GLJournalLine

        total_actual = Decimal("0")
        total_variance = Decimal("0")

        for line in self.lines:
            entry_filters = [
                GLJournalEntry.tenant_id == self.tenant_id,
                func.date(GLJournalEntry.entry_date).between(self.period_start, self.period_end),
            ]
            if self.branch_id is not None:
                entry_filters.append(GLJournalEntry.branch_id == self.branch_id)

            # حساب المبلغ الفعلي
            debit_sum = db.session.query(func.sum(GLJournalLine.debit)).filter(
                GLJournalLine.account_id == line.account_id
            ).join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id).filter(
                *entry_filters
            ).scalar() or Decimal("0")

            credit_sum = db.session.query(func.sum(GLJournalLine.credit)).filter(
                GLJournalLine.account_id == line.account_id
            ).join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id).filter(
                *entry_filters
            ).scalar() or Decimal("0")

            # حساب الفعلي حسب نوع الحساب
            if line.account.type in ["asset", "expense"]:
                line.actual_amount = debit_sum - credit_sum
            else:  # liability, equity, revenue
                line.actual_amount = credit_sum - debit_sum

            # حساب الانحراف
            line.variance = line.actual_amount - line.budgeted_amount

            if line.budgeted_amount != 0:
                line.variance_percentage = (line.variance / line.budgeted_amount) * 100
            else:
                line.variance_percentage = 0

            total_actual += line.actual_amount
            total_variance += line.variance

        # تحديث الإجماليات
        self.total_actual = total_actual
        self.total_variance = total_variance

        if self.total_budgeted != 0:
            self.variance_percentage = (self.total_variance / self.total_budgeted) * 100

        db.session.flush()

    def activate(self):
        """تفعيل الموازنة"""
        if self.status != "draft":
            raise ValueError("الموازنة نشطة مسبقاً")

        self.status = "active"
        db.session.flush()

    def close(self):
        """إغلاق الموازنة"""
        if self.status != "active":
            raise ValueError("يجب أن تكون الموازنة نشطة لإغلاقها")

        # تحديث الأرقام الفعلية قبل الإغلاق
        self.update_actuals()

        self.status = "closed"
        db.session.flush()


class BudgetLine(db.Model):
    """
    سطور الموازنة - حساب واحد
    """

    __tablename__ = "budget_lines"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    budget_id = db.Column(db.Integer, db.ForeignKey("budgets.id", ondelete="RESTRICT"), nullable=False, index=True)
    account_id = db.Column(db.Integer, db.ForeignKey("gl_accounts.id", ondelete="RESTRICT"), nullable=False, index=True)

    # المبالغ المخططة
    budgeted_amount = db.Column(db.Numeric(18, 3), nullable=False)

    # المبالغ الفعلية (محسوبة)
    actual_amount = db.Column(db.Numeric(18, 3), default=0)

    # الانحراف
    variance = db.Column(db.Numeric(18, 3), default=0)
    variance_percentage = db.Column(db.Numeric(8, 2), default=0)

    notes = db.Column(db.Text)

    tenant = db.relationship("Tenant", backref="budget_lines", foreign_keys=[tenant_id])
    budget = db.relationship("Budget", back_populates="lines")
    account = db.relationship("GLAccount")

    def __repr__(self):
        return f"<BudgetLine {self.account.code} - {self.budgeted_amount}>"

    @property
    def variance_status(self):
        """حالة الانحراف"""
        if abs(self.variance_percentage) < 5:
            return "good"  # ضمن الحدود
        elif abs(self.variance_percentage) < 15:
            return "warning"  # تحذير
        else:
            return "danger"  # خطر

    @property
    def variance_status_ar(self):
        """حالة الانحراف بالعربي"""
        statuses = {"good": "ممتاز", "warning": "يحتاج متابعة", "danger": "انحراف كبير"}
        return statuses.get(self.variance_status, "-")
