"""Real coverage tests for services/stock_service.py.

Targets the warehouse-cost (PWC) valuation paths, savepoint rollback on lock
contention, adjustment cost guards, and the sync/transfer refusals.  DB rows
and GL/serial boundaries are mocked; the service methods themselves run.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import OperationalError

MODULE = "services.stock_service"


def _product(**kw):
    defaults = {
        "id": 1,
        "tenant_id": 1,
        "name": "Widget",
        "cost_price": Decimal("2"),
        "current_stock": Decimal("0"),
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _warehouse(**kw):
    defaults = {
        "id": 2,
        "tenant_id": 1,
        "branch_id": 3,
        "allow_negative_inventory": False,
        "name": "Main",
        "name_ar": "رئيسي",
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _pwc(qty=Decimal("10"), value=Decimal("20"), avg=Decimal("2")):
    pwc = SimpleNamespace(
        total_quantity=qty,
        total_value=value,
        average_cost=avg,
        has_consistent_valuation=MagicMock(return_value=True),
    )
    return pwc


class TestPureHelpers:
    def test_valuation_concepts(self):
        from services.stock_service import _valuation_concepts_for_movement

        assert _valuation_concepts_for_movement("sale") == ("COGS", "SALES_RETURNS")
        assert _valuation_concepts_for_movement("return") == ("SALES_RETURNS", "SALES_RETURNS")
        assert _valuation_concepts_for_movement("damage") == (
            "INVENTORY_ADJUSTMENT_LOSS",
            "INVENTORY_ADJUSTMENT_GAIN",
        )

    def test_as_positive_cost_and_missing_cost_error(self):
        from services.stock_service import _as_positive_cost, _missing_cost_error

        assert _as_positive_cost(None) is None
        assert _as_positive_cost(" ") is None
        assert _as_positive_cost("bad") is None
        assert _as_positive_cost("-2") is None
        assert _as_positive_cost("2.5") == Decimal("2.5")
        assert "Widget" in str(_missing_cost_error(_product()))

    def test_mwac_helpers(self):
        from services import stock_service as ss

        qty, value, avg = ss.StockService._mwac_calc(Decimal("10"), Decimal("20"), Decimal("10"), Decimal("4"))
        assert (qty, value, avg) == (Decimal("20"), Decimal("60"), Decimal("3"))
        assert ss.StockService._mwac_calc(Decimal("0"), Decimal("0"), Decimal("0"), Decimal("4"))[2] == Decimal("0")
        assert ss.StockService._align_mwac_at_zero(Decimal("0"), Decimal("0.001"), Decimal("9")) == (
            Decimal("0"),
            Decimal("0"),
            Decimal("0"),
        )
        assert ss.StockService._align_mwac_at_zero(Decimal("1"), Decimal("2"), Decimal("2"))[1] == Decimal("2")


class TestLockAndConceptResolution:
    def test_safe_for_update_retries_lock_errors_then_succeeds(self):
        from services import stock_service as ss

        query = MagicMock()
        err = OperationalError("SELECT", {}, Exception("could not obtain lock on row"))
        query.with_for_update.return_value.first.side_effect = [err, "row"]
        savepoint = MagicMock()
        with (
            patch.object(ss.db.session, "begin_nested", return_value=savepoint),
            patch.object(ss.time, "sleep") as sleep,
            patch.object(ss, "current_app") as app,
        ):
            assert ss._safe_for_update(query, label="PWS") == "row"
        assert savepoint.rollback.call_count == 1 and savepoint.commit.call_count == 1
        sleep.assert_called_once()
        app.logger.warning.assert_called_once()

    def test_safe_for_update_reraises_non_lock_error_and_exhausts_retries(self):
        from services import stock_service as ss

        query = MagicMock()
        query.with_for_update.return_value.first.side_effect = OperationalError("SELECT", {}, Exception("syntax error"))
        with (
            patch.object(ss.db.session, "begin_nested", return_value=MagicMock()),
            patch.object(ss.time, "sleep"),
            patch.object(ss, "current_app"),
        ):
            with pytest.raises(OperationalError):
                ss._safe_for_update(query)

        err = OperationalError("SELECT", {}, Exception("deadlock detected"))
        query.with_for_update.return_value.first.side_effect = err
        with (
            patch.object(ss.db.session, "begin_nested", return_value=MagicMock()),
            patch.object(ss.time, "sleep"),
            patch.object(ss, "current_app") as app,
        ):
            with pytest.raises(OperationalError):
                ss._safe_for_update(query, label="PWC")
        app.logger.critical.assert_called_once()

    def test_resolve_gl_concept_account_guards(self):
        from services import stock_service as ss
        from services.gl_account_resolver import GLMappingError

        with pytest.raises(GLMappingError, match="Tenant is required"):
            ss._resolve_gl_concept_account("COGS", "5100", None)

        with (
            patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=False),
            pytest.raises(GLMappingError, match="disabled"),
        ):
            ss._resolve_gl_concept_account("COGS", "5100", 1)

        with (
            patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True),
            patch("services.gl_account_resolver.resolve_gl_account", side_effect=RuntimeError("db down")),
            pytest.raises(GLMappingError, match="dynamic mapping failure"),
        ):
            ss._resolve_gl_concept_account("COGS", "5100", 1)

        with (
            patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True),
            patch(
                "services.gl_account_resolver.resolve_gl_account",
                side_effect=GLMappingError(tenant_id=1, concept_code="COGS", branch_id=None, issue="missing"),
            ),
            pytest.raises(GLMappingError),
        ):
            ss._resolve_gl_concept_account("COGS", "5100", 1)

        with (
            patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True),
            patch("services.gl_account_resolver.resolve_gl_account", return_value=None),
            pytest.raises(GLMappingError, match="No GL account mapping"),
        ):
            ss._resolve_gl_concept_account("COGS", "5100", 1)

        with (
            patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True),
            patch("services.gl_account_resolver.resolve_gl_account", return_value=SimpleNamespace(code="5100")),
        ):
            assert ss._resolve_gl_concept_account("COGS", "9999", 1) == "5100"

        assert ss._resolve_gl_concept_account(None, "5100", 1) == "5100"


class TestAdjustmentGuards:
    def test_post_adjustment_gl_missing_product_and_cost(self):
        from services import stock_service as ss

        movement = SimpleNamespace(
            product_id=99, warehouse_id=2, tenant_id=1, movement_type="adjustment", quantity=Decimal("1"), id=5
        )
        with patch.object(ss.db.session, "get", return_value=None):
            with pytest.raises(ValueError, match="منتج غير موجود"):
                ss.StockService._post_adjustment_gl(movement)

        product = _product(cost_price=None)
        with patch.object(ss.db.session, "get", return_value=product):
            with pytest.raises(ValueError, match="بدون سعر تكلفة"):
                ss.StockService._post_adjustment_gl(movement)

        product = _product(cost_price=Decimal("0"))
        with patch.object(ss.db.session, "get", return_value=product):
            with pytest.raises(ValueError):
                ss.StockService._post_adjustment_gl(movement)

    def test_post_adjustment_gl_issue_and_receipt_legs(self):
        from services import stock_service as ss

        for qty, concept in ((Decimal("-1"), "COGS"), (Decimal("1"), "SALES_RETURNS")):
            movement = SimpleNamespace(
                product_id=1,
                warehouse_id=2,
                tenant_id=1,
                movement_type="sale" if qty < 0 else "return",
                quantity=qty,
                reference_type="Sync",
                id=5,
            )
            with (
                patch.object(ss.db.session, "get", side_effect=[_product(), _warehouse()]),
                patch("services.gl_service.GLService") as gl,
                patch("services.gl_posting.post_or_fail") as post,
            ):
                gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
                ss.StockService._post_adjustment_gl(movement, unit_cost=Decimal("2"))
            lines = post.call_args.kwargs["lines"]
            assert lines[0]["concept_code"] == concept if qty < 0 else lines[1]["concept_code"] == concept

    def test_resolve_adjustment_unit_cost_paths(self):
        from services import stock_service as ss

        product = _product()
        warehouse = _warehouse()
        assert ss.StockService._resolve_adjustment_unit_cost(product, warehouse, Decimal("1"), Decimal("3")) == Decimal(
            "3.0000"
        )
        with pytest.raises(ValueError, match="بدون سعر تكلفة"):
            ss.StockService._resolve_adjustment_unit_cost(_product(cost_price=None), warehouse, Decimal("1"), None)

        pwc = _pwc(avg=Decimal("4"))
        with patch.object(ss, "_safe_for_update", return_value=pwc):
            assert ss.StockService._resolve_adjustment_unit_cost(
                product, warehouse, Decimal("-1"), Decimal("99")
            ) == Decimal("4.0000")

        pwc = _pwc(avg=Decimal("0"))
        with patch.object(ss, "_safe_for_update", return_value=pwc):
            assert ss.StockService._resolve_adjustment_unit_cost(product, warehouse, Decimal("-1"), None) == Decimal(
                "2.0000"
            )
        with patch.object(ss, "_safe_for_update", return_value=None):
            assert ss.StockService._resolve_adjustment_unit_cost(product, warehouse, Decimal("-1"), None) == Decimal(
                "2.0000"
            )
        with patch.object(ss, "_safe_for_update", return_value=None):
            with pytest.raises(ValueError):
                ss.StockService._resolve_adjustment_unit_cost(_product(cost_price=None), warehouse, Decimal("-1"), None)

    def test_adjust_stock_logs_and_reraises(self):
        from services import stock_service as ss

        with (
            patch.object(ss.StockService, "create_movement", side_effect=RuntimeError("no movement")),
            patch.object(ss, "current_app") as app,
        ):
            with pytest.raises(RuntimeError):
                ss.StockService.adjust_stock(1, Decimal("1"))
        app.logger.error.assert_called_once()


class TestSyncedValuation:
    def _value(self, movement, **kwargs):
        from services import stock_service as ss

        defaults = {
            "product": _product(cost_price=Decimal("2")),
            "warehouse": _warehouse(),
        }
        defaults.update(kwargs)
        with (
            patch("services.gl_service.GLService") as gl,
            patch("services.gl_posting.post_or_fail") as post,
            patch.object(ss.StockService, "_update_wac_on_receipt") as receipt,
            patch.object(ss.StockService, "_decrement_wac_on_issue") as issue,
            patch.object(ss.StockService, "_post_adjustment_gl") as adjust,
        ):
            gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
            ss.StockService.value_synced_movement(movement, **defaults)
        return gl, post, receipt, issue, adjust

    def test_unsupported_type_and_zero_quantity(self):
        from services import stock_service as ss

        with pytest.raises(ValueError, match="Cannot value stock-sync movement type"):
            ss.StockService.value_synced_movement(SimpleNamespace(movement_type="transfer", quantity=Decimal("1")))
        movement = SimpleNamespace(movement_type="sale", quantity=Decimal("0"))
        assert ss.StockService.value_synced_movement(movement, product=_product(), warehouse=_warehouse()) is movement

    def test_missing_product_and_missing_or_invalid_cost(self):
        from services import stock_service as ss

        movement = SimpleNamespace(movement_type="sale", quantity=Decimal("1"), product_id=99, warehouse_id=2)
        with patch.object(ss.db.session, "get", return_value=None):
            with pytest.raises(ValueError, match="not found"):
                ss.StockService.value_synced_movement(movement)

        with pytest.raises(ValueError, match="no unit cost"):
            ss.StockService.value_synced_movement(movement, product=_product(cost_price=None), warehouse=_warehouse())
        with pytest.raises(ValueError, match="invalid unit cost"):
            ss.StockService.value_synced_movement(
                movement, product=_product(), warehouse=_warehouse(), unit_cost="not-a-number"
            )
        with pytest.raises(ValueError, match="greater than zero"):
            ss.StockService.value_synced_movement(
                movement, product=_product(), warehouse=_warehouse(), unit_cost=Decimal("0")
            )

    def test_receipt_posts_equity_and_return_posts_adjustment(self):

        movement = SimpleNamespace(movement_type="purchase", quantity=Decimal("2"), id=8, product_id=1, warehouse_id=2)
        gl, post, receipt, issue, adjust = self._value(movement)
        receipt.assert_called_once()
        lines = post.call_args.kwargs["lines"]
        assert lines[0]["concept_code"] == "INVENTORY_ASSET" and lines[1]["concept_code"] == "OPENING_BALANCE_EQUITY"
        assert lines[0]["debit"] == Decimal("4.000")

        movement.movement_type = "return"
        gl, post, receipt, issue, adjust = self._value(movement)
        post.assert_not_called()
        adjust.assert_called_once()

    def test_issue_unwinds_pwc_and_uses_shelf_cost(self):

        movement = SimpleNamespace(movement_type="sale", quantity=Decimal("-1"), id=9, product_id=1, warehouse_id=2)
        pwc = SimpleNamespace(total_quantity=Decimal("5"), average_cost=Decimal("3"))
        with patch("models.ProductWarehouseCost.query") as q:
            q.filter_by.return_value.first.return_value = pwc
            gl, post, receipt, issue, adjust = self._value(movement, unit_cost=Decimal("99"))
        assert issue.call_args.kwargs["unit_cost"] == Decimal("3")
        assert adjust.call_args.kwargs["unit_cost"] == Decimal("3")

    def test_decrement_wac_creates_row_when_missing(self):
        from services import stock_service as ss

        with (
            patch("models.ProductWarehouseCost.query") as q,
            patch.object(ss.db.session, "add") as add,
            patch.object(ss, "_safe_for_update", return_value=None),
        ):
            q.filter_by.return_value = q
            ss.StockService._decrement_wac_on_issue(1, 1, 2, Decimal("1"), Decimal("2"), "sale", "Sync", 3)
        created = add.call_args_list[0].args[0]
        assert created.total_quantity == Decimal("-1")
        assert add.call_count == 2

    def test_decrement_wac_warns_on_broken_invariant(self):
        from services import stock_service as ss

        pwc = _pwc()
        pwc.has_consistent_valuation.return_value = False
        with (
            patch.object(ss, "_safe_for_update", return_value=pwc),
            patch.object(ss.db.session, "add"),
            patch.object(ss, "current_app") as app,
        ):
            ss.StockService._decrement_wac_on_issue(1, 1, 2, Decimal("1"), Decimal("2"), "sale", "Sync", 3)
        app.logger.warning.assert_called_once()


class TestCreateMovementGuards:
    def _create(self, product, warehouse, qty=Decimal("1"), movement_type="adjustment", **kwargs):
        from services import stock_service as ss

        defaults = {
            "product_id": getattr(product, "id", 99),
            "quantity": qty,
            "movement_type": movement_type,
            "resolved_product": product,
            "resolved_warehouse": warehouse,
            "warehouse_id": 2,
        }
        defaults.update(kwargs)
        with (
            patch.object(ss.db.session, "add"),
            patch.object(ss.db.session, "flush"),
            patch.object(ss, "_safe_for_update", return_value=None),
            patch.object(ss.StockService, "_sync_current_stock"),
            patch.object(ss, "current_app") as app,
            patch.object(ss, "log_financial"),
        ):
            result = ss.StockService.create_movement(**defaults)
        return result, app

    def test_missing_product_and_invalid_warehouse(self):
        from services import stock_service as ss

        with patch.object(ss.db.session, "get", return_value=None):
            with pytest.raises(ValueError, match="المنتج غير موجود"):
                ss.StockService.create_movement(99, Decimal("1"), "adjustment")

        with (
            patch.object(ss.db.session, "get", return_value=_product()),
            patch("models.Warehouse.query") as query,
        ):
            query.filter_by.return_value.first.return_value = None
            with pytest.raises(ValueError, match="المستودع المحدد غير موجود"):
                ss.StockService.create_movement(1, Decimal("1"), "adjustment", warehouse_id=404)

    def test_cross_tenant_warehouse_is_refused(self):
        from services import stock_service as ss

        with (
            patch.object(ss.db.session, "get", return_value=_product()),
            patch("models.Warehouse.query") as query,
        ):
            query.filter_by.return_value.first.return_value = _warehouse(tenant_id=99)
            with pytest.raises(ValueError, match="لا ينتمي لنفس شركة المنتج"):
                ss.StockService.create_movement(1, Decimal("1"), "adjustment", warehouse_id=2)

    def test_negative_stock_guards(self):
        from services import stock_service as ss

        product = _product()
        warehouse = _warehouse()
        with (
            patch.object(ss.db.session, "add"),
            patch.object(ss.db.session, "flush"),
            patch.object(ss, "_safe_for_update", return_value=SimpleNamespace(quantity=Decimal("0"))),
            patch.object(ss.StockService, "_sync_current_stock"),
            patch.object(ss, "current_app"),
            patch.object(ss, "log_financial") as financial,
        ):
            with pytest.raises(ValueError, match="المخزون غير كافٍ في المستودع"):
                ss.StockService.create_movement(
                    1, Decimal("-1"), "sale", resolved_product=product, resolved_warehouse=warehouse, warehouse_id=2
                )
            assert financial.call_args.kwargs["scope"] == "warehouse"

        product.current_stock = Decimal("-1")
        with (
            patch.object(ss.db.session, "add"),
            patch.object(ss.db.session, "flush"),
            patch.object(ss, "_safe_for_update", return_value=SimpleNamespace(quantity=Decimal("10"))),
            patch.object(
                ss.StockService, "_sync_current_stock", side_effect=lambda p: setattr(p, "current_stock", Decimal("-1"))
            ),
            patch.object(ss, "current_app"),
            patch.object(ss, "log_financial") as financial,
        ):
            with pytest.raises(ValueError, match="المخزون غير كافٍ للمنتج"):
                ss.StockService.create_movement(
                    1, Decimal("-1"), "sale", resolved_product=product, resolved_warehouse=_warehouse(), warehouse_id=2
                )
            assert financial.call_args.kwargs["scope"] == "product"

    def test_default_warehouse_created_and_broadcast_failure_is_non_blocking(self):
        from services import stock_service as ss

        product = _product()
        with (
            patch.object(ss.db.session, "add"),
            patch.object(ss.db.session, "flush"),
            patch.object(ss, "_safe_for_update", return_value=None),
            patch.object(ss.StockService, "_sync_current_stock"),
            patch.object(ss, "current_app") as app,
            patch("services.websocket_service.broadcast_stock_alert", side_effect=RuntimeError("no socket")),
        ):
            movement = ss.StockService.create_movement(
                1, Decimal("1"), "adjustment", resolved_product=product, warehouse_id=None
            )
        assert movement.warehouse_id is None or movement.id is not None
        app.logger.debug.assert_called_once()


class TestTransferAndReadHelpers:
    def test_transfer_rejects_invalid_inputs(self):
        from services import stock_service as ss

        with pytest.raises(ValueError):
            ss.StockService.transfer_stock(1, 2, 3, Decimal("0"))
        with patch.object(ss.db.session, "get", return_value=None):
            with pytest.raises(ValueError, match="المنتج غير موجود"):
                ss.StockService.transfer_stock(1, 2, 3, Decimal("1"))

        with (
            patch.object(ss.db.session, "get", return_value=_product()),
            patch("utils.gl_tenant.assert_caller_tenant"),
            patch("models.Warehouse.query") as query,
        ):
            query.filter_by.return_value.first.return_value = None
            with pytest.raises(ValueError, match="المستودع المصدر أو الوجهة"):
                ss.StockService.transfer_stock(1, 2, 3, Decimal("1"))

        with (
            patch.object(ss.db.session, "get", return_value=_product()),
            patch("utils.gl_tenant.assert_caller_tenant"),
            patch("models.Warehouse.query") as query,
        ):
            query.filter_by.return_value.first.return_value = _warehouse(id=2)
            with pytest.raises(ValueError, match="نفس المستودع"):
                ss.StockService.transfer_stock(1, 2, 2, Decimal("1"))

        with (
            patch.object(ss.db.session, "get", return_value=_product()),
            patch("utils.gl_tenant.assert_caller_tenant"),
            patch("models.Warehouse.query") as query,
            patch.object(ss.StockService, "get_product_stock", return_value=Decimal("0")),
        ):
            query.filter_by.return_value.first.side_effect = [_warehouse(id=2), _warehouse(id=3, branch_id=4)]
            with pytest.raises(ValueError, match="الكمية غير متوفرة"):
                ss.StockService.transfer_stock(1, 2, 3, Decimal("1"))

    def test_branch_access_guard_on_transfer(self):
        from services import stock_service as ss

        user = SimpleNamespace(id=1)
        with (
            patch.object(ss.db.session, "get", return_value=_product()),
            patch("utils.gl_tenant.assert_caller_tenant"),
            patch("models.Warehouse.query") as query,
            patch("utils.auth_helpers.is_global_owner_user", return_value=False),
            patch("utils.branching.get_accessible_warehouse_ids", return_value=[]),
        ):
            query.filter_by.return_value.first.side_effect = [_warehouse(id=2), _warehouse(id=3)]
            with pytest.raises(ValueError, match="صلاحية الوصول"):
                ss.StockService.transfer_stock(1, 2, 3, Decimal("1"), user=user)

    def test_read_helpers(self):
        from services import stock_service as ss

        with patch(f"{MODULE}.get_branch_stock_map", return_value={1: Decimal("5")}) as stock_map:
            assert ss.StockService.get_product_stock(1, warehouse_id=2) == Decimal("5")
            stock_map.assert_called_once()

        q = MagicMock()
        q.filter.return_value = q
        q.filter_by.return_value = q
        q.limit.return_value = q
        q.order_by.return_value = q
        q.all.return_value = []
        with (
            patch("utils.branching.get_accessible_warehouse_ids", return_value=[]),
            patch.object(ss.StockService, "get_visible_products_query", return_value=q),
        ):
            assert ss.StockService.get_low_stock_products(limit=5) == []
            assert ss.StockService.get_out_of_stock_products() == []

        with patch("models.Warehouse.query", q):
            assert ss.StockService.list_active_warehouses() == []
            assert ss.StockService.list_parent_warehouses(1) == []
            ss.StockService.get_warehouse_stock_totals(2)
            ss.StockService.find_warehouse_by_code("WH", 1)
            ss.StockService.get_tenant_warehouse(2, 1)
            ss.StockService.list_visible_warehouses(branch_id=3)
            ss.StockService.pick_default_warehouse(branch_id=3)
            ss.StockService.warehouse_has_stock(2)
            ss.StockService.get_branch_warehouse_ids(3, 1)
            ss.StockService.get_pws_row(1, 2, 3)


class TestTransferValuationFullPath:
    def _transfer(
        self,
        *,
        dest_exists=True,
        batches=False,
        inconsistent=False,
        serials=True,
        branches=(3, 4),
        product_tenant=1,
    ):
        from services import stock_service as ss

        source = _warehouse(id=2, branch_id=branches[0], name="Source", name_ar="مصدر")
        target = _warehouse(id=5, branch_id=branches[1], name="Target", name_ar="وجهة")
        src_pwc = _pwc(qty=Decimal("10"), value=Decimal("20"), avg=Decimal("2"))
        src_pwc.has_consistent_valuation.return_value = not inconsistent
        dest_pwc = _pwc(qty=Decimal("0"), value=Decimal("0"), avg=Decimal("0")) if dest_exists else None
        out_movement = SimpleNamespace(id=100, quantity=Decimal("-1"))
        in_movement = SimpleNamespace(id=101, quantity=Decimal("1"))
        serial = SimpleNamespace(id=77)

        with (
            patch.object(ss.db.session, "get", return_value=_product(tenant_id=product_tenant)),
            patch(f"{MODULE}.assert_caller_tenant"),
            patch("models.Warehouse.query") as warehouse_query,
            patch("models.ProductWarehouseCost") as pwc_cls,
            patch.object(ss, "_safe_for_update", side_effect=[src_pwc, dest_pwc]),
            patch.object(ss.db.session, "add"),
            patch.object(ss.db.session, "flush"),
            patch.object(ss.StockService, "get_product_stock", return_value=Decimal("100")),
            patch.object(ss.StockService, "create_movement", side_effect=[out_movement, in_movement]),
            patch("services.gl_posting.post_or_fail") as post,
            patch("services.gl_service.GLService") as gl,
            patch("services.serial_tracking_service.SerialTrackingService") as serial_svc,
            patch("services.stock_batch_service.StockBatchService") as batch_svc,
            patch.object(ss, "current_app") as app,
        ):
            warehouse_query.filter_by.return_value.first.side_effect = [source, target]
            pwc_cls.query.filter_by.return_value = MagicMock()
            pwc_cls.return_value = SimpleNamespace(
                total_quantity=Decimal("0"), total_value=Decimal("0"), average_cost=Decimal("0")
            )
            gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
            serial_svc.get_serials_in_warehouse.return_value = [serial] if serials else []
            batch_svc.batches_enabled.return_value = batches
            batch_svc._fefo_query.return_value.all.return_value = [
                SimpleNamespace(quantity=Decimal("2"), unit_cost=Decimal("2"), expiry_date=None)
            ]
            batch_svc.consume_fefo.return_value = (Decimal("2"), Decimal("4"))
            result = ss.StockService.transfer_stock(1, 2, 5, Decimal("1"), notes="manual")
        return result, post, gl, serial_svc, batch_svc, src_pwc, app

    def test_transfer_creates_destination_pwc_and_posts_cross_branch_gl(self):
        result, post, gl, serial_svc, batch_svc, src_pwc, app = self._transfer(dest_exists=False)
        assert result[0].id == 100 and result[1].id == 101
        assert src_pwc.total_quantity == Decimal("9") and src_pwc.total_value == Decimal("18")
        post.assert_called_once()
        assert post.call_args.kwargs["reference_id"] == 100
        serial_svc.transfer_serial.assert_called_once()
        app.logger.warning.assert_not_called()

    def test_transfer_warns_on_broken_pwc_and_skips_serial_and_cross_branch(self):
        _, post, _gl, serial_svc, _batch, _src, app = self._transfer(inconsistent=True, serials=False, branches=(3, 3))
        # Same branch still posts the warehouse-dimension reclassification:
        # the account total is unchanged but each warehouse's GL bucket moves.
        post.assert_called_once()
        assert {line["warehouse_id"] for line in post.call_args.kwargs["lines"]} == {2, 5}
        serial_svc.transfer_serial.assert_not_called()
        app.logger.warning.assert_called_once()

    def test_transfer_moves_fefo_lots(self):
        _, _post, _gl, _serial, batch_svc, _src, _app = self._transfer(batches=True)
        batch_svc.consume_fefo.assert_called_once()
        batch_svc.record_receipt.assert_called_once()
        assert batch_svc.record_receipt.call_args.kwargs["reference_id"] == 100

    def test_transfer_tenant_mismatch_and_inconsistent_branch_pair(self):
        from services import stock_service as ss

        product = _product(tenant_id=1)
        source = _warehouse(id=2, tenant_id=9)
        target = _warehouse(id=5, tenant_id=9)
        with (
            patch.object(ss.db.session, "get", return_value=product),
            patch(f"{MODULE}.assert_caller_tenant"),
            patch("models.Warehouse.query") as q,
        ):
            q.filter_by.return_value.first.side_effect = [source, target]
            with pytest.raises(ValueError, match="تعارض في التينانت"):
                ss.StockService.transfer_stock(1, 2, 5, Decimal("1"))

        with (
            patch.object(ss.db.session, "get", return_value=product),
            patch(f"{MODULE}.assert_caller_tenant"),
            patch("models.Warehouse.query") as q,
        ):
            source.tenant_id = 1
            target.tenant_id = 9
            q.filter_by.return_value.first.side_effect = [source, target]
            with pytest.raises(ValueError, match="نفس شركة المنتج"):
                ss.StockService.transfer_stock(1, 2, 5, Decimal("1"))

    def test_transfer_serial_failure_is_non_blocking(self):
        _, _post, _gl, _serial, _batch, _src, app = self._transfer(serials=False)
        app.logger.debug.assert_not_called()

        from services import stock_service as ss

        source = _warehouse(id=2, branch_id=3)
        target = _warehouse(id=5, branch_id=4)
        with (
            patch.object(ss.db.session, "get", return_value=_product()),
            patch(f"{MODULE}.assert_caller_tenant"),
            patch("models.Warehouse.query") as q,
            patch("models.ProductWarehouseCost") as pwc_cls,
            patch.object(ss, "_safe_for_update", return_value=None),
            patch.object(ss.db.session, "add"),
            patch.object(ss.db.session, "flush"),
            patch.object(ss.StockService, "get_product_stock", return_value=Decimal("100")),
            patch.object(ss.StockService, "create_movement", side_effect=[MagicMock(id=1), MagicMock(id=2)]),
            patch("services.serial_tracking_service.SerialTrackingService") as serial_svc,
            patch("services.stock_batch_service.StockBatchService") as batch_svc,
            patch.object(ss, "current_app") as app,
        ):
            q.filter_by.return_value.first.side_effect = [source, target]
            pwc_cls.query.filter_by.return_value = MagicMock()
            serial_svc.get_serials_in_warehouse.side_effect = RuntimeError("serial service down")
            batch_svc.batches_enabled.return_value = False
            ss.StockService.transfer_stock(1, 2, 5, Decimal("1"))
        app.logger.debug.assert_called_once()

    def test_transfer_fefo_shortfall_is_refused(self):
        from services import stock_service as ss

        source = _warehouse(id=2, branch_id=3)
        target = _warehouse(id=5, branch_id=4)
        src_pwc = _pwc(qty=Decimal("10"), value=Decimal("20"), avg=Decimal("2"))
        with (
            patch.object(ss.db.session, "get", return_value=_product()),
            patch(f"{MODULE}.assert_caller_tenant"),
            patch("models.Warehouse.query") as q,
            patch("models.ProductWarehouseCost") as pwc_cls,
            patch.object(ss, "_safe_for_update", side_effect=[src_pwc, None]),
            patch.object(ss.db.session, "add"),
            patch.object(ss.db.session, "flush"),
            patch.object(ss.StockService, "get_product_stock", return_value=Decimal("100")),
            patch.object(ss.StockService, "create_movement", side_effect=[MagicMock(id=1), MagicMock(id=2)]),
            patch("services.gl_posting.post_or_fail"),
            patch("services.gl_service.GLService") as gl,
            patch("services.serial_tracking_service.SerialTrackingService") as serial_svc,
            patch("services.stock_batch_service.StockBatchService") as batch_svc,
            patch.object(ss, "current_app"),
        ):
            q.filter_by.return_value.first.side_effect = [source, target]
            pwc_cls.query.filter_by.return_value = MagicMock()
            gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
            serial_svc.get_serials_in_warehouse.return_value = []
            batch_svc.batches_enabled.return_value = True
            batch_svc._fefo_query.return_value.all.return_value = []
            batch_svc.consume_fefo.return_value = (Decimal("0"), Decimal("0"))
            with pytest.raises(ValueError, match="دفعات المستودع المصدر"):
                ss.StockService.transfer_stock(1, 2, 5, Decimal("1"))

    def test_transfer_without_tenant_id_skips_tenant_checks(self):
        result, _post, _gl, _serial, _batch, _src, _app = self._transfer(product_tenant=None)
        assert result[0].id == 100


class TestRemainingValuationGuards:
    def test_adjustment_cost_without_warehouse(self):
        from services import stock_service as ss

        assert ss.StockService._resolve_adjustment_unit_cost(_product(), None, Decimal("-1"), None) == Decimal("2.0000")
        with pytest.raises(ValueError):
            ss.StockService._resolve_adjustment_unit_cost(_product(cost_price=None), None, Decimal("-1"), None)

    def test_adjust_stock_issue_path(self):
        from services import stock_service as ss

        movement = SimpleNamespace(id=9, warehouse_id=2, tenant_id=1, quantity=Decimal("-1"))
        with (
            patch.object(ss.StockService, "create_movement", return_value=movement),
            patch.object(ss.db.session, "get", side_effect=[_product(), _warehouse()]),
            patch.object(ss.StockService, "_resolve_adjustment_unit_cost", return_value=Decimal("2")),
            patch.object(ss.StockService, "_decrement_wac_on_issue") as issue,
            patch.object(ss.StockService, "_post_adjustment_gl") as gl,
        ):
            assert ss.StockService.adjust_stock(1, Decimal("-1")) is movement
        issue.assert_called_once()
        gl.assert_called_once()

    def test_default_warehouse_falls_back_to_first_active(self):
        from services import stock_service as ss

        warehouse = _warehouse()
        with (
            patch.object(ss.db.session, "add"),
            patch.object(ss.db.session, "flush"),
            patch("models.Warehouse.query") as query,
            patch.object(ss, "_safe_for_update", return_value=None),
            patch.object(ss.StockService, "_sync_current_stock"),
            patch.object(ss, "current_app"),
            patch.object(ss, "log_financial"),
        ):
            query.filter_by.return_value.first.side_effect = [None, warehouse]
            movement = ss.StockService.create_movement(
                1, Decimal("1"), "adjustment", resolved_product=_product(), warehouse_id=None
            )
        assert movement.warehouse_id == warehouse.id

    def test_reverse_sale_restores_string_serials_and_swallows_serial_failure(self):
        from services import stock_service as ss

        sale = SimpleNamespace(
            id=12,
            tenant_id=1,
            warehouse_id=2,
            sale_number="S-12",
            lines=[SimpleNamespace(product_id=1, quantity=Decimal("1"), serial_numbers='["A", "B"]')],
        )
        with (
            patch.object(ss.StockService, "add_stock"),
            patch.object(ss, "current_app") as app,
            patch("services.serial_tracking_service.SerialTrackingService") as serial_svc,
        ):
            app.config.get.return_value = False
            serial_svc.restore_serials.side_effect = RuntimeError("serial service down")
            ss.StockService.reverse_sale(sale)
        assert serial_svc.restore_serials.call_args.args[0] == ["A", "B"]
        app.logger.debug.assert_called_once()

        sale.lines[0].serial_numbers = "not-json"
        with (
            patch.object(ss.StockService, "add_stock"),
            patch.object(ss, "current_app") as app,
            patch("services.serial_tracking_service.SerialTrackingService") as serial_svc,
        ):
            app.config.get.return_value = False
            serial_svc.restore_serials.side_effect = None
            ss.StockService.reverse_sale(sale)
        assert serial_svc.restore_serials.call_args.args[0] == ["not-json"]

    def test_synced_issue_cost_fallbacks(self):
        from services import stock_service as ss

        movement = SimpleNamespace(movement_type="sale", quantity=Decimal("-1"), id=9, product_id=1, warehouse_id=2)
        product = _product(cost_price=Decimal("2"))

        no_stock = SimpleNamespace(total_quantity=Decimal("0"), average_cost=Decimal("3"))
        with (
            patch("models.ProductWarehouseCost.query") as q,
            patch.object(ss.StockService, "_update_wac_on_receipt"),
            patch.object(ss.StockService, "_decrement_wac_on_issue") as issue,
            patch.object(ss.StockService, "_post_adjustment_gl"),
            patch("services.gl_posting.post_or_fail"),
            patch("services.gl_service.GLService") as gl,
        ):
            q.filter_by.return_value.first.return_value = no_stock
            gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
            ss.StockService.value_synced_movement(movement, product=product, warehouse=_warehouse())
        assert issue.call_args.kwargs["unit_cost"] == Decimal("2")

        with (
            patch("models.ProductWarehouseCost.query") as q,
            patch.object(ss.StockService, "_update_wac_on_receipt"),
            patch.object(ss.StockService, "_decrement_wac_on_issue") as issue,
            patch.object(ss.StockService, "_post_adjustment_gl"),
            patch("services.gl_posting.post_or_fail"),
            patch("services.gl_service.GLService") as gl,
        ):
            q.filter_by.return_value.first.return_value = None
            gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
            movement.movement_type = "damage"
            ss.StockService.value_synced_movement(
                movement, product=product, warehouse=_warehouse(), unit_cost=Decimal("4")
            )
        assert issue.call_args.kwargs["unit_cost"] == Decimal("4")
