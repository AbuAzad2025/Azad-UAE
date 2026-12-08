"""Attribute a customer refund to the return it settles.

``payments.return_id`` is the minimum relationship that lets the financial
service cap a refund by what the linked return still owes, instead of by the
customer's aggregate credit alone (which lets the same return be refunded
twice when unrelated credit exists). Nullable: every historical payment keeps
NULL and no association is fabricated for it.

Revision ID: a4b5c6d7e8f9
Revises: y2z3a4b5c6d7
"""

import sqlalchemy as sa
from alembic import op

revision = "a4b5c6d7e8f9"
down_revision = "y2z3a4b5c6d7"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("payments") as batch:
        batch.add_column(sa.Column("return_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_payments_return_id", "product_returns", ["return_id"], ["id"], ondelete="RESTRICT")
        batch.create_index("ix_payments_return_id", ["return_id"])


def downgrade():
    with op.batch_alter_table("payments") as batch:
        batch.drop_index("ix_payments_return_id")
        batch.drop_constraint("fk_payments_return_id", type_="foreignkey")
        batch.drop_column("return_id")
