import json
import logging
from datetime import UTC, date, datetime
from decimal import Decimal

from flask_babel import gettext

from extensions import db
from models.gl import GLJournalEntry
from models.journal_entry_audit import JournalEntryAudit
from services.gl_posting import GlPostingError

logger = logging.getLogger(__name__)


class JournalValidationError(ValueError, GlPostingError):
    """A journal entry failed validation and may not be approved or posted.

    It is both a ``ValueError`` (bad input state) and a ``GlPostingError``
    (typed domain refusal from the posting layer), so callers that guard either
    boundary see the failure instead of an unposted entry reported as success.
    """


def _as_datetime(value):
    """Normalize a form date (or a backdated date) at the service boundary.

    GLJournalEntry.entry_date is a DateTime. Passing a bare ``date`` from a
    form makes SQLite store midnight as a string and makes the period guard
    operate on the wrong type, so the conversion happens here, once.
    """
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC)
    if isinstance(value, str):
        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return datetime.strptime(text[:10], "%Y-%m-%d").replace(tzinfo=UTC)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return value


def _audit_value(value):
    """Keep audit snapshots exact: Decimal → str, never a lossy float."""
    if isinstance(value, Decimal):
        return str(value)
    return value


# ── Allowed state transitions ───────────────────────────────────────────
_VALID_TRANSITIONS = {
    "draft": {"validated", "error", "cancelled"},
    "validated": {"posted", "error", "cancelled"},
    "error": {"draft", "cancelled"},  # retry after fixing
    "posted": {"reversed", "cancelled"},
    "reversed": set(),  # terminal
    "cancelled": set(),  # terminal (soft-delete)
}


class AdvancedJournalEntryManager:
    """مدير القيود المحاسبية المتقدم — state-machine aware."""

    # ── Helpers ──────────────────────────────────────────────────────────

    @staticmethod
    def _entry_or_404(entry_id, tenant_id=None):
        from werkzeug.exceptions import Forbidden, NotFound

        from utils import tenanting
        from utils.gl_tenant import active_tenant_id, gl_entry_query

        # The tenant is mandatory. A caller may never look an entry up by its
        # global primary key and then adopt that row's tenant: that turns any
        # guessed id into a cross-tenant mutation. The active tenant is the only
        # fallback, and background callers must pass one explicitly.
        tid = tenant_id if tenant_id is not None else active_tenant_id()
        if tid is None:
            try:
                tid = tenanting.require_active_tenant_id()
            except Forbidden:
                raise NotFound() from None
        if tid is None or int(tid) < 0:
            raise NotFound()
        entry = gl_entry_query(tenant_id=tid).filter_by(id=entry_id).first()
        if not entry:
            raise NotFound()
        if getattr(entry, "tenant_id", None) is not None and int(entry.tenant_id) != int(tid):
            raise NotFound()
        return entry

    @staticmethod
    def _transition(entry, new_status, *, user_id=None, reason=None):
        """Enforce state machine. Raises ValueError on illegal transitions."""
        current = entry.status
        if new_status not in _VALID_TRANSITIONS.get(current, set()):
            raise ValueError(
                f"Illegal journal status transition: {current} → {new_status}. "
                f"Allowed: {sorted(_VALID_TRANSITIONS.get(current, set())) or '(none)'}"
            )
        entry.status = new_status
        if new_status == "reversed":
            entry.is_reversed = True
        if new_status == "posted":
            entry.is_posted = True
            entry.validated_at = entry.validated_at or datetime.now(UTC)
        entry.updated_at = datetime.now(UTC)

    # ── Validate ─────────────────────────────────────────────────────────

    @staticmethod
    def validate_entry(entry_id, validated_by, tenant_id=None, commit: bool | None = None):
        """Mandatory validation step before posting.

        Checks:
        1. SUM(debit) == SUM(credit) (currency-aware tolerance)
        2. No header accounts used directly

        Sets status='validated' on success, 'error' on failure. The result is
        always ``flush()``-ed, never committed: the caller owns the transaction
        boundary (``atomic_transaction``), so validate+post can be grouped
        atomically without an intermediate commit.

        Args:
            entry_id: ID of the journal entry to validate.
            validated_by: User ID performing the validation.
            tenant_id: Optional tenant ID for multi-tenant scoping.
            commit: Deprecated and ignored. Accepted so legacy callers passing
                    ``commit=False`` keep working; it never commits or skips
                    the flush.
        """
        from services.gl_posting import assert_balanced_lines

        entry = AdvancedJournalEntryManager._entry_or_404(entry_id, tenant_id)
        if entry.status not in ("draft", "error"):
            raise ValueError(f"Cannot validate entry in status: {entry.status}")

        errors = []
        # 1. Balance check
        try:
            # ``entry.lines`` is a dynamic relationship, so it queries the
            # database: a line still pending in the session is invisible until
            # it is flushed. A caller may run with autoflush disabled (the
            # vault collection flow does, to keep its tenant-less receipt from
            # being stamped with the active tenant), and validation would then
            # judge a half-written entry. Flush first - flush only, never a
            # commit - so the balance check sees every line of the entry.
            db.session.flush()
            lines_data = [{"debit": str(line.debit or 0), "credit": str(line.credit or 0)} for line in entry.lines]
            assert_balanced_lines(lines_data, currency=entry.currency)
        except Exception as exc:
            errors.append(f"Balance: {exc}")

        # 2. Header account check
        for line in entry.lines:
            if line.account and line.account.is_header and not getattr(line, "explicit_account_allowed", False):
                errors.append(f"Header account used: {line.account.full_name}")

        entry.validated_by = validated_by
        entry.validated_at = datetime.now(UTC)

        if errors:
            entry.status = "error"
            entry.validation_errors = json.dumps(errors, ensure_ascii=False)
            entry.is_posted = False
        else:
            entry.status = "validated"
            entry.validation_errors = None

        AdvancedJournalEntryManager._log_audit(
            entry,
            "validate",
            None,
            entry.to_dict(),
            (f"Validation {'failed' if errors else 'passed'}: {json.dumps(errors)}" if errors else "Validation passed"),
            validated_by,
        )
        db.session.flush()
        return entry

    # ── Create ───────────────────────────────────────────────────────────

    @staticmethod
    def create_entry_with_validation(
        description, lines, entry_date=None, notes=None, created_by=None, tenant_id=None, **kwargs
    ):
        """إنشاء قيد — defaults to 'draft' so it must be validated before posting."""
        from services.gl_service import GLService
        from utils.gl_tenant import assert_caller_tenant

        # Inline balance check (fast-fail before DB round-trip)
        total_debit = sum((Decimal(str(line.get("debit", 0))) for line in lines), Decimal("0"))
        total_credit = sum((Decimal(str(line.get("credit", 0))) for line in lines), Decimal("0"))
        if abs(total_debit - total_credit) > Decimal("0.001"):
            raise ValueError(gettext(f"القيد غير متوازن: المدين {total_debit} ≠ الدائن {total_credit}"))

        # Header account check
        for line in lines:
            account_code = line.get("account_code")
            if account_code:
                from utils.gl_tenant import active_tenant_id, get_gl_account_by_code

                account = get_gl_account_by_code(
                    account_code,
                    tenant_id=tenant_id or active_tenant_id(),
                )
                if account and account.is_header:
                    raise ValueError(gettext(f"لا يمكن القيد على الحساب الرئيسي: {account.full_name}"))

        # ``branch_id`` is consumed here rather than left in **kwargs: the
        # reversal path passes it explicitly and forwarding it twice raises a
        # TypeError before the entry is even created.
        branch_id = kwargs.pop("branch_id", None)
        entry = GLService.create_manual_entry(
            description=description,
            lines=lines,
            entry_date=_as_datetime(entry_date),
            notes=notes,
            created_by=created_by,
            tenant_id=tenant_id,
            branch_id=branch_id,
            **kwargs,
        )

        # A caller-supplied tenant may never differ from the tenant the entry
        # was actually derived from (record/user/branch/active context).
        assert_caller_tenant(entry.tenant_id)

        # Set initial status to 'draft' (new entries must be validated)
        entry.status = "draft"
        entry.is_posted = False

        AdvancedJournalEntryManager._log_audit(
            entry,
            "create",
            None,
            entry.to_dict(),
            gettext(f"إنشاء قيد جديد: {description}"),
            created_by,
        )
        return entry

    # ── Update (draft only) ──────────────────────────────────────────────

    @staticmethod
    def update_entry(entry_id, updates, updated_by, reason=None, commit: bool | None = None, tenant_id=None):
        """تحديث قيد محاسبي — only draft entries.

        Changes are always flushed, never committed; the caller owns the
        transaction boundary.

        Args:
            entry_id: ID of the journal entry to update.
            updates: Dictionary of fields to update (e.g., lines, description).
            updated_by: User ID performing the update.
            reason: Optional reason for the update (audit log).
            commit: Deprecated and ignored. Accepted so legacy callers passing
                    ``commit=False`` keep working; it never commits or skips
                    the flush.
            tenant_id: Active tenant supplied by the caller (routes always pass it).
        """
        entry = AdvancedJournalEntryManager._entry_or_404(entry_id, tenant_id)
        if entry.status not in ("draft", "error"):
            raise ValueError(gettext(f"لا يمكن تعديل قيد بحالة: {entry.status}"))

        if "lines" in updates:
            # Balance check (Decimal, pre-persist) BEFORE mutating the entry
            total_debit = sum((Decimal(str(line.get("debit", 0) or 0)) for line in updates["lines"]), Decimal("0"))
            total_credit = sum((Decimal(str(line.get("credit", 0) or 0)) for line in updates["lines"]), Decimal("0"))
            if abs(total_debit - total_credit) > Decimal("0.001"):
                raise ValueError(gettext(f"القيد غير متوازن بعد التحديث: المدين {total_debit} ≠ الدائن {total_credit}"))

        old_values = entry.to_dict()
        for field, value in updates.items():
            if hasattr(entry, field):
                setattr(entry, field, value)

        entry.updated_at = datetime.now(UTC)
        AdvancedJournalEntryManager._log_audit(
            entry,
            "update",
            old_values,
            entry.to_dict(),
            reason or gettext("تحديث القيد"),
            updated_by,
        )
        db.session.flush()
        return entry

    # ── Post (requires validated status) ─────────────────────────────────

    @staticmethod
    def post_entry(entry_id, posted_by, post_notes=None, commit: bool | None = None, tenant_id=None):
        """Post a validated entry to the GL.

        Only an entry already in ``validated`` status may be posted. Changes
        are always flushed, never committed; the caller owns the transaction
        boundary so validate+post can be grouped atomically.

        Args:
            entry_id: ID of the journal entry to post.
            posted_by: User ID performing the posting.
            post_notes: Optional notes for the posting audit log.
            commit: Deprecated and ignored. Accepted so legacy callers passing
                    ``commit=False`` keep working; it never commits or skips
                    the flush.
        """
        entry = AdvancedJournalEntryManager._entry_or_404(entry_id, tenant_id)
        if entry.status != "validated":
            raise ValueError(
                f"Entry must be validated before posting (current status: {entry.status}). Run validate_entry() first."
            )
        # The old-value snapshot must be taken BEFORE the state transition;
        # taking it after made the audit show identical old/new states and hid
        # exactly the change the log exists to record.
        old_values = entry.to_dict()
        AdvancedJournalEntryManager._transition(entry, "posted", user_id=posted_by)
        AdvancedJournalEntryManager._log_audit(
            entry,
            "post",
            old_values,
            entry.to_dict(),
            f"Posting: {post_notes or ''}",
            posted_by,
        )
        db.session.flush()
        return entry

    # ── Reverse (posted only) ────────────────────────────────────────────

    @staticmethod
    def reverse_entry_advanced(entry_id, reversed_by, reason, create_reversal_entry=True, tenant_id=None):
        """عكس قيد محاسبي — creates a reversing entry."""
        entry = AdvancedJournalEntryManager._entry_or_404(entry_id, tenant_id)
        if entry.is_reversed:
            raise ValueError(gettext("القيد معكوس مسبقاً"))
        if entry.status != "posted":
            raise ValueError(gettext(f"لا يمكن عكس قيد بحالة: {entry.status}"))

        old_values = entry.to_dict()
        reversal_entry = None
        if create_reversal_entry:
            reversal_lines = []
            for line in entry.lines:
                reversal_lines.append(
                    {
                        "account_code": line.account.code,
                        "debit": line.credit,
                        "credit": line.debit,
                        "description": gettext(f"عكس: {line.description or ''}"),
                        # A reversal must keep the original analytical
                        # dimensions. Dropping them silently moved the whole
                        # reversed amount to the actor's branch/warehouse and
                        # corrupted branch, warehouse and partner reports.
                        "branch_id": getattr(line, "branch_id", None),
                        "warehouse_id": getattr(line, "warehouse_id", None),
                        "cost_center_id": getattr(line, "cost_center_id", None),
                        "profit_center_id": getattr(line, "profit_center_id", None),
                        "partner_id": getattr(line, "partner_id", None),
                    }
                )
            reversal_entry = AdvancedJournalEntryManager.create_entry_with_validation(
                description=gettext(f"عكس القيد {entry.entry_number}"),
                lines=reversal_lines,
                entry_date=_as_datetime(datetime.now(UTC)),
                notes=gettext(f"سبب العكس: {reason}"),
                created_by=reversed_by,
                # The reversal belongs to the original entry's tenant/branch,
                # never to a branch inferred from the actor or request.
                tenant_id=entry.tenant_id,
                branch_id=entry.branch_id,
            )
            # entry_type is set here rather than passed in.
            # create_entry_with_validation forwards **kwargs straight to
            # GLService.create_manual_entry, whose signature is fixed
            # (description, lines, entry_date, notes, created_by, currency,
            # exchange_rate, branch_id) and has no **kwargs - so passing
            # entry_type="reversing" raised
            #   TypeError: create_manual_entry() got an unexpected keyword
            #   argument 'entry_type'
            # on every call. The reversal endpoint was therefore returning 500
            # and no reversing entry was ever created. Setting the column on the
            # returned object is equivalent and cannot reach that signature.
            reversal_entry.entry_type = "reversing"
            # Auto-validate and post the reversal atomically. Both methods
            # flush only; the outer atomic_transaction owns the commit.
            AdvancedJournalEntryManager.validate_entry(
                reversal_entry.id,
                validated_by=reversed_by,
                tenant_id=entry.tenant_id,
            )
            AdvancedJournalEntryManager.post_entry(
                reversal_entry.id,
                posted_by=reversed_by,
                tenant_id=entry.tenant_id,
            )

            # The original entry keeps status="posted" and is flagged via
            # is_reversed, exactly as GLJournalEntry.reverse_entry()
            # (models/gl.py:289) does. It used to be transitioned to
            # status="reversed" instead, and that was a reporting bug rather
            # than a stylistic difference.
            #
            # Account balances are computed over entries whose status is
            # "posted" - models/gl.py:154 in GLAccount.get_balance(), plus
            # gl_service.py:1244, 1483 and 1596. The model's own before-insert
            # hook (models/gl.py:546) sets is_posted=True for BOTH "posted" and
            # "reversed", so the two flags disagreed and the codebase split
            # along that seam: the accounting layer read status and dropped the
            # original, while AR/AP/inventory/bank reconciliations read
            # is_posted and counted both.
            #
            # Reversing a +10,000 debit therefore made every touched account show
            # a 10,000 *credit* on the trial balance while four reconciliation
            # services reported zero for the same period. The individual entry
            # is still balanced, so assert_balanced_lines cannot detect this -
            # it is the population that is wrong.
            #
            # Both legs must be counted for the pair to net to zero, so the
            # original stays "posted". See the regression test in
            # tests/unit/services/test_advanced_journal_reversal.py.
            entry.is_reversed = True
            entry.reversed_entry_id = reversal_entry.id
            reversal_entry.reversed_entry_id = entry.id

        AdvancedJournalEntryManager._log_audit(
            entry,
            "reverse",
            old_values,
            entry.to_dict(),
            gettext(f"عكس القيد - السبب: {reason}"),
            reversed_by,
        )
        if reversal_entry:
            AdvancedJournalEntryManager._log_audit(
                reversal_entry,
                "create",
                None,
                reversal_entry.to_dict(),
                gettext(f"إنشاء قيد عكسي للقيد {entry.entry_number}"),
                reversed_by,
            )
        db.session.flush()
        return reversal_entry

    # ── Soft-delete (cancel) — NEVER physical delete ─────────────────────

    @staticmethod
    def delete_entry(entry_id, deleted_by, reason, tenant_id=None):
        """Soft-delete: sets status='cancelled'. Preserves audit trail.

        Financial documents are immutable. Physical deletes are forbidden
        for any entry that has been posted or reversed.

        Args:
            entry_id: ID of the journal entry to cancel.
            deleted_by: User ID performing the cancellation.
            reason: Reason for the cancellation (audit log).
            tenant_id: Active tenant supplied by the caller (routes always pass it).
        """
        entry = AdvancedJournalEntryManager._entry_or_404(entry_id, tenant_id)
        if entry.status in ("posted", "reversed"):
            raise ValueError(
                f'Cannot delete entry in status "{entry.status}". Use reverse_entry_advanced() for posted entries.'
            )
        if entry.reversed_entry_id:
            raise ValueError(gettext("لا يمكن حذف قيد له قيود عكسية مرتبطة"))

        old_values = entry.to_dict()
        AdvancedJournalEntryManager._transition(entry, "cancelled", user_id=deleted_by, reason=reason)
        AdvancedJournalEntryManager._log_audit(
            entry,
            "cancel",
            old_values,
            entry.to_dict(),
            gettext(f"إلغاء القيد - السبب: {reason}"),
            deleted_by,
        )
        db.session.flush()
        return True

    # ── Approve (legacy alias → validate) ────────────────────────────────

    @staticmethod
    def approve_entry(entry_id, approved_by, approval_notes=None, tenant_id=None):
        """Approve a journal entry — validate first, then post, in one transaction.

        A failed validation must never be reported as a successful approval:
        the entry stays in ``error`` status with its ``validation_errors`` and a
        typed ``JournalValidationError`` (a ``ValueError`` and a
        ``GlPostingError``) is raised before any posting happens. The caller's
        ``atomic_transaction`` then rolls the whole approval back.

        Args:
            entry_id: ID of the journal entry to approve.
            approved_by: User ID performing the approval.
            approval_notes: Optional notes for the posting audit log.
            tenant_id: Active tenant supplied by the caller.

        Raises:
            JournalValidationError: validation left the entry in a status
                other than ``validated`` (normally ``error``).
        """
        validated = AdvancedJournalEntryManager.validate_entry(
            entry_id,
            validated_by=approved_by,
            tenant_id=tenant_id,
        )
        errors = getattr(validated, "validation_errors", None)
        if getattr(validated, "status", None) != "validated":
            raise JournalValidationError(
                f"Validation failed for journal entry {entry_id} (validation_errors): {errors}"
            )
        # The UI says "approved and posted". Make that true: validation alone
        # leaves the entry invisible to every GL balance and statement.
        return AdvancedJournalEntryManager.post_entry(
            entry_id,
            posted_by=approved_by,
            post_notes=approval_notes,
            tenant_id=tenant_id,
        )

    @staticmethod
    def get_entry_history(entry_id, tenant_id=None):
        """الحصول على تاريخ القيد — audit trail.

        Args:
            entry_id: ID of the journal entry.
            tenant_id: Optional tenant ID for multi-tenant scoping.

        Returns:
            List of JournalEntryAudit records ordered by performed_at desc.
        """
        from utils.gl_tenant import active_tenant_id, gl_entry_query

        tid = tenant_id if tenant_id is not None else active_tenant_id()
        entry = gl_entry_query(tenant_id=tid).filter_by(id=entry_id).first()
        if not entry:
            return []
        return (
            JournalEntryAudit.query.filter_by(journal_entry_id=entry_id, tenant_id=entry.tenant_id)
            .order_by(JournalEntryAudit.performed_at.desc())
            .all()
        )

    @staticmethod
    def _system_actor_id(entry=None):
        """The actor recorded for an automated (no principal) posting.

        ``JournalEntryAudit.performed_by`` has a user FK, so an arbitrary
        sentinel would break the insert. Prefer a seeded system user, then the
        owner, then the entry's own recorded creator, then the anchor user id.
        """
        from models import User

        try:
            system = User.query.filter_by(username="system").first()
            if system is not None:
                return int(system.id)
            owner = User.query.filter_by(is_owner=True).first()
            if owner is not None:
                return int(owner.id)
        except Exception:
            logger.warning("Could not resolve a seeded system actor for journal audit", exc_info=True)
        created_by = getattr(entry, "created_by", None) if entry is not None else None
        if created_by:
            try:
                return int(created_by)
            except (TypeError, ValueError):
                pass
        return 1

    @staticmethod
    def _audit_actor(entry=None):
        """Authenticated principal, never the caller's untrusted ``user_id``."""
        from flask import has_request_context
        from flask_login import current_user

        if has_request_context():
            try:
                if current_user is not None and current_user.is_authenticated and current_user.id:
                    return int(current_user.id)
            except Exception:
                logger.warning("Could not resolve the authenticated journal audit actor", exc_info=True)
        return AdvancedJournalEntryManager._system_actor_id(entry)

    @staticmethod
    def _log_audit(entry_or_id, action, old_values, new_values, reason, user_id=None):
        """تسجيل تدقيق — internal helper.

        ``user_id`` is retained for signature compatibility only: attribution
        always comes from the authenticated principal (or a system actor for
        automated posts). The tenant comes from the already-scoped entry, and
        an automated action is audited exactly like a user action.
        """
        from utils.gl_tenant import active_tenant_id

        entry = entry_or_id if not isinstance(entry_or_id, int) else GLJournalEntry.query.get(entry_or_id)
        if isinstance(entry_or_id, int) and entry is not None:
            # A legacy integer call site must not be able to audit a row that
            # belongs to a different tenant than the active one.
            tid = active_tenant_id()
            if tid is not None and getattr(entry, "tenant_id", None) is not None and int(entry.tenant_id) != int(tid):
                from utils.logger import log_security

                log_security(
                    "Cross-tenant journal audit blocked",
                    event="cross_tenant_attempt",
                    tenant_id=int(tid),
                    record_tenant_id=int(entry.tenant_id),
                )
                return
        journal_entry_id = getattr(entry, "id", None) if entry is not None else entry_or_id
        tenant_id = getattr(entry, "tenant_id", None) if entry is not None else None
        audit = JournalEntryAudit(
            journal_entry_id=journal_entry_id,
            tenant_id=tenant_id,
            action=action,
            old_values=str(old_values) if old_values else None,
            new_values=str(new_values) if new_values else None,
            reason=reason,
            performed_by=AdvancedJournalEntryManager._audit_actor(entry),
            performed_at=datetime.now(UTC),
        )
        db.session.add(audit)


# إضافة دالة مساعدة لـ GLJournalEntry
def add_helper_methods():
    """إضافة دوال مساعدة لـ GLJournalEntry"""

    def to_dict(self):
        """تحويل القيد إلى قاموس"""
        return {
            "id": self.id,
            "entry_number": self.entry_number,
            "entry_date": self.entry_date.isoformat() if self.entry_date else None,
            "description": self.description,
            "entry_type": self.entry_type,
            "status": getattr(self, "status", "posted"),
            "total_debit": _audit_value(self.total_debit),
            "total_credit": _audit_value(self.total_credit),
            "is_posted": self.is_posted,
            "is_reversed": self.is_reversed,
            "validation_errors": getattr(self, "validation_errors", None),
            "validated_at": (self.validated_at.isoformat() if getattr(self, "validated_at", None) else None),
            "notes": self.notes,
            "lines": [
                {
                    "account_code": line.account.code,
                    "account_name": line.account.full_name,
                    "debit": _audit_value(line.debit),
                    "credit": _audit_value(line.credit),
                    "description": line.description,
                }
                for line in self.lines
            ],
        }

    def get_balance_status(self):
        """الحصول على حالة التوازن"""
        difference = abs(self.total_debit - self.total_credit)
        if difference < 0.01:
            return "balanced"
        elif difference < 10:
            return "minor_imbalance"
        else:
            return "major_imbalance"

    def can_be_modified(self):
        """فحص إمكانية التعديل — state-machine aware."""
        return getattr(self, "status", "posted") in ("draft", "error")

    def can_be_reversed(self):
        """فحص إمكانية العكس"""
        return getattr(self, "status", "posted") == "posted" and not self.is_reversed

    def can_be_deleted(self):
        """فحص إمكانية الحذف — soft-delete only for draft/error entries."""
        return getattr(self, "status", "posted") in ("draft", "error") and not self.reversed_entry_id

    # إضافة الدوال للكلاس
    GLJournalEntry.to_dict = to_dict
    GLJournalEntry.get_balance_status = get_balance_status
    GLJournalEntry.can_be_modified = can_be_modified
    GLJournalEntry.can_be_reversed = can_be_reversed
    GLJournalEntry.can_be_deleted = can_be_deleted


# استدعاء الدوال المساعدة
add_helper_methods()
