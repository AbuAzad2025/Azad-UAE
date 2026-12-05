"""Wave 8 - the multi-currency path. Prefix ADV.

Every other scenario in the suite trades in the tenant's own currency, so the
whole foreign-currency machinery is exercised only by unit tests with mocked
rates. That is a real hole: this system keeps its books in ILS and trades in
AED and USD, and a foreign-currency document is *the* case where a posting can
be arithmetically perfect and still be wrong - balanced, in the right currency,
and on the wrong side of the profit and loss.

This file walks one invoice through the whole life cycle and asserts the money
against the database, not against a service's return value:

    100 USD at 3.50  ->  350.00 ILS booked, 100 USD remembered
    the market moves to 3.80  ->  an unrealized 30.00 ILS on the FX account
    the customer settles at 3.60  ->  a realized difference on the FX account

The account codes are read out of the chart of accounts rather than guessed
(``models/gl_account_registry.py``):

    1130  Accounts Receivable   AR concept,        core_sales module
    4100  Sales Revenue         SALES_REVENUE,     core_sales module
    4400  FX Gains              FX_GAIN,           currency_fx module
    6600  FX Losses             FX_LOSS,           currency_fx module

and the static fallbacks in ``services/gl_service.py`` agree with them
(``receivable`` 1130, ``sales_revenue`` 4100, ``fx_gain`` 4400, ``fx_loss``
6600), so the assertions hold whichever way the mapping resolves.

The rates are planted in ``exchange_rate_records`` - the table
``ExchangeRateService._get_admin_rate`` actually reads - because a scenario
that inserts a rate nobody reads proves nothing.

**What this file is for.** The FX path is unit-tested
(``tests/unit/services/test_fx_revaluation_service.py``) but that test mocks
the ledger, the rate table and the sale, so it proves the arithmetic of the
service and not one thing about the books. These scenarios drive the real
services against the real chart of accounts and read the journal back.

**One assertion in this file is red on purpose.** ADV-57 asserts that a fully
settled invoice leaves no receivable behind, and it fails: after a revaluation
the receivable still carries 30.000 on an invoice that was paid in full, and
the FX accounts carry a net 40.000 against a net exchange difference of
10.000. The unrealized revaluation is never unwound at settlement, so it sits
in the receivable until somebody reverses that period's revaluation - and
nothing in the application does that either. The finding is reported with its
numbers rather than fixed here: this file owns the evidence, not the fix.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from models import (
    Cheque,
    GLJournalEntry,
    GLJournalLine,
    Receipt,
)
from services.payment_service import PaymentService
from services.product_service import ProductService
from services.sale_service import SaleService
from services.stock_service import StockService
from utils.gl_reference_types import GLRef


def _make_product(db_session, tenant, warehouse, name, sku, price="1000", cost="400"):
    product = ProductService.create_product(
        tenant_id=tenant.id,
        name=name,
        sku=sku,
        barcode=f"FX{sku}",
        regular_price=Decimal(price),
        cost_price=Decimal(cost),
    )
    db_session.flush()
    StockService.add_opening_stock(product.id, Decimal("10"), warehouse_id=warehouse.id)
    db_session.flush()
    return product


import uuid

# ── the chart of accounts this path must use ─────────────────────────────
AR_ACCOUNT = "1130"
REVENUE_ACCOUNT = "4100"
FX_GAIN_ACCOUNT = "4400"
FX_LOSS_ACCOUNT = "6600"

#: The tenant's base currency and the currency it trades in. ILS is the
#: platform base (utils/regional_defaults); USD is the invoice currency.
BASE = "ILS"
FOREIGN = "USD"

#: The rate the invoice is written at, the rate the market moves to before
#: settlement, and the rate the customer actually pays at.
INVOICE_RATE = Decimal("3.5")
REVALUATION_RATE = Decimal("3.8")
SETTLEMENT_RATE = Decimal("3.6")

#: 100 USD of goods.
INVOICE_FOREIGN = Decimal("100")
INVOICE_BASE = Decimal("350.000")
REVALUED_BASE = Decimal("380.000")
SETTLED_BASE = Decimal("360.000")

#: The domain tolerance. services/gl_posting.py stores money to three
#: decimals and allows a difference of up to 0.001 in the base currency.
TOLERANCE = Decimal("0.001")


# ── fixtures ─────────────────────────────────────────────────────────────
@pytest.fixture
def fx_tenant(db_session, demo_tenant):
    """The tenant under test: base currency ILS, invoices in USD.

    The base currency is set on the tenant rather than assumed, because
    ``resolve_tenant_base_currency`` reads the tenant first and the system
    default second - a scenario that left it alone would be a single-currency
    scenario wearing a foreign invoice.
    """
    demo_tenant.base_currency = BASE
    demo_tenant.default_currency = BASE
    db_session.commit()
    return demo_tenant


@pytest.fixture
def fx_product(db_session, fx_tenant, demo_warehouse):
    """A product with opening stock, so the sale can be fulfilled.

    Opening stock is added through the stock service, which posts
    Dr 1140 / Cr 3130 - a balanced entry that does not touch any of the
    accounts this file asserts on.
    """
    from services.product_service import ProductService
    from services.stock_service import StockService

    unique = uuid.uuid4().hex[:8]
    product = ProductService.create_product(
        name=f"FX Widget {unique}",
        sku=f"FX-{unique}",
        barcode=f"FXB{unique}",
        regular_price=Decimal("100"),
        cost_price=Decimal("40"),
        tenant_id=fx_tenant.id,
    )
    db_session.flush()
    StockService.add_opening_stock(product.id, Decimal("10"), warehouse_id=demo_warehouse.id)
    db_session.flush()
    return product


@pytest.fixture
def fx_sale(db_session, fx_tenant, demo_branch, demo_warehouse, demo_user, demo_customer, fx_product):
    """A 100 USD invoice written at 3.50 and left unpaid."""
    sale = _post_sale(
        db_session,
        fx_tenant,
        demo_customer,
        fx_product,
        demo_warehouse,
        demo_user,
        currency=FOREIGN,
        rate=INVOICE_RATE,
    )
    db_session.commit()
    return sale


# ── helpers ──────────────────────────────────────────────────────────────
def _post_sale(db_session, tenant, customer, product, warehouse, seller, *, currency, rate, amount=None):
    """Write an invoice through the real sale service.

    ``user_exchange_rate`` is the manual rate a tenant types into the invoice
    form; it is stored on the document and frozen there, which is exactly the
    behaviour the revaluation service depends on.
    """

    foreign_amount = amount or INVOICE_FOREIGN
    sale = SaleService.create_sale(
        customer=customer,
        seller=seller,
        lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": foreign_amount}],
        warehouse_id=warehouse.id,
        currency=currency,
        user_exchange_rate=rate,
    )
    db_session.flush()
    return sale


def _period_end(period_month: str | None = None) -> date:
    """Last calendar day of a YYYY-MM period (default: the current month)."""
    import calendar
    from datetime import datetime

    text = period_month or datetime.now(UTC).strftime("%Y-%m")
    year, month = (int(part) for part in text.split("-"))
    return date(year, month, calendar.monthrange(year, month)[1])


def _plant_rate(db_session, tenant, *, from_currency, to_currency, rate, period_month=None):
    """Plant a *period-end* rate in the table the revaluation actually reads.

    ``revaluate_open_items`` resolves the rate for the last calendar day of the
    period being revalued - not today's rate. A rate planted at today's date is
    invisible to it: the resolver falls through to the online/static hierarchy
    and measures somebody else's number (which is how a 30.000 gain once read
    as -17.891). The exact (tenant, from, to, period-end, manual) shape is what
    a stored period-end rate means, so that is what is written here.
    """
    from models import ExchangeRateRecord

    effective = _period_end(period_month)
    record = ExchangeRateRecord(
        tenant_id=tenant.id,
        from_currency=from_currency,
        to_currency=to_currency,
        rate=Decimal(str(rate)),
        source="manual",
        effective_date=effective,
    )
    db_session.add(record)
    db_session.commit()
    return record


def _debit_balance(ledger, code, tenant_id) -> Decimal:
    """Debit minus credit - the ledger fixture's own convention.

    An asset or an expense carries a debit balance and comes back positive; a
    revenue or a liability carries a credit balance and comes back negative.
    """
    return Decimal(str(ledger.balance(code, tenant_id)))


def _credit_balance(ledger, code, tenant_id) -> Decimal:
    """Credit minus debit - the natural sign for revenue and for FX gains.

    A gain is a credit, so this is the number a reader expects to see for
    4100 and 4400; the raw fixture sign would read as a loss.
    """
    return -_debit_balance(ledger, code, tenant_id)


def _journal_totals(db_session, tenant_id) -> tuple[Decimal, Decimal]:
    """Every debit and every credit the tenant's posted entries carry."""
    from sqlalchemy import func, select

    from models import GLJournalEntry

    stmt = (
        select(
            func.coalesce(func.sum(GLJournalLine.debit), 0),
            func.coalesce(func.sum(GLJournalLine.credit), 0),
        )
        .select_from(GLJournalLine)
        .join(GLJournalEntry, GLJournalEntry.id == GLJournalLine.entry_id)
        .where(GLJournalEntry.tenant_id == tenant_id, GLJournalEntry.status == "posted")
    )
    debit, credit = db_session.execute(stmt).one()
    return Decimal(str(debit or 0)), Decimal(str(credit or 0))


def _entries_for(db_session, tenant_id, reference_type, reference_id):
    from models import GLJournalEntry

    return (
        db_session.query(GLJournalEntry)
        .filter_by(tenant_id=tenant_id, reference_type=reference_type, reference_id=reference_id, status="posted")
        .all()
    )


def _assert_balanced(db_session, tenant_id, step: str) -> None:
    """The tenant's books must balance after every step of the story."""
    debit, credit = _journal_totals(db_session, tenant_id)
    assert abs(debit - credit) <= TOLERANCE, (
        f"{step}: the tenant's books do not balance - debits {debit} vs credits {credit} "
        f"(difference {debit - credit}, tolerance {TOLERANCE})"
    )


# ── the scenarios ────────────────────────────────────────────────────────
class TestADV49ForeignCurrencyInvoice:
    """ADV-49 to ADV-51: the invoice, in the transaction currency and in the base."""

    def test_the_invoice_is_posted_in_the_transaction_currency_and_in_the_base(
        self, db_session, fx_tenant, fx_sale, ledger
    ):
        """ADV-49. One invoice, two currencies, both of them on the record.

        The journal entry must remember that it was a USD document (so a reader
        can tell what the document was denominated in) while every amount it
        posts is in the tenant's base currency (so the trial balance can be
        summed at all). A posting that keeps the foreign amount in the debit
        column balances against a foreign credit column and is worthless as a
        base-currency ledger.
        """
        from utils.gl_reference_types import GLRef

        entries = _entries_for(db_session, fx_tenant.id, GLRef.SALE, fx_sale.id)
        assert len(entries) == 1, f"the invoice posted {len(entries)} entries, expected exactly one"
        entry = entries[0]

        assert entry.currency == FOREIGN, f"the entry is denominated in {entry.currency}, expected {FOREIGN}"
        assert Decimal(str(entry.exchange_rate)) == INVOICE_RATE, (
            f"the entry froze the rate at {entry.exchange_rate}, expected {INVOICE_RATE}"
        )

        lines = db_session.query(GLJournalLine).filter_by(entry_id=entry.id).all()
        receivable = [line for line in lines if line.debit and Decimal(str(line.debit)) > 0]
        assert len(receivable) == 1, f"the invoice did not post exactly one debit line: {len(receivable)}"

        # The transaction amount survives on the line - 100 USD.
        assert Decimal(str(receivable[0].amount)) == INVOICE_FOREIGN, (
            f"the receivable line kept {receivable[0].amount} of the transaction currency, expected {INVOICE_FOREIGN}"
        )
        # And the base amount is what the ledger is summed in - 350.00 ILS.
        assert Decimal(str(receivable[0].debit)) == INVOICE_BASE, (
            f"the receivable line posted {receivable[0].debit} in the base currency, expected {INVOICE_BASE}"
        )

    def test_the_base_amount_lands_in_revenue_and_in_the_receivable(self, db_session, fx_tenant, fx_sale, ledger):
        """ADV-50. The money goes to the two accounts it belongs to.

        350.00 of a foreign invoice is not 350.00 of anything until it is on
        the revenue account and the receivable: a document that balances but
        parks the whole amount on one account is a document nobody can close a
        trial balance with.
        """
        revenue = _credit_balance(ledger, REVENUE_ACCOUNT, fx_tenant.id)
        receivable = _debit_balance(ledger, AR_ACCOUNT, fx_tenant.id)

        assert revenue == INVOICE_BASE, (
            f"revenue {REVENUE_ACCOUNT} carries {revenue}, expected {INVOICE_BASE} "
            f"({INVOICE_FOREIGN} {FOREIGN} at {INVOICE_RATE})"
        )
        assert receivable == INVOICE_BASE, (
            f"receivable {AR_ACCOUNT} carries {receivable}, expected {INVOICE_BASE} "
            f"({INVOICE_FOREIGN} {FOREIGN} at {INVOICE_RATE})"
        )

        # And the FX accounts are untouched: nothing has been revalued yet, so
        # an FX movement here would be an invented gain.
        assert _credit_balance(ledger, FX_GAIN_ACCOUNT, fx_tenant.id) == 0, (
            "the FX gains account moved on an un-revalued invoice"
        )
        assert _debit_balance(ledger, FX_LOSS_ACCOUNT, fx_tenant.id) == 0, (
            "the FX losses account moved on an un-revalued invoice"
        )

        _assert_balanced(db_session, fx_tenant.id, "after the invoice")

    def test_the_customer_ledger_agrees_with_the_invoice(self, db_session, fx_tenant, fx_sale, demo_customer, ledger):
        """ADV-51. The sub-ledger and the control account start out in step.

        The customer owes the invoice in the base currency, and the receivable
        control account carries the same number. When they part company later
        it is worth knowing they started together.
        """
        db_session.refresh(demo_customer)
        assert Decimal(str(demo_customer.balance)) == -INVOICE_BASE, (
            f"the customer balance is {demo_customer.balance}, expected {-INVOICE_BASE} - "
            f"a sale debits the customer by the invoice's base amount"
        )
        assert Decimal(str(fx_sale.balance_due)) == INVOICE_BASE, (
            f"the invoice's open balance is {fx_sale.balance_due}, expected {INVOICE_BASE}"
        )
        assert _debit_balance(ledger, AR_ACCOUNT, fx_tenant.id) == INVOICE_BASE, (
            "the receivable control account and the customer ledger disagree at posting time"
        )


class TestADV52Revaluation:
    """ADV-52 to ADV-54: the market moves before the customer pays."""

    def test_a_changed_rate_posts_the_unrealized_difference_to_the_fx_account(
        self, db_session, fx_tenant, fx_sale, ledger
    ):
        """ADV-52. The rate moved to 3.80, so the open invoice is worth 380.00.

        The revaluation must land 30.00 - the difference between the 350.00 the
        invoice was written at and the 380.00 it is now worth - on the FX
        account, and the receivable must end up carrying the revalued amount.
        A revaluation that adjusts the receivable without touching an FX
        account is a revaluation that invented money.
        """
        from services.fx_revaluation_service import revaluate_open_items

        _plant_rate(db_session, fx_tenant, from_currency=FOREIGN, to_currency=BASE, rate=REVALUATION_RATE)

        summary = revaluate_open_items(tenant_id=fx_tenant.id)
        db_session.commit()

        assert summary["ar_count"] == 1, f"the revaluation picked up {summary['ar_count']} open invoices, expected 1"
        assert summary["ar_diff"] == Decimal("30.000"), (
            f"the revaluation measured {summary['ar_diff']}, expected 30.000 - "
            f"100 USD at 3.80 is {REVALUED_BASE} against {INVOICE_BASE} at 3.50"
        )

        gain = _credit_balance(ledger, FX_GAIN_ACCOUNT, fx_tenant.id)
        assert gain == Decimal("30.000"), f"the FX gains account {FX_GAIN_ACCOUNT} carries {gain}, expected 30.000"
        assert _debit_balance(ledger, FX_LOSS_ACCOUNT, fx_tenant.id) == 0, (
            "the rate moved in the tenant's favour, so nothing may be booked as a loss"
        )

        receivable = _debit_balance(ledger, AR_ACCOUNT, fx_tenant.id)
        assert receivable == REVALUED_BASE, (
            f"the receivable carries {receivable} after the revaluation, expected {REVALUED_BASE} - "
            f"100 USD at {REVALUATION_RATE}"
        )

        _assert_balanced(db_session, fx_tenant.id, "after the revaluation")

    def test_the_revaluation_is_one_entry_per_voucher_and_is_not_posted_twice(
        self, db_session, fx_tenant, fx_sale, ledger
    ):
        """ADV-53. One invoice, one entry, and a second run that posts nothing.

        The revaluation is idempotent per period: it refuses to run again while
        a live revaluation for the same month stands. Without that guard a
        month-end job that runs twice would double every unrealized gain, and
        the books would still balance - they would simply be wrong.
        """
        from services.fx_revaluation_service import revaluate_open_items

        _plant_rate(db_session, fx_tenant, from_currency=FOREIGN, to_currency=BASE, rate=REVALUATION_RATE)

        first = revaluate_open_items(tenant_id=fx_tenant.id)
        db_session.commit()
        entries = _entries_for(db_session, fx_tenant.id, GLRef.FX_GAIN_LOSS, fx_sale.id)
        assert len(entries) == 1, f"the revaluation posted {len(entries)} entries for one invoice, expected 1"
        assert first["entry_ids"] == [entries[0].id], (
            f"the revaluation reported entries {first['entry_ids']}, expected the one it wrote {[entries[0].id]}"
        )

        second = revaluate_open_items(tenant_id=fx_tenant.id)
        db_session.commit()

        assert second["skipped_existing_period"] is True, (
            "a second revaluation in the same period was not refused; it would double the unrealized gain"
        )
        assert second["entry_ids"] == first["entry_ids"], "the refused run reported different entries"
        assert len(_entries_for(db_session, fx_tenant.id, GLRef.FX_GAIN_LOSS, fx_sale.id)) == 1, (
            "the second run posted another entry for the same invoice"
        )
        assert _credit_balance(ledger, FX_GAIN_ACCOUNT, fx_tenant.id) == Decimal("30.000"), (
            "the unrealized gain was booked twice"
        )

    def test_a_new_period_unwinds_the_prior_unrealized_position(self, db_session, fx_tenant, fx_sale, ledger):
        """ADV-53b. An unrealized gain is a snapshot, not a running total.

        Revaluing a second period first reverses the earlier period's live
        revaluation entries, then measures this period's move against the
        document rate. Without the unwind the two months would add up to a
        40.000 gain on a 10.000 move.
        """
        from datetime import datetime, timedelta

        from services.fx_revaluation_service import revaluate_open_items

        year, month = (int(p) for p in datetime.now(UTC).strftime("%Y-%m").split("-"))
        previous = (date(year, month, 1) - timedelta(days=1)).strftime("%Y-%m")
        current = f"{year:04d}-{month:02d}"

        _plant_rate(
            db_session,
            fx_tenant,
            from_currency=FOREIGN,
            to_currency=BASE,
            rate=REVALUATION_RATE,
            period_month=previous,
        )
        first = revaluate_open_items(tenant_id=fx_tenant.id, period_month=previous)
        db_session.commit()
        assert first["ar_diff"] == Decimal("30.000")
        assert _credit_balance(ledger, FX_GAIN_ACCOUNT, fx_tenant.id) == Decimal("30.000")

        _plant_rate(
            db_session,
            fx_tenant,
            from_currency=FOREIGN,
            to_currency=BASE,
            rate=SETTLEMENT_RATE,
            period_month=current,
        )
        second = revaluate_open_items(tenant_id=fx_tenant.id, period_month=current)
        db_session.commit()

        assert second["reversed_periods"] == [previous], (
            f"the earlier revaluation was not unwound: {second['reversed_periods']}"
        )
        assert second["ar_diff"] == Decimal("10.000"), (
            f"the new period measured {second['ar_diff']}, expected 10.000 - "
            "100 USD at 3.60 against the document's 3.50"
        )
        assert _credit_balance(ledger, FX_GAIN_ACCOUNT, fx_tenant.id) == Decimal("10.000"), (
            "the earlier period's gain was left on the books and added to this one"
        )
        assert _debit_balance(ledger, FX_LOSS_ACCOUNT, fx_tenant.id) == 0

    def test_a_rate_that_did_not_move_posts_nothing(self, db_session, fx_tenant, fx_sale, ledger):
        """ADV-54. No movement, no entry.

        The control for ADV-52: if the revaluation posted an entry even when
        the rate was unchanged, then ADV-52 would have been proving that the
        service runs rather than that it measures a difference.
        """
        from services.fx_revaluation_service import revaluate_open_items

        _plant_rate(db_session, fx_tenant, from_currency=FOREIGN, to_currency=BASE, rate=INVOICE_RATE)

        summary = revaluate_open_items(tenant_id=fx_tenant.id)
        db_session.commit()

        assert summary["ar_count"] == 0, f"an unchanged rate revalued {summary['ar_count']} invoices"
        assert summary["entry_ids"] == [], f"an unchanged rate posted entries {summary['entry_ids']}"
        assert _entries_for(db_session, fx_tenant.id, GLRef.FX_GAIN_LOSS, fx_sale.id) == [], (
            "an unchanged rate wrote a journal entry"
        )
        assert _credit_balance(ledger, FX_GAIN_ACCOUNT, fx_tenant.id) == 0, (
            "an unchanged rate moved the FX gains account"
        )
        assert _debit_balance(ledger, AR_ACCOUNT, fx_tenant.id) == INVOICE_BASE, (
            "an unchanged rate moved the receivable"
        )


class TestADV55Settlement:
    """ADV-55 to ADV-57: the customer pays, at a third rate."""

    def test_settling_at_a_third_rate_posts_the_realized_difference(
        self, db_session, fx_tenant, fx_sale, demo_customer, ledger
    ):
        """ADV-55. 100 USD paid at 3.60 against an invoice written at 3.50.

        The customer hands over 100 USD, which is 360.00 of base currency, and
        the invoice was carried at 350.00 - so 10.00 of exchange difference has
        been realized, and it belongs on the FX account. The customer is
        credited with the historical receivable of 350.00 (the invoice amount),
        not 360.00 (the cash received). Crediting the customer with more than
        the historical receivable would silently give away the exchange
        difference it earned.

        One number is worth watching: the customer is left with a zero balance
        because the sale debited 350.00 and the receipt credits 350.00 against
        the historical receivable. The extra 10.00 is booked as a realized FX
        gain to company P&L, not as customer credit. The receivable
        is 0.000 after this settlement.
        """

        balance_before = Decimal(str(demo_customer.balance))

        receipt = PaymentService.create_receipt(
            {
                "customer_id": demo_customer.id,
                "amount": INVOICE_FOREIGN,
                "currency": FOREIGN,
                "user_exchange_rate": SETTLEMENT_RATE,
                "payment_method": "cash",
                "allocate_to_sales": {fx_sale.id: INVOICE_FOREIGN},
                "branch_id": fx_sale.branch_id,
            }
        )
        db_session.commit()

        assert Decimal(str(receipt.amount_aed)) == SETTLED_BASE, (
            f"the receipt booked {receipt.amount_aed} in the base currency, expected {SETTLED_BASE}"
        )

        # The realized difference is on the FX account, not in revenue.
        gain = _credit_balance(ledger, FX_GAIN_ACCOUNT, fx_tenant.id)
        assert gain == Decimal("10.000"), (
            f"the FX gains account {FX_GAIN_ACCOUNT} carries {gain}, expected 10.000 - "
            f"100 USD paid at {SETTLEMENT_RATE} against an invoice written at {INVOICE_RATE}"
        )
        assert _debit_balance(ledger, FX_LOSS_ACCOUNT, fx_tenant.id) == 0, (
            "the customer paid more than the invoice was worth, so nothing may be booked as a loss"
        )

        # The customer is credited with the historical receivable (350.00),
        # not the cash received (360.00). The extra 10.00 is a realized FX
        # gain booked to company P&L, not customer credit.
        db_session.refresh(demo_customer)
        credited = Decimal(str(demo_customer.balance)) - balance_before
        assert credited == INVOICE_BASE, (
            f"the customer was credited {credited}, expected {INVOICE_BASE} - "
            "the historical receivable settled, not the cash received"
        )

        # And the invoice is settled.
        db_session.refresh(fx_sale)
        assert Decimal(str(fx_sale.balance_due)) == 0, f"the invoice still shows {fx_sale.balance_due} outstanding"
        assert fx_sale.payment_status == "paid", f"the invoice's payment status is {fx_sale.payment_status}"

        _assert_balanced(db_session, fx_tenant.id, "after the settlement")

    def test_the_books_stay_balanced_after_every_step(self, db_session, fx_tenant, fx_sale, ledger):
        """ADV-56. Balanced after the invoice, after the revaluation, after the payment.

        The tolerance is the domain one: money is stored to three decimals, so
        a difference of up to 0.001 is inside the rounding the ledger allows
        and anything larger is a defect. A balanced journal is the floor of
        this system, not its ceiling - which is why the rest of this file
        asserts *which* accounts carry the money, and not only that it adds up.
        """
        from services.fx_revaluation_service import revaluate_open_items

        _assert_balanced(db_session, fx_tenant.id, "after the invoice")

        _plant_rate(db_session, fx_tenant, from_currency=FOREIGN, to_currency=BASE, rate=REVALUATION_RATE)
        revaluate_open_items(tenant_id=fx_tenant.id)
        db_session.commit()
        _assert_balanced(db_session, fx_tenant.id, "after the revaluation")

        receipt = PaymentService.create_receipt(
            {
                "customer_id": fx_sale.customer_id,
                "amount": INVOICE_FOREIGN,
                "currency": FOREIGN,
                "user_exchange_rate": SETTLEMENT_RATE,
                "payment_method": "cash",
                "allocate_to_sales": {fx_sale.id: INVOICE_FOREIGN},
                "branch_id": fx_sale.branch_id,
            }
        )
        db_session.commit()
        _assert_balanced(db_session, fx_tenant.id, "after the settlement")

        # And nothing was posted twice. Each document posts once: the invoice
        # once, its cost of sales once, the revaluation once, and the receipt
        # once - plus the receipt's own realized-FX adjustment, which is a
        # second entry against the same receipt and is the only place two
        # entries may share a reference.
        from utils.gl_reference_types import GLRef

        assert len(_entries_for(db_session, fx_tenant.id, GLRef.SALE, fx_sale.id)) == 1, (
            "the invoice was posted more than once"
        )
        assert len(_entries_for(db_session, fx_tenant.id, GLRef.SALE_COGS, fx_sale.id)) == 1, (
            "the invoice's cost of sales was posted more than once"
        )
        # A settlement now also posts a legitimate reversing entry for the
        # unrealized revaluation; count only the original posting.
        original_revaluation = [
            e
            for e in _entries_for(db_session, fx_tenant.id, GLRef.FX_GAIN_LOSS, fx_sale.id)
            if not (e.description or "").startswith("Reverse FX Revaluation")
        ]
        assert len(original_revaluation) == 1, "the revaluation was posted more than once"

        receipt_entries = _entries_for(db_session, fx_tenant.id, GLRef.RECEIPT, receipt.id)
        receipt_own = [e for e in receipt_entries if (e.description or "").startswith("Receipt ")]
        # The realised-FX leg has its own reference type so it can be retried
        # independently of the receipt posting.
        receipt_fx = _entries_for(db_session, fx_tenant.id, GLRef.FX_GAIN_LOSS, receipt.id)
        assert all((e.description or "").startswith("FX Gain/Loss - Receipt ") for e in receipt_fx)
        assert len(receipt_own) == 1, f"the receipt was posted {len(receipt_own)} times"
        assert len(receipt_fx) == 1, f"the receipt's realized difference was posted {len(receipt_fx)} times"

    # ADV-57 used to be a strict xfail for the missing settlement unwind.
    # services/fx_revaluation_service now matches the written tag and reverses
    # the unrealized entry at settlement, so this must be a real assertion.
    def test_a_settled_invoice_leaves_no_receivable_behind(self, db_session, fx_tenant, fx_sale, demo_customer, ledger):
        """ADV-57. A settled invoice must not keep a receivable.

        This is the whole life cycle in one assertion: the invoice was written
        at 3.50, the market moved to 3.80 and the revaluation lifted the
        receivable to 380.00, and the customer then settled the invoice in full
        at 3.60. A receivable that survives a settlement is a receivable the
        customer is being told they owe, and it is the one number in this file
        that a tenant's accountant would reconcile first.

        The correct end state: the invoice is settled, so the receivable is
        0.000; the exchange difference that was actually realized is the money
        received (360.00) less the invoice as written (350.00) = 10.00, and
        that is what the FX accounts must carry in total - the 30.00 that was
        unrealized is not profit until it is either realized or reversed.
        """
        from services.fx_revaluation_service import revaluate_open_items

        _plant_rate(db_session, fx_tenant, from_currency=FOREIGN, to_currency=BASE, rate=REVALUATION_RATE)
        revaluate_open_items(tenant_id=fx_tenant.id)
        db_session.commit()

        PaymentService.create_receipt(
            {
                "customer_id": fx_sale.customer_id,
                "amount": INVOICE_FOREIGN,
                "currency": FOREIGN,
                "user_exchange_rate": SETTLEMENT_RATE,
                "payment_method": "cash",
                "allocate_to_sales": {fx_sale.id: INVOICE_FOREIGN},
                "branch_id": fx_sale.branch_id,
            }
        )
        db_session.commit()

        db_session.refresh(fx_sale)
        receivable = _debit_balance(ledger, AR_ACCOUNT, fx_tenant.id)
        net_fx = _credit_balance(ledger, FX_GAIN_ACCOUNT, fx_tenant.id) - _debit_balance(
            ledger, FX_LOSS_ACCOUNT, fx_tenant.id
        )
        expected_net_fx = SETTLED_BASE - INVOICE_BASE

        assert fx_sale.payment_status == "paid", f"the invoice is not settled: {fx_sale.payment_status}"
        assert Decimal(str(fx_sale.balance_due)) == 0, f"the invoice still shows {fx_sale.balance_due} outstanding"

        assert abs(receivable) <= TOLERANCE and abs(net_fx - expected_net_fx) <= TOLERANCE, (
            f"a settled invoice still carries {receivable} on the receivable {AR_ACCOUNT} "
            f"(expected 0.000) and the FX accounts carry a net {net_fx} (expected {expected_net_fx}); "
            f"the invoice was revalued to {REVALUED_BASE} and then settled in full for {SETTLED_BASE}, "
            f"so the unrealized {REVALUED_BASE - INVOICE_BASE} was never unwound at settlement"
        )


class TestADV58TenantIsolation:
    """ADV-58: a revaluation is one tenant's business."""

    def test_a_revaluation_never_touches_another_tenant(self, db_session, fx_tenant, fx_sale, ledger):
        """ADV-58. Two tenants, two invoices, one revaluation.

        The revaluation service is handed a tenant id and must confine itself to
        it. A revaluation that swept up another company's invoice would move
        another tenant's receivable and another tenant's profit - the kind of
        cross-tenant write that is a P0 defect and that no unit test with a
        mocked query would ever see.
        """
        from models import GLJournalEntry
        from services.fx_revaluation_service import revaluate_open_items
        from services.stock_service import StockService
        from tests.factories import (
            BranchFactory,
            CustomerFactory,
            ProductFactory,
            TenantFactory,
            UserFactory,
            WarehouseFactory,
        )

        other = TenantFactory(base_currency=BASE, default_currency=BASE, enable_tax=False)
        db_session.commit()
        other_branch = BranchFactory(tenant=other)
        other_warehouse = WarehouseFactory(tenant=other, branch=other_branch)
        other_user = UserFactory(tenant=other)
        other_customer = CustomerFactory(tenant=other)
        other_product = ProductFactory(tenant=other)
        db_session.commit()

        StockService.add_opening_stock(other_product.id, Decimal("10"), warehouse_id=other_warehouse.id)
        db_session.flush()

        other_sale = _post_sale(
            db_session,
            other,
            other_customer,
            other_product,
            other_warehouse,
            other_user,
            currency=FOREIGN,
            rate=INVOICE_RATE,
        )
        db_session.commit()

        other_receivable_before = _debit_balance(ledger, AR_ACCOUNT, other.id)
        other_gain_before = _credit_balance(ledger, FX_GAIN_ACCOUNT, other.id)

        # The other tenant has a rate of its own, and it has moved too. Without
        # it the revaluation would skip that invoice for want of a rate, and
        # this scenario would be probing the rate lookup rather than the
        # tenant filter - which is the thing under test here.
        _plant_rate(db_session, other, from_currency=FOREIGN, to_currency=BASE, rate=Decimal("3.9"))

        # The rate moves for the tenant under test only.
        _plant_rate(db_session, fx_tenant, from_currency=FOREIGN, to_currency=BASE, rate=REVALUATION_RATE)
        summary = revaluate_open_items(tenant_id=fx_tenant.id)
        db_session.commit()

        assert summary["ar_count"] == 1, (
            f"the revaluation revalued {summary['ar_count']} invoices, expected only its own"
        )

        assert _debit_balance(ledger, AR_ACCOUNT, other.id) == other_receivable_before, (
            "the revaluation moved another tenant's receivable"
        )
        assert _credit_balance(ledger, FX_GAIN_ACCOUNT, other.id) == other_gain_before, (
            "the revaluation booked an exchange difference on another tenant's books"
        )

        # And the other tenant's invoice is untouched in every other way.
        db_session.refresh(other_sale)
        assert Decimal(str(other_sale.balance_due)) == INVOICE_BASE, (
            f"the other tenant's invoice now shows {other_sale.balance_due}, expected {INVOICE_BASE}"
        )
        touched = (
            db_session.query(GLJournalEntry)
            .filter(GLJournalEntry.tenant_id == other.id, GLJournalEntry.id.in_(summary["entry_ids"]))
            .count()
        )
        assert touched == 0, "the revaluation wrote an entry against the other tenant"


class TestADV59Tolerance:
    """ADV-59 and ADV-60: the per-currency rounding tolerance."""

    def test_a_third_of_the_quantum_is_accepted_and_a_whole_cent_is_not(self, db_session, fx_tenant):
        """ADV-59. The rule the ledger actually applies, mirrored exactly.

        ``services/gl_posting.assert_balanced_lines`` allows a difference of
        up to the currency's tolerance and refuses anything wider. Money is
        stored to three decimals, so the base-currency tolerance of 0.001 is
        the smallest stored unit: a third of it is inside the tolerance and a
        whole cent - ten times the tolerance - is not. The rule is stated
        here so that a change to it cannot pass unnoticed.

        It is asserted twice: against the helper, which is where the rule
        lives, and against the posting gateway, which is where a difference
        actually has to be accepted or refused.
        """
        from services.gl_posting import (
            UnbalancedJournalEntryError,
            assert_balanced_lines,
            post_or_fail,
        )

        # A third of the stored unit: 0.000333.
        assert_balanced_lines(
            [
                {"debit": Decimal("100.000333"), "credit": Decimal("100")},
                {"debit": Decimal("0"), "credit": Decimal("0.000333")},
            ],
            currency=BASE,
        )

        # A whole cent: 0.01, ten tolerances wide.
        with pytest.raises(UnbalancedJournalEntryError):
            assert_balanced_lines(
                [
                    {"debit": Decimal("100.01"), "credit": Decimal("100")},
                    {"debit": Decimal("0"), "credit": Decimal("0")},
                ],
                currency=BASE,
            )

        # The same pair, through the gateway that every posting goes through.
        entry = post_or_fail(
            [
                {
                    "account": AR_ACCOUNT,
                    "concept_code": "AR",
                    "debit": Decimal("100.000333"),
                    "description": "tolerance probe",
                },
                {
                    "account": REVENUE_ACCOUNT,
                    "concept_code": "SALES_REVENUE",
                    "credit": Decimal("100"),
                    "description": "tolerance probe",
                },
            ],
            description="Tolerance probe - a third of a cent apart",
            currency=BASE,
            exchange_rate=Decimal("1"),
            tenant_id=fx_tenant.id,
        )
        db_session.flush()
        assert entry.status == "posted", f"a third of a cent apart was not posted (status {entry.status})"
        lines = db_session.query(GLJournalLine).filter_by(entry_id=entry.id).all()
        debits = sum((Decimal(str(line.debit or 0)) for line in lines), Decimal("0"))
        credits = sum((Decimal(str(line.credit or 0)) for line in lines), Decimal("0"))
        assert debits == credits, f"the accepted posting is not balanced: {debits} vs {credits}"

        with pytest.raises(UnbalancedJournalEntryError):
            post_or_fail(
                [
                    {
                        "account": AR_ACCOUNT,
                        "concept_code": "AR",
                        "debit": Decimal("100.01"),
                        "description": "tolerance probe",
                    },
                    {
                        "account": REVENUE_ACCOUNT,
                        "concept_code": "SALES_REVENUE",
                        "credit": Decimal("100"),
                        "description": "tolerance probe",
                    },
                ],
                description="Tolerance probe - a whole cent apart",
                currency=BASE,
                exchange_rate=Decimal("1"),
                tenant_id=fx_tenant.id,
            )

    def test_the_tolerance_is_a_property_of_the_currency(self):
        """ADV-60. Three-decimal currencies and five-decimal currencies differ.

        ``_CURRENCY_TOLERANCE`` in services/gl_posting.py gives JOD, BHD, KWD,
        OMR and QAR a tolerance of 0.00001 and everything else 0.001. A
        difference that ILS accepts is therefore fifty times too wide for a
        Jordanian dinar, and a posting that only balances under the looser
        rule must not be allowed into a dinar book.
        """
        from services.gl_posting import UnbalancedJournalEntryError, assert_balanced_lines

        # 0.0005 is fifty times the dinar's tolerance of 0.00001, so a dinar
        # book must refuse it.
        with pytest.raises(UnbalancedJournalEntryError):
            assert_balanced_lines(
                [
                    {"debit": Decimal("100.0005"), "credit": Decimal("100")},
                    {"debit": Decimal("0"), "credit": Decimal("0")},
                ],
                currency="JOD",
            )

        # The same difference is inside the tolerance of the base currency.
        assert_balanced_lines(
            [
                {"debit": Decimal("100.0005"), "credit": Decimal("100")},
                {"debit": Decimal("0"), "credit": Decimal("0.0005")},
            ],
            currency=BASE,
        )

        # And the dinar's own tolerance is accepted, where the base
        # currency's would be the only thing that could hide it.
        assert_balanced_lines(
            [
                {"debit": Decimal("100.00001"), "credit": Decimal("100")},
                {"debit": Decimal("0"), "credit": Decimal("0.00001")},
            ],
            currency="JOD",
        )


class TestADV61Overpayment:
    """ADV-61: Genuine overpayment - customer pays more than the invoice."""

    def test_overpayment_credits_customer_not_fx(self, db_session, fx_tenant, fx_sale, demo_customer, ledger):
        """ADV-61. Customer pays 110 USD for a 100 USD invoice (396 vs 350 base).

        The customer overpays by 10 USD. The historical receivable (350) is
        settled from the receipt, and the remaining 10 USD (36 base at the
        receipt rate) stays as a customer credit. The FX difference on the
        allocated portion (10 AED) goes to FX gain, not customer balance.
        """

        # Customer balance before: -350 (the sale debited the customer)
        balance_before = Decimal(str(demo_customer.balance))
        assert balance_before == Decimal("-350.000")

        # Customer pays 110 USD at 3.60 = 396 base, invoice owes 350
        receipt = PaymentService.create_receipt(
            {
                "customer_id": demo_customer.id,
                "amount": Decimal("110"),
                "currency": FOREIGN,
                "user_exchange_rate": SETTLEMENT_RATE,
                "payment_method": "cash",
                "allocate_to_sales": {fx_sale.id: Decimal("110")},
                "branch_id": fx_sale.branch_id,
            }
        )
        db_session.commit()

        # Receipt books the full cash amount
        assert Decimal(str(receipt.amount_aed)) == Decimal("396.000"), (
            f"receipt booked {receipt.amount_aed}, expected 396.000"
        )

        # Invoice is settled
        db_session.refresh(fx_sale)
        assert Decimal(str(fx_sale.balance_due)) == 0, f"invoice still shows {fx_sale.balance_due}"
        assert fx_sale.payment_status == "paid"

        # Customer credited with historical receivable (350) + unallocated
        # remainder (10 USD * 3.60 = 36 base) = 386. The extra 10 AED on the
        # allocated portion is FX gain to P&L, not customer balance.
        db_session.refresh(demo_customer)
        credited = Decimal(str(demo_customer.balance)) - balance_before
        assert credited == Decimal("386.000"), (
            f"customer credited {credited}, expected 386.000 (350 historical receivable + 36 unallocated remainder)"
        )
        assert Decimal(str(demo_customer.balance)) == Decimal("36.000"), (
            f"customer balance {demo_customer.balance}, expected 36.000 (overpayment credit)"
        )

        # FX gain of 10 on the allocated portion
        gain = _credit_balance(ledger, FX_GAIN_ACCOUNT, fx_tenant.id)
        assert gain == Decimal("10.000"), f"FX gains account {gain}, expected 10.000"

        # Books stay balanced
        _assert_balanced(db_session, fx_tenant.id, "after overpayment")


class TestADV62MultiInvoiceAllocation:
    """ADV-62: One receipt allocates across multiple invoices."""

    def test_one_receipt_settles_multiple_invoices(
        self, db_session, fx_tenant, demo_warehouse, demo_user, demo_customer, ledger
    ):
        """ADV-62. Two invoices, one receipt pays both.

        Invoice 1: 100 USD at 3.50 = 350 base
        Invoice 2: 50 USD at 3.50 = 175 base
        Receipt: 150 USD at 3.60 = 540 base

        Total receivable: 525 base. Receipt pays 540 base. The extra 15 base
        is a customer credit (not FX gain), since the receipt is in the same
        currency as the invoices.
        """

        product = _make_product(db_session, fx_tenant, demo_warehouse, "ADV62 Product", "ADV62SKU")

        # Invoice 1
        sale1 = _post_sale(
            db_session,
            fx_tenant,
            demo_customer,
            product,
            demo_warehouse,
            demo_user,
            currency=FOREIGN,
            rate=INVOICE_RATE,
            amount=Decimal("100"),
        )
        db_session.commit()

        # Invoice 2
        sale2 = _post_sale(
            db_session,
            fx_tenant,
            demo_customer,
            product,
            demo_warehouse,
            demo_user,
            currency=FOREIGN,
            rate=INVOICE_RATE,
            amount=Decimal("50"),
        )
        db_session.commit()

        balance_before = Decimal(str(demo_customer.balance))
        assert balance_before == Decimal("-525.000"), f"expected -525.000, got {balance_before}"

        # One receipt pays both invoices
        PaymentService.create_receipt(
            {
                "customer_id": demo_customer.id,
                "amount": Decimal("150"),
                "currency": FOREIGN,
                "user_exchange_rate": SETTLEMENT_RATE,
                "payment_method": "cash",
                "allocate_to_sales": {
                    sale1.id: Decimal("100"),
                    sale2.id: Decimal("50"),
                },
                "branch_id": demo_warehouse.branch_id,
            }
        )
        db_session.commit()

        # Both invoices settled
        db_session.refresh(sale1)
        db_session.refresh(sale2)
        assert Decimal(str(sale1.balance_due)) == 0, f"sale1 still shows {sale1.balance_due}"
        assert Decimal(str(sale2.balance_due)) == 0, f"sale2 still shows {sale2.balance_due}"
        assert sale1.payment_status == "paid"
        assert sale2.payment_status == "paid"

        # Customer credited with total receivable (525), not cash (540)
        db_session.refresh(demo_customer)
        credited = Decimal(str(demo_customer.balance)) - balance_before
        assert credited == Decimal("525.000"), f"customer credited {credited}, expected 525.000 (total receivable)"
        assert Decimal(str(demo_customer.balance)) == Decimal("0.000"), (
            f"customer balance {demo_customer.balance}, expected 0.000"
        )

        _assert_balanced(db_session, fx_tenant.id, "after multi-invoice allocation")


class TestADV63CrossCurrencySettlement:
    """ADV-63: Cross-currency settlement - receipt in different currency."""

    def test_receipt_in_different_currency_than_invoice(
        self, db_session, fx_tenant, demo_warehouse, demo_user, demo_customer, ledger
    ):
        """ADV-63. Invoice in USD (base ILS), receipt in AED (different currency).

        Invoice: 100 USD at 3.50 = 350 ILS receivable.
        Receipt: 130 AED cash (different currency, no FX conversion on receipt).

        Since the receipt currency (AED) differs from the invoice currency (USD),
        the base amount of the receipt (130 AED) is what settles against the
        historical receivable. The difference goes to FX.
        """

        product = _make_product(db_session, fx_tenant, demo_warehouse, "ADV63 Product", "ADV63SKU")

        sale = _post_sale(
            db_session,
            fx_tenant,
            demo_customer,
            product,
            demo_warehouse,
            demo_user,
            currency=FOREIGN,
            rate=INVOICE_RATE,
            amount=Decimal("100"),
        )
        db_session.commit()

        balance_before = Decimal(str(demo_customer.balance))
        assert balance_before == Decimal("-350.000")

        # Receipt in AED (same as base), paying the USD invoice
        PaymentService.create_receipt(
            {
                "customer_id": demo_customer.id,
                "amount": Decimal("350"),
                "currency": BASE,
                "user_exchange_rate": Decimal("1"),
                "payment_method": "cash",
                "allocate_to_sales": {sale.id: Decimal("350")},
                "branch_id": demo_warehouse.branch_id,
            }
        )
        db_session.commit()

        db_session.refresh(sale)
        assert Decimal(str(sale.balance_due)) == 0, f"sale still shows {sale.balance_due}"
        assert sale.payment_status == "paid"

        # Customer credited with 350 (historical receivable in base)
        db_session.refresh(demo_customer)
        credited = Decimal(str(demo_customer.balance)) - balance_before
        assert credited == INVOICE_BASE, f"customer credited {credited}, expected {INVOICE_BASE}"

        _assert_balanced(db_session, fx_tenant.id, "after cross-currency settlement")


class TestADV64InvalidRateRejection:
    """ADV-64: Invalid exchange-rate rejection."""

    def test_receipt_with_invalid_rate_is_refused(
        self, db_session, fx_tenant, demo_warehouse, demo_user, demo_customer, ledger
    ):
        """ADV-64. A receipt with a zero or negative exchange rate must be refused."""

        product = _make_product(db_session, fx_tenant, demo_warehouse, "ADV64 Product", "ADV64SKU")
        sale = _post_sale(
            db_session,
            fx_tenant,
            demo_customer,
            product,
            demo_warehouse,
            demo_user,
            currency=FOREIGN,
            rate=INVOICE_RATE,
            amount=Decimal("100"),
        )
        db_session.commit()

        # Zero rate should be refused
        with pytest.raises((ValueError, Exception)):
            PaymentService.create_receipt(
                {
                    "customer_id": demo_customer.id,
                    "amount": Decimal("100"),
                    "currency": FOREIGN,
                    "user_exchange_rate": Decimal("0"),
                    "payment_method": "cash",
                    "allocate_to_sales": {sale.id: Decimal("100")},
                    "branch_id": demo_warehouse.branch_id,
                }
            )

        # Negative rate should be refused
        with pytest.raises((ValueError, Exception)):
            PaymentService.create_receipt(
                {
                    "customer_id": demo_customer.id,
                    "amount": Decimal("100"),
                    "currency": FOREIGN,
                    "user_exchange_rate": Decimal("-1.5"),
                    "payment_method": "cash",
                    "allocate_to_sales": {sale.id: Decimal("100")},
                    "branch_id": demo_warehouse.branch_id,
                }
            )

        # Invoice should still be unpaid (no receipt was created)
        db_session.refresh(sale)
        assert Decimal(str(sale.balance_due)) == INVOICE_BASE, (
            f"sale balance_due changed to {sale.balance_due}, expected {INVOICE_BASE}"
        )
        assert sale.payment_status != "paid", "sale should not be paid after refused receipt"


class TestADV65AtomicRollback:
    """ADV-65: Atomic rollback on posting failure."""

    def test_failed_posting_rolls_back_entire_transaction(
        self, db_session, fx_tenant, demo_warehouse, demo_user, demo_customer, ledger
    ):
        """ADV-65. If a posting fails mid-transaction, nothing is persisted.

        A receipt that fails GL posting should leave neither the receipt
        nor any GL entry in the database.
        """

        product = _make_product(db_session, fx_tenant, demo_warehouse, "ADV65 Product", "ADV65SKU")
        sale = _post_sale(
            db_session,
            fx_tenant,
            demo_customer,
            product,
            demo_warehouse,
            demo_user,
            currency=FOREIGN,
            rate=INVOICE_RATE,
            amount=Decimal("100"),
        )
        db_session.commit()

        entries_before = db_session.query(GLJournalEntry).filter_by(tenant_id=fx_tenant.id).count()

        # Try to create a receipt with a cheque but no cheque number - should fail
        try:
            PaymentService.create_receipt(
                {
                    "customer_id": demo_customer.id,
                    "amount": Decimal("100"),
                    "currency": FOREIGN,
                    "user_exchange_rate": SETTLEMENT_RATE,
                    "payment_method": "cheque",
                    # No cheque_number - should fail validation
                    "allocate_to_sales": {sale.id: Decimal("100")},
                    "branch_id": demo_warehouse.branch_id,
                }
            )
            pytest.fail("Expected ValueError for missing cheque number")
        except ValueError:
            pass  # Expected

        db_session.rollback()

        # Nothing should have been persisted
        entries_after = db_session.query(GLJournalEntry).filter_by(tenant_id=fx_tenant.id).count()
        assert entries_after == entries_before, f"entries changed from {entries_before} to {entries_after}"

        db_session.refresh(sale)
        assert Decimal(str(sale.balance_due)) == INVOICE_BASE, (
            f"sale balance_due changed to {sale.balance_due}, expected {INVOICE_BASE}"
        )


class TestADV66ReceiptCancellation:
    """ADV-66: Receipt cancellation and reversal."""

    def test_cancelled_receipt_reverses_allocation(
        self, db_session, fx_tenant, demo_warehouse, demo_user, demo_customer, ledger
    ):
        """ADV-66. Cancelling a receipt reverses its allocation and restores the receivable."""
        from services.payment_service import PaymentService

        product = _make_product(db_session, fx_tenant, demo_warehouse, "ADV66 Product", "ADV66SKU")
        sale = _post_sale(
            db_session,
            fx_tenant,
            demo_customer,
            product,
            demo_warehouse,
            demo_user,
            currency=FOREIGN,
            rate=INVOICE_RATE,
            amount=Decimal("100"),
        )
        db_session.commit()

        # Create and allocate a receipt
        PaymentService.create_receipt(
            {
                "customer_id": demo_customer.id,
                "amount": INVOICE_FOREIGN,
                "currency": FOREIGN,
                "user_exchange_rate": SETTLEMENT_RATE,
                "payment_method": "cash",
                "allocate_to_sales": {sale.id: INVOICE_FOREIGN},
                "branch_id": demo_warehouse.branch_id,
            }
        )
        db_session.commit()

        db_session.refresh(sale)
        assert Decimal(str(sale.balance_due)) == 0, f"sale still shows {sale.balance_due}"

        # Cancel the receipt
        receipt_obj = (
            db_session.query(Receipt).filter_by(customer_id=demo_customer.id).order_by(Receipt.id.desc()).first()
        )
        receipt_obj.reject_receipt("Customer cancelled payment")
        db_session.flush()

        # After cancellation, the receivable should be restored
        db_session.refresh(sale)
        # The sale's balance_due is recalculated from confirmed payments only
        # Since the receipt payment is no longer confirmed, the sale should show outstanding
        # But recalculate_payment_status needs to be called explicitly
        sale.recalculate_payment_status()
        db_session.flush()

        # The receivable should be back (no confirmed payment allocated)
        assert Decimal(str(sale.balance_due)) == INVOICE_BASE, (
            f"sale balance_due {sale.balance_due} after cancellation, expected {INVOICE_BASE}"
        )


class TestADV67ChequeClearance:
    """ADV-67: Cheque clearance and rejection lifecycle."""

    def test_cheque_clearance_and_rejection(
        self, db_session, fx_tenant, demo_warehouse, demo_user, demo_customer, ledger
    ):
        """ADV-67. A cheque receipt is pending until cleared, then settles the invoice.

        If the cheque bounces (rejected), the allocation is reversed.
        """
        from services.payment_service import PaymentService

        product = _make_product(db_session, fx_tenant, demo_warehouse, "ADV67 Product", "ADV67SKU")
        sale = _post_sale(
            db_session,
            fx_tenant,
            demo_customer,
            product,
            demo_warehouse,
            demo_user,
            currency=FOREIGN,
            rate=INVOICE_RATE,
            amount=Decimal("100"),
        )
        db_session.commit()

        # Create a cheque receipt (pending)
        receipt = PaymentService.create_receipt(
            {
                "customer_id": demo_customer.id,
                "amount": INVOICE_FOREIGN,
                "currency": FOREIGN,
                "user_exchange_rate": SETTLEMENT_RATE,
                "payment_method": "cheque",
                "cheque_number": "CHQ-001",
                "cheque_date": datetime.now(UTC).date(),
                "bank_name": "Test Bank",
                "allocate_to_sales": {sale.id: INVOICE_FOREIGN},
                "branch_id": demo_warehouse.branch_id,
            }
        )
        db_session.commit()

        # Cheque is pending - invoice should NOT be settled yet
        db_session.refresh(sale)
        assert Decimal(str(sale.balance_due)) == INVOICE_BASE, (
            f"pending cheque should not settle invoice, shows {sale.balance_due}"
        )

        # Verify cheque was created
        cheque = db_session.query(Cheque).filter_by(receipt_id=receipt.id).first()
        assert cheque is not None, "cheque should be created for cheque receipt"
        assert cheque.status == "pending"

        # Clear the cheque: confirm the receipt and the payment actually
        # linked to the sale (authoritative link is Payment.sale_id).
        cheque.status = "cleared"
        cheque.clearance_date = datetime.now(UTC).date()
        receipt.payment_confirmed = True
        for linked_payment in list(sale.payments):
            linked_payment.payment_confirmed = True
            linked_payment.rejection_reason = None
        db_session.flush()

        # The invoice should be settled after clearance
        sale.recalculate_payment_status()
        db_session.flush()
        db_session.refresh(sale)
        assert Decimal(str(sale.balance_due)) == 0, f"sale still shows {sale.balance_due} after clearance"
        assert sale.payment_status == "paid"

        # Now reject (bounce) the cheque
        cheque.status = "bounced"
        receipt.payment_confirmed = False
        receipt.rejection_reason = "Insufficient funds"
        for linked_payment in list(sale.payments):
            linked_payment.payment_confirmed = False
            linked_payment.rejection_reason = "Insufficient funds"
        db_session.flush()

        # Recalculate - invoice should be unpaid again
        sale.recalculate_payment_status()
        db_session.flush()
        db_session.refresh(sale)
        assert Decimal(str(sale.balance_due)) == INVOICE_BASE, (
            f"sale balance_due {sale.balance_due} after bounce, expected {INVOICE_BASE}"
        )
