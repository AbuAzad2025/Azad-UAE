"""Widen the HR money columns to the system money precision.

``employees.basic_salary``/``allowances`` and the four ``salary_advances``
amounts were Numeric(10, 2) — the only money columns in the schema below
the canonical (15, 3) the payroll transactions and the GL use. A salary or
an advance above 99,999,999.99 would overflow in PostgreSQL, and the
two-decimal scale rounded half-thousandths differently from every other
money input feeding the same GL entry. Widening is lossless.

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7
"""

import sqlalchemy as sa
from alembic import op

revision = "a3b4c5d6e7f8"
down_revision = "f2a3b4c5d6e7"
branch_labels = None
depends_on = None

COLUMNS = [
    ("employees", "basic_salary"),
    ("employees", "allowances"),
    ("salary_advances", "amount"),
    ("salary_advances", "total_amount"),
    ("salary_advances", "deducted_amount"),
    ("salary_advances", "remaining_amount"),
]


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        # ALTER COLUMN TYPE is unsupported on SQLite; batch mode recreates
        # the (small) tables with the widened type instead.
        for table, column in COLUMNS:
            with op.batch_alter_table(table, schema=None) as batch_op:
                batch_op.alter_column(column, type_=sa.Numeric(15, 3))
        return
    for table, column in COLUMNS:
        op.alter_column(table, column, type_=sa.Numeric(15, 3))


def downgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        for table, column in COLUMNS:
            with op.batch_alter_table(table, schema=None) as batch_op:
                batch_op.alter_column(column, type_=sa.Numeric(10, 2))
        return
    for table, column in COLUMNS:
        op.alter_column(table, column, type_=sa.Numeric(10, 2))
