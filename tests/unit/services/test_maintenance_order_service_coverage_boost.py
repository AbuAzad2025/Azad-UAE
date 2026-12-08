"""Real branch tests for ``services/maintenance_order_service.py``.

The service boundary (``tenant_query``, the DB session, GL/stock/e-invoice and
notification collaborators) is stubbed; the guards, discount/permission rules,
money arithmetic, status machine, close/return flows and reports are the real
code under test.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from models import (
    Customer,
    MaintenanceDeviceRegistry,
    MaintenanceInvoice,
    MaintenanceOrder,
    MaintenanceOrderLine,
    MaintenanceReceipt,
    MaintenanceServiceTemplate,
    MaintenanceSetting,
    Tenant,
    User,
)
from services.document_sequence_service import DocumentSequenceService
from services.maintenance_order_service import (
    MaintenanceService,
    _apply_customer_movement,
    _customer_base_amount,
    _generate_maintenance_einvoice,
    _is_hex_color,
    _require_tenant_id,
)


def _q(mocker, *, first=None, rows=None, count=0):
    query = mocker.MagicMock()
    for name in ("filter_by", "filter", "order_by", "join", "populate_existing", "with_for_update", "limit"):
        getattr(query, name).return_value = query
    query.first.return_value = first
    query.all.return_value = rows if rows is not None else []
    query.count.return_value = count
    return query


@pytest.fixture
def queries(mocker):
    def build(mapping=None, *, default_first=None):
        table = dict(mapping or {})
        fallback = _q(mocker, first=mocker.MagicMock() if default_first is None else default_first)

        def lookup(model, *_args, **_kwargs):
            return table.get(model, fallback)

        mocker.patch("services.maintenance_order_service.tenant_query", side_effect=lookup)
        return table

    return build


@pytest.fixture
def octx(mocker):
    mocker.patch("services.maintenance_order_service.get_active_tenant_id", return_value=None)
    db = mocker.patch("services.maintenance_order_service.db")
    gl = mocker.patch("services.maintenance_order_service.MaintenanceGLService")
    stock = mocker.patch("services.maintenance_order_service.MaintenanceStockService")
    einvoice = mocker.patch("services.maintenance_order_service._generate_maintenance_einvoice")
    outbox = mocker.patch("services.maintenance_order_service._record_notification_outbox")
    deliver = mocker.patch("services.maintenance_order_service._deliver_notification")
    mocker.patch.object(DocumentSequenceService, "get_or_create")
    mocker.patch.object(DocumentSequenceService, "next_number", return_value="DOC-CB")
    mocker.patch("services.maintenance_order_service.log_financial")
    return SimpleNamespace(db=db, gl=gl, stock=stock, einvoice=einvoice, outbox=outbox, deliver=deliver)


def _order(**overrides):
    values = {
        "id": 10,
        "tenant_id": 7,
        "status": "received",
        "is_archived": False,
        "branch_id": None,
        "warehouse_id": None,
        "customer_id": 5,
        "customer_name": "Coverage Customer",
        "order_number": "MN-CB",
        "receipt_number": "PT-CB",
        "invoice_number": "MINV-CB",
        "order_date": datetime.now(UTC),
        "currency": "AED",
        "base_currency": "AED",
        "exchange_rate": Decimal("1"),
        "prices_include_vat": False,
        "subtotal": Decimal("100"),
        "taxable_amount": Decimal("100"),
        "tax_amount": Decimal("5"),
        "tax_rate": Decimal("5"),
        "total_amount": Decimal("105"),
        "amount": Decimal("105"),
        "amount_aed": Decimal("105"),
        "paid_amount": Decimal("0"),
        "paid_amount_aed": Decimal("0"),
        "deposit_amount": Decimal("0"),
        "balance_due": Decimal("105"),
        "balance_due_aed": Decimal("105"),
        "discount_total_percent": Decimal("0"),
        "discount_total_value": Decimal("0"),
        "discount_line_total": Decimal("0"),
        "warranty_checked": True,
        "customer_signature": False,
        "engineer_id": None,
        "service_advisor_id": None,
        "refunded_amount": Decimal("0"),
        "lines": [],
        "services_lines": [],
        "receipts": [],
        "returns": [],
        "invoice": None,
        "engineer": None,
        "color_tag": None,
        "closed_by": None,
        "closed_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _user(**overrides):
    values = {
        "id": 5,
        "tenant_id": 7,
        "is_active": True,
        "full_name": "Coverage User",
        "username": "coverage",
        "has_permission": lambda _code: True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class TestModuleHelpers:
    def test_customer_movement_charge_and_receipt(self, octx, mocker, queries):
        customer = mocker.MagicMock()
        queries({Customer: _q(mocker, first=customer)})
        order = _order()
        _apply_customer_movement(order, 7, Decimal("10"), "charge")
        customer.apply_sale.assert_called_once_with(Decimal("10"))
        _apply_customer_movement(order, 7, Decimal("20"), "receipt")
        customer.apply_receipt.assert_called_once_with(Decimal("20"))

    def test_customer_base_amount(self):
        order = _order(currency="USD", exchange_rate=Decimal("2"))
        assert _customer_base_amount(order, Decimal("10"), 7) == Decimal("20.000")

    def test_generate_einvoice_delegates(self, mocker):
        generate = mocker.patch("services.einvoice_service.EInvoiceService.generate_for_maintenance_invoice")
        invoice = _order()
        _generate_maintenance_einvoice(invoice)
        generate.assert_called_once_with(invoice)

    def test_require_tenant_id(self, mocker):
        with pytest.raises(ValueError):
            _require_tenant_id(None)
        with pytest.raises(ValueError):
            _require_tenant_id(0)
        mocker.patch("services.maintenance_order_service.get_active_tenant_id", return_value=3)
        with pytest.raises(ValueError):
            _require_tenant_id(7)
        assert _require_tenant_id(3) == 3

    def test_is_hex_color(self):
        assert _is_hex_color("#10b981") is True
        assert _is_hex_color("#GGGGGG") is False
        assert _is_hex_color("10b981") is False
        assert _is_hex_color("#fff") is False


class TestAddServiceLine:
    def test_success_and_guards(self, octx, mocker, queries):
        order = _order()
        template = SimpleNamespace(
            service_code="SRV",
            name="Service",
            name_ar=None,
            service_category="labor",
            duration_minutes=60,
            fixed_price=Decimal("50"),
        )
        queries(
            {
                MaintenanceOrder: _q(mocker, first=order),
                MaintenanceServiceTemplate: _q(mocker, first=template),
                Tenant: _q(mocker, first=_order()),
            }
        )
        mocker.patch.object(MaintenanceService, "_recalculate_order_totals")
        line = MaintenanceService.add_service_line(
            10,
            7,
            service_code="SRV",
            service_name="S",
            service_name_ar=None,
            service_category="labor",
            unit_price=Decimal("50"),
            engineer_id=None,
        )
        assert line.service_code == "SRV"
        queries({MaintenanceOrder: _q(mocker, first=_order(status="closed"))})
        with pytest.raises(ValueError):
            MaintenanceService.add_service_line(
                10,
                7,
                service_code="SRV",
                service_name="S",
                service_name_ar=None,
                service_category="labor",
                unit_price=Decimal("50"),
                engineer_id=None,
            )
        queries(
            {
                MaintenanceOrder: _q(mocker, first=_order()),
                MaintenanceServiceTemplate: _q(mocker, first=None),
            }
        )
        with pytest.raises(ValueError):
            MaintenanceService.add_service_line(
                10,
                7,
                service_code="NOPE",
                service_name="S",
                service_name_ar=None,
                service_category="labor",
                unit_price=Decimal("50"),
                engineer_id=None,
            )


class TestTransitionStatus:
    def _setup(self, octx, mocker, queries, order):
        queries(
            {
                MaintenanceOrder: _q(mocker, first=order),
                Tenant: _q(mocker, first=SimpleNamespace(enable_warranty_tracking=True)),
                MaintenanceSetting: _q(mocker, first=SimpleNamespace(require_warranty_check=True)),
            }
        )
        return order

    def test_closed_and_cancelled_guards(self, octx, mocker, queries):
        self._setup(octx, mocker, queries, _order())
        with pytest.raises(ValueError):
            MaintenanceService.transition_status(10, 7, to_status="closed", changed_by=5)
        with pytest.raises(ValueError):
            MaintenanceService.transition_status(10, 7, to_status="cancelled", changed_by=5)

    def test_invalid_transition_and_approval_gate(self, octx, mocker, queries):
        self._setup(octx, mocker, queries, _order(status="waiting_parts"))
        with pytest.raises(ValueError):
            MaintenanceService.transition_status(10, 7, to_status="ready", changed_by=5)
        self._setup(octx, mocker, queries, _order(status="waiting_approval", customer_signature=False))
        with pytest.raises(ValueError, match="موافقة"):
            MaintenanceService.transition_status(10, 7, to_status="in_progress", changed_by=5)

    def test_warranty_gate_on_ready(self, octx, mocker, queries):
        self._setup(octx, mocker, queries, _order(status="in_progress", warranty_checked=False))
        with pytest.raises(ValueError, match="كفالة"):
            MaintenanceService.transition_status(10, 7, to_status="ready", changed_by=5)

    def test_cancel_settles_a_held_deposit(self, octx, mocker, queries):
        order = self._setup(octx, mocker, queries, _order(status="received", deposit_amount=Decimal("50")))
        with pytest.raises(ValueError, match="العربون"):
            MaintenanceService.transition_status(10, 7, to_status="cancelled", changed_by=5, allow_cancel=True)
        settle = mocker.patch.object(MaintenanceService, "settle_cancelled_deposits")
        result = MaintenanceService.transition_status(
            10, 7, to_status="cancelled", changed_by=5, allow_cancel=True, settle_deposit=True
        )
        assert result.status == "cancelled"
        settle.assert_called_once_with(order, 7, 5)


class TestAssignApproveArchive:
    def test_assign_technicians_guards(self, octx, mocker, queries):
        queries({MaintenanceOrder: _q(mocker, first=_order(is_archived=True))})
        with pytest.raises(ValueError):
            MaintenanceService.assign_technicians(10, 7, engineer_id=None, service_advisor_id=None, assigned_by=5)
        queries({MaintenanceOrder: _q(mocker, first=_order(status="closed"))})
        with pytest.raises(ValueError):
            MaintenanceService.assign_technicians(10, 7, engineer_id=None, service_advisor_id=None, assigned_by=5)
        queries(
            {
                MaintenanceOrder: _q(mocker, first=_order()),
                User: _q(mocker, first=None),
            }
        )
        with pytest.raises(ValueError):
            MaintenanceService.assign_technicians(10, 7, engineer_id=None, service_advisor_id=None, assigned_by=5)
        queries({MaintenanceOrder: _q(mocker, first=_order()), User: _q(mocker, first=_user())})
        with pytest.raises(ValueError):
            MaintenanceService.assign_technicians(10, 7, engineer_id="bad", service_advisor_id=None, assigned_by=5)
        queries({MaintenanceOrder: _q(mocker, first=_order()), User: _q(mocker, first=None)})
        with pytest.raises(ValueError):
            MaintenanceService.assign_technicians(10, 7, engineer_id=11, service_advisor_id=None, assigned_by=5)

    def test_assign_technicians_success(self, octx, mocker, queries):
        order = _order()
        queries({MaintenanceOrder: _q(mocker, first=order), User: _q(mocker, first=_user())})
        result = MaintenanceService.assign_technicians(10, 7, engineer_id=11, service_advisor_id=12, assigned_by=5)
        assert result.engineer_id == 11 and result.service_advisor_id == 12
        note = octx.db.session.add.call_args.args[0]
        assert note.to_status == "received"

    def test_customer_approval_guards_and_success(self, octx, mocker, queries):
        queries({MaintenanceOrder: _q(mocker, first=_order(status="closed"))})
        with pytest.raises(ValueError):
            MaintenanceService.record_customer_approval(10, 7, recorded_by=5)
        queries({MaintenanceOrder: _q(mocker, first=_order()), User: _q(mocker, first=None)})
        with pytest.raises(ValueError):
            MaintenanceService.record_customer_approval(10, 7, recorded_by=5)
        order = _order()
        queries({MaintenanceOrder: _q(mocker, first=order), User: _q(mocker, first=_user())})
        assert MaintenanceService.record_customer_approval(10, 7, recorded_by=5, note="signed") is order
        assert order.customer_signature is True
        octx.outbox.assert_called_once()

    def test_archive_entity_guards_and_kinds(self, octx, mocker, queries):
        queries({MaintenanceOrder: _q(mocker, first=_order()), User: _q(mocker, first=None)})
        with pytest.raises(ValueError):
            MaintenanceService.archive_entity(10, 7, kind="order", entity_id=10, archived_by=5)
        queries({MaintenanceOrder: _q(mocker, first=_order()), User: _q(mocker, first=_user())})
        with pytest.raises(ValueError):
            MaintenanceService.archive_entity(10, 7, kind="bogus", entity_id=1, archived_by=5)
        with pytest.raises(ValueError):
            MaintenanceService.archive_entity(10, 7, kind="line", entity_id=1, archived_by=5)
        queries(
            {
                MaintenanceOrder: _q(mocker, first=_order()),
                User: _q(mocker, first=_user()),
                MaintenanceOrderLine: _q(mocker, first=_order(is_archived=True)),
            }
        )
        with pytest.raises(ValueError):
            MaintenanceService.archive_entity(10, 7, kind="line", entity_id=1, archived_by=5)
        recalc = mocker.patch.object(MaintenanceService, "_recalculate_order_totals")
        order = _order()
        line = _order(is_archived=False)
        queries(
            {
                MaintenanceOrder: _q(mocker, first=order),
                User: _q(mocker, first=_user()),
                MaintenanceOrderLine: _q(mocker, first=line),
            }
        )
        assert MaintenanceService.archive_entity(10, 7, kind="line", entity_id=1, archived_by=5) is line
        assert line.is_archived is True and recalc.called
        queries({MaintenanceOrder: _q(mocker, first=order), User: _q(mocker, first=_user())})
        assert MaintenanceService.archive_entity(10, 7, kind="order", entity_id=10, archived_by=5) is order
        assert order.archived_at is not None and order.archived_by == 5
        receipt = _order(is_archived=False)
        queries(
            {
                MaintenanceOrder: _q(mocker, first=order),
                User: _q(mocker, first=_user()),
                MaintenanceReceipt: _q(mocker, first=receipt),
            }
        )
        assert MaintenanceService.archive_entity(10, 7, kind="receipt", entity_id=3, archived_by=5) is receipt


class TestDepositsAndDiscounts:
    def test_settle_cancelled_deposits(self, octx, mocker, queries):
        good = _order(is_archived=False, is_deposit=True, is_refund=False, amount=Decimal("50"))
        zero = _order(is_archived=False, is_deposit=True, is_refund=False, amount=Decimal("0"))
        archived = _order(is_archived=True, is_deposit=True, is_refund=False, amount=Decimal("20"))
        order = _order(receipts=[good, zero, archived], deposit_amount=Decimal("50"))
        movement = mocker.patch("services.maintenance_order_service._apply_customer_movement")
        base = mocker.patch("services.maintenance_order_service._customer_base_amount", return_value=Decimal("50"))
        total = MaintenanceService.settle_cancelled_deposits(order, 7, 5)
        assert total == Decimal("50")
        assert good.is_refund is True and good.is_deposit is False
        assert order.deposit_amount == Decimal("0")
        octx.gl.post_deposit_cancellation.assert_called_once()
        movement.assert_called_once_with(order, 7, Decimal("50"), "refund")
        assert base.called

    def test_set_order_discount_guards_and_success(self, octx, mocker, queries):
        queries({MaintenanceOrder: _q(mocker, first=_order(status="closed")), User: _q(mocker, first=_user())})
        with pytest.raises(ValueError):
            MaintenanceService.set_order_discount(
                10, 7, actor_id=5, discount_percent=Decimal("10"), discount_value=Decimal("0"), discount_mode="percent"
            )
        queries({MaintenanceOrder: _q(mocker, first=_order(is_archived=True)), User: _q(mocker, first=_user())})
        with pytest.raises(ValueError):
            MaintenanceService.set_order_discount(
                10, 7, actor_id=5, discount_percent=Decimal("10"), discount_value=Decimal("0"), discount_mode="percent"
            )
        order = _order(subtotal=Decimal("100"))
        queries(
            {
                MaintenanceOrder: _q(mocker, first=order),
                User: _q(mocker, first=_user()),
                MaintenanceSetting: _q(
                    mocker, first=SimpleNamespace(max_discount_percent=Decimal("15"), max_discount_value=Decimal("0"))
                ),
            }
        )
        mocker.patch.object(MaintenanceService, "_recalculate_order_totals")
        result = MaintenanceService.set_order_discount(
            10, 7, actor_id=5, discount_percent=Decimal("10"), discount_value=Decimal("0"), discount_mode="percent"
        )
        assert result.discount_total_percent == Decimal("10")

    def test_collect_deposit_guards(self, octx, mocker, queries):
        for status in ("closed", "cancelled"):
            queries({MaintenanceOrder: _q(mocker, first=_order(status=status))})
            with pytest.raises(ValueError):
                MaintenanceService.collect_deposit(10, 7, cashier_id=5, amount=Decimal("10"))
        queries({MaintenanceOrder: _q(mocker, first=_order(is_archived=True))})
        with pytest.raises(ValueError):
            MaintenanceService.collect_deposit(10, 7, cashier_id=5, amount=Decimal("10"))
        queries({MaintenanceOrder: _q(mocker, first=_order()), User: _q(mocker, first=_user())})
        with pytest.raises(ValueError):
            MaintenanceService.collect_deposit(10, 7, cashier_id=5, amount=Decimal("10"), payment_mode="gold")
        with pytest.raises(ValueError):
            MaintenanceService.collect_deposit(10, 7, cashier_id=5, amount=Decimal("10"), payment_mode="account")
        with pytest.raises(ValueError):
            MaintenanceService.collect_deposit(10, 7, cashier_id=5, amount=Decimal("0"))
        queries({MaintenanceOrder: _q(mocker, first=_order()), User: _q(mocker, first=None)})
        with pytest.raises(ValueError):
            MaintenanceService.collect_deposit(10, 7, cashier_id=5, amount=Decimal("10"))
        queries(
            {
                MaintenanceOrder: _q(mocker, first=_order(total_amount=Decimal("50"))),
                User: _q(mocker, first=_user()),
            }
        )
        with pytest.raises(ValueError):
            MaintenanceService.collect_deposit(10, 7, cashier_id=5, amount=Decimal("60"))

    def test_collect_deposit_success(self, octx, mocker, queries):
        order = _order(total_amount=Decimal("200"))
        receipt = _order(amount=Decimal("20"))
        queries({MaintenanceOrder: _q(mocker, first=order), User: _q(mocker, first=_user())})
        mocker.patch.object(MaintenanceService, "_create_receipt", return_value=receipt)
        movement = mocker.patch("services.maintenance_order_service._apply_customer_movement")
        result = MaintenanceService.collect_deposit(10, 7, cashier_id=5, amount=Decimal("20"))
        assert result is receipt and receipt.is_deposit is True
        octx.gl.post_deposit.assert_called_once_with(receipt, 5)
        movement.assert_called_once()

    def test_create_receipt_deposit_branch(self, octx, mocker):
        order = _order(total_amount=Decimal("100"))
        receipt = MaintenanceService._create_receipt(order, 5, Decimal("30"), "cash", None, is_deposit=True)
        assert receipt.amount == Decimal("30")
        assert order.deposit_amount == Decimal("30") and order.balance_due == Decimal("70")
        with pytest.raises(ValueError):
            MaintenanceService._create_receipt(order, 5, Decimal("100"), "cash", None, is_deposit=False)


class TestCloseAndCollect:
    def _close_setup(self, octx, mocker, queries, order, amount_received):
        queries({MaintenanceOrder: _q(mocker, first=order), User: _q(mocker, first=_user())})
        invoice = _order(invoice_number="MINV-CB", paid_amount=Decimal("0"), balance_due=Decimal("105"))
        receipt = _order(receipt_number="PT-CB")
        mocker.patch.object(MaintenanceService, "_create_invoice", return_value=invoice)
        mocker.patch.object(MaintenanceService, "_create_receipt", return_value=receipt)
        mocker.patch.object(MaintenanceService, "transition_status")
        mocker.patch(
            "services.maintenance_order_service._customer_base_amount",
            side_effect=lambda *_a, **_k: Decimal("0"),
        )
        mocker.patch("services.maintenance_order_service._apply_customer_movement")
        return invoice, receipt

    def test_guards(self, octx, mocker, queries):
        queries({MaintenanceOrder: _q(mocker, first=_order(status="diagnosis"))})
        with pytest.raises(ValueError):
            MaintenanceService.close_and_collect(10, 7, cashier_id=5, payment_mode="cash")
        queries({MaintenanceOrder: _q(mocker, first=_order(status="ready", is_archived=True))})
        with pytest.raises(ValueError):
            MaintenanceService.close_and_collect(10, 7, cashier_id=5, payment_mode="cash")
        queries({MaintenanceOrder: _q(mocker, first=_order(status="ready", invoice=_order()))})
        with pytest.raises(ValueError):
            MaintenanceService.close_and_collect(10, 7, cashier_id=5, payment_mode="cash")

    def test_cash_difference_is_posted_to_the_drawer(self, octx, mocker, queries):
        order = _order(status="ready")
        invoice, receipt = self._close_setup(octx, mocker, queries, order, Decimal("105.25"))
        result = MaintenanceService.close_and_collect(
            10, 7, cashier_id=5, payment_mode="cash", amount_received=Decimal("105.25")
        )
        assert result[1] is receipt
        octx.gl.post_cash_difference.assert_called_once_with(order, Decimal("0.250"), 5)
        octx.gl.post_deposit_application.assert_called_once_with(order, 5)
        assert invoice.paid_amount == Decimal("105")

    def test_overpayment_and_negative_collection_are_refused(self, octx, mocker, queries):
        order = _order(status="ready")
        self._close_setup(octx, mocker, queries, order, Decimal("200"))
        with pytest.raises(ValueError, match="تجاوز"):
            MaintenanceService.close_and_collect(
                10, 7, cashier_id=5, payment_mode="cash", amount_received=Decimal("200")
            )
        order2 = _order(status="ready")
        self._close_setup(octx, mocker, queries, order2, Decimal("-1"))
        with pytest.raises(ValueError, match="سالب"):
            MaintenanceService.close_and_collect(
                10, 7, cashier_id=5, payment_mode="cash", amount_received=Decimal("-1")
            )

    def test_account_mode_creates_no_receipt(self, octx, mocker, queries):
        order = _order(status="ready")
        self._close_setup(octx, mocker, queries, order, Decimal("0"))
        create_receipt = mocker.patch.object(MaintenanceService, "_create_receipt")
        result = MaintenanceService.close_and_collect(10, 7, cashier_id=5, payment_mode="account")
        assert result[1] is None
        octx.gl.post_receipt.assert_not_called()
        assert not create_receipt.called


class TestReturns:
    def _return_order(self, **overrides):
        line = SimpleNamespace(
            id=21,
            is_archived=False,
            net_quantity=Decimal("3"),
            taxable_amount=Decimal("90"),
            tax_amount=Decimal("9"),
            returned_taxable_amount=Decimal("0"),
            returned_tax_amount=Decimal("0"),
            quantity_returned=Decimal("0"),
            unit_price=Decimal("30"),
            product=SimpleNamespace(name="Part"),
            movement_id=None,
            cost_aed=Decimal("20"),
            product_id=2,
        )
        service = SimpleNamespace(
            id=31,
            is_archived=False,
            line_total=Decimal("50"),
            tax_amount=Decimal("5"),
            duration_minutes=60,
            unit_price=Decimal("50"),
        )
        values = {
            "id": 10,
            "tenant_id": 7,
            "status": "closed",
            "is_archived": False,
            "currency": "AED",
            "base_currency": "AED",
            "exchange_rate": Decimal("1"),
            "prices_include_vat": False,
            "subtotal": Decimal("140"),
            "discount_total_value": Decimal("0"),
            "discount_total_percent": Decimal("0"),
            "lines": [line],
            "services_lines": [service],
            "returns": [],
        }
        values.update(overrides)
        return _order(**values)

    def _return_setup(self, octx, mocker):
        ret = MagicMock(id=44)
        ret.lines = []
        mocker.patch("services.maintenance_order_service.MaintenanceReturn", return_value=ret)
        ret_line = MagicMock(line_total_cost=Decimal("20"), line_total=Decimal("33"), line_total_tax=Decimal("3"))
        mocker.patch("services.maintenance_order_service.MaintenanceReturnLine", return_value=ret_line)
        mocker.patch(
            "services.maintenance_order_service.convert_and_quantize_aed",
            side_effect=lambda amount, *_a, **_k: Decimal(str(amount)),
        )
        movement = mocker.patch.object(octx.stock, "return_parts_for_return_line")
        movement.return_value = None
        return ret, ret_line

    def test_return_guards(self, octx, mocker, queries):
        queries({MaintenanceOrder: _q(mocker, first=_order(status="ready"))})
        with pytest.raises(ValueError):
            MaintenanceService.create_return(
                10, 7, returned_by=5, reason="r", quantities={"return_qty_21": Decimal("1")}
            )
        queries({MaintenanceOrder: _q(mocker, first=self._return_order(is_archived=True))})
        with pytest.raises(ValueError):
            MaintenanceService.create_return(
                10, 7, returned_by=5, reason="r", quantities={"return_qty_21": Decimal("1")}
            )
        queries({MaintenanceOrder: _q(mocker, first=self._return_order()), User: _q(mocker, first=None)})
        with pytest.raises(ValueError):
            MaintenanceService.create_return(
                10, 7, returned_by=5, reason="r", quantities={"return_qty_21": Decimal("1")}
            )
        queries({MaintenanceOrder: _q(mocker, first=self._return_order()), User: _q(mocker, first=_user())})
        with pytest.raises(ValueError):
            MaintenanceService.create_return(10, 7, returned_by=5, reason="r", quantities={})
        with pytest.raises(ValueError):
            MaintenanceService.create_return(
                10, 7, returned_by=5, reason="r", quantities={"return_qty_21": Decimal("9")}
            )
        with pytest.raises(ValueError):
            MaintenanceService.create_return(
                10, 7, returned_by=5, reason="r", quantities={"return_qty_service_31": Decimal("2")}
            )

    def test_return_refuses_fully_returned_lines(self, octx, mocker, queries):
        order = self._return_order()
        order.lines[0].returned_taxable_amount = Decimal("90")
        queries({MaintenanceOrder: _q(mocker, first=order), User: _q(mocker, first=_user())})
        with pytest.raises(ValueError, match="الكامل"):
            MaintenanceService.create_return(
                10, 7, returned_by=5, reason="r", quantities={"return_qty_21": Decimal("1")}
            )
        order = self._return_order()
        order.returns = [SimpleNamespace(lines=[SimpleNamespace(order_service_id=31, quantity=Decimal("1"))])]
        queries({MaintenanceOrder: _q(mocker, first=order), User: _q(mocker, first=_user())})
        with pytest.raises(ValueError, match="الخدمة"):
            MaintenanceService.create_return(
                10, 7, returned_by=5, reason="r", quantities={"return_qty_service_31": Decimal("1")}
            )

    def test_return_creates_lines_stock_movement_and_gl(self, octx, mocker, queries):
        order = self._return_order()
        queries({MaintenanceOrder: _q(mocker, first=order), User: _q(mocker, first=_user())})
        ret, _ = self._return_setup(octx, mocker)
        mocker.patch("services.maintenance_order_service._apply_customer_movement")
        result = MaintenanceService.create_return(
            10,
            7,
            returned_by=5,
            reason="r",
            quantities={"return_qty_21": Decimal("1"), "return_qty_service_31": Decimal("1")},
        )
        assert result is ret
        assert octx.stock.return_parts_for_return_line.called
        octx.gl.post_return.assert_called_once_with(ret, 5)
        assert ret.total_value > Decimal("0")

    def test_service_line_taxable_variants(self):
        order = _order(prices_include_vat=True, subtotal=Decimal("100"), discount_total_value=Decimal("10"))
        line = SimpleNamespace(line_total=Decimal("50"), tax_amount=Decimal("5"))
        assert MaintenanceService._service_line_taxable(order, line) == Decimal("40.000")
        order.prices_include_vat = False
        order.discount_total_value = Decimal("0")
        order.discount_total_percent = Decimal("10")
        assert MaintenanceService._service_line_taxable(order, line) == Decimal("45.000")


class TestSettingsAndReports:
    def test_update_settings_rejects_a_bad_color(self, octx, mocker, queries):
        setting = _order()
        queries({MaintenanceOrder: _q(mocker, first=setting)})
        mocker.patch.object(MaintenanceService, "ensure_settings", return_value=setting)
        with pytest.raises(ValueError, match="لون"):
            MaintenanceService.update_settings(7, color_warranty="not-a-color")

    def test_get_warranty_colors(self, octx, mocker, queries):
        queries({MaintenanceSetting: _q(mocker, first=None)})
        colors = MaintenanceService.get_warranty_colors(7)
        assert colors["under_warranty"] == "#10b981" and colors["unknown"] == "#f59e0b"
        queries(
            {
                MaintenanceSetting: _q(
                    mocker,
                    first=SimpleNamespace(
                        color_warranty="#111111", color_non_warranty="#222222", color_unknown_warranty="#333333"
                    ),
                )
            }
        )
        assert MaintenanceService.get_warranty_colors(7)["void"] == "#222222"

    def test_entitlement_helpers_do_not_crash_with_no_data(self, octx, mocker, queries):
        mocker.patch("services.maintenance_order_service.resolve_tenant_base_currency", return_value="AED")
        mocker.patch(
            "services.maintenance_order_service.convert_and_quantize_aed",
            side_effect=lambda amount, *_a, **_k: Decimal(str(amount or 0)),
        )
        queries(
            {
                MaintenanceInvoice: _q(mocker, rows=[]),
                MaintenanceOrder: _q(mocker, rows=[]),
                MaintenanceOrderLine: _q(mocker, rows=[]),
                MaintenanceDeviceRegistry: _q(mocker, rows=[]),
                MaintenanceSetting: _q(mocker, first=None),
            }
        )
        assert MaintenanceService.get_revenue_report(7, date_from=None, date_to=None)["invoice_count"] == 0
        assert MaintenanceService.get_margin_report(7)["order_count"] == 0
        assert MaintenanceService.get_engineer_report(7)["engineer_count"] == 0
        assert MaintenanceService.get_parts_report(7)["line_count"] == 0
        assert MaintenanceService.get_warranty_report(7)["device_count"] == 0
