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
