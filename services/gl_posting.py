"""
Mandatory GL posting — no financial document commits without a balanced journal entry.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask_babel import gettext
from sqlalchemy.exc import IntegrityError

from extensions import db
from services.gl_account_resolver import GLMappingError
from services.gl_helpers import assert_period_open
from services.gl_service import GLService
from utils.balance_tolerance import balance_tolerance
from utils.currency_utils import (
    convert_and_quantize_aed,
    get_system_default_currency,
    resolve_default_currency,
    resolve_tenant_base_currency,
)
from utils.field_validators import FieldValidationError
from utils.gl_tenant import assert_caller_tenant

logger = logging.getLogger(__name__)

_BASE_QUANTUM = Decimal("0.001")
# The ledger stores money to 3 decimals (0.001 = one fil/agora), so the
# deterministic rounding plug must not silently absorb a 0.01 discrepancy.
_ROUNDING_PLUG_MAX = Decimal("0.001")

# Idempotency claims live in the existing ``idempotency_keys`` table. Its
# (tenant_id, endpoint, key) UNIQUE constraint is the concurrency guard: the
# old notes-prefix read-then-insert could let two identical postings through
# because a balanced duplicate does not break the trial balance.
_IDEMPOTENCY_ENDPOINT = "gl_posting"


def _idempotency_scope_key(reference_type, reference_id, idempotency_key):
    """Stable, bounded key for the unique index (key is VARCHAR(128))."""
    material = f"{reference_type}|{reference_id}|{idempotency_key}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _idempotency_marker(idempotency_key):
    """The historical notes prefix, kept for display and legacy replay."""
    return f"IDEMPOTENT|{idempotency_key}|"


def _escape_like(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _find_idempotent_entry(*, tenant_id, reference_type, reference_id, idempotency_key):
    """Legacy/sequential replay lookup, locked against a concurrent reader."""
    from models import GLJournalEntry

    marker = _escape_like(_idempotency_marker(idempotency_key))
    return (
        GLJournalEntry.query.filter(
            GLJournalEntry.tenant_id == tenant_id,
            GLJournalEntry.reference_type == reference_type,
            GLJournalEntry.reference_id == reference_id,
            GLJournalEntry.status == "posted",
            GLJournalEntry.notes.like(f"{marker}%", escape="\\"),
        )
        .with_for_update(of=GLJournalEntry)
        .first()
    )


def _entry_from_claim(claim):
    """Resolve the journal entry a completed claim points at."""
    from models import GLJournalEntry

    try:
        entry_id = int(claim.response_body)
    except (TypeError, ValueError):
        return None
    return db.session.get(GLJournalEntry, entry_id)


def _claim_idempotency(*, tenant_id, reference_type, reference_id, idempotency_key, user_id):
    """Claim the key under a savepoint; return ``(claim, replayed_entry)``.

    The unique index is the real guard. A losing concurrent INSERT waits for
    the winner's transaction, then fails; the re-check below runs inside the
    caller's transaction and can see the winner's committed row and its entry.
    The savepoint contains the INSERT, so a loss never leaves a stale claim in
    the caller's session and never commits anything of its own.
    """
    from models import IdempotencyKey

    key = _idempotency_scope_key(reference_type, reference_id, idempotency_key)
    try:
        with db.session.begin_nested():
            claim = IdempotencyKey(
                tenant_id=int(tenant_id),
                endpoint=_IDEMPOTENCY_ENDPOINT,
                key=key,
                user_id=user_id,
                request_hash=key,
                status=IdempotencyKey.STATUS_IN_PROGRESS,
            )
            db.session.add(claim)
            db.session.flush()
        return claim, None
    except IntegrityError:
        winner = (
            IdempotencyKey.query.filter_by(
                tenant_id=int(tenant_id),
                endpoint=_IDEMPOTENCY_ENDPOINT,
                key=key,
            )
            .with_for_update(of=IdempotencyKey)
            .first()
        )
        if winner is not None:
            if getattr(winner, "status", None) == IdempotencyKey.STATUS_FAILED:
                # A failed attempt left no posted entry. Re-open its claim
                # under the row lock so a retry can post cleanly instead of
                # being mistaken for a completed write.
                winner.status = IdempotencyKey.STATUS_IN_PROGRESS
                winner.response_body = None
                winner.completed_at = None
                db.session.flush()
                return winner, None
            entry = _entry_from_claim(winner)
            # Only a genuinely posted entry may be replayed. A claim that was
            # completed before validation (or a stale row) must never hide a
            # failure by returning a draft/error entry as if it had posted.
            if entry is not None and getattr(entry, "status", None) == "posted":
                return None, entry
        # Either the winner has not stored its entry yet or this is a legacy
        # marker row. The caller handles both without posting a duplicate.
        return None, None


class GlPostingError(Exception):
    """Raised when a journal entry cannot be posted."""


class UnbalancedJournalEntryError(GlPostingError):
    """Raised when Sum(debit) != Sum(credit) in a journal entry."""


def _mark_claim_failed(claim):
    """Record a failed posting attempt on its claim, flush-only.

    A failed attempt must not leave a claim that looks completed: a later
    retry would replay the draft/error entry and hide the real failure. This
    helper never commits and never masks the original exception.
    """
    if claim is None:
        return
    try:
        from models import IdempotencyKey

        claim.status = IdempotencyKey.STATUS_FAILED
        claim.response_body = None
        claim.completed_at = None
        db.session.flush()
    except Exception:
        logger.warning("Could not mark GL posting idempotency claim as failed", exc_info=True)


def _normalize_lines_to_base(lines, *, currency, exchange_rate, base_currency, tenant_id):
    """Convert line amounts to the tenant base currency with strict quantization.

    The General Ledger is stored in base currency only: every line's
    ``debit``/``credit`` is routed through ``convert_and_quantize_aed``
    (Decimal, 0.001, ROUND_HALF_UP; base-currency fast-track) and the original
    transaction-currency values are preserved in ``original_debit`` /
    ``original_credit`` so the persisted line keeps both perspectives.

    Independent per-line rounding can drift the totals by a few fils; a
    deterministic plug moves the residual (up to 0.001) onto the largest line
    of the heavier side so Sum(debit) == Sum(credit) holds exactly in base.
    """
    converted = []
    for line in lines:
        # Missing leg means no amount; a present-but-invalid value is not
        # silently converted to zero.
        orig_debit = Decimal(str(line.get("debit", 0)))
        orig_credit = Decimal(str(line.get("credit", 0)))
        if not orig_debit.is_finite() or not orig_credit.is_finite():
            raise ValueError("non-finite journal line amount")
        new_line = dict(line)
        new_line["debit"] = convert_and_quantize_aed(
            orig_debit, currency, exchange_rate, base_currency=base_currency, tenant_id=tenant_id
        )
        new_line["credit"] = convert_and_quantize_aed(
            orig_credit, currency, exchange_rate, base_currency=base_currency, tenant_id=tenant_id
        )
        new_line.setdefault("original_debit", orig_debit)
        new_line.setdefault("original_credit", orig_credit)
        converted.append(new_line)

    total_debit = sum(line["debit"] for line in converted)
    total_credit = sum(line["credit"] for line in converted)
    diff = (total_debit - total_credit).quantize(_BASE_QUANTUM, rounding=ROUND_HALF_UP)
    if diff and abs(diff) <= _ROUNDING_PLUG_MAX:
        side = "debit" if diff > 0 else "credit"
        target = max(converted, key=lambda line: line[side])
        target[side] = (target[side] - abs(diff)).quantize(_BASE_QUANTUM, rounding=ROUND_HALF_UP)
        logger.info("GL rounding plug: adjusted %s by %s (base %s)", side, abs(diff), base_currency)
    return converted


def post_or_fail(
    lines,
    *,
    description,
    reference_type=None,
    reference_id=None,
    date=None,
    currency=None,
    exchange_rate=None,
    branch_id=None,
    user_id=None,
    tenant_id=None,
    commit=False,
    allow_closed_period=False,
    idempotency_key=None,
):
    """
    Post a journal entry with mandatory validation flow.

    New flow: Draft → Validated → Posted
    - Entry is created as 'draft'
    - Must pass validation (balance, header account checks)
    - Only then can be posted to GL

    Args:
        lines: صفحات القيد المحاسبي — المبالغ بعملة المستند (currency) ويتم
               تحويلها إلى عملة أساس المستأجر عند هذه البوابة قبل الحفظ
        description: وصف القيد
        reference_type: نوع المرجع
        reference_id: رقم المرجع
        date: تاريخ القيد
        currency: عملة مبالغ السطور (تُحوَّل إلى عملة الأساس عند الترحيل)
        exchange_rate: سعر الصرف من currency إلى عملة الأساس
        branch_id: معرف الفرع
        user_id: معرف المستخدم
        tenant_id: معرف المستأجر
        commit: If False (default), the caller owns the transaction boundary.
                Use True for standalone calls (e.g. admin UI journal entry)
                that are not wrapped in an outer atomic_transaction.
    """
    # A caller-supplied tenant must match the active request tenant. This is a
    # write gateway: a mismatch is a cross-tenant posting attempt, not a case
    # for a silent fallback to the tenant that happens to own the account.
    if tenant_id is not None:
        assert_caller_tenant(tenant_id)

    # Resolve currency from tenant if not explicitly provided
    if currency is None:
        try:
            from models import Tenant
            from utils.tenanting import get_active_tenant_id

            active_tid = get_active_tenant_id()
            t = db.session.get(Tenant, tenant_id) or (Tenant.query.get(active_tid) if active_tid else None)
            currency = resolve_default_currency(t)
        except (LookupError, AttributeError, TypeError, ValueError):
            currency = get_system_default_currency()

    if not lines:
        raise GlPostingError(gettext(f'لا يمكن ترحيل "{description}" بدون سطور قيد.'))

    # Two legitimate postings can share (reference_type, reference_id) — e.g.
    # a payment's main leg and its realised-FX leg. Callers that can be retried
    # pass an explicit key so a second attempt returns the first entry instead
    # of posting the money twice. The text marker stays in notes for display
    # and for entries written before the claim ledger existed; the durable
    # claim below is what makes concurrent retries safe.
    if idempotency_key:
        existing = _find_idempotent_entry(
            tenant_id=tenant_id,
            reference_type=reference_type,
            reference_id=reference_id,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            return existing

    assert_balanced_lines(lines, currency=currency)

    entry_date = date or datetime.now(UTC)
    try:
        assert_period_open(entry_date, tenant_id, allow_closed_period=allow_closed_period)
    except GlPostingError:
        raise
    except Exception as exc:
        # A closed accounting period is a posting refusal, not an unexpected
        # system error. Callers get the same typed gateway failure as for an
        # unbalanced entry.
        raise GlPostingError(str(exc)) from exc

    # The GL is stored in the tenant base currency only: convert and quantize
    # every line at this final gateway before anything is persisted.
    base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
    same_currency = (currency or "").upper() == (base_currency or "").upper()
    try:
        if exchange_rate is None:
            if not same_currency:
                # A missing rate may default to parity only for a
                # base-currency entry; foreign-currency entries require a
                # positive, finite rate.
                raise ValueError("missing exchange rate")
            rate = Decimal("1")
        else:
            rate = Decimal(str(exchange_rate))
            if not rate.is_finite() or rate <= Decimal("0"):
                raise ValueError("non-positive or non-finite rate")
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise GlPostingError(gettext(f'سعر صرف غير صالح للقيد "{description}": {exchange_rate}')) from exc
    # For a base-currency entry no conversion should happen at all.
    if same_currency:
        rate = Decimal("1")
    lines = _normalize_lines_to_base(
        lines,
        currency=currency,
        exchange_rate=rate,
        base_currency=base_currency,
        tenant_id=tenant_id,
    )

    claim = None
    if idempotency_key:
        claim_tenant_id = tenant_id
        if claim_tenant_id is None:
            # Background callers may omit the tenant; the claim table needs
            # one, so use the active context when there is one.
            try:
                from utils.tenanting import get_active_tenant_id

                claim_tenant_id = get_active_tenant_id()
            except Exception:
                claim_tenant_id = None
        if claim_tenant_id is not None:
            try:
                claim, replayed_entry = _claim_idempotency(
                    tenant_id=claim_tenant_id,
                    reference_type=reference_type,
                    reference_id=reference_id,
                    idempotency_key=idempotency_key,
                    user_id=user_id,
                )
            except GlPostingError:
                raise
            except Exception as exc:
                raise GlPostingError(str(exc)) from exc
            if replayed_entry is not None:
                return replayed_entry
            if claim is None:
                # A competing writer owns the key but has no posted entry to
                # replay. Refuse instead of risking a second posting.
                raise GlPostingError(
                    gettext(f'تعذر ترحيل "{description}": مفتاح التكرار محجوز من قبل عملية أخرى دون قيد مرحل.')
                )

    try:
        # Create entry as draft first
        entry = GLService.create_journal_entry(
            date=entry_date,
            description=description,
            lines=lines,
            user_id=user_id,
            branch_id=branch_id,
            reference_type=reference_type,
            reference_id=reference_id,
            tenant_id=tenant_id,
            currency=currency,
            exchange_rate=exchange_rate,
            entry_type="auto",
            allow_closed_period=allow_closed_period,
            notes=(_idempotency_marker(idempotency_key) if idempotency_key else None),
        )

        # Validate the entry (sets status to 'validated' or 'error')
        from services.advanced_journal_manager import AdvancedJournalEntryManager

        validated_entry = AdvancedJournalEntryManager.validate_entry(
            entry_id=entry.id,
            validated_by=user_id,
            tenant_id=tenant_id,
            commit=False,  # Don't commit yet, we'll commit after posting
        )

        if validated_entry.status == "error":
            raise GlPostingError(f'Validation failed for entry "{description}": {validated_entry.validation_errors}')

        # Post the validated entry
        posted_entry = AdvancedJournalEntryManager.post_entry(
            entry_id=entry.id,
            posted_by=user_id,
            post_notes=None,
            commit=commit,
            tenant_id=entry.tenant_id,
        )

        if claim is not None:
            # Mark completion only now that the entry is actually posted.
            # A concurrent loser can then safely replay it.
            from models import IdempotencyKey

            claim.status = IdempotencyKey.STATUS_COMPLETED
            claim.response_body = str(posted_entry.id)
            claim.completed_at = datetime.now(UTC)
            db.session.flush()

        return posted_entry
    except (GlPostingError, GLMappingError, FieldValidationError):
        # Typed domain failures must reach callers unchanged: a mapping
        # refusal, an unbalanced entry or a field-validation error is not the
        # same as an unexpected system failure. Generic ValueErrors (e.g. a
        # closed-period refusal from GLService) are still wrapped below.
        _mark_claim_failed(claim)
        raise
    except Exception as exc:
        _mark_claim_failed(claim)
        raise GlPostingError(str(exc)) from exc


def assert_balanced_lines(lines, *, currency=None, tolerance=None):
    if tolerance is None:
        # Canonical per-currency value from utils.balance_tolerance; no local
        # copy or fallback remains in this gateway.
        tolerance = balance_tolerance(currency)
    total_debit = sum(Decimal(str(line.get("debit", 0))) for line in lines)
    total_credit = sum(Decimal(str(line.get("credit", 0))) for line in lines)
    if abs(total_debit - total_credit) > tolerance:
        raise UnbalancedJournalEntryError(gettext(f"القيد غير متوازن: مدين={total_debit} دائن={total_credit}"))
