"""Canonical absolute balance tolerance for the ledger's balance guards.

Money is stored to three decimals for most currencies (0.001 = one fil/agora),
but JOD, BHD, KWD, OMR and QAR have a three-decimal subunit and are precise to
0.00001. Every balance guard reads :func:`balance_tolerance` from here so a
strict currency cannot be accepted by one layer and refused by another.

The database keeps a *coarse* backstop of 0.001 (:data:`DB_BACKSTOP_TOLERANCE`):
a schema-level check cannot know the document currency, so it only catches
gross imbalances. The per-currency value below is authoritative in the
application layer.
"""

from __future__ import annotations

from decimal import Decimal

DEFAULT_BALANCE_TOLERANCE = Decimal("0.001")
STRICT_BALANCE_TOLERANCE = Decimal("0.00001")

# The explicit normal-currency entries mirror the strict ones so the map can
# be iterated for parity checks; anything not listed uses the default.
CURRENCY_BALANCE_TOLERANCE = {
    "JOD": STRICT_BALANCE_TOLERANCE,
    "BHD": STRICT_BALANCE_TOLERANCE,
    "KWD": STRICT_BALANCE_TOLERANCE,
    "OMR": STRICT_BALANCE_TOLERANCE,
    "QAR": STRICT_BALANCE_TOLERANCE,
    "ILS": DEFAULT_BALANCE_TOLERANCE,
    "AED": DEFAULT_BALANCE_TOLERANCE,
    "USD": DEFAULT_BALANCE_TOLERANCE,
    "EUR": DEFAULT_BALANCE_TOLERANCE,
}

# Documented coarse DB-level guard; the app-level per-currency value above is
# tighter for strict currencies and must never be widened to match this one.
DB_BACKSTOP_TOLERANCE = Decimal("0.001")


def balance_tolerance(currency: str | None = None) -> Decimal:
    """Return the canonical absolute balance tolerance for ``currency``.

    Currency codes are normalised (trimmed and upper-cased); a missing or
    unknown currency falls back to the ledger's 0.001 money quantum.
    """
    return CURRENCY_BALANCE_TOLERANCE.get(
        str(currency or "").strip().upper(),
        DEFAULT_BALANCE_TOLERANCE,
    )
