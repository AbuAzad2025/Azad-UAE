"""Seed the document sequences for documents that still used MAX+1.

``generate_number`` only routes a model through the locked
``DocumentSequenceService`` counter when ``_model_field_to_sequence_code``
knows it. ``Expense`` and ``ProductReturn`` were missing from that map, so
they fell back to a ``MAX+1`` read that two concurrent requests can both win;
the unique constraint then rejects the loser (a duplicate expense number was
reproduced twice on the audit database). The mapping now includes them, so
each tenant's counter is seeded above the highest number already issued and
kept monotonic (the allocation year stays inside the number), exactly like
the journal-entry counter fixed for AUD-029.

Only tenants that already have such documents get a row; a fresh
installation starts from 1 with no row at all.

Revision ID: y2z3a4b5c6d7
Revises: x1y2z3a4b5c6
"""

from datetime import UTC, datetime

from alembic import op
from sqlalchemy import text

revision = "y2z3a4b5c6d7"
down_revision = "x1y2z3a4b5c6"
branch_labels = None
depends_on = None

# code -> (literal read query, prefix). The statements are literals, not built
# from identifiers at run time, so there is no injectable SQL here.
SEEDS = {
    "expense": (
        "SELECT tenant_id, expense_number FROM expenses WHERE expense_number IS NOT NULL",
        "EXP",
    ),
    "return": (
        "SELECT tenant_id, return_number FROM product_returns WHERE return_number IS NOT NULL",
        "RET",
    ),
}


def _suffix(number) -> int:
    tail = str(number or "").rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def upgrade():
    bind = op.get_bind()
    stamp = datetime.now(UTC).replace(tzinfo=None)
    for code, (read_query, prefix) in SEEDS.items():
        rows = bind.execute(text(read_query)).fetchall()
        highest: dict[int, int] = {}
        for tenant_id, number in rows:
            tid = int(tenant_id)
            highest[tid] = max(highest.get(tid, 0), _suffix(number))
        for tenant_id, last in sorted(highest.items()):
            existing = bind.execute(
                text("SELECT id, counter FROM document_sequences WHERE tenant_id = :t AND code = :c"),
                {"t": tenant_id, "c": code},
            ).fetchone()
            if existing:
                if int(existing[1] or 0) < last + 1:
                    bind.execute(
                        text("UPDATE document_sequences SET counter = :n, counter_reset = 'never' WHERE id = :id"),
                        {"n": last + 1, "id": existing[0]},
                    )
                else:
                    bind.execute(
                        text("UPDATE document_sequences SET counter_reset = 'never' WHERE id = :id"),
                        {"id": existing[0]},
                    )
            else:
                bind.execute(
                    text(
                        "INSERT INTO document_sequences "
                        "(tenant_id, code, name, pattern, prefix, counter, counter_reset, "
                        " branch_scoped, is_active, created_at, updated_at) "
                        "VALUES (:t, :c, :name, :pattern, :prefix, :counter, 'never', "
                        " false, true, :stamp, :stamp)"
                    ),
                    {
                        "t": tenant_id,
                        "c": code,
                        "name": code.replace("_", " ").title(),
                        "pattern": "{prefix}-{year}-{counter:04d}",
                        "prefix": prefix,
                        "counter": last + 1,
                        "stamp": stamp,
                    },
                )


def downgrade():
    """Deliberately one-way.

    The upgrade may have updated a pre-existing row instead of inserting one,
    and deleting a sequence row whose counter was already consumed would
    re-open the duplicate-number race this revision closes.
    """
    pass
