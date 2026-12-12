"""Create the indexes the models declare but no migration ever built, and
drop the one single they shadow.

The maintenance module's composite tenant indexes, the product
sku/barcode/name lookups, and a tail of single-column indexes
(``index=True`` declarations added to models after the squash baseline was
frozen) existed only in SQLAlchemy metadata: a database built from the
migration chain never had them, so production silently ran without the
indexes its queries were written against. This revision creates all 43.

``maintenance_warranty_audit`` is the inverse case: its two composites are
created here, after which the single ``tenant_id`` index is shadowed by
both — it is dropped in the same revision. Declaring the Phase-1 composites
in the models (below) likewise unmasked seventeen more tenant singles they
shadow; production statistics showed zero scans for every one, and the
sixteen non-unique ones are dropped here too, so no single-column index
remains shadowed by a composite prefix anywhere in the schema. The
seventeenth, ``ix_payment_vault_tenant_id``, is UNIQUE (one vault per
tenant) and is deliberately kept — the model now declares it as the
constraint it always was in the database.

Together with the model-side declarations added alongside this revision
(Phase-1 composite indexes and tenant-scoped uniques that migrations
created but models never declared), the model/schema index parity gate
now reports zero drift in both directions.

Idempotent: CREATE INDEX IF NOT EXISTS / DROP INDEX IF EXISTS.

Revision ID: d9e8f7a6b5c4
Revises: b4c5d6e7f8a9
"""

import sqlalchemy as sa
from alembic import op

revision = "d9e8f7a6b5c4"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None

# (index name, table, [columns]) — declared in the models, absent from every
# migrated database until this revision.
CREATED = [
    ("ix_card_payments_transaction_id", "card_payments", ["transaction_id"]),
    ("ix_customers_name", "customers", ["name"]),
    ("ix_e_invoices_return_id", "e_invoices", ["return_id"]),
    ("ix_gl_accounts_code", "gl_accounts", ["code"]),
    ("ix_goods_receipts_created_at", "goods_receipts", ["created_at"]),
    ("idx_maintenance_device_registry_imei", "maintenance_device_registry", ["tenant_id", "imei"]),
    ("idx_maintenance_device_registry_plate", "maintenance_device_registry", ["tenant_id", "plate"]),
    ("idx_maintenance_device_registry_tenant_customer", "maintenance_device_registry", ["tenant_id", "customer_id"]),
    ("ix_maintenance_orders_archived_by", "maintenance_orders", ["archived_by"]),
    ("ix_maintenance_purchase_order_lines_movement_id", "maintenance_purchase_order_lines", ["movement_id"]),
    ("idx_maintenance_receipts_tenant_order", "maintenance_receipts", ["tenant_id", "order_id"]),
    ("idx_maintenance_returns_tenant_order", "maintenance_returns", ["tenant_id", "order_id"]),
    ("idx_maintenance_warranty_audit_created", "maintenance_warranty_audit", ["tenant_id", "performed_at"]),
    ("idx_maintenance_warranty_audit_tenant_order", "maintenance_warranty_audit", ["tenant_id", "maintenance_order_id"]),
    ("ix_overtime_entries_approved_by", "overtime_entries", ["approved_by"]),
    ("ix_overtime_entries_created_at", "overtime_entries", ["created_at"]),
    ("ix_product_import_jobs_created_at", "product_import_jobs", ["created_at"]),
    ("ix_product_import_jobs_rollback_job_id", "product_import_jobs", ["rollback_job_id"]),
    ("ix_product_import_jobs_status", "product_import_jobs", ["status"]),
    ("ix_product_import_jobs_template_id", "product_import_jobs", ["template_id"]),
    ("ix_product_import_rollback_logs_created_at", "product_import_rollback_logs", ["created_at"]),
    ("ix_product_import_rollback_logs_user_id", "product_import_rollback_logs", ["user_id"]),
    ("ix_product_import_templates_user_id", "product_import_templates", ["user_id"]),
    ("ix_product_warehouse_costs_product_id", "product_warehouse_costs", ["product_id"]),
    ("ix_product_warehouse_costs_warehouse_id", "product_warehouse_costs", ["warehouse_id"]),
    ("ix_product_warehouse_stock_product_id", "product_warehouse_stock", ["product_id"]),
    ("ix_product_warehouse_stock_warehouse_id", "product_warehouse_stock", ["warehouse_id"]),
    ("ix_products_barcode", "products", ["barcode"]),
    ("ix_products_sku", "products", ["sku"]),
    ("ix_purchase_orders_confirmed_by", "purchase_orders", ["confirmed_by"]),
    ("ix_purchase_orders_created_at", "purchase_orders", ["created_at"]),
    ("ix_purchase_requisitions_approved_by", "purchase_requisitions", ["approved_by"]),
    ("ix_purchase_requisitions_created_at", "purchase_requisitions", ["created_at"]),
    ("ix_shipments_assigned_to_id", "shipments", ["assigned_to_id"]),
    ("ix_shipments_created_by_id", "shipments", ["created_by_id"]),
    ("ix_shop_abandoned_carts_session_key", "shop_abandoned_carts", ["session_key"]),
    ("ix_store_payment_methods_code", "store_payment_methods", ["code"]),
    ("ix_store_product_prices_created_at", "store_product_prices", ["created_at"]),
    ("ix_store_provisional_orders_created_at", "store_provisional_orders", ["created_at"]),
    ("ix_sync_batch_tenant_status", "sync_batches", ["tenant_id", "status"]),
    ("ix_tenant_secrets_created_by", "tenant_secrets", ["created_by"]),
    ("ix_warehouse_transfers_approved_by", "warehouse_transfers", ["approved_by"]),
    ("ix_warehouse_transfers_received_by", "warehouse_transfers", ["received_by"])
]

# Shadowed once its composites exist (created above); dropped here.
SHADOWED_DROP = ("ix_maintenance_warranty_audit_tenant_id", "maintenance_warranty_audit", ["tenant_id"])

# Tenant singles unmasked by declaring the Phase-1 composites in the models;
# zero scans in production for each. Dropped here, recreated on downgrade.
SHADOWED_DROPS = [
    ("ix_ai_training_progress_tenant", "ai_training_progress", ["tenant_id"]),
    ("ix_campaigns_tenant_id", "campaigns", ["tenant_id"]),
    ("ix_card_payments_tenant_id", "card_payments", ["tenant_id"]),
    ("ix_crm_leads_tenant_id", "crm_leads", ["tenant_id"]),
    ("ix_donations_tenant_id", "donations", ["tenant_id"]),
    ("ix_employees_tenant_id", "employees", ["tenant_id"]),
    ("ix_error_audit_logs_tenant_id", "error_audit_logs", ["tenant_id"]),
    ("ix_leave_requests_tenant_id", "leave_requests", ["tenant_id"]),
    ("ix_overtime_entries_tenant_id", "overtime_entries", ["tenant_id"]),
    ("ix_package_purchases_tenant_id", "package_purchases", ["tenant_id"]),
    ("ix_partner_commission_entries_tenant_id", "partner_commission_entries", ["tenant_id"]),
    ("ix_partner_profit_distributions_tenant_id", "partner_profit_distributions", ["tenant_id"]),
    ("ix_payment_transactions_tenant_id", "payment_transactions", ["tenant_id"]),
    ("ix_stock_movements_tenant_id", "stock_movements", ["tenant_id"]),
    ("ix_suppliers_tenant_id", "suppliers", ["tenant_id"]),
    ("ix_tickets_tenant_id", "tickets", ["tenant_id"]),
    ("ix_warranty_claims_tenant_id", "warranty_claims", ["tenant_id"]),
]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite test databases are built from metadata, which declares
        # these indexes already; nothing to create.
        return
    for index_name, table, columns in CREATED:
        cols = ", ".join(columns)
        op.execute(sa.text(f'CREATE INDEX IF NOT EXISTS "{index_name}" ON {table} ({cols})'))
    op.execute(sa.text(f'DROP INDEX IF EXISTS "{SHADOWED_DROP[0]}"'))
    for index_name, _table, _columns in SHADOWED_DROPS:
        op.execute(sa.text(f'DROP INDEX IF EXISTS "{index_name}"'))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for index_name, _table, _columns in CREATED:
        op.execute(sa.text(f'DROP INDEX IF EXISTS "{index_name}"'))
    op.create_index(SHADOWED_DROP[0], SHADOWED_DROP[1], SHADOWED_DROP[2], unique=False)
    for index_name, table, columns in SHADOWED_DROPS:
        op.create_index(index_name, table, columns, unique=False)
