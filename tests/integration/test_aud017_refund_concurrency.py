"""AUD-017 under real concurrency: two database transactions, real row locks.

The row locks are the guard: a refund checks "how much of this return is left"
and then writes. Without the ``SELECT ... FOR UPDATE`` on the customer and the
return, two sessions both read the same remaining amount and both pay it.

Each worker runs in its own thread with its own Flask-SQLAlchemy session, so
the checks really see two PostgreSQL transactions. The setup is committed so
both connections can see it (the same pattern as test_gl_posting_concurrency).
"""

from __future__ import annotations

import contextlib
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal

import pytest

from extensions import db
from models import Customer, Payment, ProductReturn, Sale
from services.payment_service import PaymentService


def _setup(db_session, tenant, branch, user, *, customer_balance="500", return_amount="100"):
    unique = uuid.uuid4().hex[:8]
    customer = Customer(
        tenant_id=tenant.id,
        name=f"Concurrent refund customer {unique}",
        phone=f"05{unique[:8]}",
        balance=Decimal(customer_balance),
    )
    db_session.add(customer)
    db_session.flush()
    sale = Sale(
        tenant_id=tenant.id,
        customer_id=customer.id,
        seller_id=user.id,
        branch_id=branch.id,
        sale_number=f"RC-{unique}",
        currency="AED",
        exchange_rate=Decimal("1"),
        subtotal=Decimal(return_amount),
        total_amount=Decimal(return_amount),
        amount=Decimal(return_amount),
        amount_aed=Decimal(return_amount),
        paid_amount=Decimal("0"),
        paid_amount_aed=Decimal("0"),
        balance_due=Decimal(return_amount),
        status="confirmed",
        payment_status="unpaid",
        sale_date=date.today(),
    )
    db_session.add(sale)
    db_session.flush()
    ret = ProductReturn(
        tenant_id=tenant.id,
        return_number=f"RET-C-{unique}",
        sale_id=sale.id,
        customer_id=customer.id,
        total_amount=Decimal(return_amount),
        amount_aed=Decimal(return_amount),
        currency="AED",
        status="approved",
    )
    db_session.add(ret)
    # Committed: both worker connections must see these rows.
    db_session.commit()
    return customer, sale, ret


def _is_lock_contention(exc):
    text = str(exc).lower()
    return "could not obtain lock" in text or "deadlock detected" in text


def _run_two(app, worker_a, worker_b, *, attempts=12):
    """Run both workers after a barrier so they overlap in the same instant.

    A worker that loses a ``FOR UPDATE NOWAIT`` race retries the whole unit of
    work (rolling back first, as the route's atomic_transaction would): the
    lock helper's own backoff is short, and a refund that holds the customer
    lock while it posts GL can outlast it. A business refusal is returned
    immediately - only lock contention is retried.
    """
    barrier = threading.Barrier(2)

    def _wrapped(fn):
        def _run():
            with app.app_context():
                with contextlib.suppress(threading.BrokenBarrierError):
                    barrier.wait(timeout=30)
                try:
                    from utils.db_safety import atomic_transaction

                    last = None
                    for attempt in range(attempts):
                        try:
                            # The route owns the commit boundary; the worker
                            # must too, or the refund would never be visible to
                            # the other connection (nor to the assertions).
                            with atomic_transaction("concurrent_refund"):
                                result = fn()
                            return ("ok", result)
                        except Exception as exc:  # the outcome is asserted, not swallowed
                            db.session.rollback()
                            last = exc
                            if not _is_lock_contention(exc):
                                return ("error", exc)
                            time.sleep(0.2 * (attempt + 1))
                    return ("error", last)
                finally:
                    db.session.remove()

        return _run

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(_wrapped(fn)) for fn in (worker_a, worker_b)]
        return [f.result(timeout=180) for f in futures]


def _refund(customer_id, amount, key, return_id, tenant_id):
    return PaymentService.create_customer_refund(
        customer_id=customer_id,
        amount=Decimal(amount),
        currency="AED",
        exchange_rate=Decimal("1"),
        amount_aed=Decimal(amount),
        payment_method="cash",
        tenant_id=tenant_id,
        return_id=return_id,
        idempotency_key=key,
    )


@pytest.mark.usefixtures("db_session")
class TestConcurrentReturnRefunds:
    def test_identical_keys_pay_once(self, app, db_session, sample_tenant, sample_branch, sample_user):
        customer, _sale, ret = _setup(db_session, sample_tenant, sample_branch, sample_user)
        results = _run_two(
            app,
            lambda: _refund(customer.id, "40", "concurrent-same", ret.id, sample_tenant.id),
            lambda: _refund(customer.id, "40", "concurrent-same", ret.id, sample_tenant.id),
        )

        # The app runs REPEATABLE READ: the workers' commits are invisible to
        # this session's open snapshot until it starts a new transaction.
        db_session.rollback()
        db_session.expire_all()
        assert Payment.query.filter_by(return_id=ret.id).count() == 1, results
        assert db_session.get(Customer, customer.id).balance == Decimal("460.000")
        # Neither worker may have created a second payment silently: a replay
        # returns the same row, and a lost race is an explicit retry error.
        for outcome, value in results:
            assert outcome == "ok" or "قيد التنفيذ" in str(value), value

    def test_conflicting_payload_with_same_key_pays_once(
        self, app, db_session, sample_tenant, sample_branch, sample_user
    ):
        from services.idempotency_service import IdempotencyHashMismatchError

        customer, _sale, ret = _setup(db_session, sample_tenant, sample_branch, sample_user)
        results = _run_two(
            app,
            lambda: _refund(customer.id, "40", "concurrent-conflict", ret.id, sample_tenant.id),
            lambda: _refund(customer.id, "30", "concurrent-conflict", ret.id, sample_tenant.id),
        )

        # The app runs REPEATABLE READ: the workers' commits are invisible to
        # this session's open snapshot until it starts a new transaction.
        db_session.rollback()
        db_session.expire_all()
        payments = Payment.query.filter_by(return_id=ret.id).all()
        assert len(payments) == 1, results
        # Whichever worker won the lock, exactly its amount was paid once.
        assert db_session.get(Customer, customer.id).balance == Decimal("500.000") - payments[0].amount_aed
        errors = [value for outcome, value in results if outcome == "error"]
        assert len(errors) == 1
        assert isinstance(errors[0], IdempotencyHashMismatchError) or "قيد التنفيذ" in str(errors[0])

    def test_different_keys_within_the_cap_both_pay(self, app, db_session, sample_tenant, sample_branch, sample_user):
        customer, _sale, ret = _setup(db_session, sample_tenant, sample_branch, sample_user)
        results = _run_two(
            app,
            lambda: _refund(customer.id, "40", "concurrent-a", ret.id, sample_tenant.id),
            lambda: _refund(customer.id, "40", "concurrent-b", ret.id, sample_tenant.id),
        )

        # The app runs REPEATABLE READ: the workers' commits are invisible to
        # this session's open snapshot until it starts a new transaction.
        db_session.rollback()
        db_session.expire_all()
        assert [outcome for outcome, _ in results] == ["ok", "ok"], results
        assert Payment.query.filter_by(return_id=ret.id).count() == 2, results
        assert db_session.get(Customer, customer.id).balance == Decimal("420.000")

    def test_different_keys_over_the_cap_pay_once(self, app, db_session, sample_tenant, sample_branch, sample_user):
        customer, _sale, ret = _setup(db_session, sample_tenant, sample_branch, sample_user)
        results = _run_two(
            app,
            lambda: _refund(customer.id, "60", "concurrent-over-a", ret.id, sample_tenant.id),
            lambda: _refund(customer.id, "60", "concurrent-over-b", ret.id, sample_tenant.id),
        )

        # The app runs REPEATABLE READ: the workers' commits are invisible to
        # this session's open snapshot until it starts a new transaction.
        db_session.rollback()
        db_session.expire_all()
        assert Payment.query.filter_by(return_id=ret.id).count() == 1, results
        assert db_session.get(Customer, customer.id).balance == Decimal("440.000")
        errors = [value for outcome, value in results if outcome == "error"]
        assert len(errors) == 1
        assert "يتجاوز المتبقي" in str(errors[0]), errors[0]
