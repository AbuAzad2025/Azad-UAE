from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import event, text
from sqlalchemy.orm import Mapped, relationship

from extensions import db
from utils.currency_utils import context_aware_default_currency


class GLAccount(db.Model):
    __tablename__ = "gl_accounts"
    __table_args__ = (
        db.UniqueConstraint("tenant_id", "code", name="uq_gl_accounts_tenant_code"),
        # Target for the composite (tenant_id, account_id) FK on journal lines:
        # a line may never point at another tenant's account.
        db.UniqueConstraint("tenant_id", "id", name="uq_gl_accounts_tenant_id"),
        db.Index("idx_gl_accounts_tenant_active_code", "tenant_id", "is_active", "code"),
        db.Index("ix_gl_accounts_tenant_code", "tenant_id", "code"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    code = db.Column(db.String(20), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)  # English name
    name_ar = db.Column(db.String(200))  # Arabic name
    parent_id = db.Column(db.Integer, db.ForeignKey("gl_accounts.id", ondelete="RESTRICT"), index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True)
    type = db.Column(db.String(20), nullable=False, index=True)  # asset, liability, equity, revenue, expense
    sub_type = db.Column(
        db.String(50), nullable=True, index=True
    )  # receivable, payable, cash, bank, inventory, fixed_asset, etc.
    is_reconcile = db.Column(db.Boolean, default=False, nullable=False)  # هل الحساب قابل للتسوية
    currency = db.Column(
        db.String(3), default=context_aware_default_currency, nullable=False
    )  # TODO: use Config.DEFAULT_CURRENCY
    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    is_header = db.Column(db.Boolean, default=False)  # حساب رئيسي (لا يقبل قيود مباشرة)
    is_contra = db.Column(
        db.Boolean, default=False, server_default=text("false"), nullable=False
    )  # contra-asset/contra-equity (credit normal)
    level = db.Column(db.Integer, default=0)  # مستوى الحساب في الشجرة
    description = db.Column(db.Text)
    industry_code = db.Column(db.String(50), nullable=True, index=True)
    module_code = db.Column(db.String(50), nullable=True, index=True)
    liquidity_kind = db.Column(db.String(20), nullable=True, index=True)
    is_default_liquidity = db.Column(db.Boolean, default=False, nullable=False)
    bank_name = db.Column(db.String(200), nullable=True)
    bank_account_number = db.Column(db.String(100), nullable=True)
    bank_iban = db.Column(db.String(50), nullable=True)
    bank_swift_code = db.Column(db.String(20), nullable=True)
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

    parent = db.relationship("GLAccount", remote_side=[id], backref="children")
    branch = db.relationship("Branch", foreign_keys=[branch_id])
    tenant = db.relationship("Tenant", backref="gl_accounts", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<GLAccount {self.code} {self.name}>"

    @property
    def full_name(self):
        """الاسم الكامل مع الكود"""
        return f"{self.code} - {self.name_ar or self.name}"

    @property
    def type_ar(self):
        """نوع الحساب بالعربي"""
        types = {
            "asset": "أصول",
            "liability": "خصوم",
            "equity": "حقوق ملكية",
            "revenue": "إيرادات",
            "expense": "مصروفات",
        }
        return types.get(self.type, self.type)

    @property
    def sub_type_ar(self):
        """النوع الفرعي بالعربي"""
        sub_types = {
            "receivable": "ذمم مدينة",
            "payable": "ذمم دائنة",
            "cash": "نقدية",
            "bank": "بنك",
            "inventory": "مخزون",
            "fixed_asset": "أصل ثابت",
            "current_liability": "خصم متداول",
            "non_current_liability": "خصم غير متداول",
            "equity_share": "حقوق ملكية",
            "retained_earnings": "أرباح مرحلة",
            "revenue_operating": "إيرادات تشغيلية",
            "revenue_non_operating": "إيرادات غير تشغيلية",
            "cogs": "تكلفة بضاعة",
            "expense_operating": "مصروف تشغيلي",
            "expense_non_operating": "مصروف غير تشغيلي",
            "tax": "ضريبة",
            "depreciation": "إهلاك",
            "vat": "ضريبة قيمة مضافة",
        }
        return sub_types.get(self.sub_type, self.sub_type or "")

    def get_balance(
        self,
        start_date=None,
        end_date=None,
        as_of_date=None,
        *,
        exclude_reference_types=None,
        _depth=0,
        _visited=None,
    ):
        from decimal import Decimal

        from sqlalchemy import func

        from models import GLJournalLine

        if _depth > 10:
            raise RecursionError("Max depth 10 exceeded")
        if _visited is None:
            _visited = set()
        if id(self) in _visited:
            raise ValueError("Circular reference detected")
        _visited.add(id(self))

        if self.is_header:
            return sum(
                (
                    child.get_balance(
                        start_date=start_date,
                        end_date=end_date,
                        as_of_date=as_of_date,
                        exclude_reference_types=exclude_reference_types,
                        _depth=_depth + 1,
                        _visited=_visited,
                    )
                    for child in self.children
                    if child.is_active
                ),
                Decimal("0"),
            )

        # --- Leaf account: single optimized SQL query ---
        end = end_date or as_of_date

        q = (
            db.session.query(func.coalesce(func.sum(GLJournalLine.debit - GLJournalLine.credit), Decimal("0")))
            .join(GLJournalLine.entry)
            .filter(
                GLJournalLine.account_id == self.id,
                GLJournalEntry.status == "posted",
                GLJournalEntry.tenant_id == self.tenant_id,
            )
        )

        if start_date is not None:
            q = q.filter(GLJournalEntry.entry_date >= start_date)
        if end is not None:
            q = q.filter(GLJournalEntry.entry_date <= end)
        if exclude_reference_types:
            from sqlalchemy import or_

            # NULL reference_type (legacy/manual entries) is NOT "closing" -
            # a bare NOT IN would drop it because NULL comparison is UNKNOWN.
            q = q.filter(
                or_(
                    GLJournalEntry.reference_type.is_(None),
                    GLJournalEntry.reference_type.notin_(tuple(exclude_reference_types)),
                )
            )

        balance = q.scalar()
        is_contra = getattr(self, "is_contra", False)
        if is_contra:
            # Contra-asset/contra-equity has opposite normal balance
            if self.type in ("asset", "equity"):
                # Asset with credit normal (e.g., Accum.Dep) or Equity with debit normal (Drawings)
                balance = -balance
        elif self.type in ("liability", "equity", "revenue"):
            balance = -balance

        return balance

    def get_children_recursive(self, max_depth=10, _depth=0, _visited=None):
        if _depth > max_depth:
            raise RecursionError(f"Max depth {max_depth} exceeded")
        if _visited is None:
            _visited = set()
        if id(self) in _visited:
            raise ValueError("Circular reference detected")
        _visited.add(id(self))
        result = []
        for child in self.children:
            result.append(child)
            result.extend(child.get_children_recursive(max_depth=max_depth, _depth=_depth + 1, _visited=_visited))
        return result


class GLJournalEntry(db.Model):
    __tablename__ = "gl_journal_entries"
    __table_args__ = (
        db.UniqueConstraint("tenant_id", "entry_number", name="uq_gl_journal_entries_tenant_number"),
        # Target for the composite (tenant_id, entry_id) FK on journal lines.
        db.UniqueConstraint("tenant_id", "id", name="uq_gl_entries_tenant_id"),
        db.Index("idx_gl_entries_tenant_date", "tenant_id", "entry_date"),
        # Double-entry, enforced by the row itself. assert_balanced_lines guards
        # the service paths; this guards everything else - a raw insert, a
        # restored backup, a writer that forgets the call. Without it the two
        # non-negative CHECKs still permit debit 100 / credit 50, which is money
        # created from nothing.
        #
        # The 0.001 window is not slack: it is the same tolerance
        # is_balanced() and assert_balanced_lines() use, because money is stored
        # to three decimals and a third of a cent is real. A strict equality
        # here would be stricter than the helpers it backs up and would reject
        # the legitimate splits they accept.
        db.CheckConstraint(
            "abs(total_debit - total_credit) <= 0.001",
            name="ck_gl_journal_entries_balanced",
        ),
        db.CheckConstraint(
            "total_debit >= 0",
            name="ck_gl_journal_entries_total_debit_nonneg",
        ),
        db.CheckConstraint(
            "total_credit >= 0",
            name="ck_gl_journal_entries_total_credit_nonneg",
        ),
        db.Index("ix_gl_journal_entries_tenant_status_entry_date_desc", "tenant_id", "status", "entry_date"),
        db.Index("idx_gl_entries_tenant_date_status", "tenant_id", "entry_date", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    entry_number = db.Column(db.String(50), nullable=False, index=True)
    entry_date = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )
    description = db.Column(db.String(255))
    reference_type = db.Column(
        db.String(50)
    )  # sale, purchase, payment, expense, manual, adjustment, closing, reversing
    reference_id = db.Column(db.Integer)
    branch_id = db.Column(
        db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True
    )  # New Branch ID
    entry_type = db.Column(db.String(30), default="manual")  # manual, auto, adjustment, closing, reversing
    currency = db.Column(
        db.String(3), default=context_aware_default_currency, nullable=False
    )  # TODO: use Config.DEFAULT_CURRENCY
    exchange_rate = db.Column(db.Numeric(15, 6), default=1)
    total_debit = db.Column(db.Numeric(18, 3), default=0)
    total_credit = db.Column(db.Numeric(18, 3), default=0)
    is_posted = db.Column(db.Boolean, default=False)  # DEPRECATED: use status column
    is_reversed = db.Column(db.Boolean, default=False)  # هل تم عكس القيد
    # ── State Machine ──────────────────────────────────────────────────────
    # Draft → Validated → Posted   (happy path)
    # Draft → Error                (validation failure)
    # Any   → Reversed             (reversal creates a new reversing entry)
    # Any   → Cancelled            (soft-delete, never physical delete)
    status = db.Column(db.String(20), default="draft", nullable=False, index=True)
    # 'draft': editable, not yet validated (default for new entries)
    # 'validated': balanced & CoA valid, ready for posting
    # 'error': validation failed — see validation_errors
    # 'posted': posted to GL (requires validation first)
    # 'reversed': original entry that was reversed
    # 'cancelled': soft-deleted entry (audit trail preserved)
    validation_errors = db.Column(db.Text)  # JSON list of validation failures
    validated_at = db.Column(db.DateTime(timezone=True))
    validated_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    reversed_entry_id = db.Column(
        db.Integer, db.ForeignKey("gl_journal_entries.id", ondelete="RESTRICT"), index=True
    )  # القيد المعكوس
    notes = db.Column(db.Text)  # ملاحظات إضافية
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)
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

    lines: Mapped[list["GLJournalLine"]] = relationship(
        "GLJournalLine",
        back_populates="entry",
        lazy="dynamic",
        # The composite tenant FKs add extra paths between these tables; pin
        # the one that actually defines this relationship.
        foreign_keys="[GLJournalLine.entry_id]",
    )
    reversed_entry = db.relationship("GLJournalEntry", remote_side=[id], foreign_keys=[reversed_entry_id])
    user = db.relationship("User", foreign_keys=[created_by])
    branch = db.relationship("Branch", backref="journal_entries", foreign_keys=[branch_id])
    tenant = db.relationship("Tenant", backref="journal_entries", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<GLEntry {self.entry_number}>"

    def is_balanced(self):
        """Check if entry is balanced"""
        from decimal import Decimal

        return abs(self.total_debit - self.total_credit) <= Decimal("0.001")

    @property
    def entry_type_ar(self):
        """نوع القيد بالعربي"""
        types = {
            "manual": "قيد يدوي",
            "auto": "قيد تلقائي",
            "adjustment": "قيد تسوية",
            "closing": "قيد إقفال",
            "reversing": "قيد عكسي",
        }
        return types.get(self.entry_type, self.entry_type)

    def reverse_entry(self, description=None, *, allow_closed_period=False):
        """عكس القيد (إنشاء قيد معاكس) through the standard posting lifecycle.

        A reversal is still a ledger write: it must respect period closure,
        post only to still-valid accounts of the same tenant, and pass the same
        draft → validated → posted rail as every other entry. It used to build
        a `posted` row directly, which could land in a closed period and bypass
        every validation guard.
        """
        if self.is_reversed:
            raise ValueError("هذا القيد تم عكسه مسبقاً")

        from decimal import Decimal

        from services.gl_helpers import assert_period_open
        from services.gl_posting import GlPostingError, UnbalancedJournalEntryError, post_or_fail
        from utils.currency_utils import resolve_tenant_base_currency

        tid = self.tenant_id
        if tid is None:
            raise ValueError("Cannot reverse a journal entry without a tenant.")
        now = datetime.now(UTC)
        # A fiscal-year closing entry is dated on the first day of the NEW
        # year (the close requires the old year's twelve periods to be closed),
        # so a reversal dated "now" can fall inside the closed year and the
        # documented recovery path ("reverse the closing entry first") would
        # dead-end. For closing entries only, keep the reversal in the entry's
        # own period; every other reversal keeps today's date.
        is_closing = str(self.reference_type or "").lower() == "closing"
        reversal_date = (self.entry_date or now) if is_closing else now
        assert_period_open(reversal_date, tid, allow_closed_period=allow_closed_period)

        lines = []
        total_debit = Decimal("0")
        total_credit = Decimal("0")
        for line in self.lines:
            account = GLAccount.query.filter_by(id=line.account_id, tenant_id=tid).first()
            if account is None or not account.is_active or account.is_header:
                raise GlPostingError(
                    f"Cannot reverse line {line.id}: account {line.account_id} is missing, inactive or a header."
                )
            debit = Decimal(str(line.credit or 0))
            credit = Decimal(str(line.debit or 0))
            total_debit += debit
            total_credit += credit
            lines.append(
                {
                    "account": account.code,
                    "debit": debit,
                    "credit": credit,
                    "description": line.description,
                    "branch_id": line.branch_id,
                    "warehouse_id": line.warehouse_id,
                    "cost_center_id": line.cost_center_id,
                    "profit_center_id": line.profit_center_id,
                    "partner_id": line.partner_id,
                }
            )
        if not lines:
            raise GlPostingError("Cannot reverse an entry without lines.")
        if abs(total_debit - total_credit) > Decimal("0.001"):
            raise UnbalancedJournalEntryError(f"القيد غير متوازن: مدين={total_debit} دائن={total_credit}")

        reversal = post_or_fail(
            lines,
            description=description or f"عكس قيد: {self.description}",
            reference_type=self.reference_type,
            reference_id=self.reference_id,
            date=reversal_date,
            currency=resolve_tenant_base_currency(tenant_id=tid),
            exchange_rate=1,
            branch_id=self.branch_id,
            tenant_id=tid,
            allow_closed_period=allow_closed_period,
        )
        reversal.entry_type = "reversing"
        # A reversal of a fiscal-year closing entry must not be mistaken for
        # another closing entry: the year-close idempotency check and the P&L
        # exclusion both look at reference_type == "closing".
        if str(self.reference_type or "").lower() == "closing":
            reversal.reference_type = "closing_reversal"
        reversal.reversed_entry_id = self.id
        self.is_reversed = True
        db.session.flush()
        return reversal


class GLPeriod(db.Model):
    """Accounting period lock — prevents posting into closed months."""

    __tablename__ = "gl_periods"
    __table_args__ = (db.UniqueConstraint("tenant_id", "year", "month", name="uq_gl_periods_tenant_ym"),)

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    is_closed = db.Column(db.Boolean, default=False, nullable=False)
    closed_at = db.Column(db.DateTime(timezone=True))
    closed_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    notes = db.Column(db.Text)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    tenant = db.relationship("Tenant", backref="gl_periods", foreign_keys=[tenant_id])


class GLJournalLine(db.Model):
    __tablename__ = "gl_journal_lines"

    __table_args__ = (
        db.CheckConstraint("debit >= 0", name="ck_gl_journal_lines_debit_nonneg"),
        db.CheckConstraint("credit >= 0", name="ck_gl_journal_lines_credit_nonneg"),
        db.Index("idx_gl_lines_tenant_entry", "tenant_id", "entry_id"),
        db.Index("idx_gl_lines_tenant_account", "tenant_id", "account_id"),
        # Tenant isolation is a DB invariant, not just a service convention:
        # a line must agree with both its entry and its account about the
        # tenant. The single-column FKs above do not catch a cross-tenant id.
        db.ForeignKeyConstraint(
            ["tenant_id", "entry_id"],
            ["gl_journal_entries.tenant_id", "gl_journal_entries.id"],
            name="fk_gl_lines_tenant_entry_composite",
            ondelete="RESTRICT",
        ),
        db.ForeignKeyConstraint(
            ["tenant_id", "account_id"],
            ["gl_accounts.tenant_id", "gl_accounts.id"],
            name="fk_gl_lines_tenant_account_composite",
            ondelete="RESTRICT",
        ),
        db.Index("idx_gl_lines_tenant_account_entry", "tenant_id", "account_id", "entry_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    entry_id = db.Column(
        db.Integer,
        db.ForeignKey("gl_journal_entries.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    account_id = db.Column(db.Integer, db.ForeignKey("gl_accounts.id", ondelete="RESTRICT"), nullable=False, index=True)
    description = db.Column(db.String(255))
    debit = db.Column(db.Numeric(18, 3), default=0)
    credit = db.Column(db.Numeric(18, 3), default=0)
    amount = db.Column(db.Numeric(18, 3), nullable=True)  # original currency net amount
    amount_aed = db.Column(db.Numeric(18, 3), default=0)

    # Alias for unified currency handling
    @property
    def base_amount(self):
        return self.amount_aed

    @base_amount.setter
    def base_amount(self, value):
        self.amount_aed = value

    # الأبعاد المالية (Financial Dimensions)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True)
    warehouse_id = db.Column(db.Integer, db.ForeignKey("warehouses.id", ondelete="RESTRICT"), nullable=True, index=True)
    cost_center_id = db.Column(
        db.Integer, db.ForeignKey("cost_centers.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    profit_center_id = db.Column(
        db.Integer, db.ForeignKey("profit_centers.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    partner_id = db.Column(db.Integer, db.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True)
    explicit_account_allowed = db.Column(db.Boolean, default=False, server_default=text("false"), nullable=False)

    entry: Mapped["GLJournalEntry"] = relationship(
        "GLJournalEntry", back_populates="lines", foreign_keys="[GLJournalLine.entry_id]"
    )
    account = db.relationship("GLAccount", foreign_keys="[GLJournalLine.account_id]")
    cost_center = db.relationship("CostCenter")
    branch = db.relationship("Branch", foreign_keys=[branch_id])
    warehouse = db.relationship("Warehouse", foreign_keys=[warehouse_id])
    profit_center = db.relationship("ProfitCenter", foreign_keys=[profit_center_id])
    partner = db.relationship("Partner", foreign_keys=[partner_id])
    tenant = db.relationship("Tenant", backref="journal_lines", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<GLLine acc={self.account_id} d={self.debit} c={self.credit}>"


def _load_gl_constants():
    from models._constants import _GL_CONCEPT_CODE_CHECK, VALID_GL_CONCEPT_CODES

    return VALID_GL_CONCEPT_CODES, _GL_CONCEPT_CODE_CHECK


VALID_GL_CONCEPT_CODES, _GL_CONCEPT_CODE_CHECK = _load_gl_constants()


class GLAccountMapping(db.Model):
    """
    Maps a standard GL concept to a tenant's chart-of-accounts entry.

    Phase 1E foundation — the table is additive and inert until the feature
    flag ``ENABLE_DYNAMIC_GL_MAPPING`` is enabled.  Legacy hardcoded lookups
    remain the active code path while the flag is off.

    Unique constraint logic:
      • (tenant_id, concept_code) with branch_id IS NULL → tenant-level default.
      • (tenant_id, concept_code, branch_id) when branch_id IS NOT NULL → branch override.
    """

    __tablename__ = "gl_account_mappings"
    __table_args__ = (
        db.CheckConstraint(
            _GL_CONCEPT_CODE_CHECK,
            name="ck_gl_account_mappings_concept_code",
        ),
        db.Index(
            "ix_gl_account_mappings_tenant_concept_active",
            "tenant_id",
            "concept_code",
            "is_active",
        ),
        db.Index(
            "uq_gl_account_mappings_tenant_concept_default",
            "tenant_id",
            "concept_code",
            unique=True,
            postgresql_where=text("branch_id IS NULL"),
            sqlite_where=text("branch_id IS NULL"),
        ),
        db.Index(
            "uq_gl_account_mappings_tenant_concept_branch",
            "tenant_id",
            "concept_code",
            "branch_id",
            unique=True,
            postgresql_where=text("branch_id IS NOT NULL"),
            sqlite_where=text("branch_id IS NOT NULL"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    concept_code = db.Column(db.String(50), nullable=False, index=True)
    gl_account_id = db.Column(
        db.Integer,
        db.ForeignKey("gl_accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    branch_id = db.Column(
        db.Integer,
        db.ForeignKey("branches.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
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

    tenant = db.relationship("Tenant", backref="gl_account_mappings", foreign_keys=[tenant_id])
    gl_account = db.relationship("GLAccount", backref="concept_mappings", foreign_keys=[gl_account_id])
    branch = db.relationship("Branch", backref="gl_account_mappings", foreign_keys=[branch_id])

    def __repr__(self):
        branch_tag = f" branch={self.branch_id}" if self.branch_id else ""
        return f"<GLAccountMapping tenant={self.tenant_id} {self.concept_code}→acc={self.gl_account_id}{branch_tag}>"

    @classmethod
    def validate_concept_code(cls, concept_code):
        """Raise ValueError if the concept_code is not in the approved registry."""
        if concept_code not in VALID_GL_CONCEPT_CODES:
            raise ValueError(f"Unknown GL concept code '{concept_code}'. Valid codes: {sorted(VALID_GL_CONCEPT_CODES)}")


@event.listens_for(GLJournalEntry, "before_insert")
@event.listens_for(GLJournalEntry, "before_update")
def _validate_journal_entry(mapper, connection, target):
    # 1. Balance check
    diff = abs((target.total_debit or Decimal("0")) - (target.total_credit or Decimal("0")))
    if diff > Decimal("0.001"):
        from services.gl_posting import UnbalancedJournalEntryError

        raise UnbalancedJournalEntryError(
            f"Journal entry {target.entry_number or '(new)'} is not balanced: "
            f"debit={target.total_debit} credit={target.total_credit}"
        )
    # 2. Keep is_posted in sync with status (deprecated field used by reports)
    if target.status in ("posted", "reversed"):
        target.is_posted = True
    elif target.status in ("draft", "validated", "error", "cancelled"):
        target.is_posted = False
    if target.status == "reversed":
        target.is_reversed = True
