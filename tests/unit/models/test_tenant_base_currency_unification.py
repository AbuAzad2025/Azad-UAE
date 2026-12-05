"""Tenant base-currency unification: base -> default -> system default (no silent blank)."""

from __future__ import annotations

from models.tenant import Tenant
from utils.currency_utils import get_system_default_currency


def _tenant(**kw):
    return Tenant(name="t", slug="t", **kw)


def test_base_currency_wins_over_default():
    t = _tenant(base_currency="AED", default_currency="USD")
    assert t.get_base_currency == "AED"


def test_falls_back_to_default_when_base_unset():
    assert _tenant(base_currency=None, default_currency="USD").get_base_currency == "USD"
    assert _tenant(base_currency="", default_currency="USD").get_base_currency == "USD"


def test_whitespace_base_is_not_returned():
    # Regression: original checked truthiness before .strip(), so " " -> "".
    assert _tenant(base_currency="   ", default_currency="USD").get_base_currency == "USD"
    assert _tenant(base_currency="  ", default_currency=" ").get_base_currency == get_system_default_currency()


def test_values_are_stripped_and_uppercased():
    assert _tenant(base_currency=" aed ", default_currency="USD").get_base_currency == "AED"


def test_falls_back_to_system_default(monkeypatch):
    monkeypatch.setattr("utils.currency_utils.get_system_default_currency", lambda: "ILS")
    assert _tenant(base_currency=None, default_currency=None).get_base_currency == "ILS"
    assert _tenant(base_currency="", default_currency="").get_base_currency == "ILS"


def test_system_default_is_not_hardcoded_usd():
    # Confirmed: system default is ILS/FALLBACK_CURRENCY, not USD; do not assert USD.
    t = _tenant(base_currency=None, default_currency=None)
    assert t.get_base_currency == get_system_default_currency().strip().upper()
