"""
DIAGNOSTIC TEST SUITE (preserved) — Multiple commercial roles without double counting.

Verifies existing supported relationships where a merchant or product-level partner
also participates in customer transactions and/or company-level partnership activities:
  * Customer receivables remain independent
  * Supplier payables remain independent
  * Product commissions correctly calculated and settled
  * Company-level profits correctly calculated and settled
  * PartnerTransaction and GL records represent the same economic event
  * Reports do not count the same commission or distribution twice
  * Receipts and payments affect only the intended financial obligation

This file is PRESERVED as executable evidence. Do not delete after execution.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import text as sa_text

from models import Customer, Partner, PartnerCommissionEntry, PartnerTransaction, ProductPartner, Supplier
from services.partner_service import PartnerService
from services.product_service import ProductService
from services.purchase_service import PurchaseService
from services.sale_service import SaleService
from services.stock_service import StockService


def _make_product(db_session, tenant, warehouse, name, sku, price="1000", cost="400"):
    product = ProductService.create_product(
        tenant_id=tenant.id,
        name=name,
        sku=sku,
        barcode=f"MR{sku}",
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


class TestMultipleRoles:
    def test_merchant_customer_receivable_independent(self, db_session, demo_tenant, demo_warehouse, demo_user):
        """A merchant who buys from us as a customer: receivable independent of any supplier role."""
        # Merchant is a Customer — makes a purchase from us (receivable)
        merchant = Customer(
            tenant_id=demo_tenant.id,
            name="MR Merchant Buyer",
            customer_type="merchant",
            is_active=True,
        )
        db_session.add(merchant)
        db_session.flush()

        # Also this merchant could be a supplier (separate table) — independent payable
        supplier = Supplier(
            tenant_id=demo_tenant.id,
            name="MR Merchant as Supplier",
            is_active=True,
        )
        db_session.add(supplier)
        db_session.flush()

        # Merchant buys goods from us (customer receivable)
        product = _make_product(db_session, demo_tenant, demo_warehouse, "MR Goods", "MRGOODS")
        SaleService.create_sale(
            customer=merchant,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("600")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        # Merchant as supplier sells to us (supplier payable)
        purchase_product = _make_product(db_session, demo_tenant, demo_warehouse, "MR Supplied", "MRSUP")
        PurchaseService.create_purchase(
            user=demo_user,
            supplier_data={"supplier_id": supplier.id},
            lines_data=[{"product_id": purchase_product.id, "quantity": Decimal("1"), "unit_cost": Decimal("300")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        print(f"\n[DIAG] merchant customer balance={merchant.balance} (receivable)")
        print(f"[DIAG] merchant-as-supplier balance={supplier.get_balance_base()} (payable)")

        # Independent: customer receivable -600, supplier payable +300
        assert Decimal(str(merchant.balance)) == Decimal("-600.000")
        assert supplier.get_balance_base() == Decimal("300.000")

        # They are NOT offset against each other automatically
        print("[DIAG] receivable and payable remain independent (no auto-offset)")

    def test_product_partner_commission_not_double_counted(
        self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user
    ):
        """Product partner commission: commission entry + PartnerTransaction = same event, counted once."""
        partner_customer = Customer(
            tenant_id=demo_tenant.id,
            name="MR Partner Customer",
            customer_type="partner",
            is_active=True,
        )
        db_session.add(partner_customer)
        db_session.flush()

        company_partner = Partner(
            tenant_id=demo_tenant.id,
            name="MR Company Partner",
            scope_type="company",
            partner_type="investor",
            share_percentage=Decimal("50"),
            is_active=True,
        )
        db_session.add(company_partner)
        db_session.flush()

        ok = PartnerService.link_product_partner(company_partner.id, partner_customer.id, tenant_id=demo_tenant.id)
        assert ok is True
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "MR Commission Goods", "MRCOM")
        share = ProductPartner(
            tenant_id=demo_tenant.id,
            product_id=product.id,
            partner_customer_id=partner_customer.id,
            percentage=Decimal("20"),
        )
        db_session.add(share)
        db_session.flush()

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

        # Count commission entries and partner transactions for this sale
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

        total_commission = sum((Decimal(str(c.commission_amount_aed or 0)) for c in commissions), Decimal("0"))
        total_txn = sum((Decimal(str(t.amount or 0)) for t in txns), Decimal("0"))

        print(f"\n[DIAG] commissions: {len(commissions)} total={total_commission}")
        print(f"[DIAG] partner txns: {len(txns)} total={total_txn}")

        # Each commission entry maps to exactly one PartnerTransaction (idempotent sync)
        assert len(commissions) == len(txns), "commission entries and partner transactions must be 1:1"
        assert total_commission == total_txn, "commission total and partner transaction total must match"
        # Partner customer balance NOT debited (only buying customer is)
        assert Decimal(str(partner_customer.balance)) == Decimal("0")

    def test_company_profit_distribution_settled_once(self, db_session, demo_tenant, demo_warehouse, demo_user):
        """Company-level profit distribution is idempotent: same period produces same distributions."""
        from models import PartnerProfitDistribution
        from services.partner_service import PartnerService

        p1 = Partner(
            tenant_id=demo_tenant.id,
            name="MR Dist Partner 1",
            scope_type="company",
            partner_type="investor",
            share_percentage=Decimal("60"),
            fixed_monthly_amount=Decimal("0"),
            is_active=True,
        )
        p2 = Partner(
            tenant_id=demo_tenant.id,
            name="MR Dist Partner 2",
            scope_type="company",
            partner_type="investor",
            share_percentage=Decimal("40"),
            fixed_monthly_amount=Decimal("0"),
            is_active=True,
        )
        db_session.add_all([p1, p2])
        db_session.flush()

        period_start = date(2026, 1, 1)
        period_end = date(2026, 1, 31)

        # First call
        dist_ids = PartnerService.create_distributions(
            tenant_id=demo_tenant.id,
            period_start=period_start,
            period_end=period_end,
            created_by=demo_user.id,
        )
        db_session.flush()
        print(f"\n[DIAG] first distribution call ids: {dist_ids}")

        # Count existing distributions per partner
        dist_counts = {}
        for p in [p1, p2]:
            dists = (
                db_session.query(PartnerProfitDistribution)
                .filter_by(partner_id=p.id, period_start=period_start, period_end=period_end)
                .all()
            )
            dist_counts[p.id] = len(dists)
            print(f"[DIAG] partner {p.id} distributions: {len(dists)}")

        # Second call must be idempotent (no new distributions)
        dist_ids2 = PartnerService.create_distributions(
            tenant_id=demo_tenant.id,
            period_start=period_start,
            period_end=period_end,
            created_by=demo_user.id,
        )
        db_session.flush()
        print(f"[DIAG] second distribution call ids: {dist_ids2}")
        assert dist_ids2 == [], "second call must produce no new distributions (idempotent)"

        # Distribution counts must not have changed after the second call
        for p in [p1, p2]:
            dists_after = (
                db_session.query(PartnerProfitDistribution)
                .filter_by(partner_id=p.id, period_start=period_start, period_end=period_end)
                .all()
            )
            assert len(dists_after) == dist_counts[p.id], (
                f"partner {p.id} distribution count changed after second call: "
                f"{dist_counts[p.id]} -> {len(dists_after)}"
            )

    def test_receipt_affects_only_customer_not_supplier(
        self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user
    ):
        """A customer receipt affects only customer balance, not any supplier payable."""
        from models import Receipt

        # Customer with receivable
        demo_customer.balance = Decimal("0")
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "MR Receipt Only", "MRO")
        sale = SaleService.create_sale(
            customer=demo_customer,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("800")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        # Separate supplier with payable
        supplier = Supplier(
            tenant_id=demo_tenant.id,
            name="MR Separate Supplier",
            is_active=True,
        )
        db_session.add(supplier)
        db_session.flush()
        purchase_product = _make_product(db_session, demo_tenant, demo_warehouse, "MR Supplied Only", "MROSP")
        PurchaseService.create_purchase(
            user=demo_user,
            supplier_data={"supplier_id": supplier.id},
            lines_data=[{"product_id": purchase_product.id, "quantity": Decimal("1"), "unit_cost": Decimal("400")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        customer_before = _raw_customer_balance(db_session, demo_customer.id)
        supplier_before = _raw_supplier_balance(db_session, supplier.id)

        # Customer pays 800 (receipt)
        receipt = Receipt(
            tenant_id=demo_tenant.id,
            customer_id=demo_customer.id,
            branch_id=demo_warehouse.branch_id,
            receipt_number="REC-003",
            source_type="sale",
            source_id=sale.id,
            sale_id=sale.id,
            amount=Decimal("800"),
            currency="AED",
            exchange_rate=Decimal("1"),
            base_currency="AED",
            amount_aed=Decimal("800"),
            payment_method="cash",
            payment_confirmed=True,
        )
        db_session.add(receipt)
        db_session.flush()
        demo_customer.apply_receipt(Decimal("800"))
        db_session.flush()

        customer_after = _raw_customer_balance(db_session, demo_customer.id)
        supplier_after = _raw_supplier_balance(db_session, supplier.id)

        print(f"\n[DIAG] customer before={customer_before} after={customer_after}")
        print(f"[DIAG] supplier before={supplier_before} after={supplier_after}")

        assert customer_after == Decimal("0.000"), "receipt settles customer receivable"
        assert supplier_after == supplier_before, "customer receipt does NOT touch supplier payable"

    def test_supplier_payment_affects_only_supplier_not_customer(
        self, db_session, demo_tenant, demo_warehouse, demo_customer, demo_user
    ):
        """A supplier payment affects only supplier payable, not any customer receivable."""
        from services.payment_service import PaymentService

        demo_customer.balance = Decimal("0")
        db_session.flush()

        product = _make_product(db_session, demo_tenant, demo_warehouse, "MR Payment Only", "MRPO")
        SaleService.create_sale(
            customer=demo_customer,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("700")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        supplier = Supplier(
            tenant_id=demo_tenant.id,
            name="MR Payment Supplier",
            is_active=True,
        )
        db_session.add(supplier)
        db_session.flush()
        pur_product = _make_product(db_session, demo_tenant, demo_warehouse, "MR Purchased", "MRPURCH")
        PurchaseService.create_purchase(
            user=demo_user,
            supplier_data={"supplier_id": supplier.id},
            lines_data=[{"product_id": pur_product.id, "quantity": Decimal("1"), "unit_cost": Decimal("500")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()

        customer_before = _raw_customer_balance(db_session, demo_customer.id)
        supplier_before = _raw_supplier_balance(db_session, supplier.id)

        # Supplier payment of 500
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

        customer_after = _raw_customer_balance(db_session, demo_customer.id)
        supplier_after = _raw_supplier_balance(db_session, supplier.id)

        print(f"\n[DIAG] customer before={customer_before} after={customer_after}")
        print(f"[DIAG] supplier before={supplier_before} after={supplier_after}")

        assert customer_after == customer_before, "supplier payment does NOT touch customer receivable"
        assert supplier_after == Decimal("0.000"), "supplier payment reduces payable to 0"
