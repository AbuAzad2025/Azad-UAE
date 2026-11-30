"""
PalestineStrategy — 16% VAT, multi-currency (ILS/JOD/USD), PMA XML, WPS SIF.
"""

import re
from decimal import ROUND_HALF_UP, Decimal

from utils.country_tax import vat_rate_for_country

from .engine import LocalizationStrategy

_VAT_ID_PATTERN = re.compile(r"^\d{9,11}$")
_TWO_PLACES = Decimal("0.01")
_SUPPORTED_CURRENCIES = frozenset({"ILS", "JOD", "USD"})


class PalestineStrategy(LocalizationStrategy):
    country_code = "PS"
    country_name = "Palestine"
    default_vat_rate = vat_rate_for_country("PS")
    currency = "ILS"
    supports_wps = True

    def convert_to_local_currency(self, amount, from_currency: str, to_currency: str | None = None):
        _TWO_PLACES = Decimal("0.01")

        target = (to_currency or self.currency).upper()
        source = (from_currency or self.currency).upper()
        _SUPPORTED_CURRENCIES = frozenset({"ILS", "JOD", "USD"})
        if source not in _SUPPORTED_CURRENCIES and source != target:
            raise ValueError(f"Unsupported source currency for Palestine: {source}")
        if source == target:
            return Decimal(str(amount))
        from utils.helpers import convert_currency

        return Decimal(str(convert_currency(amount, source, target))).quantize(
            _TWO_PLACES,
            rounding=ROUND_HALF_UP,
        )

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
            "format": "pma_xml_v1",
            "currency": self.currency,
        }

    def generate_einvoice(self, sale) -> dict:
        from utils.einvoice_document import build_invoice_xml, invoice_sha256_hex, tenant_for_sale

        tenant = tenant_for_sale(sale)
        xml_payload = build_invoice_xml(
            sale,
            tenant,
            country="PS",
            currency=(getattr(sale, "currency", None) or self.currency).strip() or self.currency,
            profile_id="reporting",
        )
        return {
            "xml_payload": xml_payload,
            "qr_base64": "",
            "invoice_hash": invoice_sha256_hex(xml_payload),
            "format": "pma_ubl_xml",
        }

    def get_wps_format(self, employees: list) -> dict:
        lines = [
            "HDR|EmployeeID|BankCode|Name|IBAN|NetSalary",
        ]
        for emp in employees:
            lines.append(
                f"EDR|{emp.get('employee_id', '')}|{emp.get('bank_code', '')}|"
                f"{emp.get('name', '')}|{emp.get('iban', '')}|"
                f"{emp.get('net_salary', 0)}"
            )
        return {
            "format": "wps_sif",
            "file_extension": ".sif",
            "lines": lines,
            "encoding": "utf-8",
            "record_count": len(employees),
        }
