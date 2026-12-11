"""Transaction exchange-rate helpers resolve against the TENANT base currency.

Regression coverage for the accounting/currency tour:
- cheques resolved against a hardcoded "AED" base;
- expenses resolved against the platform default currency;
- expenses and cheques crashed with ``Decimal('None')`` (an uncaught
  ``InvalidOperation`` -> technical error page) when no rate was available,
  instead of refusing with the Arabic "rate unavailable" guidance the sale
  service already raises.
"""

from decimal import Decimal
from unittest.mock import patch

import pytest


def _patched(return_value):
    from contextlib import ExitStack

    stack = ExitStack()
    mock_resolve = stack.enter_context(
        patch(
            "services.exchange_rate_service.ExchangeRateService.resolve_exchange_rate_for_transaction",
            return_value=return_value,
        )
    )
    stack.enter_context(patch("utils.currency_utils.resolve_tenant_base_currency", return_value="ILS"))
    stack.enter_context(patch("utils.tenanting.get_active_tenant_id", return_value=1))
    return stack, mock_resolve


NEEDS_INPUT = {"ok": False, "rate": None, "rate_mode": "needs_input", "source": "needs_input"}
OK_RATE = {"ok": True, "rate": "3.300000", "rate_mode": "editable", "source": "online_api"}


@pytest.mark.parametrize(
    "module_path",
    ["routes.expenses", "routes.cheques", "routes.payments"],
)
def test_missing_rate_refuses_with_guidance(module_path):
    import importlib

    helper = importlib.import_module(module_path)._resolve_transaction_rate
    stack, _mock = _patched(NEEDS_INPUT)
    with stack, pytest.raises(ValueError, match="سعر الصرف غير متوفر"):
        helper("USD")


def test_expense_default_rate_one_is_not_a_manual_override():
    """The expense form's read-only rate defaults to 1.000000; submitting a
    foreign currency with that untouched default must not freeze parity."""
    from routes.expenses import _resolve_transaction_rate

    stack, mock_resolve = _patched(OK_RATE)
    with stack:
        rate = _resolve_transaction_rate("USD", user_rate=1.0)
    assert rate == Decimal("3.300000")
    _args, kwargs = mock_resolve.call_args
    assert kwargs.get("user_rate") is None


@pytest.mark.parametrize(
    "module_path",
    ["routes.expenses", "routes.cheques", "routes.payments"],
)
def test_rate_resolves_against_tenant_base(module_path):
    import importlib

    helper = importlib.import_module(module_path)._resolve_transaction_rate
    stack, mock_resolve = _patched(OK_RATE)
    with stack:
        rate = helper("USD")
    assert rate == Decimal("3.300000")
    args, _kwargs = mock_resolve.call_args
    assert args[1] == "ILS"
