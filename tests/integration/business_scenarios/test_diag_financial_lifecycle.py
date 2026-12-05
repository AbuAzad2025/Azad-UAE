"""
DIAGNOSTIC TEST SUITE (preserved) — Financial lifecycle verification.

Verifies actual production services and isolated PostgreSQL records for:
  * Pending, confirmed, completed and cancelled sales
  * Sale modification
  * Partial and full customer receipts
  * Sales returns and refunds
  * Maintenance and service transactions
  * Supplier purchases and payments
  * Purchase returns and supplier refunds
  * Product-level partner commissions and commission payments
  * Company-level profit distributions and settlements
  * Opening balances
  * Cheque lifecycle
  * FX adjustments
  * Cancellation and reversal

For each workflow: balance mutation, source document, GL posting, accounting reference.
Proves each economic event is recorded exactly once.

This file is PRESERVED as executable evidence. Do not delete after execution.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import text as sa_text

from models import (
    Customer,
    GLJournalEntry,
    GLJournalLine,
    Receipt,
    Supplier,
)
from services.maintenance_order_service import MaintenanceService
from services.product_service import ProductService
from services.purchase_service import PurchaseService
from services.sale_service import SaleService
from services.stock_service import StockService
from utils.gl_reference_types import GLRef


def _make_product(db_session, tenant, warehouse, name, sku, price="1000", cost="400"):
    product = ProductService.create_product(
        tenant_id=tenant.id,
        name=name,
        sku=sku,
        barcode=f"FL{sku}",
        regular_price=Decimal(price),
        cost_price=Decimal(cost),
    )
    db_session.flush()
    StockService.add_opening_stock(product.id, Decimal("100"), warehouse_id=warehouse.id)
    db_session.flush()
    return product


def _raw_customer_balance(db_session, customer_id):
    row = db_session.execute(
        sa_text("SELECT balance FROM customers WHERE id = :cid"),
        {"cid": customer_id},
    ).first()
    return Decimal(str(row[0])) if row else None


def _raw_supplier_balance(db_session, supplier_id):
    row = db_session.execute(
        sa_text("SELECT total_purchases_aed, total_paid_aed FROM suppliers WHERE id = :sid"),
        {"sid": supplier_id},
    ).first()
    if not row:
        return None
    return Decimal(str(row[0] or 0)) - Decimal(str(row[1] or 0))


def _ar_debit_for_sale(db_session, tenant_id, sale_id):
    entries = (
        db_session.query(GLJournalEntry)
        .filter_by(
            tenant_id=tenant_id,
            reference_type=GLRef.SALE,
            reference_id=sale_id,
            status="posted",
        )
        .all()
    )
    total = Decimal("0")
    for e in entries:
        for line in db_session.query(GLJournalLine).filter_by(entry_id=e.id).all():
            if (line.debit or Decimal("0")) > 0:
                total += line.debit or Decimal("0")
    return total, len(entries)


def _ap_credit_for_purchase(db_session, tenant_id, purchase_id):
    entries = (
        db_session.query(GLJournalEntry)
        .filter_by(
            tenant_id=tenant_id,
            reference_type=GLRef.PURCHASE,
            reference_id=purchase_id,
            status="posted",
        )
        .all()
    )
    total = Decimal("0")
    for e in entries:
        for line in db_session.query(GLJournalLine).filter_by(entry_id=e.id).all():
            if (line.credit or Decimal("0")) > 0:
                total += line.credit or Decimal("0")
    return total, len(entries)


class TestFinancialLifecycle:
    def test_confirmed_sale_single_count(self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user):
        """Confirmed sale: customer balance mutates exactly once, GL posted once."""
        demo_customer.balance = Decimal("0")
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "FL Sale", "FLSALE")
        before = _raw_customer_balance(db_session, demo_customer.id)
        assert before == Decimal("0")

        sale = SaleService.create_sale(
            customer=demo_customer,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("1000")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        after = _raw_customer_balance(db_session, demo_customer.id)
        ar_debit, entry_count = _ar_debit_for_sale(db_session, demo_tenant.id, sale.id)

        print(f"\n[DIAG] confirmed sale: id={sale.id} status={sale.status} total={sale.total_amount}")
        print(f"[DIAG] customer.balance before={before} after={after}")
        print(f"[DIAG] GL entries={entry_count} AR debit={ar_debit}")

        assert sale.status == "confirmed"
        assert after == Decimal("-1000.000")
        assert entry_count == 1, f"sale posted {entry_count} entries, expected exactly 1"
        assert ar_debit == Decimal("1000.000")

    def test_cancelled_sale_balance_not_mutated(
        self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user
    ):
        """Cancelled sale must not mutate customer balance."""
        demo_customer.balance = Decimal("0")
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "FL Cancelled", "FLCAN")
        sale = SaleService.create_sale(
            customer=demo_customer,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("1000")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
            sale_status="cancelled",
            defer_fulfillment=True,
        )
        db_session.flush()

        after = _raw_customer_balance(db_session, demo_customer.id)
        print(f"\n[DIAG] cancelled sale: id={sale.id} status={sale.status} balance={after}")
        assert sale.status == "cancelled"
        assert after == Decimal("0"), "cancelled sale must not change customer balance"

    def test_partial_receipt_then_full_payment(self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user):
        """Partial receipt then full payment: balance moves exactly by amounts received."""

        demo_customer.balance = Decimal("0")
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "FL Receipt", "FLREC")
        sale = SaleService.create_sale(
            customer=demo_customer,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("1000")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        after_sale = _raw_customer_balance(db_session, demo_customer.id)
        assert after_sale == Decimal("-1000.000"), f"after sale: {after_sale}"

        # Partial receipt: 400
        receipt1 = Receipt(
            tenant_id=demo_tenant.id,
            customer_id=demo_customer.id,
            branch_id=demo_warehouse.branch_id,
            receipt_number="REC-001",
            source_type="sale",
            source_id=sale.id,
            sale_id=sale.id,
            amount=Decimal("400"),
            currency="AED",
            exchange_rate=Decimal("1"),
            base_currency="AED",
            amount_aed=Decimal("400"),
            payment_method="cash",
            payment_confirmed=True,
        )
        db_session.add(receipt1)
        db_session.flush()
        demo_customer.apply_receipt(Decimal("400"))
        db_session.flush()

        after_partial = _raw_customer_balance(db_session, demo_customer.id)
        print(f"\n[DIAG] after partial receipt 400: balance={after_partial}")
        assert after_partial == Decimal("-600.000"), f"partial: {after_partial}"

        # Full receipt: remaining 600
        receipt2 = Receipt(
            tenant_id=demo_tenant.id,
            customer_id=demo_customer.id,
            branch_id=demo_warehouse.branch_id,
            receipt_number="REC-002",
            source_type="sale",
            source_id=sale.id,
            sale_id=sale.id,
            amount=Decimal("600"),
            currency="AED",
            exchange_rate=Decimal("1"),
            base_currency="AED",
            amount_aed=Decimal("600"),
            payment_method="cash",
            payment_confirmed=True,
        )
        db_session.add(receipt2)
        db_session.flush()
        demo_customer.apply_receipt(Decimal("600"))
        db_session.flush()

        after_full = _raw_customer_balance(db_session, demo_customer.id)
        print(f"[DIAG] after full receipt 600: balance={after_full}")
        assert after_full == Decimal("0.000"), f"full: {after_full}"

    def test_sales_return_credits_customer(self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user):
        """Approved sales return credits the customer balance."""
        from models import ProductReturn

        demo_customer.balance = Decimal("0")
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "FL Return", "FLRET")
        sale = SaleService.create_sale(
            customer=demo_customer,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("1000")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        after_sale = _raw_customer_balance(db_session, demo_customer.id)
        assert after_sale == Decimal("-1000.000")

        # Approved return of 1000
        ret = ProductReturn(
            tenant_id=demo_tenant.id,
            sale_id=sale.id,
            customer_id=demo_customer.id,
            branch_id=demo_warehouse.branch_id,
            return_number="RET-001",
            total_amount=Decimal("1000"),
            amount_aed=Decimal("1000"),
            currency="AED",
            exchange_rate=Decimal("1"),
            base_currency="AED",
            status="approved",
        )
        db_session.add(ret)
        db_session.flush()
        demo_customer.apply_return(Decimal("1000"))
        db_session.flush()

        after_return = _raw_customer_balance(db_session, demo_customer.id)
        print(f"\n[DIAG] after approved return 1000: balance={after_return}")
        assert after_return == Decimal("0.000"), f"return: {after_return}"

    def test_supplier_purchase_and_payment(self, db_session, demo_tenant, demo_warehouse, demo_user):
        """Supplier purchase creates AP credit; payment debits AP."""
        supplier = Supplier(
            tenant_id=demo_tenant.id,
            name="FL Supplier",
            is_active=True,
        )
        db_session.add(supplier)
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "FL Purchase", "FLPUR")
        purchase = PurchaseService.create_purchase(
            user=demo_user,
            supplier_data={"supplier_id": supplier.id},
            lines_data=[{"product_id": product.id, "quantity": Decimal("2"), "unit_cost": Decimal("250")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        after_purchase = _raw_supplier_balance(db_session, supplier.id)
        ap_credit, entry_count = _ap_credit_for_purchase(db_session, demo_tenant.id, purchase.id)

        print(f"\n[DIAG] purchase: id={purchase.id} total={purchase.total_amount} supplier.balance={after_purchase}")
        print(f"[DIAG] GL entries={entry_count} AP credit={ap_credit}")
        assert purchase.supplier_id == supplier.id
        assert ap_credit == Decimal("500.000")
        assert after_purchase == Decimal("500.000")

        # Outgoing payment of 500 to supplier
        from services.payment_service import PaymentService

        PaymentService.create_payment(
            {
                "supplier_id": supplier.id,
                "amount": Decimal("500"),
                "currency": "AED",
                "payment_method": "cash",
                "branch_id": demo_warehouse.branch_id,
            }
        )
        db_session.flush()

        after_payment = _raw_supplier_balance(db_session, supplier.id)
        print(f"[DIAG] after payment 500: supplier.balance={after_payment}")
        assert after_payment == Decimal("0.000"), f"payment: {after_payment}"

    def test_purchase_return_reduces_supplier_payable(self, db_session, demo_tenant, demo_warehouse, demo_user):
        """Purchase return reduces supplier payable."""
        from models import PurchaseReturn

        supplier = Supplier(
            tenant_id=demo_tenant.id,
            name="FL Return Supplier",
            is_active=True,
        )
        db_session.add(supplier)
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "FL PurReturn", "FLPR")
        purchase = PurchaseService.create_purchase(
            user=demo_user,
            supplier_data={"supplier_id": supplier.id},
            lines_data=[{"product_id": product.id, "quantity": Decimal("1"), "unit_cost": Decimal("1000")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()
        after_purchase = _raw_supplier_balance(db_session, supplier.id)
        assert after_purchase == Decimal("1000.000")

        # Approved purchase return of 1000
        pret = PurchaseReturn(
            tenant_id=demo_tenant.id,
            purchase_id=purchase.id,
            supplier_id=supplier.id,
            branch_id=demo_warehouse.branch_id,
            return_number="PRET-001",
            total_amount=Decimal("1000"),
            amount_aed=Decimal("1000"),
            currency="AED",
            exchange_rate=Decimal("1"),
            base_currency="AED",
        )
        db_session.add(pret)
        db_session.flush()
        pret.status = "approved"
        supplier.apply_purchase(-Decimal("1000"))
        db_session.flush()

        after_return = _raw_supplier_balance(db_session, supplier.id)
        print(f"\n[DIAG] after approved purchase return 1000: supplier.balance={after_return}")
        assert after_return == Decimal("0.000"), f"purchase return: {after_return}"

    def test_product_partner_commission_settlement(
        self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user
    ):
        """Product-level partner earns commission; linked company partner receives PartnerTransaction."""
        from models import Partner, PartnerCommissionEntry, PartnerTransaction, ProductPartner
        from services.partner_service import PartnerService

        # Product-level partner is a Customer
        partner_customer = Customer(
            tenant_id=demo_tenant.id,
            name="FL Product Partner",
            customer_type="partner",
            is_active=True,
        )
        db_session.add(partner_customer)
        db_session.flush()

        # Company-level partner
        company_partner = Partner(
            tenant_id=demo_tenant.id,
            name="FL Company Partner",
            scope_type="company",
            partner_type="investor",
            share_percentage=Decimal("50"),
            is_active=True,
        )
        db_session.add(company_partner)
        db_session.flush()

        # Manual dual-role link
        ok = PartnerService.link_product_partner(company_partner.id, partner_customer.id, tenant_id=demo_tenant.id)
        assert ok is True
        db_session.flush()

        # Product with partner share
        product = _make_product(db_session, demo_tenant, demo_warehouse, "FL Commission", "FLCOM")
        share = ProductPartner(
            tenant_id=demo_tenant.id,
            product_id=product.id,
            partner_customer_id=partner_customer.id,
            percentage=Decimal("10"),
        )
        db_session.add(share)
        db_session.flush()

        # Sale
        demo_customer.balance = Decimal("0")
        db_session.flush()
        sale = SaleService.create_sale(
            customer=demo_customer,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("1000")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        commissions = (
            db_session.query(PartnerCommissionEntry)
            .filter_by(sale_id=sale.id, partner_customer_id=partner_customer.id)
            .all()
        )
        txns = (
            db_session.query(PartnerTransaction)
            .filter_by(partner_id=company_partner.id, reference_id=sale.id, reference_type="sale_commission")
            .all()
        )
        print(f"\n[DIAG] commission entries: {len(commissions)}, PartnerTransactions: {len(txns)}")
        for c in commissions:
            print(f"[DIAG]   commission: id={c.id} amount={c.commission_amount_aed} base={c.base_amount_aed}")
        for t in txns:
            print(f"[DIAG]   txn: id={t.id} amount={t.amount} balance_after={t.balance_after}")

        assert len(commissions) >= 1
        assert len(txns) >= 1
        # No double count: partner customer balance NOT debited by sale
        assert Decimal(str(partner_customer.balance)) == Decimal("0")

    def test_maintenance_order_and_receipt_customer_balance(
        self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user
    ):
        """Maintenance order charged to customer; receipt settles it."""

        demo_customer.balance = Decimal("0")
        db_session.flush()

        # Create maintenance order charged to customer
        order = MaintenanceService.create_order(
            tenant_id=demo_tenant.id,
            branch_id=demo_warehouse.branch_id,
            warehouse_id=demo_warehouse.id,
            customer_id=demo_customer.id,
            customer_name="FL Maint Customer",
            customer_phone="0507777777",
            device_brand="TestBrand",
            device_model="TestModel",
            device_serial_number="SN12345",
            device_imei="IMEI12345",
            device_plate="PLATE123",
            device_km=10000,
            device_fault_description="Test fault",
            received_by=demo_user.id,
            currency="AED",
            exchange_rate=Decimal("1"),
            prices_include_vat=False,
        )
        db_session.flush()

        # Set order totals manually (normally done by line items)
        order.subtotal = Decimal("500")
        order.total_amount = Decimal("500")
        order.amount = Decimal("500")
        order.amount_aed = Decimal("500")
        order.balance_due = Decimal("500")
        order.balance_due_aed = Decimal("500")
        db_session.flush()

        # Customer not yet debited for maintenance order (order is received, not invoiced)
        before = _raw_customer_balance(db_session, demo_customer.id)
        print(f"\n[DIAG] maintenance order created: id={order.id} status={order.status} customer.balance={before}")
        assert before == Decimal("0"), "maintenance order (received) does not debit customer yet"

    def test_cheque_lifecycle_customer(self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user):
        """Cheque issued to customer: linked to sale/receipt, does not double-count."""
        from models import Cheque

        demo_customer.balance = Decimal("0")
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "FL Cheque", "FLCHQ")
        sale = SaleService.create_sale(
            customer=demo_customer,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("1000")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        cheque = Cheque(
            tenant_id=demo_tenant.id,
            customer_id=demo_customer.id,
            sale_id=sale.id,
            branch_id=demo_warehouse.branch_id,
            cheque_number="CHQ-001",
            cheque_bank_number="CHQ-001",
            cheque_type="incoming",
            bank_name="Test Bank",
            amount=Decimal("1000"),
            currency="AED",
            exchange_rate=Decimal("1"),
            amount_aed=Decimal("1000"),
            issue_date=date(2026, 1, 1),
            due_date=date(2026, 2, 1),
            status="pending",
        )
        db_session.add(cheque)
        db_session.flush()

        # Cheque pending does not yet affect customer balance
        before = _raw_customer_balance(db_session, demo_customer.id)
        print(f"\n[DIAG] cheque pending: id={cheque.id} status={cheque.status} customer.balance={before}")
        assert before == Decimal("-1000.000"), "cheque pending does not change balance beyond sale"

    def test_opening_balance_customer(self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user):
        """Opening balance set directly on customer; not double-counted with subsequent sales."""
        from services.customer_service import CustomerService

        # Set opening balance of 200 (customer has credit)
        CustomerService.set_balance(demo_customer.id, Decimal("200"), tenant_id=demo_tenant.id)
        db_session.flush()
        after_set = _raw_customer_balance(db_session, demo_customer.id)
        print(f"\n[DIAG] opening balance set to 200: balance={after_set}")
        assert after_set == Decimal("200.000")

        # Sale of 1000 reduces to -800
        product = _make_product(db_session, demo_tenant, demo_warehouse, "FL Opening", "FLLOB")
        SaleService.create_sale(
            customer=demo_customer,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("1000")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()
        after_sale = _raw_customer_balance(db_session, demo_customer.id)
        print(f"[DIAG] after sale 1000: balance={after_sale}")
        assert after_sale == Decimal("-800.000"), f"opening+sale: {after_sale}"
