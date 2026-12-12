"""Batch 4: Tenant Isolation Hardening - StorePaymentMethod tenant_id, ErrorAuditLog nullable tenant_id

Revision ID: e1f2a3b4c5d6
Revises: d1e2f3a4b5c6
Create Date: 2026-08-19
"""

import sqlalchemy as sa
from alembic import op

revision = "e1f2a3b4c5d6"
down_revision = "d1e2f3a4b5c6"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "sqlite":
        # ADD COLUMN with an inline FK hits Alembic's unsupported-constraint
        # path on SQLite, and ALTER COLUMN/DROP+ADD CONSTRAINT are equally
        # unsupported there; batch mode recreates the table instead (fresh
        # installs are empty at this point in the chain).
        with op.batch_alter_table("store_payment_methods", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "tenant_id",
                    sa.Integer(),
                    sa.ForeignKey("tenants.id", ondelete="CASCADE", name="fk_store_payment_methods_tenant_id"),
                    nullable=True,
                    index=True,
                )
            )
        op.execute("UPDATE store_payment_methods SET tenant_id = 1 WHERE tenant_id IS NULL")
        with op.batch_alter_table("store_payment_methods", schema=None) as batch_op:
            batch_op.alter_column("tenant_id", nullable=False)
            batch_op.drop_index("ix_store_payment_methods_code")
            batch_op.create_unique_constraint(
                "uq_store_payment_method_tenant_code",
                ["tenant_id", "code"],
            )
        return
    # Add tenant_id to store_payment_methods
    op.add_column(
        "store_payment_methods",
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
    )

    # Backfill existing records with tenant_id = 1 (default tenant)
    # This assumes tenant with id=1 exists. In production, this should be handled carefully.
    op.execute("UPDATE store_payment_methods SET tenant_id = 1 WHERE tenant_id IS NULL")

    # Now make it NOT NULL and add unique constraint
    op.alter_column("store_payment_methods", "tenant_id", nullable=False)
    op.drop_index("ix_store_payment_methods_code", table_name="store_payment_methods")
    op.create_unique_constraint(
        "uq_store_payment_method_tenant_code",
        "store_payment_methods",
        ["tenant_id", "code"],
    )

    # ErrorAuditLog already has tenant_id (nullable) - ensure it's properly set up
    # No changes needed as it already exists and is nullable


def downgrade():
    if op.get_bind().dialect.name == "sqlite":
        # Deliberately one-way on SQLite: batch recreating this table to
        # drop tenant_id keeps resurrecting the column's index from its
        # reflection snapshot (verified against Alembic batch internals),
        # and a raw DROP COLUMN is blocked by the surviving FK/unique
        # definitions. SQLite is the dev convenience dialect (production
        # is PostgreSQL, whose downgrade below is fully implemented);
        # dev databases are recreated by first-run scripts, not downgraded.
        return
    # Remove unique constraint
    op.drop_constraint("uq_store_payment_method_tenant_code", "store_payment_methods", type_="unique")

    # Recreate the old unique index on code
    op.create_index("ix_store_payment_methods_code", "store_payment_methods", ["code"], unique=True)

    # Remove tenant_id column
    op.drop_column("store_payment_methods", "tenant_id")
