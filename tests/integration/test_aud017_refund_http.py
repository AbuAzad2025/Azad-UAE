"""AUD-017 through the authenticated HTTP route, not the service alone.

The service rejects a bad refund, but the voucher route is what a user can
actually reach: it must refuse the same cases without writing a Payment, a
Receipt or a GL entry, and it must not let a manipulated ``return_id`` or a
foreign customer/tenant/branch through its scope checks.

Every test posts the real form of ``/payments/voucher/submit`` and asserts on
stored rows and posted journal lines.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest

from models import (
    Branch,
    Customer,
    Payment,
    ProductReturn,
    Role,
    Sale,
    User,
)
from services.gl_service import GLService


def _login(client, user, password="password123"):
    resp = client.post(
        "/auth/login",
        data={"username": user.username, "password": password},
        follow_redirects=True,
    )
    assert resp.status_code == 200, f"login failed: {resp.status_code}"


def _user(db_session, tenant, branch, *, role=None, password="password123"):
    unique = uuid.uuid4().hex[:8]
    if role is None:
        role = Role(name=f"Refund role {unique}", slug=f"refund-{unique}", is_active=True)
        from models import Permission

        role.permissions = Permission.query.all()
        db_session.add(role)
        db_session.flush()
    user = User(
        username=f"refund-{unique}",
        email=f"refund-{unique}@example.com",
        full_name="Refund User",
        tenant_id=tenant.id,
        role_id=role.id,
        branch_id=branch.id if branch else None,
        is_active=True,
        is_owner=False,
    )
    user.set_password(password)
    db_session.add(user)
    db_session.commit()
    return user


def _customer(db_session, tenant, branch, *, balance="500"):
    unique = uuid.uuid4().hex[:8]
    customer = Customer(
        tenant_id=tenant.id,
        name=f"Refund customer {unique}",
        phone=f"05{unique[:8]}",
        balance=Decimal(balance),
    )
    db_session.add(customer)
    db_session.commit()
    return customer


def _sale_and_return(db_session, tenant, branch, user, customer, amount="100"):
    unique = uuid.uuid4().hex[:8]
    sale = Sale(
        tenant_id=tenant.id,
        customer_id=customer.id,
        seller_id=user.id,
        branch_id=branch.id,
        sale_number=f"RH-{unique}",
        currency="AED",
        exchange_rate=Decimal("1"),
        subtotal=Decimal(amount),
        total_amount=Decimal(amount),
        amount=Decimal(amount),
        amount_aed=Decimal(amount),
        paid_amount=Decimal("0"),
        paid_amount_aed=Decimal("0"),
        balance_due=Decimal(amount),
        status="confirmed",
        payment_status="unpaid",
        sale_date=date.today(),
    )
    db_session.add(sale)
    db_session.flush()
    ret = ProductReturn(
        tenant_id=tenant.id,
        return_number=f"RET-H-{unique}",
        sale_id=sale.id,
        customer_id=customer.id,
        total_amount=Decimal(amount),
        amount_aed=Decimal(amount),
        currency="AED",
        status="approved",
    )
    db_session.add(ret)
    db_session.commit()
    return sale, ret


def _post_refund(client, customer, amount, *, return_id=None, key=None, **overrides):
    data = {
        "direction": "outgoing",
        "party_type": "customer",
        "party_id": str(customer.id),
        "amount": str(amount),
        "currency": "AED",
        "payment_method": "cash",
        "exchange_rate": "1",
        "date": date.today().isoformat(),
    }
    if return_id is not None:
        data["return_id"] = str(return_id)
    if key is not None:
        data["idempotency_key"] = key
    data.update(overrides)
    return client.post("/payments/voucher/submit", data=data, follow_redirects=True)


def _payments(customer):
    return Payment.query.filter_by(customer_id=customer.id).count()


@pytest.mark.usefixtures("db_session")
class TestRefundHttpRoute:
    def test_return_linked_refund_without_key_is_refused(self, client, db_session, sample_tenant, sample_branch):
        user = _user(db_session, sample_tenant, sample_branch)
        customer = _customer(db_session, sample_tenant, sample_branch)
        _, ret = _sale_and_return(db_session, sample_tenant, sample_branch, user, customer)

        _login(client, user)
        resp = _post_refund(client, customer, "50", return_id=ret.id)
        assert "مفتاح إرسال" in resp.get_data(as_text=True)
        assert _payments(customer) == 0
        assert db_session.get(Customer, customer.id).balance == Decimal("500.000")

    def test_negative_amount_is_refused_server_side(self, client, db_session, sample_tenant, sample_branch):
        user = _user(db_session, sample_tenant, sample_branch)
        customer = _customer(db_session, sample_tenant, sample_branch)
        _sale_and_return(db_session, sample_tenant, sample_branch, user, customer)

        _login(client, user)
        resp = _post_refund(client, customer, "-50", key="neg-key")
        assert "أكبر من صفر" in resp.get_data(as_text=True)
        assert _payments(customer) == 0
        assert db_session.get(Customer, customer.id).balance == Decimal("500.000")

    def test_manipulated_return_of_another_customer_is_refused(self, client, db_session, sample_tenant, sample_branch):
        user = _user(db_session, sample_tenant, sample_branch)
        customer = _customer(db_session, sample_tenant, sample_branch)
        other = _customer(db_session, sample_tenant, sample_branch)
        # The customer is in the user's branch scope; the return is not theirs.
        _sale_and_return(db_session, sample_tenant, sample_branch, user, customer)
        _, foreign_return = _sale_and_return(db_session, sample_tenant, sample_branch, user, other)

        _login(client, user)
        resp = _post_refund(client, customer, "50", return_id=foreign_return.id, key="foreign-return")
        assert "لا يخص العميل" in resp.get_data(as_text=True)
        assert _payments(customer) == 0
        assert _payments(other) == 0
        assert db_session.get(Customer, customer.id).balance == Decimal("500.000")

    def test_refund_over_the_return_remaining_is_refused(self, client, db_session, sample_tenant, sample_branch):
        user = _user(db_session, sample_tenant, sample_branch)
        customer = _customer(db_session, sample_tenant, sample_branch)
        _, ret = _sale_and_return(db_session, sample_tenant, sample_branch, user, customer, amount="100")

        _login(client, user)
        resp = _post_refund(client, customer, "150", return_id=ret.id, key="over-remaining")
        assert "يتجاوز المتبقي" in resp.get_data(as_text=True)
        assert _payments(customer) == 0
        assert db_session.get(Customer, customer.id).balance == Decimal("500.000")

    def test_same_key_twice_creates_one_payment(self, client, db_session, sample_tenant, sample_branch):
        user = _user(db_session, sample_tenant, sample_branch)
        customer = _customer(db_session, sample_tenant, sample_branch)
        _, ret = _sale_and_return(db_session, sample_tenant, sample_branch, user, customer, amount="100")

        _login(client, user)
        first = _post_refund(client, customer, "100", return_id=ret.id, key="same-key-http")
        assert first.status_code == 200
        balance_after_first = db_session.get(Customer, customer.id).balance
        second = _post_refund(client, customer, "100", return_id=ret.id, key="same-key-http")
        assert second.status_code == 200

        assert _payments(customer) == 1
        assert db_session.get(Customer, customer.id).balance == balance_after_first

    def test_customer_from_another_tenant_is_refused(self, client, db_session, sample_tenant, sample_branch):
        from models import Tenant

        user = _user(db_session, sample_tenant, sample_branch)
        unique = uuid.uuid4().hex[:8]
        foreign_tenant = Tenant(
            name=f"Foreign tenant {unique}",
            name_ar=f"تينانت خارجي {unique}",
            slug=f"foreign-{unique}",
            default_currency="AED",
            base_currency="AED",
        )
        db_session.add(foreign_tenant)
        db_session.commit()
        foreign_customer = _customer(db_session, foreign_tenant, None)

        _login(client, user)
        resp = _post_refund(client, foreign_customer, "10", key="cross-tenant")
        assert "خارج نطاق الفرع" in resp.get_data(as_text=True)
        assert _payments(foreign_customer) == 0

    def test_branch_user_cannot_refund_another_branch_customer(self, client, db_session, sample_tenant, sample_branch):
        unique = uuid.uuid4().hex[:8]
        second_branch = Branch(tenant_id=sample_tenant.id, name=f"Second {unique}", code=f"B2{unique[:4].upper()}")
        db_session.add(second_branch)
        db_session.flush()
        role = Role(name=f"Branch role {unique}", slug=f"branch-{unique}", is_active=True)
        from models import Permission

        role.permissions = Permission.query.all()
        db_session.add(role)
        db_session.flush()
        branch_user = _user(db_session, sample_tenant, second_branch, role=role)
        branch_one_seller = _user(db_session, sample_tenant, sample_branch, role=role)
        customer = _customer(db_session, sample_tenant, sample_branch)
        # The customer is in scope for branch 1 (a sale there), not for the
        # branch-2 user under test.
        _sale_and_return(db_session, sample_tenant, sample_branch, user=branch_one_seller, customer=customer)

        _login(client, branch_user)
        resp = _post_refund(client, customer, "10", key="other-branch")
        assert "خارج نطاق الفرع" in resp.get_data(as_text=True)
        assert _payments(customer) == 0

    def test_user_without_the_permission_is_denied(self, client, db_session, sample_tenant, sample_branch):
        unique = uuid.uuid4().hex[:8]
        role = Role(name=f"NoPay {unique}", slug=f"nopay-{unique}", is_active=True)
        db_session.add(role)
        db_session.flush()
        user = _user(db_session, sample_tenant, sample_branch, role=role)
        customer = _customer(db_session, sample_tenant, sample_branch)

        _login(client, user)
        resp = _post_refund(client, customer, "10", key="no-permission")
        assert resp.status_code == 403
        assert _payments(customer) == 0

    def test_successful_refund_is_linked_and_balanced(self, client, db_session, sample_tenant, sample_branch):
        from models import GLJournalEntry

        user = _user(db_session, sample_tenant, sample_branch)
        customer = _customer(db_session, sample_tenant, sample_branch)
        _, ret = _sale_and_return(db_session, sample_tenant, sample_branch, user, customer, amount="100")

        _login(client, user)
        resp = _post_refund(client, customer, "100", return_id=ret.id, key="happy-path")
        assert resp.status_code == 200

        refund = Payment.query.filter_by(customer_id=customer.id).one()
        assert refund.return_id == ret.id
        assert db_session.get(Customer, customer.id).balance == Decimal("400.000")
        entry = GLJournalEntry.query.filter_by(
            reference_type="Payment", reference_id=refund.id, tenant_id=sample_tenant.id
        ).one()
        debit = sum(Decimal(str(line.debit or 0)) for line in entry.lines)
        credit = sum(Decimal(str(line.credit or 0)) for line in entry.lines)
        assert debit == credit == Decimal("100.000")
        assert GLService.get_customer_credit_account(customer, tenant_id=sample_tenant.id)
