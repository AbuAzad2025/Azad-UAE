"""Pin the statutory payroll rates — dated 2025 and 2026 figures.

These tests fail if anyone edits a rate, ceiling or floor in
``utils/country_tax.py`` without deliberately bumping the legal constants.
IL social bands are selected by payroll date: 2025 keeps 3.50/12.00 with
7,522/50,695; from 2026-01-01 BTL publishes 4.27/12.17 with 7,703/51,910.
"""

from datetime import date
from decimal import Decimal

from utils.country_tax import (
    compute_payroll_amounts,
    national_flag_default_for_country,
    payroll_income_tax_amount,
    payroll_tax_ytd,
    pension_enabled_by_default,
    social_insurance_amount,
    statutory_rates_for_country,
)


def _si(gross, country, **kw):
    return social_insurance_amount(gross, country, **kw)


# Palestinian NSSF — law 6/2016 social security law.
def test_ps_nssf_rates_and_ceiling():
    result = _si(Decimal("5000"), "PS")
    assert result["employee"] == Decimal("350.000")  # 7%
    assert result["employer"] == Decimal("450.000")  # 9%
    assert result["ceiling"] == Decimal("18800")
    assert result["eligible"] is True


def test_ps_nssf_cap_applies():
    result = _si(Decimal("30000"), "PS")
    assert result["employee"] == Decimal("1316.000")  # 18800 * 7%
    assert result["employer"] == Decimal("1692.000")  # 18800 * 9%


# IL — Bituach Leumi + Mas Briut, two tiers. 2025: reduced-rate threshold
# 7,522 NIS, max insurable salary 50,695 NIS.
_IL_2025 = date(2025, 8, 1)
_IL_2026 = date(2026, 8, 1)


def test_il_two_tier_rates_low_band_2025():
    result = _si(Decimal("7000"), "IL", payroll_date=_IL_2025)
    assert result["employee"] == Decimal("245.000")  # 7000 * 3.5%
    assert result["employer"] == Decimal("315.700")  # 7000 * 4.51%


def test_il_two_tier_rates_across_threshold_2025():
    result = _si(Decimal("8000"), "IL", payroll_date=_IL_2025)
    expected_emp = Decimal("7522") * Decimal("0.035") + Decimal("478") * Decimal("0.12")
    expected_er = Decimal("7522") * Decimal("0.0451") + Decimal("478") * Decimal("0.076")
    assert result["employee"] == expected_emp.quantize(Decimal("0.001"))
    assert result["employer"] == expected_er.quantize(Decimal("0.001"))


def test_il_above_max_insurable_salary_is_capped_2025():
    result = _si(Decimal("80000"), "IL", payroll_date=_IL_2025)
    # Above the 50,695 ceiling, no additional contributions on the excess.
    assert result["ceiling"] == Decimal("50695")
    capped = _si(Decimal("50695"), "IL", payroll_date=_IL_2025)
    assert result["employee"] == capped["employee"]
    assert result["employer"] == capped["employer"]


# 2026 BTL rates: 4.27% / 12.17%, bands 7,703 / 51,910.
def test_il_two_tier_rates_low_band_2026():
    result = _si(Decimal("7000"), "IL", payroll_date=_IL_2026)
    assert result["employee"] == Decimal("298.900")  # 7000 * 4.27%
    assert result["employer"] == Decimal("315.700")  # 7000 * 4.51% (unchanged)
    assert result["floor"] == Decimal("7703")


def test_il_two_tier_rates_across_threshold_2026():
    result = _si(Decimal("8000"), "IL", payroll_date=_IL_2026)
    expected_emp = Decimal("7703") * Decimal("0.0427") + Decimal("297") * Decimal("0.1217")
    expected_er = Decimal("7703") * Decimal("0.0451") + Decimal("297") * Decimal("0.076")
    assert result["employee"] == expected_emp.quantize(Decimal("0.001"))
    assert result["employer"] == expected_er.quantize(Decimal("0.001"))


def test_il_2026_ceiling_is_51910():
    result = _si(Decimal("80000"), "IL", payroll_date=_IL_2026)
    assert result["ceiling"] == Decimal("51910")
    capped = _si(Decimal("51910"), "IL", payroll_date=_IL_2026)
    assert result["employee"] == capped["employee"]
    assert result["employer"] == capped["employer"]


def test_statutory_rates_for_country_selects_dated_revision():
    rates_2025 = statutory_rates_for_country("IL", _IL_2025)
    rates_2026 = statutory_rates_for_country("IL", _IL_2026)
    assert rates_2025["social_employee_rate"] == Decimal("3.50")
    assert rates_2025["social_floor"] == Decimal("7522")
    assert rates_2026["social_employee_rate"] == Decimal("4.27")
    assert rates_2026["social_employee_rate_upper"] == Decimal("12.17")
    assert rates_2026["social_ceiling"] == Decimal("51910")
    # The returned mapping is a copy: mutating it cannot change the profile.
    rates_2026["social_employee_rate"] = Decimal("0")
    assert statutory_rates_for_country("IL", _IL_2026)["social_employee_rate"] == Decimal("4.27")
    # Countries without revisions get a plain copy of their profile.
    assert statutory_rates_for_country("AE", _IL_2026)["vat_rate"] == Decimal("5")


# KSA — GOSI (2025). New social insurance law applies from 2024-07-03.
def test_sa_gosi_new_law_member():
    from datetime import date

    result_2025 = _si(
        Decimal("5000"), "SA", is_national=True, joined_2024_07_03_or_later=True, payroll_date=date(2025, 8, 1)
    )
    assert result_2025["employee"] == Decimal("512.500")  # 10.25% (Jul 2025 band)
    assert result_2025["employer"] == Decimal("612.500")  # 12.25%
    result_2026 = _si(
        Decimal("5000"), "SA", is_national=True, joined_2024_07_03_or_later=True, payroll_date=date(2026, 8, 1)
    )
    assert result_2026["employee"] == Decimal("537.500")  # 10.75% (Jul 2026 band)
    assert result_2026["employer"] == Decimal("637.500")  # 12.75%


def test_sa_gosi_pre_july_2024_member():
    result = _si(Decimal("5000"), "SA", is_national=True, joined_2024_07_03_or_later=False)
    assert result["employee"] == Decimal("487.500")  # 9.75%
    assert result["employer"] == Decimal("587.500")  # 11.75%


def test_sa_gosi_non_national_pays_hazards_only():
    result = _si(Decimal("5000"), "SA", is_national=False)
    assert result["employee"] == Decimal("0")
    assert result["employer"] == Decimal("100.000")  # 2% occupational hazards


def test_sa_gosi_ceiling():
    from datetime import date

    result = _si(
        Decimal("100000"),
        "SA",
        is_national=True,
        joined_2024_07_03_or_later=True,
        payroll_date=date(2025, 8, 1),
    )
    assert result["employee"] == Decimal("4612.500")  # 45000 * 10.25%


# UAE — GPSSA (Federal Decree Law No. 57 of 2023), nationals only.
def test_ae_gpssa_nationals_only():
    result = _si(Decimal("10000"), "AE", is_national=False)
    assert result["employee"] == Decimal("0")
    assert result["employer"] == Decimal("0")
    assert result["eligible"] is False


def test_ae_gpssa_national_rates():
    result = _si(Decimal("10000"), "AE", is_national=True)
    assert result["employee"] == Decimal("1100.000")  # 11%
    assert result["employer"] == Decimal("1500.000")  # 15%
    assert result["ceiling"] == Decimal("70000")


def test_ae_gpssa_ceiling():
    result = _si(Decimal("90000"), "AE", is_national=True)
    assert result["employee"] == Decimal("7700.000")  # 70000 * 11%
    assert result["employer"] == Decimal("10500.000")  # 70000 * 15%


# Personal income tax — progressive brackets in utils/country_tax.py.
def test_ae_sa_have_no_personal_income_tax():
    assert payroll_income_tax_amount(Decimal("360000"), "AE")["tax"] == Decimal("0")
    assert payroll_income_tax_amount(Decimal("360000"), "SA")["tax"] == Decimal("0")


def test_ps_income_tax_below_resident_exemption():
    # Decree-Law 5/2015 Art. 3: 36,000 NIS annual resident exemption.
    assert payroll_income_tax_amount(Decimal("30000"), "PS")["tax"] == Decimal("0.000")


def test_ps_income_tax_brackets():
    # 73,000 - 36,000 exemption = 37,000 taxable at 5%.
    assert payroll_income_tax_amount(Decimal("73000"), "PS")["tax"] == Decimal("1850.000")


def test_sa_gosi_non_national_below_hazard_floor():
    # GOSI FAQ: occupational-hazards floor is 400 SAR, not the 1,500
    # annuities floor that applies to Saudi nationals.
    result = _si(Decimal("300"), "SA", is_national=False)
    assert result["employee"] == Decimal("0")
    assert result["employer"] == Decimal("8.000")  # 400 * 2%


def test_il_income_tax_uses_credit_points():
    gross_tax = payroll_income_tax_amount(Decimal("77480"), "IL", credit_points=Decimal("0"))["tax"]
    with_credit = payroll_income_tax_amount(Decimal("77480"), "IL")["tax"]
    assert gross_tax == Decimal("7748.000")  # 77480 * 10%
    assert with_credit == Decimal("1214.000")  # 7748 - 2.25 * 2904


def test_il_income_tax_credit_points_cannot_go_negative():
    # Below the point where credit points fully offset the bill.
    assert payroll_income_tax_amount(Decimal("10000"), "IL")["tax"] == Decimal("0")


def test_unknown_country_returns_zero():
    result = _si(Decimal("5000"), "XX")
    assert result["employee"] == Decimal("0")
    assert result["employer"] == Decimal("0")
    assert payroll_income_tax_amount(Decimal("60000"), "XX")["tax"] == Decimal("0")


def test_payroll_tax_ytd_prorates_and_credits_prior_withholding():
    ytd = payroll_tax_ytd(Decimal("1200"), tax_period_index=3, prior_tax_withheld=Decimal("150"))
    assert ytd["cumulative"] == Decimal("300.000")
    assert ytd["prior_withheld"] == Decimal("150")
    assert ytd["instalment"] == Decimal("150.000")
    # A period before the employee joined is never negative.
    assert payroll_tax_ytd(Decimal("1200"), 1, Decimal("500"))["instalment"] == Decimal("0.000")


def test_statutory_flag_defaults():
    # IL pension is mandatory by extension order; Gulf pension is opt-in.
    assert pension_enabled_by_default("IL") is True
    assert pension_enabled_by_default("AE") is False
    assert pension_enabled_by_default("SA") is False
    # NSSF and Bituach Leumi cover every employee; GPSSA/GOSI annuities do not.
    assert national_flag_default_for_country("PS") is True
    assert national_flag_default_for_country("IL") is True
    assert national_flag_default_for_country("AE") is False
    assert national_flag_default_for_country("SA") is False


def test_compute_payroll_amounts_il_2026_deducts_social_and_pension_from_tax_base():
    """The single preview/post formula uses dated rates and a net tax base."""
    result = compute_payroll_amounts(
        Decimal("6000"),
        country_code="IL",
        payroll_date=_IL_2026,
        pension_enabled=True,
    )
    assert result["social_employee"] == Decimal("256.200")
    assert result["pension_employee"] == Decimal("360.000")
    assert result["pension_employer"] == Decimal("390.000")
    # Taxable base is gross minus both employee-side statutory shares.
    assert result["annual_taxable"] == (Decimal("6000") - Decimal("256.200") - Decimal("360.000")) * Decimal("12")
    assert result["income_tax_monthly"] == Decimal("0.000")
    assert result["withholding_total"] == Decimal("616.200")
    assert result["net_salary"] == Decimal("5383.800")
    assert result["unpayable"] is False


def test_compute_payroll_amounts_advances_are_capped_by_take_home_pay():
    result = compute_payroll_amounts(
        Decimal("6000"),
        country_code="IL",
        payroll_date=_IL_2026,
        deductions=Decimal("100"),
        advance_deduction_total=Decimal("99999"),
    )
    assert result["advances_deducted"] == result["max_deductible"]
    assert result["net_salary"] >= Decimal("0")
