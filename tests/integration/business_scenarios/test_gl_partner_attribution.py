"""
PA-01 / PA-02 — GL partner (customer/supplier) attribution on AR/AP journal lines.

Verifies that customer and supplier invoices are correctly attributed in the
general ledger, that tenant ownership is enforced, that individual partner
balances reconcile, that combined control-account balances are correct, and
that every posted journal entry is balanced.

Implementation state (verified against source):

* models/gl.py:514 — GLJournalLine.partner_id is FK -> partners.id (the
  shareholders/partners table), NOT customers or suppliers.
* models/customer.py:42-47 — Customer.partner_id is an optional dual-role link
  to the partners table (product-level commissions), not the customer's own
  identity on a sale.
* models/supplier.py — Supplier has NO partner_id column at all.
* services/sale_service.py:890-896 — the AR journal line for a sale is built
  with no partner_id, so it defaults to NULL.
* services/purchase_service.py:438-443 — the AP journal line for a purchase is
  built with no partner_id, so it defaults to NULL.

Customer/supplier attribution on the GL is therefore indirect but
authoritative: the journal entry carries reference_type/reference_id
(Sale / Purchase) and the source document carries customer_id /
supplier_id. The PA-01/PA-02 attribution tests below verify that chain by
reconciling the GL control account against the source document, and assert
that GLJournalLine.partner_id stays NULL rather than being overloaded with a
customer or supplier identity.
"""

from decimal import Decimal

from sqlalchemy import func

from models import (
    Customer,
    GLAccount,
    GLJournalEntry,
    GLJournalLine,
    Product,
    Purchase,
    Sale,
    Supplier,
    User,
)
from services.purchase_service import PurchaseService
from services.sale_service import SaleService
from services.stock_service import StockService
from utils.gl_reference_types import GLRef
from utils.tenanting import without_tenant_scope


class TestGLPartnerAttribution:
    """PA-01 (customer AR) and PA-02 (supplier AP) attribution scenarios."""

    # ------------------------------------------------------------------ helpers

    def _create_user(self, db_session, tenant):
        import uuid

        from models import Role

        unique = str(uuid.uuid4())[:8]
        role = Role(
            name=f"Attribution Role {unique}",
            slug=f"attrib-role-{unique}",
            is_active=True,
        )
        db_session.add(role)
        db_session.flush()

        user = User(
            username=f"attrib-seller-{unique}",
            email=f"attrib-seller-{unique}@example.com",
            full_name="Attribution Seller",
            tenant_id=tenant.id,
            role_id=role.id,
            is_active=True,
        )
        user.set_password("password123")
        db_session.add(user)
        db_session.flush()
        return user

    def _create_product(self, db_session, tenant, name, sku, cost="10.000", price="25.000"):
        product = Product(
            tenant_id=tenant.id,
            name=name,
            sku=sku,
            regular_price=Decimal(price),
            cost_price=Decimal(cost),
            is_active=True,
        )
        db_session.add(product)
        db_session.flush()
        return product

    def _stock_product(self, db_session, product, warehouse, qty):
        StockService.add_stock(product.id, Decimal(str(qty)), warehouse_id=warehouse.id)
        db_session.flush()

    def _create_sale(self, db_session, tenant, customer, seller, warehouse, product, qty, unit_price):
        lines_data = [
            {
                "product": product,
                "quantity": Decimal(str(qty)),
                "unit_price": Decimal(str(unit_price)),
            }
        ]
        sale = SaleService.create_sale(
            customer=customer,
            seller=seller,
            lines_data=lines_data,
            warehouse_id=warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()
        return sale

    def _create_purchase(self, db_session, tenant, user, supplier, warehouse, product, qty, unit_cost):
        lines_data = [
            {
                "product_id": product.id,
                "quantity": Decimal(str(qty)),
                "unit_cost": Decimal(str(unit_cost)),
            }
        ]
        purchase = PurchaseService.create_purchase(
            user=user,
            supplier_data={"supplier_id": supplier.id},
            lines_data=lines_data,
            warehouse_id=warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()
        return purchase

    def _ar_lines(self, db_session, tenant_id, sale_id):
        return (
            db_session.query(GLJournalLine)
            .join(GLJournalEntry, GLJournalEntry.id == GLJournalLine.entry_id)
            .filter(
                GLJournalEntry.tenant_id == tenant_id,
                GLJournalEntry.reference_type == GLRef.SALE,
                GLJournalEntry.reference_id == sale_id,
            )
            .all()
        )

    def _ap_lines(self, db_session, tenant_id, purchase_id):
        return (
            db_session.query(GLJournalLine)
            .join(GLJournalEntry, GLJournalEntry.id == GLJournalLine.entry_id)
            .filter(
                GLJournalEntry.tenant_id == tenant_id,
                GLJournalEntry.reference_type == GLRef.PURCHASE,
                GLJournalEntry.reference_id == purchase_id,
            )
            .all()
        )

    def _debit_account_for_sale(self, db_session, tenant_id, sale_id):
        """Return the GL account code of the AR (customer receivable) line."""
        lines = self._ar_lines(db_session, tenant_id, sale_id)
        ar_lines = [line for line in lines if (line.debit or Decimal("0")) > 0]
        assert ar_lines, f"No AR debit line found for sale {sale_id}"
        account = db_session.get(GLAccount, ar_lines[0].account_id)
        assert account is not None, f"AR account id={ar_lines[0].account_id} not found"
        return account.code

    def _credit_account_for_purchase(self, db_session, tenant_id, purchase_id):
        """Return the GL account code of the AP (supplier payable) line."""
        lines = self._ap_lines(db_session, tenant_id, purchase_id)
        ap_lines = [line for line in lines if (line.credit or Decimal("0")) > 0]
        assert ap_lines, f"No AP credit line found for purchase {purchase_id}"
        account = db_session.get(GLAccount, ap_lines[0].account_id)
        assert account is not None, f"AP account id={ap_lines[0].account_id} not found"
        return account.code

    # ---------------------------------------------------------------- PA-01

    def test_pa01_two_customer_sales_created(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-01 setup: two customers, two separate sales invoices."""
        seller = self._create_user(db_session, demo_tenant)

        customer1 = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 Customer One",
            customer_type="regular",
            is_active=True,
        )
        customer2 = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 Customer Two",
            customer_type="regular",
            is_active=True,
        )
        db_session.add_all([customer1, customer2])
        db_session.flush()

        product = self._create_product(db_session, demo_tenant, "PA-01 Product", "PA01-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)

        sale1 = self._create_sale(db_session, demo_tenant, customer1, seller, demo_warehouse, product, 2, "100.000")
        sale2 = self._create_sale(db_session, demo_tenant, customer2, seller, demo_warehouse, product, 3, "100.000")

        db_session.flush()

        with without_tenant_scope():
            c1 = db_session.get(Customer, customer1.id)
            c2 = db_session.get(Customer, customer2.id)
            s1 = db_session.get(Sale, sale1.id)
            s2 = db_session.get(Sale, sale2.id)

        assert c1 is not None and c2 is not None
        assert s1 is not None and s2 is not None
        assert s1.customer_id == customer1.id
        assert s2.customer_id == customer2.id
        assert s1.tenant_id == demo_tenant.id
        assert s2.tenant_id == demo_tenant.id
        # Each sale's total_amount == qty * unit_price, tax_rate=0
        assert Decimal(str(s1.total_amount)) == Decimal("200.000"), f"sale1 total={s1.total_amount}"
        assert Decimal(str(s2.total_amount)) == Decimal("300.000"), f"sale2 total={s2.total_amount}"
        # Customer balance goes negative (customer owes us)
        assert c1.balance == Decimal("-200.000"), f"c1 balance={c1.balance}"
        assert c2.balance == Decimal("-300.000"), f"c2 balance={c2.balance}"

    def test_pa01_ar_tenant_ownership(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-01: every AR journal line belongs to the demo tenant."""
        seller = self._create_user(db_session, demo_tenant)
        customer = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 Tenant Customer",
            customer_type="regular",
            is_active=True,
        )
        db_session.add(customer)
        db_session.flush()
        product = self._create_product(db_session, demo_tenant, "PA-01 Tenant Product", "PA01TP-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)
        sale = self._create_sale(db_session, demo_tenant, customer, seller, demo_warehouse, product, 1, "50.000")

        lines = self._ar_lines(db_session, demo_tenant.id, sale.id)
        assert lines, "No AR journal lines found for the sale"
        for line in lines:
            assert line.tenant_id == demo_tenant.id, (
                f"AR line {line.id} has tenant_id={line.tenant_id}, expected {demo_tenant.id}"
            )

    def test_pa01_ar_individual_customer_balances(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-01: each customer's balance reflects only their own invoices."""
        seller = self._create_user(db_session, demo_tenant)

        customer1 = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 Balance Customer 1",
            customer_type="regular",
            is_active=True,
        )
        customer2 = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 Balance Customer 2",
            customer_type="regular",
            is_active=True,
        )
        db_session.add_all([customer1, customer2])
        db_session.flush()

        product = self._create_product(db_session, demo_tenant, "PA-01 Balance Product", "PA01BP-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)

        self._create_sale(db_session, demo_tenant, customer1, seller, demo_warehouse, product, 2, "100.000")
        self._create_sale(db_session, demo_tenant, customer2, seller, demo_warehouse, product, 1, "200.000")

        with without_tenant_scope():
            c1 = db_session.get(Customer, customer1.id)
            c2 = db_session.get(Customer, customer2.id)

        assert c1.balance == Decimal("-200.000"), f"c1 balance={c1.balance}"
        assert c2.balance == Decimal("-200.000"), f"c2 balance={c2.balance}"
        # Cross-check: customer1's balance must not include customer2's invoice
        assert c1.balance != Decimal("-400.000"), "customer1 balance wrongly includes customer2's sale"

    def test_pa01_ar_combined_control_account_balance(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-01: combined AR control-account balance equals sum of invoices."""
        seller = self._create_user(db_session, demo_tenant)

        customer1 = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 AR Customer 1",
            customer_type="regular",
            is_active=True,
        )
        customer2 = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 AR Customer 2",
            customer_type="regular",
            is_active=True,
        )
        db_session.add_all([customer1, customer2])
        db_session.flush()

        product = self._create_product(db_session, demo_tenant, "PA-01 AR Product", "PA01AR-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)

        sale1 = self._create_sale(db_session, demo_tenant, customer1, seller, demo_warehouse, product, 2, "100.000")
        sale2 = self._create_sale(db_session, demo_tenant, customer2, seller, demo_warehouse, product, 3, "100.000")

        ar_code = self._debit_account_for_sale(db_session, demo_tenant.id, sale1.id)
        ar_code2 = self._debit_account_for_sale(db_session, demo_tenant.id, sale2.id)
        assert ar_code == ar_code2, "both sales must post to the same AR control account"

        ar_account = db_session.query(GLAccount).filter_by(code=ar_code, tenant_id=demo_tenant.id).one()

        total_ar = (
            db_session.query(
                func.coalesce(func.sum(GLJournalLine.debit), 0) - func.coalesce(func.sum(GLJournalLine.credit), 0)
            )
            .join(GLJournalEntry, GLJournalEntry.id == GLJournalLine.entry_id)
            .filter(
                GLJournalLine.account_id == ar_account.id,
                GLJournalEntry.tenant_id == demo_tenant.id,
                GLJournalEntry.reference_type == GLRef.SALE,
                GLJournalEntry.reference_id.in_([sale1.id, sale2.id]),
            )
            .scalar()
        )
        assert Decimal(str(total_ar or 0)) == Decimal("500.000"), (
            f"combined AR control account {ar_code} balance={total_ar}, expected 500.000"
        )

    def test_pa01_ar_balanced_journal_entries(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-01: every posted journal entry for the sales is balanced."""
        seller = self._create_user(db_session, demo_tenant)
        customer = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 Balanced Customer",
            customer_type="regular",
            is_active=True,
        )
        db_session.add(customer)
        db_session.flush()
        product = self._create_product(db_session, demo_tenant, "PA-01 Balanced Product", "PA01BL-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)
        sale = self._create_sale(db_session, demo_tenant, customer, seller, demo_warehouse, product, 1, "50.000")

        entries = (
            db_session.query(GLJournalEntry)
            .filter_by(
                tenant_id=demo_tenant.id,
                reference_type=GLRef.SALE,
                reference_id=sale.id,
            )
            .all()
        )
        assert entries, "No sale journal entries found"
        for entry in entries:
            lines = db_session.query(GLJournalLine).filter_by(entry_id=entry.id).all()
            total_debit = sum((line.debit or Decimal("0")) for line in lines)
            total_credit = sum((line.credit or Decimal("0")) for line in lines)
            assert total_debit == total_credit, (
                f"Entry {entry.id} (sale {sale.id}) is unbalanced: Dr={total_debit} Cr={total_credit}"
            )

    def test_pa01_ar_document_reference_attribution(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-01: customer attribution is authoritative via the source document.

        GLJournalLine.partner_id deliberately stays NULL: it references the
        shareholders/partners table, not customers. The customer of an AR line
        is resolved through the entry's (reference_type, reference_id) to the
        Sale, whose customer_id is the single source of truth. This test proves
        that chain by independent GL reconciliation, and pins the shareholder
        meaning of partner_id so it cannot be silently overloaded later.
        """
        seller = self._create_user(db_session, demo_tenant)

        customer1 = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 Ref Customer One",
            customer_type="regular",
            is_active=True,
        )
        customer2 = Customer(
            tenant_id=demo_tenant.id,
            name="PA-01 Ref Customer Two",
            customer_type="regular",
            is_active=True,
        )
        db_session.add_all([customer1, customer2])
        db_session.flush()

        product = self._create_product(db_session, demo_tenant, "PA-01 Ref Product", "PA01REF-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)

        sale1 = self._create_sale(db_session, demo_tenant, customer1, seller, demo_warehouse, product, 2, "100.000")
        sale2 = self._create_sale(db_session, demo_tenant, customer2, seller, demo_warehouse, product, 3, "100.000")
        db_session.flush()

        for sale, customer, expected_ar in (
            (sale1, customer1, Decimal("200.000")),
            (sale2, customer2, Decimal("300.000")),
        ):
            # Resolve the source document independently of the objects used to
            # create it — the GL reference must lead to one unambiguous customer.
            with without_tenant_scope():
                source = db_session.get(Sale, sale.id)
            assert source is not None
            assert source.tenant_id == demo_tenant.id
            assert source.customer_id == customer.id

            ar_code = self._debit_account_for_sale(db_session, demo_tenant.id, sale.id)
            ar_account = db_session.query(GLAccount).filter_by(code=ar_code, tenant_id=demo_tenant.id).one()

            lines = self._ar_lines(db_session, demo_tenant.id, sale.id)
            assert lines, f"No GL lines reference sale {sale.id}"
            ar_debits = [
                line for line in lines if line.account_id == ar_account.id and (line.debit or Decimal("0")) > 0
            ]
            assert ar_debits, f"No AR debit on {ar_code} for sale {sale.id}"
            reconciled = sum((line.debit or Decimal("0")) for line in ar_debits)
            assert reconciled == expected_ar, (
                f"AR control balance for sale {sale.id} = {reconciled}, expected {expected_ar}"
            )

            # Every line of every entry referencing this sale keeps partner_id
            # NULL. It is the shareholder link, never the customer identity.
            for line in lines:
                assert line.partner_id is None, (
                    f"GL line id={line.id} has partner_id={line.partner_id}; "
                    "partner_id references shareholders, not customers"
                )

            # The entry is balanced, so debiting AR cannot leak an unbalanced
            # amount into the customer's receivable.
            entry_ids = {line.entry_id for line in lines}
            for entry_id in entry_ids:
                entry_lines = db_session.query(GLJournalLine).filter_by(entry_id=entry_id).all()
                total_debit = sum((line.debit or Decimal("0")) for line in entry_lines)
                total_credit = sum((line.credit or Decimal("0")) for line in entry_lines)
                assert total_debit == total_credit, f"Entry {entry_id} is unbalanced"

        with without_tenant_scope():
            c1 = db_session.get(Customer, customer1.id)
            c2 = db_session.get(Customer, customer2.id)
        assert c1.balance == Decimal("-200.000"), f"c1 balance={c1.balance}"
        assert c2.balance == Decimal("-300.000"), f"c2 balance={c2.balance}"

    # ---------------------------------------------------------------- PA-02

    def test_pa02_two_supplier_purchases_created(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-02 setup: two suppliers, two separate purchase invoices."""
        user = self._create_user(db_session, demo_tenant)

        supplier1 = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 Supplier One",
            is_active=True,
        )
        supplier2 = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 Supplier Two",
            is_active=True,
        )
        db_session.add_all([supplier1, supplier2])
        db_session.flush()

        product = self._create_product(db_session, demo_tenant, "PA-02 Product", "PA02-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)

        purchase1 = self._create_purchase(
            db_session, demo_tenant, user, supplier1, demo_warehouse, product, 2, "100.000"
        )
        purchase2 = self._create_purchase(
            db_session, demo_tenant, user, supplier2, demo_warehouse, product, 3, "100.000"
        )

        db_session.flush()

        with without_tenant_scope():
            s1 = db_session.get(Supplier, supplier1.id)
            s2 = db_session.get(Supplier, supplier2.id)
            p1 = db_session.get(Purchase, purchase1.id)
            p2 = db_session.get(Purchase, purchase2.id)

        assert s1 is not None and s2 is not None
        assert p1 is not None and p2 is not None
        assert p1.supplier_id == supplier1.id
        assert p2.supplier_id == supplier2.id
        assert p1.tenant_id == demo_tenant.id
        assert p2.tenant_id == demo_tenant.id
        assert Decimal(str(p1.total_amount)) == Decimal("200.000"), f"p1 total={p1.total_amount}"
        assert Decimal(str(p2.total_amount)) == Decimal("300.000"), f"p2 total={p2.total_amount}"
        # Supplier balance = total_purchases - total_paid (no payments yet)
        assert s1.get_balance_base() == Decimal("200.000"), f"s1 balance={s1.get_balance_base()}"
        assert s2.get_balance_base() == Decimal("300.000"), f"s2 balance={s2.get_balance_base()}"

    def test_pa02_ap_tenant_ownership(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-02: every AP journal line belongs to the demo tenant."""
        user = self._create_user(db_session, demo_tenant)
        supplier = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 Tenant Supplier",
            is_active=True,
        )
        db_session.add(supplier)
        db_session.flush()
        product = self._create_product(db_session, demo_tenant, "PA-02 Tenant Product", "PA02TP-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)
        purchase = self._create_purchase(db_session, demo_tenant, user, supplier, demo_warehouse, product, 1, "50.000")

        lines = self._ap_lines(db_session, demo_tenant.id, purchase.id)
        assert lines, "No AP journal lines found for the purchase"
        for line in lines:
            assert line.tenant_id == demo_tenant.id, (
                f"AP line {line.id} has tenant_id={line.tenant_id}, expected {demo_tenant.id}"
            )

    def test_pa02_ap_individual_supplier_balances(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-02: each supplier's balance reflects only their own invoices."""
        user = self._create_user(db_session, demo_tenant)

        supplier1 = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 Balance Supplier 1",
            is_active=True,
        )
        supplier2 = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 Balance Supplier 2",
            is_active=True,
        )
        db_session.add_all([supplier1, supplier2])
        db_session.flush()

        product = self._create_product(db_session, demo_tenant, "PA-02 Balance Product", "PA02BP-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)

        self._create_purchase(db_session, demo_tenant, user, supplier1, demo_warehouse, product, 2, "100.000")
        self._create_purchase(db_session, demo_tenant, user, supplier2, demo_warehouse, product, 1, "200.000")

        with without_tenant_scope():
            s1 = db_session.get(Supplier, supplier1.id)
            s2 = db_session.get(Supplier, supplier2.id)

        assert s1.get_balance_base() == Decimal("200.000"), f"s1 balance={s1.get_balance_base()}"
        assert s2.get_balance_base() == Decimal("200.000"), f"s2 balance={s2.get_balance_base()}"
        # Cross-check: supplier1's balance must not include supplier2's invoice
        assert s1.get_balance_base() != Decimal("400.000"), "supplier1 balance wrongly includes supplier2's purchase"

    def test_pa02_ap_combined_control_account_balance(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-02: combined AP control-account balance equals sum of invoices."""
        user = self._create_user(db_session, demo_tenant)

        supplier1 = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 AP Supplier 1",
            is_active=True,
        )
        supplier2 = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 AP Supplier 2",
            is_active=True,
        )
        db_session.add_all([supplier1, supplier2])
        db_session.flush()

        product = self._create_product(db_session, demo_tenant, "PA-02 AP Product", "PA02AP-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)

        purchase1 = self._create_purchase(
            db_session, demo_tenant, user, supplier1, demo_warehouse, product, 2, "100.000"
        )
        purchase2 = self._create_purchase(
            db_session, demo_tenant, user, supplier2, demo_warehouse, product, 3, "100.000"
        )

        ap_code = self._credit_account_for_purchase(db_session, demo_tenant.id, purchase1.id)
        ap_code2 = self._credit_account_for_purchase(db_session, demo_tenant.id, purchase2.id)
        assert ap_code == ap_code2, "both purchases must post to the same AP control account"

        ap_account = db_session.query(GLAccount).filter_by(code=ap_code, tenant_id=demo_tenant.id).one()

        total_ap = (
            db_session.query(
                func.coalesce(func.sum(GLJournalLine.credit), 0) - func.coalesce(func.sum(GLJournalLine.debit), 0)
            )
            .join(GLJournalEntry, GLJournalEntry.id == GLJournalLine.entry_id)
            .filter(
                GLJournalLine.account_id == ap_account.id,
                GLJournalEntry.tenant_id == demo_tenant.id,
                GLJournalEntry.reference_type == GLRef.PURCHASE,
                GLJournalEntry.reference_id.in_([purchase1.id, purchase2.id]),
            )
            .scalar()
        )
        assert Decimal(str(total_ap or 0)) == Decimal("500.000"), (
            f"combined AP control account {ap_code} balance={total_ap}, expected 500.000"
        )

    def test_pa02_ap_balanced_journal_entries(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-02: every posted journal entry for the purchases is balanced."""
        user = self._create_user(db_session, demo_tenant)
        supplier = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 Balanced Supplier",
            is_active=True,
        )
        db_session.add(supplier)
        db_session.flush()
        product = self._create_product(db_session, demo_tenant, "PA-02 Balanced Product", "PA02BL-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)
        purchase = self._create_purchase(db_session, demo_tenant, user, supplier, demo_warehouse, product, 1, "50.000")

        entries = (
            db_session.query(GLJournalEntry)
            .filter_by(
                tenant_id=demo_tenant.id,
                reference_type=GLRef.PURCHASE,
                reference_id=purchase.id,
            )
            .all()
        )
        assert entries, "No purchase journal entries found"
        for entry in entries:
            lines = db_session.query(GLJournalLine).filter_by(entry_id=entry.id).all()
            total_debit = sum((line.debit or Decimal("0")) for line in lines)
            total_credit = sum((line.credit or Decimal("0")) for line in lines)
            assert total_debit == total_credit, (
                f"Entry {entry.id} (purchase {purchase.id}) is unbalanced: Dr={total_debit} Cr={total_credit}"
            )

    def test_pa02_ap_document_reference_attribution(self, db_session, demo_tenant, demo_branch, demo_warehouse):
        """PA-02: supplier attribution is authoritative via the source document.

        GLJournalLine.partner_id deliberately stays NULL: it references the
        shareholders/partners table, not suppliers (there is no
        Supplier.partner_id column at all). The supplier of an AP line is
        resolved through the entry's (reference_type, reference_id) to the
        Purchase, whose supplier_id is the single source of truth. This test
        proves that chain by independent GL reconciliation.
        """
        user = self._create_user(db_session, demo_tenant)

        supplier1 = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 Ref Supplier One",
            is_active=True,
        )
        supplier2 = Supplier(
            tenant_id=demo_tenant.id,
            name="PA-02 Ref Supplier Two",
            is_active=True,
        )
        db_session.add_all([supplier1, supplier2])
        db_session.flush()

        product = self._create_product(db_session, demo_tenant, "PA-02 Ref Product", "PA02REF-SKU")
        self._stock_product(db_session, product, demo_warehouse, 100)

        purchase1 = self._create_purchase(
            db_session, demo_tenant, user, supplier1, demo_warehouse, product, 2, "100.000"
        )
        purchase2 = self._create_purchase(
            db_session, demo_tenant, user, supplier2, demo_warehouse, product, 3, "100.000"
        )
        db_session.flush()

        for purchase, supplier, expected_ap in (
            (purchase1, supplier1, Decimal("200.000")),
            (purchase2, supplier2, Decimal("300.000")),
        ):
            with without_tenant_scope():
                source = db_session.get(Purchase, purchase.id)
            assert source is not None
            assert source.tenant_id == demo_tenant.id
            assert source.supplier_id == supplier.id

            ap_code = self._credit_account_for_purchase(db_session, demo_tenant.id, purchase.id)
            ap_account = db_session.query(GLAccount).filter_by(code=ap_code, tenant_id=demo_tenant.id).one()

            lines = self._ap_lines(db_session, demo_tenant.id, purchase.id)
            assert lines, f"No GL lines reference purchase {purchase.id}"
            ap_credits = [
                line for line in lines if line.account_id == ap_account.id and (line.credit or Decimal("0")) > 0
            ]
            assert ap_credits, f"No AP credit on {ap_code} for purchase {purchase.id}"
            reconciled = sum((line.credit or Decimal("0")) for line in ap_credits)
            assert reconciled == expected_ap, (
                f"AP control balance for purchase {purchase.id} = {reconciled}, expected {expected_ap}"
            )

            for line in lines:
                assert line.partner_id is None, (
                    f"GL line id={line.id} has partner_id={line.partner_id}; "
                    "partner_id references shareholders, not suppliers"
                )

            entry_ids = {line.entry_id for line in lines}
            for entry_id in entry_ids:
                entry_lines = db_session.query(GLJournalLine).filter_by(entry_id=entry_id).all()
                total_debit = sum((line.debit or Decimal("0")) for line in entry_lines)
                total_credit = sum((line.credit or Decimal("0")) for line in entry_lines)
                assert total_debit == total_credit, f"Entry {entry_id} is unbalanced"

        with without_tenant_scope():
            s1 = db_session.get(Supplier, supplier1.id)
            s2 = db_session.get(Supplier, supplier2.id)
        assert s1.get_balance_base() == Decimal("200.000"), f"s1 balance={s1.get_balance_base()}"
        assert s2.get_balance_base() == Decimal("300.000"), f"s2 balance={s2.get_balance_base()}"
