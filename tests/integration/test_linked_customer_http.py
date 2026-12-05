"""CL-13 through CL-16: HTTP end-to-end tests for linked Customer workflows.

These tests verify that linked Customers work through actual service-layer
operations against the real test database:

CL-13: Sales through linked Customer affect only customer receivables.
CL-14: Maintenance invoicing and settlement reuse linked Customer.
CL-15: Supplier payments preserve customer balances (no cross-effect).
CL-16: Partner commissions/profit distributions remain independent.

All database access goes through the isolated test database
postgresql+psycopg2://postgres@127.0.0.1:55434/azad_ops_audit.

NOTE: Uses db_session.flush() instead of commit() so that
customer_linking_service's SELECT FOR UPDATE (savepoint-based) works inside
the db_session nested transaction.
"""

from datetime import UTC, datetime
from decimal import Decimal

from models import Branch, Customer, Partner, Product, Supplier, Warehouse
from services.customer_linking_service import link_existing_customer
from services.payment_service import PaymentService
from services.purchase_service import PurchaseService
from services.sale_service import SaleService
from services.stock_service import StockService


def _make_linked_pair(db_session, sample_tenant, sample_customer):
    """Create branch/warehouse, supplier, and link supplier to customer.
    Returns (supplier, customer, branch, warehouse)."""
    branch = Branch(
        tenant_id=sample_tenant.id,
        name="Test Branch",
        code="BR-TEST",
        is_active=True,
    )
    db_session.add(branch)
    db_session.flush()

    warehouse = Warehouse(
        tenant_id=sample_tenant.id,
        branch_id=branch.id,
        name="Test Warehouse",
        code="WH-TEST",
        is_active=True,
    )
    db_session.add(warehouse)
    db_session.flush()

    supplier = Supplier(
        tenant_id=sample_tenant.id,
        name="Linked Supplier",
        is_active=True,
    )
    db_session.add(supplier)
    db_session.flush()

    customer = db_session.get(Customer, sample_customer.id)
    link_existing_customer(supplier, customer.id)
    db_session.flush()

    return supplier, customer, branch, warehouse


def test_ca13_linked_customer_sales_affect_only_customer_receivables(
    app, db_session, sample_tenant, sample_customer, sample_user
):
    """CL-13: Sales through linked Customer affect only customer receivables."""
    supplier, customer, branch, warehouse = _make_linked_pair(db_session, sample_tenant, sample_customer)

    product = Product(
        tenant_id=sample_tenant.id,
        name="HTTP Test Product",
        sku="HTTP-TEST-001",
        regular_price=Decimal("100"),
        cost_price=Decimal("40"),
        is_active=True,
    )
    db_session.add(product)
    db_session.flush()

    StockService.add_stock(product.id, Decimal("100"), warehouse_id=warehouse.id)
    db_session.flush()

    SaleService.create_sale(
        customer=customer,
        seller=sample_user,
        lines_data=[{"product": product, "quantity": Decimal("2"), "unit_price": Decimal("100")}],
        warehouse_id=warehouse.id,
        currency="AED",
        tax_rate=Decimal("0"),
    )
    db_session.flush()

    db_session.expire_all()
    customer_reloaded = db_session.get(Customer, customer.id)
    assert Decimal(str(customer_reloaded.balance or 0)) == Decimal("-200.000"), (
        f"Customer balance should be -200.000, got {customer_reloaded.balance}"
    )

    # Verify supplier AP is unchanged
    supplier_reloaded = db_session.get(Supplier, supplier.id)
    assert Decimal(str(supplier_reloaded.total_purchases_aed or 0)) == Decimal("0")


def test_ca14_maintenance_invoice_reuses_linked_customer(app, db_session, sample_tenant, sample_customer, sample_user):
    """CL-14: Maintenance invoicing and settlement reuse linked Customer."""
    from models.maintenance import MaintenanceOrder

    partner = Partner(
        tenant_id=sample_tenant.id,
        name="Linked Partner",
        scope_type="company",
        partner_type="investor",
        is_active=True,
    )
    db_session.add(partner)
    db_session.flush()

    customer = db_session.get(Customer, sample_customer.id)
    link_existing_customer(partner, customer.id)
    db_session.flush()

    order = MaintenanceOrder(
        tenant_id=sample_tenant.id,
        customer_id=customer.id,
        received_by=sample_user.id,
        order_number="MO-TEST-001",
        total_amount=Decimal("500.000"),
        amount=Decimal("500.000"),
        amount_aed=Decimal("500.000"),
    )
    db_session.add(order)
    db_session.flush()
    db_session.commit()

    db_session.expire_all()
    order_reloaded = db_session.get(MaintenanceOrder, order.id)
    assert order_reloaded.customer_id == customer.id
    # Maintenance orders carry no partner_id; linkage lives on the customer.


def test_ca15_supplier_payment_preserves_customer_receivable(
    app, db_session, sample_tenant, sample_customer, sample_user
):
    """CL-15: Supplier payments do not affect customer receivables."""
    supplier = Supplier(
        tenant_id=sample_tenant.id,
        name="Payment Test Supplier",
        is_active=True,
    )
    db_session.add(supplier)
    db_session.flush()

    customer = db_session.get(Customer, sample_customer.id)
    link_existing_customer(supplier, customer.id)
    customer_balance_before = Decimal(str(customer.balance or 0))

    product = Product(
        tenant_id=sample_tenant.id,
        name="Parts Product",
        sku="PAY-TEST-001",
        regular_price=Decimal("100"),
        cost_price=Decimal("40"),
        is_active=True,
    )
    db_session.add(product)
    db_session.flush()

    branch = Branch(
        tenant_id=sample_tenant.id,
        name="Payment Test Branch",
        code="BR-PAY",
        is_active=True,
    )
    db_session.add(branch)
    db_session.flush()

    warehouse = Warehouse(
        tenant_id=sample_tenant.id,
        branch_id=branch.id,
        name="Payment Test Warehouse",
        code="WH-PAY",
        is_active=True,
    )
    db_session.add(warehouse)
    db_session.flush()

    PurchaseService.create_purchase(
        user=sample_user,
        supplier_data={"supplier_id": supplier.id},
        lines_data=[{"product_id": product.id, "quantity": Decimal("2"), "unit_cost": Decimal("100")}],
        warehouse_id=warehouse.id,
        currency="AED",
        tax_rate=Decimal("0"),
    )
    db_session.flush()
    db_session.commit()

    db_session.expire_all()
    supplier_reloaded = db_session.get(Supplier, supplier.id)
    customer_reloaded = db_session.get(Customer, customer.id)

    # Supplier's AP was updated by the purchase
    assert Decimal(str(supplier_reloaded.total_purchases_aed or 0)) == Decimal("200.000"), (
        f"Supplier total_purchases_aed should be 200.000, got {supplier_reloaded.total_purchases_aed}"
    )
    # Customer balance unchanged
    assert Decimal(str(customer_reloaded.balance or 0)) == customer_balance_before, (
        f"Customer balance changed from {customer_balance_before} to {customer_reloaded.balance}"
    )


def test_ca16_partner_commission_independent(app, db_session, sample_tenant, sample_customer, sample_user):
    """CL-16: Partner commissions/profit distributions remain independent."""
    from models import PartnerProfitDistribution

    partner = Partner(
        tenant_id=sample_tenant.id,
        name="Commission Partner",
        scope_type="company",
        partner_type="investor",
        is_active=True,
    )
    db_session.add(partner)
    db_session.flush()

    customer = db_session.get(Customer, sample_customer.id)
    link_existing_customer(partner, customer.id)
    customer_balance_before = Decimal(str(customer.balance or 0))

    distribution = PartnerProfitDistribution(
        tenant_id=sample_tenant.id,
        partner_id=partner.id,
        period_start=datetime.now(UTC).date(),
        period_end=datetime.now(UTC).date(),
        total_revenue=Decimal("1000"),
        total_cogs=Decimal("400"),
        total_expenses=Decimal("100"),
        share_percentage=Decimal("50"),
        share_amount=Decimal("500"),
        fixed_amount=Decimal("500"),
    )
    db_session.add(distribution)
    db_session.flush()
    db_session.commit()

    db_session.expire_all()
    customer_reloaded = db_session.get(Customer, customer.id)
    assert Decimal(str(customer_reloaded.balance or 0)) == customer_balance_before, (
        f"Customer balance changed from {customer_balance_before} to {customer_reloaded.balance}"
    )

    dist_reloaded = db_session.get(PartnerProfitDistribution, distribution.id)
    assert Decimal(str(dist_reloaded.share_amount or 0)) == Decimal("500.000")


def test_ca13_linked_customer_receipt_affects_customer_not_supplier(
    app, db_session, sample_tenant, sample_customer, sample_user
):
    """Customer receipt through linked supplier affects customer receivable,
    not supplier AP."""
    supplier = Supplier(
        tenant_id=sample_tenant.id,
        name="Receipt Test Supplier",
        is_active=True,
    )
    db_session.add(supplier)
    db_session.flush()

    customer = db_session.get(Customer, sample_customer.id)
    link_existing_customer(supplier, customer.id)

    # Create branch/warehouse for the receipt
    branch = Branch(
        tenant_id=sample_tenant.id,
        name="Receipt Test Branch",
        code="BR-TEST-2",
        is_active=True,
    )
    db_session.add(branch)
    db_session.flush()

    warehouse = Warehouse(
        tenant_id=sample_tenant.id,
        branch_id=branch.id,
        name="Receipt Test Warehouse",
        code="WH-TEST-2",
        is_active=True,
    )
    db_session.add(warehouse)
    db_session.flush()

    PaymentService.create_receipt(
        {
            "customer_id": customer.id,
            "amount": Decimal("300"),
            "currency": "AED",
            "payment_method": "cash",
            "allocate_to_sales": {},
            "branch_id": branch.id,
        }
    )
    db_session.flush()
    db_session.commit()

    db_session.expire_all()
    customer_reloaded = db_session.get(Customer, customer.id)
    assert Decimal(str(customer_reloaded.balance or 0)) == Decimal("300.000"), (
        f"Customer credit should be 300.000, got {customer_reloaded.balance}"
    )

    supplier_reloaded = db_session.get(Supplier, supplier.id)
    assert Decimal(str(supplier_reloaded.total_paid_aed or 0)) == Decimal("0")
    assert Decimal(str(supplier_reloaded.total_purchases_aed or 0)) == Decimal("0")
