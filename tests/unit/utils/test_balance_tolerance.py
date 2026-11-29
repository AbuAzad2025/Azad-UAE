"""Canonical balance tolerance — strict currencies, normalisation and DB backstop."""

from __future__ import annotations

from decimal import Decimal

import pytest

from utils.balance_tolerance import (
    CURRENCY_BALANCE_TOLERANCE,
    DB_BACKSTOP_TOLERANCE,
    DEFAULT_BALANCE_TOLERANCE,
    STRICT_BALANCE_TOLERANCE,
    balance_tolerance,
)

STRICT_CURRENCIES = ("JOD", "BHD", "KWD", "OMR", "QAR")
NORMAL_CURRENCIES = ("ILS", "AED", "USD", "EUR")


class TestBalanceTolerance:
    @pytest.mark.parametrize("currency", STRICT_CURRENCIES)
    def test_strict_currencies(self, currency):
        assert balance_tolerance(currency) == Decimal("0.00001")

    @pytest.mark.parametrize("currency", NORMAL_CURRENCIES)
    def test_normal_currencies(self, currency):
        assert balance_tolerance(currency) == Decimal("0.001")

    @pytest.mark.parametrize("currency", (None, "", "   ", "UNKNOWN", "xxx", "123"))
    def test_missing_or_unknown_currency_uses_default(self, currency):
        assert balance_tolerance(currency) == DEFAULT_BALANCE_TOLERANCE

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("  kwd ", STRICT_BALANCE_TOLERANCE),
            ("jod", STRICT_BALANCE_TOLERANCE),
            ("OmR", STRICT_BALANCE_TOLERANCE),
            (" aEd ", DEFAULT_BALANCE_TOLERANCE),
        ],
    )
    def test_case_and_whitespace_normalisation(self, raw, expected):
        assert balance_tolerance(raw) == expected

    def test_map_is_the_single_source(self):
        assert CURRENCY_BALANCE_TOLERANCE["JOD"] == STRICT_BALANCE_TOLERANCE
        assert CURRENCY_BALANCE_TOLERANCE["AED"] == DEFAULT_BALANCE_TOLERANCE
        for code, expected in CURRENCY_BALANCE_TOLERANCE.items():
            assert balance_tolerance(code) == expected
        assert set(CURRENCY_BALANCE_TOLERANCE) == set(STRICT_CURRENCIES) | set(NORMAL_CURRENCIES)

    def test_coarse_db_backstop_is_documented_and_looser(self):
        assert Decimal("0.001") == DB_BACKSTOP_TOLERANCE
        assert DB_BACKSTOP_TOLERANCE == DEFAULT_BALANCE_TOLERANCE
        assert STRICT_BALANCE_TOLERANCE < DB_BACKSTOP_TOLERANCE
        # The DB backstop cannot distinguish currencies; the app-level guard
        # stays tighter for the strict ones.
        assert balance_tolerance("JOD") < DB_BACKSTOP_TOLERANCE
