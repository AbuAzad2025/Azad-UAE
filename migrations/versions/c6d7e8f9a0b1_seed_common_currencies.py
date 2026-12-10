"""Seed the common regional currencies.

The boot seeder also provisions ILS (base), AED and USD for a fresh install;
this data migration carries the complete currency list so a new deployment
gets it from the migration chain itself, not from a one-off script.

Idempotent: each row is inserted only when its code is absent, so databases
that already carry a currency keep their name, symbol and base flag.

Revision ID: c6d7e8f9a0b1
Revises: b5c6d7e8f9a0
"""

import sqlalchemy as sa
from alembic import op

revision = "c6d7e8f9a0b1"
down_revision = "b5c6d7e8f9a0"
branch_labels = None
depends_on = None

CURRENCIES = [
    # (code, name, name_ar, symbol, is_base)
    ("ILS", "Israeli Shekel", "شيقل إسرائيلي", "₪", True),
    ("AED", "UAE Dirham", "درهم إماراتي", "د.إ", False),
    ("USD", "US Dollar", "دولار أمريكي", "$", False),
    ("EUR", "Euro", "يورو", "€", False),
    ("GBP", "British Pound", "جنيه إسترليني", "£", False),
    ("SAR", "Saudi Riyal", "ريال سعودي", "ر.س", False),
    ("JOD", "Jordanian Dinar", "دينار أردني", "د.أ", False),
    ("EGP", "Egyptian Pound", "جنيه مصري", "ج.م", False),
    ("QAR", "Qatari Riyal", "ريال قطري", "ر.ق", False),
    ("KWD", "Kuwaiti Dinar", "دينار كويتي", "د.ك", False),
    ("BHD", "Bahraini Dinar", "دينار بحريني", "د.ب", False),
    ("OMR", "Omani Rial", "ريال عماني", "ر.ع", False),
]

INSERT_IF_MISSING = sa.text(
    """
    INSERT INTO currencies (code, name, name_ar, symbol, is_base, is_active, created_at, updated_at)
    SELECT :code, :name, :name_ar, :symbol, :is_base, :is_active, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
    WHERE NOT EXISTS (SELECT 1 FROM currencies WHERE code = :code)
    """
)


def upgrade():
    for code, name, name_ar, symbol, is_base in CURRENCIES:
        op.execute(
            INSERT_IF_MISSING.bindparams(
                code=code,
                name=name,
                name_ar=name_ar,
                symbol=symbol,
                is_base=is_base,
                is_active=True,
            )
        )


def downgrade():
    # Master data: only the regional currencies this migration introduced are
    # removed; the three legacy ones (ILS base, AED, USD) are never dropped.
    codes = ", ".join(f"'{code}'" for code, *_rest in CURRENCIES if code not in ("ILS", "AED", "USD"))
    op.execute(sa.text(f"DELETE FROM currencies WHERE code IN ({codes})"))
