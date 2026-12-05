"""Wave 17 - Maintenance module. Prefix MNT.

The workshop is a complete sub-ledger of its own: it consumes real stock at
the warehouse moving average, invoices labour and parts, collects money
(including deposits held as a liability), returns parts to the shelf and
posts every leg to its own GL accounts. These scenarios drive that money
path end to end and pin the invariants:

- only the close path may close an order, and the status screen may not;
- the parts cost posted is the warehouse's real cost, and the shelf, the
  valuation row and the GL agree afterwards;
- the invoice, the receipt and the customer balance describe the same money;
- a deposit is a liability applied once, never collected twice;
- successive partial returns never exceed what was sold;
- the reports read the same documents the ledger posted.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from flask import g


@pytest.fixture
def demo_tenant(db_session, app):
    """Unique tenant name: the canonical test database keeps committed rows."""
    from services.gl_service import GLService
    from tests.factories import TenantFactory
    from utils.tenanting import without_tenant_scope

    tenant = TenantFactory(name=f"MNT Tenant {uuid.uuid4().hex[:8]}")
    tenant.enable_tax = False
    tenant.vat_country = "AE"
    tenant.enable_warranty_tracking = False
    db_session.commit()
    with app.app_context():
        with without_tenant_scope():
            GLService.ensure_core_accounts(tenant_id=tenant.id)
        db_session.commit()
    return tenant


def _actor(db_session, tenant, branch, *, slug="mnt-actor", permissions=()):
    from models import Permission, Role, User

    role = Role.query.filter_by(slug=slug).first()
    if role is None:
        role = Role(name=slug.replace("-", " ").title(), slug=slug, is_active=True)
        db_session.add(role)
        db_session.flush()
    if permissions:
        role.permissions = Permission.query.filter(Permission.code.in_(list(permissions))).all()
    unique = uuid.uuid4().hex[:8]
    user = User(
        username=f"{slug}-{unique}",
        email=f"{slug}-{unique}@example.com",
        full_name=slug,
        tenant_id=tenant.id,
        role_id=role.id,
        branch_id=branch.id,
        is_active=True,
    )
    user.set_password("Str0ng!Pass99")
    db_session.add(user)
    db_session.flush()
    return user


def _customer(db_session, tenant):
    from models import Customer

    customer = Customer(
        tenant_id=tenant.id,
        name=f"MNT Customer {uuid.uuid4().hex[:8]}",
        customer_type="regular",
        is_active=True,
        balance=Decimal("0"),
        total_purchases=Decimal("0"),
    )
    db_session.add(customer)
    db_session.flush()
    return customer


def _scope(app, tenant):
    class _Ctx:
        def __enter__(self):
            self._ctx = app.test_request_context()
            self._ctx.__enter__()
            g.active_tenant_id = tenant.id
            return self

        def __exit__(self, *exc):
            return self._ctx.__exit__(*exc)

    return _Ctx()


def _open_order(
    app, tenant, branch, warehouse, customer, seller, *, parts=0, service=False, currency="AED", exchange_rate=None
):
    from services.maintenance_order_service import MaintenanceService

    with _scope(app, tenant):
        order = MaintenanceService.create_order(
            tenant.id,
            branch_id=branch.id,
            warehouse_id=warehouse.id,
            customer_id=customer.id,
            customer_name=customer.name,
            customer_phone=None,
            device_brand="MNT Device",
            device_model="M1",
            device_serial_number=None,
            device_imei=None,
            device_plate=None,
            device_km=None,
            device_fault_description="probe",
            received_by=seller.id,
            currency=currency,
            exchange_rate=exchange_rate,
        )
        part_line = None
        if parts:
            from services.maintenance_order_service import MaintenanceService as MS

            part_line = MS.add_line(
                order.id,
                tenant.id,
                product_id=parts["product_id"],
                quantity=Decimal(str(parts["qty"])),
                unit_price=Decimal(str(parts["price"])),
                warehouse_id=warehouse.id,
                actor_id=seller.id,
                tax_rate=None,
            )
        service_line = None
        if service:
            from services.maintenance_order_service import MaintenanceService as MS

            templates = MS.ensure_default_service_templates(tenant.id)
            template = templates[0]
            service_line = MS.add_service_line(
                order.id,
                tenant.id,
                service_code=template.service_code,
                service_name=template.name,
                service_name_ar=template.name_ar,
                service_category=template.service_category,
                unit_price=Decimal(str(template.fixed_price)),
                engineer_id=None,
                actor_id=seller.id,
                tax_rate=None,
            )
        return order, part_line, service_line


def _to_ready(app, tenant, order, seller):
    from models import MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    with _scope(app, tenant):
        for status in (
            MaintenanceOrderStatus.DIAGNOSIS,
            MaintenanceOrderStatus.IN_PROGRESS,
            MaintenanceOrderStatus.READY,
        ):
            MaintenanceService.transition_status(order.id, tenant.id, to_status=status, changed_by=seller.id)


def _close(app, tenant, order, seller, **kwargs):
    from services.maintenance_order_service import MaintenanceService

    with _scope(app, tenant):
        return MaintenanceService.close_and_collect(
            order.id, tenant.id, cashier_id=seller.id, payment_mode=kwargs.pop("payment_mode", "cash"), **kwargs
        )


# ─────────────────────────── lifecycle ───────────────────────────
def test_mnt01_lifecycle_and_close_only_through_the_close_path(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-01. Status transitions are guarded; CLOSED needs the close flow."""
    from models import MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )

    with _scope(app, demo_tenant):
        with pytest.raises(ValueError):
            # received -> ready is not a legal transition
            MaintenanceService.transition_status(
                order.id, demo_tenant.id, to_status=MaintenanceOrderStatus.READY, changed_by=seller.id
            )
    _to_ready(app, demo_tenant, order, seller)
    with _scope(app, demo_tenant):
        with pytest.raises(ValueError, match="لا يمكن إغلاق الأمر من شاشة تغيير الحالة"):
            MaintenanceService.transition_status(
                order.id, demo_tenant.id, to_status=MaintenanceOrderStatus.CLOSED, changed_by=seller.id
            )
    closed, receipt, invoice = _close(app, demo_tenant, order, seller)
    assert closed.status == MaintenanceOrderStatus.CLOSED
    assert invoice.total_amount == closed.total_amount
    assert receipt is not None


# ─────────────────────────── parts and costing ───────────────────────────
def test_mnt02_parts_are_consumed_at_the_warehouse_cost(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-02. Shelf, valuation row and GL move together on the real cost."""
    from models import ProductWarehouseCost
    from services.stock_service import StockService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    warehouse = stocked_product["warehouse"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    stock_before = Decimal(str(StockService.get_product_stock(product.id, warehouse_id=warehouse.id)))
    inv_before = Decimal(str(ledger.balance("1140", demo_tenant.id)))
    _close(app, demo_tenant, order, seller)

    stock_after = Decimal(str(StockService.get_product_stock(product.id, warehouse_id=warehouse.id)))
    inv_after = Decimal(str(ledger.balance("1140", demo_tenant.id)))
    pwc = ProductWarehouseCost.query.filter_by(
        tenant_id=demo_tenant.id, product_id=product.id, warehouse_id=warehouse.id
    ).first()
    assert stock_after == stock_before - Decimal("2")
    assert (inv_after - inv_before) == Decimal("-20.0")
    assert Decimal(str(pwc.total_quantity)) == stock_after
    assert Decimal(str(ledger.balance("5119", demo_tenant.id))) == Decimal("20.0")


# ─────────────────────────── invoice and collection ───────────────────────────
def test_mnt03_invoice_receipt_and_customer_balance_describe_the_same_money(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-03. AR, revenue, cash and the customer's balance agree after close."""

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
        service=True,
    )
    _to_ready(app, demo_tenant, order, seller)
    closed, receipt, invoice = _close(app, demo_tenant, order, seller)

    total = Decimal(str(invoice.total_amount))
    assert total == Decimal(str(closed.total_amount))
    assert Decimal(str(invoice.paid_amount)) == total
    assert Decimal(str(invoice.balance_due)) == Decimal("0")
    assert Decimal(str(receipt.amount)) == total
    assert Decimal(str(customer.balance)) == Decimal("0")
    assert Decimal(str(ledger.balance("1134", demo_tenant.id))) == Decimal("0.0")
    assert Decimal(str(ledger.balance("4119", demo_tenant.id))) == -Decimal(str(invoice.taxable_amount))
    assert Decimal(str(ledger.balance(f"1110-B{demo_branch.id}", demo_tenant.id))) == total


def test_mnt04_account_mode_leaves_the_receivable_open(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-04. On account: no receipt fiction, the receivable stays open."""

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    closed, receipt, invoice = _close(app, demo_tenant, order, seller, payment_mode="account")
    assert receipt is None
    assert Decimal(str(invoice.balance_due)) == Decimal(str(invoice.total_amount))
    assert Decimal(str(ledger.balance("1134", demo_tenant.id))) == Decimal(str(invoice.total_amount))
    assert Decimal(str(customer.balance)) == -Decimal(str(invoice.total_amount))


def test_mnt05_deposit_is_a_liability_applied_once(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-05. A deposit is held on 2171 and settles the invoice exactly once."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    with _scope(app, demo_tenant):
        MaintenanceService.collect_deposit(order.id, demo_tenant.id, cashier_id=seller.id, amount=Decimal("20"))
    assert Decimal(str(ledger.balance("2171", demo_tenant.id))) == Decimal("-20.0")
    _to_ready(app, demo_tenant, order, seller)
    closed, receipt, invoice = _close(app, demo_tenant, order, seller)

    assert Decimal(str(closed.deposit_amount)) == Decimal("20")
    assert Decimal(str(receipt.amount)) == Decimal(str(invoice.total_amount)) - Decimal("20")
    assert Decimal(str(invoice.balance_due)) == Decimal("0")
    # The deposit liability is cleared by the application, not left stranded.
    assert Decimal(str(ledger.balance("2171", demo_tenant.id))) == Decimal("0.0")
    assert Decimal(str(customer.balance)) == Decimal("0")


# ─────────────────────────── returns ───────────────────────────
def test_mnt06_successive_partial_returns_never_exceed_the_sale(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-06. 0.4 + 0.6 of a service is all of it; a third return is refused."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, service_line = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller, service=True)
    _to_ready(app, demo_tenant, order, seller)
    closed, _, invoice = _close(app, demo_tenant, order, seller)
    key = f"return_service_qty_{service_line.id}"
    with _scope(app, demo_tenant):
        first = MaintenanceService.create_return(
            order.id, demo_tenant.id, returned_by=seller.id, reason="p1", quantities={key: Decimal("0.4")}
        )
        second = MaintenanceService.create_return(
            order.id, demo_tenant.id, returned_by=seller.id, reason="p2", quantities={key: Decimal("0.6")}
        )
        with pytest.raises(ValueError):
            MaintenanceService.create_return(
                order.id, demo_tenant.id, returned_by=seller.id, reason="p3", quantities={key: Decimal("0.1")}
            )
    assert first.total_value + second.total_value == Decimal(str(invoice.total_amount))


def test_mnt07_cancellation_requires_settling_the_deposit(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-07. A held deposit cannot be stranded by cancelling the order."""
    from models import MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant):
        MaintenanceService.collect_deposit(order.id, demo_tenant.id, cashier_id=seller.id, amount=Decimal("15"))
        with pytest.raises(ValueError):
            MaintenanceService.transition_status(
                order.id,
                demo_tenant.id,
                to_status=MaintenanceOrderStatus.CANCELLED,
                changed_by=seller.id,
                allow_cancel=True,
            )
        cancelled = MaintenanceService.transition_status(
            order.id,
            demo_tenant.id,
            to_status=MaintenanceOrderStatus.CANCELLED,
            changed_by=seller.id,
            allow_cancel=True,
            settle_deposit=True,
        )
    assert cancelled.status == MaintenanceOrderStatus.CANCELLED
    assert Decimal(str(cancelled.deposit_amount)) == Decimal("0")


# ─────────────────────────── reports and isolation ───────────────────────────
def test_mnt08_reports_read_the_posted_documents(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-08. The revenue and parts reports see the closed, posted order."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    closed, _, invoice = _close(app, demo_tenant, order, seller)

    revenue = MaintenanceService.get_revenue_report(demo_tenant.id, date_from=None, date_to=None)
    parts = MaintenanceService.get_parts_report(demo_tenant.id)
    warranty = MaintenanceService.get_warranty_report(demo_tenant.id)
    assert revenue is not None and parts is not None and warranty is not None
    assert invoice.invoice_number
    assert closed.id


def test_mnt09_another_tenant_cannot_touch_the_order(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-09. Tenant scope is enforced in the service, not just the route."""
    from services.maintenance_order_service import MaintenanceService
    from tests.factories import TenantFactory

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    other = TenantFactory(name=f"MNT Other {uuid.uuid4().hex[:8]}")
    db_session.commit()
    with _scope(app, other):
        with pytest.raises(Exception):
            MaintenanceService.transition_status(order.id, other.id, to_status="diagnosis", changed_by=seller.id)


# --------------------------- gates, reversal and isolation ---------------------------
def test_mnt10_warranty_check_is_required_before_ready(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-10. With warranty tracking on, READY needs a recorded check."""
    from models import MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    demo_tenant.enable_warranty_tracking = True
    db_session.flush()
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    with _scope(app, demo_tenant):
        for status in (MaintenanceOrderStatus.DIAGNOSIS, MaintenanceOrderStatus.IN_PROGRESS):
            MaintenanceService.transition_status(order.id, demo_tenant.id, to_status=status, changed_by=seller.id)
        with pytest.raises(ValueError):
            MaintenanceService.transition_status(
                order.id, demo_tenant.id, to_status=MaintenanceOrderStatus.READY, changed_by=seller.id
            )
        MaintenanceService.check_warranty(order.id, demo_tenant.id, checked_by=seller.id)
        ready = MaintenanceService.transition_status(
            order.id, demo_tenant.id, to_status=MaintenanceOrderStatus.READY, changed_by=seller.id
        )
    assert ready.warranty_checked is True


def test_mnt11_a_closed_order_cannot_be_closed_twice(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-11. The second close must not issue a second invoice or receipt."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.close_and_collect(order.id, demo_tenant.id, cashier_id=seller.id, payment_mode="cash")


def test_mnt12_cash_difference_below_one_posts_to_the_maintenance_account(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-12. A rounding excess is drawer money, not customer credit."""

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    closed, receipt, invoice = _close(app, demo_tenant, order, seller, amount_received=Decimal("50.5"))
    assert Decimal(str(receipt.amount)) == Decimal("50")
    assert Decimal(str(invoice.balance_due)) == Decimal("0")
    assert Decimal(str(ledger.balance("6560", demo_tenant.id))) != Decimal("0")


def test_mnt13_maintenance_postings_are_tenant_isolated(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-13. Tenant B's books never carry tenant A's workshop entry."""
    from models import GLJournalEntry
    from tests.factories import TenantFactory

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    other = TenantFactory(name=f"MNT Other {uuid.uuid4().hex[:8]}")
    db_session.commit()
    assert GLJournalEntry.query.filter_by(tenant_id=other.id).count() == 0
    assert GLJournalEntry.query.filter_by(tenant_id=demo_tenant.id).count() > 0


def test_mnt14_returning_a_part_restores_shelf_and_valuation(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-14. The part goes back on the shelf at its cost, and GL follows."""
    from models import ProductWarehouseCost
    from services.maintenance_order_service import MaintenanceService
    from services.stock_service import StockService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    warehouse = stocked_product["warehouse"]
    order, part_line, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    stock_after_close = Decimal(str(StockService.get_product_stock(product.id, warehouse_id=warehouse.id)))
    pwc_after_close = Decimal(
        str(
            ProductWarehouseCost.query.filter_by(
                tenant_id=demo_tenant.id, product_id=product.id, warehouse_id=warehouse.id
            )
            .first()
            .total_quantity
        )
    )
    inv_before = Decimal(str(ledger.balance("1140", demo_tenant.id)))
    with _scope(app, demo_tenant):
        MaintenanceService.create_return(
            order.id,
            demo_tenant.id,
            returned_by=seller.id,
            reason="probe",
            quantities={f"return_qty_{part_line.id}": Decimal("1")},
        )
        db_session.flush()
    stock_after_return = Decimal(str(StockService.get_product_stock(product.id, warehouse_id=warehouse.id)))
    pwc_after_return = Decimal(
        str(
            ProductWarehouseCost.query.filter_by(
                tenant_id=demo_tenant.id, product_id=product.id, warehouse_id=warehouse.id
            )
            .first()
            .total_quantity
        )
    )
    inv_after = Decimal(str(ledger.balance("1140", demo_tenant.id)))
    assert stock_after_return == stock_after_close + Decimal("1")
    assert pwc_after_return == pwc_after_close + Decimal("1")
    assert (inv_after - inv_before) == Decimal("10")


def test_mnt15_returning_a_service_reverses_its_revenue(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-15. A service credit note takes the revenue and the AR back."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, service_line = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller, service=True)
    _to_ready(app, demo_tenant, order, seller)
    closed, _, invoice = _close(app, demo_tenant, order, seller)
    revenue_before = Decimal(str(ledger.balance("4119", demo_tenant.id)))
    ar_before = Decimal(str(ledger.balance("1134", demo_tenant.id)))
    with _scope(app, demo_tenant):
        ret = MaintenanceService.create_return(
            order.id,
            demo_tenant.id,
            returned_by=seller.id,
            reason="probe",
            quantities={f"return_service_qty_{service_line.id}": Decimal("1")},
        )
        db_session.flush()
    revenue_after = Decimal(str(ledger.balance("4119", demo_tenant.id)))
    ar_after = Decimal(str(ledger.balance("1134", demo_tenant.id)))
    assert ret.total_value > 0
    assert (revenue_after - revenue_before) == ret.total_value
    assert (ar_after - ar_before) == -ret.total_value


def test_mnt16_a_closed_order_refuses_new_lines(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-16. No part may be added after the invoice exists."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=product.id,
            quantity=Decimal("1"),
            unit_price=Decimal("25"),
            warehouse_id=demo_warehouse.id,
            actor_id=seller.id,
        )


def test_mnt17_a_discount_without_authority_is_refused(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-17. The discount gate is about the actor, not the number."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=product.id,
            quantity=Decimal("1"),
            unit_price=Decimal("25"),
            discount_percent=Decimal("10"),
            warehouse_id=demo_warehouse.id,
            actor_id=seller.id,
        )


def test_mnt18_an_authorized_override_can_exceed_the_discount_limit(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-18. The override permission is what lifts the tenant cap."""
    from services.maintenance_order_service import MaintenanceService

    manager = _actor(
        db_session,
        demo_tenant,
        demo_branch,
        slug="mnt-manager",
        permissions=["maintenance_discount", "maintenance_override_discount"],
    )
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, manager)
    with _scope(app, demo_tenant):
        line = MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=product.id,
            quantity=Decimal("1"),
            unit_price=Decimal("25"),
            discount_percent=Decimal("20"),
            warehouse_id=demo_warehouse.id,
            actor_id=manager.id,
        )
        db_session.flush()
    assert Decimal(str(line.discount_percent)) == Decimal("20")


# --------------------------- collection, authority and reporting ---------------------------
def test_mnt19_cancelling_refunds_the_held_deposit(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-19. The deposit liability is returned, not stranded."""
    from models import MaintenanceOrderStatus, MaintenanceReceipt
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    with _scope(app, demo_tenant):
        MaintenanceService.collect_deposit(order.id, demo_tenant.id, cashier_id=seller.id, amount=Decimal("20"))
        MaintenanceService.transition_status(
            order.id,
            demo_tenant.id,
            to_status=MaintenanceOrderStatus.CANCELLED,
            changed_by=seller.id,
            allow_cancel=True,
            settle_deposit=True,
        )
        db_session.flush()
    receipt = MaintenanceReceipt.query.filter_by(order_id=order.id, tenant_id=demo_tenant.id).first()
    assert receipt.is_refund is True
    assert Decimal(str(ledger.balance("2171", demo_tenant.id))) == Decimal("0.0")
    assert Decimal(str(customer.balance)) == Decimal("0")


def test_mnt20_card_collection_does_not_touch_the_cash_drawer(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-20. Card money lands in the card account, not in cash."""
    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    cash_before = Decimal(str(ledger.balance(f"1110-B{demo_branch.id}", demo_tenant.id)))
    closed, receipt, invoice = _close(app, demo_tenant, order, seller, payment_mode="card")
    assert receipt.payment_mode == "card"
    assert Decimal(str(invoice.balance_due)) == Decimal("0")
    assert Decimal(str(ledger.balance(f"1110-B{demo_branch.id}", demo_tenant.id))) == cash_before


def test_mnt21_an_order_discount_needs_the_discount_permission(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-21. An order-level discount is as sensitive as a line discount."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.set_order_discount(
            order.id,
            demo_tenant.id,
            actor_id=seller.id,
            discount_percent=Decimal("10"),
            discount_value=Decimal("0"),
            discount_mode="percent",
        )


def test_mnt22_an_authorized_order_discount_reduces_the_total(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-22. The discount is allocated over the lines and lowers the invoice."""
    from services.maintenance_order_service import MaintenanceService

    manager = _actor(db_session, demo_tenant, demo_branch, slug="mnt-discount", permissions=["maintenance_discount"])
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        manager,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    before = Decimal(str(order.total_amount))
    with _scope(app, demo_tenant):
        updated = MaintenanceService.set_order_discount(
            order.id,
            demo_tenant.id,
            actor_id=manager.id,
            discount_percent=Decimal("10"),
            discount_value=Decimal("0"),
            discount_mode="percent",
        )
        db_session.flush()
    assert Decimal(str(updated.total_amount)) < before
    assert Decimal(str(updated.discount_total_percent)) == Decimal("10")


def test_mnt23_a_price_override_needs_the_override_permission(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-23. Changing the shelf price is an override, not a normal sale."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    overrider = _actor(
        db_session, demo_tenant, demo_branch, slug="mnt-override", permissions=["maintenance_override_discount"]
    )
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=product.id,
            quantity=Decimal("1"),
            unit_price=Decimal("30"),
            warehouse_id=demo_warehouse.id,
            actor_id=seller.id,
        )
    with _scope(app, demo_tenant):
        line = MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=product.id,
            quantity=Decimal("1"),
            unit_price=Decimal("30"),
            warehouse_id=demo_warehouse.id,
            actor_id=overrider.id,
        )
        db_session.flush()
    assert Decimal(str(line.unit_price)) == Decimal("30")


def test_mnt24_the_status_log_records_every_transition(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-24. The audit trail is the order's history, not just its current state."""
    from models import MaintenanceOrderStatusLog

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    logs = (
        MaintenanceOrderStatusLog.query.filter_by(order_id=order.id, tenant_id=demo_tenant.id)
        .order_by(MaintenanceOrderStatusLog.id)
        .all()
    )
    assert len(logs) >= 5  # received + 3 transitions + close
    assert [log.to_status for log in logs][0] == "received"
    assert [log.to_status for log in logs][-1] == "closed"


def test_mnt25_the_margin_report_reads_the_closed_order(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-25. Revenue, parts cost and margin come from the posted documents."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    closed, _, invoice = _close(app, demo_tenant, order, seller)
    report = MaintenanceService.get_margin_report(demo_tenant.id)
    assert report["order_count"] == 1
    row = report["orders"][0]
    assert row["order_number"] == closed.order_number
    assert row["revenue"] == Decimal(str(invoice.taxable_amount))
    assert row["parts_cost"] == Decimal("20")
    assert row["margin"] == row["revenue"] - row["parts_cost"] - row["labour_cost"]


def test_mnt26_the_engineer_report_groups_the_assigned_work(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-26. The technician assigned to the order is the one the report counts."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    with _scope(app, demo_tenant):
        MaintenanceService.assign_technicians(
            order.id, demo_tenant.id, engineer_id=seller.id, service_advisor_id=None, assigned_by=seller.id
        )
        db_session.flush()
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    report = MaintenanceService.get_engineer_report(demo_tenant.id)
    assert seller.full_name in str(report)


def test_mnt27_archiving_a_receipt_does_not_reverse_its_gl(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-27. Archive hides the document; it never unposts the money."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    closed, receipt, invoice = _close(app, demo_tenant, order, seller)
    ar_before = Decimal(str(ledger.balance("1134", demo_tenant.id)))
    with _scope(app, demo_tenant):
        MaintenanceService.archive_entity(
            order.id, demo_tenant.id, kind="receipt", entity_id=receipt.id, archived_by=seller.id
        )
        db_session.flush()
    assert receipt.is_archived is True
    assert Decimal(str(ledger.balance("1134", demo_tenant.id))) == ar_before


# --------------------------- refusals and atomicity ---------------------------
def test_mnt28_a_zero_value_order_cannot_be_closed(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-28. There is no invoice to issue for nothing."""
    from models import MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant):
        for status in (
            MaintenanceOrderStatus.DIAGNOSIS,
            MaintenanceOrderStatus.IN_PROGRESS,
            MaintenanceOrderStatus.READY,
        ):
            MaintenanceService.transition_status(order.id, demo_tenant.id, to_status=status, changed_by=seller.id)
        with pytest.raises(ValueError):
            MaintenanceService.close_and_collect(order.id, demo_tenant.id, cashier_id=seller.id, payment_mode="cash")


def test_mnt29_a_part_beyond_stock_refuses_the_whole_close(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-29. The shelf guard fires at close and no invoice is left behind."""
    from models import MaintenanceInvoice
    from services.stock_service import StockService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    warehouse = stocked_product["warehouse"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 500, "price": 25},
    )
    stock_before = Decimal(str(StockService.get_product_stock(product.id, warehouse_id=warehouse.id)))
    _to_ready(app, demo_tenant, order, seller)
    db_session.commit()
    with pytest.raises(ValueError):
        # Same boundary the route provides: the failed close rolls back.
        with db_session.begin_nested():
            _close(app, demo_tenant, order, seller)
    db_session.expire_all()
    assert Decimal(str(StockService.get_product_stock(product.id, warehouse_id=warehouse.id))) == stock_before
    assert MaintenanceInvoice.query.filter_by(order_id=order.id, tenant_id=demo_tenant.id).count() == 0


def test_mnt30_a_third_part_return_after_the_full_two_is_refused(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-30. Cumulative returns never exceed what was consumed."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, part_line, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    key = f"return_qty_{part_line.id}"
    with _scope(app, demo_tenant):
        MaintenanceService.create_return(
            order.id, demo_tenant.id, returned_by=seller.id, reason="r1", quantities={key: Decimal("1")}
        )
        MaintenanceService.create_return(
            order.id, demo_tenant.id, returned_by=seller.id, reason="r2", quantities={key: Decimal("1")}
        )
        with pytest.raises(ValueError):
            MaintenanceService.create_return(
                order.id, demo_tenant.id, returned_by=seller.id, reason="r3", quantities={key: Decimal("1")}
            )


def test_mnt31_a_cancelled_order_refuses_new_lines(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-31. A cancelled job cannot be reopened by adding a part."""
    from models import MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant):
        MaintenanceService.transition_status(
            order.id,
            demo_tenant.id,
            to_status=MaintenanceOrderStatus.CANCELLED,
            changed_by=seller.id,
            allow_cancel=True,
        )
        with pytest.raises(ValueError):
            MaintenanceService.add_line(
                order.id,
                demo_tenant.id,
                product_id=product.id,
                quantity=Decimal("1"),
                unit_price=Decimal("25"),
                warehouse_id=demo_warehouse.id,
                actor_id=seller.id,
            )


def test_mnt32_an_archived_order_cannot_be_closed(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-32. Archive is withdrawn from the working flow."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    with _scope(app, demo_tenant):
        MaintenanceService.archive_entity(
            order.id, demo_tenant.id, kind="order", entity_id=order.id, archived_by=seller.id
        )
        with pytest.raises(ValueError):
            MaintenanceService.close_and_collect(order.id, demo_tenant.id, cashier_id=seller.id, payment_mode="cash")


def test_mnt33_a_deposit_above_the_priced_total_is_refused(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-33. A deposit cannot exceed the job it is held against."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.collect_deposit(order.id, demo_tenant.id, cashier_id=seller.id, amount=Decimal("60"))


def test_mnt34_documents_are_numbered_uniquely(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-34. Two orders never share the same document number."""

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    first, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    second, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    assert first.order_number != second.order_number
    _to_ready(app, demo_tenant, first, seller)
    _to_ready(app, demo_tenant, second, seller)
    _, _, invoice_first = _close(app, demo_tenant, first, seller)
    _, _, invoice_second = _close(app, demo_tenant, second, seller)
    assert invoice_first.invoice_number != invoice_second.invoice_number


# --------------------------- reports, tax, currency and documents ---------------------------
def test_mnt35_the_maintenance_chart_accounts_exist(db_session, demo_tenant):
    """MNT-35. The sub-ledger's accounts are part of every tenant's chart."""
    from models import GLAccount

    codes = {row.code for row in GLAccount.query.filter_by(tenant_id=demo_tenant.id).all()}
    assert {"1134", "4119", "5119", "2171"} <= codes


def test_mnt36_the_customer_statement_carries_the_maintenance_documents(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-36. The customer has one balance: the workshop invoice and receipt are in it."""
    from services.customer_statement_service import CustomerStatementService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _, receipt, invoice = _close(app, demo_tenant, order, seller)
    statement = CustomerStatementService.build_statement_context(
        record_id=customer.id,
        date_from=None,
        date_to=None,
        transaction_type="all",
        default_currency="AED",
        tenant_id=demo_tenant.id,
        branch_id=None,
    )
    references = {row["reference"] for row in statement["transactions"]}
    assert invoice.invoice_number in references
    assert receipt.receipt_number in references


def test_mnt37_the_revenue_report_totals_the_invoice(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-37. Gross, tax, paid and due are the posted invoice's own numbers."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _, _, invoice = _close(app, demo_tenant, order, seller)
    report = MaintenanceService.get_revenue_report(demo_tenant.id, date_from=None, date_to=None)
    assert report["invoice_count"] == 1
    assert report["total_gross"] == Decimal(str(invoice.total_amount))
    assert report["total_tax"] == Decimal(str(invoice.tax_amount))
    assert report["total_paid"] == Decimal(str(invoice.paid_amount))
    assert report["total_due"] == Decimal("0")


def test_mnt38_the_parts_report_lists_the_issued_part(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-38. The report is built from the order lines that were actually issued."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    report = MaintenanceService.get_parts_report(demo_tenant.id)
    assert report["line_count"] == 1
    assert report["total_quantity"] == Decimal("2")
    assert report["total_cost"] == Decimal("20")
    assert report["parts"][0]["product_id"] == product.id
    assert report["parts"][0]["order_numbers"] == [order.order_number]


def test_mnt39_the_warranty_check_appends_an_audit_row(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-39. The warranty decision is evidence, not a mutable field."""
    from models import MaintenanceWarrantyAudit
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    with _scope(app, demo_tenant):
        checked = MaintenanceService.check_warranty(order.id, demo_tenant.id, checked_by=seller.id)
        db_session.flush()
    assert checked.warranty_checked is True
    audits = MaintenanceWarrantyAudit.query.filter_by(maintenance_order_id=order.id, tenant_id=demo_tenant.id).all()
    assert len(audits) == 1 and audits[0].action == "checked"


def test_mnt40_a_closed_order_refuses_technician_assignment(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-40. Assignment is part of the open job, not the archival record."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.assign_technicians(
            order.id, demo_tenant.id, engineer_id=seller.id, service_advisor_id=None, assigned_by=seller.id
        )


def test_mnt41_tax_enabled_order_posts_output_vat(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-41. The statutory rate is applied by the server, and posted."""

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    demo_tenant.enable_tax = True
    demo_tenant.default_tax_rate = Decimal("5")
    db_session.flush()
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _, receipt, invoice = _close(app, demo_tenant, order, seller)
    assert Decimal(str(invoice.tax_amount)) == Decimal("2.500")
    assert Decimal(str(invoice.total_amount)) == Decimal("52.500")
    assert Decimal(str(receipt.amount)) == Decimal("52.500")
    assert Decimal(str(ledger.balance("2121", demo_tenant.id))) == Decimal("-2.5")


def test_mnt42_a_foreign_currency_order_posts_in_base(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-42. Revenue and cash land in the base currency at the order's rate."""

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
        currency="USD",
        exchange_rate=Decimal("3.75"),
    )
    _to_ready(app, demo_tenant, order, seller)
    _, _, invoice = _close(app, demo_tenant, order, seller)
    assert invoice.currency == "USD"
    assert Decimal(str(invoice.amount_aed)) == Decimal("187.500")
    assert Decimal(str(ledger.balance(f"1110-B{demo_branch.id}", demo_tenant.id))) == Decimal("187.5")
    assert Decimal(str(ledger.balance("4119", demo_tenant.id))) == Decimal("-187.5")


def test_mnt43_cancelling_an_unpriced_order_posts_nothing(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-43. A cancelled reception has no ledger footprint."""
    from models import GLJournalEntry, MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant):
        cancelled = MaintenanceService.transition_status(
            order.id,
            demo_tenant.id,
            to_status=MaintenanceOrderStatus.CANCELLED,
            changed_by=seller.id,
            allow_cancel=True,
        )
        db_session.flush()
    assert cancelled.status == MaintenanceOrderStatus.CANCELLED
    assert GLJournalEntry.query.filter_by(tenant_id=demo_tenant.id, reference_id=order.id).count() == 0


def test_mnt44_returning_a_part_writes_cost_history(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-44. Every valuation change leaves an immutable history row."""

    from models import ProductCostHistory
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, part_line, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    from sqlalchemy import func

    max_id = db_session.query(func.max(ProductCostHistory.id)).scalar() or 0
    with _scope(app, demo_tenant):
        MaintenanceService.create_return(
            order.id,
            demo_tenant.id,
            returned_by=seller.id,
            reason="probe",
            quantities={f"return_qty_{part_line.id}": Decimal("1")},
        )
        db_session.flush()
    rows = ProductCostHistory.query.filter(
        ProductCostHistory.id > max_id, ProductCostHistory.product_id == product.id
    ).all()
    assert rows, "the parts return wrote no cost history"
    assert any(Decimal(str(row.quantity_change)) > 0 for row in rows)


def test_mnt45_the_invoice_gets_its_einvoice_artifact(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-45. A maintenance invoice is a sale for the tax authority."""
    from models import EInvoice

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _, _, invoice = _close(app, demo_tenant, order, seller)
    artifact = EInvoice.query.filter_by(maintenance_invoice_id=invoice.id).first()
    assert artifact is not None
    assert artifact.tenant_id == demo_tenant.id
    assert artifact.xml_payload


def test_mnt46_account_mode_moves_no_cash(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-46. On account there is a receivable, not a receipt."""
    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    cash_before = Decimal(str(ledger.balance(f"1110-B{demo_branch.id}", demo_tenant.id)))
    _, receipt, invoice = _close(app, demo_tenant, order, seller, payment_mode="account")
    assert receipt is None
    assert Decimal(str(ledger.balance(f"1110-B{demo_branch.id}", demo_tenant.id))) == cash_before
    assert Decimal(str(invoice.balance_due)) == Decimal(str(invoice.total_amount))


# --------------------------- totals, settings and tenant guards ---------------------------
def test_mnt47_parts_and_services_add_up_in_the_invoice(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-47. One invoice carries both kinds of line, and the totals are their sum."""
    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, part_line, service_line = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
        service=True,
    )
    expected = Decimal(str(part_line.line_total)) + Decimal(str(service_line.line_total))
    assert Decimal(str(order.subtotal)) == expected
    _to_ready(app, demo_tenant, order, seller)
    _, _, invoice = _close(app, demo_tenant, order, seller)
    assert Decimal(str(invoice.total_amount)) == expected


def test_mnt48_a_line_discount_reduces_the_totals(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-48. The discounted line, not the list price, is what is invoiced."""
    from services.maintenance_order_service import MaintenanceService

    manager = _actor(db_session, demo_tenant, demo_branch, slug="mnt-line-disc", permissions=["maintenance_discount"])
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, manager)
    with _scope(app, demo_tenant):
        line = MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=product.id,
            quantity=Decimal("2"),
            unit_price=Decimal("25"),
            discount_percent=Decimal("10"),
            warehouse_id=demo_warehouse.id,
            actor_id=manager.id,
        )
        db_session.flush()
    assert Decimal(str(line.line_total)) == Decimal("45.000")
    assert Decimal(str(order.subtotal)) == Decimal("45.000")


def test_mnt49_an_order_discount_is_reversed_proportionally_on_return(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-49. A returned line gives back the discounted share it actually carried."""
    from services.maintenance_order_service import MaintenanceService

    manager = _actor(db_session, demo_tenant, demo_branch, slug="mnt-odisc", permissions=["maintenance_discount"])
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, part_line, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        manager,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    with _scope(app, demo_tenant):
        MaintenanceService.set_order_discount(
            order.id,
            demo_tenant.id,
            actor_id=manager.id,
            discount_percent=Decimal("10"),
            discount_value=Decimal("0"),
            discount_mode="percent",
        )
        db_session.flush()
    assert Decimal(str(order.total_amount)) == Decimal("45.000")
    _to_ready(app, demo_tenant, order, manager)
    _close(app, demo_tenant, order, manager)
    with _scope(app, demo_tenant):
        ret = MaintenanceService.create_return(
            order.id,
            demo_tenant.id,
            returned_by=manager.id,
            reason="probe",
            quantities={f"return_qty_{part_line.id}": Decimal("1")},
        )
        db_session.flush()
    # Half of the two-unit discounted line: 22.500, not the list 25.
    assert Decimal(str(ret.total_value)) == Decimal("22.500")


def test_mnt50_prices_include_vat_extracts_the_tax(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product, ledger
):
    """MNT-50. A gross price stays gross; the tax is the slice inside it."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    demo_tenant.enable_tax = True
    demo_tenant.default_tax_rate = Decimal("5")
    db_session.flush()
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    with _scope(app, demo_tenant):
        order.prices_include_vat = True
        MaintenanceService._recalculate_order_totals(order)
        db_session.flush()
    assert Decimal(str(order.total_amount)) == Decimal("50.000")
    assert Decimal(str(order.tax_amount)) == Decimal("2.381")
    assert Decimal(str(order.taxable_amount)) == Decimal("47.619")
    _to_ready(app, demo_tenant, order, seller)
    _, receipt, invoice = _close(app, demo_tenant, order, seller)
    assert Decimal(str(invoice.total_amount)) == Decimal("50.000")
    assert Decimal(str(receipt.amount)) == Decimal("50.000")


def test_mnt51_settings_are_ensured_once(db_session, demo_tenant):
    """MNT-51. The settings row is a singleton per tenant."""
    from models import MaintenanceSetting
    from services.maintenance_order_service import MaintenanceService

    first = MaintenanceService.ensure_settings(demo_tenant.id)
    second = MaintenanceService.ensure_settings(demo_tenant.id)
    assert first.id == second.id
    assert MaintenanceSetting.query.filter_by(tenant_id=demo_tenant.id).count() == 1


def test_mnt52_service_templates_are_ensured_once(db_session, demo_tenant):
    """MNT-52. Re-running the seed does not duplicate the templates."""
    from models import MaintenanceServiceTemplate
    from services.maintenance_order_service import MaintenanceService

    first = MaintenanceService.ensure_default_service_templates(demo_tenant.id)
    count_one = MaintenanceServiceTemplate.query.filter_by(tenant_id=demo_tenant.id).count()
    MaintenanceService.ensure_default_service_templates(demo_tenant.id)
    count_two = MaintenanceServiceTemplate.query.filter_by(tenant_id=demo_tenant.id).count()
    assert count_one == count_two, "the seed duplicated the templates"
    assert len(first) == count_one


def test_mnt53_a_foreign_tenant_warehouse_is_refused(app, db_session, demo_tenant, demo_branch):
    """MNT-53. A reception cannot point at another tenant's shelf."""
    from services.maintenance_order_service import MaintenanceService
    from tests.factories import TenantFactory, WarehouseFactory

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    other = TenantFactory(name=f"MNT Foreign {uuid.uuid4().hex[:8]}")
    foreign_warehouse = WarehouseFactory(tenant=other)
    db_session.commit()
    with pytest.raises(ValueError):
        MaintenanceService.create_order(
            demo_tenant.id,
            branch_id=demo_branch.id,
            warehouse_id=foreign_warehouse.id,
            customer_id=customer.id,
            customer_name=customer.name,
            customer_phone=None,
            device_brand="X",
            device_model="Y",
            device_serial_number=None,
            device_imei=None,
            device_plate=None,
            device_km=None,
            device_fault_description="probe",
            received_by=seller.id,
            currency="AED",
            exchange_rate=Decimal("1"),
        )


def test_mnt54_a_foreign_tenant_customer_is_refused(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-54. The customer of the job must belong to the job's tenant."""
    from services.maintenance_order_service import MaintenanceService
    from tests.factories import TenantFactory

    seller = _actor(db_session, demo_tenant, demo_branch)
    other = TenantFactory(name=f"MNT Foreign {uuid.uuid4().hex[:8]}")
    db_session.commit()
    foreign_customer = _customer(db_session, other)
    with pytest.raises(ValueError):
        MaintenanceService.create_order(
            demo_tenant.id,
            branch_id=demo_branch.id,
            warehouse_id=demo_warehouse.id,
            customer_id=foreign_customer.id,
            customer_name=foreign_customer.name,
            customer_phone=None,
            device_brand="X",
            device_model="Y",
            device_serial_number=None,
            device_imei=None,
            device_plate=None,
            device_km=None,
            device_fault_description="probe",
            received_by=seller.id,
            currency="AED",
            exchange_rate=Decimal("1"),
        )


def test_mnt55_a_zero_quantity_part_is_refused(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-55. A line of nothing is not a line."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=product.id,
            quantity=Decimal("0"),
            unit_price=Decimal("25"),
            warehouse_id=demo_warehouse.id,
            actor_id=seller.id,
        )


def test_mnt56_a_foreign_tenant_technician_is_refused(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-56. Assignment stays inside the tenant."""
    from services.maintenance_order_service import MaintenanceService
    from tests.factories import BranchFactory, TenantFactory

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    other = TenantFactory(name=f"MNT Foreign {uuid.uuid4().hex[:8]}")
    from utils.tenanting import without_tenant_scope

    with without_tenant_scope():
        other_branch = BranchFactory(tenant=other)
        db_session.commit()
        foreign_user = _actor(db_session, other, other_branch, slug="mnt-foreign-tech")
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.assign_technicians(
            order.id, demo_tenant.id, engineer_id=foreign_user.id, service_advisor_id=None, assigned_by=seller.id
        )


# --------------------------- transitions, deposits and archives ---------------------------
def test_mnt57_an_order_can_be_held_and_resumed(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-57. ON_HOLD is a pause, not a terminal state."""
    from models import MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant):
        for status in (MaintenanceOrderStatus.DIAGNOSIS, MaintenanceOrderStatus.IN_PROGRESS):
            MaintenanceService.transition_status(order.id, demo_tenant.id, to_status=status, changed_by=seller.id)
        held = MaintenanceService.transition_status(
            order.id, demo_tenant.id, to_status=MaintenanceOrderStatus.ON_HOLD, changed_by=seller.id
        )
        assert held.status == MaintenanceOrderStatus.ON_HOLD
        resumed = MaintenanceService.transition_status(
            order.id, demo_tenant.id, to_status=MaintenanceOrderStatus.IN_PROGRESS, changed_by=seller.id
        )
    assert resumed.status == MaintenanceOrderStatus.IN_PROGRESS


def test_mnt58_a_closed_order_has_no_transition(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-58. Closing is terminal; nothing reopens it through the status screen."""
    from models import MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.transition_status(
            order.id, demo_tenant.id, to_status=MaintenanceOrderStatus.IN_PROGRESS, changed_by=seller.id
        )


def test_mnt59_a_cancelled_order_refuses_a_return(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-59. Nothing was invoiced, so nothing can be returned."""
    from models import MaintenanceOrderStatus
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant):
        MaintenanceService.transition_status(
            order.id,
            demo_tenant.id,
            to_status=MaintenanceOrderStatus.CANCELLED,
            changed_by=seller.id,
            allow_cancel=True,
        )
        with pytest.raises(ValueError):
            MaintenanceService.create_return(
                order.id,
                demo_tenant.id,
                returned_by=seller.id,
                reason="probe",
                quantities={"return_qty_1": Decimal("1")},
            )


def test_mnt60_a_zero_quantity_return_is_refused(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-60. A return of nothing is not a return."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, part_line, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.create_return(
            order.id,
            demo_tenant.id,
            returned_by=seller.id,
            reason="probe",
            quantities={f"return_qty_{part_line.id}": Decimal("0")},
        )


def test_mnt61_a_return_line_from_another_order_is_ignored(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-61. The line id is validated against the order it is returned from."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    first, first_line, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    second, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, first, seller)
    _to_ready(app, demo_tenant, second, seller)
    _close(app, demo_tenant, first, seller)
    _close(app, demo_tenant, second, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.create_return(
            second.id,
            demo_tenant.id,
            returned_by=seller.id,
            reason="probe",
            quantities={f"return_qty_{first_line.id}": Decimal("1")},
        )


def test_mnt62_a_service_only_order_closes(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-62. Labour without parts is a complete job."""
    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, service_line = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller, service=True)
    _to_ready(app, demo_tenant, order, seller)
    closed, receipt, invoice = _close(app, demo_tenant, order, seller)
    assert closed.invoice is not None
    assert invoice.total_amount == service_line.line_total
    assert receipt is not None


def test_mnt63_the_receipt_keeps_the_order_currency(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-63. The money documents are sequenced and priced in the order's terms."""
    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _, receipt, invoice = _close(app, demo_tenant, order, seller)
    assert receipt.receipt_number.startswith("PT-")
    assert invoice.invoice_number.startswith("MINV-")
    assert receipt.payment_mode == "cash"
    assert invoice.currency == order.currency


def test_mnt64_the_invoice_mirrors_the_order_totals(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-64. The invoice is a snapshot of the order, field by field."""
    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 2, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    closed, _, invoice = _close(app, demo_tenant, order, seller)
    assert Decimal(str(invoice.subtotal)) == Decimal(str(closed.subtotal))
    assert Decimal(str(invoice.tax_amount)) == Decimal(str(closed.tax_amount))
    assert Decimal(str(invoice.taxable_amount)) == Decimal(str(closed.taxable_amount))
    assert Decimal(str(invoice.total_amount)) == Decimal(str(closed.total_amount))
    assert invoice.order_id == closed.id


def test_mnt65_a_deposit_receipt_is_linked_and_flagged(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-65. A deposit is a receipt of the order, held as a deposit."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant):
        receipt = MaintenanceService.collect_deposit(
            order.id, demo_tenant.id, cashier_id=seller.id, amount=Decimal("15")
        )
        db_session.flush()
    assert receipt.is_deposit is True
    assert receipt.order_id == order.id
    assert Decimal(str(receipt.amount)) == Decimal("15")


def test_mnt66_a_deposit_credits_the_customer_balance(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-66. The customer handed money over: their credit is real."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant):
        MaintenanceService.collect_deposit(order.id, demo_tenant.id, cashier_id=seller.id, amount=Decimal("15"))
        db_session.flush()
    assert Decimal(str(customer.balance)) == Decimal("15")


def test_mnt67_a_closed_order_refuses_a_new_deposit(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-67. No deposit after the job is invoiced."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    _to_ready(app, demo_tenant, order, seller)
    _close(app, demo_tenant, order, seller)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.collect_deposit(order.id, demo_tenant.id, cashier_id=seller.id, amount=Decimal("10"))


def test_mnt68_a_negative_discount_is_refused(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-68. A discount cannot become a surcharge."""
    from services.maintenance_order_service import MaintenanceService

    manager = _actor(db_session, demo_tenant, demo_branch, slug="mnt-neg", permissions=["maintenance_discount"])
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, manager)
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=product.id,
            quantity=Decimal("1"),
            unit_price=Decimal("25"),
            discount_percent=Decimal("-5"),
            warehouse_id=demo_warehouse.id,
            actor_id=manager.id,
        )


def test_mnt69_a_service_discount_obeys_the_same_cap(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-69. The service discount is authorised like the parts one."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch, slug="mnt-svc-disc", permissions=["maintenance_discount"])
    overrider = _actor(
        db_session,
        demo_tenant,
        demo_branch,
        slug="mnt-svc-over",
        permissions=["maintenance_discount", "maintenance_override_discount"],
    )
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    templates = MaintenanceService.ensure_default_service_templates(demo_tenant.id)
    template = templates[0]
    with _scope(app, demo_tenant), pytest.raises(ValueError):
        MaintenanceService.add_service_line(
            order.id,
            demo_tenant.id,
            service_code=template.service_code,
            service_name=template.name,
            service_name_ar=template.name_ar,
            service_category=template.service_category,
            unit_price=Decimal(str(template.fixed_price)),
            discount_percent=Decimal("20"),
            engineer_id=None,
            actor_id=seller.id,
            tax_rate=None,
        )
    with _scope(app, demo_tenant):
        line = MaintenanceService.add_service_line(
            order.id,
            demo_tenant.id,
            service_code=template.service_code,
            service_name=template.name,
            service_name_ar=template.name_ar,
            service_category=template.service_category,
            unit_price=Decimal(str(template.fixed_price)),
            discount_percent=Decimal("20"),
            engineer_id=None,
            actor_id=overrider.id,
            tax_rate=None,
        )
        db_session.flush()
    assert Decimal(str(line.discount_percent)) == Decimal("20")


def test_mnt70_settings_update_is_read_back(db_session, demo_tenant):
    """MNT-70. A changed cap is persisted and used by the next authorization."""
    from services.maintenance_order_service import MaintenanceService

    MaintenanceService.update_settings(demo_tenant.id, max_discount_percent=Decimal("5"))
    setting = MaintenanceService.ensure_settings(demo_tenant.id)
    assert Decimal(str(setting.max_discount_percent)) == Decimal("5")


def test_mnt71_warranty_colors_come_from_the_settings(db_session, demo_tenant):
    """MNT-71. The badge colours are the tenant's, not a hardcoded palette."""
    from services.maintenance_order_service import MaintenanceService

    colors = MaintenanceService.get_warranty_colors(demo_tenant.id)
    assert set(colors) == {"under_warranty", "expired", "void", "unknown"}
    assert all(str(value).startswith("#") for value in colors.values())


def test_mnt72_archiving_twice_is_refused(app, db_session, demo_tenant, demo_branch, demo_warehouse):
    """MNT-72. Archive is a one-way flag, not a toggle."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    order, _, _ = _open_order(app, demo_tenant, demo_branch, demo_warehouse, customer, seller)
    with _scope(app, demo_tenant):
        MaintenanceService.archive_entity(
            order.id, demo_tenant.id, kind="order", entity_id=order.id, archived_by=seller.id
        )
        with pytest.raises(ValueError):
            MaintenanceService.archive_entity(
                order.id, demo_tenant.id, kind="order", entity_id=order.id, archived_by=seller.id
            )


def test_mnt73_archiving_a_line_recalculates_the_order(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-73. An archived line stops counting in the totals."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, first_line, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    other = _extra_stocked_product(db_session, demo_tenant, demo_warehouse)
    with _scope(app, demo_tenant):
        MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=other.id,
            quantity=Decimal("1"),
            unit_price=Decimal("25"),
            warehouse_id=demo_warehouse.id,
            actor_id=seller.id,
        )
        db_session.flush()
        assert Decimal(str(order.subtotal)) == Decimal("50")
        MaintenanceService.archive_entity(
            order.id, demo_tenant.id, kind="line", entity_id=first_line.id, archived_by=seller.id
        )
        db_session.flush()
    assert Decimal(str(order.subtotal)) == Decimal("25")


def test_mnt74_the_parts_report_excludes_an_archived_line(
    app, db_session, demo_tenant, demo_branch, demo_warehouse, stocked_product
):
    """MNT-74. Archived parts are not "parts used"."""
    from services.maintenance_order_service import MaintenanceService

    seller = _actor(db_session, demo_tenant, demo_branch)
    customer = _customer(db_session, demo_tenant)
    product = stocked_product["product"]
    order, first_line, _ = _open_order(
        app,
        demo_tenant,
        demo_branch,
        demo_warehouse,
        customer,
        seller,
        parts={"product_id": product.id, "qty": 1, "price": 25},
    )
    other = _extra_stocked_product(db_session, demo_tenant, demo_warehouse)
    with _scope(app, demo_tenant):
        MaintenanceService.add_line(
            order.id,
            demo_tenant.id,
            product_id=other.id,
            quantity=Decimal("1"),
            unit_price=Decimal("25"),
            warehouse_id=demo_warehouse.id,
            actor_id=seller.id,
        )
        db_session.flush()
    _to_ready(app, demo_tenant, order, seller)
    # On account, so the order still has an open balance and the line may be
    # archived after it was consumed; a paid order correctly refuses that.
    _close(app, demo_tenant, order, seller, payment_mode="account")
    with _scope(app, demo_tenant):
        MaintenanceService.archive_entity(
            order.id, demo_tenant.id, kind="line", entity_id=first_line.id, archived_by=seller.id
        )
        db_session.flush()
    report = MaintenanceService.get_parts_report(demo_tenant.id)
    assert report["line_count"] == 1
    assert report["total_quantity"] == Decimal("1")


def _extra_stocked_product(db_session, tenant, warehouse):
    """A second product with stock, for orders that need two distinct parts."""
    from services.product_service import ProductService
    from services.stock_service import StockService

    unique = uuid.uuid4().hex[:8]
    product = ProductService.create_product(
        tenant_id=tenant.id,
        name=f"MNT Extra {unique}",
        sku=f"MNTX-{unique}",
        regular_price=Decimal("25"),
        cost_price=Decimal("10"),
    )
    db_session.flush()
    StockService.add_opening_stock(product.id, Decimal("10"), warehouse_id=warehouse.id)
    db_session.flush()
    return product
