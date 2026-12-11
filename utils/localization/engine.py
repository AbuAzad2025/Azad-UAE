"""
Base LocalizationStrategy — Abstract interface for country-specific compliance.
"""

from abc import ABC, abstractmethod
from decimal import Decimal, InvalidOperation


def coerce_decimal(value, default=None):
    if value is None:
        return default
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default


class LocalizationStrategy(ABC):
    """Base class for per-country tax, e-invoice, and compliance logic."""

    country_code: str = "XX"
    country_name: str = "Unknown"
    default_vat_rate: Decimal = Decimal("0")
    currency: str = "ILS"
    supports_wps: bool = False
    supports_qr: bool = False
    zatca_phase: int = 0

    @staticmethod
    def _sale_total(sale) -> Decimal:
        for attr in ("total_aed", "amount_aed", "total_amount", "amount"):
            amount = coerce_decimal(getattr(sale, attr, None))
            if amount is not None:
                return amount
        return Decimal("0")

    def _resolve_vat_rate(self, sale=None, tax_rate: Decimal | None = None) -> Decimal:
        from utils.country_tax import vat_rate_for_country

        coerced = coerce_decimal(tax_rate)
        if coerced is not None:
            return coerced
        if sale is not None:
            sale_rate = coerce_decimal(getattr(sale, "tax_rate", None))
            if sale_rate is not None:
                return sale_rate
        try:
            return self.default_vat_rate
        except Exception:  # pragma: no cover
            return vat_rate_for_country(getattr(self, "country_code", "XX"))

    def calculate_tax(self, amount: Decimal, tax_rate: Decimal | None = None) -> dict:
        from decimal import ROUND_HALF_UP

        rate = self._resolve_vat_rate(tax_rate=tax_rate)
        amount = Decimal(str(amount))
        if rate <= 0:
            return {
                "tax_amount": Decimal("0"),
                "net_amount": amount,
                "total_amount": amount,
                "rate_applied": Decimal("0"),
            }
        tax = (amount * rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return {
            "tax_amount": tax,
            "net_amount": amount,
            "total_amount": amount + tax,
            "rate_applied": rate,
        }

    @abstractmethod
    def format_tax_return(
        self,
        output_vat: Decimal,
        input_vat: Decimal,
        period_start: str,
        period_end: str,
    ) -> dict:
        """
        Return country-specific VAT return structure.
        """

    def generate_einvoice(self, sale) -> dict:
        """
        Return dict with: xml_payload, qr_base64, invoice_hash.
        Subclasses should override this for country-specific e-invoice generation.
        """
        raise NotImplementedError(f"E-invoice generation not supported for {self.country_code}")

    def get_wps_format(self, employees: list) -> dict:
        """
        Return WPS SIF format (Palestine only by default).
        Override in subclass if supported.
        """
        raise NotImplementedError(f"WPS not supported for {self.country_code}")

    def validate_tax_number(self, tax_number: str) -> bool:
        """Validate country-specific tax registration number via country_tax."""
        from utils.country_tax import validate_tax_number as _ct_validate

        return bool(_ct_validate(tax_number, getattr(self, "country_code", None)))
