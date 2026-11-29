"""MaintenanceOrderLine — returned amounts derived from the return lines."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace


def _line(order):
    from models.maintenance import MaintenanceOrderLine

    class Stub:
        id = 5

        returned_taxable_amount = MaintenanceOrderLine.returned_taxable_amount
        returned_tax_amount = MaintenanceOrderLine.returned_tax_amount

        def __init__(self):
            self.order = order

    return Stub()


def _return_line(order_line_id, total, tax):
    return SimpleNamespace(order_line_id=order_line_id, line_total=total, line_total_tax=tax)


class TestMaintenanceReturnTotals:
    def test_without_an_order_there_is_nothing_returned(self):
        assert _line(None).returned_taxable_amount == Decimal("0")
        assert _line(None).returned_tax_amount == Decimal("0")

    def test_only_matching_return_lines_count(self):
        order = SimpleNamespace(
            returns=[
                SimpleNamespace(
                    lines=[
                        _return_line(5, "120", "20"),
                        _return_line(9, "999", "999"),
                    ]
                ),
                SimpleNamespace(lines=[_return_line(5, "60", "10")]),
            ]
        )
        line = _line(order)
        assert line.returned_taxable_amount == Decimal("150")  # (120-20) + (60-10)
        assert line.returned_tax_amount == Decimal("30")
