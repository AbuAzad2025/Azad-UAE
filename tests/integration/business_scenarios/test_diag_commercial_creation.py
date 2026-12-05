"""
DIAGNOSTIC TEST SUITE (preserved) — Commercial identity creation and relationship verification.

Verifies actual creation workflows through existing routes/services for:
  * Regular customers
  * Merchants (Customer with customer_type="merchant")
  * Product-level partners (Customer with customer_type="partner")
  * Suppliers (separate table, NO automatic Customer link)
  * Company-level partners (separate table, NO automatic Customer link)
  * Dual-role link: Customer.partner_id → Partner (manual, via link_product_partner)

This file is PRESERVED as executable evidence. Do not delete after execution.
"""

from __future__ import annotations

from decimal import Decimal

from models import Customer, Partner, Supplier
from services.partner_service import PartnerService
from services.product_service import ProductService
from services.sale_service import SaleService
from services.stock_service import StockService
from services.supplier_service import SupplierService


def _make_product(db_session, tenant, warehouse, name, sku):
    product = ProductService.create_product(
        tenant_id=tenant.id,
        name=name,
        sku=sku,
        barcode=f"CC{sku}",
        regular_price=Decimal("1000"),
        cost_price=Decimal("400"),
    )
    db_session.flush()
    StockService.add_opening_stock(product.id, Decimal("100"), warehouse_id=warehouse.id)
    db_session.flush()
    return product


class TestCommercialCreation:
    """Verify actual creation workflows for all commercial entity types."""

    def test_create_regular_customer(self, db_session, demo_tenant, demo_user):
        """Regular customer creation via CustomerService."""
        from services.customer_service import CustomerService

        before_count = db_session.query(Customer).filter_by(tenant_id=demo_tenant.id).count()

        customer = CustomerService.create_customer(
            name="CC Regular Customer",
            phone="0501111111",
            email="regular@example.com",
            customer_type="regular",
            tenant_id=demo_tenant.id,
        )
        db_session.flush()

        after_count = db_session.query(Customer).filter_by(tenant_id=demo_tenant.id).count()

        print(f"\n[DIAG] regular customer: id={customer.id} type={customer.customer_type} balance={customer.balance}")
        print(f"[DIAG] customer count before={before_count} after={after_count}")

        assert customer.customer_type == "regular"
        assert customer.tenant_id == demo_tenant.id
        assert customer.balance == Decimal("0")
        assert after_count == before_count + 1

        # Repeating creates a NEW record (no deduplication by name/phone).
        # Use a different email to respect the unique (tenant_id, email) constraint.
        customer2 = CustomerService.create_customer(
            name="CC Regular Customer",
            phone="0501111111",
            email="regular2@example.com",
            customer_type="regular",
            tenant_id=demo_tenant.id,
        )
        db_session.flush()
        after_count2 = db_session.query(Customer).filter_by(tenant_id=demo_tenant.id).count()
        assert after_count2 == after_count + 1, "repeat creation makes a new record (no name/phone dedup)"
        print(f"[DIAG] repeat creation: new id={customer2.id} (no deduplication)")

    def test_create_merchant_customer(self, db_session, demo_tenant, demo_warehouse, demo_user):
        """Merchant is a Customer with customer_type='merchant'. Usable in sales."""
        from services.customer_service import CustomerService

        merchant = CustomerService.create_customer(
            name="CC Merchant",
            phone="0502222222",
            email="merchant@example.com",
            customer_type="merchant",
            tenant_id=demo_tenant.id,
        )
        db_session.flush()

        print(f"\n[DIAG] merchant: id={merchant.id} type={merchant.customer_type} balance={merchant.balance}")

        assert merchant.customer_type == "merchant"
        assert merchant.tenant_id == demo_tenant.id

        # Merchant can be used in a sale
        product = _make_product(db_session, demo_tenant, demo_warehouse, name="CC Merchant Goods", sku="CCMG")
        sale = SaleService.create_sale(
            customer=merchant,
            seller=demo_user,
            lines_data=[{"product": product, "quantity": Decimal("1"), "unit_price": Decimal("500")}],
            warehouse_id=demo_warehouse.id,
            currency="AED",
            tax_rate=Decimal("0"),
        )
        db_session.flush()
        print(f"[DIAG] merchant sale: id={sale.id} total={sale.total_amount} balance={merchant.balance}")
        assert Decimal(str(merchant.balance)) == Decimal("-500.000")

    def test_create_product_level_partner_customer(self, db_session, demo_tenant, demo_user):
        """Product-level partner is a Customer with customer_type='partner'."""
        from services.customer_service import CustomerService

        partner_customer = CustomerService.create_customer(
            name="CC Product Partner",
            phone="0503333333",
            email="ppartner@example.com",
            customer_type="partner",
            tenant_id=demo_tenant.id,
        )
        db_session.flush()

        print(
            f"\n[DIAG] product-level partner customer: id={partner_customer.id} type={partner_customer.customer_type}"
        )

        assert partner_customer.customer_type == "partner"
        assert partner_customer.tenant_id == demo_tenant.id

    def test_create_supplier(self, db_session, demo_tenant, demo_user):
        """Supplier creation creates ONLY a Supplier row — NO automatic Customer."""

        before_supplier_count = db_session.query(Supplier).filter_by(tenant_id=demo_tenant.id).count()
        before_customer_count = db_session.query(Customer).filter_by(tenant_id=demo_tenant.id).count()

        supplier = SupplierService.create_supplier(
            name="CC Supplier",
            phone="0504444444",
            email="supplier@example.com",
            supplier_type="parts",
            tenant_id=demo_tenant.id,
        )
        db_session.flush()

        after_supplier_count = db_session.query(Supplier).filter_by(tenant_id=demo_tenant.id).count()
        after_customer_count = db_session.query(Customer).filter_by(tenant_id=demo_tenant.id).count()

        print(
            f"\n[DIAG] supplier: id={supplier.id} type={supplier.supplier_type} balance={supplier.get_balance_base()}"
        )
        print(f"[DIAG] supplier count before={before_supplier_count} after={after_supplier_count}")
        print(f"[DIAG] customer count before={before_customer_count} after={after_customer_count}")

        assert supplier.tenant_id == demo_tenant.id
        assert supplier.get_balance_base() == Decimal("0")
        assert after_supplier_count == before_supplier_count + 1
        # NO automatic customer created
        assert after_customer_count == before_customer_count, "supplier creation must NOT create a Customer"

    def test_create_company_level_partner(self, db_session, demo_tenant, demo_user):
        """Company-level partner creation creates ONLY a Partner row — NO automatic Customer."""
        before_partner_count = db_session.query(Partner).filter_by(tenant_id=demo_tenant.id).count()
        before_customer_count = db_session.query(Customer).filter_by(tenant_id=demo_tenant.id).count()

        partner = Partner(
            tenant_id=demo_tenant.id,
            name="CC Company Partner",
            scope_type="company",
            partner_type="investor",
            share_percentage=Decimal("50"),
            is_active=True,
        )
        db_session.add(partner)
        db_session.flush()

        after_partner_count = db_session.query(Partner).filter_by(tenant_id=demo_tenant.id).count()
        after_customer_count = db_session.query(Customer).filter_by(tenant_id=demo_tenant.id).count()

        print(
            f"\n[DIAG] company-level partner: id={partner.id} scope={partner.scope_type} balance={partner.current_balance}"
        )
        print(f"[DIAG] partner count before={before_partner_count} after={after_partner_count}")
        print(f"[DIAG] customer count before={before_customer_count} after={after_customer_count}")

        assert partner.tenant_id == demo_tenant.id
        assert partner.current_balance == Decimal("0")
        assert after_partner_count == before_partner_count + 1
        # NO automatic customer created
        assert after_customer_count == before_customer_count, "partner creation must NOT create a Customer"

    def test_link_product_level_partner_to_company_partner(self, db_session, demo_tenant, demo_user):
        """Manual dual-role link: Customer.partner_id → Partner. Requires both to pre-exist."""
        from services.customer_service import CustomerService

        # Pre-existing product-level partner customer
        partner_customer = CustomerService.create_customer(
            name="CC Link Partner",
            phone="0505555555",
            email="link@example.com",
            customer_type="partner",
            tenant_id=demo_tenant.id,
        )
        db_session.flush()

        # Pre-existing company-level partner
        company_partner = Partner(
            tenant_id=demo_tenant.id,
            name="CC Link Company",
            scope_type="company",
            partner_type="working_partner",
            share_percentage=Decimal("30"),
            is_active=True,
        )
        db_session.add(company_partner)
        db_session.flush()

        # Manual link
        ok = PartnerService.link_product_partner(company_partner.id, partner_customer.id, tenant_id=demo_tenant.id)
        db_session.flush()

        # Verify link persisted
        linked = db_session.query(Customer).filter_by(id=partner_customer.id).first()
        print(f"\n[DIAG] link: ok={ok} customer.partner_id={linked.partner_id} company_partner.id={company_partner.id}")

        assert ok is True
        assert linked.partner_id == company_partner.id

        # Unlink
        ok2 = PartnerService.unlink_product_partner(
            partner_customer.id, partner_id=company_partner.id, tenant_id=demo_tenant.id
        )
        db_session.flush()
        linked2 = db_session.query(Customer).filter_by(id=partner_customer.id).first()
        print(f"[DIAG] unlink: ok={ok2} customer.partner_id={linked2.partner_id}")
        assert ok2 is True
        assert linked2.partner_id is None

    def test_tenant_ownership_enforced_on_link(self, db_session, demo_tenant, demo_user):
        """Linking a customer from another tenant must be refused."""
        from models import Tenant
        from services.customer_service import CustomerService

        # Another tenant
        other = Tenant(
            name="CC Other Tenant",
            name_ar="عميل آخر",
            slug="cc-other-tenant",
            email="other@example.com",
            country="AE",
            subscription_plan="basic",
            default_currency="AED",
            base_currency="AED",
        )
        db_session.add(other)
        db_session.flush()

        other_customer = CustomerService.create_customer(
            name="CC Other Customer",
            phone="0506666666",
            customer_type="partner",
            tenant_id=other.id,
        )
        db_session.flush()

        company_partner = Partner(
            tenant_id=demo_tenant.id,
            name="CC Other Link Partner",
            scope_type="company",
            partner_type="investor",
            share_percentage=Decimal("10"),
            is_active=True,
        )
        db_session.add(company_partner)
        db_session.flush()

        # Cross-tenant link must be refused
        ok = PartnerService.link_product_partner(company_partner.id, other_customer.id, tenant_id=demo_tenant.id)
        print(f"\n[DIAG] cross-tenant link: ok={ok} (must be False)")
        assert ok is False, "cross-tenant link must be refused"
