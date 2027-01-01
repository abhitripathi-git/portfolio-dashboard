"""Indian Income Tax & Advance Tax engine (New Tax Regime u/s 115BAC, FY 2026-27)."""

from __future__ import annotations

from typing import Any

NEW_REGIME_SLABS: tuple[tuple[float, float], ...] = (
    (400_000.0, 0.00),
    (800_000.0, 0.05),
    (1_200_000.0, 0.10),
    (1_600_000.0, 0.15),
    (2_000_000.0, 0.20),
    (2_400_000.0, 0.25),
    (float("inf"), 0.30),
)

STANDARD_DEDUCTION_NEW = 75_000.0
LTCG_112A_EXEMPTION = 125_000.0
ADVANCE_TAX_QUARTERS: tuple[tuple[str, str, float], ...] = (
    ("Q1", "15 Jun", 0.15),
    ("Q2", "15 Sep", 0.45),
    ("Q3", "15 Dec", 0.75),
    ("Q4", "15 Mar", 1.00),
)


def classify_mf_tax_category(scheme_name: str, cap_alloc: dict[str, Any] | None = None) -> str:
    """Classify a mutual fund / ETF for Indian capital gains tax treatment.

    Returns one of:
      - `"equity_oriented"`: >=65% domestic equity (Sec 111A 20% STCG / Sec 112A 12.5% LTCG + ₹1.25L exemption).
      - `"foreign_or_other_112"`: foreign FoF/ETF, gold/silver, or non-65% hybrid (24m LTCG @ 12.5%, no ₹1.25L exemption, STCG slab).
      - `"debt_slab"`: liquid, gilt, bond, money market, Sec 50AA debt (slab rate regardless of holding period).
    """
    import re

    name_l = str(scheme_name or "").lower()
    if re.search(r"\b(liquid|overnight|gilt|money\s*market|ultra\s*short|short\s*duration|corporate\s*bond|banking\s*(&|and)\s*psu|dynamic\s*bond|low\s*duration|credit\s*risk|floater|floating\s*rate|treasury|debt|bond\s*fund|fixed\s*maturity|fmp|target\s*maturity)\b", name_l):
        return "debt_slab"
    if re.search(r"\b(nasdaq|s&p\s*500|s&p|dow\s*jones|nyse|global|international|overseas|gift|ifsc|world|us\s*equity|us\s*tech|china|europe|japan|taiwan|brazil|hang\s*seng|gold|silver|precious|commodity|mon100|mafang|hngsnbees)\b", name_l):
        return "foreign_or_other_112"

    # Prefer factsheet/Groww cap allocation when available
    if isinstance(cap_alloc, dict):
        saved_cat = str(cap_alloc.get("tax_category") or "").strip().lower()
        if saved_cat in ("equity_oriented", "foreign_or_other_112", "debt_slab"):
            return saved_cat
        dom_eq = (
            float(cap_alloc.get("large_pct") or 0.0)
            + float(cap_alloc.get("mid_pct") or 0.0)
            + float(cap_alloc.get("small_pct") or 0.0)
        )
        other_pct = float(cap_alloc.get("other_pct") or 0.0)
        if dom_eq + other_pct >= 50.0:
            if dom_eq >= 65.0:
                return "equity_oriented"
            if dom_eq < 20.0:
                return "debt_slab"
            return "foreign_or_other_112"

    if re.search(r"\b(multi\s*asset|balanced\s*advantage|hybrid|equity\s*savings|arbitrage|fof|fund\s*of\s*funds)\b", name_l):
        if "arbitrage" in name_l or "equity savings" in name_l or "aggressive" in name_l:
            return "equity_oriented"
        return "foreign_or_other_112"
    return "equity_oriented"


def default_tax_profile(owner: str = "Abhishek", fy: str = "2026-27") -> dict[str, Any]:
    """Return a clean default tax profile dict for an individual owner."""
    return {
        "owner": owner,
        "fy": fy,
        # 1. Salary
        "gross_salary": 0.0,
        "employer_nps": 0.0,
        "standard_deduction": STANDARD_DEDUCTION_NEW,
        "assume_salary_tds_full": True,
        "manual_salary_tds": 0.0,
        # 2. Capital Gains (5paisa / MF)
        "stcg_equity": 0.0,
        "ltcg_equity": 0.0,
        "mf_stcg": 0.0,
        "mf_ltcg": 0.0,
        "ltcg_112_other": 0.0,
        "other_cg_slab": 0.0,
        # 3. F&O & Commodity (Meru Capital managed)
        "fno_pnl": 0.0,
        "commodity_pnl": 0.0,
        "fno_comm_charges": 0.0,
        "fno_report_as_of": "",
        "intraday_pnl": 0.0,
        "meru_enabled": True,
        "meru_fee_pct": 30.0,
        "meru_include_gst": False,
        "meru_settled_through": "",
        "meru_settled_profit_baseline": None,
        # List of {"date": str, "period": str, "billed_through": str, "profit_covered": float, "fee_amount": float, "notes": str}
        "meru_invoices": [],
        # 4. Carry-forward losses from prior years
        "cf_stcl": 0.0,
        "cf_ltcl": 0.0,
        "cf_fno_loss": 0.0,
        "cf_spec_loss": 0.0,
        # 5. Other Income (HDFC Bank / AIS Statements)
        "dividend_income": 0.0,
        "dividend_source": "",
        "dividend_by_source": {},
        "bank_interest": 0.0,
        "epf_interest": 0.0,
        "other_income": 0.0,
        # 6. TDS / TCS & Tax Paid
        "tds_lrs_tcs": 0.0,
        "tds_dividend": 0.0,
        "tds_interest": 0.0,
        "tds_other": 0.0,
        "advance_tax_paid": 0.0,
        # List of {"date": str, "ref": str, "type": str, "amount": float, "notes": str}
        "advance_tax_challans": [],
        # Metadata
        "last_5paisa_file": "",
        "last_bank_file": "",
    }


DIVIDEND_SOURCE_PRIORITY: dict[str, int] = {
    "ais": 4,
    "5paisa": 3,
    "26as": 2,
    "bank": 1,
}


def merge_dividend_income(profile: dict[str, Any], new_amount: float, source: str) -> str:
    """Merge dividend income across AIS / 5paisa / Form 26AS / Bank without double-counting.

    Priority:
      - AIS always wins (gross payouts across all brokers/RTAs).
      - If AIS is already saved, other sources are recorded for comparison but do not overwrite it.
      - Re-uploading the same source refreshes its figure cleanly.
      - Between non-AIS sources (5paisa / 26AS / Bank / manual), keeps max(existing, new).
    """
    src = (source or "").strip().lower()
    val = round(float(new_amount or 0.0), 2)
    if val <= 0.0:
        return "dividend skipped (₹0)"

    by_src = dict(profile.get("dividend_by_source") or {})
    by_src[src] = val
    profile["dividend_by_source"] = by_src

    cur_val = round(float(profile.get("dividend_income") or 0.0), 2)
    cur_src = str(profile.get("dividend_source") or "").strip().lower()
    mismatch = f" (diff vs {cur_src or 'DB'} ₹{cur_val:,.2f})" if cur_val > 0 and abs(cur_val - val) > 1.0 else ""

    if src == "ais":
        profile["dividend_income"] = val
        profile["dividend_source"] = "ais"
        return f"dividend set to AIS ₹{val:,.2f}{mismatch}"

    if cur_src == "ais" and cur_val > 0.0:
        return f"kept AIS dividend ₹{cur_val:,.2f}; saved {src} ₹{val:,.2f}{mismatch}"

    if cur_val <= 0.0 or cur_src == src:
        profile["dividend_income"] = val
        profile["dividend_source"] = src
        return f"dividend set to {src} ₹{val:,.2f}"

    if val >= cur_val:
        profile["dividend_income"] = val
        profile["dividend_source"] = src
        return f"dividend updated to {src} ₹{val:,.2f} (higher than {cur_src or 'DB'} ₹{cur_val:,.2f})"

    return f"kept {cur_src or 'DB'} dividend ₹{cur_val:,.2f}; saved {src} ₹{val:,.2f}{mismatch}"


def _compute_slab_tax(income: float) -> float:
    """Compute basic income tax under New Tax Regime FY 2026-27 slabs (pre-rebate/surcharge)."""
    if income <= 0.0:
        return 0.0
    tax = 0.0
    prev = 0.0
    for upper, rate in NEW_REGIME_SLABS:
        if income <= prev:
            break
        taxable_slice = min(income, upper) - prev
        if taxable_slice > 0:
            tax += taxable_slice * rate
        prev = upper
    return tax


def _surcharge_rate_new_regime(total_income: float, non_capped_income: float | None = None) -> float:
    """Return applicable New Regime surcharge rate (max 25%).

    Per First Schedule / Sec 115BAC proviso, the 25% tier (> ₹2 Cr) triggers ONLY when
    income EXCLUDING Sec 111A STCG, Sec 112A LTCG, and Dividend exceeds ₹2 Cr.
    """
    check_25 = total_income if non_capped_income is None else non_capped_income
    if check_25 > 20_000_000.0:
        return 0.25
    if total_income > 10_000_000.0:
        return 0.15
    if total_income > 5_000_000.0:
        return 0.10
    return 0.0


def _compute_slab_tax_with_87a(total_slab_income: float, non_div_slab_income: float) -> tuple[float, float]:
    """Compute (non_div_slab_tax, div_slab_tax) after Sec 87A rebate (up to ₹12L) & marginal relief."""
    slab_tax_total = _compute_slab_tax(total_slab_income)
    slab_tax_ex_div = _compute_slab_tax(non_div_slab_income)
    basic_div_tax = max(0.0, slab_tax_total - slab_tax_ex_div)
    basic_slab_non_div_tax = slab_tax_ex_div
    if total_slab_income <= 1_200_000.0:
        rebate = min(slab_tax_total, 60_000.0)
        nd_cut = min(rebate, basic_slab_non_div_tax)
        basic_slab_non_div_tax -= nd_cut
        basic_div_tax = max(0.0, basic_div_tax - (rebate - nd_cut))
    elif total_slab_income > 1_200_000.0:
        excess_over_12l = total_slab_income - 1_200_000.0
        if slab_tax_total > excess_over_12l:
            relief = slab_tax_total - excess_over_12l
            nd_cut = min(relief, basic_slab_non_div_tax)
            basic_slab_non_div_tax -= nd_cut
            basic_div_tax = max(0.0, basic_div_tax - (relief - nd_cut))
    return basic_slab_non_div_tax, basic_div_tax


def _apply_basic_exemption_shift(
    total_slab_income: float,
    net_stcg: float,
    net_ltcg_other: float,
    net_ltcg: float,
) -> tuple[float, float, float, float]:
    """Absorb unexhausted ₹4L New Regime basic exemption against STCG/LTCG (resident individual provisos).

    Order minimizes tax: 20% STCG -> 12.5% Sec 112 LTCG -> 12.5% Sec 112A LTCG (after ₹1.25L exemption).
    Returns (rem_basic_used, eff_stcg, eff_ltcg_other, eff_ltcg_above_125k).
    """
    rem_basic = max(0.0, 400_000.0 - max(0.0, total_slab_income))
    eff_stcg = max(0.0, net_stcg)
    eff_ltcg_other = max(0.0, net_ltcg_other)
    eff_ltcg_112a = max(0.0, net_ltcg - LTCG_112A_EXEMPTION)
    used = 0.0
    if rem_basic > 0.0:
        c = min(rem_basic, eff_stcg)
        eff_stcg -= c
        rem_basic -= c
        used += c
    if rem_basic > 0.0:
        c = min(rem_basic, eff_ltcg_other)
        eff_ltcg_other -= c
        rem_basic -= c
        used += c
    if rem_basic > 0.0:
        c = min(rem_basic, eff_ltcg_112a)
        eff_ltcg_112a -= c
        rem_basic -= c
        used += c
    return used, eff_stcg, eff_ltcg_other, eff_ltcg_112a


def _compute_surcharge_with_caps(
    total_income: float,
    basic_slab_non_div_tax: float,
    basic_div_tax: float,
    basic_stcg_tax: float,
    basic_ltcg_tax: float,
    non_div_slab_income: float | None = None,
    taxable_div_income: float = 0.0,
    taxable_stcg_income: float = 0.0,
    taxable_ltcg_income: float = 0.0,
    taxable_ltcg_other_income: float = 0.0,
    basic_ltcg_other_tax: float = 0.0,
) -> tuple[float, float, float]:
    """Compute surcharge with 15% cap on STCG (111A), LTCG (112A/112), and Dividend + exact marginal relief.

    Returns (total_surcharge, uncapped_rate, capped_rate).
    """
    base_for_25 = non_div_slab_income if non_div_slab_income is not None else total_income
    uncapped_rate = _surcharge_rate_new_regime(total_income, non_capped_income=base_for_25)
    if uncapped_rate == 0.0:
        return 0.0, 0.0, 0.0

    capped_rate = min(uncapped_rate, 0.15)
    capped_basic_tax = basic_div_tax + basic_stcg_tax + basic_ltcg_tax + basic_ltcg_other_tax
    raw_surcharge = basic_slab_non_div_tax * uncapped_rate + capped_basic_tax * capped_rate
    total_basic = basic_slab_non_div_tax + capped_basic_tax

    def _tax_at_threshold(thresh: float, prev_rate: float) -> float:
        # Remove excess income from highest-rate uncapped slab first, then dividend, STCG, LTCG
        excess = max(0.0, total_income - thresh)
        rem = excess

        nd_inc = max(0.0, base_for_25)
        cut_nd = min(rem, nd_inc)
        nd_at = nd_inc - cut_nd
        rem -= cut_nd

        div_at = max(0.0, taxable_div_income)
        cut_div = min(rem, div_at)
        div_at -= cut_div
        rem -= cut_div

        st_at = max(0.0, taxable_stcg_income)
        cut_st = min(rem, st_at)
        st_at -= cut_st
        rem -= cut_st

        lt_o_at = max(0.0, taxable_ltcg_other_income)
        cut_lto = min(rem, lt_o_at)
        lt_o_at -= cut_lto
        rem -= cut_lto

        lt_at = max(0.0, taxable_ltcg_income)
        cut_lt = min(rem, lt_at)
        lt_at -= cut_lt

        if non_div_slab_income is not None:
            nd_tax_t, div_tax_t = _compute_slab_tax_with_87a(nd_at + div_at, nd_at)
            _, st_eff_t, lto_eff_t, lt_eff_t = _apply_basic_exemption_shift(nd_at + div_at, st_at, lt_o_at, lt_at)
            st_tax_t = st_eff_t * 0.20
            lt_o_tax_t = lto_eff_t * 0.125
            lt_tax_t = lt_eff_t * 0.125
            prev_capped = min(prev_rate, 0.15)
            return (nd_tax_t * (1.0 + prev_rate)) + ((div_tax_t + st_tax_t + lt_o_tax_t + lt_tax_t) * (1.0 + prev_capped))

        # Fallback when caller only supplied basic taxes (pure slab salary test)
        nd_tax_t, _ = _compute_slab_tax_with_87a(nd_at, nd_at)
        return nd_tax_t * (1.0 + prev_rate)

    # Check exact marginal relief at applicable surcharge tier threshold
    if base_for_25 > 20_000_000.0:
        excess_2cr = base_for_25 - 20_000_000.0
        max_tax = _tax_at_threshold(total_income - excess_2cr, 0.15) + excess_2cr
        if total_basic + raw_surcharge > max_tax:
            raw_surcharge = max(0.0, max_tax - total_basic)
    elif total_income > 10_000_000.0 and uncapped_rate == 0.15:
        excess_1cr = total_income - 10_000_000.0
        max_tax = _tax_at_threshold(10_000_000.0, 0.10) + excess_1cr
        if total_basic + raw_surcharge > max_tax:
            raw_surcharge = max(0.0, max_tax - total_basic)
    elif total_income > 5_000_000.0 and uncapped_rate == 0.10:
        excess_50l = total_income - 5_000_000.0
        max_tax = _tax_at_threshold(5_000_000.0, 0.0) + excess_50l
        if total_basic + raw_surcharge > max_tax:
            raw_surcharge = max(0.0, max_tax - total_basic)

    return raw_surcharge, uncapped_rate, capped_rate


def _floor_100(amount: float) -> float:
    """Round down to nearest multiple of ₹100 per Rule 119A of the Income-tax Rules."""
    if amount <= 0.0:
        return 0.0
    return float(int(amount // 100.0) * 100)


def infer_billed_through_date(period: str, invoice_date: str = "") -> str:
    """Infer month-end ISO date ('YYYY-MM-DD') covered by a Meru invoice period label.

    Examples:
      - 'Oct-Dec 2026' -> '2026-12-31'
      - 'Jan-Sep 2026' -> '2026-09-30'
      - 'Jan-Mar 2027' -> '2027-03-31'
      - 'Q3 2026-27'   -> '2026-12-31'
      - 'Dec 2026'     -> '2026-12-31'
    """
    import calendar
    from datetime import date as _date
    import re as _re

    p = str(period or "").strip()
    if not p:
        return ""

    # 1. Explicit Q1-Q4 with FY like "Q3 2026-27" or "Q4 FY2026-27"
    mq_fy = _re.search(r"\bQ([1-4])\s*(?:FY\s*)?(20\d{2})\s*[-/]\s*(\d{2,4})\b", p, flags=_re.IGNORECASE)
    if mq_fy:
        q = int(mq_fy.group(1))
        y1 = int(mq_fy.group(2))
        q_end = {1: (y1, 6, 30), 2: (y1, 9, 30), 3: (y1, 12, 31), 4: (y1 + 1, 3, 31)}
        yr, mo, dy = q_end[q]
        return _date(yr, mo, dy).isoformat()

    # 2. Month + Year (uses the LAST match in ranges like "Jan-Sep 2026", "Oct 2026 - Dec 2026")
    month_map = {
        "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
        "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
        "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
        "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    }
    m_hits = _re.findall(r"\b([A-Za-z]{3,9})\s+(20\d{2})\b", p)
    for mon_raw, yr_raw in reversed(m_hits):
        mo = month_map.get(mon_raw.lower())
        if mo is not None:
            yr = int(yr_raw)
            last_day = calendar.monthrange(yr, mo)[1]
            return _date(yr, mo, last_day).isoformat()

    # 3. ISO YYYY-MM
    m_ym = _re.search(r"\b(20\d{2})-(0[1-9]|1[0-2])\b", p)
    if m_ym:
        yr, mo = int(m_ym.group(1)), int(m_ym.group(2))
        return _date(yr, mo, calendar.monthrange(yr, mo)[1]).isoformat()

    # 4. Bare Q1-Q4 using invoice_date as reference FY (only when period explicitly looks like a quarter)
    mq_bare = _re.fullmatch(r"Q([1-4])", p, flags=_re.IGNORECASE)
    if mq_bare and invoice_date:
        try:
            inv_d = _date.fromisoformat(str(invoice_date)[:10])
            fy0 = inv_d.year if inv_d.month >= 4 else inv_d.year - 1
            # Invoice dated Jan 1 for Q3 refers to Dec 31 of the same FY
            q = int(mq_bare.group(1))
            q_end = {1: (fy0, 6, 30), 2: (fy0, 9, 30), 3: (fy0, 12, 31), 4: (fy0 + 1, 3, 31)}
            yr, mo, dy = q_end[q]
            return _date(yr, mo, dy).isoformat()
        except ValueError:
            pass
    return ""


def infer_report_as_of_date(filename: str) -> str:
    """Extract end date ('YYYY-MM-DD') from filenames like 'TaxReport_58403453_2026-04-01_to_2027-01-01.xlsx'."""
    import re as _re
    from datetime import date as _date

    txt = str(filename or "")
    m_to = _re.search(r"(?:to|_|-)(\d{4}-\d{2}-\d{2})(?!\d)", txt, flags=_re.IGNORECASE)
    # Prefer the LAST YYYY-MM-DD token in filename (always the end date in 'start_to_end' patterns)
    all_iso = _re.findall(r"(\d{4}-\d{2}-\d{2})", txt)
    cand = all_iso[-1] if all_iso else (m_to.group(1) if m_to else "")
    if cand:
        try:
            return _date.fromisoformat(cand).isoformat()
        except ValueError:
            return ""
    return ""


def _parse_iso_date_safe(val: Any) -> "date | None":
    from datetime import date as _date

    s = str(val or "").strip()[:10]
    if not s:
        return None
    try:
        return _date.fromisoformat(s)
    except ValueError:
        return None


def compute_meru_deduction(profile: dict[str, Any]) -> dict[str, Any]:
    """Compute Meru Capital fee with strict 5paisa-income / actual-invoice-expense discipline.

    - Pre-fee trading profit (source of truth = 5paisa) = (fno_pnl + commodity_pnl) - fno_comm_charges.
    - Actual Meru invoices (source of truth for deduction u/s 37(1)) are NEVER replaced by estimates.
    - Settlement rule:
      1. If an uploaded invoice's `billed_through` date covers `fno_report_as_of` (allowing +1 day
         rollover so a `2027-01-01` EOD report counts as settled by an `Oct-Dec 2026` invoice ending
         `2026-12-31`), tentative fee drops to ₹0 (eliminates phantom deductions from HWM / expense gaps).
      2. If `fno_report_as_of` advances past `meru_settled_through + 1 day` AND a profit baseline is
         recorded (`meru_settled_profit_baseline`), tentative 30% applies ONLY to NEW profit earned
         after that baseline — never resurrecting prior quarters' ~2-3% billing gap.
      3. Legacy fallback (no `billed_through` / baseline): sums per-invoice `profit_covered` (or
         infers `fee_amount / effective_rate`), keeping existing additive behavior.
    """
    from datetime import timedelta

    fno = float(profile.get("fno_pnl") or 0.0)
    comm = float(profile.get("commodity_pnl") or 0.0)
    charges = max(0.0, float(profile.get("fno_comm_charges") or 0.0))
    net_trading_profit = fno + comm - charges

    enabled = bool(profile.get("meru_enabled", True))
    raw_meru_pct = profile.get("meru_fee_pct")
    base_pct = max(0.0, float(30.0 if raw_meru_pct is None else raw_meru_pct)) / 100.0
    gst_mult = 1.18 if bool(profile.get("meru_include_gst", False)) else 1.0
    eff_rate = base_pct * gst_mult

    invoices = list(profile.get("meru_invoices") or [])
    actual_invoiced_fee = 0.0
    additive_covered_profit = 0.0
    latest_billed_dt = None
    for inv in invoices:
        fee = max(0.0, float(inv.get("fee_amount") or 0.0))
        actual_invoiced_fee += fee
        pc = float(inv.get("profit_covered") or 0.0)
        if pc > 0:
            additive_covered_profit += pc
        elif eff_rate > 0 and fee > 0:
            additive_covered_profit += fee / eff_rate
        bt_str = str(inv.get("billed_through") or "").strip() or infer_billed_through_date(
            str(inv.get("period") or ""),
            str(inv.get("date") or ""),
        )
        bt_dt = _parse_iso_date_safe(bt_str)
        if bt_dt is not None and (latest_billed_dt is None or bt_dt > latest_billed_dt):
            latest_billed_dt = bt_dt

    prof_settled_dt = _parse_iso_date_safe(profile.get("meru_settled_through"))
    if prof_settled_dt is not None and (latest_billed_dt is None or prof_settled_dt > latest_billed_dt):
        latest_billed_dt = prof_settled_dt

    report_dt = _parse_iso_date_safe(profile.get("fno_report_as_of"))
    raw_baseline = profile.get("meru_settled_profit_baseline")
    has_baseline = raw_baseline is not None and str(raw_baseline).strip() != ""
    baseline_val = float(raw_baseline) if has_baseline else 0.0

    is_settled = False
    settlement_mode = "inferred"
    covered_profit = additive_covered_profit

    if not enabled or net_trading_profit <= 0.0:
        tentative_fee = 0.0
        uninvoiced_profit = 0.0
        if latest_billed_dt is not None and report_dt is not None and report_dt <= latest_billed_dt + timedelta(days=1):
            is_settled = True
            settlement_mode = "settled_period"
    elif latest_billed_dt is not None and report_dt is not None and report_dt <= latest_billed_dt + timedelta(days=1):
        # Period is completely billed through the latest uploaded 5paisa Tax P&L!
        is_settled = True
        settlement_mode = "settled_period"
        covered_profit = net_trading_profit
        uninvoiced_profit = 0.0
        tentative_fee = 0.0
    elif has_baseline and latest_billed_dt is not None:
        # Post-invoice period: estimate tentative fee ONLY on incremental profit beyond settled baseline
        settlement_mode = "baseline_delta"
        covered_profit = min(net_trading_profit, max(0.0, baseline_val))
        uninvoiced_profit = max(0.0, net_trading_profit - baseline_val)
        tentative_fee = uninvoiced_profit * eff_rate
    else:
        # Legacy additive fallback (no billed_through / baseline)
        uninvoiced_profit = max(0.0, net_trading_profit - additive_covered_profit)
        tentative_fee = uninvoiced_profit * eff_rate

    total_meru_fee = actual_invoiced_fee + tentative_fee
    taxable_fno_comm = net_trading_profit - total_meru_fee
    actual_effective_pct = (actual_invoiced_fee / net_trading_profit * 100.0) if net_trading_profit > 0.0 else 0.0
    coverage_pct = (
        100.0
        if is_settled and actual_invoiced_fee > 0.0
        else (
            min(100.0, (covered_profit / net_trading_profit * 100.0))
            if net_trading_profit > 0.0 and covered_profit > 0.0
            else 0.0
        )
    )
    return {
        "gross_fno_comm": round(fno + comm, 2),
        "fno_comm_charges": round(charges, 2),
        "net_trading_profit_pre_meru": round(net_trading_profit, 2),
        "effective_meru_rate_pct": round(eff_rate * 100.0, 2),
        "actual_effective_pct": round(actual_effective_pct, 2),
        "actual_invoiced_fee": round(actual_invoiced_fee, 2),
        "covered_profit": round(covered_profit, 2),
        "coverage_pct": round(coverage_pct, 1),
        "uninvoiced_profit": round(uninvoiced_profit, 2),
        "tentative_meru_fee": round(tentative_fee, 2),
        "total_meru_fee": round(total_meru_fee, 2),
        "taxable_fno_comm": round(taxable_fno_comm, 2),
        "invoice_count": len(invoices),
        "has_tentative": tentative_fee > 0.01,
        "is_settled": is_settled,
        "settled_through": latest_billed_dt.isoformat() if latest_billed_dt is not None else "",
        "settlement_mode": settlement_mode,
        "fno_report_as_of": report_dt.isoformat() if report_dt is not None else "",
    }


def sync_meru_settlement_baseline(profile: dict[str, Any]) -> None:
    """Lock `meru_settled_through` & `meru_settled_profit_baseline` when report date is within latest invoice period."""
    from datetime import timedelta

    invoices = list(profile.get("meru_invoices") or [])
    latest_billed_dt = _parse_iso_date_safe(profile.get("meru_settled_through"))
    for inv in invoices:
        bt_str = str(inv.get("billed_through") or "").strip() or infer_billed_through_date(
            str(inv.get("period") or ""),
            str(inv.get("date") or ""),
        )
        bt_dt = _parse_iso_date_safe(bt_str)
        if bt_dt is not None and (latest_billed_dt is None or bt_dt > latest_billed_dt):
            latest_billed_dt = bt_dt
    report_dt = _parse_iso_date_safe(profile.get("fno_report_as_of"))
    if latest_billed_dt is not None:
        profile["meru_settled_through"] = latest_billed_dt.isoformat()
    if latest_billed_dt is not None and report_dt is not None and report_dt <= latest_billed_dt + timedelta(days=1):
        net_profit = float(profile.get("fno_pnl") or 0.0) + float(profile.get("commodity_pnl") or 0.0) - max(
            0.0, float(profile.get("fno_comm_charges") or 0.0)
        )
        profile["meru_settled_profit_baseline"] = round(net_profit, 2)


def compute_tax_summary(profile: dict[str, Any]) -> dict[str, Any]:
    """Compute full FY 2026-27 New Tax Regime liability, TDS/TCS credits, and quarterly advance tax."""
    # 1. Salary
    gross_sal = max(0.0, float(profile.get("gross_salary") or 0.0))
    std_ded = min(gross_sal, max(0.0, float(profile.get("standard_deduction") if profile.get("standard_deduction") is not None else STANDARD_DEDUCTION_NEW)))
    emp_nps = min(max(0.0, gross_sal - std_ded), max(0.0, float(profile.get("employer_nps") or 0.0)))
    taxable_salary = max(0.0, gross_sal - std_ded - emp_nps)

    # 2. F&O + Commodity with Meru deduction (Sec 72: brought-forward loss offsets ONLY business profit!)
    meru = compute_meru_deduction(profile)
    cur_fno_net = meru["taxable_fno_comm"]
    cf_fno_in = max(0.0, float(profile.get("cf_fno_loss") or 0.0))

    # 3. Intraday (speculative)
    intraday_raw = float(profile.get("intraday_pnl") or 0.0) - max(0.0, float(profile.get("cf_spec_loss") or 0.0))
    taxable_intraday = max(0.0, intraday_raw)
    cf_out_spec_loss = max(0.0, -intraday_raw)

    # Apply brought-forward F&O loss strictly against positive current-year business profits (never CG/div/interest!)
    taxable_fno_comm = max(0.0, cur_fno_net)
    cf_fno_rem = cf_fno_in
    if cf_fno_rem > 0.0 and taxable_fno_comm > 0.0:
        used_bf = min(cf_fno_rem, taxable_fno_comm)
        taxable_fno_comm -= used_bf
        cf_fno_rem -= used_bf
    if cf_fno_rem > 0.0 and taxable_intraday > 0.0:
        used_bf_spec = min(cf_fno_rem, taxable_intraday)
        taxable_intraday -= used_bf_spec
        cf_fno_rem -= used_bf_spec

    # 4. Other slab income (dividends + bank/FD/EPF interest + other)
    div_income = max(0.0, float(profile.get("dividend_income") or 0.0))
    bank_int = max(0.0, float(profile.get("bank_interest") or 0.0))
    epf_int = max(0.0, float(profile.get("epf_interest") or 0.0))
    other_inc = max(0.0, float(profile.get("other_income") or 0.0))
    other_cg_slab = float(profile.get("other_cg_slab") or 0.0)

    # 5. Capital Gains + Loss Set-Off Waterfall
    stcg_raw = (
        float(profile.get("stcg_equity") or 0.0)
        + float(profile.get("mf_stcg") or 0.0)
        - max(0.0, float(profile.get("cf_stcl") or 0.0))
    )
    ltcg_raw = (
        float(profile.get("ltcg_equity") or 0.0)
        + float(profile.get("mf_ltcg") or 0.0)
        - max(0.0, float(profile.get("cf_ltcl") or 0.0))
    )
    net_ltcg_other = float(profile.get("ltcg_112_other") or 0.0)

    # Set off negative ltcg_112_other against net_ltcg and vice versa (Sec 70(3))
    net_stcg = stcg_raw
    net_ltcg = ltcg_raw
    cf_out_stcl = 0.0
    cf_out_ltcl = 0.0
    taxable_other_cg_slab = max(0.0, other_cg_slab)

    # STCL offsets positive slab CG (Sec 50AA, 30%) first, then STCG (20%), then LTCG (12.5%)
    if net_stcg < 0.0:
        stcl = -net_stcg
        net_stcg = 0.0
        if taxable_other_cg_slab > 0.0:
            used = min(stcl, taxable_other_cg_slab)
            taxable_other_cg_slab -= used
            stcl -= used
        if net_ltcg_other > 0.0:
            used = min(stcl, net_ltcg_other)
            net_ltcg_other -= used
            stcl -= used
        if net_ltcg > 0.0:
            used = min(stcl, net_ltcg)
            net_ltcg -= used
            stcl -= used
        cf_out_stcl = stcl

    if net_ltcg_other < 0.0:
        ltcl_o = -net_ltcg_other
        net_ltcg_other = 0.0
        if net_ltcg > 0.0:
            used = min(ltcl_o, net_ltcg)
            net_ltcg -= used
            ltcl_o -= used
        cf_out_ltcl += ltcl_o

    if net_ltcg < 0.0:
        ltcl = -net_ltcg
        net_ltcg = 0.0
        if net_ltcg_other > 0.0:
            used = min(ltcl, net_ltcg_other)
            net_ltcg_other -= used
            ltcl -= used
        cf_out_ltcl += ltcl

    # Only CURRENT-YEAR non-speculative F&O business loss can do inter-head set-off u/s 71(2A) (never Salary)
    cf_out_fno_loss = cf_fno_rem
    if other_cg_slab < 0.0:
        # Allow slab-rate capital loss (e.g. debt/gold MF) to offset STCG/LTCG (Sec 70), carrying remainder forward
        rem_ocg_loss = -other_cg_slab
        u_st = min(rem_ocg_loss, max(0.0, net_stcg))
        net_stcg -= u_st
        rem_ocg_loss -= u_st
        u_lto = min(rem_ocg_loss, max(0.0, net_ltcg_other))
        net_ltcg_other -= u_lto
        rem_ocg_loss -= u_lto
        u_lt = min(rem_ocg_loss, max(0.0, net_ltcg))
        net_ltcg -= u_lt
        rem_ocg_loss -= u_lt
        cf_out_stcl += rem_ocg_loss
    taxable_bank_other = bank_int + epf_int + other_inc
    taxable_div = div_income

    if cur_fno_net < 0.0:
        bus_loss = -cur_fno_net
        # Prefer offsetting highest-taxed eligible slab heads before 20% STCG / 12.5% LTCG
        for bucket in ("taxable_other_cg_slab", "taxable_bank_other", "taxable_intraday", "taxable_div", "net_stcg", "net_ltcg_other", "net_ltcg"):
            if bus_loss <= 0.0:
                break
            if bucket == "taxable_other_cg_slab":
                u = min(bus_loss, taxable_other_cg_slab)
                taxable_other_cg_slab -= u
                bus_loss -= u
            elif bucket == "taxable_bank_other":
                u = min(bus_loss, taxable_bank_other)
                taxable_bank_other -= u
                bus_loss -= u
            elif bucket == "taxable_intraday":
                u = min(bus_loss, max(0.0, taxable_intraday))
                taxable_intraday -= u
                bus_loss -= u
            elif bucket == "taxable_div":
                u = min(bus_loss, taxable_div)
                taxable_div -= u
                bus_loss -= u
            elif bucket == "net_stcg":
                u = min(bus_loss, net_stcg)
                net_stcg -= u
                bus_loss -= u
            elif bucket == "net_ltcg_other":
                u = min(bus_loss, net_ltcg_other)
                net_ltcg_other -= u
                bus_loss -= u
            elif bucket == "net_ltcg":
                u = min(bus_loss, net_ltcg)
                net_ltcg -= u
                bus_loss -= u
        cf_out_fno_loss += bus_loss

    # 6. Total Taxable Income & Slab Tax
    non_div_slab_income = taxable_salary + taxable_fno_comm + taxable_intraday + taxable_other_cg_slab + taxable_bank_other
    total_slab_income = non_div_slab_income + taxable_div
    total_taxable_income = total_slab_income + net_stcg + net_ltcg + net_ltcg_other

    # Basic Tax (includes Sec 87A rebate/marginal relief and unexhausted ₹4L basic exemption shift for CG)
    basic_slab_non_div_tax, basic_div_tax = _compute_slab_tax_with_87a(total_slab_income, non_div_slab_income)
    slab_tax_total = basic_slab_non_div_tax + basic_div_tax

    basic_exemp_shifted_to_cg, eff_stcg, eff_ltcg_other, taxable_ltcg_above_125k = _apply_basic_exemption_shift(
        total_slab_income=total_slab_income,
        net_stcg=net_stcg,
        net_ltcg_other=net_ltcg_other,
        net_ltcg=net_ltcg,
    )
    basic_stcg_tax = eff_stcg * 0.20
    basic_ltcg_other_tax = eff_ltcg_other * 0.125
    basic_ltcg_tax = taxable_ltcg_above_125k * 0.125

    total_basic_tax = slab_tax_total + basic_stcg_tax + basic_ltcg_tax + basic_ltcg_other_tax

    # 7. Surcharge (capped at 15% for STCG, LTCG, Dividend; 25% only if non-capped > ₹2 Cr) + exact marginal relief + 4% Cess
    surcharge, uncapped_sr, capped_sr = _compute_surcharge_with_caps(
        total_income=total_taxable_income,
        basic_slab_non_div_tax=basic_slab_non_div_tax,
        basic_div_tax=basic_div_tax,
        basic_stcg_tax=basic_stcg_tax,
        basic_ltcg_tax=basic_ltcg_tax,
        non_div_slab_income=non_div_slab_income,
        taxable_div_income=taxable_div,
        taxable_stcg_income=net_stcg,
        taxable_ltcg_income=net_ltcg,
        taxable_ltcg_other_income=net_ltcg_other,
        basic_ltcg_other_tax=basic_ltcg_other_tax,
    )
    cess = (total_basic_tax + surcharge) * 0.04
    total_tax_liability = total_basic_tax + surcharge + cess

    # 8. Standalone Salary Tax (if company deducts 100% of salary tax — includes 87A marginal relief!)
    sal_basic = _compute_slab_tax(taxable_salary)
    if taxable_salary <= 1_200_000.0:
        sal_basic = max(0.0, sal_basic - min(sal_basic, 60_000.0))
    else:
        sal_excess_12l = taxable_salary - 1_200_000.0
        if sal_basic > sal_excess_12l:
            sal_basic = sal_excess_12l
    sal_sr, _, _ = _compute_surcharge_with_caps(taxable_salary, sal_basic, 0.0, 0.0, 0.0, non_div_slab_income=taxable_salary)
    sal_tax_standalone = (sal_basic + sal_sr) * 1.04

    assume_sal_full = bool(profile.get("assume_salary_tds_full", True))
    salary_tds = min(total_tax_liability, sal_tax_standalone) if assume_sal_full else max(0.0, float(profile.get("manual_salary_tds") or 0.0))

    # 9. Other TDS/TCS & Advance Tax Paid
    tds_lrs = max(0.0, float(profile.get("tds_lrs_tcs") or 0.0))
    tds_div = max(0.0, float(profile.get("tds_dividend") or 0.0))
    tds_int = max(0.0, float(profile.get("tds_interest") or 0.0))
    tds_other = max(0.0, float(profile.get("tds_other") or 0.0))
    total_tds_tcs = salary_tds + tds_lrs + tds_div + tds_int + tds_other
    challans = list(profile.get("advance_tax_challans") or [])
    if challans:
        advance_paid = sum(max(0.0, float(c.get("amount") or 0.0)) for c in challans)
    else:
        advance_paid = max(0.0, float(profile.get("advance_tax_paid") or 0.0))

    net_tax_payable = max(0.0, total_tax_liability - total_tds_tcs - advance_paid)
    refund_due = max(0.0, (total_tds_tcs + advance_paid) - total_tax_liability)

    # 10. Quarterly Advance Tax Schedule (Sec 208: exempt if net tax < ₹10,000)
    advance_tax_base = max(0.0, total_tax_liability - total_tds_tcs)
    # Exact ex-CG / ex-Dividend business+salary+interest tax base for true Sec 234C proviso calculation
    biz_basic_nd, _ = _compute_slab_tax_with_87a(non_div_slab_income, non_div_slab_income)
    biz_sr, _, _ = _compute_surcharge_with_caps(
        non_div_slab_income, biz_basic_nd, 0.0, 0.0, 0.0, non_div_slab_income=non_div_slab_income
    )
    biz_only_tax = (biz_basic_nd + biz_sr) * 1.04
    business_adv_base = max(0.0, biz_only_tax - total_tds_tcs)
    cg_div_adv_base = max(0.0, advance_tax_base - business_adv_base)

    sec208_exempt = advance_tax_base < 10_000.0
    fy_start_yr = int(str(profile.get("fy") or "2026-27").split("-")[0])
    q_cutoffs = {
        "Q1": f"{fy_start_yr}-06-15",
        "Q2": f"{fy_start_yr}-09-15",
        "Q3": f"{fy_start_yr}-12-15",
        "Q4": f"{fy_start_yr + 1}-03-15",
    }
    quarters = []
    sec_234c_est = 0.0
    sec_234c_business_est = 0.0
    for q_name, due, cum_pct in ADVANCE_TAX_QUARTERS:
        cum_req = 0.0 if sec208_exempt else advance_tax_base * cum_pct
        if challans:
            paid_by_due = sum(
                max(0.0, float(c.get("amount") or 0.0))
                for c in challans
                if (str(c.get("date") or "")[:10] != "" and str(c.get("date"))[:10] <= q_cutoffs[q_name])
                or (not str(c.get("date") or "").strip() and q_name == "Q4")
            )
        else:
            paid_by_due = advance_paid
        due_now = max(0.0, cum_req - advance_paid)
        # Sec 234C with Rule 119A floor-to-₹100 rounding (Q1 12%/15%, Q2 36%/45%, Q3 75%, Q4 100%)
        if not sec208_exempt:
            # Upper bound (full tax base incl. CG/dividends if earned early)
            if q_name == "Q1" and paid_by_due < advance_tax_base * 0.12:
                sec_234c_est += _floor_100(advance_tax_base * 0.15 - paid_by_due) * 0.03
            elif q_name == "Q2" and paid_by_due < advance_tax_base * 0.36:
                sec_234c_est += _floor_100(advance_tax_base * 0.45 - paid_by_due) * 0.03
            elif q_name == "Q3" and paid_by_due < advance_tax_base * 0.75:
                sec_234c_est += _floor_100(advance_tax_base * 0.75 - paid_by_due) * 0.03
            elif q_name == "Q4" and paid_by_due < advance_tax_base:
                sec_234c_est += _floor_100(advance_tax_base - paid_by_due) * 0.01
            # True ex-CG / ex-dividend business-only minimum (Sec 234C(1) first proviso)
            if q_name == "Q1" and paid_by_due < business_adv_base * 0.12:
                sec_234c_business_est += _floor_100(business_adv_base * 0.15 - paid_by_due) * 0.03
            elif q_name == "Q2" and paid_by_due < business_adv_base * 0.36:
                sec_234c_business_est += _floor_100(business_adv_base * 0.45 - paid_by_due) * 0.03
            elif q_name == "Q3" and paid_by_due < business_adv_base * 0.75:
                sec_234c_business_est += _floor_100(business_adv_base * 0.75 - paid_by_due) * 0.03
            elif q_name == "Q4" and paid_by_due < business_adv_base:
                sec_234c_business_est += _floor_100(business_adv_base - paid_by_due) * 0.01
        quarters.append(
            {
                "quarter": q_name,
                "due_date": due,
                "cumulative_pct": int(cum_pct * 100),
                "cumulative_required": round(cum_req, 0),
                "already_paid": round(advance_paid, 0),
                "paid_on_time": round(paid_by_due, 0),
                "net_due_now": round(due_now, 0),
            }
        )
    # Sec 234B monthly interest estimate (1%/mo if paid by 31 Mar < 90% of assessed tax; Rule 119A floor-100)
    paid_by_mar31 = (
        sum(
            max(0.0, float(c.get("amount") or 0.0))
            for c in challans
            if not str(c.get("date") or "").strip() or str(c.get("date"))[:10] <= f"{fy_start_yr + 1}-03-31"
        )
        if challans
        else advance_paid
    )
    sec_234b_threshold_90 = 0.0 if sec208_exempt else round(advance_tax_base * 0.90, 0)
    sec_234b_gap_to_90 = 0.0 if sec208_exempt else max(0.0, sec_234b_threshold_90 - paid_by_mar31)
    sec_234b_monthly_est = (
        _floor_100(max(0.0, advance_tax_base - paid_by_mar31)) * 0.01
        if (not sec208_exempt and paid_by_mar31 < advance_tax_base * 0.90)
        else 0.0
    )

    return {
        "taxable_salary": round(taxable_salary, 2),
        "meru": meru,
        "taxable_fno_comm": round(taxable_fno_comm, 2),
        "taxable_intraday": round(taxable_intraday, 2),
        "taxable_div": round(taxable_div, 2),
        "bank_interest": round(bank_int, 2),
        "epf_interest": round(epf_int, 2),
        "taxable_bank_other": round(taxable_bank_other, 2),
        "taxable_other_cg_slab": round(taxable_other_cg_slab, 2),
        "basic_exemp_shifted_to_cg": round(basic_exemp_shifted_to_cg, 2),
        "net_stcg": round(net_stcg, 2),
        "net_ltcg": round(net_ltcg, 2),
        "net_ltcg_other": round(net_ltcg_other, 2),
        "taxable_ltcg_above_125k": round(taxable_ltcg_above_125k, 2),
        "total_slab_income": round(total_slab_income, 2),
        "total_taxable_income": round(total_taxable_income, 2),
        "basic_slab_tax": round(slab_tax_total, 2),
        "basic_stcg_tax": round(basic_stcg_tax, 2),
        "basic_ltcg_tax": round(basic_ltcg_tax, 2),
        "basic_ltcg_other_tax": round(basic_ltcg_other_tax, 2),
        "total_basic_tax": round(total_basic_tax, 2),
        "surcharge": round(surcharge, 2),
        "uncapped_surcharge_pct": round(uncapped_sr * 100.0, 1),
        "cg_div_surcharge_pct": round(capped_sr * 100.0, 1),
        "cess": round(cess, 2),
        "total_tax_liability": round(total_tax_liability, 2),
        "salary_tax_standalone": round(sal_tax_standalone, 2),
        "salary_tds": round(salary_tds, 2),
        "non_salary_tds_tcs": round(tds_lrs + tds_div + tds_int + tds_other, 2),
        "total_tds_tcs": round(total_tds_tcs, 2),
        "advance_tax_paid": round(advance_paid, 2),
        "advance_tax_base": round(advance_tax_base, 2),
        "business_adv_base": round(business_adv_base, 2),
        "cg_div_adv_base": round(cg_div_adv_base, 2),
        "sec208_exempt": sec208_exempt,
        "sec_234c_est": round(sec_234c_est, 0),
        "sec_234c_business_est": round(sec_234c_business_est, 0),
        "sec_234b_threshold_90": round(sec_234b_threshold_90, 0),
        "sec_234b_gap_to_90": round(sec_234b_gap_to_90, 0),
        "sec_234b_monthly_est": round(sec_234b_monthly_est, 0),
        "net_tax_payable": round(net_tax_payable, 2),
        "refund_due": round(refund_due, 2),
        "quarters": quarters,
        "cf_out": {
            "stcl": round(cf_out_stcl, 2),
            "ltcl": round(cf_out_ltcl, 2),
            "fno_loss": round(cf_out_fno_loss, 2),
            "spec_loss": round(cf_out_spec_loss, 2),
        },
    }


def _fy_date_bounds(fy: str) -> tuple[str, str]:
    """Return ('YYYY-04-01', 'YYYY+1-03-31') for a 'YYYY-YY' financial year string."""
    start_year = int(str(fy).split("-")[0])
    return f"{start_year}-04-01", f"{start_year + 1}-03-31"


def compute_non_5paisa_realized_cg(
    owner: str,
    fy: str = "2026-27",
    db_path: Any = None,
) -> dict[str, Any]:
    """Compute Decimal FIFO realized STCG/LTCG from non-5paisa accounts (incl. Altiva SIF, excluding USD FX unmapped).

    - Excludes 5paisa accounts so 5paisa Tax P&L uploads are never double-counted.
    - Includes non-5paisa `MF`/`SIF`/`EQUITY`/`SGB` accounts (fixing dropped Altiva SIF STCG).
    - Skips USD-denominated foreign FoFs (e.g., PPFAS_GIFT) with a warning rather than mixing USD with INR.
    - Finance Act 2026 SGB rule: exemption strictly requires `is_original_subscriber` + >= 2920 days (8y maturity).
    - Includes buy-side stamp duty/fees in cost (excludes explicit `extra_data.stt`); ignores sell-side STT u/s 48.
    """
    import json as _json
    from collections import defaultdict, deque
    from datetime import date
    from decimal import Decimal, ROUND_HALF_UP
    from core.db import get_connection

    def _d(v: Any) -> Decimal:
        return Decimal(str(v if v is not None else 0))

    def _r2(v: Decimal) -> float:
        return float(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    fy_start, fy_end = _fy_date_bounds(fy)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT t.account_id, t.symbol, t.trade_date, t.side, t.quantity, t.amount, t.fees,
                   t.asset_type, t.region, t.extra_data
            FROM transactions t
            JOIN accounts a ON t.account_id = a.id
            WHERE LOWER(a.owner) = LOWER(?)
              AND LOWER(a.broker) NOT LIKE '%5paisa%'
              AND t.side IN ('BUY', 'SELL', 'BONUS', 'SPLIT')
              AND t.trade_date <= ?
            ORDER BY t.trade_date ASC, t.id ASC
            """,
            (owner.strip(), fy_end),
        ).fetchall()
        base_rows = conn.execute(
            """
            SELECT b.account_id, b.symbol, b.as_of_date, b.quantity, b.avg_price, b.invested_value,
                   b.asset_type, b.region, b.extra_data
            FROM holding_baselines b
            JOIN accounts a ON b.account_id = a.id
            WHERE LOWER(a.owner) = LOWER(?)
              AND LOWER(a.broker) NOT LIKE '%5paisa%'
              AND b.quantity > 0
            ORDER BY b.as_of_date ASC
            """,
            (owner.strip(),),
        ).fetchall()
        cap_rows = conn.execute("SELECT asset_key, tax_category, large_pct, mid_pct, small_pct, other_pct FROM cap_allocations").fetchall()
    cap_map = {str(cr["asset_key"]).upper(): dict(cr) for cr in cap_rows}

    lots: dict[tuple[int, str], deque[list[Any]]] = defaultdict(deque)
    tx_min_dt: dict[tuple[int, str], str] = {}
    baseline_dates: dict[tuple[int, str], str] = {}
    for r in rows:
        k = (int(r["account_id"]), str(r["symbol"]).upper())
        d = str(r["trade_date"])[:10]
        if k not in tx_min_dt or d < tx_min_dt[k]:
            tx_min_dt[k] = d
    for b in base_rows:
        k = (int(b["account_id"]), str(b["symbol"]).upper())
        b_dt = str(b["as_of_date"])[:10]
        if k not in tx_min_dt or tx_min_dt[k] > b_dt:
            bq = _d(b["quantity"])
            b_cost = _d(b["invested_value"]) if b["invested_value"] else bq * _d(b["avg_price"])
            if bq > Decimal("0.000001"):
                b_extra = _json.loads(b["extra_data"]) if b["extra_data"] else {}
                b_is_orig = bool(isinstance(b_extra, dict) and b_extra.get("is_original_subscriber"))
                lots[k].append([bq, b_cost / bq, date.fromisoformat(b_dt), str(b["region"] or "India"), str(b["asset_type"] or "EQUITY").upper(), b_is_orig])
                baseline_dates[k] = b_dt

    stcg = Decimal("0")
    ltcg = Decimal("0")
    ltcg_other = Decimal("0")
    cg_slab = Decimal("0")
    warnings: list[str] = []
    skipped_usd: set[str] = set()
    breakdown: dict[str, dict[str, Decimal]] = {}

    for r in rows:
        key = (int(r["account_id"]), str(r["symbol"]).upper())
        b_cut = baseline_dates.get(key)
        dt_str = str(r["trade_date"])[:10]
        if b_cut and dt_str <= b_cut:
            continue
        try:
            ex = _json.loads(r["extra_data"] or "{}") if isinstance(r["extra_data"], str) else (r["extra_data"] or {})
        except Exception:
            ex = {}
        # Never mix raw USD transactions into INR capital gains without trade-date FX
        if str(ex.get("cost_currency") or ex.get("currency") or "").strip().upper() == "USD":
            skipped_usd.add(key[1])
            continue

        qty = abs(_d(r["quantity"]))
        amt = abs(_d(r["amount"]))
        stt_excl = max(Decimal("0"), _d(ex.get("stt")))
        fees = max(Decimal("0"), _d(r["fees"]) - stt_excl)
        side = str(r["side"]).strip().upper()
        region = str(r["region"] or "India").strip()
        atype = str(r["asset_type"] or "EQUITY").upper()
        is_orig_sgb = bool(ex.get("is_original_subscriber"))
        if qty <= Decimal("0.000001"):
            continue

        if side == "BUY":
            lots[key].append([qty, (amt + fees) / qty, date.fromisoformat(dt_str), region, atype, is_orig_sgb])
            continue
        if side == "BONUS":
            lots[key].append([qty, Decimal("0"), date.fromisoformat(dt_str), region, atype, False])
            continue
        if side == "SPLIT":
            sr = _d(ex.get("split_ratio")) if ex.get("split_ratio") else Decimal("0")
            if sr > 0:
                for lot in lots[key]:
                    lot[0] = lot[0] * sr
                    lot[1] = lot[1] / sr
            else:
                lots[key].append([qty, Decimal("0"), date.fromisoformat(dt_str), region, atype, False])
            continue

        sell_dt = date.fromisoformat(dt_str)
        unit_proceeds = amt / qty
        rem = qty
        in_fy = fy_start <= dt_str <= fy_end
        is_foreign = region.lower() == "foreign"
        mf_cat = classify_mf_tax_category(key[1], cap_map.get(key[1])) if atype == "MF" else "equity_oriented"
        while rem > Decimal("0.000001") and lots[key]:
            lot = lots[key][0]
            take = min(rem, lot[0])
            gain = take * (unit_proceeds - lot[1])
            lot_dt = lot[2]
            lot_region = str(lot[3])
            lot_atype = str(lot[4])
            lot_orig_sgb = bool(lot[5])
            is_sgb = lot_atype == "SGB" or "SGB" in key[1]
            held_days = (sell_dt - lot_dt).days
            # Finance Act 2026: SGB exemption strictly for original RBI subscribers holding 8-year maturity (~2920d)
            sgb_exempt = is_sgb and lot_orig_sgb and held_days >= 2920
            if in_fy and not sgb_exempt:
                sym = key[1]
                entry = breakdown.setdefault(sym, {"stcg": Decimal("0"), "ltcg": Decimal("0"), "ltcg_112_other": Decimal("0"), "cg_slab": Decimal("0")})
                if atype == "MF" and mf_cat == "debt_slab":
                    cg_slab += gain
                    entry["cg_slab"] += gain
                else:
                    lt_days = 730 if (lot_region.lower() == "foreign" or (atype == "MF" and mf_cat == "foreign_or_other_112")) else 365
                    is_lt = held_days > lt_days
                    if is_lt:
                        if lot_region.lower() == "foreign" or (atype == "MF" and mf_cat == "foreign_or_other_112"):
                            ltcg_other += gain
                            entry["ltcg_112_other"] += gain
                        else:
                            ltcg += gain
                            entry["ltcg"] += gain
                    else:
                        if lot_region.lower() == "foreign" or (atype == "MF" and mf_cat == "foreign_or_other_112"):
                            cg_slab += gain
                            entry["cg_slab"] += gain
                        else:
                            stcg += gain
                            entry["stcg"] += gain
            lot[0] -= take
            rem -= take
            if lot[0] <= Decimal("0.000001"):
                lots[key].popleft()

    if skipped_usd:
        warnings.append(f"Skipped USD-denominated non-5paisa symbols (needs INR FX conversion): {', '.join(sorted(skipped_usd))}")

    return {
        "stcg": _r2(stcg),
        "ltcg": _r2(ltcg),
        "ltcg_112_other": _r2(ltcg_other),
        "other_cg_slab": _r2(cg_slab),
        "warnings": warnings,
        "symbols": {
            k: {
                "stcg": _r2(v["stcg"]),
                "ltcg": _r2(v["ltcg"]),
                "ltcg_112_other": _r2(v["ltcg_112_other"]),
                "cg_slab": _r2(v["cg_slab"]),
            }
            for k, v in breakdown.items()
            if abs(v["stcg"]) > Decimal("0.01") or abs(v["ltcg"]) > Decimal("0.01") or abs(v["ltcg_112_other"]) > Decimal("0.01") or abs(v["cg_slab"]) > Decimal("0.01")
        },
    }


_EXCLUDED_FOREIGN_HARVEST_SYMBOLS: frozenset[str] = frozenset({"MON100", "PPFAS_GIFT", "MAFANG", "HNGSNGBEES"})


def compute_tax_harvesting_plan(
    owner: str,
    live_prices: dict[str, float] | None = None,
    realized_ltcg: float = 0.0,
    ltcg_exemption_limit: float = 125_000.0,
    as_of_date: Any = None,
    db_path: Any = None,
) -> dict[str, Any]:
    """Identify open FIFO lots eligible for ₹1.25L Sec 112A LTCG harvesting or tax-loss harvesting.

    - Reconciles `holding_baselines` + pre-baseline transactions so real buy dates (e.g., 485d lots)
      are preserved instead of collapsing to the snapshot date.
    - Explicitly excludes foreign-index ETFs/FoFs (`MON100`, `PPFAS_GIFT`, `region='Foreign'`) from
      the domestic ₹1.25L Sec 112A pool (listed separately under `excluded_foreign_lots`).
    - Finance Act 2026 SGB rule: exemption only for original RBI subscribers holding 8-year maturity.
    - Excludes explicit `extra_data.stt` from buy-side cost basis u/s 48.
    """
    import json
    from collections import defaultdict, deque
    from datetime import date
    from decimal import Decimal, ROUND_HALF_UP
    from core.db import get_connection

    def _d(v: Any) -> Decimal:
        return Decimal(str(v if v is not None else 0))

    def _r2(v: Decimal) -> float:
        return float(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    today = as_of_date or date.today()
    price_map = {str(k).upper(): _d(v) for k, v in (live_prices or {}).items() if v is not None}

    with get_connection(db_path) as conn:
        base_rows = conn.execute(
            """
            SELECT b.account_id, b.symbol, b.asset_type, b.region, b.quantity, b.avg_price, b.invested_value, b.as_of_date, b.extra_data
            FROM holding_baselines b
            JOIN accounts a ON b.account_id = a.id
            WHERE LOWER(a.owner) = LOWER(?)
              AND UPPER(COALESCE(b.asset_type, 'EQUITY')) != 'MF'
              AND b.quantity > 0
            ORDER BY b.as_of_date ASC, b.id ASC
            """,
            (owner.strip(),),
        ).fetchall()
        rows = conn.execute(
            """
            SELECT t.account_id, t.symbol, t.asset_type, t.region, t.trade_date, t.side, t.quantity, t.amount, t.fees, t.extra_data
            FROM transactions t
            JOIN accounts a ON t.account_id = a.id
            WHERE LOWER(a.owner) = LOWER(?)
              AND t.side IN ('BUY', 'SELL', 'BONUS', 'SPLIT')
              AND UPPER(COALESCE(t.asset_type, 'EQUITY')) != 'MF'
            ORDER BY t.trade_date ASC, t.id ASC
            """,
            (owner.strip(),),
        ).fetchall()

    # Group baselines and transactions by (account_id, symbol, asset_type)
    base_by_key: dict[tuple[int, str, str], Any] = {}
    for br in base_rows:
        k = (int(br["account_id"]), str(br["symbol"]).upper(), str(br["asset_type"] or "EQUITY").upper())
        base_by_key[k] = br

    tx_by_key: dict[tuple[int, str, str], list[Any]] = defaultdict(list)
    for r in rows:
        k = (int(r["account_id"]), str(r["symbol"]).upper(), str(r["asset_type"] or "EQUITY").upper())
        tx_by_key[k].append(r)

    lots: dict[tuple[int, str, str], deque[list[Any]]] = defaultdict(deque)
    all_keys = set(base_by_key.keys()) | set(tx_by_key.keys())

    for key in all_keys:
        _, sym, _ = key
        br = base_by_key.get(key)
        k_txs = tx_by_key.get(key, [])

        # Replay ALL dated transactions first to preserve true buy dates & holding periods
        dq: deque[list[Any]] = deque()
        bdate_str = str(br["as_of_date"])[:10] if br is not None else None
        region_default = str(br["region"] or "India") if br is not None else "India"
        for r in k_txs:
            dt_str = str(r["trade_date"])[:10]
            side = str(r["side"]).upper()
            qty = abs(_d(r["quantity"]))
            amt = abs(_d(r["amount"]))
            raw_extra = r["extra_data"]
            extra = json.loads(raw_extra) if isinstance(raw_extra, str) and raw_extra else (raw_extra if isinstance(raw_extra, dict) else {})
            stt_excl = max(Decimal("0"), _d(extra.get("stt")))
            fees = max(Decimal("0"), _d(r["fees"]) - stt_excl)
            reg = str(r["region"] or region_default)
            is_orig_sgb = bool(extra.get("is_original_subscriber"))
            if qty <= 0:
                continue
            if side == "BUY":
                dq.append([qty, (amt + fees) / qty, date.fromisoformat(dt_str), False, reg, is_orig_sgb])
            elif side == "BONUS":
                dq.append([qty, Decimal("0"), date.fromisoformat(dt_str), False, reg, False])
            elif side == "SPLIT":
                ratio_val = extra.get("split_ratio")
                if ratio_val is not None:
                    ratio = _d(ratio_val)
                    if ratio > 0:
                        for lot in dq:
                            lot[0] = lot[0] * ratio
                            lot[1] = lot[1] / ratio
                        continue
                dq.append([qty, Decimal("0"), date.fromisoformat(dt_str), False, reg, False])
            else:
                rem = qty
                while rem > 0 and dq:
                    lot = dq[0]
                    take = min(rem, lot[0])
                    lot[0] -= take
                    rem -= take
                    if lot[0] <= Decimal("0.000001"):
                        dq.popleft()

        # Reconcile unknown pre-baseline opening shares if baseline exceeds replayed tx qty
        if br is not None and bdate_str:
            b_qty = _d(br["quantity"])
            b_inv = _d(br["invested_value"]) if br["invested_value"] else b_qty * _d(br["avg_price"])
            b_unit_cost = (b_inv / b_qty) if b_qty > 0 else Decimal("0")
            tx_qty = sum((lot[0] for lot in dq), Decimal("0"))
            missing_qty = b_qty - tx_qty
            if missing_qty > Decimal("0.01"):
                try:
                    b_extra = json.loads(br["extra_data"]) if isinstance(br["extra_data"], str) and br["extra_data"] else (br["extra_data"] if isinstance(br["extra_data"], dict) else {})
                except Exception:
                    b_extra = {}
                b_is_orig = bool(isinstance(b_extra, dict) and b_extra.get("is_original_subscriber"))
                dq.appendleft([missing_qty, b_unit_cost, date.fromisoformat(bdate_str), True, region_default, b_is_orig])

        lots[key] = dq

    ltcg_gain_lots: list[dict[str, Any]] = []
    loss_lots: list[dict[str, Any]] = []
    sgb_lots: list[dict[str, Any]] = []
    excluded_foreign_lots: list[dict[str, Any]] = []
    for (_, sym, atype), dq in lots.items():
        ltp = price_map.get(sym)
        if ltp is None or ltp <= 0:
            continue
        for qty, unit_cost, buy_dt, from_baseline, lot_reg, is_orig_sgb in dq:
            if qty <= Decimal("0.000001"):
                continue
            held_days = (today - buy_dt).days
            is_foreign = (
                lot_reg.lower() == "foreign"
                or sym in _EXCLUDED_FOREIGN_HARVEST_SYMBOLS
            )
            lt_days = 730 if is_foreign else 365
            is_lt = held_days > lt_days
            gain = qty * (ltp - unit_cost)
            is_sgb = atype == "SGB" or "SGB" in sym
            sgb_exempt = is_sgb and is_orig_sgb and held_days >= 2920
            row_info: dict[str, Any] = {
                "symbol": sym,
                "asset_type": atype,
                "region": "Foreign" if is_foreign else "India",
                "buy_date": buy_dt.isoformat(),
                "held_days": held_days,
                "term": "LTCG" if is_lt else "STCG",
                "qty": float(qty.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
                "buy_price": _r2(unit_cost),
                "live_price": _r2(ltp),
                "unrealized_pnl": _r2(gain),
                "est_tax_impact": (
                    0.0 if sgb_exempt
                    else _r2(abs(gain) * (Decimal("0.125") if is_lt else (Decimal("0.30") if is_foreign else Decimal("0.20"))))
                ),
                "source": "baseline" if from_baseline else "transaction",
            }
            if is_foreign:
                row_info["note"] = "Excluded from domestic ₹1.25L Sec 112A pool (foreign ETF/equity: 24m LTCG @ 12.5%, STCG slab)."
                excluded_foreign_lots.append(row_info)
            elif is_sgb:
                row_info["note"] = (
                    "SGB: exempt on RBI 8-year maturity (original subscriber)."
                    if sgb_exempt
                    else "SGB: taxable unless original RBI subscriber held to full 8-year maturity (Finance Act 2026)."
                )
                sgb_lots.append(row_info)
            elif is_lt and gain > 0:
                ltcg_gain_lots.append(row_info)
            elif gain < 0:
                loss_lots.append(row_info)

    ltcg_gain_lots.sort(key=lambda x: x["unrealized_pnl"], reverse=True)
    loss_lots.sort(key=lambda x: x["unrealized_pnl"])

    remaining_exemption = max(Decimal("0"), _d(ltcg_exemption_limit) - max(Decimal("0"), _d(realized_ltcg)))
    harvested_gain = Decimal("0")
    recommended_ltcg_harvest: list[dict[str, Any]] = []
    for lot in ltcg_gain_lots:
        if harvested_gain >= remaining_exemption:
            break
        recommended_ltcg_harvest.append(lot)
        harvested_gain += max(Decimal("0"), _d(lot["unrealized_pnl"]))

    total_unrealized_stcl = sum((_d(l["unrealized_pnl"]) for l in loss_lots if l["term"] == "STCG"), Decimal("0"))
    total_unrealized_ltcl = sum((_d(l["unrealized_pnl"]) for l in loss_lots if l["term"] == "LTCG"), Decimal("0"))
    return {
        "owner": owner,
        "ltcg_exemption_limit": _r2(_d(ltcg_exemption_limit)),
        "realized_ltcg": _r2(_d(realized_ltcg)),
        "remaining_ltcg_exemption": _r2(remaining_exemption),
        "ltcg_candidates": ltcg_gain_lots,
        "recommended_ltcg_harvest": recommended_ltcg_harvest,
        "total_harvestable_ltcg": _r2(sum((_d(l["unrealized_pnl"]) for l in ltcg_gain_lots), Decimal("0"))),
        "loss_candidates": loss_lots,
        "total_unrealized_stcl": _r2(total_unrealized_stcl),
        "total_unrealized_ltcl": _r2(total_unrealized_ltcl),
        "sgb_lots": sgb_lots,
        "excluded_foreign_lots": excluded_foreign_lots,
    }


def build_tax_pack_export(
    owner: str,
    fy: str,
    profile: dict[str, Any],
    summary: dict[str, Any],
    non_5p_cg: dict[str, Any] | None = None,
    harvest_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured Tax Pack (Schedule 112A summary, New Regime calc, Meru & Advance Tax) for CA/ITR."""
    meru = summary.get("meru", {})
    non_5p_ltcg = float((non_5p_cg or {}).get("ltcg") or 0.0)
    # Subtract non-5paisa LTCG when it is already pooled into profile["ltcg_equity"] (avoid double-counting)
    eq_5p_ltcg = round(float(profile.get("ltcg_equity") or 0.0) - non_5p_ltcg, 2)
    schedule_112a = [
        {
            "section": "112A",
            "source": "5paisa / Uploaded Profile",
            "description": "Listed Equity LTCG (ex non-5paisa)",
            "gross_gain": eq_5p_ltcg,
        }
    ]
    if abs(float(profile.get("mf_ltcg") or 0.0)) > 0.01:
        schedule_112a.append(
            {
                "section": "112A",
                "source": "Mutual Funds",
                "description": "Equity-Oriented MF LTCG",
                "gross_gain": round(float(profile.get("mf_ltcg") or 0.0), 2),
            }
        )
    for sym, vals in (non_5p_cg or {}).get("symbols", {}).items():
        if abs(float(vals.get("ltcg") or 0.0)) > 0.01:
            schedule_112a.append(
                {
                    "section": "112A",
                    "source": "Non-5paisa FIFO",
                    "description": sym,
                    "gross_gain": round(float(vals["ltcg"]), 2),
                }
            )
    if abs(float(profile.get("cf_ltcl") or 0.0)) > 0.01:
        schedule_112a.append(
            {
                "section": "112A",
                "source": "Set-Off",
                "description": "Brought-Forward LTCL",
                "gross_gain": -round(abs(float(profile.get("cf_ltcl") or 0.0)), 2),
            }
        )
    schedule_112a.append(
        {
            "section": "112A",
            "source": "Reconciliation",
            "description": "Sec 112A Exemption (up to ₹1.25L)",
            "gross_gain": -round(min(max(0.0, float(summary.get("net_ltcg") or 0.0)), LTCG_112A_EXEMPTION), 2),
        }
    )
    schedule_112a.append(
        {
            "section": "112A",
            "source": "Reconciliation",
            "description": "Taxable LTCG u/s 112A (@ 12.5%)",
            "gross_gain": round(float(summary.get("taxable_ltcg_above_125k") or 0.0), 2),
        }
    )
    return {
        "owner": owner,
        "financial_year": fy,
        "regime": "New Tax Regime (115BAC)",
        "disclaimer": "Estimate only for review/CA preparation — verify against AIS, Form 26AS, and broker Tax P&L.",
        "summary": {
            k: summary.get(k)
            for k in (
                "total_slab_income",
                "total_taxable_income",
                "net_stcg",
                "net_ltcg",
                "total_basic_tax",
                "surcharge",
                "cess",
                "total_tax_liability",
                "total_tds_tcs",
                "advance_tax_paid",
                "net_tax_payable",
                "refund_due",
            )
        },
        "meru_deduction": meru,
        "schedule_112a": schedule_112a,
        "advance_tax_quarters": summary.get("quarters", []),
        "harvesting_summary": {
            "remaining_ltcg_exemption": (harvest_plan or {}).get("remaining_ltcg_exemption"),
            "total_harvestable_ltcg": (harvest_plan or {}).get("total_harvestable_ltcg"),
            "total_unrealized_stcl": (harvest_plan or {}).get("total_unrealized_stcl"),
            "total_unrealized_ltcl": (harvest_plan or {}).get("total_unrealized_ltcl"),
        }
        if harvest_plan is not None
        else {},
    }
