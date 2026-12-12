"""engine(phase1): CHECK constraints - unsigned money and prices cannot be negative.

A negative *price* or *amount owed* is never a legitimate row: it is a bug, a bad
import or a mis-keyed decimal. The database is the right place to refuse it, because
an application-level check is bypassed by every bulk path.

What this revision deliberately does NOT constrain
--------------------------------------------------
A first draft swept information_schema for money-ish column names and constrained 85
of them. The suite then failed in 58 places, and every failure was the database being
*correct*:

* ``gl_journal_lines.amount`` / ``amount_aed`` - the model computes
  ``amount = original_debit - original_credit``, so a credit line is legitimately
  negative. Constraining it rejected valid postings.
* ``stock_movements.quantity`` and ``product_warehouse_costs.total_quantity`` - a
  movement is signed by its movement_type; a sale stores a negative quantity.
* ``product_cost_history.old/new_total_quantity`` - a running balance that goes
  negative when a weighted average cost is retrospectively recomputed downward.
* ``bank_statement_lines.amount`` - a bank debit is negative against our books.
* balances, variances, discounts, rates - negative by definition in some states.

So the list below is money that is unsigned by business rule: what a customer paid,
what an invoice totals, what a line is priced at. It was reviewed by hand rather
than pattern-matched, and every entry here is a quantity a user typed as a positive
number.

Locking behaviour - the reason this is written the way it is:

* ``ADD CONSTRAINT ... CHECK (...) NOT VALID`` takes only SHARE UPDATE EXCLUSIVE and
  **does not scan the table**, so it returns instantly on a live ledger.
* ``VALIDATE CONSTRAINT`` then scans under the same lock, which still permits
  concurrent reads and writes, so a deployment never blocks trading.
* the scan runs per table with a commit between tables rather than one long
  transaction holding the lock across the whole ledger.

Both statements are idempotent (guarded through pg_constraint), and a table whose
existing rows violate the rule is left NOT VALID and reported rather than failing the
deployment: PostgreSQL still enforces the rule on every new and updated row, and
VALIDATE is retried once the legacy rows are cleaned up.
"""

from __future__ import annotations

import warnings

import sqlalchemy as sa
from alembic import op

revision = "c0d1e2f3a4b5"
down_revision = "a1b2c3d4"
branch_labels = None
depends_on = None

# (table, column) pairs owned by this revision - reviewed, not swept.
CHECKS: tuple[tuple[str, str], ...] = (
    ("card_payments", "amount"),
    ("cash_boxes", "current_balance"),
    ("cheques", "amount"),
    ("cheques", "amount_aed"),
    ("cheques", "actual_amount_aed"),
    ("donations", "amount_usd"),
    ("donations", "amount_crypto"),
    ("expenses", "amount"),
    ("expenses", "amount_aed"),
    ("fixed_assets", "purchase_price"),
    ("fixed_assets", "disposal_price"),
    ("fixed_assets", "salvage_value"),
    ("fixed_assets", "accumulated_depreciation"),
    ("gl_journal_entries", "total_debit"),
    ("gl_journal_entries", "total_credit"),
    ("payment_vault", "min_donation_amount"),
    ("payment_vault", "max_donation_amount"),
    ("payments", "amount"),
    ("payments", "amount_aed"),
    ("pos_cash_movements", "amount"),
    ("pos_sessions", "total_sales"),
    ("pos_sessions", "total_cash_sales"),
    ("pos_sessions", "total_card_sales"),
    ("pos_sessions", "total_pay_ins"),
    ("pos_sessions", "total_pay_outs"),
    ("product_returns", "total_amount"),
    ("products", "cost_price"),
    ("products", "regular_price"),
    ("products", "merchant_price"),
    ("products", "partner_price"),
    ("purchase_orders", "total_amount"),
    ("purchases", "total_amount"),
    ("receipts", "amount"),
    ("receipts", "amount_aed"),
    ("sales", "total_amount"),
    ("sales", "subtotal"),
    ("sales", "paid_amount"),
    ("sales", "paid_amount_aed"),
    ("sales", "tax_amount"),
    ("sales", "taxable_amount"),
)


def _constraint_name(table: str, column: str) -> str:
    return f"ck_{table}_{column}_nonneg"


def _existing(conn) -> set[str]:
    if conn.dialect.name == "sqlite":
        # No pg_constraint on SQLite: named CHECKs live in the table DDL.
        import re as _re

        found: set[str] = set()
        for (sql,) in conn.execute(sa.text("SELECT sql FROM sqlite_master WHERE type='table'")):
            found.update(_re.findall(r'CONSTRAINT\s+"?(\w+)"?\s+CHECK', sql or "", flags=_re.I))
        return found
    return {r[0] for r in conn.execute(sa.text("SELECT conname FROM pg_constraint WHERE contype = 'c'"))}


def _columns_present(conn, table: str, column: str) -> bool:
    if conn.dialect.name == "sqlite":
        rows = conn.execute(sa.text(f'PRAGMA table_info("{table}")')).fetchall()
        return column in {row[1] for row in rows}
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).scalar()
    )


def _violations(conn, table: str, column: str) -> int:
    return int(conn.execute(sa.text(f'SELECT count(*) FROM "{table}" WHERE "{column}" < 0')).scalar() or 0)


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


def _upgrade_impl() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # No NOT VALID/VALIDATE two-phase on SQLite; batch-recreate each
        # table with its missing CHECKs (fresh-install databases are empty
        # at this point in the chain, so no violation scan is needed).
        existing = _existing(bind)
        by_table: dict[str, list[str]] = {}
        for table, column in CHECKS:
            if _columns_present(bind, table, column) and _constraint_name(table, column) not in existing:
                by_table.setdefault(table, []).append(column)
        for table, columns in by_table.items():
            with op.batch_alter_table(table, schema=None) as batch_op:
                for column in columns:
                    batch_op.create_check_constraint(
                        _constraint_name(table, column),
                        sa.text(f'"{column}" >= 0'),
                    )
        return
    existing = _existing(bind)
    # 1. Attach without scanning: brief lock, no table scan.
    for table, column in CHECKS:
        if not _columns_present(bind, table, column):
            continue
        name = _constraint_name(table, column)
        if name in existing:
            continue
        op.execute(f'ALTER TABLE "{table}" ADD CONSTRAINT "{name}" CHECK ("{column}" >= 0) NOT VALID')

    # 2. Validate per table, committing between tables so no single transaction
    #    holds the scan lock across the ledger.
    for table in sorted({t for t, _ in CHECKS}):
        op.execute(sa.text("COMMIT"))
        for column in sorted(c for t, c in CHECKS if t == table):
            name = _constraint_name(table, column)
            if name not in _existing(bind):
                continue
            bad = _violations(bind, table, column)
            if bad:
                # Leave it NOT VALID rather than fail the deployment: PostgreSQL
                # still enforces the rule on new/updated rows, and VALIDATE is
                # retried once the offending legacy rows are cleaned up.
                warnings.warn(
                    f"{name} left NOT VALID: {bad} existing row(s) have {column} < 0",
                    stacklevel=2,
                )
                continue
            op.execute(f'ALTER TABLE "{table}" VALIDATE CONSTRAINT "{name}"')


def downgrade():
    _sqlite_view_guard(_downgrade_impl)


def _downgrade_impl() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        existing = _existing(bind)
        by_table: dict[str, list[str]] = {}
        for table, column in CHECKS:
            name = _constraint_name(table, column)
            if name in existing and _columns_present(bind, table, column):
                by_table.setdefault(table, []).append(name)
        for table, names in by_table.items():
            with op.batch_alter_table(table, schema=None) as batch_op:
                for name in names:
                    batch_op.drop_constraint(name, type_="check")
        return
    existing = _existing(bind)
    for table, column in CHECKS:
        name = _constraint_name(table, column)
        if name in existing and _columns_present(bind, table, column):
            op.execute(f'ALTER TABLE "{table}" DROP CONSTRAINT "{name}"')
