"""
Mandatory GL posting — no financial document commits without a balanced journal entry.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask_babel import gettext

from extensions import db
from services.gl_account_resolver import GLMappingError
from services.gl_helpers import assert_period_open
from services.gl_service import GLService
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


class GlPostingError(Exception):
    """Raised when a journal entry cannot be posted."""


class UnbalancedJournalEntryError(GlPostingError):
    """Raised when Sum(debit) != Sum(credit) in a journal entry."""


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
        orig_debit = Decimal(str(line.get("debit", 0) or 0))
        orig_credit = Decimal(str(line.get("credit", 0) or 0))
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
    exchange_rate=1.0,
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
    # of posting the money twice. The marker lives in notes so it needs no new
    # column, and is namespaced to avoid colliding with FX revaluation tags.
    if idempotency_key:
        from models import GLJournalEntry

        marker = f"IDEMPOTENT|{idempotency_key}|"
        existing = GLJournalEntry.query.filter(
            GLJournalEntry.tenant_id == tenant_id,
            GLJournalEntry.reference_type == reference_type,
            GLJournalEntry.reference_id == reference_id,
            GLJournalEntry.status == "posted",
            GLJournalEntry.notes.like(f"{marker}%"),
        ).first()
        if existing is not None:
            return existing

    assert_balanced_lines(lines, currency=currency)

    entry_date = date or datetime.now(UTC)
    assert_period_open(entry_date, tenant_id, allow_closed_period=allow_closed_period)

    # The GL is stored in the tenant base currency only: convert and quantize
    # every line at this final gateway before anything is persisted.
    base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
    rate = Decimal("1") if exchange_rate is None else Decimal(str(exchange_rate))
    if rate <= 0:
        if (currency or "").upper() != (base_currency or "").upper():
            raise GlPostingError(gettext(f'سعر صرف غير صالح للقيد "{description}": {exchange_rate}'))
        rate = Decimal("1")
    lines = _normalize_lines_to_base(
        lines,
        currency=currency,
        exchange_rate=rate,
        base_currency=base_currency,
        tenant_id=tenant_id,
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
            notes=(f"IDEMPOTENT|{idempotency_key}|" if idempotency_key else None),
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

        return posted_entry
    except (GlPostingError, GLMappingError, FieldValidationError):
        # Typed domain failures must reach callers unchanged: a mapping
        # refusal, an unbalanced entry or a field-validation error is not the
        # same as an unexpected system failure. Generic ValueErrors (e.g. a
        # closed-period refusal from GLService) are still wrapped below.
        raise
    except Exception as exc:
        raise GlPostingError(str(exc)) from exc


_CURRENCY_TOLERANCE = {
    "JOD": Decimal("0.00001"),
    "BHD": Decimal("0.00001"),
    "KWD": Decimal("0.00001"),
    "OMR": Decimal("0.00001"),
    "QAR": Decimal("0.00001"),
    "ILS": Decimal("0.001"),
    "AED": Decimal("0.001"),
    "USD": Decimal("0.001"),
    "EUR": Decimal("0.001"),
}
_DEFAULT_TOLERANCE = Decimal("0.001")


def assert_balanced_lines(lines, *, currency=None, tolerance=None):
    if tolerance is None:
        tolerance = _CURRENCY_TOLERANCE.get((currency or "").upper(), _DEFAULT_TOLERANCE)
    total_debit = sum(Decimal(str(line.get("debit", 0) or 0)) for line in lines)
    total_credit = sum(Decimal(str(line.get("credit", 0) or 0)) for line in lines)
    if abs(total_debit - total_credit) > tolerance:
        raise UnbalancedJournalEntryError(gettext(f"القيد غير متوازن: مدين={total_debit} دائن={total_credit}"))
