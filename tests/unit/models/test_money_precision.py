"""Money-typing invariants over the live model metadata.

Two rules the schema audit established and this test now pins:

* no column stores money as FLOAT (binary floats cannot represent decimal
  money exactly — every money column is NUMERIC);
* the HR money columns (employee salary/allowances, salary advances) carry
  the canonical money precision Numeric(15, 3) like every other money
  input to the GL, instead of the Numeric(10, 2) they shipped with.
"""

from sqlalchemy import FLOAT, Numeric

import models as _models  # noqa: F401  (registers every mapper)
from extensions import db

MONEY_WORDS = (
    "amount",
    "balance",
    "salary",
    "allowances",
    "total",
    "revenue",
    "expense",
    "profit",
    "credit",
    "debit",
    "deposit",
    "commission",
    "penalty",
)

PAYROLL_MONEY_COLUMNS = [
    ("employees", "basic_salary"),
    ("employees", "allowances"),
    ("salary_advances", "amount"),
    ("salary_advances", "total_amount"),
    ("salary_advances", "deducted_amount"),
    ("salary_advances", "remaining_amount"),
]


def test_no_money_column_is_float():
    offenders = []
    for table_name, table in db.metadata.tables.items():
        for column in table.columns:
            if isinstance(column.type, FLOAT) and any(w in column.name for w in MONEY_WORDS):
                offenders.append(f"{table_name}.{column.name}")
    assert not offenders, "money stored as FLOAT:\n" + "\n".join(sorted(offenders))


def test_payroll_money_columns_use_canonical_precision():
    for table_name, column_name in PAYROLL_MONEY_COLUMNS:
        column_type = db.metadata.tables[table_name].columns[column_name].type
        assert isinstance(column_type, Numeric), f"{table_name}.{column_name}: {column_type!r} is not Numeric"
        assert (column_type.precision, column_type.scale) == (15, 3), (
            f"{table_name}.{column_name}: Numeric({column_type.precision}, {column_type.scale}) != Numeric(15, 3)"
        )
