"""CA-01 through CA-12: Concurrent Receipt Allocation Integrity.

Every writer runs in its own thread with its own Flask application context
and therefore its own SQLAlchemy scoped session. A ``Barrier`` releases them
together; seed rows are committed before the workers start. Final state is
re-read in the test session with ``expire_all()`` so the assertions check what
was actually persisted, not stale in-memory ORM objects.

The previous version of this file did not do any of that: it used one session
sequentially, called services with signatures that do not exist, and used
fixtures that are not registered. It is reconstructed here against the real
receipt/allocation API (``PaymentService.create_receipt``) and the real
scenario fixtures (``demo_tenant`` / ``demo_branch`` / ``demo_warehouse`` /
``demo_user`` / ``demo_customer``).
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from threading import Barrier

import pytest

from models import (
    Customer,
    GLJournalEntry,
    GLJournalLine,
    Payment,
    Product,
    Receipt,
    Sale,
)
from services.payment_service import PaymentService
from utils.db_safety import atomic_transaction
from utils.gl_reference_types import GLRef
from utils.tenanting import without_tenant_scope

INVOICE_FOREIGN = Decimal("100")
INVOICE_RATE = Decimal("3.60")
INVOICE_BASE = Decimal("360")


# ──────────────────────────────────────────────────────────────────────
# Fixture: one provisioned tenant with a single unpaid USD invoice
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def ca_invoice(db_session, demo_tenant, demo_branch, demo_warehouse, demo_user, demo_customer):
    """100 USD invoice at a frozen 3.60 rate, posted and left unpaid.

    Everything the worker threads need is committed here: worker threads must
    never touch ORM instances that belong to the test session.
    """
    from services.product_service import ProductService
    from services.sale_service import SaleService
    from services.stock_service import StockService

    demo_tenant.base_currency = "AED"
    demo_tenant.default_currency = "AED"
    unique = uuid.uuid4().hex[:8]
    product = ProductService.create_product(
        name=f"CA Widget {unique}",
        sku=f"CA-{unique}",
        barcode=f"CAB-{unique}",
        regular_price=Decimal("100"),
        cost_price=Decimal("40"),
        tenant_id=demo_tenant.id,
    )
    db_session.flush()
    StockService.add_opening_stock(product.id, Decimal("20"), warehouse_id=demo_warehouse.id)
    db_session.flush()

    sale = SaleService.create_sale(
        customer=demo_customer,
        seller=demo_user,
        lines_data=[
            {
                "product": product,
                "quantity": Decimal("1"),
                "unit_price": INVOICE_FOREIGN,
            }
        ],
        warehouse_id=demo_warehouse.id,
        currency="USD",
        user_exchange_rate=INVOICE_RATE,
    )
    db_session.flush()
    db_session.commit()

    return {
        "tenant_id": demo_tenant.id,
        "branch_id": demo_branch.id,
        "warehouse_id": demo_warehouse.id,
        "customer_id": demo_customer.id,
        "seller_id": demo_user.id,
        "sale_id": sale.id,
        # The invoice itself debited the customer (``Customer.apply_sale``), so
        # every test measures the workers' credit from this opening balance.
        "opening_balance": _balance_now(db_session, demo_customer.id),
    }


def _balance_now(db_session, customer_id):
    """Committed customer sub-ledger balance, read outside any tenant filter."""
    db_session.expire_all()
    with without_tenant_scope():
        return Decimal(str(db_session.get(Customer, customer_id).balance or 0))


def _credit(ca, customer):
    """How much the workers credited the customer, independent of its opening debit."""
    return Decimal(str(customer.balance or 0)) - ca["opening_balance"]


def _payload(ca, amount, *, rate="3.60", allocate=None, method="cash", reference=None, **extra):
    """Build a real ``create_receipt`` payload for one worker."""
    payload = {
        "customer_id": ca["customer_id"],
        "amount": Decimal(str(amount)),
        "currency": "USD",
        "user_exchange_rate": Decimal(str(rate)),
        "payment_method": method,
        "branch_id": ca["branch_id"],
        "reference_number": reference or f"CA-{uuid.uuid4().hex[:12]}",
    }
    if allocate:
        payload["allocate_to_sales"] = allocate
    if method == "cheque":
        payload.update(
            cheque_number=f"CHQ-{uuid.uuid4().hex[:10]}",
            cheque_date=datetime.now(UTC).date(),
            bank_name="Concurrency Bank",
        )
    payload.update(extra)
    return payload


def _run_workers(app, payloads, *, action=None):
    """Run one operation per worker, genuinely overlapping.

    ``action`` is an optional callable receiving (worker_index, payload) and
    executed inside that worker's transaction instead of ``create_receipt``.
    """
    barrier = Barrier(len(payloads))

    def _worker(index, payload):
        with app.app_context():
            from extensions import db

            barrier.wait(timeout=20)
            try:
                with atomic_transaction(f"ca_{index}_{uuid.uuid4().hex[:8]}"):
                    if action is None:
                        receipt = PaymentService.create_receipt(payload)
                        result = {"receipt_id": receipt.id}
                    else:
                        result = action(index, payload) or {}
                    db.session.flush()
                return {"ok": True, **result}
            except Exception as exc:  # a competing transaction must fail cleanly
                db.session.rollback()
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        futures = [pool.submit(_worker, i, payload) for i, payload in enumerate(payloads)]
        return [future.result() for future in futures]


def _fresh(db_session, ca):
    """Re-read the financial state after the workers have committed."""
    db_session.expire_all()
    with without_tenant_scope():
        sale = db_session.get(Sale, ca["sale_id"])
        customer = db_session.get(Customer, ca["customer_id"])
        payments = db_session.query(Payment).filter_by(sale_id=ca["sale_id"], tenant_id=ca["tenant_id"]).all()
        receipts = db_session.query(Receipt).filter_by(customer_id=ca["customer_id"], tenant_id=ca["tenant_id"]).all()
    return sale, customer, payments, receipts


def _assert_entries_balanced(db_session, tenant_id, reference_type, reference_id):
    """Every journal entry posted for one document exists and balances."""
    with without_tenant_scope():
        entries = (
            db_session.query(GLJournalEntry)
            .filter_by(tenant_id=tenant_id, reference_type=reference_type, reference_id=reference_id)
            .all()
        )
        assert entries, f"no {reference_type} journal entry was posted for document {reference_id}"
        for entry in entries:
            lines = db_session.query(GLJournalLine).filter_by(entry_id=entry.id).all()
            assert lines, f"journal entry {entry.id} ({reference_type}/{reference_id}) has no lines"
            total_debit = sum((line.debit or Decimal("0")) for line in lines)
            total_credit = sum((line.credit or Decimal("0")) for line in lines)
            assert total_debit == total_credit, (
                f"Journal entry {entry.id} ({reference_type}/{reference_id}) is unbalanced: "
                f"Dr={total_debit} Cr={total_credit}"
            )
    return entries


def _assert_no_over_settlement(sale):
    """The invoice obligation can be met once, never exceeded."""
    assert Decimal(str(sale.paid_amount_aed or 0)) <= INVOICE_BASE + Decimal("0.001"), (
        f"sale {sale.id} over-settled: paid_amount_aed={sale.paid_amount_aed}"
    )
    assert Decimal(str(sale.balance_due or 0)) >= Decimal("0"), (
        f"sale {sale.id} has a negative receivable: {sale.balance_due}"
    )


# ──────────────────────────────────────────────────────────────────────
# CA-01 — Concurrent exact settlement
# ──────────────────────────────────────────────────────────────────────


def test_concurrent_exact_settlement(app, db_session, ca_invoice):
    """CA-01: two 100 USD receipts race to settle the same 100 USD invoice.

    Both receipts are genuine money, so both must persist. The invoice itself
    must never be settled twice: the historical receivable is capped at the
    invoice amount and the surplus remains a customer credit.
    """
    allocation = {ca_invoice["sale_id"]: INVOICE_FOREIGN}
    results = _run_workers(
        app,
        [
            _payload(ca_invoice, INVOICE_FOREIGN, allocate=allocation, reference="CA01-A"),
            _payload(ca_invoice, INVOICE_FOREIGN, allocate=allocation, reference="CA01-B"),
        ],
    )
    assert all(result["ok"] for result in results), f"a receipt worker failed: {results}"

    sale, customer, payments, receipts = _fresh(db_session, ca_invoice)
    assert len(receipts) == 2, f"expected 2 persisted receipts, got {len(receipts)}"
    _assert_no_over_settlement(sale)
    assert Decimal(str(sale.balance_due or 0)) == Decimal("0"), f"invoice not settled: balance_due={sale.balance_due}"
    assert sum((Decimal(str(p.amount_aed or 0)) for p in payments), Decimal("0")) <= INVOICE_BASE
    assert _credit(ca_invoice, customer) == Decimal("720.000"), (
        f"200 USD received must credit 720.000 AED, got {_credit(ca_invoice, customer)}"
    )
    _assert_entries_balanced(db_session, ca_invoice["tenant_id"], GLRef.RECEIPT, receipts[0].id)


# ──────────────────────────────────────────────────────────────────────
# CA-02 — Concurrent partial receipts
# ──────────────────────────────────────────────────────────────────────


def test_concurrent_partial_receipts(app, db_session, ca_invoice):
    """CA-02: two 50 USD partial receipts settle one invoice together."""
    allocation = {ca_invoice["sale_id"]: Decimal("50")}
    results = _run_workers(
        app,
        [
            _payload(ca_invoice, Decimal("50"), allocate=allocation, reference="CA02-A"),
            _payload(ca_invoice, Decimal("50"), allocate=allocation, reference="CA02-B"),
        ],
    )
    assert all(result["ok"] for result in results), f"a receipt worker failed: {results}"

    sale, customer, payments, receipts = _fresh(db_session, ca_invoice)
    assert len(receipts) == 2
    _assert_no_over_settlement(sale)
    assert Decimal(str(sale.balance_due or 0)) == Decimal("0"), (
        f"two 50 USD receipts must settle the invoice: balance_due={sale.balance_due}"
    )
    assert _credit(ca_invoice, customer) == Decimal("360.000"), (
        f"customer should be credited exactly the invoice, got {_credit(ca_invoice, customer)}"
    )
    assert len(payments) >= 1


# ──────────────────────────────────────────────────────────────────────
# CA-03 — Concurrent overpayment
# ──────────────────────────────────────────────────────────────────────


def test_concurrent_overpayment(app, db_session, ca_invoice):
    """CA-03: two 60 USD receipts (120 USD) against a 100 USD invoice.

    100 USD settles the invoice; the remaining 20 USD is a genuine customer
    credit. The surplus is never posted as FX income because the cash arrived
    at the same rate at which the invoice was written.
    """
    allocation = {ca_invoice["sale_id"]: Decimal("60")}
    results = _run_workers(
        app,
        [
            _payload(ca_invoice, Decimal("60"), allocate=allocation, reference="CA03-A"),
            _payload(ca_invoice, Decimal("60"), allocate=allocation, reference="CA03-B"),
        ],
    )
    assert all(result["ok"] for result in results), f"a receipt worker failed: {results}"

    sale, customer, _payments, receipts = _fresh(db_session, ca_invoice)
    assert len(receipts) == 2
    _assert_no_over_settlement(sale)
    assert Decimal(str(sale.balance_due or 0)) == Decimal("0")
    assert _credit(ca_invoice, customer) == Decimal("432.000"), (
        f"120 USD received at 3.60 must credit 432.000 AED, got {_credit(ca_invoice, customer)}"
    )
    fx_entries = (
        db_session.query(GLJournalEntry)
        .filter_by(tenant_id=ca_invoice["tenant_id"], reference_type=GLRef.FX_GAIN_LOSS)
        .all()
    )
    assert not any(entry.reference_id in {r.id for r in receipts} for entry in fx_entries), (
        "a receipt at the invoice rate must not realize an FX difference"
    )


# ──────────────────────────────────────────────────────────────────────
# CA-04 — Same customer, different invoices
# ──────────────────────────────────────────────────────────────────────


def test_concurrent_different_invoices(app, db_session, ca_invoice, demo_warehouse, demo_user, demo_customer):
    """CA-04: two receipts settle two different invoices for one customer."""
    from services.sale_service import SaleService

    product = db_session.query(Product).filter_by(tenant_id=ca_invoice["tenant_id"]).first()
    second = SaleService.create_sale(
        customer=demo_customer,
        seller=demo_user,
        lines_data=[
            {
                "product": product,
                "quantity": Decimal("1"),
                "unit_price": Decimal("50"),
            }
        ],
        warehouse_id=demo_warehouse.id,
        currency="USD",
        user_exchange_rate=INVOICE_RATE,
    )
    db_session.flush()
    second_id = second.id
    db_session.commit()
    ca_invoice["opening_balance"] = _balance_now(db_session, ca_invoice["customer_id"])

    results = _run_workers(
        app,
        [
            _payload(ca_invoice, Decimal("100"), allocate={ca_invoice["sale_id"]: Decimal("100")}, reference="CA04-A"),
            _payload(ca_invoice, Decimal("50"), allocate={second_id: Decimal("50")}, reference="CA04-B"),
        ],
    )
    assert all(result["ok"] for result in results), f"a receipt worker failed: {results}"

    db_session.expire_all()
    with without_tenant_scope():
        first_sale = db_session.get(Sale, ca_invoice["sale_id"])
        second_sale = db_session.get(Sale, second_id)
        customer = db_session.get(Customer, ca_invoice["customer_id"])
        receipts = (
            db_session.query(Receipt)
            .filter_by(tenant_id=ca_invoice["tenant_id"], customer_id=ca_invoice["customer_id"])
            .all()
        )
    assert Decimal(str(first_sale.balance_due or 0)) == Decimal("0")
    assert Decimal(str(second_sale.balance_due or 0)) == Decimal("0")
    assert _credit(ca_invoice, customer) == Decimal("540.000"), (
        f"150 USD received must credit 540.000 AED, got {_credit(ca_invoice, customer)}"
    )
    assert len(receipts) == 2
    for receipt in receipts:
        _assert_entries_balanced(db_session, ca_invoice["tenant_id"], GLRef.RECEIPT, receipt.id)


# ──────────────────────────────────────────────────────────────────────
# CA-05 — Multi-invoice allocation under overlap
# ──────────────────────────────────────────────────────────────────────


def test_concurrent_multi_invoice_allocation(app, db_session, ca_invoice, demo_warehouse, demo_user, demo_customer):
    """CA-05: one receipt spans two invoices while another receipt arrives.

    Each invoice is settled once, no allocation is duplicated, and the
    independently arriving receipt remains a separate customer credit.
    """
    from services.sale_service import SaleService

    product = db_session.query(Product).filter_by(tenant_id=ca_invoice["tenant_id"]).first()
    second = SaleService.create_sale(
        customer=demo_customer,
        seller=demo_user,
        lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("60")}],
        warehouse_id=demo_warehouse.id,
        currency="USD",
        user_exchange_rate=INVOICE_RATE,
    )
    db_session.flush()
    second_id = second.id
    db_session.commit()
    ca_invoice["opening_balance"] = _balance_now(db_session, ca_invoice["customer_id"])

    split = {ca_invoice["sale_id"]: Decimal("40"), second_id: Decimal("60")}
    results = _run_workers(
        app,
        [
            _payload(ca_invoice, Decimal("100"), allocate=split, reference="CA05-SPLIT"),
            _payload(ca_invoice, Decimal("30"), reference="CA05-OTHER"),
        ],
    )
    assert all(result["ok"] for result in results), f"a receipt worker failed: {results}"

    db_session.expire_all()
    with without_tenant_scope():
        first_sale = db_session.get(Sale, ca_invoice["sale_id"])
        second_sale = db_session.get(Sale, second_id)
        customer = db_session.get(Customer, ca_invoice["customer_id"])
        payments = db_session.query(Payment).filter(Payment.sale_id.in_([ca_invoice["sale_id"], second_id])).all()
    # ``balance_due`` is stored in base currency: 360.000 - (40 USD x 3.60).
    assert Decimal(str(first_sale.balance_due or 0)) == Decimal("216.000"), (
        f"40 USD (144.000 AED) of the first invoice should be settled, leaving 216.000 AED, "
        f"got {first_sale.balance_due}"
    )
    assert Decimal(str(second_sale.balance_due or 0)) == Decimal("0")
    assert not any(Decimal(str(p.amount_aed or 0)) > INVOICE_BASE for p in payments), (
        "a single allocation must not exceed the invoice obligation"
    )
    # 100 USD split + 30 USD unallocated = 130 USD * 3.60
    assert _credit(ca_invoice, customer) == Decimal("468.000"), (
        f"customer credit should be 468.000 AED, got {_credit(ca_invoice, customer)}"
    )


# ──────────────────────────────────────────────────────────────────────
# CA-06 — Allocation while another transaction cancels a receipt
# ──────────────────────────────────────────────────────────────────────


def test_concurrent_allocation_and_cancellation(app, db_session, ca_invoice):
    """CA-06: a competing delete must not disturb a committed allocation.

    The cancelled row is an unposted voucher (it has no GL entry), so its
    deletion is a pure sub-ledger operation and cannot orphan the ledger.
    """
    unique = uuid.uuid4().hex[:10]
    draft = Receipt(
        tenant_id=ca_invoice["tenant_id"],
        customer_id=ca_invoice["customer_id"],
        branch_id=ca_invoice["branch_id"],
        source_type="manual",
        amount=Decimal("10"),
        amount_aed=Decimal("36"),
        currency="USD",
        exchange_rate=INVOICE_RATE,
        receipt_number=f"CA06-DRAFT-{unique}",
        reference_number=f"CA06-DRAFT-{unique}",
        payment_confirmed=True,
        payment_method="cash",
    )
    db_session.add(draft)
    db_session.flush()
    draft_id = draft.id
    db_session.commit()

    def _delete_competing(index, payload):
        # Worker 0 allocates its receipt; worker 1 deletes the unposted draft.
        if index != 1:
            receipt = PaymentService.create_receipt(payload)
            return {"receipt_id": receipt.id}
        from extensions import db

        row = db.session.get(Receipt, payload["draft_id"])
        PaymentService.delete_receipt(row)
        return {"deleted_id": payload["draft_id"]}

    results = _run_workers(
        app,
        [
            _payload(ca_invoice, Decimal("100"), allocate={ca_invoice["sale_id"]: Decimal("100")}, reference="CA06-A"),
            {"draft_id": draft_id},
        ],
        action=_delete_competing,
    )
    assert all(result["ok"] for result in results), f"a worker failed: {results}"

    sale, _customer, _payments, receipts = _fresh(db_session, ca_invoice)
    with without_tenant_scope():
        deleted = db_session.get(Receipt, draft_id)
    assert deleted is None, "the competing cancellation did not delete its draft receipt"
    assert not any(receipt.id == draft_id for receipt in receipts)
    assert len(receipts) == 1, "the allocation receipt must persist beside the competing delete"
    assert Decimal(str(sale.balance_due or 0)) == Decimal("0"), (
        "the allocation was lost when the competing transaction deleted its own receipt"
    )


# ──────────────────────────────────────────────────────────────────────
# CA-07 — Duplicate submission and retry
# ──────────────────────────────────────────────────────────────────────


def test_duplicate_submission_idempotency(app, db_session, ca_invoice):
    """CA-07: identical amounts are two legitimate receipts, not one retried op.

    There is no amount-based duplicate detection by design; the system's
    idempotency guarantee is document numbering and GL idempotency keys, both
    of which must stay unique even when two workers submit the same payload.
    """
    payload = _payload(ca_invoice, Decimal("50"), reference="CA07-SAME-REF")
    results = _run_workers(app, [dict(payload), dict(payload)])
    assert all(result["ok"] for result in results), f"a receipt worker failed: {results}"

    _sale, customer, _payments, receipts = _fresh(db_session, ca_invoice)
    assert len(receipts) == 2, "two legitimate receipts with the same amount must both persist"
    assert len({receipt.receipt_number for receipt in receipts}) == 2, (
        "the document-number lock failed under concurrent submission"
    )
    assert _credit(ca_invoice, customer) == Decimal("360.000"), (
        f"both receipts must be credited, got {_credit(ca_invoice, customer)}"
    )


# ──────────────────────────────────────────────────────────────────────
# CA-08 — Competing transaction failure
# ──────────────────────────────────────────────────────────────────────


def test_competing_transaction_failure(app, db_session, ca_invoice):
    """CA-08: an invalid competing rate is rejected atomically.

    The failing worker must leave no receipt, no payment, no GL entry and no
    customer-balance movement; the successful worker stays intact.
    """
    results = _run_workers(
        app,
        [
            _payload(ca_invoice, Decimal("100"), allocate={ca_invoice["sale_id"]: Decimal("100")}, reference="CA08-OK"),
            _payload(
                ca_invoice,
                Decimal("100"),
                allocate={ca_invoice["sale_id"]: Decimal("100")},
                reference="CA08-BAD",
                user_exchange_rate=Decimal("0"),
            ),
        ],
    )
    assert results[0]["ok"], f"the valid receipt failed: {results[0]}"
    assert not results[1]["ok"], "an invalid exchange rate must be rejected"
    assert "ValueError" in results[1]["error"], results[1]["error"]

    sale, customer, _payments, receipts = _fresh(db_session, ca_invoice)
    assert len(receipts) == 1, "the failed worker must not leave a receipt behind"
    assert receipts[0].reference_number == "CA08-OK"
    assert Decimal(str(sale.balance_due or 0)) == Decimal("0")
    assert _credit(ca_invoice, customer) == Decimal("360.000")
    _assert_entries_balanced(db_session, ca_invoice["tenant_id"], GLRef.RECEIPT, receipts[0].id)


# ──────────────────────────────────────────────────────────────────────
# CA-09 — Concurrent FX gain and loss
# ──────────────────────────────────────────────────────────────────────


def test_concurrent_fx_gain_loss(app, db_session, ca_invoice):
    """CA-09: receipts at different rates must not contaminate the customer.

    An allocation settles the historical receivable at the invoice's frozen
    rate, whatever rate the cash arrived at. The realized difference belongs to
    the company P&L and is posted in balanced journal entries.
    """
    results = _run_workers(
        app,
        [
            _payload(
                ca_invoice,
                Decimal("50"),
                rate="3.60",
                allocate={ca_invoice["sale_id"]: Decimal("50")},
                reference="CA09-A",
            ),
            _payload(
                ca_invoice,
                Decimal("50"),
                rate="3.80",
                allocate={ca_invoice["sale_id"]: Decimal("50")},
                reference="CA09-B",
            ),
        ],
    )
    assert all(result["ok"] for result in results), f"a receipt worker failed: {results}"

    sale, customer, _payments, receipts = _fresh(db_session, ca_invoice)
    _assert_no_over_settlement(sale)
    assert Decimal(str(sale.balance_due or 0)) == Decimal("0")
    # The customer is credited only the historical receivable settled (2 x 50 USD
    # at the invoice's 3.60); the 10 AED difference on the 3.80 receipt is
    # company P&L, never customer credit.
    assert _credit(ca_invoice, customer) == Decimal("360.000"), (
        f"customer must be credited the receivable settled, got {_credit(ca_invoice, customer)}"
    )
    fx_entries = (
        db_session.query(GLJournalEntry)
        .filter_by(tenant_id=ca_invoice["tenant_id"], reference_type=GLRef.FX_GAIN_LOSS)
        .all()
    )
    receipt_ids = {receipt.id for receipt in receipts}
    relevant = [entry for entry in fx_entries if entry.reference_id in receipt_ids]
    assert relevant, "the 3.80 receipt must realize its difference against the 3.60 invoice"
    realized = Decimal("0")
    for entry in relevant:
        lines = db_session.query(GLJournalLine).filter_by(entry_id=entry.id).all()
        total_debit = sum((line.debit or Decimal("0")) for line in lines)
        total_credit = sum((line.credit or Decimal("0")) for line in lines)
        assert total_debit == total_credit, f"FX entry {entry.id} is unbalanced"
        realized += total_debit
    # 50 USD x (3.80 - 3.60)
    assert realized == Decimal("10.000"), f"expected a 10.000 AED realized gain, got {realized}"


# ──────────────────────────────────────────────────────────────────────
# CA-10 — Cross-tenant concurrency
# ──────────────────────────────────────────────────────────────────────


def test_cross_tenant_concurrency(app, db_session, ca_invoice):
    """CA-10: simultaneous receipts for two tenants stay isolated.

    Both tenants have a provisioned chart, so both receipts post real GL
    entries. No receipt, payment or journal line may cross the tenant line.
    """
    from tests.factories import BranchFactory, CustomerFactory, TenantFactory
    from utils.tenanting import without_tenant_scope as _without

    with _without():
        other = TenantFactory()
        other.base_currency = "AED"
        other.default_currency = "AED"
        other.enable_tax = False
        db_session.commit()
        branch_b = BranchFactory(tenant=other)
        db_session.commit()
        from services.gl_service import GLService

        GLService.ensure_core_accounts(tenant_id=other.id)
        db_session.commit()
        customer_b = CustomerFactory(tenant=other)
        db_session.commit()

    other_ca = {
        "tenant_id": other.id,
        "branch_id": branch_b.id,
        "customer_id": customer_b.id,
    }
    results = _run_workers(
        app,
        [
            _payload(ca_invoice, Decimal("25"), reference="CA10-A"),
            _payload(other_ca, Decimal("25"), reference="CA10-B"),
        ],
    )
    assert all(result["ok"] for result in results), f"a receipt worker failed: {results}"

    db_session.expire_all()
    with without_tenant_scope():
        receipts_a = db_session.query(Receipt).filter_by(tenant_id=ca_invoice["tenant_id"], payment_method="cash").all()
        receipts_b = db_session.query(Receipt).filter_by(tenant_id=other.id, payment_method="cash").all()
        own_a = {r.id for r in receipts_a if r.reference_number == "CA10-A"}
        own_b = {r.id for r in receipts_b if r.reference_number == "CA10-B"}
        assert len(own_a) == 1 and len(own_b) == 1, "each tenant must have exactly its own receipt"
        assert (
            not db_session.query(Receipt)
            .filter(Receipt.tenant_id == ca_invoice["tenant_id"], Receipt.reference_number == "CA10-B")
            .first()
        )
        assert (
            not db_session.query(Receipt)
            .filter(Receipt.tenant_id == other.id, Receipt.reference_number == "CA10-A")
            .first()
        )
        entries = (
            db_session.query(GLJournalEntry)
            .filter(
                GLJournalEntry.tenant_id.in_([ca_invoice["tenant_id"], other.id]),
                GLJournalEntry.reference_type == GLRef.RECEIPT,
                GLJournalEntry.reference_id.in_(list(own_a | own_b)),
            )
            .all()
        )
        assert len(entries) >= 2, "both tenants must have posted their own receipt"
        for entry in entries:
            assert entry.tenant_id in (ca_invoice["tenant_id"], other.id)
            if entry.reference_id in own_a:
                assert entry.tenant_id == ca_invoice["tenant_id"]
            if entry.reference_id in own_b:
                assert entry.tenant_id == other.id


# ──────────────────────────────────────────────────────────────────────
# CA-11 — Competing cheque operations
# ──────────────────────────────────────────────────────────────────────


def test_concurrent_cheque_operations(app, db_session, ca_invoice):
    """CA-11: a cheque receipt created alongside a cash receipt is traceable.

    The cheque instrument must carry the receipt that created it and stay
    unconfirmed until clearance; the competing cash receipt stays independent.
    """
    allocation = {ca_invoice["sale_id"]: Decimal("50")}
    results = _run_workers(
        app,
        [
            _payload(ca_invoice, Decimal("50"), allocate=allocation, method="cheque", reference="CA11-CHEQUE"),
            _payload(ca_invoice, Decimal("30"), reference="CA11-CASH"),
        ],
    )
    assert all(result["ok"] for result in results), f"a receipt worker failed: {results}"

    db_session.expire_all()
    with without_tenant_scope():
        from models import Cheque

        cheque_receipt = (
            db_session.query(Receipt).filter_by(reference_number="CA11-CHEQUE", tenant_id=ca_invoice["tenant_id"]).one()
        )
        cash_receipt = (
            db_session.query(Receipt).filter_by(reference_number="CA11-CASH", tenant_id=ca_invoice["tenant_id"]).one()
        )
        cheque = db_session.query(Cheque).filter_by(receipt_id=cheque_receipt.id).one_or_none()
    assert cheque is not None, "the cheque must be linked to the receipt that created it"
    assert cheque.cheque_number == cheque_receipt.cheque_number
    assert cheque_receipt.payment_confirmed is False, "a cheque stays unconfirmed until clearance"
    assert cash_receipt.payment_confirmed is True
    assert Decimal(str(cheque_receipt.amount or 0)) == Decimal("50")
    assert Decimal(str(cash_receipt.amount or 0)) == Decimal("30")


# ──────────────────────────────────────────────────────────────────────
# CA-12 — Deadlock and transaction conflict handling
# ──────────────────────────────────────────────────────────────────────


def test_deadlock_conflict_handling(app, db_session, ca_invoice, demo_warehouse, demo_user, demo_customer):
    """CA-12: two writers touching shared rows must leave balanced books.

    No partial commit, no lost receipt, no negative receivable and no
    unbalanced journal is acceptable regardless of which writer wins a lock.
    """
    from services.sale_service import SaleService

    product = db_session.query(Product).filter_by(tenant_id=ca_invoice["tenant_id"]).first()
    second = SaleService.create_sale(
        customer=demo_customer,
        seller=demo_user,
        lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("60")}],
        warehouse_id=demo_warehouse.id,
        currency="USD",
        user_exchange_rate=INVOICE_RATE,
    )
    db_session.flush()
    second_id = second.id
    db_session.commit()

    # Opposite order deliberately invites a lock conflict.
    results = _run_workers(
        app,
        [
            _payload(
                ca_invoice,
                Decimal("100"),
                allocate={ca_invoice["sale_id"]: Decimal("100"), second_id: Decimal("60")},
                reference="CA12-A",
            ),
            _payload(
                ca_invoice,
                Decimal("160"),
                allocate={second_id: Decimal("60"), ca_invoice["sale_id"]: Decimal("100")},
                reference="CA12-B",
            ),
        ],
    )
    assert all(result["ok"] for result in results), f"a competing writer failed: {results}"

    db_session.expire_all()
    with without_tenant_scope():
        first_sale = db_session.get(Sale, ca_invoice["sale_id"])
        second_sale = db_session.get(Sale, second_id)
        receipts = (
            db_session.query(Receipt)
            .filter_by(tenant_id=ca_invoice["tenant_id"], customer_id=ca_invoice["customer_id"])
            .all()
        )
    assert len(receipts) == 2, "neither receipt may be lost to a lock conflict"
    _assert_no_over_settlement(first_sale)
    assert Decimal(str(first_sale.balance_due or 0)) == Decimal("0")
    assert Decimal(str(second_sale.balance_due or 0)) == Decimal("0")
    for receipt in receipts:
        _assert_entries_balanced(db_session, ca_invoice["tenant_id"], GLRef.RECEIPT, receipt.id)
