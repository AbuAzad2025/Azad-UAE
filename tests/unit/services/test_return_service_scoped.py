"""Wave 5E / T-F08 — return recalculation uses tenant-scoped returns.

The defect was ``db.session.expire(sale, ["returns"])`` in ``create_return``:
expiring a relationship mid-workflow discards pending in-memory state, then the
``Sale.returns`` backref reloads with no tenant-scoped loader option. The fix
runs an explicit ``tenant_query(ProductReturn)`` filtered by sale/tenant/status
and hands that snapshot to the canonical ``recalculate_payment_status()``.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest


def _user(tenant_id=1):
    u = MagicMock()
    u.is_authenticated = True
    u.id = 10
    u.tenant_id = tenant_id
    u.is_seller = MagicMock(return_value=False)
    return u


def _sale(**kwargs):
    s = MagicMock()
    s.id = kwargs.get("id", 100)
    s.tenant_id = kwargs.get("tenant_id", 1)
    s.branch_id = kwargs.get("branch_id", 2)
    s.warehouse_id = kwargs.get("warehouse_id", 3)
    s.status = kwargs.get("status", "confirmed")
    s.customer_id = kwargs.get("customer_id", 5)
    s.customer = kwargs.get("customer", MagicMock())
    s.currency = "AED"
    s.exchange_rate = Decimal("1")
    s.sale_number = "S-001"
    s.subtotal = kwargs.get("subtotal", Decimal("100"))
    s.discount_amount = Decimal("0")
    s.shipping_cost = Decimal("0")
    s.tax_rate = Decimal("5")
    s.seller_id = 10
    return s


def _sale_line(**kwargs):
    sl = MagicMock()
    sl.id = kwargs.get("id", 200)
    sl.sale_id = kwargs.get("sale_id", 100)
    sl.tenant_id = kwargs.get("tenant_id", 1)
    sl.product_id = 50
    sl.quantity = kwargs.get("quantity", Decimal("1"))
    sl.line_total = Decimal("100")
    sl.cost_price = Decimal("40")
    return sl


def _patch_common(mocker, sale, line, product):
    session = mocker.patch("services.return_service.db.session")
    session.get.side_effect = lambda model, pk: {sale.id: sale, line.id: line}.get(pk)
    session.query.return_value.join.return_value.filter.return_value.filter.return_value.filter.return_value.scalar.return_value = Decimal(
        "0"
    )
    mocker.patch("services.return_service.generate_number", return_value="R-001")
    mocker.patch("services.return_service.get_active_tenant_id", return_value=1)
    mocker.patch("services.return_service.is_platform_owner", return_value=False)
    mocker.patch("services.return_service.branch_scope_id_for", return_value=None)
    mocker.patch("services.return_service.should_post_vat_gl", return_value=True)
    mocker.patch("services.return_service.StockService.create_movement")
    mocker.patch("services.return_service.GLService.get_account_code_for_concept", return_value="4100")
    mocker.patch("services.return_service.GLService.get_customer_credit_account", return_value="1130")
    mocker.patch("services.return_service.GLService.get_customer_credit_concept", return_value="AR")
    mocker.patch("services.return_service.GLService.ensure_core_accounts")
    mocker.patch("services.return_service.post_or_fail")
    line.product = product
    return session


class TestScopedReturnsQuery:
    def test_filters_sale_tenant_and_approved_statuses(self, mocker):
        from models import ProductReturn
        from services.return_service import ReturnService

        q = MagicMock()
        q.filter.return_value.all.return_value = []
        tenant_query = mocker.patch("services.return_service.tenant_query", return_value=q)
        sale = _sale(id=321, tenant_id=7)

        assert ReturnService._scoped_returns_for_sale(sale, 7) == []

        tenant_query.assert_called_once_with(ProductReturn)
        criteria = q.filter.call_args[0]
        assert len(criteria) == 3
        rendered = [str(criterion) for criterion in criteria]
        assert any("sale_id" in text for text in rendered)
        assert any("tenant_id" in text for text in rendered)
        assert any("status" in text and "IN" in text.upper() for text in rendered)

    def test_only_approved_and_completed_states_are_counted(self):
        from services.return_service import ReturnService

        assert ReturnService.APPROVED_RETURN_STATUSES == ("approved", "completed")


class TestScopedRecalculation:
    def test_create_return_never_expires_and_feeds_scoped_returns(self, app, mocker):
        from services.return_service import ReturnService

        sale = _sale()
        line = _sale_line()
        product = MagicMock()
        product.id = 50
        product.has_serial_number = False
        session = _patch_common(mocker, sale, line, product)

        scoped = [MagicMock(status="approved", amount_aed=Decimal("30"))]
        mocker.patch("services.return_service.ReturnService._scoped_returns_for_sale", return_value=scoped)
        seen = {}

        def recalc():
            seen["returns"] = list(sale.returns)

        sale.recalculate_payment_status = recalc

        with app.app_context():
            ReturnService.create_return(
                sale.id,
                [{"sale_line_id": line.id, "quantity": 1, "condition": "good"}],
                user=_user(),
            )

        assert seen["returns"] == scoped
        session.expire.assert_not_called()

    def test_recalculation_delegates_and_restores_previous_returns(self, mocker):
        from services.return_service import ReturnService

        sale = _sale()
        original = [MagicMock(status="rejected")]
        sale.returns = original
        scoped = [MagicMock(status="approved", amount_aed=Decimal("30"))]
        mocker.patch("services.return_service.ReturnService._scoped_returns_for_sale", return_value=scoped)
        seen = {}
        recalc = MagicMock(side_effect=lambda: seen.setdefault("returns", list(sale.returns)))
        sale.recalculate_payment_status = recalc

        ReturnService._recalculate_payment_status_from_scoped_returns(sale, 1)

        recalc.assert_called_once_with()
        assert seen["returns"] == scoped
        assert sale.returns is original

    def test_recalculation_propagates_recalculate_failure(self, mocker):
        from services.return_service import ReturnService

        sale = _sale()
        sale.returns = []
        mocker.patch("services.return_service.ReturnService._scoped_returns_for_sale", return_value=[])
        sale.recalculate_payment_status = MagicMock(side_effect=RuntimeError("recalc failed"))

        with pytest.raises(RuntimeError, match="recalc failed"):
            ReturnService._recalculate_payment_status_from_scoped_returns(sale, 1)
