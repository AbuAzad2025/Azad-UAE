from datetime import UTC, datetime
from decimal import Decimal

from extensions import db


class Department(db.Model):
    __tablename__ = "departments"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(100), nullable=False)
    name_ar = db.Column(db.String(100))
    manager_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"), nullable=True, index=True)
    color = db.Column(db.String(7), default="#3b82f6")
    is_active = db.Column(db.Boolean, default=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)

    tenant = db.relationship("Tenant", foreign_keys=[tenant_id])
    manager = db.relationship("User", foreign_keys=[manager_id])
    parent = db.relationship("Department", remote_side=[id], backref="sub_departments")

    def __repr__(self):
        return f"<Department {self.name}>"


class JobPosition(db.Model):
    __tablename__ = "job_positions"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(100), nullable=False)
    name_ar = db.Column(db.String(100))
    department_id = db.Column(
        db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    no_of_employees = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)

    tenant = db.relationship("Tenant", foreign_keys=[tenant_id])
    department = db.relationship("Department", foreign_keys=[department_id])

    def __repr__(self):
        return f"<JobPosition {self.name}>"


class HRContract(db.Model):
    __tablename__ = "hr_contracts"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    branch_id = db.Column(
        db.Integer,
        db.ForeignKey("branches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    department_id = db.Column(
        db.Integer, db.ForeignKey("departments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    job_id = db.Column(db.Integer, db.ForeignKey("job_positions.id", ondelete="SET NULL"), nullable=True, index=True)
    date_start = db.Column(db.Date, nullable=False)
    date_end = db.Column(db.Date, nullable=True)
    wage = db.Column(db.Numeric(15, 3), default=0)
    state = db.Column(db.String(20), default="draft")
    is_active = db.Column(db.Boolean, default=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    tenant = db.relationship("Tenant", foreign_keys=[tenant_id])
    branch = db.relationship("Branch", foreign_keys=[branch_id])
    user = db.relationship("User", foreign_keys=[user_id])
    department = db.relationship("Department", foreign_keys=[department_id])
    job = db.relationship("JobPosition", foreign_keys=[job_id])

    def __repr__(self):
        return f"<HRContract U{self.user_id} {self.state}>"


class Attendance(db.Model):
    __tablename__ = "attendances"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    branch_id = db.Column(
        db.Integer,
        db.ForeignKey("branches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    check_in = db.Column(db.DateTime(timezone=True), nullable=False)
    check_out = db.Column(db.DateTime(timezone=True), nullable=True)
    work_hours = db.Column(db.Numeric(8, 2), nullable=True)
    state = db.Column(db.String(20), default="draft")
    notes = db.Column(db.String(500))
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)

    tenant = db.relationship("Tenant", foreign_keys=[tenant_id])
    branch = db.relationship("Branch", foreign_keys=[branch_id])
    user = db.relationship("User", foreign_keys=[user_id])

    __table_args__ = (db.Index("ix_attendance_user_date", "tenant_id", "user_id", "check_in"),)

    def __repr__(self):
        return f"<Attendance U{self.user_id} {self.check_in}>"


class LeaveType(db.Model):
    __tablename__ = "leave_types"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(100), nullable=False)
    name_ar = db.Column(db.String(100))
    color = db.Column(db.String(7), default="#10b981")
    allocation_type = db.Column(db.String(20), default="fixed")
    days_per_year = db.Column(db.Integer, default=0)
    carry_forward_days = db.Column(db.Integer, default=0)
    max_carry_forward = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)

    tenant = db.relationship("Tenant", foreign_keys=[tenant_id])

    def __repr__(self):
        return f"<LeaveType {self.name}>"


class LeaveRequest(db.Model):
    __tablename__ = "leave_requests"
    __table_args__ = (
        db.Index("ix_leave_requests_tenant_created_at", "tenant_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    branch_id = db.Column(
        db.Integer,
        db.ForeignKey("branches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    leave_type_id = db.Column(
        db.Integer, db.ForeignKey("leave_types.id", ondelete="SET NULL"), nullable=True, index=True
    )
    date_from = db.Column(db.Date, nullable=False)
    date_to = db.Column(db.Date, nullable=False)
    duration = db.Column(db.Numeric(5, 1), nullable=False)
    reason = db.Column(db.Text)
    state = db.Column(db.String(20), default="draft", index=True)
    manager_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    rejected_reason = db.Column(db.String(500))
    is_active = db.Column(db.Boolean, default=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    tenant = db.relationship("Tenant", foreign_keys=[tenant_id])
    branch = db.relationship("Branch", foreign_keys=[branch_id])
    user = db.relationship("User", foreign_keys=[user_id])
    leave_type = db.relationship("LeaveType", foreign_keys=[leave_type_id])
    manager = db.relationship("User", foreign_keys=[manager_id])

    def __repr__(self):
        return f"<LeaveRequest U{self.user_id} {self.date_from}-{self.date_to}>"


class LeaveBalance(db.Model):
    __tablename__ = "leave_balances"
    __table_args__ = (
        db.UniqueConstraint(
            "tenant_id",
            "user_id",
            "leave_type_id",
            "year",
            name="uq_leave_balance_user_type_year",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    leave_type_id = db.Column(
        db.Integer,
        db.ForeignKey("leave_types.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    year = db.Column(db.Integer, nullable=False, index=True)
    entitled_days = db.Column(db.Numeric(5, 1), default=0, nullable=False)
    carried_forward = db.Column(db.Numeric(5, 1), default=0, nullable=False)
    taken_days = db.Column(db.Numeric(5, 1), default=0, nullable=False)
    pending_days = db.Column(db.Numeric(5, 1), default=0, nullable=False)
    remaining_days = db.Column(db.Numeric(5, 1), default=0, nullable=False)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    tenant = db.relationship("Tenant", backref="leave_balances", foreign_keys=[tenant_id])
    user = db.relationship("User", backref="leave_balances")
    leave_type = db.relationship("LeaveType", backref="balances")

    def __repr__(self):
        return f"<LeaveBalance U{self.user_id} {self.leave_type_id} {self.year}>"

    def recalculate(self):
        self.remaining_days = (self.entitled_days + self.carried_forward) - self.taken_days - self.pending_days


class OvertimeEntry(db.Model):
    __tablename__ = "overtime_entries"
    __table_args__ = (
        db.Index("ix_overtime_entries_tenant_status", "tenant_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(
        db.Integer,
        db.ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    branch_id = db.Column(
        db.Integer,
        db.ForeignKey("branches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    overtime_date = db.Column(db.Date, nullable=False, index=True)
    hours = db.Column(db.Numeric(5, 2), nullable=False)
    rate_multiplier = db.Column(db.Numeric(4, 2), default=1.0, nullable=False)
    overtime_type = db.Column(db.String(20), default="standard", nullable=False)
    status = db.Column(db.String(20), default="pending", index=True)
    approved_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    approved_at = db.Column(db.DateTime(timezone=True))
    rejected_reason = db.Column(db.String(500))
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False, index=True)

    tenant = db.relationship("Tenant", backref="overtime_entries", foreign_keys=[tenant_id])
    user = db.relationship("User", foreign_keys=[user_id], backref="overtime_entries")
    branch = db.relationship("Branch", backref="overtime_entries", foreign_keys=[branch_id])
    approver = db.relationship("User", foreign_keys=[approved_by])

    def __repr__(self):
        return f"<OvertimeEntry U{self.user_id} {self.overtime_date} {self.hours}h>"

    @property
    def overtime_type_ar(self):
        mapping = {"standard": "إضافي عادي", "weekend": "إضافي يوم إجازة", "holiday": "إضافي عطلة رسمية"}
        return mapping.get(self.overtime_type, self.overtime_type)

    @property
    def status_ar(self):
        mapping = {"pending": "قيد المراجعة", "approved": "تمت الموافقة", "rejected": "مرفوض"}
        return mapping.get(self.status, self.status)

    @property
    def total_hours_value(self):
        return Decimal(str(self.hours)) * Decimal(str(self.rate_multiplier))

    @property
    def state(self):
        """UI-facing lifecycle state.

        The persisted column is ``status`` and its unapproved value is
        ``pending``; operators call that state a draft. Keeping the two names
        in sync here means a form can never smuggle a final state into a new
        entry, while existing rows keep their historical ``status`` value.
        """
        return "draft" if self.status == "pending" else self.status

    @state.setter
    def state(self, value):
        if value == "draft":
            self.status = "pending"
        elif value in ("pending", "approved", "rejected"):
            self.status = value
        else:
            raise ValueError("invalid overtime state")

    @property
    def pay_amount(self):
        """Overtime pay for this entry, priced at the claimant's current wage."""
        from services.hr_service import OvertimeService

        base_salary = getattr(getattr(self, "user", None), "basic_salary", None) or 0
        return OvertimeService.calculate_overtime_pay(base_salary, self.hours, self.rate_multiplier)
