"""
KSAStrategy — 15% VAT, ZATCA simplified-invoice UBL 2.1 XML + TLV QR.
"""

import re
from decimal import Decimal

from utils.country_tax import vat_rate_for_country

from .engine import LocalizationStrategy

_TRN_PATTERN = re.compile(r"^3\d{14}$")
_TWO_PLACES = Decimal("0.01")


class KSAStrategy(LocalizationStrategy):
    country_code = "SA"
    country_name = "Saudi Arabia"
    default_vat_rate = vat_rate_for_country("SA")
    currency = "SAR"
    supports_qr = True
    # Simplified-invoice QR (TLV tags 1-6) + XML hash — Phase 1 artifact.
    # Phase 2 (CSID-issued signing/stamping) requires the tenant's ZATCA
    # onboarding credentials; do not advertise it until it exists.
    zatca_phase = 1

    def format_tax_return(
        self,
        output_vat: Decimal,
        input_vat: Decimal,
        period_start: str,
        period_end: str,
    ) -> dict:
        net_payable = Decimal(str(output_vat)) - Decimal(str(input_vat))
        return {
            "country": self.country_code,
            "output_vat": output_vat,
            "input_vat": input_vat,
            "net_payable": net_payable,
            "period_start": period_start,
            "period_end": period_end,
            "format": "zatca_vat_v3",
            "currency": self.currency,
        }

    def generate_einvoice(self, sale) -> dict:
        from utils.einvoice_document import tenant_for_sale, zatca_document

        tenant = tenant_for_sale(sale)
        currency = (getattr(sale, "currency", None) or self.currency).strip() or self.currency
        return zatca_document(sale, tenant, currency=currency)
