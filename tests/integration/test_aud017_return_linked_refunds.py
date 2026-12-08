"""AUD-017: return-linked refund attribution on real PostgreSQL.

Each test uses real rows and the service's real row locks; only ``current_user``
is injected (there is no request in a service-level test). The GL posting is
real wherever the fixture chart provides the accounts.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from extensions import db
from models import Payment, ProductReturn
from services.payment_service import PaymentService
from tests.factories import SaleFactory


def _approved_return(sale, amount, status="approved"):
    ret = ProductReturn(
        tenant_id=sale.tenant_id,
        return_number=f"RET-T-{sale.id}-{amount}-{status}",
        sale_id=sale.id,
        customer_id=sale.customer_id,
        total_amount=Decimal(amount),
        amount_aed=Decimal(amount),
        currency="AED",
        status=status,
    )
    db.session.add(ret)
    db.session.flush()
    return ret


def _refund(sale, amount, return_id=None, currency="AED", rate="1", amount_aed=None, branch_id=None, key=None):
    return PaymentService.create_customer_refund(
        customer_id=sale.customer_id,
        amount=Decimal(amount),
        currency=currency,
        exchange_rate=Decimal(rate),
        amount_aed=Decimal(amount_aed if amount_aed is not None else amount),
        payment_method="cash",
        branch_id=branch_id,
        tenant_id=sale.tenant_id,
        return_id=return_id,
        idempotency_key=key,
    )


@pytest.mark.usefixtures("db_session")
class TestReturnLinkedRefunds:
    def test_full_refund_then_duplicate_refused(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        first = _refund(sale, "100", return_id=ret.id)
        assert first.return_id == ret.id
        with pytest.raises(ValueError, match="بالكامل"):
            _refund(sale, "10", return_id=ret.id)

    def test_duplicate_with_unrelated_credit_refused(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("1000"))
        ret = _approved_return(sale, "100")
        _refund(sale, "100", return_id=ret.id)
        # The customer still holds 900 of unrelated credit, but the return is spent.
        with pytest.raises(ValueError, match="بالكامل"):
            _refund(sale, "50", return_id=ret.id)

    def test_excessive_refund_refused(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("1000"))
        ret = _approved_return(sale, "100")
        with pytest.raises(ValueError, match="يتجاوز المتبقي"):
            _refund(sale, "150", return_id=ret.id)

    def test_multiple_partial_refunds(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        _refund(sale, "40", return_id=ret.id)
        _refund(sale, "60", return_id=ret.id)
        with pytest.raises(ValueError, match="بالكامل"):
            _refund(sale, "1", return_id=ret.id)

    def test_wrong_customer_return_refused(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        other = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        foreign_return = _approved_return(other, "100")
        with pytest.raises(ValueError, match="لا يخص العميل"):
            _refund(sale, "10", return_id=foreign_return.id)

    def test_unapproved_return_refused(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100", status="pending")
        with pytest.raises(ValueError, match="غير معتمد"):
            _refund(sale, "10", return_id=ret.id)

    def test_unlinked_refund_keeps_aggregate_cap(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("100"))
        # return_id=None: the general credit cap still applies.
        with pytest.raises(ValueError, match="يتجاوز رصيد العميل"):
            _refund(sale, "150")

    def test_refused_refund_leaves_no_payment_and_no_balance_change(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        balance_before = sale.customer.balance
        payments_before = Payment.query.filter_by(customer_id=sale.customer_id).count()
        with pytest.raises(ValueError):
            _refund(sale, "150", return_id=ret.id)
        db.session.flush()
        assert Payment.query.filter_by(customer_id=sale.customer_id).count() == payments_before
        assert sale.customer.balance == balance_before

    def test_deleted_refund_restores_refundable(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        refund = _refund(sale, "100", return_id=ret.id)
        db.session.delete(refund)
        db.session.flush()
        # The refundable amount is derived from existing linked refunds, so a
        # deleted one no longer consumes it.
        again = _refund(sale, "100", return_id=ret.id)
        assert again.return_id == ret.id

    def test_multi_currency_uses_aed_amount(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        # 50 USD at rate 2.0 = 100 AED: exactly the whole return.
        _refund(sale, "50", return_id=ret.id, currency="USD", rate="2", amount_aed="100")
        with pytest.raises(ValueError, match="بالكامل"):
            _refund(sale, "1", return_id=ret.id)

    def test_same_key_sequential_duplicate_creates_one_payment(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        first = _refund(sale, "40", return_id=ret.id, key="refund-key-1")
        balance_after_first = sale.customer.balance
        second = _refund(sale, "40", return_id=ret.id, key="refund-key-1")
        assert second.id == first.id
        assert Payment.query.filter_by(customer_id=sale.customer_id).count() == 1
        assert sale.customer.balance == balance_after_first

    def test_same_key_conflicting_payload_rejected(self, sample_tenant, sample_user, mocker):
        from services.idempotency_service import IdempotencyHashMismatchError

        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        _refund(sale, "40", return_id=ret.id, key="refund-key-2")
        with pytest.raises(IdempotencyHashMismatchError):
            _refund(sale, "30", return_id=ret.id, key="refund-key-2")

    def test_independent_partials_with_different_keys(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        a = _refund(sale, "40", return_id=ret.id, key="refund-key-3a")
        b = _refund(sale, "40", return_id=ret.id, key="refund-key-3b")
        assert a.id != b.id
        assert Payment.query.filter_by(customer_id=sale.customer_id).count() == 2

    def test_rollback_frees_the_key_for_a_valid_retry(self, sample_tenant, sample_user, mocker):
        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100", status="pending")
        with pytest.raises(ValueError, match="غير معتمد"):
            # The route runs the service inside atomic_transaction: the
            # savepoint mirrors that boundary so the failure really rolls back.
            with db.session.begin_nested():
                _refund(sale, "40", return_id=ret.id, key="refund-key-4")
        # The refusal rolled the whole unit of work back, key included.
        ret.status = "approved"
        db.session.flush()
        payment = _refund(sale, "40", return_id=ret.id, key="refund-key-4")
        assert payment.return_id == ret.id
        assert Payment.query.filter_by(customer_id=sale.customer_id).count() == 1

    def test_cross_tenant_return_refused(self, sample_tenant, sample_user, mocker):
        from tests.factories import TenantFactory

        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        other_tenant = TenantFactory()
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        foreign_sale = SaleFactory(tenant=other_tenant, customer__balance=Decimal("500"))
        foreign_return = _approved_return(foreign_sale, "100")
        with pytest.raises(ValueError, match="لا يخص العميل"):
            _refund(sale, "10", return_id=foreign_return.id)

    def test_linked_return_cannot_be_deleted(self, sample_tenant, sample_user, mocker):
        from sqlalchemy.exc import IntegrityError

        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        refund = _refund(sale, "50", return_id=ret.id)
        # The attribution of a posted refund is financial history: the FK is
        # RESTRICT, so a hard delete of the return cannot orphan it. Returns
        # are archived, not deleted.
        with pytest.raises(IntegrityError):
            with db.session.begin_nested():
                db.session.delete(ret)
                db.session.flush()
        assert refund.return_id == ret.id

    def test_official_reversal_then_a_subsequent_valid_refund(self, sample_tenant, sample_user, mocker):
        """Reversing a refund's journal entry is an accounting correction.

        It does not silently free the return for a second payout (the payment
        row is the financial record), and it must not block later refunds of
        what genuinely remains.
        """
        from models import GLJournalEntry
        from services.gl_service import GLService
        from utils.gl_reference_types import GLRef

        mocker.patch("services.payment_service.current_user", MagicMock(id=sample_user.id, is_authenticated=True))
        sale = SaleFactory(tenant=sample_tenant, customer__balance=Decimal("500"))
        ret = _approved_return(sale, "100")
        first = _refund(sale, "40", return_id=ret.id, key="reversal-1")

        reversed_entries = GLService.reverse_entry(
            reference_type=GLRef.PAYMENT,
            reference_id=first.id,
            description="Official reversal of a refund",
            tenant_id=sample_tenant.id,
        )
        assert reversed_entries, "the refund entry was not found to reverse"

        second = _refund(sale, "40", return_id=ret.id, key="reversal-2")
        assert second.id != first.id
        # 40 + 40 of 100 is refunded; the remaining 20 is still capped.
        with pytest.raises(ValueError, match="يتجاوز المتبقي"):
            _refund(sale, "30", return_id=ret.id, key="reversal-3")

        from models import Customer

        db.session.expire_all()
        assert db.session.get(Customer, sale.customer_id).balance == Decimal("420.000")

        entries = GLJournalEntry.query.filter(
            GLJournalEntry.tenant_id == sample_tenant.id,
            GLJournalEntry.reference_type == GLRef.PAYMENT,
            GLJournalEntry.reference_id.in_([first.id, second.id]),
        ).all()
        net = {}
        for entry in entries:
            for line in entry.lines:
                net[line.account_id] = (
                    net.get(line.account_id, Decimal("0"))
                    + Decimal(str(line.debit or 0))
                    - Decimal(str(line.credit or 0))
                )
        second_entry = [e for e in entries if e.reference_id == second.id and e.reversed_entry_id is None]
        assert len(second_entry) == 1
        expected = {}
        for line in second_entry[0].lines:
            expected[line.account_id] = (
                expected.get(line.account_id, Decimal("0"))
                + Decimal(str(line.debit or 0))
                - Decimal(str(line.credit or 0))
            )
        assert net == expected
