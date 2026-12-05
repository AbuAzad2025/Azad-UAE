"""additive optional Customer linking for Supplier and company-level Partner

Revision ID: x1y2z3a4b5c6
Revises: t0u1v2w3x4y5
Create Date: 2026-12-04

Minimal additive schema change for the approved optional customer-linking
feature. Two nullable ``customer_id`` columns are added:

* ``suppliers.customer_id`` -> ``customers.id``
* ``partners.customer_id``  -> ``customers.id``

Both default to NULL, so every existing unlinked Supplier/Partner keeps
working unchanged (backward compatibility). Nothing is auto-populated or
backfilled. ``ondelete=SET NULL`` guarantees that removing a Customer can
never delete or alter the Supplier/Partner, and no financial foreign key is
touched. ``Customer.partner_id`` (commission dual-role) is unaffected.

A unique constraint on (tenant_id, customer_id) enforces one linked Customer
per commercial role per tenant (NULL customer_id values are not unique in
PostgreSQL, so multiple unlinked records remain allowed). The same Customer
may still be linked to both a Supplier and a company-level Partner (different
tables).
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "x1y2z3a4b5c6"
down_revision = "t0u1v2w3x4y5"
branch_labels = None
depends_on = None

_FK_SUPPLIERS = "fk_suppliers_customer_id"
_FK_PARTNERS = "fk_partners_customer_id"
_IX_SUPPLIERS = "ix_suppliers_customer_id"
_IX_PARTNERS = "ix_partners_customer_id"
_UQ_SUPPLIERS = "uq_suppliers_tenant_customer"
_UQ_PARTNERS = "uq_partners_tenant_customer"


def upgrade():
    with op.batch_alter_table("suppliers") as batch_op:
        batch_op.add_column(sa.Column("customer_id", sa.Integer(), nullable=True))
        batch_op.create_index(_IX_SUPPLIERS, ["customer_id"])
        batch_op.create_foreign_key(
            _FK_SUPPLIERS,
            "customers",
            ["customer_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_unique_constraint(_UQ_SUPPLIERS, ["tenant_id", "customer_id"])
    with op.batch_alter_table("partners") as batch_op:
        batch_op.add_column(sa.Column("customer_id", sa.Integer(), nullable=True))
        batch_op.create_index(_IX_PARTNERS, ["customer_id"])
        batch_op.create_foreign_key(
            _FK_PARTNERS,
            "customers",
            ["customer_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_unique_constraint(_UQ_PARTNERS, ["tenant_id", "customer_id"])


def downgrade():
    with op.batch_alter_table("partners") as batch_op:
        batch_op.drop_constraint(_UQ_PARTNERS, type_="unique")
        batch_op.drop_constraint(_FK_PARTNERS, type_="foreignkey")
        batch_op.drop_index(_IX_PARTNERS)
        batch_op.drop_column("customer_id")
    with op.batch_alter_table("suppliers") as batch_op:
        batch_op.drop_constraint(_UQ_SUPPLIERS, type_="unique")
        batch_op.drop_constraint(_FK_SUPPLIERS, type_="foreignkey")
        batch_op.drop_index(_IX_SUPPLIERS)
        batch_op.drop_column("customer_id")
