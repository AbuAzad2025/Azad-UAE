"""
خدمة الترقيم الذكي للمستندات - Document Sequence Service
Odoo-style ir.sequence for Azadexa
"""

from datetime import UTC, datetime

from flask import current_app
from sqlalchemy.exc import OperationalError

from extensions import db
from models import DocumentSequence

_MAX_LOCK_RETRIES = 3


def _safe_for_update(query, label="row"):
    """Execute SELECT … FOR UPDATE with savepoint-based retry.

    Uses savepoints so that a failed lock attempt does NOT roll back the
    caller's entire transaction.  On final failure, aborts — never silently
    drops the lock.

    Rationale: The previous try/except pattern silently fell back to an unlocked
    read when the lock could not be acquired, opening the door to race
    conditions where two concurrent transactions read the same value and
    both update it incorrectly.
    """
    for attempt in range(1, _MAX_LOCK_RETRIES + 1):
        savepoint = db.session.begin_nested()
        try:
            result = query.with_for_update().first()
        except OperationalError:
            # A failed lock attempt aborts the savepoint; release it before
            # retrying so the caller's transaction stays usable.
            savepoint.rollback()
            if attempt == _MAX_LOCK_RETRIES:
                current_app.logger.critical(
                    "Row-level lock acquisition failed after %d attempts for %s — aborting to prevent race condition.",
                    _MAX_LOCK_RETRIES,
                    label,
                )
                raise
            current_app.logger.warning(
                "Lock contention on %s (attempt %d/%d) — retrying.",
                label,
                attempt,
                _MAX_LOCK_RETRIES,
            )
            continue
        except Exception:
            # Any other statement failure must not leave a savepoint open in
            # the caller's transaction. Never roll back after a failed
            # release below — that would mask the real error.
            savepoint.rollback()
            raise
        savepoint.commit()
        return result
    raise RuntimeError(f"Failed to acquire row lock for {label}")


class DocumentSequenceService:
    @staticmethod
    def get_or_create(
        tenant_id,
        code,
        prefix=None,
        pattern=None,
        counter_reset="year",
        branch_scoped=False,
    ):
        """Get existing sequence or create default."""
        if tenant_id is None:
            return None
        seq = DocumentSequence.query.filter_by(tenant_id=tenant_id, code=code).first()
        if seq:
            return seq

        defaults = {
            "sale": ("SALE", "{prefix}-{year}-{counter:04d}", "year", False),
            "purchase": ("PUR", "{prefix}-{year}-{counter:04d}", "year", False),
            "payment": ("PAY", "{prefix}-{year}-{counter:04d}", "year", False),
            "receipt": ("REC", "{prefix}-{year}-{counter:04d}", "year", False),
            "gl_entry": ("GL", "{prefix}-{year}-{counter:04d}", "year", False),
            "cheque": ("CHQ", "{prefix}-{year}-{counter:04d}", "year", False),
            "invoice": ("INV", "{prefix}-{year}-{counter:04d}", "year", False),
            "return": ("RET", "{prefix}-{year}-{counter:04d}", "year", False),
            "expense": ("EXP", "{prefix}-{year}-{counter:04d}", "year", False),
            "budget": ("BUD", "{prefix}-{year}-{counter:04d}", "year", False),
            "bank_reconciliation": ("BR", "{prefix}-{year}-{counter:04d}", "year", False),
            "bank_reconciliation_sequence": ("BR", "{prefix}-{year}-{counter:04d}", "year", False),
            "asset": ("FA", "{prefix}-{year}-{counter:04d}", "year", False),
            "quotation": ("QT", "{prefix}-{year}-{counter:04d}", "year", False),
            "shipment": ("SH", "{prefix}-{year}-{counter:04d}", "year", False),
            "transfer": ("TR", "{prefix}-{year}-{counter:04d}", "year", False),
            "purchase_requisition": ("PR", "{prefix}-{year}-{counter:04d}", "year", False),
            "purchase_order": ("PO", "{prefix}-{year}-{counter:04d}", "year", False),
            "goods_receipt": ("GRN", "{prefix}-{year}-{counter:04d}", "year", False),
        }

        default = defaults.get(code, ("DOC", "{prefix}-{year}-{counter:04d}", "year", False))
        seq = DocumentSequence(
            tenant_id=tenant_id,
            code=code,
            name=code.replace("_", " ").title(),
            prefix=prefix or default[0],
            pattern=pattern or default[1],
            counter_reset=counter_reset or default[2],
            branch_scoped=branch_scoped if branch_scoped is not None else default[3],
        )
        # Creation race: two first-time txns both miss .first(), both insert.
        # The unique (tenant,code) constraint makes the loser fail; catch it
        # in a savepoint and return the winner's row instead of aborting the
        # caller's transaction.
        savepoint = db.session.begin_nested()
        try:
            db.session.add(seq)
            db.session.flush()
            savepoint.commit()
            return seq
        except Exception:
            savepoint.rollback()
            existing = DocumentSequence.query.filter_by(tenant_id=tenant_id, code=code).first()
            if existing is not None:
                return existing
            raise

    @staticmethod
    def next_number(tenant_id, code, branch_code=None, date=None, prefix=None):
        """
        Generate the next document number atomically.
        Uses SELECT FOR UPDATE with retry logic to prevent race conditions.
        """
        # Resolve the date once, before any fallback, so the no-sequence
        # fallback is deterministic for a caller-supplied date instead of
        # silently using the wall clock.
        date = date or datetime.now(UTC)

        seq = DocumentSequenceService.get_or_create(tenant_id, code, prefix=prefix)
        if seq is None:
            return f"DOC-{date.year}-0001"
        if not seq.is_active:
            raise ValueError(f"Sequence {code} is inactive.")

        # Lock the sequence row with retry logic. ``populate_existing`` is
        # mandatory: the preceding ``get_or_create`` may have loaded a stale
        # snapshot of the row into this session's identity map while another
        # transaction held the lock; without it the ORM would serve the cached
        # object after the blocked FOR UPDATE wakes up, issuing duplicate
        # numbers despite correct PostgreSQL row locking.
        locked = _safe_for_update(
            db.session.query(DocumentSequence).filter_by(id=seq.id).populate_existing(),
            label=f"DocumentSequence({code})",
        )

        if not locked:
            raise ValueError(f"Sequence {code} not found after lock.")
        # The pre-lock object may be stale: another transaction can deactivate
        # the sequence while we waited for the row lock. The locked row is the
        # authoritative one and must agree before a number is consumed.
        if not locked.is_active:
            raise ValueError(f"Sequence {code} is inactive.")

        number = locked.get_next_number(branch_code=branch_code, date=date)
        db.session.flush()
        return number

    @staticmethod
    def preview(tenant_id, code, branch_code=None, date=None):
        """Preview next number without consuming the counter."""
        seq = DocumentSequenceService.get_or_create(tenant_id, code)
        date = date or datetime.now(UTC)
        # Simulate without incrementing
        ctx = {
            "prefix": seq.prefix,
            "year": date.strftime("%Y"),
            "month": date.strftime("%m"),
            "day": date.strftime("%d"),
            "branch": branch_code or "",
            "tenant": str(seq.tenant_id),
            "counter": seq.counter,
        }
        pattern = seq.pattern
        for pad in [2, 3, 4, 5, 6]:
            placeholder = f"{{counter:0{pad}d}}"
            if placeholder in pattern:
                pattern = pattern.replace(placeholder, f"{seq.counter:0{pad}d}")
                break
        else:
            pattern = pattern.replace("{counter}", str(seq.counter))
        for key, val in ctx.items():
            if key != "counter":
                pattern = pattern.replace(f"{{{key}}}", str(val))
        return pattern
