"""
نموذج الأصول الثابتة والاستهلاك - Fixed Assets & Depreciation Model
"""

from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal

from extensions import db
from utils.gl_services import (
    gl_ensure_core_accounts,
    gl_get_default_liquidity_account,
    gl_post_or_fail,
)


class FixedAsset(db.Model):
    """
    الأصول الثابتة
    """

    __tablename__ = "fixed_assets"
    __table_args__ = (db.UniqueConstraint("tenant_id", "asset_number", name="uq_fixed_assets_tenant_asset_number"), db.Index("ix_fixed_assets_tenant_status", "tenant_id", "status"),)

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    asset_number = db.Column(db.String(50), nullable=False, index=True)
    name_ar = db.Column(db.String(200), nullable=False)
    name_en = db.Column(db.String(200))
    description = db.Column(db.Text)

    # التصنيف
    category = db.Column(db.String(50), index=True)  # land, building, vehicle, equipment, furniture

    # الحسابات المحاسبية
    asset_account_id = db.Column(
        db.Integer, db.ForeignKey("gl_accounts.id", ondelete="RESTRICT"), nullable=False, index=True
    )  # حساب الأصل
    depreciation_account_id = db.Column(
        db.Integer, db.ForeignKey("gl_accounts.id", ondelete="RESTRICT"), index=True
    )  # مجمع الاستهلاك
    expense_account_id = db.Column(
        db.Integer, db.ForeignKey("gl_accounts.id", ondelete="RESTRICT"), index=True
    )  # مصروف الاستهلاك

    # التكلفة
    purchase_date = db.Column(db.Date, nullable=False, index=True)
    purchase_price = db.Column(db.Numeric(18, 3), nullable=False)
    salvage_value = db.Column(db.Numeric(18, 3), default=0)  # القيمة الإنقاذية (في نهاية العمر)

    # الاستهلاك
    depreciation_method = db.Column(db.String(30), default="straight_line")  # straight_line, declining_balance
    useful_life_years = db.Column(db.Integer, nullable=False)  # العمر الإنتاجي بالسنوات
    useful_life_months = db.Column(db.Integer)  # أو بالأشهر

    # القيم المحسوبة
    accumulated_depreciation = db.Column(db.Numeric(18, 3), default=0)  # مجمع الاستهلاك
    book_value = db.Column(db.Numeric(18, 3))  # القيمة الدفترية
    last_depreciation_date = db.Column(db.Date)  # آخر تاريخ استهلاك

    # الموقع
    location = db.Column(db.String(200))
    cost_center_id = db.Column(db.Integer, db.ForeignKey("cost_centers.id", ondelete="RESTRICT"), index=True)
    branch_id = db.Column(
        db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=True, index=True
    )  # New Branch ID

    # الحالة
    status = db.Column(db.String(20), default="active", index=True)
    # fully_depreciated: مستهلك بالكامل
    # disposed: تم التخلص منه
    # sold: تم بيعه

    disposal_date = db.Column(db.Date)
    disposal_price = db.Column(db.Numeric(18, 3))
    disposal_gain_loss = db.Column(db.Numeric(18, 3))  # ربح/خسارة البيع

    notes = db.Column(db.Text)

    # Meta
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

    tenant = db.relationship("Tenant", backref="fixed_assets", foreign_keys=[tenant_id])
    asset_account = db.relationship("GLAccount", foreign_keys=[asset_account_id])
    depreciation_account = db.relationship("GLAccount", foreign_keys=[depreciation_account_id])
    expense_account = db.relationship("GLAccount", foreign_keys=[expense_account_id])
    cost_center = db.relationship("CostCenter")
    branch = db.relationship("Branch", backref="assets", foreign_keys=[branch_id])
    creator = db.relationship("User", foreign_keys=[created_by])
    depreciation_schedules = db.relationship(
        "DepreciationSchedule", back_populates="asset", cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"<FixedAsset {self.asset_number} - {self.name_ar}>"

    @property
    def category_ar(self):
        """التصنيف بالعربي"""
        categories = {
            "land": "أراضي",
            "building": "مباني",
            "vehicle": "سيارات",
            "equipment": "معدات",
            "furniture": "أثاث",
            "computer": "أجهزة كمبيوتر",
        }
        return categories.get(self.category, self.category)

    @property
    def status_ar(self):
        """الحالة بالعربي"""
        statuses = {
            "active": "نشط",
            "fully_depreciated": "مستهلك بالكامل",
            "disposed": "تم التخلص منه",
            "sold": "تم بيعه",
        }
        return statuses.get(self.status, self.status)

    @property
    def depreciable_amount(self):
        """المبلغ القابل للاستهلاك"""
        return self.purchase_price - self.salvage_value

    @property
    def remaining_book_value(self):
        """القيمة الدفترية المتبقية"""
        return self.purchase_price - self.accumulated_depreciation

    def calculate_monthly_depreciation(self):
        """حساب الاستهلاك الشهري"""
        if self.category == "land":
            return Decimal("0")  # الأراضي لا تستهلك

        if self.depreciation_method == "straight_line":
            # القسط الثابت. The last period must absorb the rounding residue,
            # otherwise a 1000/60 asset ends at 1000.20 accumulated and a
            # negative book value. Money is 3dp throughout the system.
            months = self.useful_life_years * 12
            monthly = (self.depreciable_amount / months).quantize(Decimal("0.001"), ROUND_HALF_UP)
            remaining = self.depreciable_amount - Decimal(str(self.accumulated_depreciation or 0))
            return min(monthly, remaining) if remaining > 0 else Decimal("0")

        elif self.depreciation_method == "declining_balance":
            # القسط المتناقص المضاعف (Double Declining Balance)
            rate = Decimal("2") / Decimal(str(self.useful_life_years))
            current_book_value = self.remaining_book_value

            # لا نستهلك أقل من القيمة الإنقاذية
            if current_book_value <= self.salvage_value:
                return Decimal("0")

            annual_depreciation = current_book_value * rate
            monthly = (annual_depreciation / 12).quantize(Decimal("0.001"), ROUND_HALF_UP)

            # التأكد من عدم تجاوز القيمة الإنقاذية
            if current_book_value - monthly < self.salvage_value:
                monthly = current_book_value - self.salvage_value

            return monthly

        return Decimal("0")

    def post_depreciation(self, period_date=None):
        """
        ترحيل الاستهلاك الشهري
        """
        if self.status != "active":
            raise ValueError("الأصل غير نشط")

        if not period_date:
            period_date = date.today()

        # التحقق من عدم الاستهلاك المكرر
        existing = DepreciationSchedule.query.filter_by(asset_id=self.id, period_date=period_date).first()

        if existing:
            raise ValueError("تم ترحيل الاستهلاك لهذا الشهر مسبقاً")

        # حساب الاستهلاك
        depreciation_amount = self.calculate_monthly_depreciation()

        if depreciation_amount == 0:
            return None

        from utils.gl_reference_types import GLRef

        gl_ensure_core_accounts(tenant_id=getattr(self, "tenant_id", None))

        lines = [
            {
                "account": str(self.expense_account.code),
                "concept_code": "DEPRECIATION_EXPENSE",
                "explicit_account_allowed": True,
                "debit": depreciation_amount,
                "credit": 0,
                "description": f"استهلاك شهري - {self.name_ar}",
            },
            {
                "account": str(self.depreciation_account.code),
                "concept_code": "ACCUMULATED_DEPRECIATION",
                "explicit_account_allowed": True,
                "debit": 0,
                "credit": depreciation_amount,
                "description": f"مجمع استهلاك - {self.name_ar}",
            },
        ]

        from utils.currency_utils import resolve_tenant_base_currency

        entry = gl_post_or_fail(
            lines=lines,
            description=f"قيد استهلاك شهري - {self.asset_number}",
            reference_type=GLRef.DEPRECIATION,
            reference_id=self.id,
            currency=resolve_tenant_base_currency(tenant_id=getattr(self, "tenant_id", None)),
            exchange_rate=1,
            branch_id=self.branch_id,
            tenant_id=getattr(self, "tenant_id", None),
        )

        # تحديث الأصل
        self.accumulated_depreciation += depreciation_amount
        self.book_value = self.remaining_book_value
        self.last_depreciation_date = period_date

        # إنشاء سجل في جدول الاستهلاك
        schedule = DepreciationSchedule(
            tenant_id=self.tenant_id,
            asset_id=self.id,
            period_date=period_date,
            depreciation_amount=depreciation_amount,
            accumulated_depreciation=self.accumulated_depreciation,
            book_value=self.book_value,
            journal_entry_id=entry.id,
        )
        db.session.add(schedule)

        # التحقق من الاستهلاك الكامل
        if self.book_value <= self.salvage_value:
            self.status = "fully_depreciated"

        db.session.flush()
        return schedule

    def dispose(self, disposal_date, disposal_price, notes=None):
        """
        التخلص من الأصل (بيع أو إتلاف)
        """
        from utils.gl_reference_types import GLRef

        if self.status in ["disposed", "sold"]:
            raise ValueError("تم التخلص من الأصل مسبقاً")

        self.status = "sold" if disposal_price > 0 else "disposed"
        self.disposal_date = disposal_date
        self.disposal_price = Decimal(str(disposal_price))

        # حساب ربح/خسارة البيع
        self.disposal_gain_loss = self.disposal_price - self.book_value

        if notes:
            self.notes = (self.notes or "") + f"\n{notes}"

        # إنشاء قيد محاسبي للتخلص
        from services.gl_service import GLService

        bank_account = None
        if self.disposal_price > 0:
            # بيع
            bank_account = gl_get_default_liquidity_account(
                "bank",
                branch_id=self.branch_id,
                tenant_id=getattr(self, "tenant_id", None),
            )

        lines = []

        # The accumulated-depreciation line is only added when there is
        # accumulated depreciation to close. Disposing an asset that has never
        # been depreciated emitted a debit of 0, and
        # validate_gl_line_sides rejects a line with neither debit nor credit -
        # so "cannot have GL posting failed" was the error for disposing any
        # freshly-created asset.
        if self.accumulated_depreciation and self.accumulated_depreciation != 0:
            lines.append(
                {
                    "account": str(self.depreciation_account.code),
                    "concept_code": "ACCUMULATED_DEPRECIATION",
                    "explicit_account_allowed": True,
                    "debit": self.accumulated_depreciation,
                    "credit": 0,
                    "description": f"إقفال مجمع استهلاك - {self.name_ar}",
                }
            )

        if self.disposal_price > 0:
            lines.append(
                {
                    "account": bank_account,
                    "concept_code": "BANK",
                    "debit": self.disposal_price,
                    "credit": 0,
                    "description": f"ثمن بيع الأصل - {self.name_ar}",
                }
            )

        # The posting has to name the branch of the account it uses. An asset
        # without a branch falls back to the tenant's default bank account,
        # and that account belongs to a branch - so the entry is dated to that
        # branch. Without this the entry claims no branch while naming a
        # branch account, which the liquidity validation refuses.
        posting_branch_id = self.branch_id
        if posting_branch_id is None and bank_account:
            # Read-only lookup: use the downward utils helper instead of a
            # models -> services edge. tenant_id is non-nullable so the
            # divergent no-tenant branch of gl_helpers.get_account was
            # unreachable for a persisted asset.
            from utils.gl_tenant import get_gl_account_by_code

            bank = get_gl_account_by_code(bank_account, tenant_id=getattr(self, "tenant_id", None))
            posting_branch_id = getattr(bank, "branch_id", None)

        if self.disposal_gain_loss > 0:
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "FIXED_ASSET_GAIN",
                        tenant_id=getattr(self, "tenant_id", None),
                    ),
                    "concept_code": "FIXED_ASSET_GAIN",
                    "debit": 0,
                    "credit": self.disposal_gain_loss,
                    "description": f"ربح بيع أصل - {self.name_ar}",
                }
            )
        elif self.disposal_gain_loss < 0:
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "FIXED_ASSET_LOSS",
                        tenant_id=getattr(self, "tenant_id", None),
                    ),
                    "concept_code": "FIXED_ASSET_LOSS",
                    "debit": abs(self.disposal_gain_loss),
                    "credit": 0,
                    "description": f"خسارة بيع/إتلاف أصل - {self.name_ar}",
                }
            )

        lines.append(
            {
                "account": str(self.asset_account.code),
                "concept_code": "FIXED_ASSET_ASSET",
                "explicit_account_allowed": True,
                "debit": 0,
                "credit": self.purchase_price,
                "description": f"إقفال حساب الأصل - {self.name_ar}",
            }
        )

        disposal_type = "بيع" if self.disposal_price > 0 else "إتلاف"
        from utils.currency_utils import resolve_tenant_base_currency

        gl_post_or_fail(
            lines=lines,
            description=f"قيد {disposal_type} أصل - {self.asset_number}",
            reference_type=GLRef.ASSET_DISPOSAL,
            reference_id=self.id,
            currency=resolve_tenant_base_currency(tenant_id=getattr(self, "tenant_id", None)),
            exchange_rate=1,
            branch_id=posting_branch_id,
            tenant_id=getattr(self, "tenant_id", None),
        )

        db.session.flush()


class DepreciationSchedule(db.Model):
    """
    جدول الاستهلاك - سجل استهلاك شهري
    """

    __tablename__ = "depreciation_schedules"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    asset_id = db.Column(db.Integer, db.ForeignKey("fixed_assets.id", ondelete="RESTRICT"), nullable=False, index=True)

    period_date = db.Column(db.Date, nullable=False, index=True)  # نهاية الشهر/الفترة
    depreciation_amount = db.Column(db.Numeric(18, 3), nullable=False)
    accumulated_depreciation = db.Column(db.Numeric(18, 3), nullable=False)
    book_value = db.Column(db.Numeric(18, 3), nullable=False)

    # الربط بالقيد المحاسبي
    journal_entry_id = db.Column(db.Integer, db.ForeignKey("gl_journal_entries.id", ondelete="RESTRICT"), index=True)

    notes = db.Column(db.Text)

    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
        index=True,
    )

    tenant = db.relationship("Tenant", foreign_keys=[tenant_id])
    asset = db.relationship("FixedAsset", back_populates="depreciation_schedules")
    journal_entry = db.relationship("GLJournalEntry")

    def __repr__(self):
        return f"<DepreciationSchedule {self.asset_id} - {self.period_date}>"
