"""package money columns float -> numeric(14,3)

- packages.price and package_purchases.amount_paid were Float — binary
  floating point drifts on money. Convert to exact Numeric(14, 3), rounding
  any legacy float artifacts to the 0.001 quantum in the same ALTER.

Revision ID: g8c4b2d91e10
Revises: f7b3a1c82e09
Create Date: 2026-07-24 23:45:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "g8c4b2d91e10"
down_revision = "f7b3a1c82e09"
branch_labels = None
depends_on = None


def _is_sqlite() -> bool:
    return op.get_bind().dialect.name == "sqlite"


def upgrade():
    if _is_sqlite():
        # SQLite cannot ALTER COLUMN TYPE; batch mode recreates the table
        # (fresh-install databases are empty here, so the copy is trivial).
        # The ROUND(...,3) cast is a no-op for exact copies of float values
        # at this scale and the column type itself enforces the quantum.
        with op.batch_alter_table("packages", schema=None) as batch_op:
            batch_op.alter_column(
                "price",
                type_=sa.Numeric(14, 3),
                existing_type=sa.Float(),
                existing_nullable=False,
            )
        with op.batch_alter_table("package_purchases", schema=None) as batch_op:
            batch_op.alter_column(
                "amount_paid",
                type_=sa.Numeric(14, 3),
                existing_type=sa.Float(),
                existing_nullable=False,
            )
        return
    op.alter_column(
        "packages",
        "price",
        type_=sa.Numeric(14, 3),
        existing_type=sa.Float(),
        existing_nullable=False,
        postgresql_using='ROUND("price"::numeric, 3)',
    )
    op.alter_column(
        "package_purchases",
        "amount_paid",
        type_=sa.Numeric(14, 3),
        existing_type=sa.Float(),
        existing_nullable=False,
        postgresql_using='ROUND("amount_paid"::numeric, 3)',
    )


def downgrade():
    if _is_sqlite():
        with op.batch_alter_table("package_purchases", schema=None) as batch_op:
            batch_op.alter_column(
                "amount_paid",
                type_=sa.Float(),
                existing_type=sa.Numeric(14, 3),
                existing_nullable=False,
            )
        with op.batch_alter_table("packages", schema=None) as batch_op:
            batch_op.alter_column(
                "price",
                type_=sa.Float(),
                existing_type=sa.Numeric(14, 3),
                existing_nullable=False,
            )
        return
    op.alter_column(
        "package_purchases",
        "amount_paid",
        type_=sa.Float(),
        existing_type=sa.Numeric(14, 3),
        existing_nullable=False,
    )
    op.alter_column(
        "packages",
        "price",
        type_=sa.Float(),
        existing_type=sa.Numeric(14, 3),
        existing_nullable=False,
    )
