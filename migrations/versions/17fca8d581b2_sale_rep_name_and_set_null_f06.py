"""sale rep name and set null F-06

Revision ID: 17fca8d581b2
Revises: e4506d215617
Create Date: 2026-08-31

F-06: Make sales_rep_id SET NULL and add sales_rep_name text.
Ownership remains seller_id; rep is optional (FK or text), defaults to seller.
"""

import contextlib

import sqlalchemy as sa
from alembic import op

revision = "17fca8d581b2"
down_revision = "e4506d215617"
branch_labels = None
depends_on = None


def _column_exists(table: str, column: str) -> bool:
    from sqlalchemy import inspect

    bind = op.get_bind()
    insp = inspect(bind)
    try:
        cols = [c["name"] for c in insp.get_columns(table)]
        return column in cols
    except Exception:
        return False


def _fk_exists(table: str, fk_name: str) -> bool:
    from sqlalchemy import inspect

    bind = op.get_bind()
    insp = inspect(bind)
    try:
        fks = insp.get_foreign_keys(table)
        return any(fk["name"] == fk_name for fk in fks)
    except Exception:
        return False


def _sqlite_view_guard(fn):
    """Run fn with reconciliation views temporarily dropped on SQLite.

    Batch table recreation renames the old table away momentarily, which
    SQLite validates against dependent views and rejects ("error in view
    ... no such table"). Dropping and recreating the views around the
    recreation avoids the dangling reference. PostgreSQL is unaffected.
    """
    if op.get_bind().dialect.name != "sqlite":
        fn()
        return
    views = op.get_bind().execute(
        sa.text(
            "SELECT name, sql FROM sqlite_master WHERE type='view' "
            "AND name IN ('v_product_stock_reconciliation', 'v_customer_balance_reconciliation')"
        )
    ).fetchall()
    for name, _sql in views:
        op.execute(sa.text(f'DROP VIEW IF EXISTS "{name}"'))
    try:
        fn()
    finally:
        for _name, sql in views:
            if sql:
                op.execute(sa.text(sql))


def upgrade():
    _sqlite_view_guard(_upgrade_impl)


def _upgrade_impl():
    # Add sales_rep_name
    if not _column_exists("sales", "sales_rep_name"):
        with op.batch_alter_table("sales", schema=None) as batch_op:
            batch_op.add_column(sa.Column("sales_rep_name", sa.String(length=200), nullable=True))

    # Change sales_rep_id FK ondelete to SET NULL (if currently RESTRICT)
    if _column_exists("sales", "sales_rep_id"):
        from sqlalchemy import inspect

        bind = op.get_bind()
        insp = inspect(bind)
        # Find existing FK name for sales_rep_id
        fk_name = None
        try:
            for fk in insp.get_foreign_keys("sales"):
                if "sales_rep_id" in fk.get("constrained_columns", []):
                    fk_name = fk["name"]
                    break
        except Exception:
            fk_name = None
        if fk_name:
            with contextlib.suppress(Exception):
                op.execute(sa.text(f'ALTER TABLE sales DROP CONSTRAINT "{fk_name}"'))
        # Now ensure SET NULL FK exists (idempotent) — use name expected by downgrade of 313
        with op.batch_alter_table("sales", schema=None) as batch_op, contextlib.suppress(Exception):
            batch_op.create_foreign_key(
                "fk_sales_sales_rep_id",
                "users",
                ["sales_rep_id"],
                ["id"],
                ondelete="SET NULL",
            )


def downgrade():
    _sqlite_view_guard(_downgrade_impl)


def _downgrade_impl():
    if _column_exists("sales", "sales_rep_name"):
        with op.batch_alter_table("sales", schema=None) as batch_op:
            batch_op.drop_column("sales_rep_name")

    # Revert FK to RESTRICT — must match name expected by 313 downgrade
    if _column_exists("sales", "sales_rep_id"):
        from sqlalchemy import inspect as _inspect

        bind = op.get_bind()
        insp = _inspect(bind)
        fk_name = None
        try:
            for fk in insp.get_foreign_keys("sales"):
                if "sales_rep_id" in fk.get("constrained_columns", []):
                    fk_name = fk["name"]
                    break
        except Exception:
            fk_name = None
        if fk_name:
            with contextlib.suppress(Exception):
                op.execute(sa.text(f'ALTER TABLE sales DROP CONSTRAINT "{fk_name}"'))
        with op.batch_alter_table("sales", schema=None) as batch_op, contextlib.suppress(Exception):
            batch_op.create_foreign_key(
                "fk_sales_sales_rep_id_rest",
                "users",
                ["sales_rep_id"],
                ["id"],
                ondelete="RESTRICT",
            )
