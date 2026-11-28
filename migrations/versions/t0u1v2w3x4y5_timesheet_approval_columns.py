"""Add approval state to project timesheets.

The project timesheet model now records whether logged hours are pending,
approved or rejected, and who approved them. Migrated databases lack these
columns while fresh ``create_all()`` databases have them, so schema parity
would otherwise fail and every timesheet read would raise UndefinedColumn.

Existing rows are treated as approved so historical effort is not zeroed.
The revision is idempotent: columns and the index are added only when absent.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "t0u1v2w3x4y5"
down_revision = "p6q7r8s9t0u1"
branch_labels = None
depends_on = None

TABLE = "timesheets"
INDEX = "ix_timesheets_status"


def _columns(conn) -> set[str]:
    tables = set(sa.inspect(conn).get_table_names())
    if TABLE not in tables:
        return set()
    return {column["name"] for column in sa.inspect(conn).get_columns(TABLE)}


def _indexes(conn) -> set[str]:
    tables = set(sa.inspect(conn).get_table_names())
    if TABLE not in tables:
        return set()
    return {index.get("name") for index in sa.inspect(conn).get_indexes(TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    columns = _columns(conn)
    additions: list[tuple[str, sa.types.TypeEngine]] = []
    if "status" not in columns:
        additions.append(("status", sa.String(length=20)))
    if "approved_by" not in columns:
        additions.append(("approved_by", sa.Integer()))
    if "approved_at" not in columns:
        additions.append(("approved_at", sa.DateTime(timezone=True)))

    if additions:
        with op.batch_alter_table(TABLE) as batch:
            for name, column_type in additions:
                batch.add_column(sa.Column(name, column_type, nullable=True))

    if "status" in columns or any(name == "status" for name, _ in additions):
        op.execute(sa.text(f"UPDATE {TABLE} SET status='approved' WHERE status IS NULL"))

    if INDEX not in _indexes(conn):
        with op.batch_alter_table(TABLE) as batch:
            batch.create_index(INDEX, ["status"], unique=False)


def downgrade() -> None:
    conn = op.get_bind()
    if INDEX in _indexes(conn):
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_index(INDEX)

    columns = _columns(conn)
    removals = [name for name in ("approved_at", "approved_by", "status") if name in columns]
    if removals:
        with op.batch_alter_table(TABLE) as batch:
            for name in removals:
                batch.drop_column(name)
