"""Real branch tests for ``services/maintenance_gl_service.py``.

The GL boundary (``post_or_fail``, account resolution and the financial log)
is stubbed; everything the service itself decides — the guards, the legs, the
currency/rate rail, the document flags and the deposit/cash-difference mirrors
— is exercised for real on in-memory documents.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from services.gl_posting import GlPostingError
from services.gl_service import GLService
from services.maintenance_gl_service import MaintenanceGLService

_CODES = {
    "MAINTENANCE_AR": "1134",
    "MAINTENANCE_REVENUE": "4119",
    "MAINTENANCE_COGS": "5119",
    "MAINTENANCE_DEPOSIT": "2171",
    "MAINTENANCE_AP": "2110",
    "MAINTENANCE_CASH_DIFFERENCE": "6560",
    "VAT_OUTPUT": "2141",
    "VAT_INPUT": "2142",
    "INVENTORY_ASSET": "1130",
}


@pytest.fixture
def gl(mocker):
    entry = SimpleNamespace(id=901)
    post = mocker.patch("services.maintenance_gl_service.post_or_fail", return_value=entry)
    mocker.patch("services.maintenance_gl_service.log_financial")
    mocker.patch.object(
        GLService,
        "get_account_code_for_concept",
        side_effect=lambda concept, **_kw: _CODES.get(concept, "9000"),
    )
    mocker.patch.object(GLService, "resolve_liquidity_branch", return_value=7)
    mocker.patch.object(GLService, "get_default_liquidity_account", return_value="1110-B7")
    mocker.patch("services.maintenance_gl_service.db.session.flush")
    return SimpleNamespace(post=post, entry=entry)


def _order(**overrides):
    values = {
        "tenant_id": 11,
        "branch_id": 2,
        "id": 3,
        "order_number": "MN-CB",
        "order_date": None,
        "warehouse_id": None,
        "currency": "AED",
        "base_currency": "AED",
        "exchange_rate": Decimal("1"),
        "deposit_amount": Decimal("0"),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _invoice(**overrides):
    values = {
        "tenant_id": 11,
        "id": 30,
        "order": _order(),
        "order_id": 3,
        "invoice_number": "MINV-CB",
        "total_amount": Decimal("105"),
        "tax_amount": Decimal("5"),
        "invoice_date": None,
        "currency": "AED",
        "exchange_rate": Decimal("1"),
        "gl_posted": False,
        "gl_posted_at": None,
        "gl_entry_id": None,
        "posted": False,
        "posted_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _receipt(**overrides):
    values = {
        "tenant_id": 11,
        "id": 31,
        "order": _order(),
        "amount": Decimal("100"),
        "payment_mode": "cash",
        "receipt_number": "PT-CB",
        "receipt_date": None,
        "gl_posted": False,
        "gl_posted_at": None,
        "gl_entry_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _purchase_order(**overrides):
    values = {
        "tenant_id": 11,
        "branch_id": 2,
        "id": 32,
        "taxable_amount": Decimal("100"),
        "tax_amount": Decimal("5"),
        "total_amount": Decimal("105"),
        "po_number": "MPO-CB",
        "order_date": None,
        "warehouse_id": None,
        "currency": "AED",
        "exchange_rate": Decimal("1"),
        "supplier_name": "Coverage Supplier",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _ret(**overrides):
    values = {
        "tenant_id": 11,
        "id": 33,
        "order": _order(),
        "total_value": Decimal("105"),
        "total_value_tax": Decimal("5"),
        "total_value_cost": Decimal("40"),
        "posted": False,
        "return_number": "MR-CB",
        "return_date": None,
        "gl_posted": False,
        "gl_posted_at": None,
        "gl_entry_id": None,
        "posted_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestHelpers:
    def test_base_amount_conversion_and_none(self):
        assert MaintenanceGLService._base_amount(Decimal("100"), "USD", Decimal("2"), "AED") == Decimal("200.000")
        assert MaintenanceGLService._base_amount(None, "AED", Decimal("1"), "AED") == Decimal("0")

    def test_require_account_success_and_unmapped(self, gl, mocker):
        assert MaintenanceGLService._require_account("MAINTENANCE_AR", 11, 2) == "1134"
        mocker.patch.object(GLService, "get_account_code_for_concept", return_value=None)
        with pytest.raises(GlPostingError):
            MaintenanceGLService._require_account("MAINTENANCE_AR", 11, 2)

    @pytest.mark.parametrize(
        "mode,concept",
        [("cash", "CASH"), ("card", "BANK"), ("bank", "BANK"), ("bank_transfer", "BANK"), ("e_wallet", "BANK")],
    )
    def test_liquidity_modes(self, gl, mode, concept):
        assert MaintenanceGLService._liquidity_account(mode, 11, 2) == ("1110-B7", concept, 7)

    def test_liquidity_none_mode_defaults_to_cash(self, gl):
        assert MaintenanceGLService._liquidity_account(None, 11, None) == ("1110-B7", "CASH", 7)

    def test_liquidity_whitespace_only_mode_is_refused(self, gl):
        with pytest.raises(GlPostingError):
            MaintenanceGLService._liquidity_account("  ", 11, None)

    def test_liquidity_cheque_and_unsupported_are_refused(self, gl):
        with pytest.raises(GlPostingError):
            MaintenanceGLService._liquidity_account("cheque", 11, 2)
        with pytest.raises(GlPostingError):
            MaintenanceGLService._liquidity_account("gold_bar", 11, 2)


class TestInvoicePosting:
    def test_none_and_zero_guards(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_invoice(None, 1)
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_invoice(_invoice(total_amount=Decimal("0"), tax_amount=Decimal("0")), 1)
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_invoice(_invoice(total_amount=Decimal("5"), tax_amount=Decimal("10")), 1)

    def test_tax_leg_and_flags(self, gl):
        invoice = _invoice()
        assert MaintenanceGLService.post_invoice(invoice, 5) is gl.entry
        lines = gl.post.call_args.kwargs["lines"]
        assert [line["concept_code"] for line in lines] == ["MAINTENANCE_AR", "MAINTENANCE_REVENUE", "VAT_OUTPUT"]
        assert lines[1]["credit"] == Decimal("100") and lines[2]["credit"] == Decimal("5")
        assert invoice.gl_posted and invoice.posted and invoice.gl_entry_id == 901

    def test_no_tax_and_no_order(self, gl):
        invoice = _invoice(tax_amount=Decimal("0"), order=None)
        assert MaintenanceGLService.post_invoice(invoice, 5) is gl.entry
        lines = gl.post.call_args.kwargs["lines"]
        assert len(lines) == 2
        assert gl.post.call_args.kwargs["branch_id"] is None
        assert gl.post.call_args.kwargs["currency"] == "AED"


class TestReceiptPosting:
    def test_none_and_zero_guards(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_receipt(None, 1)
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_receipt(_receipt(amount=Decimal("0")), 1)

    @pytest.mark.parametrize("mode,concept", [("cash", "CASH"), ("card", "BANK"), ("bank_transfer", "BANK")])
    def test_modes_post_the_mirror(self, gl, mode, concept):
        receipt = _receipt(payment_mode=mode, amount=Decimal("70"))
        assert MaintenanceGLService.post_receipt(receipt, 5) is gl.entry
        lines = gl.post.call_args.kwargs["lines"]
        assert lines[0]["concept_code"] == concept and lines[0]["debit"] == Decimal("70")
        assert lines[1]["concept_code"] == "MAINTENANCE_AR" and lines[1]["credit"] == Decimal("70")
        assert receipt.gl_posted and receipt.gl_entry_id == 901

    def test_without_order_uses_base_currency(self, gl):
        receipt = _receipt(order=None)
        assert MaintenanceGLService.post_receipt(receipt, 5) is gl.entry
        assert gl.post.call_args.kwargs["currency"] == "ILS"
        assert gl.post.call_args.kwargs["exchange_rate"] == Decimal("1")

    def test_foreign_currency_order_is_propagated(self, gl):
        receipt = _receipt(order=_order(currency="USD", exchange_rate=Decimal("3.7")))
        MaintenanceGLService.post_receipt(receipt, 5)
        assert gl.post.call_args.kwargs["currency"] == "USD"
        assert gl.post.call_args.kwargs["exchange_rate"] == Decimal("3.7")


class TestDepositPosting:
    def test_none_and_zero_guards(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_deposit(None, 1)
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_deposit(_receipt(amount=Decimal("0")), 1)

    def test_deposit_credits_the_liability(self, gl):
        receipt = _receipt(payment_mode="bank_transfer", amount=Decimal("50"))
        assert MaintenanceGLService.post_deposit(receipt, 5) is gl.entry
        lines = gl.post.call_args.kwargs["lines"]
        assert lines[0]["concept_code"] == "BANK" and lines[0]["debit"] == Decimal("50")
        assert lines[1]["concept_code"] == "MAINTENANCE_DEPOSIT" and lines[1]["credit"] == Decimal("50")
        assert receipt.gl_posted and receipt.gl_entry_id == 901

    def test_deposit_without_order(self, gl):
        receipt = _receipt(order=None, payment_mode="cash")
        MaintenanceGLService.post_deposit(receipt, 5)
        assert gl.post.call_args.kwargs["branch_id"] == 7
        assert gl.post.call_args.kwargs["currency"] == "ILS"


class TestDepositCancellation:
    def test_none_and_zero_guards(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_deposit_cancellation(None, 1)
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_deposit_cancellation(_receipt(amount=Decimal("0")), 1)

    def test_mirrors_the_deposit_legs(self, gl):
        receipt = _receipt(payment_mode="cash", amount=Decimal("50"))
        assert MaintenanceGLService.post_deposit_cancellation(receipt, 5) is gl.entry
        lines = gl.post.call_args.kwargs["lines"]
        assert lines[0]["concept_code"] == "MAINTENANCE_DEPOSIT" and lines[0]["debit"] == Decimal("50")
        assert lines[1]["concept_code"] == "CASH" and lines[1]["credit"] == Decimal("50")

    def test_without_order_uses_base_currency(self, gl):
        receipt = _receipt(order=None, payment_mode="cash", amount=Decimal("20"))
        MaintenanceGLService.post_deposit_cancellation(receipt, 5)
        assert gl.post.call_args.kwargs["currency"] == "ILS"
        assert gl.post.call_args.kwargs["exchange_rate"] == Decimal("1")


class TestCashDifference:
    def test_none_order_and_zero_difference(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_cash_difference(None, Decimal("1"), 1)
        assert MaintenanceGLService.post_cash_difference(_order(), Decimal("0"), 1) is None
        gl.post.assert_not_called()

    def test_overpayment_credits_the_difference_account(self, gl):
        order = _order()
        assert MaintenanceGLService.post_cash_difference(order, Decimal("0.250"), 5) is gl.entry
        lines = gl.post.call_args.kwargs["lines"]
        assert lines[0]["concept_code"] == "CASH" and lines[0]["debit"] == Decimal("0.250")
        assert lines[1]["concept_code"] == "MAINTENANCE_CASH_DIFFERENCE" and lines[1]["credit"] == Decimal("0.250")
        assert gl.post.call_args.kwargs["exchange_rate"] == Decimal("1")

    def test_shortfall_debits_the_difference_account(self, gl):
        MaintenanceGLService.post_cash_difference(_order(), Decimal("-0.300"), 5)
        lines = gl.post.call_args.kwargs["lines"]
        assert lines[0]["concept_code"] == "MAINTENANCE_CASH_DIFFERENCE" and lines[0]["debit"] == Decimal("0.300")
        assert lines[1]["concept_code"] == "CASH" and lines[1]["credit"] == Decimal("0.300")

    def test_base_currency_fallback(self, gl):
        order = _order(base_currency=None)
        MaintenanceGLService.post_cash_difference(order, Decimal("1"), 5)
        assert gl.post.call_args.kwargs["currency"] == "ILS"


class TestPurchaseReceipt:
    def test_none_zero_and_inconsistent_totals(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_purchase_receipt(None, 1)
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_purchase_receipt(
                _purchase_order(taxable_amount=Decimal("0"), tax_amount=Decimal("0"), total_amount=Decimal("0")), 1
            )
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_purchase_receipt(
                _purchase_order(taxable_amount=Decimal("100"), tax_amount=Decimal("5"), total_amount=Decimal("999")), 1
            )

    def test_tax_is_not_capitalised(self, gl):
        assert MaintenanceGLService.post_purchase_receipt(_purchase_order(), 5) is gl.entry
        lines = gl.post.call_args.kwargs["lines"]
        assert [line["concept_code"] for line in lines] == ["INVENTORY_ASSET", "MAINTENANCE_AP", "VAT_INPUT"]
        assert lines[0]["debit"] == Decimal("100") and lines[1]["credit"] == Decimal("105")
        assert lines[2]["debit"] == Decimal("5")

    def test_zero_tax_and_missing_supplier_name(self, gl):
        MaintenanceGLService.post_purchase_receipt(
            _purchase_order(tax_amount=Decimal("0"), total_amount=Decimal("100"), supplier_name=None), 5
        )
        assert len(gl.post.call_args.kwargs["lines"]) == 2


class TestDepositApplicationAndPartsCost:
    def test_deposit_application_none_and_zero(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_deposit_application(None, 1)
        assert MaintenanceGLService.post_deposit_application(_order(), 5) is None
        gl.post.assert_not_called()

    def test_deposit_application_reclassifies_the_liability(self, gl):
        order = _order()
        order.deposit_amount = Decimal("25")
        assert MaintenanceGLService.post_deposit_application(order, 5) is gl.entry
        lines = gl.post.call_args.kwargs["lines"]
        assert lines[0]["concept_code"] == "MAINTENANCE_DEPOSIT" and lines[0]["debit"] == Decimal("25")
        assert lines[1]["concept_code"] == "MAINTENANCE_AR" and lines[1]["credit"] == Decimal("25")

    def test_parts_cost_none_and_zero(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_parts_cost(None, Decimal("10"), 1)
        assert MaintenanceGLService.post_parts_cost(_order(), Decimal("0"), 5) is None
        gl.post.assert_not_called()

    def test_parts_cost_posts_in_base_currency_at_rate_one(self, gl):
        order = _order(currency="USD", exchange_rate=Decimal("3.7"))
        assert MaintenanceGLService.post_parts_cost(order, Decimal("40"), 5) is gl.entry
        kwargs = gl.post.call_args.kwargs
        assert kwargs["currency"] == "AED" and kwargs["exchange_rate"] == Decimal("1")
        lines = kwargs["lines"]
        assert lines[0]["concept_code"] == "MAINTENANCE_COGS" and lines[0]["debit"] == Decimal("40")
        assert lines[1]["concept_code"] == "INVENTORY_ASSET" and lines[1]["credit"] == Decimal("40")

    def test_parts_cost_base_currency_fallback(self, gl):
        MaintenanceGLService.post_parts_cost(_order(base_currency=None), Decimal("10"), 5)
        assert gl.post.call_args.kwargs["currency"] == "ILS"


class TestRefundAndReturn:
    def test_refund_none_and_zero(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_refund(None, 1)
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_refund(_receipt(amount=Decimal("0")), 1)

    def test_refund_mirrors_the_receipt(self, gl):
        receipt = _receipt(payment_mode="card", amount=Decimal("30"))
        assert MaintenanceGLService.post_refund(receipt, 5) is gl.entry
        lines = gl.post.call_args.kwargs["lines"]
        assert lines[0]["concept_code"] == "MAINTENANCE_AR" and lines[0]["debit"] == Decimal("30")
        assert lines[1]["concept_code"] == "BANK" and lines[1]["credit"] == Decimal("30")
        assert receipt.gl_posted and receipt.gl_entry_id == 901

    def test_refund_without_order(self, gl):
        MaintenanceGLService.post_refund(_receipt(order=None, amount=Decimal("10")), 5)
        assert gl.post.call_args.kwargs["currency"] == "ILS"
        assert gl.post.call_args.kwargs["exchange_rate"] == Decimal("1")

    def test_return_none_already_posted_and_zero(self, gl):
        with pytest.raises(ValueError):
            MaintenanceGLService.post_return(None, 1)
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_return(_ret(posted=True), 1)
        with pytest.raises(GlPostingError):
            MaintenanceGLService.post_return(
                _ret(total_value=Decimal("0"), total_value_tax=Decimal("0"), total_value_cost=Decimal("0")), 1
            )

    def test_return_with_tax_and_parts_cost(self, gl):
        ret = _ret()
        assert MaintenanceGLService.post_return(ret, 5) is gl.entry
        assert gl.post.call_count == 2
        revenue_kwargs, cost_kwargs = [call.kwargs for call in gl.post.call_args_list]
        assert [line["concept_code"] for line in revenue_kwargs["lines"]] == [
            "MAINTENANCE_REVENUE",
            "MAINTENANCE_AR",
            "VAT_OUTPUT",
        ]
        assert revenue_kwargs["lines"][2]["debit"] == Decimal("5")
        assert [line["concept_code"] for line in cost_kwargs["lines"]] == ["INVENTORY_ASSET", "MAINTENANCE_COGS"]
        assert cost_kwargs["exchange_rate"] == Decimal("1")
        assert ret.gl_posted and ret.posted and ret.gl_posted_at is not None

    def test_return_without_tax_or_cost(self, gl):
        MaintenanceGLService.post_return(_ret(total_value_tax=Decimal("0"), total_value_cost=Decimal("0")), 5)
        assert gl.post.call_count == 1
        assert len(gl.post.call_args.kwargs["lines"]) == 2

    def test_return_without_order_uses_base_currency(self, gl):
        MaintenanceGLService.post_return(_ret(order=None), 5)
        revenue_kwargs, cost_kwargs = [call.kwargs for call in gl.post.call_args_list]
        assert revenue_kwargs["currency"] == "ILS"
        assert cost_kwargs["currency"] == "ILS"
