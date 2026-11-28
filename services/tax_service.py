"""
Tax Calculation Service — Phase 9
Dispatches to country-specific strategy based on Tenant.vat_country.
"""

import logging
from decimal import Decimal

logger = logging.getLogger(__name__)


class TaxService:
    """خدمة حساب الضريبة حسب الدولة"""

    @staticmethod
    def _get_strategy(tenant_id=None):
        from utils.localization import get_strategy
        from utils.tax_settings import vat_country
        from utils.tenanting import get_active_tenant_id

        if tenant_id is None:
            tenant_id = get_active_tenant_id()
        # One VAT-country resolver for the whole codebase. The old local
        # "or AE" silently filed a UAE return for a tenant with no VAT country
        # set, instead of using the configured regional fallback.
        return get_strategy(vat_country(tenant_id))

    @classmethod
    def calculate_sale_tax(cls, sale, tenant_id=None) -> dict:
        """
        حساب ضريبة البيع (Output VAT) استناداً إلى strategy الدولة.
        """
        strategy = cls._get_strategy(tenant_id)
        amount = Decimal(str(sale.amount_aed or 0))
        from utils.tax_settings import effective_tax_rate

        tax_rate = effective_tax_rate(getattr(sale, "tax_rate", None), tenant_id)
        result = strategy.calculate_tax(amount, tax_rate)
        return {
            "strategy": strategy.country_code,
            "tax_amount": result["tax_amount"],
            "net_amount": result["net_amount"],
            "total_amount": result["total_amount"],
            "rate_applied": result["rate_applied"],
        }

    @classmethod
    def calculate_purchase_tax(cls, purchase, tenant_id=None) -> dict:
        """
        حساب ضريبة المشتريات (Input VAT / VAT Recovery).
        """
        strategy = cls._get_strategy(tenant_id)
        amount = Decimal(str(purchase.amount_aed or 0))
        from utils.tax_settings import effective_tax_rate

        tax_rate = effective_tax_rate(getattr(purchase, "tax_rate", None), tenant_id)
        result = strategy.calculate_tax(amount, tax_rate)
        return {
            "strategy": strategy.country_code,
            "tax_amount": result["tax_amount"],
            "net_amount": result["net_amount"],
            "total_amount": result["total_amount"],
            "rate_applied": result["rate_applied"],
        }

    @classmethod
    def get_vat_return(cls, date_from: str, date_to: str, tenant_id=None, branch_id=None) -> dict:
        """
        تقرير VAT موحد — يستخدم GL (القيود المحاسبية) بدلاً من فواتير المبيعات/المشتريات مباشرة.
        """
        from services.gl_service import GLService

        strategy = cls._get_strategy(tenant_id)
        # No fallback. These amounts are what gets filed with the tax authority:
        # emitting a return of 0/0 because the GL report failed would understate
        # the liability and is unrecoverable once filed. Let the caller's
        # transaction roll back and surface the error instead.
        #
        # A GL report that cannot answer is not a failure: a tenant whose chart
        # of accounts does not exist yet has no VAT to file, and the report
        # says so with a zero balance instead of refusing to render. The
        # accounts it could not resolve are reported back, so a zero return
        # that means "nothing configured" is not mistaken for a zero return
        # that means "nothing owed".
        gl_report = GLService.get_vat_report(
            date_from=date_from or None,
            date_to=date_to or None,
            branch_id=branch_id,
            tenant_id=tenant_id,
        )
        unresolved = list(gl_report.get("unresolved_accounts") or [])
        if unresolved:
            logger.warning(
                "VAT return for tenant %s could not resolve GL accounts %s; the return reports them as zero",
                tenant_id,
                ", ".join(unresolved),
            )
        output_vat = Decimal(str(gl_report.get("vat_output", 0)))
        input_vat = Decimal(str(gl_report.get("vat_input", 0)))

        result = strategy.format_tax_return(output_vat, input_vat, date_from, date_to)
        result["source"] = "gl"
        result["unresolved_accounts"] = unresolved
        # A credit balance is a refund due to the taxpayer, not a negative
        # amount payable. Keep the signed figure under its own key so the
        # template can label the right direction and colour it correctly.
        raw_net = result.get("net_payable", result.get("net_vat", output_vat - input_vat))
        raw_net = Decimal(str(raw_net or 0))
        result["net_payable_raw"] = raw_net
        result["net_payable"] = max(raw_net, Decimal("0"))
        result["net_refundable"] = max(-raw_net, Decimal("0"))
        # The figures are in the tenant's base currency; the authority's
        # filing currency (strategy.currency) is a separate fact.
        from models import Tenant
        from utils.currency_utils import resolve_default_currency

        tenant = Tenant.query.get(tenant_id) if tenant_id else None
        result["filing_currency"] = result.get("currency")
        result["currency"] = resolve_default_currency(tenant)
        # Historical lines did not snapshot whether categories were enabled at
        # posting, and returns do not yet reverse VAT per category. Reporting
        # the raw line totals as net taxable sales would be misleading.
        result["category_totals"] = None
        return result
