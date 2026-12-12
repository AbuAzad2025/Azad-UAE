"""Index hygiene over the live model metadata.

A table must never carry two indexes on the exact same column set: the
second one costs write time and storage for zero read benefit, and it is
how the squash baseline quietly doubled four indexes (two ``idx_...``
declarations plus the automatic ``ix_...`` from ``index=True``).
"""

import collections

import models as _models  # noqa: F401  (registers every mapper)
from extensions import db


def test_no_table_has_duplicate_indexes_on_the_same_columns():
    duplicates = []
    for table_name, table in db.metadata.tables.items():
        by_columns: dict[tuple[str, ...], list[str]] = collections.defaultdict(list)
        for index in table.indexes:
            by_columns[tuple(c.name for c in index.columns)].append(index.name)
        for columns, names in by_columns.items():
            if len(names) > 1:
                duplicates.append(f"{table_name} {columns}: {sorted(names)}")
    assert not duplicates, "duplicate indexes on identical column sets:\n" + "\n".join(sorted(duplicates))


# A single-column index whose column leads a composite (index or unique
# constraint) on the same table is dead weight: the planner answers equality
# lookups on the leading column from the composite. Ninety-three such pairs
# were dropped in b4c5d6e7f8a9. The one survivor is deliberate — its
# composites are declared in the model but not yet migrated, so the single
# is the only tenant index in migrated databases until the reconciliation
# revision creates them.
SHADOW_ALLOWLIST = {("maintenance_warranty_audit", "tenant_id")}


def test_no_single_index_shadowed_by_composite_prefix():
    shadowed = []
    for table_name, table in db.metadata.tables.items():
        composites = [
            tuple(c.name for c in idx.columns) for idx in table.indexes if len(idx.columns) > 1
        ]
        composites += [
            tuple(c.name for c in uc.columns)
            for uc in table.constraints
            if uc.__class__.__name__ == "UniqueConstraint" and len(uc.columns) > 1
        ]
        for idx in table.indexes:
            if len(idx.columns) != 1:
                continue
            column = idx.columns[0].name
            if (table_name, column) in SHADOW_ALLOWLIST:
                continue
            if any(comp and comp[0] == column for comp in composites):
                shadowed.append(f"{table_name}.{column} ({idx.name})")
    assert not shadowed, "single indexes shadowed by a composite prefix:\n" + "\n".join(sorted(shadowed))
