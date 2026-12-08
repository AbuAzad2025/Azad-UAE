"""Receipt deletion on real PostgreSQL: every effect of the receipt is reversed.

A receipt is not one row. Creating it moves the customer sub-ledger, settles
invoice allocations (each carrying the invoice's historical receivable at its
frozen rate), posts cash/AR to the ledger and may realize an FX difference.
Deleting it must undo *all* of that in one atomic unit - or none of it.

The assertions below are on stored rows and posted journal lines, never on the
redirect: a route that flashes success and reverses nothing would pass a
status-code check. The deletion is exercised through the real HTTP route with
the real ``atomic_transaction`` boundary.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from models import (
    Customer,
    GLAccount,
    GLJournalEntry,
    GLJournalLine,
    Payment,
    Receipt,
    Sale,
)
from services.gl_service import GLService
from services.payment_service import PaymentService


def _login(client, user):
    resp = client.post(
        "/auth/login",
        data={"username": user.username, "password": "password123"},
        follow_redirects=True,
    )
    assert resp.status_code == 200, f"login failed: {resp.status_code}"


def _gl_balance(db_session, tenant_id, account_code):
    """Posted debit-credit balance of one account for one tenant."""
    stmt = (
        select(
            func.coalesce(func.sum(GLJournalLine.debit), 0),
            func.coalesce(func.sum(GLJournalLine.credit), 0),
        )
        .select_from(GLJournalLine)
        .join(GLJournalEntry, GLJournalEntry.id == GLJournalLine.entry_id)
        .join(GLAccount, GLAccount.id == GLJournalLine.account_id)
        .where(
            GLAccount.code == str(account_code),
            GLJournalEntry.tenant_id == tenant_id,
            GLJournalEntry.status == "posted",
        )
    )
    debit, credit = db_session.execute(stmt).one()
    return Decimal(str(debit or 0)) - Decimal(str(credit or 0))


def _accounts(sale, customer, tenant_id):
    return (
        GLService.get_payment_debit_account("cash", branch_id=sale.branch_id, tenant_id=tenant_id),
        GLService.get_customer_credit_account(customer, branch_id=sale.branch_id, tenant_id=tenant_id),
    )


def _sale(db_session, tenant, branch, user, *, amount="500", currency="AED", rate="1", customer_balance="0"):
    unique = uuid.uuid4().hex[:8]
    customer = Customer(
        tenant_id=tenant.id,
        name=f"Receipt delete customer {unique}",
        phone=f"05{unique[:8]}",
        balance=Decimal(customer_balance),
    )
    db_session.add(customer)
    db_session.flush()
    amount = Decimal(amount)
    sale = Sale(
        tenant_id=tenant.id,
        customer_id=customer.id,
        seller_id=user.id,
        branch_id=branch.id,
        sale_number=f"RD-{unique}",
        currency=currency,
        exchange_rate=Decimal(rate),
        subtotal=amount,
        total_amount=amount,
        amount=amount,
        amount_aed=(amount * Decimal(rate)),
        paid_amount=Decimal("0"),
        paid_amount_aed=Decimal("0"),
        balance_due=(amount * Decimal(rate)),
        status="confirmed",
        payment_status="unpaid",
        sale_date=date.today(),
    )
    db_session.add(sale)
    db_session.commit()
    return sale, customer


def _receipt(db_session, sale, customer, amount, *, allocate=None, currency="AED", rate="1"):
    data = {
        "customer_id": customer.id,
        "amount": Decimal(amount),
        "currency": currency,
        "payment_method": "cash",
        "branch_id": sale.branch_id,
    }
    if rate != "1":
        data["user_exchange_rate"] = Decimal(rate)
    if allocate is not None:
        data["allocate_to_sales"] = allocate
    receipt = PaymentService.create_receipt(data)
    db_session.commit()
    return receipt


def _delete(client, receipt_id, **kwargs):
    # payments_bp is mounted under /payments.
    return client.post(f"/payments/receipts/{receipt_id}/delete", follow_redirects=False, **kwargs)


@pytest.mark.usefixtures("db_session")
class TestReceiptDeletion:
    def test_fully_paid_invoice_is_reopened_and_cash_ar_restored(
        self, client, db_session, sample_tenant, sample_branch, sample_user
    ):
        sale, customer = _sale(db_session, sample_tenant, sample_branch, sample_user)
        cash_code, ar_code = _accounts(sale, customer, sample_tenant.id)
        receipt = _receipt(db_session, sale, customer, "500", allocate={sale.id: Decimal("500")})

        assert sale.payment_status == "paid"
        assert sale.balance_due == Decimal("0.000")
        assert customer.balance == Decimal("500.000")
        assert _gl_balance(db_session, sample_tenant.id, cash_code) == Decimal("500.000")
        assert _gl_balance(db_session, sample_tenant.id, ar_code) == Decimal("-500.000")

        _login(client, sample_user)
        resp = _delete(client, receipt.id)
        assert resp.status_code == 302

        db_session.expire_all()
        assert db_session.get(Receipt, receipt.id) is None
        assert Payment.query.filter_by(customer_id=customer.id).count() == 0
        sale = db_session.get(Sale, sale.id)
        assert sale.payment_status == "unpaid"
        assert sale.balance_due == Decimal("500.000")
        assert Decimal(str(sale.paid_amount_aed or 0)) == Decimal("0")
        assert db_session.get(Customer, customer.id).balance == Decimal("0.000")
        assert _gl_balance(db_session, sample_tenant.id, cash_code) == Decimal("0.000")
        assert _gl_balance(db_session, sample_tenant.id, ar_code) == Decimal("0.000")

    def test_partially_paid_invoice_keeps_its_remaining_balance(
        self, client, db_session, sample_tenant, sample_branch, sample_user
    ):
        sale, customer = _sale(db_session, sample_tenant, sample_branch, sample_user)
        receipt = _receipt(db_session, sale, customer, "200", allocate={sale.id: Decimal("200")})
        assert sale.payment_status == "partial"
        assert sale.balance_due == Decimal("300.000")

        _login(client, sample_user)
        assert _delete(client, receipt.id).status_code == 302

        db_session.expire_all()
        sale = db_session.get(Sale, sale.id)
        assert sale.payment_status == "unpaid"
        assert sale.balance_due == Decimal("500.000")
        assert db_session.get(Customer, customer.id).balance == Decimal("0.000")

    def test_deleting_one_of_two_receipts_keeps_the_other_settlement(
        self, client, db_session, sample_tenant, sample_branch, sample_user
    ):
        sale, customer = _sale(db_session, sample_tenant, sample_branch, sample_user)
        first = _receipt(db_session, sale, customer, "200", allocate={sale.id: Decimal("200")})
        second = _receipt(db_session, sale, customer, "300", allocate={sale.id: Decimal("300")})
        assert sale.payment_status == "paid"

        _login(client, sample_user)
        assert _delete(client, second.id).status_code == 302

        db_session.expire_all()
        assert db_session.get(Receipt, first.id) is not None
        assert db_session.get(Receipt, second.id) is None
        sale = db_session.get(Sale, sale.id)
        assert sale.payment_status == "partial"
        assert sale.balance_due == Decimal("300.000")
        assert db_session.get(Customer, customer.id).balance == Decimal("200.000")

        assert _delete(client, first.id).status_code == 302
        db_session.expire_all()
        sale = db_session.get(Sale, sale.id)
        assert sale.payment_status == "unpaid"
        assert sale.balance_due == Decimal("500.000")
        assert db_session.get(Customer, customer.id).balance == Decimal("0.000")

    def test_manual_receipt_deletion_restores_customer_balance(
        self, client, db_session, sample_tenant, sample_branch, sample_user
    ):
        """A receipt without allocations still credited the customer."""
        sale, customer = _sale(db_session, sample_tenant, sample_branch, sample_user)
        cash_code, ar_code = _accounts(sale, customer, sample_tenant.id)
        receipt = _receipt(db_session, sale, customer, "300")
        assert receipt.source_type == "manual"
        assert customer.balance == Decimal("300.000")
        assert _gl_balance(db_session, sample_tenant.id, cash_code) == Decimal("300.000")
        assert _gl_balance(db_session, sample_tenant.id, ar_code) == Decimal("-300.000")

        _login(client, sample_user)
        assert _delete(client, receipt.id).status_code == 302

        db_session.expire_all()
        assert db_session.get(Receipt, receipt.id) is None
        assert db_session.get(Customer, customer.id).balance == Decimal("0.000")
        assert _gl_balance(db_session, sample_tenant.id, cash_code) == Decimal("0.000")
        assert _gl_balance(db_session, sample_tenant.id, ar_code) == Decimal("0.000")
        # A manual receipt never touched the invoice; deleting it must not either.
        sale = db_session.get(Sale, sale.id)
        assert sale.balance_due == Decimal("500.000")
        assert sale.payment_status == "unpaid"

    def test_legacy_sale_receipt_without_allocations_reverses_invoice_and_balance(
        self, client, db_session, sample_tenant, sample_branch, sample_user
    ):
        """A pre-allocation receipt: source points at the sale, no Payment rows."""
        sale, customer = _sale(db_session, sample_tenant, sample_branch, sample_user)
        cash_code, ar_code = _accounts(sale, customer, sample_tenant.id)
        receipt = _receipt(db_session, sale, customer, "200", allocate={sale.id: Decimal("200")})
        # Simulate the historical shape: the receipt settled the invoice but no
        # allocation record exists for it.
        Payment.query.filter_by(customer_id=customer.id).delete(synchronize_session=False)
        db_session.commit()
        assert sale.paid_amount_aed == Decimal("200.000")

        _login(client, sample_user)
        assert _delete(client, receipt.id).status_code == 302

        db_session.expire_all()
        assert db_session.get(Receipt, receipt.id) is None
        sale = db_session.get(Sale, sale.id)
        assert sale.payment_status == "unpaid"
        assert sale.balance_due == Decimal("500.000")
        assert db_session.get(Customer, customer.id).balance == Decimal("0.000")
        assert _gl_balance(db_session, sample_tenant.id, cash_code) == Decimal("0.000")
        assert _gl_balance(db_session, sample_tenant.id, ar_code) == Decimal("0.000")

    def test_historical_fx_receipt_deletion_reverses_allocation_and_fx(
        self, client, db_session, sample_tenant, sample_branch, sample_user
    ):
        """Invoice frozen at 3.0, money arrived at 4.0: the 50 gain is reversed too."""
        sale, customer = _sale(
            db_session, sample_tenant, sample_branch, sample_user, amount="100", currency="USD", rate="3"
        )
        cash_code, ar_code = _accounts(sale, customer, sample_tenant.id)
        receipt = _receipt(
            db_session, sale, customer, "50", allocate={sale.id: Decimal("50")}, currency="USD", rate="4"
        )
        assert receipt.amount_aed == Decimal("200.000")
        # The allocation settled 150 of historical receivable; the customer
        # gets that, never the 50 realized FX gain.
        assert db_session.get(Customer, customer.id).balance == Decimal("150.000")
        assert _gl_balance(db_session, sample_tenant.id, cash_code) == Decimal("200.000")
        assert _gl_balance(db_session, sample_tenant.id, ar_code) == Decimal("-150.000")

        _login(client, sample_user)
        assert _delete(client, receipt.id).status_code == 302

        db_session.expire_all()
        assert db_session.get(Receipt, receipt.id) is None
        assert db_session.get(Customer, customer.id).balance == Decimal("0.000")
        assert _gl_balance(db_session, sample_tenant.id, cash_code) == Decimal("0.000")
        assert _gl_balance(db_session, sample_tenant.id, ar_code) == Decimal("0.000")
        sale = db_session.get(Sale, sale.id)
        assert sale.payment_status == "unpaid"
        assert sale.balance_due == Decimal("300.000")

    def test_repeated_deletion_is_refused_and_changes_nothing(
        self, client, db_session, sample_tenant, sample_branch, sample_user
    ):
        sale, customer = _sale(db_session, sample_tenant, sample_branch, sample_user)
        receipt = _receipt(db_session, sale, customer, "100", allocate={sale.id: Decimal("100")})

        _login(client, sample_user)
        assert _delete(client, receipt.id).status_code == 302
        balance_after = db_session.get(Customer, customer.id).balance

        second = _delete(client, receipt.id)
        assert second.status_code == 404
        db_session.expire_all()
        assert db_session.get(Customer, customer.id).balance == balance_after
        assert Payment.query.filter_by(customer_id=customer.id).count() == 0

    def test_failed_deletion_rolls_back_the_reversal(
        self, client, db_session, sample_tenant, sample_branch, sample_user, mocker
    ):
        """The GL reversal and the balance move happen before the delete; a
        failure there must leave none of them behind."""
        sale, customer = _sale(db_session, sample_tenant, sample_branch, sample_user)
        cash_code, ar_code = _accounts(sale, customer, sample_tenant.id)
        receipt = _receipt(db_session, sale, customer, "100", allocate={sale.id: Decimal("100")})
        balance_before = db_session.get(Customer, customer.id).balance
        cash_before = _gl_balance(db_session, sample_tenant.id, cash_code)
        ar_before = _gl_balance(db_session, sample_tenant.id, ar_code)

        _login(client, sample_user)
        mocker.patch.object(PaymentService, "delete_receipt", side_effect=RuntimeError("simulated delete failure"))
        resp = _delete(client, receipt.id)
        assert resp.status_code == 302

        db_session.expire_all()
        assert db_session.get(Receipt, receipt.id) is not None
        assert Payment.query.filter_by(customer_id=customer.id).count() == 1
        assert db_session.get(Customer, customer.id).balance == balance_before
        assert _gl_balance(db_session, sample_tenant.id, cash_code) == cash_before
        assert _gl_balance(db_session, sample_tenant.id, ar_code) == ar_before
        sale = db_session.get(Sale, sale.id)
        assert sale.payment_status == "partial"
        assert Decimal(str(sale.paid_amount_aed or 0)) == Decimal("100.000")
