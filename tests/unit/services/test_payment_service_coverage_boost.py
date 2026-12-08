"""Real coverage tests for services/payment_service.py.

Focuses on the guarded branches: transaction-rate input requirement, branch
identity claims, supplier FX gain/loss, cheque and refund paths, and the
tenant/branch-scoped balance lookups.  GL and DB boundaries are mocked.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

MODULE = "services.payment_service"


def _supplier(**kw):
    defaults = {
        "id": 3,
        "tenant_id": 1,
        "name": "Supplier",
        "apply_payment": MagicMock(),
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _customer(**kw):
    defaults = {
        "id": 4,
        "tenant_id": 1,
        "name": "Customer",
        "apply_receipt": MagicMock(),
        "adjust_balance": MagicMock(),
        "get_balance_aed": MagicMock(return_value=Decimal("10")),
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _purchase(**kw):
    defaults = {
        "id": 21,
        "tenant_id": 1,
        "amount_aed": Decimal("350"),
        "currency": "USD",
        "exchange_rate": Decimal("3.5"),
        "get_paid_amount": MagicMock(return_value=Decimal("0")),
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _payment(**kw):
    defaults = {
        "id": 5,
        "tenant_id": 1,
        "payment_number": "PAY-5",
        "amount": Decimal("100"),
        "amount_aed": Decimal("100"),
        "currency": "USD",
        "exchange_rate": Decimal("3.6"),
        "branch_id": 2,
        "payment_confirmed": True,
        "purchase_id": None,
        "cheque": None,
        "payment_method": "cash",
        "cheque_id": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


class TestNumberAndContextHelpers:
    def test_generate_number_maps_known_and_unknown_models(self):
        from services.payment_service import generate_number

        with patch(f"{MODULE}.DocumentSequenceService.next_number") as next_number:
            generate_number("PAY", SimpleNamespace(__name__="Payment"), "payment_number", tenant_id=1)
            assert next_number.call_args.kwargs["code"] == "payment"
            generate_number("X", SimpleNamespace(__name__="Mystery"), "x", tenant_id=1)
            assert next_number.call_args.kwargs["code"] == "mystery"

    def test_authenticated_flag_failure_is_treated_as_anonymous(self):
        from services.payment_service import PaymentService

        class _Actor:
            id = 9
            tenant_id = 1

            @property
            def is_authenticated(self):
                raise RuntimeError("no auth backend")

        actor = _Actor()
        branch = SimpleNamespace(id=44, tenant_id=1)
        with (
            patch(f"{MODULE}.db.session.get", return_value=branch),
            patch("utils.branching.user_can_access_branch") as access,
        ):
            assert PaymentService._resolve_branch_id(44, user=actor) == 44
        access.assert_not_called()


class TestRateAndBranchGuards:
    def test_needs_input_rate_is_refused(self):
        from services.payment_service import PaymentService

        with patch(
            f"{MODULE}.ExchangeRateService.resolve_exchange_rate_for_transaction",
            return_value={"rate_mode": "needs_input"},
        ):
            with pytest.raises(ValueError, match="سعر الصرف"):
                PaymentService._resolve_transaction_rate("USD", None, 1)

    def test_resolved_rate_is_decimal(self):
        from services.payment_service import PaymentService

        with patch(
            f"{MODULE}.ExchangeRateService.resolve_exchange_rate_for_transaction",
            return_value={"rate": "3.75"},
        ) as resolve:
            assert PaymentService._resolve_transaction_rate("USD", Decimal("3.7"), 1) == Decimal("3.75")
        assert resolve.call_args.kwargs["user_rate"] == Decimal("3.7")

    def test_explicit_branch_missing_or_cross_tenant_is_refused(self):
        from services.payment_service import PaymentService

        user = SimpleNamespace(id=9, tenant_id=1, is_authenticated=True, branch_id=None)
        with (
            patch(f"{MODULE}.db.session.get", return_value=None),
            patch(f"{MODULE}.current_user", user),
        ):
            with pytest.raises(ValueError, match="الفرع المحدد غير موجود"):
                PaymentService._resolve_branch_id(88, user=user)

        branch = SimpleNamespace(id=88, tenant_id=99)
        with (
            patch(f"{MODULE}.db.session.get", return_value=branch),
            patch(f"{MODULE}.current_user", user),
            patch("utils.logger.log_security") as security,
        ):
            with pytest.raises(ValueError, match="لا ينتمي لهذه الشركة"):
                PaymentService._resolve_branch_id(88, user=user)
        assert security.call_args.kwargs["event"] == "cross_tenant_attempt"

    def test_explicit_branch_outside_actor_scope_is_refused(self):
        from services.payment_service import PaymentService

        user = SimpleNamespace(id=9, tenant_id=1, is_authenticated=True, branch_id=None)
        branch = SimpleNamespace(id=88, tenant_id=1)
        with (
            patch(f"{MODULE}.db.session.get", return_value=branch),
            patch("utils.branching.user_can_access_branch", return_value=False),
            patch("utils.logger.log_security") as security,
        ):
            with pytest.raises(ValueError, match="صلاحية الوصول"):
                PaymentService._resolve_branch_id(88, user=user)
        assert security.call_args.kwargs["event"] == "branch_access_denied"

    def test_branch_fallbacks(self):
        from services.payment_service import PaymentService

        user = SimpleNamespace(id=9, tenant_id=1, is_authenticated=True, branch_id=6)
        with patch(f"{MODULE}.current_user", None):
            assert PaymentService._resolve_branch_id(user=user) == 6

        sale = SimpleNamespace(tenant_id=1, branch_id=7)
        with patch(f"{MODULE}.current_user", None):
            assert PaymentService._resolve_branch_id(sale=sale) == 7

        with (
            patch(f"{MODULE}.current_user", None),
            patch(f"{MODULE}.branch_scope_id_for", return_value=8),
        ):
            assert PaymentService._resolve_branch_id() == 8

        with (
            patch(f"{MODULE}.current_user", SimpleNamespace(is_authenticated=True, branch_id=11)),
            patch(f"{MODULE}.branch_scope_id_for", return_value=None),
        ):
            assert PaymentService._resolve_branch_id() == 11

        with (
            patch(f"{MODULE}.current_user", None),
            patch(f"{MODULE}.branch_scope_id_for", return_value=None),
            patch(f"{MODULE}.get_active_tenant_id", side_effect=RuntimeError("no context"), create=True),
        ):
            assert PaymentService._resolve_branch_id() is None

    def test_liquidity_destination_branch(self):
        from services.payment_service import PaymentService

        assert PaymentService._liquidity_destination_branch("card", 4, 1) == 4
        assert PaymentService._liquidity_destination_branch("unknown", None, 1) is None
        assert PaymentService._liquidity_destination_branch("cash", None, None) is None
        with patch("services.gl_service.GLService.resolve_liquidity_branch", return_value=12) as resolve:
            assert PaymentService._liquidity_destination_branch("bank_transfer", None, 1) == 12
            resolve.assert_called_once_with("bank", None, 1)
        with patch("services.gl_service.GLService.resolve_liquidity_branch", side_effect=RuntimeError("no chart")):
            assert PaymentService._liquidity_destination_branch("cash", None, 1) is None


class TestSupplierFx:
    def _fx(self, payment, purchase, *, convert=None, settled_total=None):
        from services.payment_service import PaymentService

        if settled_total is None:
            settled_total = Decimal(str(purchase.amount_aed or 0))
        with (
            patch(
                f"{MODULE}.convert_and_quantize_aed",
                side_effect=convert or (lambda amount, cur, rate, **kw: Decimal(str(amount)) * Decimal(str(rate))),
            ),
            patch(f"{MODULE}.GLService") as gl,
            patch(f"{MODULE}.post_or_fail") as post,
            patch("services.fx_revaluation_service.revalue_purchase_at_settlement") as unwind,
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
        ):
            gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
            purchase.amount_aed = settled_total
            PaymentService._post_supplier_fx_gain_loss(payment, purchase, 1)
        return post, unwind

    def test_no_purchase_unconfirmed_or_zero_amount_short_circuits(self):
        from services.payment_service import PaymentService

        with patch(f"{MODULE}.post_or_fail") as post:
            PaymentService._post_supplier_fx_gain_loss(_payment(), None, 1)
            PaymentService._post_supplier_fx_gain_loss(_payment(payment_confirmed=False), _purchase(), 1)
            PaymentService._post_supplier_fx_gain_loss(_payment(amount=0), _purchase(), 1)
        post.assert_not_called()

    def test_same_currency_same_rate_short_circuits(self):
        purchase = _purchase(exchange_rate=Decimal("3.6"), currency="USD")
        payment = _payment(currency="USD", exchange_rate=Decimal("3.6"))
        post, unwind = self._fx(payment, purchase)
        post.assert_not_called()
        unwind.assert_not_called()

    def test_same_currency_different_rate_posts_loss_and_unwinds_at_settlement(self):
        purchase = _purchase(exchange_rate=Decimal("3.5"), currency="USD", amount_aed=Decimal("350"))
        payment = _payment(currency="USD", exchange_rate=Decimal("3.6"), amount=Decimal("100"))
        purchase.get_paid_amount.return_value = Decimal("100")
        post, unwind = self._fx(payment, purchase, settled_total=Decimal("100"))
        assert post.call_count == 1
        lines = post.call_args.args[0]
        assert lines[0]["concept_code"] == "FX_LOSS" and lines[1]["concept_code"] == "AP"
        assert post.call_args.kwargs["idempotency_key"] == "realized-fx"
        unwind.assert_called_once_with(purchase.id, tenant_id=1)

    def test_same_currency_gain_does_not_unwind_on_partial_settlement(self):
        purchase = _purchase(exchange_rate=Decimal("3.6"), currency="USD", amount_aed=Decimal("1000"))
        payment = _payment(currency="USD", exchange_rate=Decimal("3.5"), amount=Decimal("100"))
        purchase.get_paid_amount.return_value = Decimal("50")
        post, unwind = self._fx(payment, purchase)
        lines = post.call_args.args[0]
        assert lines[0]["concept_code"] == "AP" and lines[1]["concept_code"] == "FX_GAIN"
        unwind.assert_not_called()

    def test_cross_currency_partial_settlement_is_not_realised(self):
        purchase = _purchase(currency="EUR", exchange_rate=Decimal("1"), amount_aed=Decimal("1000"))
        payment = _payment(currency="USD", exchange_rate=Decimal("3.6"), amount=Decimal("100"))
        purchase.get_paid_amount.return_value = Decimal("0")
        post, unwind = self._fx(payment, purchase)
        post.assert_not_called()

    def test_cross_currency_final_settlement_posts_difference(self):
        purchase = _purchase(currency="EUR", exchange_rate=Decimal("1"), amount_aed=Decimal("350"))
        payment = _payment(currency="USD", exchange_rate=Decimal("3.6"), amount=Decimal("100"))
        purchase.get_paid_amount.return_value = Decimal("350")
        post, unwind = self._fx(payment, purchase)
        assert post.call_count == 1
        unwind.assert_called_once()

    def test_cheque_settlement_hook(self):
        from services.payment_service import PaymentService

        PaymentService.settle_cheque_payment_fx(None)
        PaymentService.settle_cheque_payment_fx(_payment(purchase_id=None))
        with patch(f"{MODULE}.db.session.get", return_value=None):
            PaymentService.settle_cheque_payment_fx(_payment(purchase_id=8), tenant_id=1)
        with (
            patch(f"{MODULE}.db.session.get", return_value=_purchase()),
            patch.object(PaymentService, "_post_supplier_fx_gain_loss") as post,
        ):
            PaymentService.settle_cheque_payment_fx(_payment(purchase_id=8), tenant_id=2)
        post.assert_called_once()


class TestCreatePaymentAndRefunds:
    def test_cheque_payment_requires_instrument(self):
        from services.payment_service import PaymentService

        with pytest.raises(ValueError, match="رقم الشيك مطلوب"):
            PaymentService.create_payment({"supplier_id": 1, "amount": Decimal("10"), "payment_method": "cheque"})

    def test_missing_supplier_is_refused(self):
        from services.payment_service import PaymentService

        with patch(f"{MODULE}.db.session.get", return_value=None):
            with pytest.raises(ValueError, match="المورد غير موجود"):
                PaymentService.create_payment({"supplier_id": 1, "amount": Decimal("10")})

    def test_supplier_payment_posts_with_idempotency_key(self):
        from services.payment_service import PaymentService

        supplier = _supplier()
        with (
            patch(f"{MODULE}.db.session.get", return_value=supplier),
            patch.object(PaymentService, "_resolve_branch_id", return_value=2),
            patch(f"{MODULE}.generate_number", return_value="PAY-100"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch(f"{MODULE}.GLService") as gl,
            patch(f"{MODULE}.post_or_fail") as post,
            patch(f"{MODULE}.db.session.add"),
            patch.object(PaymentService, "_post_supplier_fx_gain_loss"),
        ):
            gl.get_payment_credit_account.return_value = "1110"
            gl.get_payment_credit_concept.return_value = "CASH"
            gl.get_account_code_for_concept.return_value = "2110"
            result = PaymentService.create_payment(
                {"supplier_id": 3, "amount": Decimal("100"), "currency": "AED", "payment_method": "cash"}
            )
        assert result is not None
        assert post.call_args.kwargs["idempotency_key"] == f"payment-{result.id}"
        supplier.apply_payment.assert_called_once()

    def test_cheque_payment_creates_instrument_and_updates_supplier(self):
        from services.payment_service import PaymentService

        supplier = _supplier()
        with (
            patch(f"{MODULE}.db.session.get", return_value=supplier),
            patch.object(PaymentService, "_resolve_branch_id", return_value=2),
            patch(f"{MODULE}.generate_number", return_value="PAY-CQ"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch(f"{MODULE}.GLService") as gl,
            patch(f"{MODULE}.post_or_fail"),
            patch("models.Cheque", return_value=SimpleNamespace(id=33)),
            patch(f"{MODULE}.db.session.add"),
            patch.object(PaymentService, "_post_supplier_fx_gain_loss"),
        ):
            gl.get_payment_credit_account.return_value = "2130"
            gl.get_payment_credit_concept.return_value = "DEFERRED_CHEQUE"
            gl.get_account_code_for_concept.return_value = "2110"
            payment = PaymentService.create_payment(
                {
                    "supplier_id": 3,
                    "amount": Decimal("100"),
                    "currency": "AED",
                    "payment_method": "cheque",
                    "cheque_number": "CH-P",
                }
            )
        assert payment.payment_confirmed is False
        assert payment.cheque_id == 33
        supplier.apply_payment.assert_called_once()

    def test_supplier_refund_cheque_guard_and_success(self):
        from services.payment_service import PaymentService

        with pytest.raises(ValueError, match="رقم الشيك مطلوب"):
            PaymentService.create_supplier_refund(3, Decimal("10"), "AED", "cheque")

        supplier = _supplier()
        with (
            patch(f"{MODULE}.db.session.get", return_value=supplier),
            patch(f"{MODULE}.generate_number", return_value="PAY-R"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch("services.gl_service.GLService") as gl,
            patch(f"{MODULE}.post_or_fail") as post,
            patch(f"{MODULE}.db.session.add"),
        ):
            gl.get_payment_debit_account.return_value = "1110"
            gl.get_payment_debit_concept.return_value = "CASH"
            gl.get_account_code_for_concept.return_value = "2110"
            result = PaymentService.create_supplier_refund(3, Decimal("10"), "AED", "cash")
        assert result.payment_type == "refund" and result.direction == "incoming"
        assert post.call_args.kwargs["idempotency_key"] == f"supplier-refund-{result.id}"
        supplier.apply_payment.assert_called_once_with(-Decimal("10"))

    def test_customer_payment_scope_and_early_return(self):
        from services.payment_service import PaymentService

        with patch(f"{MODULE}.db.session.get", return_value=None):
            with pytest.raises(ValueError, match="العميل غير موجود"):
                PaymentService.create_customer_payment(4, Decimal("10"))

        customer = _customer()
        with (
            patch(f"{MODULE}.db.session.get", side_effect=[customer, SimpleNamespace(branch_id=3)]),
            patch("models.Payment", return_value=MagicMock(id=10, branch_id=3)),
            patch(f"{MODULE}.assert_caller_tenant") as guard,
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch(f"{MODULE}.generate_number", return_value="PAY-C"),
            patch(f"{MODULE}.db.session.add"),
            patch(f"{MODULE}.post_or_fail") as post,
            patch(f"{MODULE}.GLService"),
        ):
            result = PaymentService.create_customer_payment(4, Decimal("10"), tenant_id=1, user_id=9)
        guard.assert_called_once_with(1)
        assert result.branch_id == 3
        assert post.call_args.kwargs["idempotency_key"] == f"customer-payment-{result.id}"

    def test_customer_refund_scope_guard_and_cheque_path(self):
        from services.payment_service import PaymentService

        with pytest.raises(ValueError, match="رقم الشيك مطلوب"):
            PaymentService.create_customer_refund(4, Decimal("10"), "AED", Decimal("1"), Decimal("10"), "cheque")

        customer = _customer(balance=Decimal("100"))
        with (
            patch(f"{MODULE}.db.session.get", return_value=customer),
            patch(f"{MODULE}.assert_caller_tenant") as guard,
            patch(f"{MODULE}.generate_number", return_value="PAY-R"),
            # The service re-reads the customer under a row lock; a unit test
            # has no real row to lock, so the lock is a no-op here. The real
            # lock is exercised by the integration suite.
            patch("utils.db_safety.lock_row_for_update"),
            patch(f"{MODULE}.db.session.add"),
            patch("services.cheque_service.ChequeService.create_cheque", return_value=SimpleNamespace(id=17)) as cheque,
            patch("services.cheque_service.process_cheque_issue") as issue,
            patch(f"{MODULE}.post_or_fail") as post,
        ):
            result = PaymentService.create_customer_refund(
                4, Decimal("10"), "AED", Decimal("1"), Decimal("10"), "cheque", cheque_number="CH-1"
            )
        guard.assert_called_once_with(1)
        cheque.assert_called_once()
        issue.assert_called_once()
        post.assert_not_called()
        assert result.payment_confirmed is False
        customer.adjust_balance.assert_called_once_with(-Decimal("10"))

    def test_customer_refund_non_cheque_posts_gl(self):
        from services.payment_service import PaymentService

        customer = _customer(balance=Decimal("100"))
        with (
            patch(f"{MODULE}.db.session.get", return_value=customer),
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.generate_number", return_value="PAY-R"),
            # The service re-reads the customer under a row lock; a unit test
            # has no real row to lock, so the lock is a no-op here.
            patch("utils.db_safety.lock_row_for_update"),
            patch(f"{MODULE}.db.session.add"),
            patch("services.gl_service.GLService") as gl,
            patch(f"{MODULE}.post_or_fail") as post,
        ):
            gl.get_payment_credit_account.return_value = "1110"
            gl.get_payment_credit_concept.return_value = "CASH"
            gl.get_customer_credit_account.return_value = "1130"
            gl.get_customer_credit_concept.return_value = "AR"
            result = PaymentService.create_customer_refund(4, Decimal("10"), "AED", Decimal("1"), Decimal("10"), "cash")
        assert result.payment_type == "refund"
        assert post.call_args.kwargs["idempotency_key"] == f"customer-refund-{result.id}"


class TestReceiptPaths:
    def test_cheque_receipt_guards(self):
        from services.payment_service import PaymentService

        with pytest.raises(ValueError, match="رقم الشيك مطلوب"):
            PaymentService.create_receipt({"customer_id": 4, "amount": Decimal("10"), "payment_method": "cheque"})
        with pytest.raises(ValueError, match="تاريخ استحقاق الشيك مطلوب"):
            PaymentService.create_receipt(
                {"customer_id": 4, "amount": Decimal("10"), "payment_method": "cheque", "cheque_number": "C"}
            )
        with pytest.raises(ValueError, match="تاريخ الشيك غير صالح"):
            PaymentService.create_receipt(
                {
                    "customer_id": 4,
                    "amount": Decimal("10"),
                    "payment_method": "cheque",
                    "cheque_number": "C",
                    "cheque_date": "not-a-date",
                }
            )
        with patch(f"{MODULE}.db.session.get", return_value=None):
            with pytest.raises(ValueError, match="Customer not found"):
                PaymentService.create_receipt({"customer_id": 4, "amount": Decimal("10")})

    def test_card_last4_is_appended_to_notes(self):
        from services.payment_service import PaymentService

        customer = _customer()
        with (
            patch(f"{MODULE}.db.session.get", return_value=customer),
            patch.object(PaymentService, "_resolve_branch_id", return_value=None),
            patch(f"{MODULE}.generate_number", return_value="REC-1"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch(f"{MODULE}.GLService") as gl,
            patch(f"{MODULE}.post_or_fail"),
            patch(f"{MODULE}.db.session.add"),
        ):
            gl.get_payment_debit_account.return_value = "1110"
            gl.get_payment_debit_concept.return_value = "CARD"
            gl.get_customer_credit_account.return_value = "1130"
            gl.get_customer_credit_concept.return_value = "AR"
            receipt = PaymentService.create_receipt(
                {
                    "customer_id": 4,
                    "amount": Decimal("10"),
                    "currency": "AED",
                    "payment_method": "card",
                    "card_last4": "4242",
                    "receipt_date": "garbage-date",
                }
            )
        assert "4242" in receipt.notes
        assert isinstance(receipt.receipt_date, datetime)

    def test_card_suffix_is_not_duplicated(self):
        from services.payment_service import PaymentService

        customer = _customer()
        notes = "آخر 4 أرقام من البطاقة"
        with (
            patch(f"{MODULE}.db.session.get", return_value=customer),
            patch.object(PaymentService, "_resolve_branch_id", return_value=None),
            patch(f"{MODULE}.generate_number", return_value="REC-CARD"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch(f"{MODULE}.GLService") as gl,
            patch(f"{MODULE}.post_or_fail"),
            patch(f"{MODULE}.db.session.add"),
        ):
            gl.get_payment_debit_account.return_value = "1110"
            gl.get_payment_debit_concept.return_value = "CARD"
            gl.get_customer_credit_account.return_value = "1130"
            gl.get_customer_credit_concept.return_value = "AR"
            receipt = PaymentService.create_receipt(
                {
                    "customer_id": 4,
                    "amount": Decimal("10"),
                    "currency": "AED",
                    "payment_method": "card",
                    "card_last4": "4242",
                    "notes": notes,
                }
            )
        assert receipt.notes == notes

    def test_allocation_with_broken_sale_rate_rejected(self):
        # Broken invoice rate must NOT silently fall back to receipt rate / parity.
        from services.payment_service import PaymentService

        customer = _customer()
        sale = SimpleNamespace(
            id=14,
            customer_id=4,
            tenant_id=1,
            branch_id=2,
            currency="AED",
            exchange_rate=Decimal("0"),
            balance_due=Decimal("20"),
            paid_amount_aed=Decimal("0"),
            paid_amount=Decimal("0"),
            recalculate_payment_status=MagicMock(),
        )
        with (
            patch(f"{MODULE}.db.session.get", side_effect=lambda model, ident: customer if ident == 4 else sale),
            patch.object(PaymentService, "_resolve_branch_id", return_value=2),
            patch(f"{MODULE}.generate_number", return_value="REC-6"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch(f"{MODULE}.GLService") as gl,
            patch(f"{MODULE}.post_or_fail"),
            patch(f"{MODULE}.db.session.add"),
        ):
            gl.get_payment_debit_account.return_value = "1110"
            gl.get_payment_debit_concept.return_value = "CASH"
            gl.get_customer_credit_account.return_value = "1130"
            gl.get_customer_credit_concept.return_value = "AR"
            with pytest.raises(ValueError):
                PaymentService.create_receipt(
                    {
                        "customer_id": 4,
                        "amount": Decimal("10"),
                        "currency": "AED",
                        "payment_method": "cash",
                        "allocate_to_sales": {14: Decimal("10")},
                    }
                )

    def test_cheque_receipt_uses_cheque_service(self):
        from services.payment_service import PaymentService

        customer = _customer()
        with (
            patch(f"{MODULE}.db.session.get", return_value=customer),
            patch.object(PaymentService, "_resolve_branch_id", return_value=None),
            patch(f"{MODULE}.generate_number", return_value="REC-2"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch(f"{MODULE}.process_cheque_receive", return_value=MagicMock(id=9)) as receive,
            patch("models.Cheque", return_value=SimpleNamespace(id=9)),
            patch(f"{MODULE}.db.session.add"),
        ):
            receipt = PaymentService.create_receipt(
                {
                    "customer_id": 4,
                    "amount": Decimal("10"),
                    "currency": "AED",
                    "payment_method": "cheque",
                    "cheque_number": "CH-2",
                    "cheque_date": "2026-09-30",
                }
            )
        receive.assert_called_once()
        assert receipt.cheque_id == 9

    def test_cheque_receipt_without_gl_entry_is_refused(self):
        from services.payment_service import PaymentService

        customer = _customer()
        with (
            patch(f"{MODULE}.db.session.get", return_value=customer),
            patch.object(PaymentService, "_resolve_branch_id", return_value=None),
            patch(f"{MODULE}.generate_number", return_value="REC-3"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch(f"{MODULE}.process_cheque_receive", return_value=None),
            patch(f"{MODULE}.db.session.add"),
        ):
            with pytest.raises(Exception):
                PaymentService.create_receipt(
                    {
                        "customer_id": 4,
                        "amount": Decimal("10"),
                        "payment_method": "cheque",
                        "cheque_number": "CH-3",
                        "cheque_date": "2026-09-30",
                    }
                )

    def test_receipt_fx_auto_posting_and_allocation(self):
        from services.payment_service import PaymentService

        customer = _customer()
        sale = SimpleNamespace(
            id=12,
            customer_id=4,
            tenant_id=1,
            branch_id=2,
            currency="USD",
            exchange_rate=Decimal("3.5"),
            balance_due=Decimal("360"),
            paid_amount_aed=Decimal("0"),
            paid_amount=Decimal("0"),
            recalculate_payment_status=MagicMock(),
        )
        with (
            patch(f"{MODULE}.db.session.get", side_effect=lambda model, ident: customer if ident == 4 else sale),
            patch.object(PaymentService, "_resolve_branch_id", return_value=2),
            patch(f"{MODULE}.generate_number", return_value="REC-4"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("3.6")),
            patch(f"{MODULE}.GLService") as gl,
            patch(f"{MODULE}.post_or_fail") as post,
            patch(f"{MODULE}.db.session.add"),
        ):
            gl.get_payment_debit_account.return_value = "1110"
            gl.get_payment_debit_concept.return_value = "CASH"
            gl.get_customer_credit_account.return_value = "1130"
            gl.get_customer_credit_concept.return_value = "AR"
            gl.get_account_code_for_concept.return_value = "FX"
            receipt = PaymentService.create_receipt(
                {
                    "customer_id": 4,
                    "amount": Decimal("100"),
                    "currency": "USD",
                    "payment_method": "cash",
                    "allocate_to_sales": {12: Decimal("100")},
                }
            )
        assert post.call_count >= 2
        assert any(call.kwargs.get("idempotency_key") == "realized-fx" for call in post.call_args_list)
        sale.recalculate_payment_status.assert_called_once()
        assert receipt.amount_aed == Decimal("360.000")

    def test_receipt_allocation_skips_foreign_customer_and_invalid_rate(self):
        from services.payment_service import PaymentService

        customer = _customer()
        sale = SimpleNamespace(
            id=13,
            customer_id=999,
            tenant_id=1,
            branch_id=2,
            currency="USD",
            exchange_rate=Decimal("0"),
            balance_due=Decimal("10"),
            paid_amount_aed=Decimal("0"),
            paid_amount=Decimal("0"),
            recalculate_payment_status=MagicMock(),
        )
        with (
            patch(f"{MODULE}.db.session.get", side_effect=lambda model, ident: customer if ident == 4 else sale),
            patch.object(PaymentService, "_resolve_branch_id", return_value=2),
            patch(f"{MODULE}.generate_number", return_value="REC-5"),
            patch.object(PaymentService, "_resolve_transaction_rate", return_value=Decimal("1")),
            patch(f"{MODULE}.GLService") as gl,
            patch(f"{MODULE}.post_or_fail"),
            patch(f"{MODULE}.db.session.add"),
        ):
            gl.get_payment_debit_account.return_value = "1110"
            gl.get_payment_debit_concept.return_value = "CASH"
            gl.get_customer_credit_account.return_value = "1130"
            gl.get_customer_credit_concept.return_value = "AR"
            PaymentService.create_receipt(
                {
                    "customer_id": 4,
                    "amount": Decimal("10"),
                    "currency": "AED",
                    "payment_method": "cash",
                    "allocate_to_sales": {13: Decimal("10")},
                }
            )
        sale.recalculate_payment_status.assert_not_called()


class TestBalanceAndLookupHelpers:
    def test_get_customer_balance_and_unpaid_sales(self):
        from services.payment_service import PaymentService

        customer = _customer()
        sale = SimpleNamespace(
            id=1,
            sale_number="S-1",
            sale_date=datetime(2026, 9, 30, tzinfo=UTC),
            total_amount=Decimal("10"),
            balance_due=Decimal("4"),
            currency=None,
        )
        with (
            patch.object(PaymentService, "get_unpaid_sales", return_value=[sale]),
            patch("services.payment_service.get_system_default_currency", return_value="AED"),
        ):
            result = PaymentService.get_customer_balance_and_unpaid_sales(customer)
        assert result["balance_aed"] == 10.0
        assert result["unpaid_sales"][0]["sale_date"] == "2026-09-30"
        assert result["unpaid_sales"][0]["currency"] == "AED"

    def test_allocate_oldest_sales_and_delete_helpers(self):
        from services.payment_service import PaymentService

        receipt = _payment(receipt_number="REC-1")
        customer = _customer()
        sale = SimpleNamespace(
            id=2,
            tenant_id=1,
            branch_id=2,
            exchange_rate=Decimal("2"),
            balance_due=Decimal("20"),
            recalculate_payment_status=MagicMock(),
        )
        with (
            patch.object(PaymentService, "get_unpaid_sales", return_value=[sale]),
            patch(f"{MODULE}.db.session.add"),
            patch(f"{MODULE}.generate_number", return_value="PAY-A"),
            patch(f"{MODULE}.current_user", None),
        ):
            PaymentService.allocate_receipt_to_oldest_sales(receipt, customer)
        customer.apply_receipt.assert_called_once()
        sale.recalculate_payment_status.assert_called_once()

        receipt_with_cheque = SimpleNamespace(cheque=MagicMock(), id=1)
        with patch(f"{MODULE}.db.session.delete") as delete:
            PaymentService.delete_receipt(receipt_with_cheque)
            assert delete.call_count == 2
            PaymentService.delete_payment(receipt_with_cheque)
            assert delete.call_count == 4

    def test_scoped_lookups(self):
        from services.payment_service import PaymentService

        with patch("models.Branch.query") as q:
            assert PaymentService.get_print_branch(None, 1) is None
            PaymentService.get_print_branch(3, 1)
            q.filter_by.assert_called_once_with(id=3, tenant_id=1)

        with patch("models.ArchivedRecord.query") as q:
            q.filter_by.return_value = q
            q.first.return_value = MagicMock()
            PaymentService.find_archived_record("sale", 1, tenant_id=1)
            assert q.filter.call_count == 1
            PaymentService.list_archived_records("sale", tenant_id=1)
            assert q.filter.call_count == 2

        with patch("models.Sale.query") as q:
            PaymentService.get_sale_for_receipt(SimpleNamespace(source_id=None))
            q.filter_by.assert_not_called()
            PaymentService.get_sale_for_receipt(SimpleNamespace(source_id=5, tenant_id=1))
            q.filter_by.assert_called_once_with(id=5, tenant_id=1)

        with patch("models.Supplier.query") as q:
            assert PaymentService.get_supplier_by_id(None, 1) is None
            PaymentService.get_supplier_by_id(5, 1)
            q.filter_by.assert_called_once_with(id=5, tenant_id=1)

        with patch(f"{MODULE}.db.session.query") as query:
            q = query.return_value
            q.filter.return_value = q
            q.scalar.return_value = Decimal("12")
            assert PaymentService.get_confirmed_purchase_paid_total(9, 1) == Decimal("12")
