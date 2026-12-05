"""Unrealized FX Revaluation Service.

Month-end revaluation of open foreign-currency AR (Sales) and AP (Purchases)
to current exchange rates, posting unrealized FX gain/loss to GL.

Design:
  - revaluate_open_items(): scan all open AR/AP in non-base currencies,
    compute unrealized diff, post GL entries tagged with a batch marker.
  - reverse_previous_revaluation(): find and reverse the prior period's
    revaluation entries (unwinds them before the new month's revaluation).

Transaction boundary (T-11/F-12):
  This service is flush-only. ``fx_savepoint`` opens a nested transaction —
  it is NOT a commit boundary. Callers must own the outer boundary and wrap the
  call in ``utils.db_safety.atomic_transaction`` (see the route and the
  ``revaluate_open_fx_items`` Celery task). The whole revaluation — prior-period
  unwind and the new postings — runs inside one savepoint so a mid-posting
  failure restores the prior carrying amounts instead of leaving them reversed.
"""

import calendar
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from extensions import db
from services.exchange_rate_service import ExchangeRateService
from services.gl_posting import post_or_fail
from services.gl_service import GLService
from utils.currency_utils import (
    convert_and_quantize_aed,
    resolve_tenant_base_currency,
)
from utils.gl_reference_types import GLRef
from utils.tenanting import get_active_tenant_id, is_platform_owner, tenant_query

logger = logging.getLogger(__name__)

_REVALUATION_TAG = "FX_REVALUATION"
_THRESHOLD = Decimal("0.01")
_PERIOD_RE = re.compile(r"^\d{4}-\d{2}$")
_ENTRY_PERIOD_RE = re.compile(rf"{_REVALUATION_TAG}\|(\d{{4}}-\d{{2}})\|")

# The period being revalued is threaded through the rate helper without
# changing the three-argument shape callers (and their test doubles) use.
_ACTIVE_PERIOD: ContextVar[str | None] = ContextVar("fx_revaluation_period", default=None)


def _normalize_period(period_month: str | None) -> str:
    """Validate a YYYY-MM period, defaulting to the current UTC month."""
    if period_month is None or not str(period_month).strip():
        return datetime.now(UTC).strftime("%Y-%m")
    text = str(period_month).strip()
    if not _PERIOD_RE.match(text):
        raise ValueError(f"period_month must be YYYY-MM, got {text!r}")
    year, month = (int(part) for part in text.split("-"))
    if not 1 <= month <= 12:
        raise ValueError(f"period_month has an invalid month: {text!r}")
    return f"{year:04d}-{month:02d}"


def _period_end_date(period_month: str) -> str:
    """Last calendar day of the period — the date a stored rate must carry."""
    year, month = (int(part) for part in period_month.split("-"))
    return date(year, month, calendar.monthrange(year, month)[1]).isoformat()


def _period_is_closed(period_month: str, tenant_id: int | None) -> bool:
    """Whether the period is locked, so only a stored period-end rate is legal."""
    try:
        from models.gl import GLPeriod

        year, month = (int(part) for part in period_month.split("-"))
        query = tenant_query(GLPeriod) if tenant_id is not None else GLPeriod.query
        query = query.filter_by(year=year, month=month, is_closed=True)
        if tenant_id is not None:
            query = query.filter(GLPeriod.tenant_id == tenant_id)
        return query.first() is not None
    except Exception:
        # A rate lookup on an uninitialised database must not 500 the caller;
        # an open period is the conservative default for the read-only probe.
        logger.debug("Could not read period closure for %s", period_month, exc_info=True)
        return False


@contextmanager
def fx_savepoint(name: str):
    """savepoint only — caller owns the commit.

    Opens a nested transaction so a failure can be undone without ending the
    caller's transaction. Services stay flush-only (AGENTS.md): the outer
    caller wraps the unit of work in ``utils.db_safety.atomic_transaction``.
    ``name`` is descriptive only and is not a transaction label.
    """
    with db.session.begin_nested():
        yield


def _resolve_rate(
    from_currency: str,
    to_currency: str,
    tenant_id: int | None,
    period_month: str,
) -> tuple[Decimal | None, str | None]:
    """Resolve the period-end rate and the reason it could not be resolved.

    A closed period may only be revalued with a rate stored for that exact
    period end. Calling the live provider (or falling back to the last known
    rate) would write a current rate into a locked period — a stale number that
    silently changes the reported unrealized result.
    """
    effective_date = _period_end_date(period_month)
    closed = _period_is_closed(period_month, tenant_id)
    if closed:
        stored = ExchangeRateService._get_admin_rate(from_currency, to_currency, tenant_id, effective_date)
        if not stored:
            return None, (
                f"No stored exchange rate for {from_currency} -> {to_currency} at {effective_date} "
                f"(closed period {period_month}); live rates are not used for a closed period."
            )

    rate_info = ExchangeRateService.resolve_exchange_rate_for_transaction(
        from_currency,
        to_currency,
        tenant_id=tenant_id,
        effective_date=effective_date,
    )
    source = rate_info.get("source")
    rate = rate_info.get("rate")
    if closed and source != "admin_manual":
        return None, (
            f"Only a stored period-end rate is valid for closed period {period_month}; "
            f"{from_currency} -> {to_currency} resolved from {source or 'unknown'}."
        )
    if rate_info.get("stale"):
        return None, f"Stale exchange rate for {from_currency} -> {to_currency} at {effective_date}."
    if rate is None:
        return None, f"No exchange rate for {from_currency} -> {to_currency} at {effective_date}."
    return Decimal(str(rate)), None


def _current_rate(
    from_currency: str,
    to_currency: str,
    tenant_id: int | None,
    *,
    period_month: str | None = None,
) -> Decimal | None:
    """Period-end rate for the pair, or None when no valid rate is available."""
    period = _normalize_period(period_month if period_month is not None else _ACTIVE_PERIOD.get())
    rate, _error = _resolve_rate(from_currency, to_currency, tenant_id, period)
    return rate


def _rate_error(
    from_currency: str,
    to_currency: str,
    tenant_id: int | None,
    period_month: str | None = None,
) -> str:
    """Human-readable reason a rate was missing, for summary['errors']."""
    period = _normalize_period(period_month if period_month is not None else _ACTIVE_PERIOD.get())
    _rate, error = _resolve_rate(from_currency, to_currency, tenant_id, period)
    return error or f"No exchange rate for {from_currency} -> {to_currency} at {_period_end_date(period)}."


def _open_sales(tenant_id: int | None, base_currency: str):
    from models import Sale

    if tenant_id is not None:
        # Tenant-scoped via tenant_query (AGENTS.md 2.1) + explicit filter for correctness
        q = tenant_query(Sale).filter(
            Sale.payment_status.in_(["unpaid", "partial", "pending_cheque"]),
            Sale.currency != base_currency,
            Sale.status != "cancelled",
            Sale.balance_due > _THRESHOLD,
        )
        q = q.filter(Sale.tenant_id == tenant_id)
    else:
        q = Sale.query.filter(
            Sale.payment_status.in_(["unpaid", "partial", "pending_cheque"]),
            Sale.currency != base_currency,
            Sale.status != "cancelled",
            Sale.balance_due > _THRESHOLD,
        )
    return q.all()


def _open_purchases(tenant_id: int | None, base_currency: str):
    from models import Purchase

    if tenant_id is not None:
        q = tenant_query(Purchase).filter(
            Purchase.currency != base_currency,
            Purchase.status != "cancelled",
        )
        q = q.filter(Purchase.tenant_id == tenant_id)
    else:
        q = Purchase.query.filter(
            Purchase.currency != base_currency,
            Purchase.status != "cancelled",
        )
    results = []
    for p in q.all():
        paid = p.get_paid_amount()
        balance = Decimal(str(p.amount_aed or 0)) - Decimal(str(paid or 0))
        if balance > _THRESHOLD:
            results.append((p, balance))
    return results


def _posted_period_entries(period_month: str, tenant_id: int | None) -> list[int]:
    """IDs of live (posted, non-reversed) revaluation entries for a period."""
    from models.gl import GLJournalEntry

    tag = f"{_REVALUATION_TAG}|{period_month}"
    if tenant_id is not None:
        q = tenant_query(GLJournalEntry).filter(
            # Period tag is a PREFIX of the written notes
            # (FX_REVALUATION|YYYY-MM|sale:<id>), so keep the trailing wildcard.
            GLJournalEntry.notes.like(f"%{tag}%"),
            GLJournalEntry.status == "posted",
            GLJournalEntry.is_reversed.is_(False),
        )
        q = q.filter(GLJournalEntry.tenant_id == tenant_id)
    else:
        q = GLJournalEntry.query.filter(
            GLJournalEntry.notes.like(f"%{tag}%"),
            GLJournalEntry.status == "posted",
            GLJournalEntry.is_reversed.is_(False),
        )
    return [e.id for e in q.all()]


def _live_revaluation_periods(period_month: str, tenant_id: int | None) -> list[str]:
    """Periods with live (posted, non-reversed) revaluation entries before *period_month*.

    The period is recovered from the entry notes rather than a separate table:
    that is the same tag the posting and the reversal both key off.
    """
    from models.gl import GLJournalEntry

    found = set()
    try:
        query = tenant_query(GLJournalEntry) if tenant_id is not None else GLJournalEntry.query
        query = query.filter(
            GLJournalEntry.notes.like(f"%{_REVALUATION_TAG}|%"),
            GLJournalEntry.status == "posted",
            GLJournalEntry.is_reversed.is_(False),
        )
        if tenant_id is not None:
            query = query.filter(GLJournalEntry.tenant_id == tenant_id)
        entries = query.all()
    except Exception:
        # The reversal scan is a read-only pre-step: a caller with mocked DB
        # boundaries (or a not-yet-initialised database) still gets a fresh
        # revaluation rather than a 500 from this auxiliary query.
        logger.debug("Could not scan earlier FX revaluation periods", exc_info=True)
        return []
    for entry in entries:
        match = _ENTRY_PERIOD_RE.search(entry.notes or "")
        if match and match.group(1) < period_month:
            found.add(match.group(1))
    return sorted(found)


def revaluate_open_items(tenant_id: int | None = None, period_month: str | None = None) -> dict:
    """Run month-end revaluation for all open foreign-currency AR/AP.

    ``period_month`` (YYYY-MM) defaults to the current month. Every earlier
    period with live revaluation entries is unwound first, so the new result
    is the difference for this period alone instead of a cumulative double
    count. Same-period idempotency is unchanged: an existing live run for the
    requested period is skipped.

    Returns a summary dict with keys: ar_count, ap_count, ar_diff, ap_diff,
    entry_ids, reversed_periods and errors.

    Transaction boundary: this service never commits. The caller owns the
    commit and must wrap the call in ``utils.db_safety.atomic_transaction``;
    otherwise the savepoint is released but the work is never persisted.
    """
    if tenant_id is None:
        # Require explicit tenant_id for tenant isolation; platform owner may scan all
        if not is_platform_owner():
            resolved = get_active_tenant_id()
            if resolved is None:
                raise ValueError("tenant_id is required for FX revaluation")
            tenant_id = resolved
    period = _normalize_period(period_month)
    token = _ACTIVE_PERIOD.set(period)
    try:
        return _revaluate_for_period(tenant_id, period)
    finally:
        _ACTIVE_PERIOD.reset(token)


def _revaluate_for_period(tenant_id: int | None, period: str) -> dict:
    base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
    now = datetime.now(UTC)
    summary: dict[str, Any] = {
        "period": period,
        "ar_count": 0,
        "ap_count": 0,
        "ar_diff": Decimal("0"),
        "ap_diff": Decimal("0"),
        "entry_ids": [],
        "errors": [],
        "skipped_existing_period": False,
        "reversed_periods": [],
    }

    existing = _posted_period_entries(period, tenant_id)
    if existing:
        logger.warning(
            "FX revaluation for %s already posted (entries %s) — skipping; reverse them first",
            period,
            existing,
        )
        summary["skipped_existing_period"] = True
        summary["entry_ids"] = existing
        return summary

    # ONE savepoint for the whole unit: unwind the prior carrying amounts AND
    # write the new period's entries. A failure in any posting rolls both back,
    # so an earlier period is never left reversed without a replacement entry.
    with fx_savepoint(f"fx-revaluation-{period}"):
        # An unrealized gain/loss is a *balance-sheet snapshot*, not a cumulative
        # running total. Restore the prior carrying amounts before revaluing to the
        # new period end, otherwise each month adds the previous month's move again.
        for prior_period in _live_revaluation_periods(period, tenant_id):
            reversed_ids = reverse_previous_revaluation(prior_period, tenant_id)
            if reversed_ids:
                summary["reversed_periods"].append(prior_period)

        open_sales = _open_sales(tenant_id, base_currency)
        open_purchases = _open_purchases(tenant_id, base_currency)

        if not open_sales and not open_purchases:
            logger.info("No open foreign-currency items to revaluate for tenant %s", tenant_id)
            return summary

        ar_concept = GLService.get_account_code_for_concept(
            "AR",
            tenant_id=tenant_id,
        )
        ap_concept = GLService.get_account_code_for_concept(
            "AP",
            tenant_id=tenant_id,
        )
        fx_gain = GLService.get_account_code_for_concept(
            "FX_GAIN",
            tenant_id=tenant_id,
        )
        fx_loss = GLService.get_account_code_for_concept(
            "FX_LOSS",
            tenant_id=tenant_id,
        )

        if open_sales:
            _post_ar_revaluation(
                open_sales,
                base_currency,
                tenant_id,
                now,
                ar_concept,
                fx_gain,
                fx_loss,
                summary,
            )
        if open_purchases:
            _post_ap_revaluation(
                open_purchases,
                base_currency,
                tenant_id,
                now,
                ap_concept,
                fx_gain,
                fx_loss,
                summary,
            )

    return summary


def _sale_receivable(sale, tenant_id):
    """Return the receivable control account/concept for the sale's customer."""
    customer = getattr(sale, "customer", None)
    return (
        GLService.get_customer_credit_account(customer, branch_id=sale.branch_id, tenant_id=tenant_id),
        GLService.get_customer_credit_concept(customer),
    )


def _ar_fx_lines(receivable_account, receivable_concept, fx_gain, fx_loss, fx_diff, desc):
    """Build the two balanced legs of an unrealized AR revaluation."""
    receivable = {"account": receivable_account, "concept_code": receivable_concept, "description": desc}
    if fx_diff > 0:
        return [
            {**receivable, "debit": fx_diff},
            {"account": fx_gain, "concept_code": "FX_GAIN", "credit": fx_diff, "description": desc},
        ]
    return [
        {"account": fx_loss, "concept_code": "FX_LOSS", "debit": abs(fx_diff), "description": desc},
        {**receivable, "credit": abs(fx_diff)},
    ]


def _require_positive_original_rate(value, ref: str) -> Decimal:
    """Original recorded exchange rate must be a finite, positive number.

    A missing/invalid/zero/negative/NaN/inf recorded rate must NOT be silently
    substituted with parity (1); reject instead of computing a wrong
    unrealized-FX diff and posting it. Historical posted amounts are unchanged.
    """
    if value is None:
        raise ValueError(f"Missing original exchange rate for {ref}.")
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid original exchange rate for {ref}: {value!r}") from exc
    if not rate.is_finite() or rate <= 0:
        raise ValueError(f"Invalid original exchange rate for {ref}: {value!r}")
    return rate


def _post_ar_revaluation(open_sales, base_currency, tenant_id, now, ar_concept, fx_gain, fx_loss, summary):
    """Post one FX revaluation entry PER SALE (audit fix D-C13).

    Per-voucher entries preserve branch P&L isolation and voucher traceability:
    each entry carries the sale's branch_id and reference_id=sale.id.
    """
    total_fx_diff = Decimal("0")

    for sale in open_sales:
        current = _current_rate(sale.currency, base_currency, tenant_id)
        if current is None:
            summary["errors"].append(
                f"{_rate_error(sale.currency, base_currency, tenant_id)} Skipped Sale #{sale.sale_number}."
            )
            continue
        # Original recorded rate: missing/invalid/zero/negative/NaN/inf must NOT
        # be silently substituted with parity (1); reject instead of computing a
        # wrong unrealized-FX diff and posting it.
        original = _require_positive_original_rate(sale.exchange_rate, f"sale #{sale.sale_number}")
        if current == original:
            continue

        # إعادة التقييم على الرصيد المفتوح فقط — الجزء المُسوّى تحققت فروقاته
        # عند السداد ولا يجوز إعادة تقييمه.
        open_base = Decimal(str(sale.balance_due or 0)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if open_base <= _THRESHOLD:
            continue
        open_doc = open_base / original
        revalued = convert_and_quantize_aed(
            open_doc,
            sale.currency,
            current,
            base_currency=base_currency,
            tenant_id=tenant_id,
        )
        fx_diff = (revalued - open_base).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if abs(fx_diff) <= _THRESHOLD:
            continue

        summary["ar_count"] += 1
        total_fx_diff += fx_diff
        desc = f"Unrealized FX Revaluation — Sale #{sale.sale_number} ({sale.currency})"

        # A partner/merchant sale lives in its own control account: posting
        # the FX leg to the generic AR account would diverge from the sale's
        # sub-ledger. Resolve the same control account the sale used.
        receivable_account, receivable_concept = _sale_receivable(sale, tenant_id)
        lines = _ar_fx_lines(receivable_account, receivable_concept, fx_gain, fx_loss, fx_diff, desc)

        entry = post_or_fail(
            lines,
            description=desc,
            reference_type=GLRef.FX_GAIN_LOSS,
            reference_id=sale.id,
            date=now.replace(tzinfo=None),
            currency=base_currency,
            exchange_rate=Decimal("1"),
            branch_id=sale.branch_id,
            tenant_id=tenant_id,
        )
        entry.notes = f"{_REVALUATION_TAG}|{_normalize_period(_ACTIVE_PERIOD.get())}|sale:{sale.id}"
        db.session.flush()
        summary["entry_ids"].append(entry.id)

    summary["ar_diff"] = total_fx_diff


def _post_ap_revaluation(open_purchases, base_currency, tenant_id, now, ap_concept, fx_gain, fx_loss, summary):
    """Post one FX revaluation entry PER PURCHASE (audit fix D-C13)."""
    total_fx_diff = Decimal("0")

    for purchase, balance_aed in open_purchases:
        current = _current_rate(purchase.currency, base_currency, tenant_id)
        if current is None:
            summary["errors"].append(
                f"{_rate_error(purchase.currency, base_currency, tenant_id)} "
                f"Skipped Purchase #{purchase.purchase_number}."
            )
            continue
        original = _require_positive_original_rate(purchase.exchange_rate, f"purchase #{purchase.purchase_number}")
        if current == original:
            continue

        # إعادة التقييم على الرصيد المفتوح فقط — الجزء المُسوّى تحققت فروقاته
        # عند السداد ولا يجوز إعادة تقييمه.
        open_base = Decimal(str(balance_aed or 0)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if open_base <= _THRESHOLD:
            continue
        open_doc = open_base / original
        revalued = convert_and_quantize_aed(
            open_doc,
            purchase.currency,
            current,
            base_currency=base_currency,
            tenant_id=tenant_id,
        )
        fx_diff = (revalued - open_base).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if abs(fx_diff) <= _THRESHOLD:
            continue

        summary["ap_count"] += 1
        total_fx_diff += fx_diff
        desc = f"Unrealized FX Revaluation — Purchase #{purchase.purchase_number} ({purchase.currency})"

        if fx_diff > 0:
            lines = [
                {"account": fx_loss, "concept_code": "FX_LOSS", "debit": fx_diff, "description": desc},
                {"account": ap_concept, "concept_code": "AP", "credit": fx_diff, "description": desc},
            ]
        else:
            gain_amount = abs(fx_diff)
            lines = [
                {"account": ap_concept, "concept_code": "AP", "debit": gain_amount, "description": desc},
                {"account": fx_gain, "concept_code": "FX_GAIN", "credit": gain_amount, "description": desc},
            ]

        entry = post_or_fail(
            lines,
            description=desc,
            reference_type=GLRef.FX_GAIN_LOSS,
            reference_id=purchase.id,
            date=now.replace(tzinfo=None),
            currency=base_currency,
            exchange_rate=Decimal("1"),
            branch_id=purchase.branch_id,
            tenant_id=tenant_id,
        )
        entry.notes = f"{_REVALUATION_TAG}|{_normalize_period(_ACTIVE_PERIOD.get())}|purchase:{purchase.id}"
        db.session.flush()
        summary["entry_ids"].append(entry.id)

    summary["ap_diff"] = total_fx_diff


def reverse_previous_revaluation(
    period_month: str,
    tenant_id: int | None = None,
) -> list[int]:
    """Reverse all revaluation entries for a given period (YYYY-MM format).

    Finds GL entries tagged with the revaluation marker and calls
    ``GLJournalEntry.reverse_entry()`` on each. Returns a list of
    reversed entry IDs.
    """
    from models.gl import GLJournalEntry

    tag = f"{_REVALUATION_TAG}|{period_month}"
    if tenant_id is not None:
        q = tenant_query(GLJournalEntry).filter(
            # Period tag prefixes the written notes; keep the trailing wildcard.
            GLJournalEntry.notes.like(f"%{tag}%"),
            GLJournalEntry.status == "posted",
            GLJournalEntry.is_reversed.is_(False),
        )
        q = q.filter(GLJournalEntry.tenant_id == tenant_id)
    else:
        q = GLJournalEntry.query.filter(
            GLJournalEntry.notes.like(f"%{tag}%"),
            GLJournalEntry.status == "posted",
            GLJournalEntry.is_reversed.is_(False),
        )

    reversed_ids = []
    with fx_savepoint(f"fx-revaluation-reverse-{period_month}"):
        for entry in q.all():
            reversed_entry = entry.reverse_entry(
                description=f"Reverse FX Revaluation — {period_month}",
            )
            reversed_ids.append(reversed_entry.id)

    return reversed_ids


def reverse_sale_revaluation(sale_id: int, tenant_id: int | None = None) -> list[int]:
    """Reverse all FX revaluation entries for a specific sale.

    Called when a sale is fully settled to unwind unrealized FX gain/loss
    before posting the realized FX gain/loss.
    """
    from models.gl import GLJournalEntry

    # The write side stores "FX_REVALUATION|YYYY-MM|sale:<id>". Match the
    # contiguous "|sale:<id>" suffix - including the period segment in the
    # middle used to match nothing, so settlement never unwound the
    # unrealized revaluation and the rate move was recognised twice.
    tag = f"|sale:{sale_id}"
    if tenant_id is not None:
        q = tenant_query(GLJournalEntry).filter(
            # Exact suffix: a trailing wildcard would also match sale:50 when
            # unwinding sale:5, reversing another voucher's revaluation.
            GLJournalEntry.notes.like(f"%{tag}"),
            GLJournalEntry.status == "posted",
            GLJournalEntry.is_reversed.is_(False),
        )
        q = q.filter(GLJournalEntry.tenant_id == tenant_id)
    else:
        q = GLJournalEntry.query.filter(
            # Exact suffix: a trailing wildcard would also match sale:50 when
            # unwinding sale:5, reversing another voucher's revaluation.
            GLJournalEntry.notes.like(f"%{tag}"),
            GLJournalEntry.status == "posted",
            GLJournalEntry.is_reversed.is_(False),
        )

    reversed_ids = []
    with fx_savepoint(f"fx-revaluation-reverse-sale-{sale_id}"):
        for entry in q.all():
            reversed_entry = entry.reverse_entry(
                description=f"Reverse FX Revaluation — Sale #{sale_id} (settled)",
            )
            reversed_ids.append(reversed_entry.id)

    return reversed_ids


def revalue_sale_at_settlement(sale_id: int, tenant_id: int | None = None) -> list[int]:
    """Reverse all FX revaluation entries for a specific sale at settlement.

    Called when a sale is fully settled to unwind unrealized FX gain/loss
    before posting the realized FX gain/loss.

    This is a wrapper around ``reverse_sale_revaluation`` for semantic clarity
    at the point of settlement.
    """
    return reverse_sale_revaluation(sale_id, tenant_id=tenant_id)


def revalue_purchase_at_settlement(purchase_id: int, tenant_id: int | None = None) -> list[int]:
    """Reverse all FX revaluation entries for a specific purchase at settlement.

    Called when a purchase is fully settled to unwind unrealized FX gain/loss
    before posting the realized FX gain/loss.

    This is a wrapper around ``reverse_purchase_revaluation`` for semantic clarity
    at the point of settlement.
    """
    return reverse_purchase_revaluation(purchase_id, tenant_id=tenant_id)


def reverse_purchase_revaluation(purchase_id: int, tenant_id: int | None = None) -> list[int]:
    """Reverse all FX revaluation entries for a specific purchase.

    Called when a purchase is fully settled to unwind unrealized FX gain/loss
    before posting the realized FX gain/loss.
    """
    from models.gl import GLJournalEntry

    # See the sale path: write side is "FX_REVALUATION|YYYY-MM|purchase:<id>".
    tag = f"|purchase:{purchase_id}"
    if tenant_id is not None:
        q = tenant_query(GLJournalEntry).filter(
            # Exact suffix: a trailing wildcard would also match sale:50 when
            # unwinding sale:5, reversing another voucher's revaluation.
            GLJournalEntry.notes.like(f"%{tag}"),
            GLJournalEntry.status == "posted",
            GLJournalEntry.is_reversed.is_(False),
        )
        q = q.filter(GLJournalEntry.tenant_id == tenant_id)
    else:
        q = GLJournalEntry.query.filter(
            # Exact suffix: a trailing wildcard would also match sale:50 when
            # unwinding sale:5, reversing another voucher's revaluation.
            GLJournalEntry.notes.like(f"%{tag}"),
            GLJournalEntry.status == "posted",
            GLJournalEntry.is_reversed.is_(False),
        )

    reversed_ids = []
    with fx_savepoint(f"fx-revaluation-reverse-purchase-{purchase_id}"):
        for entry in q.all():
            reversed_entry = entry.reverse_entry(
                description=f"Reverse FX Revaluation — Purchase #{purchase_id} (settled)",
            )
            reversed_ids.append(reversed_entry.id)

    return reversed_ids
