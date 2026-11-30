"""Country tax profiles — single source of truth for statutory rates.

Every tax rate in the system MUST come from COUNTRY_TAX_PROFILES, never
from a hardcoded literal elsewhere. ``utils/tax_settings.py``,
``utils/localization/*`` and ``ai_knowledge/specialized/advanced_laws.py``
all read the same numbers from here; this module reads nothing from them
(and nothing here imports the DB, Flask, or they), so there is no import
cycle and the profiles are importable from migrations, scripts and tests.

Rates below are exactly the rates already present in this repository
(``ai_knowledge/specialized/advanced_laws.py`` and
``utils/localization/{palestine,uae,ksa}.py``). Where the repository does
not carry a statutory rate (social security, withholding tax, most VAT
registration thresholds), the field is ``None`` and labelled
``configurable``: the tenant supplies it, the system never invents it.

Supported VAT countries: PS 16%, IL 18%, AE 5%, SA 15%.
Unsupported countries resolve to the ``XX`` (null) profile: zero VAT,
no filing format, generic TRN check.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

__all__ = [
    "COUNTRY_TAX_PROFILES",
    "NULL_PROFILE",
    "SUPPORTED_COUNTRIES",
    "get_country_profile",
    "is_supported_country",
    "vat_rate_for_country",
    "corporate_rate_for_country",
    "corporate_threshold_for_country",
    "personal_brackets_for_country",
    "customs_rate_for_country",
    "excise_rate_for_country",
    "excise_rates_for_country",
    "vat_registration_threshold_for_country",
    "zakat_rate_for_country",
    "validate_tax_number",
    "compute_progressive_tax",
    "compute_corporate_tax",
    "social_insurance_amount",
    "il_pension_amount",
    "payroll_income_tax_amount",
    "statutory_rates_for_country",
    "pension_enabled_by_default",
    "national_flag_default_for_country",
    "payroll_tax_ytd",
    "compute_payroll_amounts",
]

# (upper_bound_inclusive, marginal_rate_percent) — progressive brackets.
# ``None`` upper bound means the top bracket (no ceiling).
# Palestine — Decree-Law 5/2015, Art. 4: 5% up to 75,000 NIS, 10% to 150,000,
# 15% above. Art. 3 grants a 36,000 NIS annual RESIDENT exemption, applied by
# payroll_income_tax_amount() before these bands are evaluated.
_PA_BRACKETS = (
    (Decimal("75000"), Decimal("5")),
    (Decimal("150000"), Decimal("10")),
    (None, Decimal("15")),
)
_PA_RESIDENT_EXEMPTION = Decimal("36000")

# IL tax credit point (נקדת זיכוי) annual value 2025 — deducted from the tax
# bill after brackets apply. 2.25 points for a single adult (no children).
# The employer withholds on the assumption the employee claims the statutory
# minimum; anything more is the employee's responsibility in the annual return.
_IL_CREDIT_POINT_ANNUAL = Decimal("2904.00")
_IL_DEFAULT_CREDIT_POINTS = Decimal("2.25")

# Israel 2025 thresholds (frozen by the 2025 Efficiency Law through 2027):
# Israel Tax Authority withholding booklet / Ordinance §121. The 3% high-income
# surtax (§121B) on the excess over 721,560 is applied separately.
_IL_BRACKETS = (
    (Decimal("84120"), Decimal("10")),
    (Decimal("120720"), Decimal("14")),
    (Decimal("193800"), Decimal("20")),
    (Decimal("269280"), Decimal("31")),
    (Decimal("560280"), Decimal("35")),
    (None, Decimal("47")),
)
_IL_HIGH_INCOME_SURTAX_THRESHOLD = Decimal("721560")
_IL_HIGH_INCOME_SURTAX_RATE = Decimal("3")

NULL_PROFILE = {
    "code": "XX",
    "name": "Unknown / Not Supported",
    "vat_rate": Decimal("0"),
    "vat_return_format": "null",
    "vat_registration_threshold": None,
    "vat_registration_currency": None,
    "corporate_rate": Decimal("0"),
    "corporate_threshold": None,
    "corporate_threshold_currency": None,
    "zakat_rate": None,
    "personal_brackets": (),
    "customs_rates": {},
    "customs_default_rate": None,
    "excise_rates": {},
    "wht_default_rate": None,
    "social_employee_rate": None,
    "social_employer_rate": None,
    "social_employee_rate_upper": None,
    "social_employer_rate_upper": None,
    "social_ceiling": None,
    "social_floor": None,
    "pension_employee_rate": None,
    "pension_employer_rate": None,
    "pension_national_rate_employee": None,
    "pension_national_rate_employer": None,
    "pension_ceiling": None,
    "pension_floor": None,
    "gosi_joined_2024_07_03_or_later": None,
    "gosi_joined_before": None,
    "gosi_non_national_employer": None,
    "gosi_ceiling": None,
    "gosi_floor": None,
    "income_tax_credit_points_applies": False,
    "payroll_national_flag_required": False,
    # Statutory pension is opt-out by default only where the law makes it
    # mandatory (IL). Elsewhere an explicit tenant switch is required.
    "pension_enabled_by_default": False,
    "is_national_default": False,
    "social_configurable": True,
    "tax_number_pattern": r"^\d{5,}$",
    "filing_note": "Country not supported: zero VAT, no statutory filing format.",
}

COUNTRY_TAX_PROFILES = {
    "PS": {
        "code": "PS",
        "name": "Palestine (فلسطين)",
        "vat_rate": Decimal("16.00"),
        "vat_return_format": "pma_xml_v1",
        "vat_registration_threshold": None,
        "vat_registration_currency": None,
        "corporate_rate": Decimal("15"),
        "corporate_threshold": None,
        "corporate_threshold_currency": None,
        "zakat_rate": None,
        "personal_brackets": _PA_BRACKETS,
        "customs_rates": {"agricultural": Decimal("10"), "industrial": Decimal("15"), "luxury": Decimal("30")},
        "customs_default_rate": Decimal("15"),
        "excise_rates": {},
        "wht_default_rate": None,
        "social_employee_rate": Decimal("7.00"),
        "social_employer_rate": Decimal("9.00"),
        "social_ceiling": Decimal("18800"),
        "social_floor": Decimal("1880"),
        "income_tax_credit_points_applies": False,
        "payroll_national_flag_required": False,
        "pension_enabled_by_default": False,
        "is_national_default": True,  # NSSF covers every employee
        "social_configurable": True,
        "tax_number_pattern": r"^\d{9,11}$",
        "filing_note": "VAT return: PMA MoF XML. Corporate income tax 15% standard.",
    },
    "IL": {
        "code": "IL",
        "name": "Israel (إسرائيل)",
        "vat_rate": Decimal("18.00"),
        "vat_return_format": "il_vat_v1",
        "vat_registration_threshold": None,
        "vat_registration_currency": None,
        "corporate_rate": Decimal("23"),
        "corporate_threshold": None,
        "corporate_threshold_currency": None,
        "zakat_rate": None,
        "personal_brackets": _IL_BRACKETS,
        "customs_rates": {"agricultural": Decimal("12"), "industrial": Decimal("18"), "luxury": Decimal("35")},
        "customs_default_rate": Decimal("18"),
        "excise_rates": {},
        "wht_default_rate": None,
        # The flat keys below are the 2025 baseline and are kept for callers
        # that read the profile directly. Payroll selects a dated revision
        # from ``social_revisions`` by the payroll date (as GOSI does), so a
        # 2026 run uses the current statutory bands and thresholds.
        "social_employee_rate": Decimal("3.50"),
        "social_employer_rate": Decimal("4.51"),
        "social_employee_rate_upper": Decimal("12.00"),
        "social_employer_rate_upper": Decimal("7.60"),
        "social_ceiling": Decimal("50695"),
        "social_floor": Decimal("7522"),
        "social_revisions": (
            {
                "effective_from": "2025-01-01",
                "social_employee_rate": Decimal("3.50"),
                "social_employer_rate": Decimal("4.51"),
                "social_employee_rate_upper": Decimal("12.00"),
                "social_employer_rate_upper": Decimal("7.60"),
                "social_ceiling": Decimal("50695"),
                "social_floor": Decimal("7522"),
            },
            {
                "effective_from": "2026-01-01",
                # Bituach Leumi + Mas Briut, in force 01/01/2026 (btl.gov.il):
                # employee lower band 4.27% (1.04% national + 3.23% health),
                # upper band 12.17% (7% + 5.17%); bands at 7,703 / 51,910.
                "social_employee_rate": Decimal("4.27"),
                "social_employer_rate": Decimal("4.51"),
                "social_employee_rate_upper": Decimal("12.17"),
                "social_employer_rate_upper": Decimal("7.60"),
                "social_ceiling": Decimal("51910"),
                "social_floor": Decimal("7703"),
            },
        ),
        # Mandatory pension (Extension Order, benefits components only) —
        # employee 6.0% from gross, employer 6.5% on top of it. The employer
        # severance component (6%) is covered by the end-of-service provision
        # this system already accrues; computing it here would double-count.
        "pension_employee_rate": Decimal("6.00"),
        "pension_employer_rate": Decimal("6.50"),
        "income_tax_credit_points_applies": True,
        "payroll_national_flag_required": False,
        # IL pension is mandatory by extension order: on unless the tenant
        # knowingly switches it off. Bituach Leumi covers every employee.
        "pension_enabled_by_default": True,
        "is_national_default": True,
        "social_configurable": True,
        "tax_number_pattern": r"^\d{9}$",
        "filing_note": "VAT return: Israeli Tax Authority (Mas Hachnaasa) report.",
    },
    "AE": {
        "code": "AE",
        "name": "UAE (الإمارات)",
        "vat_rate": Decimal("5.00"),
        "vat_return_format": "fta_vat201_v1",
        "vat_registration_threshold": Decimal("375000"),
        "vat_registration_currency": "AED",
        "corporate_rate": Decimal("9"),
        "corporate_threshold": Decimal("375000"),
        "corporate_threshold_currency": "AED",
        "zakat_rate": None,
        "personal_brackets": (),
        "customs_rates": {"standard": Decimal("5")},
        "customs_default_rate": Decimal("5"),
        "excise_rates": {
            "tobacco": Decimal("100"),
            "energy_drinks": Decimal("100"),
            "soft_drinks": Decimal("50"),
            "electronic_smoking": Decimal("100"),
            "sweetened_drinks": Decimal("50"),
        },
        "wht_default_rate": None,
        "pension_national_rate_employee": Decimal("11"),
        "pension_national_rate_employer": Decimal("15"),
        "pension_ceiling": Decimal("70000"),
        "pension_floor": Decimal("3000"),
        # GPSSA covers UAE nationals only — the flag must be confirmed.
        "pension_enabled_by_default": False,
        "is_national_default": False,
        "social_configurable": True,
        "tax_number_pattern": r"^\d{15}$",
        "filing_note": (
            "VAT return: FTA VAT201. Corporate tax: 0% up to AED 375,000 taxable "
            "income, 9% above (Federal Decree-Law No. 47 of 2022). The threshold "
            "is a profile field so it can be lowered/rised without a code change."
        ),
    },
    "SA": {
        "code": "SA",
        "name": "Saudi Arabia (السعودية)",
        "vat_rate": Decimal("15.00"),
        "vat_return_format": "zatca_vat_v3",
        "vat_registration_threshold": None,
        "vat_registration_currency": None,
        "corporate_rate": Decimal("20"),
        "corporate_threshold": None,
        "corporate_threshold_currency": None,
        "zakat_rate": Decimal("2.5"),
        "personal_brackets": (),
        "customs_rates": {"standard": Decimal("15")},
        "customs_default_rate": Decimal("15"),
        "excise_rates": {"tobacco": Decimal("100"), "energy_drinks": Decimal("100"), "soft_drinks": Decimal("50")},
        "wht_default_rate": None,
        # New-entrant annuities rise by 0.5pp per side every 1 July until
        # 2028; the selected band depends on the PAYROLL date, not the join
        # date alone. The values below are the 2026-07-01 band.
        "gosi_joined_2024_07_03_or_later": {
            "employee": Decimal("10.75"),
            "employer": Decimal("12.75"),
        },
        "gosi_new_entrant_schedule": (
            ("2024-07-03", Decimal("9.75"), Decimal("11.75")),
            ("2025-07-01", Decimal("10.25"), Decimal("12.25")),
            ("2026-07-01", Decimal("10.75"), Decimal("12.75")),
            ("2027-07-01", Decimal("11.25"), Decimal("13.25")),
            ("2028-07-01", Decimal("11.75"), Decimal("13.75")),
        ),
        "gosi_joined_before": {
            "employee": Decimal("9.75"),
            "employer": Decimal("11.75"),
        },
        "gosi_non_national_employer": Decimal("2"),
        "gosi_ceiling": Decimal("45000"),
        "gosi_floor": Decimal("1500"),  # Annuities branch (Saudis)
        "gosi_occupational_hazard_floor": Decimal("400"),  # expatriates
        # GOSI annuities cover Saudi nationals only — the flag must be
        # confirmed; expatriates are charged only the employer hazard leg.
        "pension_enabled_by_default": False,
        "is_national_default": False,
        "social_configurable": True,
        "tax_number_pattern": r"^3\d{14}$",
        "filing_note": "VAT return: ZATCA. Corporate tax 20%; zakat 2.5% applies per ZATCA rules (tenant-configured).",
    },
}

SUPPORTED_COUNTRIES = tuple(COUNTRY_TAX_PROFILES.keys())


def _norm(code) -> str:
    return (code or "").strip().upper()


def get_country_profile(code) -> dict:
    """Return the statutory profile for a country code, else the null profile."""
    return COUNTRY_TAX_PROFILES.get(_norm(code), NULL_PROFILE)


def _as_rate_date(value) -> date:
    """Read a payroll date or an ISO revision date without surprises."""
    if value is None:
        return date.today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def statutory_rates_for_country(code, payroll_date=None) -> dict:
    """Profile rates in force on ``payroll_date`` (a copy, safe to mutate).

    IL social-insurance bands changed on 2026-01-01; the flat keys on the
    profile stay at their 2025 values for compatibility, while the dated
    ``social_revisions`` table is what payroll actually uses. Countries with
    no revisions simply get a copy of their profile. As with GOSI, an omitted
    date means the run is dated today.
    """
    rates = dict(get_country_profile(code))
    revisions = rates.get("social_revisions") or ()
    if not revisions:
        return rates
    as_of = _as_rate_date(payroll_date)
    selected = revisions[0]
    for revision in revisions:
        if as_of >= _as_rate_date(revision["effective_from"]):
            selected = revision
    for key, value in selected.items():
        if key != "effective_from":
            rates[key] = value
    return rates


def pension_enabled_by_default(code) -> bool:
    """Whether statutory pension is on unless the tenant opts out (IL only)."""
    return bool(get_country_profile(code).get("pension_enabled_by_default", False))


def national_flag_default_for_country(code) -> bool:
    """Default for the employee's nationality flag on new HR records."""
    return bool(get_country_profile(code).get("is_national_default", False))


def is_supported_country(code) -> bool:
    return _norm(code) in COUNTRY_TAX_PROFILES


def vat_rate_for_country(code) -> Decimal:
    return Decimal(str(get_country_profile(code).get("vat_rate") or 0))


def corporate_rate_for_country(code) -> Decimal:
    return Decimal(str(get_country_profile(code).get("corporate_rate") or 0))


def corporate_threshold_for_country(code) -> Decimal | None:
    val = get_country_profile(code).get("corporate_threshold")
    return Decimal(str(val)) if val is not None else None


def personal_brackets_for_country(code) -> tuple:
    return tuple(get_country_profile(code).get("personal_brackets") or ())


def customs_rate_for_country(code, category: str | None = None) -> Decimal | None:
    p = get_country_profile(code)
    if category and category in (p.get("customs_rates") or {}):
        return Decimal(str(p["customs_rates"][category]))
    default = p.get("customs_default_rate")
    return Decimal(str(default)) if default is not None else None


def excise_rate_for_country(code, category: str | None = None) -> Decimal | None:
    p = get_country_profile(code)
    rates = p.get("excise_rates") or {}
    if category and category in rates:
        return Decimal(str(rates[category]))
    return None


def excise_rates_for_country(code) -> dict:
    """All excise rates for a country as a ``{category: Decimal}`` mapping."""
    p = get_country_profile(code)
    return {key: Decimal(str(value)) for key, value in (p.get("excise_rates") or {}).items()}


def vat_registration_threshold_for_country(code):
    val = get_country_profile(code).get("vat_registration_threshold")
    return Decimal(str(val)) if val is not None else None


def zakat_rate_for_country(code) -> Decimal | None:
    val = get_country_profile(code).get("zakat_rate")
    return Decimal(str(val)) if val is not None else None


def validate_tax_number(tax_number: str, country_code=None) -> bool:
    """Validate a tax registration number against the country's pattern."""
    if not tax_number:
        return False
    cleaned = re.sub(r"\D", "", str(tax_number).strip())
    pattern = get_country_profile(country_code).get("tax_number_pattern") or r"^\d{5,}$"
    return bool(re.match(pattern, cleaned))


def compute_progressive_tax(income, brackets) -> Decimal:
    """Marginal-bracket tax. income in the country's filing currency."""
    total = Decimal(str(income or 0))
    if total <= 0:
        return Decimal("0")
    tax = Decimal("0")
    lower = Decimal("0")
    for upper, rate in brackets:
        if total <= lower:
            break
        slice_top = total if upper is None else min(total, Decimal(str(upper)))
        tax += (slice_top - lower) * Decimal(str(rate)) / Decimal("100")
        if upper is None:
            break
        lower = Decimal(str(upper))
    return tax.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def compute_corporate_tax(taxable_profit, country_code=None, *, tenant_threshold=None) -> dict:
    """Corporate (income) tax on taxable profit, per the country profile.

    UAE: 0% up to AED 375,000 then 9% on the excess — the threshold is a
    profile field, and ``tenant_threshold`` overrides it when the tenant
    configures its own. PS/IL/SA: flat rate, no threshold.
    """
    profit = Decimal(str(taxable_profit or 0))
    profile = get_country_profile(country_code)
    rate = Decimal(str(profile.get("corporate_rate") or 0))
    threshold = tenant_threshold
    if threshold is None:
        raw = profile.get("corporate_threshold")
        threshold = Decimal(str(raw)) if raw is not None else None
    if profit <= 0 or rate <= 0:
        return {
            "tax": Decimal("0"),
            "rate": rate,
            "threshold": threshold,
            "taxable": profit,
            "country": profile.get("code"),
        }
    if threshold is not None and profit <= threshold:
        taxable = Decimal("0")
    elif threshold is not None:
        taxable = profit - threshold
    else:
        taxable = profit
    tax = (taxable * rate / Decimal("100")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return {
        "tax": tax,
        "rate": rate,
        "threshold": threshold,
        "taxable": taxable,
        "country": profile.get("code"),
    }


# --- Payroll: statutory social insurance and income tax -----------------------


def _q3(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def _tier_split(gross: Decimal, threshold: Decimal, ceiling: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """Split a contribution base into (lower_band, upper_band, capped_base)."""
    g = min(Decimal(str(gross or 0)), Decimal(str(ceiling)))
    lower = min(g, Decimal(str(threshold)))
    upper = max(Decimal("0"), g - lower)
    return lower, upper, g


def social_insurance_amount(
    gross,
    country_code,
    *,
    is_national=False,
    joined_2024_07_03_or_later=False,
    payroll_date: date | None = None,
) -> dict:
    """Statutory employee/employer social insurance contribution for one month.

    Sources of truth are the ``social_*``/``gosi_*``/``pension_*`` fields on the
    country profile in this module — never a rate remembered in a service.
    Returns ``{"employee": Decimal, "employer": Decimal, "ceiling": Decimal|None,
    "floor": Decimal|None, "eligible": bool}`` quantized to 3dp.

    PS — NSSF (law 6/2016): employee 7%, employer 9% on the base, capped at the
    statutory ceiling (in 2025 terms: 10x the minimum wage).
    IL — Bituach Leumi + Mas Briut: two tiers, up to the reduced-rate income
    threshold and up to the max-insurable salary; above the maximum salary
    both sides are zero. Rates/thresholds are selected by ``payroll_date``
    from the profile's dated revisions (2025 and 2026 bands).
    SA — GOSI (2025): Saudi nationals; rates depend on the join date
    (before/on-after 2024-07-03). Non-nationals: employer pays 2% occupational
    hazards only.
    AE — GPSSA (Federal Decree Law No. 57 of 2023): nationals only, 11%/15%.
    """
    code = _norm(country_code)
    profile = get_country_profile(code)
    g = Decimal(str(gross or 0))
    if g <= 0:
        return {"employee": Decimal("0"), "employer": Decimal("0"), "ceiling": None, "floor": None, "eligible": False}

    if code == "PS":
        ceiling = Decimal(str(profile.get("social_ceiling") or 0)) or None
        floor = Decimal(str(profile.get("social_floor") or 0))
        insurable = max(g, floor)
        base = min(insurable, ceiling) if ceiling is not None else insurable
        employee = _q3(base * Decimal(str(profile.get("social_employee_rate") or 0)) / Decimal("100"))
        employer = _q3(base * Decimal(str(profile.get("social_employer_rate") or 0)) / Decimal("100"))
        return {
            "employee": employee,
            "employer": employer,
            "ceiling": ceiling,
            "floor": Decimal(str(profile.get("social_floor") or 0)),
            "eligible": True,
        }

    if code == "IL":
        # Select by the payroll date exactly as the GOSI new-entrant band
        # does: a January 2026 run must not use the 2025 rates.
        rates = statutory_rates_for_country(code, payroll_date)
        lower = Decimal(str(rates.get("social_floor") or 0))
        ceiling = Decimal(str(rates.get("social_ceiling") or 0))
        lower_amt, upper_amt, capped = _tier_split(g, lower, ceiling)
        emp_lower = Decimal(str(rates.get("social_employee_rate") or 0))
        emp_upper = Decimal(str(rates.get("social_employee_rate_upper") or 0))
        er_lower = Decimal(str(rates.get("social_employer_rate") or 0))
        er_upper = Decimal(str(rates.get("social_employer_rate_upper") or 0))
        employee = _q3(lower_amt * emp_lower / Decimal("100") + upper_amt * emp_upper / Decimal("100"))
        employer = _q3(lower_amt * er_lower / Decimal("100") + upper_amt * er_upper / Decimal("100"))
        return {"employee": employee, "employer": employer, "ceiling": ceiling, "floor": lower, "eligible": True}

    if code == "SA":
        gosi_ceiling = Decimal(str(profile.get("gosi_ceiling") or 0))
        national_floor = Decimal(str(profile.get("gosi_floor") or 0))
        hazard_floor = Decimal(str(profile.get("gosi_occupational_hazard_floor") or national_floor))
        if not is_national:
            # GOSI FAQ: annuities floor 1,500 for Saudis, occupational-hazards
            # floor 400 for expatriates. Applying 1,500 here over-charges every
            # low-paid non-national.
            insurable = max(g, hazard_floor)
            base = min(insurable, gosi_ceiling) if gosi_ceiling > 0 else insurable
            employee = Decimal("0")
            employer = _q3(base * Decimal(str(profile.get("gosi_non_national_employer") or 0)) / Decimal("100"))
            eligible = employer > 0
            applicable_floor = hazard_floor
        else:
            insurable = max(g, national_floor)
            base = min(insurable, gosi_ceiling) if gosi_ceiling > 0 else insurable
            if joined_2024_07_03_or_later:
                # The new-entrant annuities rate rises each 1 July until 2028;
                # select the band by the payroll month, not the join date.
                as_of = payroll_date or date.today()
                schedule = profile.get("gosi_new_entrant_schedule") or ()
                # Derive the fallback from the schedule itself so the
                # profile remains the single source of truth for rates.
                first_band = schedule[0] if schedule else None
                employee_rate = Decimal(str(first_band[1])) if first_band else Decimal("0")
                employer_rate = Decimal(str(first_band[2])) if first_band else Decimal("0")
                for effective, emp, er in schedule:
                    if as_of >= date.fromisoformat(effective):
                        employee_rate, employer_rate = emp, er
            else:
                rates = profile.get("gosi_joined_before") or {}
                employee_rate = Decimal(str(rates.get("employee") or 0))
                employer_rate = Decimal(str(rates.get("employer") or 0))
            employee = _q3(base * employee_rate / Decimal("100"))
            employer = _q3(base * employer_rate / Decimal("100"))
            eligible = True
            applicable_floor = national_floor
        return {
            "employee": employee,
            "employer": employer,
            "ceiling": gosi_ceiling,
            "floor": applicable_floor,
            "eligible": eligible,
        }

    if code == "AE":
        if not is_national:
            return {
                "employee": Decimal("0"),
                "employer": Decimal("0"),
                "ceiling": None,
                "floor": None,
                "eligible": False,
            }
        ceiling = Decimal(str(profile.get("pension_ceiling") or 0))
        pension_floor = Decimal(str(profile.get("pension_floor") or 0))
        insurable = max(g, pension_floor)
        base = min(insurable, ceiling) if ceiling > 0 else insurable
        employee = _q3(base * Decimal(str(profile.get("pension_national_rate_employee") or 0)) / Decimal("100"))
        employer = _q3(base * Decimal(str(profile.get("pension_national_rate_employer") or 0)) / Decimal("100"))
        return {
            "employee": employee,
            "employer": employer,
            "ceiling": ceiling,
            "floor": Decimal(str(profile.get("pension_floor") or 0)),
            "eligible": True,
        }

    return {"employee": Decimal("0"), "employer": Decimal("0"), "ceiling": None, "floor": None, "eligible": False}


def il_pension_amount(pensionable_salary) -> dict:
    """IL mandatory pension — benefits components (Extension Order), 2025.

    Employee 6.0% (withheld from the pensionable/basic salary) and employer
    6.5% (additional expense). The employer severance component (6%) is not
    returned here on purpose: the codebase accrues severance through the
    end-of-service provision, which is the legally correct vehicle for it.
    IL-only; returns zeros elsewhere. Uses the country profile rates.
    """
    profile = get_country_profile("IL")
    base = Decimal(str(pensionable_salary or 0))
    if base <= 0:
        return {"employee": Decimal("0"), "employer": Decimal("0"), "base": Decimal("0"), "eligible": False}
    emp_rate = Decimal(str(profile.get("pension_employee_rate") or 0))
    er_rate = Decimal(str(profile.get("pension_employer_rate") or 0))
    return {
        "employee": _q3(base * emp_rate / Decimal("100")),
        "employer": _q3(base * er_rate / Decimal("100")),
        "base": base,
        "eligible": base > 0,
    }


def payroll_income_tax_amount(annual_taxable, country_code, *, credit_points=None) -> dict:
    """Annual income tax on the taxable income for the employee's country.

    Progressive schedule from ``personal_brackets``. PS first deducts the
    36,000 NIS annual resident exemption (Decree-Law 5/2015, Art. 3). IL applies
    the 3% high-income surtax on the excess over 721,560 (§121B) and deducts the
    statutory credit points (2.25 × 2,904 at the frozen 2025 value). AE and SA
    levy no personal income tax.
    """
    code = _norm(country_code)
    profile = get_country_profile(code)
    brackets = personal_brackets_for_country(code)
    gross = Decimal(str(annual_taxable or 0))
    t = gross
    if code == "PS":
        t = max(Decimal("0"), gross - _PA_RESIDENT_EXEMPTION)
    if not brackets or t <= 0:
        return {"tax": Decimal("0"), "effective_rate": Decimal("0"), "country": code}
    tax = compute_progressive_tax(t, brackets)
    if code == "IL":
        if t > _IL_HIGH_INCOME_SURTAX_THRESHOLD:
            tax += (t - _IL_HIGH_INCOME_SURTAX_THRESHOLD) * _IL_HIGH_INCOME_SURTAX_RATE / Decimal("100")
    if bool(profile.get("income_tax_credit_points_applies")):
        points = Decimal(str(credit_points)) if credit_points is not None else _IL_DEFAULT_CREDIT_POINTS
        tax = max(Decimal("0"), _q3(tax - points * _IL_CREDIT_POINT_ANNUAL))
    tax = _q3(tax)
    rate = _q3(tax / gross * Decimal("100")) if gross > 0 else Decimal("0")
    return {"tax": tax, "effective_rate": rate, "country": code}


def payroll_tax_ytd(annual_tax, tax_period_index=1, prior_tax_withheld=0) -> dict:
    """Cumulative withholding through a payroll period, net of prior months.

    A monthly instalment is the cumulative liability to date (annual tax ×
    periods elapsed / 12) minus what was already withheld this year. When a
    salary changes mid-year the instalment adjusts instead of letting the
    annual true-up land entirely on the employee. ``tax_period_index`` counts
    payroll periods in the year (the current one included), not calendar
    months, so an employee who starts in March is at index 1.
    """
    annual = Decimal(str(annual_tax or 0))
    period = Decimal(str(tax_period_index or 1))
    if period <= Decimal("0"):
        period = Decimal("1")
    prior = Decimal(str(prior_tax_withheld or 0))
    cumulative = (annual * period / Decimal("12")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    instalment = max(Decimal("0"), (cumulative - prior).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))
    return {"cumulative": cumulative, "prior_withheld": prior, "instalment": instalment}


def compute_payroll_amounts(
    gross,
    basic_amount=None,
    country_code=None,
    *,
    payroll_date=None,
    allowances=0,
    deductions=0,
    advance_deduction_total=0,
    is_national=False,
    joined_date=None,
    joined_2024_07_03_or_later=None,
    pension_enabled=False,
    credit_points=None,
    housing_allowance=0,
    prior_tax_withheld=None,
    tax_period_index=None,
    country=None,
) -> dict:
    """Pure preview/posting computation — the one formula both paths use.

    ``gross`` is the base pay (basic salary, or days × rate for daily
    workers); ``allowances`` are added here. ``basic_amount`` is the
    pensionable/GOSI base (daily workers: days × rate). Statutory withholdings
    are computed from the dated country rates; the employee's social and
    pension shares reduce the taxable base. Advances are deducted only to the
    extent pay remains after deductions and statutory withholding.

    Returns a dict of Decimals with ``net_salary`` and every component, plus
    ``unpayable`` (statutory withholding alone exceeds pay) so the caller can
    refuse the run rather than silently post a negative salary.
    """
    code = _norm(country_code or country)
    basic = Decimal(str(basic_amount if basic_amount is not None else gross or 0))
    allow = Decimal(str(allowances or 0))
    g = Decimal(str(gross or 0)) + allow
    ded = Decimal(str(deductions or 0))
    advances = Decimal(str(advance_deduction_total or 0))

    if joined_2024_07_03_or_later is None:
        joined = _as_rate_date(joined_date) if joined_date is not None else None
        joined_after = joined is None or joined >= date(2024, 7, 3)
    else:
        joined_after = bool(joined_2024_07_03_or_later)

    # GOSI annuities are assessed on basic salary plus housing allowance only;
    # other allowances (overtime, transport, bonuses) are outside the base.
    housing = Decimal(str(housing_allowance or 0))
    social_base = min(g, basic + max(Decimal("0"), housing)) if code == "SA" else g
    social = social_insurance_amount(
        social_base,
        code,
        is_national=bool(is_national),
        joined_2024_07_03_or_later=joined_after,
        payroll_date=payroll_date,
    )
    pension = (
        il_pension_amount(basic)
        if code == "IL" and pension_enabled
        else {"employee": Decimal("0"), "employer": Decimal("0")}
    )
    social_employee = social["employee"]
    pension_employee = pension["employee"]

    annual_taxable = max(Decimal("0"), g - social_employee - pension_employee) * Decimal("12")
    annual_tax = Decimal(str(payroll_income_tax_amount(annual_taxable, code, credit_points=credit_points)["tax"]))
    if prior_tax_withheld is not None and tax_period_index is not None:
        income_tax_monthly = payroll_tax_ytd(annual_tax, tax_period_index, prior_tax_withheld)["instalment"]
    else:
        income_tax_monthly = (annual_tax / Decimal("12")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    withholding = social_employee + pension_employee + income_tax_monthly
    max_deductible = g - ded - withholding
    unpayable = max_deductible < Decimal("0")
    actual_advances = min(advances, max(Decimal("0"), max_deductible))
    net = (g - ded - actual_advances - withholding).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    return {
        "country": code,
        "gross": g,
        "basic_amount": basic,
        "allowances": allow,
        "deductions": ded,
        "advance_deduction_total": advances,
        "advances_deducted": actual_advances,
        "social_base": social_base,
        "social_employee": social_employee,
        "social_employer": social["employer"],
        "social_ceiling": social.get("ceiling"),
        "social_floor": social.get("floor"),
        "social_eligible": social.get("eligible", False),
        "pension_employee": pension_employee,
        "pension_employer": pension["employer"],
        "annual_taxable": annual_taxable,
        "annual_tax": annual_tax,
        "income_tax_monthly": income_tax_monthly,
        "withholding_total": withholding,
        "max_deductible": max_deductible,
        "unpayable": unpayable,
        "net_salary": net,
    }
