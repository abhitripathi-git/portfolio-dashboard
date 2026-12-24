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
        "other_cg_slab": 0.0,
        # 3. F&O & Commodity (Meru Capital managed)
        "fno_pnl": 0.0,
        "commodity_pnl": 0.0,
        "fno_comm_charges": 0.0,
        "intraday_pnl": 0.0,
        "meru_enabled": True,
        "meru_fee_pct": 30.0,
        "meru_include_gst": False,
        # List of {"date": str, "period": str, "profit_covered": float, "fee_amount": float, "notes": str}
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


def _surcharge_rate_new_regime(total_income: float) -> float:
    """Return applicable New Regime surcharge rate (max 25%)."""
    if total_income > 20_000_000.0:
        return 0.25
    if total_income > 10_000_000.0:
        return 0.15
    if total_income > 5_000_000.0:
        return 0.10
    return 0.0


def _compute_surcharge_with_caps(
    total_income: float,
    basic_slab_non_div_tax: float,
    basic_div_tax: float,
    basic_stcg_tax: float,
    basic_ltcg_tax: float,
) -> tuple[float, float, float]:
    """Compute surcharge with 15% cap on STCG (111A), LTCG (112A), and Dividend.

    Returns (total_surcharge, uncapped_rate, capped_rate).
    """
    uncapped_rate = _surcharge_rate_new_regime(total_income)
    if uncapped_rate == 0.0:
        return 0.0, 0.0, 0.0

    capped_rate = min(uncapped_rate, 0.15)
    raw_surcharge = (
        basic_slab_non_div_tax * uncapped_rate
        + (basic_div_tax + basic_stcg_tax + basic_ltcg_tax) * capped_rate
    )

    # Marginal relief check at 50L, 1Cr, 2Cr thresholds using actual tax at threshold
    total_basic = basic_slab_non_div_tax + basic_div_tax + basic_stcg_tax + basic_ltcg_tax
    special_tax = basic_div_tax + basic_stcg_tax + basic_ltcg_tax
    for thresh, prev_rate in ((20_000_000.0, 0.15), (10_000_000.0, 0.10), (5_000_000.0, 0.0)):
        if total_income > thresh:
            excess_income = total_income - thresh
            # Reduce normal slab income first, then special-rate bucket, to approximate tax at threshold
            rem_special = max(0.0, special_tax)
            tax_at_thresh_basic = max(0.0, total_basic - excess_income * 0.30)
            if total_basic > special_tax:
                slab_part = total_basic - special_tax
                # Exact cap: basic tax at threshold cannot exceed slab_part - reduction + special_tax
                tax_at_thresh_basic = max(rem_special, min(total_basic, slab_part + rem_special))
            if total_income > 0:
                ratio_basic = total_basic * (thresh / total_income)
                tax_at_thresh_basic = min(tax_at_thresh_basic, ratio_basic) if prev_rate == 0.0 else ratio_basic
            tax_at_thresh = tax_at_thresh_basic * (1.0 + prev_rate)
            max_total_tax = tax_at_thresh + excess_income
            if total_basic + raw_surcharge > max_total_tax:
                raw_surcharge = max(0.0, max_total_tax - total_basic)
            break

    return raw_surcharge, uncapped_rate, capped_rate


def compute_meru_deduction(profile: dict[str, Any]) -> dict[str, Any]:
    """Compute Meru Capital 30% fee without double-counting actual uploaded invoices.

    - Net trading profit = (fno_pnl + commodity_pnl) - fno_comm_charges.
    - Actual invoices cover a portion of profit (`profit_covered`, or inferred from fee_amount / effective_rate).
    - Tentative 30% fee is estimated ONLY on the remaining uninvoiced positive profit.
    """
    fno = float(profile.get("fno_pnl") or 0.0)
    comm = float(profile.get("commodity_pnl") or 0.0)
    charges = max(0.0, float(profile.get("fno_comm_charges") or 0.0))
    net_trading_profit = fno + comm - charges

    enabled = bool(profile.get("meru_enabled", True))
    base_pct = max(0.0, float(profile.get("meru_fee_pct") or 30.0)) / 100.0
    gst_mult = 1.18 if bool(profile.get("meru_include_gst", False)) else 1.0
    eff_rate = base_pct * gst_mult

    invoices = list(profile.get("meru_invoices") or [])
    actual_invoiced_fee = 0.0
    covered_profit = 0.0
    for inv in invoices:
        fee = max(0.0, float(inv.get("fee_amount") or 0.0))
        actual_invoiced_fee += fee
        pc = float(inv.get("profit_covered") or 0.0)
        if pc > 0:
            covered_profit += pc
        elif eff_rate > 0 and fee > 0:
            covered_profit += fee / eff_rate

    if not enabled or net_trading_profit <= 0.0:
        tentative_fee = 0.0
        uninvoiced_profit = 0.0
    else:
        uninvoiced_profit = max(0.0, net_trading_profit - covered_profit)
        tentative_fee = uninvoiced_profit * eff_rate

    total_meru_fee = actual_invoiced_fee + tentative_fee
    taxable_fno_comm = net_trading_profit - total_meru_fee
    return {
        "gross_fno_comm": round(fno + comm, 2),
        "fno_comm_charges": round(charges, 2),
        "net_trading_profit_pre_meru": round(net_trading_profit, 2),
        "effective_meru_rate_pct": round(eff_rate * 100.0, 2),
        "actual_invoiced_fee": round(actual_invoiced_fee, 2),
        "covered_profit": round(covered_profit, 2),
        "uninvoiced_profit": round(uninvoiced_profit, 2),
        "tentative_meru_fee": round(tentative_fee, 2),
        "total_meru_fee": round(total_meru_fee, 2),
        "taxable_fno_comm": round(taxable_fno_comm, 2),
        "invoice_count": len(invoices),
        "has_tentative": tentative_fee > 0.01,
    }


def compute_tax_summary(profile: dict[str, Any]) -> dict[str, Any]:
    """Compute full FY 2026-27 New Tax Regime liability, TDS/TCS credits, and quarterly advance tax."""
    # 1. Salary
    gross_sal = max(0.0, float(profile.get("gross_salary") or 0.0))
    std_ded = min(gross_sal, max(0.0, float(profile.get("standard_deduction") if profile.get("standard_deduction") is not None else STANDARD_DEDUCTION_NEW)))
    emp_nps = min(max(0.0, gross_sal - std_ded), max(0.0, float(profile.get("employer_nps") or 0.0)))
    taxable_salary = max(0.0, gross_sal - std_ded - emp_nps)

    # 2. F&O + Commodity with Meru deduction
    meru = compute_meru_deduction(profile)
    fno_comm_net = meru["taxable_fno_comm"] - max(0.0, float(profile.get("cf_fno_loss") or 0.0))

    # 3. Intraday (speculative)
    intraday_raw = float(profile.get("intraday_pnl") or 0.0) - max(0.0, float(profile.get("cf_spec_loss") or 0.0))
    taxable_intraday = max(0.0, intraday_raw)
    cf_out_spec_loss = max(0.0, -intraday_raw)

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

    # STCL offsets STCG first, then LTCG
    net_stcg = stcg_raw
    net_ltcg = ltcg_raw
    cf_out_stcl = 0.0
    cf_out_ltcl = 0.0

    if net_stcg < 0.0:
        stcl = -net_stcg
        net_stcg = 0.0
        if net_ltcg > 0.0:
            used = min(stcl, net_ltcg)
            net_ltcg -= used
            stcl -= used
        cf_out_stcl = stcl

    if net_ltcg < 0.0:
        cf_out_ltcl = -net_ltcg
        net_ltcg = 0.0

    # Non-speculative F&O business loss can offset STCG, LTCG, and Other Income (never Salary)
    cf_out_fno_loss = 0.0
    taxable_fno_comm = max(0.0, fno_comm_net)
    taxable_other_cg_slab = max(0.0, other_cg_slab)
    if other_cg_slab < 0.0:
        # Allow slab-rate capital loss (e.g. debt/gold MF) to offset STCG/LTCG (Sec 70)
        rem_ocg_loss = -other_cg_slab
        u_st = min(rem_ocg_loss, max(0.0, net_stcg))
        net_stcg -= u_st
        rem_ocg_loss -= u_st
        u_lt = min(rem_ocg_loss, max(0.0, net_ltcg))
        net_ltcg -= u_lt
    taxable_bank_other = bank_int + epf_int + other_inc
    taxable_div = div_income

    if fno_comm_net < 0.0:
        bus_loss = -fno_comm_net
        # Prefer offsetting highest-taxed eligible slab heads (intraday, bank/other, dividend) before 20% STCG / 12.5% LTCG
        for bucket in ("taxable_other_cg_slab", "taxable_bank_other", "taxable_intraday", "taxable_div", "net_stcg", "net_ltcg"):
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
            elif bucket == "net_ltcg":
                u = min(bus_loss, net_ltcg)
                net_ltcg -= u
                bus_loss -= u
        cf_out_fno_loss = bus_loss

    # 6. Total Taxable Income & Slab Tax
    non_div_slab_income = taxable_salary + taxable_fno_comm + taxable_intraday + taxable_other_cg_slab + taxable_bank_other
    total_slab_income = non_div_slab_income + taxable_div
    total_taxable_income = total_slab_income + net_stcg + net_ltcg

    # Basic Tax
    slab_tax_total = _compute_slab_tax(total_slab_income)
    # Split dividend portion of slab tax (incremental tax attributable to dividend) for 15% surcharge cap
    slab_tax_ex_div = _compute_slab_tax(non_div_slab_income)
    basic_div_tax = max(0.0, slab_tax_total - slab_tax_ex_div)
    basic_slab_non_div_tax = slab_tax_ex_div

    basic_stcg_tax = net_stcg * 0.20
    taxable_ltcg_above_125k = max(0.0, net_ltcg - LTCG_112A_EXEMPTION)
    basic_ltcg_tax = taxable_ltcg_above_125k * 0.125

    total_basic_tax = slab_tax_total + basic_stcg_tax + basic_ltcg_tax

    # Sec 87A rebate under New Regime (Finance Act 2025: up to ₹12L normal slab income, excluding special-rate 111A/112A CG)
    if total_slab_income <= 1_200_000.0:
        rebate = min(slab_tax_total, 60_000.0)
        slab_tax_total -= rebate
        basic_slab_non_div_tax = max(0.0, basic_slab_non_div_tax - rebate)
        total_basic_tax = slab_tax_total + basic_stcg_tax + basic_ltcg_tax
    elif total_slab_income > 1_200_000.0:
        # Sec 87A marginal relief: tax on normal slab income cannot exceed income over ₹12L
        excess_over_12l = total_slab_income - 1_200_000.0
        if slab_tax_total > excess_over_12l:
            relief = slab_tax_total - excess_over_12l
            slab_tax_total -= relief
            basic_slab_non_div_tax = max(0.0, basic_slab_non_div_tax - relief)
            total_basic_tax = slab_tax_total + basic_stcg_tax + basic_ltcg_tax

    # 7. Surcharge (capped at 15% for STCG, LTCG, Dividend) + 4% Cess
    surcharge, uncapped_sr, capped_sr = _compute_surcharge_with_caps(
        total_income=total_taxable_income,
        basic_slab_non_div_tax=basic_slab_non_div_tax,
        basic_div_tax=basic_div_tax,
        basic_stcg_tax=basic_stcg_tax,
        basic_ltcg_tax=basic_ltcg_tax,
    )
    cess = (total_basic_tax + surcharge) * 0.04
    total_tax_liability = total_basic_tax + surcharge + cess

    # 8. Standalone Salary Tax (if company deducts 100% of salary tax)
    sal_basic = _compute_slab_tax(taxable_salary)
    if taxable_salary <= 1_200_000.0:
        sal_basic = max(0.0, sal_basic - min(sal_basic, 60_000.0))
    sal_sr, _, _ = _compute_surcharge_with_caps(taxable_salary, sal_basic, 0.0, 0.0, 0.0)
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

    # 10. Quarterly Advance Tax Schedule (on tax net of TDS/TCS)
    advance_tax_base = max(0.0, total_tax_liability - total_tds_tcs)
    quarters = []
    for q_name, due, cum_pct in ADVANCE_TAX_QUARTERS:
        cum_req = advance_tax_base * cum_pct
        due_now = max(0.0, cum_req - advance_paid)
        quarters.append(
            {
                "quarter": q_name,
                "due_date": due,
                "cumulative_pct": int(cum_pct * 100),
                "cumulative_required": round(cum_req, 0),
                "already_paid": round(advance_paid, 0),
                "net_due_now": round(due_now, 0),
            }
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
        "net_stcg": round(net_stcg, 2),
        "net_ltcg": round(net_ltcg, 2),
        "taxable_ltcg_above_125k": round(taxable_ltcg_above_125k, 2),
        "total_slab_income": round(total_slab_income, 2),
        "total_taxable_income": round(total_taxable_income, 2),
        "basic_slab_tax": round(slab_tax_total, 2),
        "basic_stcg_tax": round(basic_stcg_tax, 2),
        "basic_ltcg_tax": round(basic_ltcg_tax, 2),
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
    """Compute FIFO realized STCG/LTCG from non-5paisa accounts (e.g., Altiva SIF) in `transactions`.

    Excludes 5paisa accounts so 5paisa Tax P&L uploads are never double-counted.
    Includes buy-side stamp duty/fees in cost; ignores sell-side STT u/s 48.
    """
    from collections import defaultdict, deque
    from datetime import date
    from core.db import get_connection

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
              AND UPPER(COALESCE(t.asset_type, 'EQUITY')) != 'MF'
              AND t.side IN ('BUY', 'SELL', 'BONUS', 'SPLIT')
              AND t.trade_date <= ?
            ORDER BY t.trade_date ASC, t.id ASC
            """,
            (owner.strip(), fy_end),
        ).fetchall()
        base_rows = conn.execute(
            """
            SELECT b.account_id, b.symbol, b.as_of_date, b.quantity, b.avg_price, b.invested_value,
                   b.asset_type, b.region
            FROM holding_baselines b
            JOIN accounts a ON b.account_id = a.id
            WHERE LOWER(a.owner) = LOWER(?)
              AND LOWER(a.broker) NOT LIKE '%5paisa%'
              AND UPPER(COALESCE(b.asset_type, 'EQUITY')) != 'MF'
              AND b.quantity > 0
            ORDER BY b.as_of_date ASC
            """,
            (owner.strip(),),
        ).fetchall()

    lots: dict[tuple[int, str], deque[list[Any]]] = defaultdict(deque)
    tx_min_dt: dict[tuple[int, str], str] = {}
    for r in rows:
        k = (int(r["account_id"]), str(r["symbol"]))
        d = str(r["trade_date"])[:10]
        if k not in tx_min_dt or d < tx_min_dt[k]:
            tx_min_dt[k] = d
    for b in base_rows:
        k = (int(b["account_id"]), str(b["symbol"]))
        b_dt = str(b["as_of_date"])[:10]
        if k not in tx_min_dt or tx_min_dt[k] >= b_dt:
            bq = float(b["quantity"] or 0.0)
            b_cost = float(b["invested_value"] or (bq * float(b["avg_price"] or 0.0)))
            if bq > 1e-9:
                lots[k].append([bq, b_cost / bq, date.fromisoformat(b_dt), str(b["region"] or "India")])

    stcg = 0.0
    ltcg = 0.0
    breakdown: dict[str, dict[str, float]] = {}

    for r in rows:
        key = (int(r["account_id"]), str(r["symbol"]))
        qty = abs(float(r["quantity"] or 0.0))
        amt = abs(float(r["amount"] or 0.0))
        fees = max(0.0, float(r["fees"] or 0.0))
        dt_str = str(r["trade_date"])[:10]
        side = str(r["side"]).strip().upper()
        region = str(r["region"] or "India").strip()
        if qty <= 1e-9:
            continue

        if side == "BUY":
            unit_cost = (amt + fees) / qty
            lots[key].append([qty, unit_cost, date.fromisoformat(dt_str), region])
            continue
        if side == "BONUS":
            lots[key].append([qty, 0.0, date.fromisoformat(dt_str), region])
            continue
        if side == "SPLIT":
            # Adjust existing lots proportionally when explicit split_ratio is provided
            import json as _json
            try:
                ex = _json.loads(r["extra_data"] or "{}") if isinstance(r["extra_data"], str) else (r["extra_data"] or {})
            except Exception:
                ex = {}
            sr = float(ex.get("split_ratio") or 0.0) if ex.get("split_ratio") else 0.0
            if sr > 0:
                for lot in lots[key]:
                    lot[0] *= sr
                    lot[1] /= sr
            else:
                lots[key].append([qty, 0.0, date.fromisoformat(dt_str), region])
            continue

        # SELL: FIFO consume available lots; skip SGB RBI maturity; use 24m for foreign/unlisted
        sell_dt = date.fromisoformat(dt_str)
        unit_proceeds = amt / qty
        rem = qty
        in_fy = fy_start <= dt_str <= fy_end
        is_sgb = "SGB" in key[1].upper()
        while rem > 1e-9 and lots[key]:
            lot = lots[key][0]
            take = min(rem, lot[0])
            gain = take * (unit_proceeds - lot[1])
            lot_region = str(lot[3] if len(lot) > 3 else region)
            if in_fy and not (is_sgb and (sell_dt - lot[2]).days >= 1825):
                # Use 24 months (730d) for foreign equities vs 12 months (365d) for listed Indian equity
                lt_days = 730 if lot_region.lower() == "foreign" else 365
                is_lt = (sell_dt - lot[2]).days > lt_days
                sym = key[1]
                entry = breakdown.setdefault(sym, {"stcg": 0.0, "ltcg": 0.0})
                if is_lt:
                    ltcg += gain
                    entry["ltcg"] += gain
                else:
                    stcg += gain
                    entry["stcg"] += gain
            lot[0] -= take
            rem -= take
            if lot[0] <= 1e-9:
                lots[key].popleft()

    return {
        "stcg": round(stcg, 2),
        "ltcg": round(ltcg, 2),
        "symbols": {
            k: {"stcg": round(v["stcg"], 2), "ltcg": round(v["ltcg"], 2)}
            for k, v in breakdown.items()
            if abs(v["stcg"]) > 0.01 or abs(v["ltcg"]) > 0.01
        },
    }


def compute_tax_harvesting_plan(
    owner: str,
    live_prices: dict[str, float] | None = None,
    realized_ltcg: float = 0.0,
    ltcg_exemption_limit: float = 125_000.0,
    as_of_date: Any = None,
    db_path: Any = None,
) -> dict[str, Any]:
    """Identify open FIFO lots eligible for ₹1.25L Sec 112A LTCG harvesting or tax-loss harvesting.

    - Seeds pre-tradebook `holding_baselines` per `(account_id, symbol)` so legacy lots (e.g., `MON100`)
      appear cleanly with their baseline `as_of_date` and only replays later transactions.
    - Handles `BONUS` (adds zero-cost shares) and `SPLIT` (`extra_data.split_ratio` multiplier or delta shares).
    - Uses `Decimal` for monetary rounding precision.
    - Recognizes `asset_type = 'SGB'` and flags SGB redemption tax-exemption notes.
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
            SELECT b.account_id, b.symbol, b.asset_type, b.quantity, b.avg_price, b.invested_value, b.as_of_date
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
            SELECT t.account_id, t.symbol, t.asset_type, t.trade_date, t.side, t.quantity, t.amount, t.fees, t.extra_data
            FROM transactions t
            JOIN accounts a ON t.account_id = a.id
            WHERE LOWER(a.owner) = LOWER(?)
              AND t.side IN ('BUY', 'SELL', 'BONUS', 'SPLIT')
              AND UPPER(COALESCE(t.asset_type, 'EQUITY')) != 'MF'
            ORDER BY t.trade_date ASC, t.id ASC
            """,
            (owner.strip(),),
        ).fetchall()

    lots: dict[tuple[int, str, str], deque[list[Any]]] = defaultdict(deque)
    baseline_dates: dict[tuple[int, str], str] = {}
    for br in base_rows:
        aid = int(br["account_id"])
        sym = str(br["symbol"]).upper()
        atype = str(br["asset_type"] or "EQUITY").upper()
        qty = _d(br["quantity"])
        if qty <= 0:
            continue
        inv = _d(br["invested_value"]) if br["invested_value"] else qty * _d(br["avg_price"])
        unit_cost = (inv / qty) if qty > 0 else Decimal("0")
        bdate_str = str(br["as_of_date"])[:10]
        lots[(aid, sym, atype)].append([qty, unit_cost, date.fromisoformat(bdate_str), True])
        prev_bd = baseline_dates.get((aid, sym))
        if prev_bd is None or bdate_str > prev_bd:
            baseline_dates[(aid, sym)] = bdate_str

    for r in rows:
        aid = int(r["account_id"])
        sym = str(r["symbol"]).upper()
        atype = str(r["asset_type"] or "EQUITY").upper()
        dt_str = str(r["trade_date"])[:10]
        bdate = baseline_dates.get((aid, sym))
        if bdate and dt_str <= bdate:
            continue
        key = (aid, sym, atype)
        side = str(r["side"]).upper()
        qty = abs(_d(r["quantity"]))
        amt = abs(_d(r["amount"]))
        fees = max(Decimal("0"), _d(r["fees"]))
        if qty <= 0:
            continue
        if side == "BUY":
            lots[key].append([qty, (amt + fees) / qty, date.fromisoformat(dt_str), False])
        elif side == "BONUS":
            lots[key].append([qty, Decimal("0"), date.fromisoformat(dt_str), False])
        elif side == "SPLIT":
            raw_extra = r["extra_data"]
            extra = json.loads(raw_extra) if isinstance(raw_extra, str) and raw_extra else (raw_extra if isinstance(raw_extra, dict) else {})
            ratio_val = extra.get("split_ratio")
            if ratio_val is not None:
                ratio = _d(ratio_val)
                if ratio > 0:
                    for lot in lots[key]:
                        lot[0] = lot[0] * ratio
                        lot[1] = lot[1] / ratio
                    continue
            lots[key].append([qty, Decimal("0"), date.fromisoformat(dt_str), False])
        else:
            rem = qty
            while rem > 0 and lots[key]:
                lot = lots[key][0]
                take = min(rem, lot[0])
                lot[0] -= take
                rem -= take
                if lot[0] <= Decimal("0.000001"):
                    lots[key].popleft()

    ltcg_gain_lots: list[dict[str, Any]] = []
    loss_lots: list[dict[str, Any]] = []
    sgb_lots: list[dict[str, Any]] = []
    for (_, sym, atype), dq in lots.items():
        ltp = price_map.get(sym)
        if ltp is None or ltp <= 0:
            continue
        for qty, unit_cost, buy_dt, from_baseline in dq:
            if qty <= Decimal("0.000001"):
                continue
            held_days = (today - buy_dt).days
            is_lt = held_days > 365
            gain = qty * (ltp - unit_cost)
            row_info: dict[str, Any] = {
                "symbol": sym,
                "asset_type": atype,
                "buy_date": buy_dt.isoformat(),
                "held_days": held_days,
                "term": "LTCG" if is_lt else "STCG",
                "qty": float(qty.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
                "buy_price": _r2(unit_cost),
                "live_price": _r2(ltp),
                "unrealized_pnl": _r2(gain),
                "est_tax_impact": 0.0 if atype == "SGB" else _r2(abs(gain) * (Decimal("0.125") if is_lt else Decimal("0.20"))),
                "source": "baseline" if from_baseline else "transaction",
            }
            if atype == "SGB":
                row_info["note"] = "SGB: capital gains exempt on RBI maturity redemption for individuals."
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
    schedule_112a = [
        {
            "section": "112A",
            "source": "5paisa / Uploaded Profile",
            "description": "Listed Equity LTCG",
            "gross_gain": round(float(profile.get("ltcg_equity") or 0.0), 2),
        }
    ]
    if abs(float(profile.get("mf_ltcg") or 0.0)) > 0.01:
        schedule_112a.append(
            {
                "section": "112A",
                "source": "Mutual Funds",
                "description": "Equity Mutual Fund LTCG",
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
