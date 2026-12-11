"""Quotation numeric parsing: bad input is a refusal, never a 500."""

from __future__ import annotations

from decimal import Decimal

import pytest

from services.quotation_service import QuotationService


class TestDecimal:
    @pytest.mark.parametrize("value", ["abc", "1,5", "NaN", "Infinity"])
    def test_invalid_values_raise_value_error(self, value):
        with pytest.raises(ValueError):
            QuotationService._decimal(value, "0", field="quantity")

    @pytest.mark.parametrize("value", ["", None])
    def test_empty_uses_the_default(self, value):
        assert QuotationService._decimal(value, "1", field="quantity") == Decimal("1")

    def test_valid_value_is_parsed(self):
        assert QuotationService._decimal("2.5", "0", field="unit_price") == Decimal("2.5")
