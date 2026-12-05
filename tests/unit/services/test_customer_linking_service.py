"""Optional additive Customer linking for Supplier and company-level Partner.

Verifies identity-only behavior: tenant isolation, no automatic creation, no
silent relinking, idempotent + reusable linked-customer creation, explicit
unlink, backward compatibility, and ZERO financial effect.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import func

from models import Customer, GLJournalEntry, Partner, Payment, Supplier
from services.customer_linking_service import (
    CustomerLinkingError,
    create_linked_customer,
    get_linked_customer,
    link_existing_customer,
    unlink_customer,
)
from utils.db_safety import atomic_transaction


def _make_supplier(db_session, tenant_id, name="S"):
    supplier = Supplier(tenant_id=tenant_id, name=name, is_active=True)
    db_session.add(supplier)
    db_session.flush()
    return supplier


def _make_partner(db_session, tenant_id, name="P"):
    partner = Partner(tenant_id=tenant_id, name=name, scope_type="company", is_active=True)
    db_session.add(partner)
    db_session.flush()
    return partner


def _make_customer(db_session, tenant_id, name="C", customer_type="regular"):
    customer = Customer(
        tenant_id=tenant_id, name=name, customer_type=customer_type, is_active=True, balance=Decimal("0")
    )
    db_session.add(customer)
    db_session.flush()
    return customer


def _counts(db_session, tenant_id):
    customers = db_session.query(func.count(Customer.id)).filter_by(tenant_id=tenant_id).scalar()
    journals = db_session.query(func.count(GLJournalEntry.id)).filter_by(tenant_id=tenant_id).scalar()
    payments = db_session.query(func.count(Payment.id)).filter_by(tenant_id=tenant_id).scalar()
    return customers, journals, payments


# ── ordinary creation does NOT create a customer ─────────────────────


def test_ordinary_supplier_creation_creates_no_customer(db_session, sample_tenant):
    before = db_session.query(func.count(Customer.id)).scalar()
    _make_supplier(db_session, sample_tenant.id)
    assert db_session.query(func.count(Customer.id)).scalar() == before


def test_ordinary_partner_creation_creates_no_customer(db_session, sample_tenant):
    before = db_session.query(func.count(Customer.id)).scalar()
    partner = _make_partner(db_session, sample_tenant.id)
    assert partner.customer_id is None
    assert db_session.query(func.count(Customer.id)).scalar() == before


# ── linking an existing customer creates nothing ─────────────────────


def test_link_existing_customer_creates_zero_customers_and_no_financial_effect(db_session, sample_tenant):
    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid)
    customer = _make_customer(db_session, tid, "Verified Party", "merchant")
    before = _counts(db_session, tid)
    customer_balance_before = Decimal(str(customer.balance or 0))

    with atomic_transaction("t"):
        linked = link_existing_customer(supplier, customer.id)

    assert linked.id == customer.id
    assert supplier.customer_id == customer.id
    assert _counts(db_session, tid) == before  # no new customer/journal/payment
    assert Decimal(str(db_session.get(Customer, customer.id).balance or 0)) == customer_balance_before
    # existing classification untouched
    assert db_session.get(Customer, customer.id).customer_type == "merchant"


def test_same_verified_customer_can_link_both_supplier_and_partner(db_session, sample_tenant):
    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid, "S")
    partner = _make_partner(db_session, tid, "P")
    customer = _make_customer(db_session, tid, "Shared Party")

    with atomic_transaction("t"):
        link_existing_customer(supplier, customer.id)
        link_existing_customer(partner, customer.id)

    assert supplier.customer_id == customer.id
    assert partner.customer_id == customer.id
    # commission field on Customer is untouched
    assert db_session.get(Customer, customer.id).partner_id is None


# ── explicit linked-customer creation ────────────────────────────────


def test_create_linked_customer_creates_exactly_one(db_session, sample_tenant):
    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid)
    before = db_session.query(func.count(Customer.id)).filter_by(tenant_id=tid).scalar()
    journals_before = db_session.query(func.count(GLJournalEntry.id)).filter_by(tenant_id=tid).scalar()

    with atomic_transaction("t"):
        customer = create_linked_customer(supplier, name="New Linked Party")

    assert supplier.customer_id == customer.id
    assert customer.customer_type == "regular"
    assert Decimal(str(customer.balance or 0)) == Decimal("0")
    assert db_session.query(func.count(Customer.id)).filter_by(tenant_id=tid).scalar() == before + 1
    assert db_session.query(func.count(GLJournalEntry.id)).filter_by(tenant_id=tid).scalar() == journals_before


def test_repeated_create_reuses_linked_customer(db_session, sample_tenant):
    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid)
    with atomic_transaction("t"):
        first = create_linked_customer(supplier, name="Party")
        count_after_first = db_session.query(func.count(Customer.id)).filter_by(tenant_id=tid).scalar()
        second = create_linked_customer(supplier, name="Party")
    assert second.id == first.id
    assert db_session.query(func.count(Customer.id)).filter_by(tenant_id=tid).scalar() == count_after_first


def test_existing_merchant_partner_classification_unchanged(db_session, sample_tenant):
    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid)
    customer = _make_customer(db_session, tid, "M", "merchant")
    with atomic_transaction("t"):
        link_existing_customer(supplier, customer.id)
    assert db_session.get(Customer, customer.id).customer_type == "merchant"


# ── tenant isolation + authorization-ish guards ──────────────────────


def test_cross_tenant_link_rejected(db_session, sample_tenant):
    from tests.factories import TenantFactory

    supplier = _make_supplier(db_session, sample_tenant.id)
    other_tenant = TenantFactory()
    db_session.flush()
    foreign = Customer(tenant_id=other_tenant.id, name="Foreign", is_active=True, balance=Decimal("0"))
    db_session.add(foreign)
    db_session.flush()
    with pytest.raises(CustomerLinkingError):
        with atomic_transaction("t"):
            link_existing_customer(supplier, foreign.id)
    assert supplier.customer_id is None


def test_link_unknown_customer_rejected(db_session, sample_tenant):
    supplier = _make_supplier(db_session, sample_tenant.id)
    with pytest.raises(CustomerLinkingError):
        with atomic_transaction("t"):
            link_existing_customer(supplier, 10_000_000)
    assert supplier.customer_id is None


# ── no silent relinking ──────────────────────────────────────────────


def test_no_silent_relinking(db_session, sample_tenant):
    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid)
    c1 = _make_customer(db_session, tid, "C1")
    c2 = _make_customer(db_session, tid, "C2")
    with atomic_transaction("t"):
        link_existing_customer(supplier, c1.id)
    with pytest.raises(CustomerLinkingError):
        with atomic_transaction("t2"):
            link_existing_customer(supplier, c2.id)
    assert supplier.customer_id == c1.id


def test_explicit_unlink_then_link(db_session, sample_tenant):
    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid)
    c1 = _make_customer(db_session, tid, "C1")
    c2 = _make_customer(db_session, tid, "C2")
    with atomic_transaction("t"):
        link_existing_customer(supplier, c1.id)
    with atomic_transaction("t2"):
        assert unlink_customer(supplier) is True
    with atomic_transaction("t3"):
        link_existing_customer(supplier, c2.id)
    assert supplier.customer_id == c2.id
    # historical customer still exists and unchanged
    assert db_session.get(Customer, c1.id) is not None


# ── idempotent repeat of same link ───────────────────────────────────


def test_link_existing_same_customer_is_idempotent(db_session, sample_tenant):
    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid)
    customer = _make_customer(db_session, tid, "C")
    with atomic_transaction("t"):
        link_existing_customer(supplier, customer.id)
        again = link_existing_customer(supplier, customer.id)
    assert again.id == customer.id
    assert supplier.customer_id == customer.id


# ── backward compatibility ───────────────────────────────────────────


def test_unlinked_records_remain_valid(db_session, sample_tenant):
    supplier = _make_supplier(db_session, sample_tenant.id)
    assert supplier.customer_id is None
    assert get_linked_customer(supplier) is None


# ── CL-04: Link Partner to existing Customer ───────────────────────────


def test_link_partner_to_existing_customer(db_session, sample_tenant):
    """CL-04: Linking a company-level Partner to an existing Customer."""
    tid = sample_tenant.id
    partner = _make_partner(db_session, tid, "Partner Co")
    customer = _make_customer(db_session, tid, "Verified Party", "regular")
    before = _counts(db_session, tid)

    with atomic_transaction("t"):
        linked = link_existing_customer(partner, customer.id)

    assert linked.id == customer.id
    assert partner.customer_id == customer.id
    assert _counts(db_session, tid) == before  # no new customer/journal/payment


# ── CL-06: Create exactly one linked Customer for Partner ──────────────


def test_create_linked_customer_for_partner(db_session, sample_tenant):
    """CL-06: Explicit linked-customer creation for a Partner = exactly one."""
    tid = sample_tenant.id
    partner = _make_partner(db_session, tid, "Partner Co")
    before = db_session.query(func.count(Customer.id)).filter_by(tenant_id=tid).scalar()
    journals_before = db_session.query(func.count(GLJournalEntry.id)).filter_by(tenant_id=tid).scalar()

    with atomic_transaction("t"):
        customer = create_linked_customer(partner, name="New Linked Party")

    assert partner.customer_id == customer.id
    assert customer.customer_type == "regular"
    assert Decimal(str(customer.balance or 0)) == Decimal("0")
    assert db_session.query(func.count(Customer.id)).filter_by(tenant_id=tid).scalar() == before + 1
    assert db_session.query(func.count(GLJournalEntry.id)).filter_by(tenant_id=tid).scalar() == journals_before


# ── CL-08: Concurrent creation requests prevent duplicate Customers ─────


def test_concurrent_create_linked_customer_prevents_duplicates(app, db_session, sample_tenant):
    """CL-08: Two concurrent create_linked_customer calls reuse one Customer."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid)
    db_session.commit()
    supplier_id = supplier.id

    barrier = Barrier(2)
    results = []

    def _worker():
        with app.app_context():
            from extensions import db as ext_db

            barrier.wait(timeout=10)
            try:
                with atomic_transaction("concurrent_link"):
                    # Re-fetch under a fresh session
                    s = ext_db.session.get(Supplier, supplier_id)
                    c = create_linked_customer(s, name="Concurrent Party")
                    ext_db.session.flush()
                    results.append(c.id)
            except Exception as exc:
                results.append(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_worker) for _ in range(2)]
        for f in futures:
            f.result()

    assert len(results) == 2
    assert all(isinstance(r, int) for r in results), f"unexpected results: {results}"
    assert results[0] == results[1], f"duplicate customers created: {results}"
    # Re-fetch in the test session to see the workers' committed change
    db_session.expire_all()
    supplier = db_session.get(Supplier, supplier_id)
    assert supplier.customer_id == results[0]


# ── CL-19: Failed creation rolls back the entire operation ─────────────


def test_failed_creation_rolls_back(db_session, sample_tenant):
    """CL-19: Failed linked-customer creation rolls back (no partial state)."""
    tid = sample_tenant.id
    supplier = _make_supplier(db_session, tid)
    before_links = supplier.customer_id

    # Create a customer and link it to another supplier first
    other_supplier = _make_supplier(db_session, tid, "Other")
    existing_customer = _make_customer(db_session, tid, "Existing", "regular")
    customers_after_setup = db_session.query(func.count(Customer.id)).filter_by(tenant_id=tid).scalar()
    with atomic_transaction("t1"):
        link_existing_customer(other_supplier, existing_customer.id)

    # Now try to link the same existing_customer to our supplier — should fail
    # because the unique constraint (tenant_id, customer_id) is violated.
    raised = False
    try:
        with atomic_transaction("t2"):
            link_existing_customer(supplier, existing_customer.id)
    except CustomerLinkingError:
        raised = True
    assert raised, "should have raised CustomerLinkingError"

    # Verify no partial state: supplier still unlinked, customer count unchanged
    assert supplier.customer_id == before_links
    assert db_session.query(func.count(Customer.id)).filter_by(tenant_id=tid).scalar() == customers_after_setup
