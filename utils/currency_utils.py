import logging
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from extensions import db
from utils.regional_defaults import FALLBACK_CURRENCY

logger = logging.getLogger(__name__)


def require_positive_finite_rate(value, field: str = "exchange_rate") -> Decimal:
    """Canonical exchange-rate validation.

    Reject None, blank, malformed, zero, negative, NaN, infinity -> ValueError
    (domain error), never silently parity/1. Legitimate same-currency parity is
    handled by callers (currency == base -> rate 1); this only validates a
    provided recorded/transaction rate. Conversion exceptions are caught.
    """
    if value is None:
        raise ValueError(f"Missing {field}.")
    text = str(value).strip()
    if not text:
        raise ValueError(f"Blank {field}.")
    try:
        rate = Decimal(text)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {field}: {value!r}") from exc
    if not rate.is_finite() or rate <= 0:
        raise ValueError(f"Invalid {field}: {value!r}")
    return rate


def get_system_default_currency() -> str:
    # Lazy config import: config.py now imports utils.regional_defaults, so a
    # top-level "from config import Config" here would close an import cycle.
    from config import Config

    return getattr(Config, "DEFAULT_CURRENCY", None) or FALLBACK_CURRENCY


def context_aware_default_currency() -> str:
    """Resolve default currency from current Flask request tenant if available,
    falling back to system default currency. Used as SQLAlchemy column default."""
    try:
        from flask import has_request_context

        if has_request_context():
            from flask_login import current_user

            if current_user and current_user.is_authenticated:
                tenant_id = getattr(current_user, "tenant_id", None)
                if tenant_id:
                    from models.tenant import Tenant

                    tenant = db.session.get(Tenant, tenant_id)
                    if tenant and getattr(tenant, "default_currency", None):
                        val = tenant.default_currency.strip()
                        if val:
                            return val.upper()
        return get_system_default_currency()
    except Exception:
        return get_system_default_currency()


def resolve_default_currency(tenant=None) -> str:
    if tenant and hasattr(tenant, "default_currency"):
        val = (tenant.default_currency or "").strip()
        if val:
            return val.upper()
    try:
        from models.system_settings import SystemSettings

        settings = SystemSettings.get_current()
        val = (getattr(settings, "default_currency", None) or "").strip()
        if val:
            return val.upper()
    except Exception:
        logger.debug("Failed to resolve default currency from SystemSettings", exc_info=True)
    return get_system_default_currency()


def _tenant_base_from_row(tenant) -> str | None:
    """Base currency from a tenant row: base_currency -> default_currency."""
    if tenant is None:
        return None
    base = getattr(tenant, "base_currency", None)
    if base:
        val = str(base).strip().upper()
        if val:
            return val
    default = getattr(tenant, "default_currency", None)
    if default:
        val = str(default).strip().upper()
        if val:
            return val
    return None


def get_tenant_base_currency(tenant_id: int | None = None) -> str:
    """Return the tenant's base currency dynamically.

    Single resolver: base_currency -> default_currency -> system default.
    """
    if tenant_id is not None:
        try:
            from models.tenant import Tenant

            tenant = db.session.get(Tenant, int(tenant_id))
            resolved = _tenant_base_from_row(tenant)
            if resolved:
                return resolved
        except Exception:
            logger.debug(
                "Failed to resolve base currency for tenant %s",
                tenant_id,
                exc_info=True,
            )
    return get_system_default_currency()


def resolve_tenant_base_currency(tenant=None, tenant_id=None) -> str:
    """Resolve the base currency for a tenant instance or tenant_id."""
    resolved = _tenant_base_from_row(tenant)
    if resolved:
        return resolved
    if tenant_id is not None:
        return get_tenant_base_currency(tenant_id)
    # No explicit tenant: resolve from the current request's tenant if any,
    # then fall back to the deployment default (utils/regional_defaults).
    return context_aware_default_currency()


_BASE_QUANTUM = Decimal("0.001")
_AED_QUANTUM = _BASE_QUANTUM  # legacy alias


def convert_and_quantize_aed(amount, currency, exchange_rate, base_currency=None, tenant_id=None):
    """Centralized currency → base-currency conversion with strict quantization.

    Returns a ``Decimal`` always quantized to 0.001 (base-currency precision) using
    ``ROUND_HALF_UP``.  This is the **single source of truth** for computing
    ``amount_aed`` across every module (alias; canonical name uses base quantum).

    Parameters
    ----------
    amount : Decimal | str | float
        The transaction amount in the original (transaction) currency.
    currency : str
        ISO 4217 code of the transaction currency.
    exchange_rate : Decimal | str | float
        The rate from *currency* → *base_currency* (how many base-currency
        units equal one unit of *currency*).
    base_currency : str, optional
        The tenant's base currency.  Resolved automatically from
        *tenant_id* when omitted.
    tenant_id : int, optional
        Used to resolve *base_currency* when it is not passed explicitly.
    """
    if amount is None:
        raise ValueError("Amount is required; invalid financial input is not silently zero.")
    try:
        amt = Decimal(str(amount))
    except Exception as exc:  # noqa: BLE001 - re-raise as a domain error
        raise ValueError(f"Invalid amount: {amount!r}") from exc
    if not amt.is_finite():
        raise ValueError(f"Invalid amount (non-finite): {amount!r}")

    if base_currency is None:
        base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)

    base_code = (base_currency or "").upper()
    txn_code = (currency or "").upper()

    # Validate a provided rate whenever we received one.
    if exchange_rate is not None and str(exchange_rate).strip() != "":
        try:
            rate = Decimal(str(exchange_rate))
        except Exception as exc:  # noqa: BLE001 - re-raise as a domain error
            raise ValueError(f"Invalid exchange rate: {exchange_rate!r}") from exc
        if not rate.is_finite():
            raise ValueError(f"Invalid exchange rate (non-finite): {exchange_rate!r}")
        if rate <= 0:
            raise ValueError(f"Invalid exchange rate: {exchange_rate!r}")
    else:
        rate = None

    # No conversion needed for the base currency.
    if txn_code == base_code:
        return amt.quantize(_BASE_QUANTUM, rounding=ROUND_HALF_UP)

    # Converting a non-base amount requires an explicit/resolved rate; a
    # missing rate may NOT silently become 1 for a non-base currency.
    if rate is None:
        raise ValueError(f"Exchange rate required to convert {txn_code or 'unknown'} -> {base_code or 'unknown'}")
    return (amt * rate).quantize(_BASE_QUANTUM, rounding=ROUND_HALF_UP)


def get_currency_symbol(code):
    from utils.constants import CURRENCIES

    for c_code, data in CURRENCIES:
        if c_code == code:
            return data.get("symbol", code)
    return code


def get_currency_name_ar(code):
    from utils.constants import CURRENCIES

    for c_code, data in CURRENCIES:
        if c_code == code:
            return data.get("ar", code)
    return code
