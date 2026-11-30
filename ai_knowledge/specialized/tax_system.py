"""
UAE Tax System

Statutory rates are sourced from ``utils.country_tax`` (single source of
truth) -- nothing here redeclares a rate.
"""

from utils.country_tax import (
    corporate_rate_for_country,
    corporate_threshold_for_country,
    excise_rates_for_country,
    vat_rate_for_country,
    vat_registration_threshold_for_country,
)

_AE_VAT_RATE = int(vat_rate_for_country("AE"))
_AE_CORP_RATE = int(corporate_rate_for_country("AE"))
_AE_CORP_THRESHOLD = int(corporate_threshold_for_country("AE") or 0)
_AE_VAT_THRESHOLD = int(vat_registration_threshold_for_country("AE") or 0)
_AE_VOLUNTARY_THRESHOLD = _AE_VAT_THRESHOLD // 2
_AE_EXCISE = excise_rates_for_country("AE")


UAE_TAX_SYSTEM = {
    "vat": {
        "name_ar": "ضريبة القيمة المضافة",
        "name_en": "VAT - Value Added Tax",
        "rate": _AE_VAT_RATE,
        "description": f"ضريبة القيمة المضافة في الإمارات بنسبة {_AE_VAT_RATE}%",
        "registration_threshold": _AE_VAT_THRESHOLD,
        "voluntary_threshold": _AE_VOLUNTARY_THRESHOLD,
        "exemptions": [
            "الخدمات المالية (بعضها)",
            "الرعاية الصحية (بعضها)",
            "التعليم (بعضها)",
            "النقل الدولي",
            "بيع وإيجار العقارات السكنية",
        ],
        "zero_rated": [
            "الصادرات خارج دول الخليج",
            "النقل الدولي",
            "خدمات النقل الدولي",
            "بعض الأدوية والمعدات الطبية",
        ],
    },
    "corporate_tax": {
        "name_ar": "ضريبة الشركات",
        "name_en": "Corporate Tax",
        "effective_date": "2023-06-01",
        "rates": {
            "small_business": {"threshold": _AE_CORP_THRESHOLD, "rate": 0},
            "standard": {"threshold": f"above_{_AE_CORP_THRESHOLD}", "rate": _AE_CORP_RATE},
        },
        "description": f"ضريبة على أرباح الشركات بنسبة {_AE_CORP_RATE}% للأرباح التي تزيد عن {_AE_CORP_THRESHOLD:,} درهم",
    },
    "excise_tax": {
        "name_ar": "الضريبة الانتقائية",
        "name_en": "Excise Tax",
        "items": {key: int(value) for key, value in _AE_EXCISE.items()},
    },
}


def get_tax_advice(question):
    """نصائح ضريبية"""
    q_lower = question.lower()

    if "ضريبة" in q_lower or "vat" in q_lower:
        if "نسبة" in q_lower or "كم" in q_lower:
            return (
                "💰 **الضرائب في الإمارات:**\n\n"
                f"📊 **ضريبة القيمة المضافة (VAT):** {_AE_VAT_RATE}%\n"
                + "• تُطبق على معظم السلع والخدمات\n"
                + f"• التسجيل إلزامي للإيرادات > {_AE_VAT_THRESHOLD:,} درهم\n"
                + f"• التسجيل اختياري للإيرادات > {_AE_VOLUNTARY_THRESHOLD:,} درهم\n\n"
                + f"🏢 **ضريبة الشركات:** {_AE_CORP_RATE}%\n"
                + f"• على الأرباح التي تزيد عن {_AE_CORP_THRESHOLD:,} درهم\n"
                + "• سارية من يونيو 2023\n"
                + f"• الأرباح حتى {_AE_CORP_THRESHOLD:,} درهم معفاة\n\n"
                + "📝 **مثال حسابي:**\n"
                + "• قيمة البضاعة: 100,000 درهم\n"
                + f"• ضريبة القيمة المضافة: {100000 * _AE_VAT_RATE // 100:,} درهم\n"
                + f"• الإجمالي: {100000 + 100000 * _AE_VAT_RATE // 100:,} درهم"
            )

        return "اسألني بشكل أوضح عن الضرائب"

    return "اسألني عن الضرائب بشكل أوضح"
