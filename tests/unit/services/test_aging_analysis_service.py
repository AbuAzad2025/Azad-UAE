"""Seeded equivalence checks for the aging reports.

The receivables/payables aging used to re-query per customer/supplier; it now
loads one grouped result per report. These tests seed known balances and pin
the buckets and totals so the grouping refactor cannot drift from the
per-counterparty semantics (including FIFO allocation on the payables side).
"""

from datetime import date, datetime
from decimal import Decimal

from extensions import db
from models import Customer, Payment, Purchase, Sale, Supplier
from services.aging_analysis_service import AgingAnalysisService
from utils.tenanting import set_active_tenant

AS_OF = date(2026, 12, 12)


def _sale(tid, user_id, customer_id, number, sale_date, amount, paid, payment_status):
    return Sale(
        tenant_id=tid,
        sale_number=number,
        customer_id=customer_id,
        seller_id=user_id,
        total_amount=Decimal(amount),
        amount=Decimal(amount),
        amount_aed=Decimal(amount),
        paid_amount_aed=Decimal(paid),
        payment_status=payment_status,
        status="confirmed",
        sale_date=sale_date,
    )


def test_receivables_aging_groups_unpaid_sales_by_customer(db_session, sample_tenant, sample_user):
    set_active_tenant(sample_tenant.id, user=sample_user)
    tid = sample_tenant.id
    cust_a = Customer(tenant_id=tid, name="Aging Customer A", is_active=True)
    cust_b = Customer(tenant_id=tid, name="Aging Customer B", is_active=True)
    db_session.add_all([cust_a, cust_b])
    db_session.flush()
    db_session.add_all(
        [
            _sale(tid, sample_user.id, cust_a.id, "AG-S1", datetime(2026, 12, 2, 10, 0), "1000", "400", "partial"),
            _sale(tid, sample_user.id, cust_a.id, "AG-S2", datetime(2026, 9, 28, 10, 0), "500", "0", "unpaid"),
            _sale(tid, sample_user.id, cust_b.id, "AG-S3", datetime(2026, 12, 1, 10, 0), "700", "700", "paid"),
        ]
    )
    db_session.commit()

    result = AgingAnalysisService.get_receivables_aging(as_of_date=AS_OF, tenant_id=tid)

    assert result["customer_count"] == 1
    entry = result["customers"][0]
    assert entry["customer"].id == cust_a.id
    assert entry["total"] == 1100.0
    assert entry["0-30"] == 600.0
    assert entry["61-90"] == 500.0
    assert result["totals"]["total"] == 1100.0


def test_payables_aging_allocates_payments_fifo_across_suppliers(db_session, sample_tenant, sample_user):
    set_active_tenant(sample_tenant.id, user=sample_user)
    tid = sample_tenant.id
    sup_a = Supplier(tenant_id=tid, name="Aging Supplier A", is_active=True)
    sup_b = Supplier(tenant_id=tid, name="Aging Supplier B", is_active=True)
    db_session.add_all([sup_a, sup_b])
    db_session.flush()
    db_session.add_all(
        [
            Purchase(
                tenant_id=tid,
                purchase_number="AG-P1",
                supplier_id=sup_a.id,
                supplier_name="Aging Supplier A",
                total_amount=Decimal("800"),
                amount=Decimal("800"),
                amount_aed=Decimal("800"),
                user_id=sample_user.id,
                status="confirmed",
                purchase_date=datetime(2026, 12, 7, 10, 0),
            ),
            Purchase(
                tenant_id=tid,
                purchase_number="AG-P2",
                supplier_id=sup_a.id,
                supplier_name="Aging Supplier A",
                total_amount=Decimal("400"),
                amount=Decimal("400"),
                amount_aed=Decimal("400"),
                user_id=sample_user.id,
                status="confirmed",
                purchase_date=datetime(2026, 11, 2, 10, 0),
            ),
            Payment(
                tenant_id=tid,
                payment_number="AG-PAY1",
                payment_type="supplier",
                supplier_id=sup_a.id,
                direction="outgoing",
                amount=Decimal("900"),
                amount_aed=Decimal("900"),
                payment_method="bank",
                payment_confirmed=True,
                payment_date=datetime(2026, 12, 11, 10, 0),
            ),
        ]
    )
    db_session.commit()

    result = AgingAnalysisService.get_payables_aging(as_of_date=AS_OF, tenant_id=tid)

    assert result["supplier_count"] == 1
    entry = result["suppliers"][0]
    assert entry["supplier"].id == sup_a.id
    # FIFO: the November invoice (400) is settled first, then 500 of the
    # December one — the 300 balance sits in the 0-30 bucket.
    assert entry["total"] == 300.0, entry
    assert entry["0-30"] == 300.0, entry
    assert result["totals"]["total"] == 300.0
