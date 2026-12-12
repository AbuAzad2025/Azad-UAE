"""Drop exact-duplicate indexes left by the squash baseline.

``product_partners`` and ``shipment_lines`` each carried two indexes on the
same single column: a named ``idx_...``/``ix_...`` index declared in the
model's ``__table_args__`` and the automatic ``ix_<table>_<column>`` index
from ``index=True`` on the column. The baseline migration created both, so
every migrated database maintains the pair twice (write cost, storage, and
planner noise) for zero read benefit. The models now declare only the named
indexes; this revision drops the automatic duplicates that exist in
migrated databases. The remaining duplicate pairs (``pos_cash_movements``,
``shipments``, ``tenant_secrets``) were model-only phantoms that no migration
ever created, so they need no DDL.

Idempotent: DROP INDEX IF EXISTS, so a database built after the model fix
(or one where an index was already removed by hand) upgrades cleanly.

Revision ID: f2a3b4c5d6e7
Revises: c6d7e8f9a0b1
"""

import sqlalchemy as sa
from alembic import op

revision = "f2a3b4c5d6e7"
down_revision = "c6d7e8f9a0b1"
branch_labels = None
depends_on = None

# (index name, table, columns) — the columns the kept named index covers.
DUPLICATES = [
    ("ix_product_partners_product_id", "product_partners", ["product_id"]),
    ("ix_product_partners_partner_customer_id", "product_partners", ["partner_customer_id"]),
    ("ix_shipment_lines_product_id", "shipment_lines", ["product_id"]),
    ("ix_shipment_lines_shipment_id", "shipment_lines", ["shipment_id"]),
]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite test databases are built from metadata, which no longer
        # declares these indexes; nothing to drop.
        return
    for index_name, _table, _columns in DUPLICATES:
        op.execute(sa.text(f"DROP INDEX IF EXISTS {index_name}"))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for index_name, table, columns in DUPLICATES:
        op.create_index(index_name, table, columns, unique=False)
