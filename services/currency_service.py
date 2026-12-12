"""
CurrencyService — LEGACY INTERNAL PROVIDER

This module fetches system exchange rates for ACCOUNTING calculations.
It is NOT the public API for exchange-rate resolution.

For NEW code, use:
  - ExchangeRateService.resolve_exchange_rate_for_transaction()  (for invoices/payments)
  - ExchangeRateService.get_online_exchange_rates_for_display()  (for navbar only)

CurrencyService remains as the low-level provider that those methods call
when a system rate is needed. Do NOT call it directly from routes/forms.
"""

import logging
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from utils.currency_utils import get_system_default_currency

logger = logging.getLogger(__name__)


class _CurrencyRatesStub:
    """Dummy CurrencyRates when forex-python is not installed — keeps CurrencyRates always callable."""

    def get_rates(self, base: str) -> dict:
        raise RuntimeError("forex-python module not installed")

    def get_rate(self, from_curr: str, to_curr: str) -> float:
        raise RuntimeError("forex-python module not installed")


try:
    from forex_python.converter import CurrencyRates

    FOREX_AVAILABLE = True
except ImportError:  # pragma: no cover - forex-python installed in CI/test env
    CurrencyRates = _CurrencyRatesStub
    FOREX_AVAILABLE = False

try:
    import requests

    REQUESTS_AVAILABLE = True
except Exception:  # pragma: no cover - requests installed in CI/test env
    REQUESTS_AVAILABLE = False


class CurrencyService:
    CACHE_TTL_SECONDS = 300  # 5 دقائق
    _rates_cache: dict[str, Any] = {}

    @staticmethod
    def _cache_key(base: str, tenant_id: int | None = None) -> str:
        # D26: tenant-isolated cache — prevents cross-tenant leak
        tid = str(tenant_id) if tenant_id is not None else "global"
        return f"{tid}:{(base or '').upper()}"

    # Fallback rates: value of 1 ILS in target currency. The shekel is the
    # system origin/base, so the static table is anchored on ILS; the resolver
    # permits it ONLY for ILS bases (D12 guard in get_exchange_rate_details)
    # and degrades to last_record / needs_input otherwise.
    FALLBACK_RATES = {
        "ILS": Decimal("1.00"),
        "AED": Decimal("0.952"),
        "USD": Decimal("0.257"),
        "EUR": Decimal("0.238"),
        "GBP": Decimal("0.210"),
        "SAR": Decimal("0.971"),
        "KWD": Decimal("0.076"),
        "BHD": Decimal("0.095"),
        "OMR": Decimal("0.095"),
        "QAR": Decimal("0.943"),
    }
    COMMON_CURRENCIES = (
        "AED",
        "USD",
        "EUR",
        "GBP",
        "SAR",
        "QAR",
        "KWD",
        "BHD",
        "OMR",
        "ILS",
        "JPY",
        "CNY",
        "INR",
        "TRY",
        "EGP",
        "JOD",
    )
    CURRENCY_NAMES = {
        "AED": "UAE Dirham",
        "USD": "US Dollar",
        "EUR": "Euro",
        "GBP": "British Pound",
        "SAR": "Saudi Riyal",
        "QAR": "Qatari Riyal",
        "KWD": "Kuwaiti Dinar",
        "BHD": "Bahraini Dinar",
        "OMR": "Omani Rial",
        "ILS": "Israeli Shekel",
        "JPY": "Japanese Yen",
        "CNY": "Chinese Yuan",
        "INR": "Indian Rupee",
        "TRY": "Turkish Lira",
        "EGP": "Egyptian Pound",
        "JOD": "Jordanian Dinar",
    }

    @staticmethod
    def get_supported_currencies() -> list[str]:
        codes = set(CurrencyService.FALLBACK_RATES.keys())
        for base in ("USD", "ILS", "EUR"):
            rates = CurrencyService.get_all_rates(base)
            codes.update(str(k).upper() for k in (rates or {}))
        codes.update(CurrencyService.COMMON_CURRENCIES)
        return sorted(c for c in codes if len(c) == 3 and c.isalpha())

    @staticmethod
    def get_currency_label(code: str) -> str:
        code = str(code or "").upper()
        return f"{code} - {CurrencyService.CURRENCY_NAMES.get(code, 'Currency')}"

    @staticmethod
    def _fetch_open_er_api_rates(base: str) -> dict:
        if not REQUESTS_AVAILABLE:
            return {}
        base = (base or "ILS").upper()
        url = f"https://open.er-api.com/v6/latest/{base}"
        try:
            res = requests.get(url, timeout=4)
            if res.status_code != 200:
                return {}
            data = res.json() or {}
            if data.get("result") != "success":
                return {}
            raw_rates = data.get("rates") or {}
            rates: dict[str, Decimal] = {}
            for code, rate in raw_rates.items():
                try:
                    rates[str(code).upper()] = Decimal(str(rate))
                except Exception:
                    logger.debug("Skipping unparseable rate entry: %r", code, exc_info=True)
                    continue
            rates[base] = Decimal("1.00")
            return rates
        except Exception:
            logger.warning("Exchange rate fetch failed", exc_info=True)
            return {}

    @staticmethod
    def list_active_currencies():
        """(code, label) pairs for currency selects - the Currency table is the
        one source, so a form can never offer a currency the system lacks."""
        from models import Currency

        rows = Currency.query.filter_by(is_active=True).order_by(Currency.id).all()
        return [(c.code, f"{c.code} - {c.name_ar or c.name}") for c in rows]

    @staticmethod
    def is_active_currency(code: str | None) -> bool:
        """True when the (normalized) code names an active currency row."""
        normalized = (code or "").strip().upper()
        if not normalized:
            return False
        from models import Currency

        return Currency.query.filter_by(code=normalized, is_active=True).first() is not None

    @staticmethod
    def get_all_rates(base=None, tenant_id: int | None = None):
        base = (base or get_system_default_currency()).upper()
        cache_key = CurrencyService._cache_key(base, tenant_id)

        # Check cache first (tenant-isolated)
        cache_entry = CurrencyService._rates_cache.get(cache_key)
        if cache_entry and (time.time() - cache_entry["timestamp"]) < CurrencyService.CACHE_TTL_SECONDS:
            return cache_entry["rates"].copy()

        rates = {}

        # Try fetching live rates
        if FOREX_AVAILABLE:
            try:
                c = CurrencyRates()
                # get_rates returns a dict of rates for the base currency
                # This is a SINGLE API call, much faster than a loop
                fetched_rates = c.get_rates(base)

                # Convert to Decimal
                for curr, rate in fetched_rates.items():
                    rates[curr] = Decimal(str(rate))

                # Ensure base currency is 1.0
                rates[base] = Decimal("1.00")

                CurrencyService._rates_cache[cache_key] = {
                    "timestamp": time.time(),
                    "rates": rates,
                }
                return rates.copy()
            except Exception as e:
                # Log error if possible, or just continue to fallback
                logger.warning("Forex API failed; continuing with fallback rates: %s", e)

        http_rates = CurrencyService._fetch_open_er_api_rates(base)
        if http_rates:
            CurrencyService._rates_cache[cache_key] = {
                "timestamp": time.time(),
                "rates": http_rates,
            }
            return http_rates.copy()

        # Recalculate fallback rates based on the requested base
        # Our static FALLBACK_RATES are "Value of 1 ILS in X Currency"

        # Helper to get value of 1 ILS in Target Currency
        def get_ils_value(target):
            if target == "ILS":
                return Decimal("1")
            return CurrencyService.FALLBACK_RATES.get(target, Decimal("1"))

        # We want: How many Target units for 1 Base unit?
        # Rate = (1 ILS in Target) / (1 ILS in Base)

        target_currencies = [
            "USD",
            "EUR",
            "GBP",
            "SAR",
            "KWD",
            "BHD",
            "OMR",
            "QAR",
            "ILS",
            "AED",
        ]

        for curr in target_currencies:
            if curr == base:
                rates[curr] = Decimal("1.00")
            else:
                # Calculate Cross Rate from Fallback
                val_target = get_ils_value(curr)
                val_base = get_ils_value(base)

                # Cross rate: Base -> Target
                # 1 Base = (val_target / val_base) Target
                rates[curr] = (val_target / val_base).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)

        CurrencyService._rates_cache[cache_key] = {"timestamp": time.time(), "rates": rates}
        return rates

    @staticmethod
    def get_exchange_rate_details(from_currency, to_currency=None, user_rate=None, tenant_id: int | None = None):
        """
        Detailed exchange-rate resolver with source metadata.
        Source priority:
          1) user input
          2) parity for same currency
          3) fresh in-memory cache
          4) live HTTP provider (open.er-api.com)
          5) forex-python provider
          6) static fallback table
        """
        if not to_currency:
            # Dynamic tenant base currency (was hardcoded "AED")
            from utils.currency_utils import resolve_tenant_base_currency

            to_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
        if not from_currency:
            from_currency = to_currency

        from_currency = from_currency.upper()
        to_currency = to_currency.upper()
        now_ts = time.time()

        if user_rate is not None:
            try:
                rate = Decimal(str(user_rate))
                if rate > Decimal("0"):
                    return {
                        "rate": rate.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
                        "source": "user_input",
                        "cached": False,
                        "age_seconds": 0,
                    }
            except (ValueError, TypeError, InvalidOperation):
                logger.debug("Ignoring unparseable manual rate", exc_info=True)

        if from_currency == to_currency:
            return {
                "rate": Decimal("1.000000"),
                "source": "parity",
                "cached": False,
                "age_seconds": 0,
            }

        cache_key = CurrencyService._cache_key(from_currency, tenant_id)
        cache_entry = CurrencyService._rates_cache.get(cache_key)
        if cache_entry:
            age = max(0, int(now_ts - float(cache_entry.get("timestamp", 0))))
            cached_rates = cache_entry.get("rates") or {}
            cached_rate = cached_rates.get(to_currency)
            if cached_rate and age < CurrencyService.CACHE_TTL_SECONDS:
                return {
                    "rate": Decimal(str(cached_rate)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
                    "source": "cache",
                    "cached": True,
                    "age_seconds": age,
                }

        http_rates = CurrencyService._fetch_open_er_api_rates(from_currency)
        if http_rates:
            CurrencyService._rates_cache[cache_key] = {
                "timestamp": now_ts,
                "rates": http_rates,
            }
            http_rate = http_rates.get(to_currency)
            if http_rate and http_rate > Decimal("0"):
                return {
                    "rate": Decimal(str(http_rate)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
                    "source": "open_er_api",
                    "cached": False,
                    "age_seconds": 0,
                }

        if FOREX_AVAILABLE:
            try:
                c = CurrencyRates()
                rate = c.get_rate(from_currency, to_currency)
                rate = Decimal(str(rate)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
                CurrencyService._rates_cache[cache_key] = {
                    "timestamp": now_ts,
                    "rates": {from_currency: Decimal("1.000000"), to_currency: rate},
                }
                return {
                    "rate": rate,
                    "source": "forex_python",
                    "cached": False,
                    "age_seconds": 0,
                }
            except Exception:
                logger.warning(
                    "forex-python conversion failed for %s -> %s",
                    from_currency,
                    to_currency,
                    exc_info=True,
                )

        # D12 guard: refuse ILS-anchored fallback for non-ILS tenant bases
        if (to_currency or "").upper() != "ILS":
            logger.warning(
                "Refusing ILS-anchored static fallback for non-ILS tenant base %s (%s -> %s); "
                "fallback is deprecated — caller must resolve via online rate or manual input",
                to_currency,
                from_currency,
                to_currency,
            )
            return {
                "rate": None,
                "source": "needs_input",
                "cached": False,
                "age_seconds": 0,
            }

        def get_ils_value(target):
            if target == "ILS":
                return Decimal("1")
            return CurrencyService.FALLBACK_RATES.get(target, Decimal("1"))

        val_target = get_ils_value(to_currency)
        val_base = get_ils_value(from_currency)
        fallback_rate = (val_target / val_base).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return {
            "rate": fallback_rate,
            "source": "fallback_static",
            "cached": False,
            "age_seconds": 0,
        }

    @staticmethod
    def get_exchange_rate(from_currency, to_currency=None, user_rate=None, tenant_id: int | None = None):
        details = CurrencyService.get_exchange_rate_details(
            from_currency, to_currency, user_rate=user_rate, tenant_id=tenant_id
        )
        return details["rate"]
