"""Drop single-column indexes shadowed by a composite prefix.

Ninety-three tables carried a single-column index (mostly ``tenant_id``)
alongside a composite index or unique constraint whose first column is the
same. PostgreSQL serves equality lookups on the leading column from the
composite just as well, so the single-column index only taxed every INSERT
and UPDATE. Production statistics confirmed the planner had effectively
stopped using them: 91 had never been scanned, and the two exceptions
(``branches``, ``pos_order_types``) had single-digit/low-double-digit scans
over the cluster's life, all of which the composite prefix answers
identically.

The models no longer declare these indexes (``index=True`` removed, or the
manual ``db.Index`` element dropped where that was the source). The one
remaining shadow pair, ``maintenance_warranty_audit.tenant_id``, is kept
deliberately: its composites are declared in the model but were never
migrated, so until they reach the database the single is the only tenant
index there. A follow-up reconciliation revision creates those composites
and drops the single with them.

Idempotent: DROP INDEX IF EXISTS.

Revision ID: b4c5d6e7f8a9
Revises: a3b4c5d6e7f8
"""

import sqlalchemy as sa
from alembic import op

revision = "b4c5d6e7f8a9"
down_revision = "a3b4c5d6e7f8"
branch_labels = None
depends_on = None

# (index name, table, [column]) — column kept so downgrade can recreate.
DROPPED = [
    ("ix_advanced_expenses_tenant_id", "advanced_expenses", ["tenant_id"]),
    ("ix_archived_records_tenant_id", "archived_records", ["tenant_id"]),
    ("ix_attendances_tenant_id", "attendances", ["tenant_id"]),
    ("ix_audit_logs_tenant_id", "audit_logs", ["tenant_id"]),
    ("ix_azad_platform_fees_tenant_id", "azad_platform_fees", ["tenant_id"]),
    ("ix_azad_subscription_fees_tenant_id", "azad_subscription_fees", ["tenant_id"]),
    ("ix_bank_reconciliations_tenant_id", "bank_reconciliations", ["tenant_id"]),
    ("ix_budgets_tenant_id", "budgets", ["tenant_id"]),
    ("ix_cash_boxes_tenant_id", "cash_boxes", ["tenant_id"]),
    ("ix_cheques_tenant_id", "cheques", ["tenant_id"]),
    ("ix_cost_centers_tenant_id", "cost_centers", ["tenant_id"]),
    ("ix_crm_team_members_tenant_id", "crm_team_members", ["tenant_id"]),
    ("ix_customers_tenant_id", "customers", ["tenant_id"]),
    ("ix_document_sequences_tenant_id", "document_sequences", ["tenant_id"]),
    ("ix_document_snapshots_tenant_id", "document_snapshots", ["tenant_id"]),
    ("ix_e_invoices_tenant_id", "e_invoices", ["tenant_id"]),
    ("ix_email_subscribers_list_id", "email_subscribers", ["list_id"]),
    ("ix_exchange_rate_records_tenant_id", "exchange_rate_records", ["tenant_id"]),
    ("ix_expense_categories_tenant_id", "expense_categories", ["tenant_id"]),
    ("ix_expenses_tenant_id", "expenses", ["tenant_id"]),
    ("ix_fiscal_positions_tenant_id", "fiscal_positions", ["tenant_id"]),
    ("ix_fixed_assets_tenant_id", "fixed_assets", ["tenant_id"]),
    ("ix_gl_account_mappings_tenant_id", "gl_account_mappings", ["tenant_id"]),
    ("ix_gl_accounts_tenant_id", "gl_accounts", ["tenant_id"]),
    ("ix_gl_journal_entries_tenant_id", "gl_journal_entries", ["tenant_id"]),
    ("ix_gl_journal_lines_tenant_id", "gl_journal_lines", ["tenant_id"]),
    ("ix_gl_periods_tenant_id", "gl_periods", ["tenant_id"]),
    ("ix_goods_receipts_tenant_id", "goods_receipts", ["tenant_id"]),
    ("ix_idempotency_keys_tenant_id", "idempotency_keys", ["tenant_id"]),
    ("ix_industry_field_definitions_industry_code", "industry_field_definitions", ["industry_code"]),
    ("ix_integration_settings_tenant_id", "integration_settings", ["tenant_id"]),
    ("ix_leave_balances_tenant_id", "leave_balances", ["tenant_id"]),
    ("ix_maintenance_device_registry_tenant_id", "maintenance_device_registry", ["tenant_id"]),
    ("ix_maintenance_invoices_tenant_id", "maintenance_invoices", ["tenant_id"]),
    ("ix_maintenance_order_lines_tenant_id", "maintenance_order_lines", ["tenant_id"]),
    ("ix_maintenance_order_services_tenant_id", "maintenance_order_services", ["tenant_id"]),
    ("ix_maintenance_order_status_logs_tenant_id", "maintenance_order_status_logs", ["tenant_id"]),
    ("ix_maintenance_orders_tenant_id", "maintenance_orders", ["tenant_id"]),
    ("ix_maintenance_purchase_order_lines_tenant_id", "maintenance_purchase_order_lines", ["tenant_id"]),
    ("ix_maintenance_purchase_orders_tenant_id", "maintenance_purchase_orders", ["tenant_id"]),
    ("ix_maintenance_receipts_tenant_id", "maintenance_receipts", ["tenant_id"]),
    ("ix_maintenance_return_lines_tenant_id", "maintenance_return_lines", ["tenant_id"]),
    ("ix_maintenance_returns_tenant_id", "maintenance_returns", ["tenant_id"]),
    ("ix_maintenance_services_tenant_id", "maintenance_services", ["tenant_id"]),
    ("ix_partners_tenant_id", "partners", ["tenant_id"]),
    ("ix_payments_tenant_id", "payments", ["tenant_id"]),
    ("ix_payroll_transactions_tenant_id", "payroll_transactions", ["tenant_id"]),
    ("ix_pos_carts_tenant_id", "pos_carts", ["tenant_id"]),
    ("ix_pos_cash_movements_tenant_id", "pos_cash_movements", ["tenant_id"]),
    ("ix_pos_override_tokens_tenant_id", "pos_override_tokens", ["tenant_id"]),
    ("ix_pos_sessions_tenant_id", "pos_sessions", ["tenant_id"]),
    ("ix_pos_shifts_tenant_id", "pos_shifts", ["tenant_id"]),
    ("ix_product_categories_tenant_id", "product_categories", ["tenant_id"]),
    ("ix_product_images_tenant_id", "product_images", ["tenant_id"]),
    ("idx_product_partner_product", "product_partners", ["product_id"]),
    ("ix_product_price_tiers_tenant_id", "product_price_tiers", ["tenant_id"]),
    ("ix_product_returns_tenant_id", "product_returns", ["tenant_id"]),
    ("ix_product_serials_tenant_id", "product_serials", ["tenant_id"]),
    ("ix_products_tenant_id", "products", ["tenant_id"]),
    ("ix_profit_centers_tenant_id", "profit_centers", ["tenant_id"]),
    ("ix_project_members_project_id", "project_members", ["project_id"]),
    ("ix_purchase_orders_tenant_id", "purchase_orders", ["tenant_id"]),
    ("ix_purchase_requisitions_tenant_id", "purchase_requisitions", ["tenant_id"]),
    ("ix_purchase_returns_tenant_id", "purchase_returns", ["tenant_id"]),
    ("ix_purchases_tenant_id", "purchases", ["tenant_id"]),
    ("ix_quotations_tenant_id", "quotations", ["tenant_id"]),
    ("ix_receipts_tenant_id", "receipts", ["tenant_id"]),
    ("ix_sale_lines_tenant_id", "sale_lines", ["tenant_id"]),
    ("ix_sales_tenant_id", "sales", ["tenant_id"]),
    ("ix_shipments_tenant_id", "shipments", ["tenant_id"]),
    ("ix_shop_abandoned_carts_tenant_id", "shop_abandoned_carts", ["tenant_id"]),
    ("ix_shop_customer_accounts_tenant_id", "shop_customer_accounts", ["tenant_id"]),
    ("ix_shop_newsletters_tenant_id", "shop_newsletters", ["tenant_id"]),
    ("ix_shop_product_variants_product_id", "shop_product_variants", ["product_id"]),
    ("ix_shop_product_variants_tenant_id", "shop_product_variants", ["tenant_id"]),
    ("ix_shop_reviews_tenant_id", "shop_reviews", ["tenant_id"]),
    ("ix_shop_saved_payments_tenant_id", "shop_saved_payments", ["tenant_id"]),
    ("ix_shop_stock_alerts_tenant_id", "shop_stock_alerts", ["tenant_id"]),
    ("ix_shop_wishlist_account_id", "shop_wishlist", ["account_id"]),
    ("ix_shop_wishlist_tenant_id", "shop_wishlist", ["tenant_id"]),
    ("ix_store_coupons_tenant_id", "store_coupons", ["tenant_id"]),
    ("ix_store_payment_methods_tenant_id", "store_payment_methods", ["tenant_id"]),
    ("ix_store_product_prices_tenant_id", "store_product_prices", ["tenant_id"]),
    ("ix_store_provisional_orders_tenant_id", "store_provisional_orders", ["tenant_id"]),
    ("ix_sync_batches_tenant_id", "sync_batches", ["tenant_id"]),
    ("idx_tenant_secrets_tenant", "tenant_secrets", ["tenant_id"]),
    ("ix_tenant_stores_is_enabled", "tenant_stores", ["is_enabled"]),
    ("ix_user_dashboard_layouts_tenant_id", "user_dashboard_layouts", ["tenant_id"]),
    ("ix_users_tenant_id", "users", ["tenant_id"]),
    ("ix_warehouse_transfers_tenant_id", "warehouse_transfers", ["tenant_id"]),
    ("ix_warehouses_tenant_id", "warehouses", ["tenant_id"]),
    ("ix_branches_tenant_id", "branches", ["tenant_id"]),
    ("ix_pos_order_types_tenant_id", "pos_order_types", ["tenant_id"])
]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite test databases are built from metadata, which no longer
        # declares these indexes; nothing to drop.
        return
    for index_name, _table, _columns in DROPPED:
        op.execute(sa.text(f"DROP INDEX IF EXISTS {index_name}"))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for index_name, table, columns in DROPPED:
        op.create_index(index_name, table, columns, unique=False)
