"""Income Tax & Advance Tax tab: Individual New Regime (115BAC) calculator, 5paisa, AIS & HDFC scanners, and Meru tracking."""

from __future__ import annotations

from datetime import date
import json
from typing import Any

import pandas as pd
import streamlit as st

from config import DEFAULT_OWNERS
from core.db import get_tax_profile, list_accounts, upsert_tax_profile
from core.tax import (
    build_tax_pack_export,
    compute_non_5paisa_realized_cg,
    compute_tax_harvesting_plan,
    compute_tax_summary,
    default_tax_profile,
    infer_billed_through_date,
    merge_dividend_income,
    sync_meru_settlement_baseline,
)
from ingestion.tax_statements import (
    parse_ais_or_26as_pdf,
    parse_bank_statement_income,
    parse_fivepaisa_tax_pnl,
    parse_meru_invoice_pdf,
    parse_salary_tax_sheet_pdf,
)
from ui.components import render_kpi_grid
from ui.formatters import format_inr
from ui.sidebar import SidebarSelection


def _load_or_init(owner: str, fy: str, db_path: Any) -> dict[str, Any]:
    base = default_tax_profile(owner=owner, fy=fy)
    stored = get_tax_profile(owner=owner, fy=fy, db_path=db_path)
    if stored:
        base.update(stored)
    return base


@st.fragment
def render_tax_tab(selection: SidebarSelection) -> None:
    """Render the individual Income Tax & Advance Tax tab."""
    st.subheader("Income Tax & Quarterly Advance Tax (New Tax Regime)")
    st.caption(
        "Individual tax computation only (no combined tax). Uses FY 2026-27 New Regime slabs, "
        "20% STCG, 12.5% LTCG (>₹1.25 L), 15% Surcharge cap on STCG/LTCG/Dividends, and 4% Cess."
    )

    c_own, c_fy, c_info = st.columns([1.2, 1.0, 2.8], vertical_alignment="bottom")
    db_path = selection.db_path
    owner_opts = sorted({str(a.get("owner") or "").strip() for a in list_accounts(db_path=db_path) if a.get("owner")} | set(DEFAULT_OWNERS))
    default_owner_idx = 0
    if selection.owner:
        for i, o in enumerate(owner_opts):
            if o.lower() == selection.owner.lower():
                default_owner_idx = i
                break
    with c_own:
        tax_owner = st.selectbox(
            "Taxpayer (Individual)",
            options=owner_opts,
            index=default_owner_idx,
            key="tax_owner_select",
        )
    with c_fy:
        today_fy_start = date.today().year if date.today().month >= 4 else date.today().year - 1
        fy_options = [
            f"{yr}-{str(yr + 1)[-2:]}"
            for yr in (today_fy_start + 1, today_fy_start, today_fy_start - 1)
        ]
        default_fy_idx = 1 if len(fy_options) > 1 else 0
        tax_fy = st.selectbox(
            "Financial Year",
            options=fy_options,
            index=default_fy_idx,
            key="tax_fy_select",
        )

    profile = _load_or_init(tax_owner, tax_fy, db_path)
    non_5p = compute_non_5paisa_realized_cg(tax_owner, tax_fy, db_path=db_path)
    with c_info:
        updated_ts = profile.get("_updated_at")
        if updated_ts:
            st.caption(f"Saved in SQLite for **{tax_owner} (FY {tax_fy})** · Last updated: `{updated_ts[:19]}`")
        else:
            st.caption(f"New profile for **{tax_owner} (FY {tax_fy})** — click **Save Tax Profile** to persist.")

    calc = compute_tax_summary(profile)
    meru = calc["meru"]

    # 1. Unified Top KPI Summary
    sr_note = (
        f"Surcharge {calc['uncapped_surcharge_pct']:.0f}% (CG/Div {calc['cg_div_surcharge_pct']:.0f}%)"
        if calc["surcharge"] > 0
        else "4% Cess included"
    )
    render_kpi_grid(
        [
            {
                "label": "Total Taxable Income",
                "value": format_inr(calc["total_taxable_income"]),
                "sub": f"Slab: {format_inr(calc['total_slab_income'])}",
                "tone": "neu",
            },
            {
                "label": "Total Tax Liability",
                "value": format_inr(calc["total_tax_liability"]),
                "sub": sr_note,
                "tone": "neu",
            },
            {
                "label": "Total Credits",
                "value": format_inr(calc["total_tds_tcs"] + calc["advance_tax_paid"]),
                "sub": f"TDS/TCS + Paid",
                "tone": "neu",
            },
            {
                "label": "Net Refund" if calc["refund_due"] > 0 else "Net Tax Remaining",
                "value": format_inr(calc["refund_due"] if calc["refund_due"] > 0 else calc["net_tax_payable"]),
                "sub": "Zero tax due" if calc["refund_due"] > 0 else "Post TDS/TCS & Paid",
                "tone": "pos" if calc["refund_due"] > 0 else ("warn" if calc["net_tax_payable"] > 0 else "neu"),
            },
        ],
        cols=4,
    )

    # 2. Smart Next-Action Banner + Quarterly Advance Tax Schedule (FY-aware)
    st.markdown("#### Quarterly Advance Tax Schedule (Non-Salary Liability)")
    buf_col, _ = st.columns([1.4, 2.6], vertical_alignment="center")
    with buf_col:
        buf_label = st.segmented_control(
            "Late-Quarter Buffer",
            options=["0%", "+5%", "+10%"],
            default="0%",
            key=f"tax_adv_buf_{tax_owner}_{tax_fy}",
            help="Optional cushion for active F&O/commodity trading surges between the 15th and month-end.",
        ) or "0%"
    buf_mult = 1.0 + (float(buf_label.replace("%", "").replace("+", "")) / 100.0)

    today = date.today()
    fy_y0 = int(str(tax_fy).split("-")[0])
    fy_cutoffs = [
        date(fy_y0, 6, 15),
        date(fy_y0, 9, 15),
        date(fy_y0, 12, 15),
        date(fy_y0 + 1, 3, 15),
    ]
    is_past_fy = today > date(fy_y0 + 1, 3, 31)
    is_future_fy = today < date(fy_y0, 4, 1)
    if is_past_fy:
        next_q = calc["quarters"][3]
    elif is_future_fy:
        next_q = calc["quarters"][0]
    elif today <= fy_cutoffs[0]:
        next_q = calc["quarters"][0]
    elif today <= fy_cutoffs[1]:
        next_q = calc["quarters"][1]
    elif today <= fy_cutoffs[2]:
        next_q = calc["quarters"][2]
    else:
        next_q = calc["quarters"][3]

    buffered_due = round(next_q["net_due_now"] * buf_mult)
    buffered_full = round(calc["net_tax_payable"] * buf_mult)
    buf_note = f" (incl. {buf_label} buffer)" if buf_mult > 1.0 else ""

    if calc["refund_due"] > 0:
        st.success(f"All taxes covered for FY {tax_fy} — excess credit / refund: **{format_inr(calc['refund_due'])}**.")
    elif is_past_fy and calc["net_tax_payable"] > 0:
        st.warning(
            f"**FY {tax_fy} ended** — remaining self-assessment balance: **{format_inr(calc['net_tax_payable'])}**."
        )
    elif next_q["net_due_now"] > 0:
        st.info(
            f"**Next Due: {next_q['quarter']} ({next_q['due_date']}, {next_q['cumulative_pct']}% cumulative)** → "
            f"Pay **{format_inr(buffered_due)}**{buf_note} *(or **{format_inr(buffered_full)}** to settle 100% of current YTD tax)*."
        )
    elif calc["net_tax_payable"] > 0:
        st.success(
            f"**{next_q['quarter']} ({next_q['due_date']}) is already covered** (Paid {format_inr(calc['advance_tax_paid'])}). "
            f"Remaining full-year YTD balance due by 15 Mar: **{format_inr(buffered_full)}**{buf_note}."
        )
    if not calc.get("sec208_exempt") and calc.get("sec_234b_threshold_90", 0) > 0:
        gap_90 = float(calc.get("sec_234b_gap_to_90") or 0.0)
        line_90 = (
            f"Sec 234B 90% safety line by 15 Mar: **{format_inr(calc['sec_234b_threshold_90'])}** "
            + (f"(need **{format_inr(gap_90)}** more to avoid 1%/mo 234B)" if gap_90 > 0 else "(already met ✅)")
        )
        c234_biz = float(calc.get("sec_234c_business_est") or 0.0)
        c234_all = float(calc.get("sec_234c_est") or 0.0)
        if c234_biz > 0 or c234_all > 0 or calc.get("sec_234b_monthly_est", 0) > 0:
            st.caption(
                f"{line_90} · Est. **Sec 234C** (Rule 119A): **{format_inr(c234_biz)}** (ex-CG/div business-only) "
                f"to {format_inr(c234_all)} (upper bound incl. CG/div) · "
                f"**Sec 234B**: {format_inr(calc['sec_234b_monthly_est'])}/mo."
            )
        else:
            st.caption(line_90)

    q_df = pd.DataFrame(calc["quarters"]).copy()
    for _col in ("cumulative_required", "already_paid", "paid_on_time", "net_due_now"):
        if _col in q_df.columns:
            q_df[_col] = q_df[_col].map(lambda v: format_inr(float(v or 0.0)))
    st.dataframe(
        q_df,
        width="stretch",
        hide_index=True,
        column_config={
            "quarter": "Quarter",
            "due_date": "Due Date",
            "cumulative_pct": st.column_config.NumberColumn("Cum. %", format="%d%%"),
            "cumulative_required": "Cum. Required",
            "already_paid": "Paid Till Date",
            "paid_on_time": "Paid On Time",
            "net_due_now": "Net Due Now",
        },
    )

    st.divider()

    # 3. Statement Uploads (dropdown-agnostic: auto-routes to the detected owner & FY)
    all_accounts = list_accounts(db_path=db_path)
    code_to_owner = {
        str(a.get("account_code") or "").strip(): str(a.get("owner") or "").strip()
        for a in all_accounts
        if str(a.get("account_code") or "").strip() and str(a.get("owner") or "").strip()
    }

    u1, u2, u3 = st.columns(3, gap="medium")
    with u1:
        with st.container(border=True, height="stretch"):
            st.markdown("##### 5paisa Tax P&L")
            fp_file = st.file_uploader(
                "Upload Tax Report (.xlsx / .xls / .csv)",
                type=["xlsx", "xls", "csv"],
                key="tax_5p_up_global",
            )
            if fp_file is not None and st.button("Apply 5paisa Tax P&L", icon=":material/upload:", key="tax_5p_btn_global", width="stretch"):
                try:
                    parsed = parse_fivepaisa_tax_pnl(fp_file.getvalue(), fp_file.name, known_owners=owner_opts)
                    cc = str(parsed.get("client_code") or "").strip()
                    tgt_owner = code_to_owner.get(cc) or parsed.get("detected_owner") or tax_owner
                    tgt_fy = parsed.get("detected_fy") or tax_fy
                    tgt_prof = _load_or_init(tgt_owner, tgt_fy, db_path)
                    tgt_non5p = compute_non_5paisa_realized_cg(tgt_owner, tgt_fy, db_path=db_path)
                    tgt_prof["stcg_equity"] = round(parsed["stcg_equity"] + tgt_non5p["stcg"], 2)
                    tgt_prof["ltcg_equity"] = round(parsed["ltcg_equity"] + tgt_non5p["ltcg"], 2)
                    tgt_prof["mf_stcg"] = round(float(parsed.get("mf_stcg") or 0.0), 2)
                    if abs(float(parsed.get("mf_ltcg") or 0.0)) > 0.01:
                        tgt_prof["mf_ltcg"] = round(float(parsed["mf_ltcg"]), 2)
                    tgt_prof["ltcg_112_other"] = round(float(tgt_non5p.get("ltcg_112_other") or 0.0), 2)
                    tgt_prof["other_cg_slab"] = round(float(tgt_non5p.get("other_cg_slab") or 0.0), 2)
                    tgt_prof["fno_pnl"] = parsed["fno_pnl"]
                    tgt_prof["commodity_pnl"] = parsed["commodity_pnl"]
                    tgt_prof["intraday_pnl"] = parsed["intraday_pnl"]
                    tgt_prof["fno_comm_charges"] = parsed["fno_comm_charges"]
                    if parsed["dividend_found"] > 0:
                        merge_dividend_income(tgt_prof, parsed["dividend_found"], source="5paisa")
                    if parsed.get("report_as_of"):
                        tgt_prof["fno_report_as_of"] = parsed["report_as_of"]
                    sync_meru_settlement_baseline(tgt_prof)
                    tgt_prof["last_5paisa_file"] = fp_file.name
                    upsert_tax_profile(tgt_owner, tgt_fy, tgt_prof, db_path=db_path)
                    st.toast(f"Applied 5paisa Tax P&L → {tgt_owner} (FY {tgt_fy})")
                    st.success(f"Saved to **{tgt_owner} (FY {tgt_fy})**: " + "; ".join(parsed["notes"]))
                    st.rerun()
                except Exception as exc:
                    st.error(f"Could not parse 5paisa Tax P&L: {exc}")
            if non_5p["stcg"] or non_5p["ltcg"]:
                syms = ", ".join(non_5p["symbols"].keys())
                st.caption(f"Auto-adds {syms}: STCG {format_inr(non_5p['stcg'])}, LTCG {format_inr(non_5p['ltcg'])}")
            elif profile.get("last_5paisa_file"):
                st.caption(f"Last: `{profile['last_5paisa_file']}`")
            else:
                st.caption("Auto-routes by client code / name.")

    with u2:
        with st.container(border=True, height="stretch"):
            st.markdown("##### AIS / Form 26AS PDF")
            ais_file = st.file_uploader(
                "Upload AIS or Form 26AS (.pdf)",
                type=["pdf"],
                key="tax_ais_up_global",
            )
            if ais_file is not None:
                ais_pwd = st.text_input("PDF Password (PAN+DOB if locked)", type="password", key="tax_ais_pwd_global")
                if st.button("Scan & Preview AIS / 26AS", icon=":material/preview:", key="tax_ais_scan_global", width="stretch"):
                    try:
                        ais = parse_ais_or_26as_pdf(
                            ais_file.getvalue(),
                            password=ais_pwd.strip(),
                            fy=tax_fy,
                            known_owners=owner_opts,
                        )
                        st.session_state["_ais_preview_global"] = ais
                    except Exception as exc:
                        st.error(f"Could not parse PDF (check password): {exc}")
                if isinstance(st.session_state.get("_ais_preview_global"), dict):
                    st.caption("Preview ready below — review & confirm safe-merge.")
            else:
                st.caption("Auto-routes by assessee name & Tax Year.")

    with u3:
        with st.container(border=True, height="stretch"):
            st.markdown("##### Employer Salary Tax Sheet")
            sal_file = st.file_uploader(
                "Upload Tax Computation Sheet (.pdf)",
                type=["pdf"],
                key="tax_sal_sheet_up_global",
            )
            if sal_file is not None:
                if st.button(
                    "Scan Salary Sheet",
                    icon=":material/fact_check:",
                    key="tax_sal_scan_btn_global",
                    width="stretch",
                ):
                    try:
                        sal_parsed = parse_salary_tax_sheet_pdf(sal_file.getvalue(), known_owners=owner_opts)
                        st.session_state["_sal_preview_global"] = sal_parsed
                    except Exception as exc:
                        st.error(f"Could not parse employer tax sheet: {exc}")
                if isinstance(st.session_state.get("_sal_preview_global"), dict):
                    st.caption("Preview ready below — review diff & apply.")
            elif profile.get("last_salary_sheet_date"):
                st.caption(f"Last synced: `{profile['last_salary_sheet_date']}`")
            else:
                st.caption("Cumulative full-year sanity check (base, ESOP, NPS, TDS).")

    # Full-width Employer Salary Tax Sheet preview panel (dropdown-agnostic target)
    sal_prev = st.session_state.get("_sal_preview_global")
    if isinstance(sal_prev, dict):
        sal_tgt_owner = sal_prev.get("detected_owner") or tax_owner
        sal_tgt_fy = sal_prev.get("detected_fy") or tax_fy
        sal_tgt_prof = _load_or_init(sal_tgt_owner, sal_tgt_fy, db_path)
        sal_tgt_calc = compute_tax_summary(sal_tgt_prof)
        with st.container(border=True):
            st.markdown(f"##### Preview: Employer Salary Tax Sheet → Saving to **{sal_tgt_owner} · FY {sal_tgt_fy}**")
            cur_gs = float(sal_tgt_prof.get("gross_salary") or 0.0)
            pdf_gs = float(sal_prev.get("gross_salary") or 0.0)
            gs_diff = pdf_gs - cur_gs
            gs_pct = (abs(gs_diff) / cur_gs * 100.0) if cur_gs > 0 else (100.0 if pdf_gs > 0 else 0.0)
            if gs_pct < 5.0:
                st.success(f"Sanity check passed — Gross Salary within **{gs_pct:.2f}%** ({format_inr(gs_diff, signed=True)} delta).")
            else:
                st.warning(
                    f"Large delta detected (**{gs_pct:.1f}%**, {format_inr(gs_diff, signed=True)}) — "
                    "possible new ESOP vest, bonus, or salary revision. Review carefully before applying."
                )

            diff_rows = [
                {
                    "Field": "Gross Annual Salary",
                    "Current DB": format_inr(cur_gs),
                    "Payroll PDF": format_inr(pdf_gs),
                    "Delta": format_inr(gs_diff, signed=True),
                },
                {
                    "Field": "Standard Deduction",
                    "Current DB": format_inr(float(sal_tgt_prof.get("standard_deduction") or 0.0)),
                    "Payroll PDF": format_inr(float(sal_prev.get("standard_deduction") or 0.0)),
                    "Delta": format_inr(float(sal_prev.get("standard_deduction") or 0.0) - float(sal_tgt_prof.get("standard_deduction") or 0.0), signed=True),
                },
                {
                    "Field": "Employer NPS (80CCD(2))",
                    "Current DB": format_inr(float(sal_tgt_prof.get("employer_nps") or 0.0)),
                    "Payroll PDF": format_inr(float(sal_prev.get("employer_nps") or 0.0)),
                    "Delta": format_inr(float(sal_prev.get("employer_nps") or 0.0) - float(sal_tgt_prof.get("employer_nps") or 0.0), signed=True),
                },
                {
                    "Field": "Standalone Salary Tax (FY proj.)",
                    "Current DB": format_inr(float(sal_tgt_calc["salary_tax_standalone"])),
                    "Payroll PDF": format_inr(float(sal_prev.get("total_tax_projected") or 0.0)),
                    "Delta": format_inr(float(sal_prev.get("total_tax_projected") or 0.0) - float(sal_tgt_calc["salary_tax_standalone"]), signed=True),
                },
            ]
            st.dataframe(diff_rows, width="stretch", hide_index=True)
            st.caption(
                f"Payroll YTD TDS: **{format_inr(float(sal_prev.get('tds_ytd_total') or 0.0))}** "
                f"(Regular {format_inr(float(sal_prev.get('tds_deducted_till_date') or 0.0))} + "
                f"ESOP {format_inr(float(sal_prev.get('esop_tax_deduction') or 0.0))}) · "
                f"Remaining: {format_inr(float(sal_prev.get('net_tax_remaining') or 0.0))}"
            )
            sa1, sa2 = st.columns([1.2, 1.0], vertical_alignment="center")
            with sa1:
                if st.button(f"Apply to {sal_tgt_owner} (FY {sal_tgt_fy})", type="primary", icon=":material/check_circle:", key="tax_sal_apply_global", width="stretch"):
                    sal_tgt_prof["gross_salary"] = pdf_gs
                    if float(sal_prev.get("standard_deduction") or 0.0) > 0:
                        sal_tgt_prof["standard_deduction"] = float(sal_prev["standard_deduction"])
                    if float(sal_prev.get("employer_nps") or 0.0) > 0:
                        sal_tgt_prof["employer_nps"] = float(sal_prev["employer_nps"])
                    sal_tgt_prof["last_salary_sheet_date"] = sal_prev.get("sheet_date") or date.today().isoformat()
                    sal_tgt_prof["last_salary_sheet_tds"] = float(sal_prev.get("tds_ytd_total") or 0.0)
                    upsert_tax_profile(sal_tgt_owner, sal_tgt_fy, sal_tgt_prof, db_path=db_path)
                    st.session_state.pop("_sal_preview_global", None)
                    st.toast(f"Synced salary figures → {sal_tgt_owner} (FY {sal_tgt_fy})")
                    st.rerun()
            with sa2:
                if st.button("Dismiss Preview", icon=":material/close:", key="tax_sal_dismiss_global", width="stretch"):
                    st.session_state.pop("_sal_preview_global", None)
                    st.rerun()

    # Optional: HDFC Bank Statement (for interim dividend/interest before AIS/Form 16A updates)
    with st.expander("Optional: HDFC Bank Statement (if AIS / Form 16A isn't updated yet)", expanded=False):
        st.caption("AIS / Form 26AS is the primary source for bank interest & dividends. Use this only for interim checks.")
        bk_file = st.file_uploader(
            "Upload HDFC Statement (.csv / .xls / .xlsx)",
            type=["csv", "xls", "xlsx"],
            key=f"tax_bk_up_{tax_owner}_{tax_fy}",
        )
        if bk_file is not None:
            scan = parse_bank_statement_income(bk_file.getvalue(), bk_file.name, fy=tax_fy)
            st.info(
                f"Scanned **{scan['scanned_rows']}** rows → "
                f"Div: **{format_inr(scan['dividend_total'])}** · Int: **{format_inr(scan['interest_total'])}**"
            )
            if scan["matched_rows"]:
                with st.expander("Preview Matched Rows", expanded=False):
                    st.dataframe(pd.DataFrame(scan["matched_rows"]), width="stretch", hide_index=True)
            if st.button(
                "Apply Bank Statement",
                icon=":material/upload:",
                help="Saves scanned Dividend & Bank Interest while preserving EPF taxable interest.",
                key=f"tax_bk_btn_{tax_owner}_{tax_fy}",
                width="stretch",
            ):
                if scan["dividend_total"] > 0.0:
                    merge_dividend_income(profile, scan["dividend_total"], source="bank")
                if scan["interest_total"] > 0.0:
                    profile["bank_interest"] = scan["interest_total"]
                profile["last_bank_file"] = bk_file.name
                upsert_tax_profile(tax_owner, tax_fy, profile, db_path=db_path)
                st.success(f"Saved Bank Interest ({format_inr(scan['interest_total'])}) & Dividend to DB (EPF preserved).")
                st.rerun()
        elif profile.get("last_bank_file"):
            st.caption(f"Last: `{profile['last_bank_file']}`")

    # Full-width AIS / Form 26AS preview panel (dropdown-agnostic target)
    ais_prev = st.session_state.get("_ais_preview_global")
    if isinstance(ais_prev, dict):
        ais_tgt_owner = ais_prev.get("detected_owner") or tax_owner
        ais_tgt_fy = ais_prev.get("detected_fy") or tax_fy
        ais_tgt_prof = _load_or_init(ais_tgt_owner, ais_tgt_fy, db_path)
        with st.container(border=True):
            st.markdown(f"##### Preview: {ais_prev.get('doc_type', 'AIS / Form 26AS')} → Saving to **{ais_tgt_owner} · FY {ais_tgt_fy}**")
            prev_rows = [
                {"Field": "Dividend Income", "Current DB (₹)": float(ais_tgt_prof.get("dividend_income") or 0.0), "PDF (₹)": float(ais_prev.get("dividend_income") or 0.0)},
                {"Field": "Bank / FD Interest", "Current DB (₹)": float(ais_tgt_prof.get("bank_interest") or 0.0), "PDF (₹)": float(ais_prev.get("bank_interest") or 0.0)},
                {"Field": "EPF Taxable Interest", "Current DB (₹)": float(ais_tgt_prof.get("epf_interest") or 0.0), "PDF (₹)": float(ais_prev.get("epf_interest") or 0.0)},
                {"Field": "LRS TCS (PPFAS GIFT)", "Current DB (₹)": float(ais_tgt_prof.get("tds_lrs_tcs") or 0.0), "PDF (₹)": float(ais_prev.get("tds_lrs_tcs") or 0.0)},
                {"Field": "Dividend TDS", "Current DB (₹)": float(ais_tgt_prof.get("tds_dividend") or 0.0), "PDF (₹)": float(ais_prev.get("tds_dividend") or 0.0)},
                {"Field": "Interest TDS", "Current DB (₹)": float(ais_tgt_prof.get("tds_interest") or 0.0), "PDF (₹)": float(ais_prev.get("tds_interest") or 0.0)},
                {"Field": "Advance Tax Paid", "Current DB (₹)": float(ais_tgt_prof.get("advance_tax_paid") or 0.0), "PDF (₹)": float(ais_prev.get("advance_tax_paid") or 0.0)},
            ]
            st.dataframe(prev_rows, width="stretch", hide_index=True)
            if float(ais_prev.get("salary_ytd_info") or 0.0) > 0:
                st.caption(
                    f"Salary YTD seen in PDF: {format_inr(ais_prev['salary_ytd_info'])} "
                    f"(TDS: {format_inr(ais_prev['salary_tds_ytd_info'])}) — annual Salary setting preserved."
                )
            cur_div_src = str(ais_tgt_prof.get("dividend_source") or "").upper()
            src_note = f" (active dividend source: `{cur_div_src}`)" if cur_div_src else ""
            st.caption(
                f"Safe-merge: priority is **AIS > 5paisa / 26AS > Bank**{src_note}; "
                "non-zero DB values are never wiped by `0`, and Advance Tax uses `max(DB, PDF)`."
            )
            ab1, ab2 = st.columns([1.2, 1.0], vertical_alignment="center")
            with ab1:
                if st.button(f"Safe-Apply to {ais_tgt_owner} (FY {ais_tgt_fy})", type="primary", icon=":material/check_circle:", key="tax_ais_btn_global", width="stretch"):
                    pdf_src = "26as" if "26as" in str(ais_prev.get("doc_type") or "").lower() else "ais"
                    if float(ais_prev.get("dividend_income") or 0.0) > 0.0:
                        merge_dividend_income(ais_tgt_prof, float(ais_prev["dividend_income"]), source=pdf_src)
                    for key in ("tds_dividend", "bank_interest", "epf_interest", "tds_interest", "tds_lrs_tcs"):
                        val = float(ais_prev.get(key) or 0.0)
                        if val > float(ais_tgt_prof.get(key) or 0.0):
                            ais_tgt_prof[key] = val
                    prev_adv_paid = float(ais_tgt_prof.get("advance_tax_paid") or 0.0)
                    ais_adv = float(ais_prev.get("advance_tax_paid") or 0.0)
                    if ais_adv > prev_adv_paid:
                        ais_tgt_prof["advance_tax_paid"] = ais_adv
                    existing_ch = list(ais_tgt_prof.get("advance_tax_challans") or [])
                    has_lump_prior = any("PRIOR" in str(c.get("ref") or "").upper() for c in existing_ch)
                    seen_ch = {(str(c.get("date", "")), str(c.get("ref", "")), round(float(c.get("amount") or 0.0))) for c in existing_ch}
                    for ch in ais_prev.get("advance_tax_challans") or []:
                        sig = (str(ch.get("date", "")), str(ch.get("ref", "")), round(float(ch.get("amount") or 0.0)))
                        if sig not in seen_ch and float(ch.get("amount") or 0.0) > 0:
                            if not (has_lump_prior and str(ch.get("date", ""))[:10] <= f"{ais_tgt_fy.split('-')[0]}-09-30"):
                                existing_ch.append(ch)
                                seen_ch.add(sig)
                    if existing_ch:
                        ais_tgt_prof["advance_tax_challans"] = existing_ch
                        ch_sum = sum(float(c.get("amount") or 0.0) for c in existing_ch)
                        ais_tgt_prof["advance_tax_paid"] = max(prev_adv_paid, ch_sum)
                    upsert_tax_profile(ais_tgt_owner, ais_tgt_fy, ais_tgt_prof, db_path=db_path)
                    st.session_state.pop("_ais_preview_global", None)
                    st.toast(f"Safe-applied {ais_prev.get('doc_type', 'PDF')} → {ais_tgt_owner} (FY {ais_tgt_fy})")
                    st.rerun()
            with ab2:
                if st.button("Dismiss Preview", icon=":material/close:", key="tax_ais_dismiss_global", width="stretch"):
                    st.session_state.pop("_ais_preview_global", None)
                    st.rerun()

    st.divider()

    # 4. Meru Capital Invoices (Clean KPI strip + full-width dropzone card + collapsed history)
    st.markdown("#### Meru Capital 30% Fee Tracker")
    meru_invoiced_sub = (
        f"Settled through {meru['settled_through']} ({meru.get('actual_effective_pct', 0.0):.2f}% actual)"
        if meru.get("is_settled") and meru.get("settled_through")
        else f"{meru.get('actual_effective_pct', 0.0):.2f}% of YTD profit"
    )
    meru_tent_sub = (
        f"On {format_inr(meru['uninvoiced_profit'])} post-invoice"
        if meru["has_tentative"] and meru.get("settlement_mode") == "baseline_delta"
        else (
            f"On {format_inr(meru['uninvoiced_profit'])} uninvoiced"
            if meru["has_tentative"]
            else (
                f"Actual invoices only (thru {meru['settled_through']})"
                if meru.get("is_settled") and meru.get("settled_through")
                else "Fully covered"
            )
        )
    )
    render_kpi_grid(
        [
            {
                "label": "Pre-Fee F&O + Comm",
                "value": format_inr(meru["net_trading_profit_pre_meru"]),
                "sub": f"5paisa as of {meru['fno_report_as_of']}" if meru.get("fno_report_as_of") else "Net of STT & charges",
                "tone": "neu",
            },
            {
                "label": f"Actual Invoiced ({meru['invoice_count']})",
                "value": format_inr(meru["actual_invoiced_fee"]),
                "sub": meru_invoiced_sub,
                "tone": "pos" if meru["actual_invoiced_fee"] > 0 else "neu",
            },
            {
                "label": f"Tentative {meru['effective_meru_rate_pct']:.0f}% Est.",
                "value": format_inr(meru["tentative_meru_fee"]),
                "sub": meru_tent_sub,
                "tone": "warn" if meru["has_tentative"] else "pos",
            },
            {
                "label": "Net Taxable F&O + Comm",
                "value": format_inr(meru["taxable_fno_comm"]),
                "sub": "5paisa − Actual invoices" if not meru["has_tentative"] else "Post actual + tentative fee",
                "tone": "neu",
            },
        ],
        cols=4,
    )

    invoices: list[dict[str, Any]] = list(profile.get("meru_invoices") or [])
    with st.container(border=True):
        st.markdown("##### Upload Meru Capital Invoice PDF")
        meru_pdf = st.file_uploader(
            "Auto-routes to the right owner & FY (additive — each invoice adds on top of prior periods)",
            type=["pdf"],
            key="meru_pdf_up_global",
        )
        if meru_pdf is not None:
            if st.button(
                "Scan Invoice PDF",
                type="primary",
                icon=":material/receipt_long:",
                key="meru_pdf_scan_global",
                width="stretch",
            ):
                try:
                    mp = parse_meru_invoice_pdf(meru_pdf.getvalue(), known_owners=owner_opts)
                    st.session_state["_meru_preview_global"] = mp
                except Exception as exc:
                    st.error(f"Could not parse Meru invoice PDF: {exc}")
        else:
            st.caption("GST-inclusive total (`Total After GST`) is used as the full 30% deductible fee.")

    meru_prev = st.session_state.get("_meru_preview_global")
    if isinstance(meru_prev, dict):
        m_tgt_owner = meru_prev.get("detected_owner") or tax_owner
        m_tgt_fy = meru_prev.get("service_fy") or tax_fy
        m_tgt_prof = _load_or_init(m_tgt_owner, m_tgt_fy, db_path)
        m_tgt_invoices = list(m_tgt_prof.get("meru_invoices") or [])
        m_tgt_calc = compute_tax_summary(m_tgt_prof)
        m_eff_rate = max(0.01, float(m_tgt_calc["meru"]["effective_meru_rate_pct"]) / 100.0)
        implied_cov = float(meru_prev["fee_amount"]) / m_eff_rate

        inv_sig = (meru_prev["date"], meru_prev["period"], round(float(meru_prev["fee_amount"])))
        inv_no_l = str(meru_prev.get("invoice_no") or "").strip().lower()
        is_dup = any(
            (inv_no_l and inv_no_l in str(x.get("notes") or "").lower())
            or (str(x.get("date", "")), str(x.get("period", "")), round(float(x.get("fee_amount") or 0.0))) == inv_sig
            for x in m_tgt_invoices
        )
        with st.container(border=True):
            st.markdown(f"##### Preview: Meru Invoice → Routing to **{m_tgt_owner} · FY {m_tgt_fy}**")
            st.dataframe(
                [
                    {
                        "Invoice No.": meru_prev.get("invoice_no") or "—",
                        "Date": meru_prev.get("date") or "—",
                        "Period": meru_prev.get("period") or "—",
                        "Billed Through": meru_prev.get("billed_through") or "—",
                        "Base": format_inr(float(meru_prev.get("base_amount") or 0.0)),
                        "GST": format_inr(float(meru_prev.get("gst_amount") or 0.0)),
                        "Total After GST": format_inr(float(meru_prev["fee_amount"])),
                    }
                ],
                width="stretch",
                hide_index=True,
            )
            if is_dup:
                st.warning(f"Already logged in **{m_tgt_owner} (FY {m_tgt_fy})** — duplicate skipped.")
            mb1, mb2 = st.columns([1.2, 1.0], vertical_alignment="center")
            with mb1:
                if st.button(
                    f"Confirm & Add to {m_tgt_owner} (FY {m_tgt_fy})",
                    type="primary",
                    icon=":material/check_circle:",
                    key="meru_pdf_confirm_global",
                    disabled=is_dup,
                    width="stretch",
                ):
                    m_tgt_invoices.append(
                        {
                            "date": meru_prev["date"] or f"{m_tgt_fy.split('-')[0]}-12-31",
                            "period": meru_prev["period"],
                            "billed_through": meru_prev.get("billed_through") or infer_billed_through_date(meru_prev["period"], meru_prev.get("date") or ""),
                            "profit_covered": 0.0,
                            "fee_amount": float(meru_prev["fee_amount"]),
                            "notes": meru_prev["notes"],
                        }
                    )
                    m_tgt_prof["meru_invoices"] = m_tgt_invoices
                    sync_meru_settlement_baseline(m_tgt_prof)
                    upsert_tax_profile(m_tgt_owner, m_tgt_fy, m_tgt_prof, db_path=db_path)
                    st.session_state.pop("_meru_preview_global", None)
                    st.toast(f"Added {meru_prev.get('invoice_no') or meru_prev['period']} → {m_tgt_owner} (FY {m_tgt_fy})")
                    st.rerun()
            with mb2:
                if st.button("Dismiss Preview", icon=":material/close:", key="meru_pdf_dismiss_global", width="stretch"):
                    st.session_state.pop("_meru_preview_global", None)
                    st.rerun()

    inv_exp_title = (
        f"Logged Meru Invoices ({len(invoices)}) · {format_inr(meru['actual_invoiced_fee'])}"
        if invoices
        else "Logged Meru Invoices (0)"
    )
    with st.expander(inv_exp_title, expanded=False):
        if invoices:
            inv_rows_ed = [
                {
                    **x,
                    "billed_through": str(x.get("billed_through") or "").strip()
                    or infer_billed_through_date(str(x.get("period") or ""), str(x.get("date") or "")),
                }
                for x in invoices
            ]
            inv_ed = st.data_editor(
                pd.DataFrame(inv_rows_ed),
                width="stretch",
                hide_index=True,
                key=f"meru_inv_editor_{tax_owner}_{tax_fy}",
                column_config={
                    "date": st.column_config.TextColumn("Invoice Date"),
                    "period": st.column_config.TextColumn("Quarter / Period"),
                    "billed_through": st.column_config.TextColumn("Billed Through"),
                    "profit_covered": st.column_config.NumberColumn("Profit Covered (₹)", format="₹%,.0f", min_value=0.0),
                    "fee_amount": st.column_config.NumberColumn("Fee After GST (₹)", format="₹%,.0f", min_value=0.0),
                    "notes": st.column_config.TextColumn("Notes / Ref"),
                },
            )
            if st.button("Save Invoice Overrides", icon=":material/save:", key=f"meru_inv_save_{tax_owner}_{tax_fy}", width="stretch"):
                profile["meru_invoices"] = [
                    {
                        "date": "" if pd.isna(r.get("date")) else str(r.get("date")).strip(),
                        "period": "" if pd.isna(r.get("period")) else str(r.get("period")).strip(),
                        "billed_through": ("" if pd.isna(r.get("billed_through")) else str(r.get("billed_through")).strip())
                        or infer_billed_through_date(
                            "" if pd.isna(r.get("period")) else str(r.get("period")).strip(),
                            "" if pd.isna(r.get("date")) else str(r.get("date")).strip(),
                        ),
                        "profit_covered": 0.0 if pd.isna(r.get("profit_covered")) else float(r.get("profit_covered")),
                        "fee_amount": 0.0 if pd.isna(r.get("fee_amount")) else float(r.get("fee_amount")),
                        "notes": "" if pd.isna(r.get("notes")) else str(r.get("notes")).strip(),
                    }
                    for r in inv_ed.to_dict(orient="records")
                ]
                sync_meru_settlement_baseline(profile)
                upsert_tax_profile(tax_owner, tax_fy, profile, db_path=db_path)
                st.toast("Saved Meru invoice overrides.")
                st.rerun()
        else:
            st.caption("No invoices logged for this FY yet — tentative 30% estimate is active.")

        st.divider()
        st.caption("Manual entry (optional)")
        ic1, ic2, ic3 = st.columns(3, vertical_alignment="bottom")
        inv_date = ic1.text_input("Invoice Date", value=f"{fy_y0}-12-31", key=f"inv_dt_{tax_owner}_{tax_fy}")
        inv_period = ic2.text_input("Period", value=f"Oct-Dec {fy_y0}", key=f"inv_pd_{tax_owner}_{tax_fy}")
        inv_notes = ic3.text_input("Notes / Ref", value="", key=f"inv_nt_{tax_owner}_{tax_fy}")
        ic4, ic5 = st.columns(2, vertical_alignment="bottom")
        inv_profit = ic4.number_input("Profit Covered (₹)", min_value=0.0, value=0.0, step=10000.0, help="Leave 0 to infer automatically from fee %.", key=f"inv_pf_{tax_owner}_{tax_fy}")
        inv_fee = ic5.number_input("Invoice Fee Paid (₹)", min_value=0.0, value=0.0, step=5000.0, key=f"inv_fe_{tax_owner}_{tax_fy}")
        if st.button("Add Meru Invoice", type="primary", icon=":material/add:", key=f"inv_add_{tax_owner}_{tax_fy}", disabled=inv_fee <= 0, width="stretch") and inv_fee > 0:
            inv_sig = (inv_date.strip(), inv_period.strip(), round(float(inv_fee)))
            if any((str(x.get("date", "")), str(x.get("period", "")), round(float(x.get("fee_amount") or 0.0))) == inv_sig for x in invoices):
                st.warning("This Meru invoice is already logged.")
            else:
                invoices.append(
                    {
                        "date": inv_date.strip(),
                        "period": inv_period.strip(),
                        "billed_through": infer_billed_through_date(inv_period.strip(), inv_date.strip()),
                        "profit_covered": float(inv_profit),
                        "fee_amount": float(inv_fee),
                        "notes": inv_notes.strip(),
                    }
                )
                profile["meru_invoices"] = invoices
                sync_meru_settlement_baseline(profile)
                upsert_tax_profile(tax_owner, tax_fy, profile, db_path=db_path)
                st.success(f"Added Meru invoice for {inv_period}: {format_inr(inv_fee)}")
                st.rerun()

    st.divider()

    # 4B. Advance Tax Challans Audit Log (tucked cleanly in collapsed expander)
    challans: list[dict[str, Any]] = list(profile.get("advance_tax_challans") or [])
    ch_exp_title = (
        f"Logged e-Pay Tax Challans ({len(challans)}) · {format_inr(calc['advance_tax_paid'])}"
        if challans
        else f"Logged e-Pay Tax Challans (0) · Manual: {format_inr(calc['advance_tax_paid'])}"
    )
    with st.expander(ch_exp_title, expanded=False):
        if challans:
            ch_df = pd.DataFrame(challans).copy()
            if "amount" in ch_df.columns:
                ch_df["amount"] = ch_df["amount"].map(lambda v: format_inr(float(v or 0.0)))
            st.dataframe(
                ch_df,
                width="stretch",
                hide_index=True,
                column_config={
                    "date": "Payment Date",
                    "ref": "Bank Ref / CIN",
                    "type": "Challan Type",
                    "amount": "Amount",
                    "notes": "Notes",
                },
            )
            st.divider()
        st.caption("Add e-Pay Tax Challan (auto-updates Advance Tax Paid)")
        ac1, ac2, ac3 = st.columns(3, vertical_alignment="bottom")
        ch_date = ac1.text_input("Date", value=f"{fy_y0}-12-15", key=f"ch_dt_{tax_owner}_{tax_fy}")
        ch_ref = ac2.text_input("Bank Ref / CIN", value="", key=f"ch_rf_{tax_owner}_{tax_fy}")
        ch_type = ac3.text_input("Type", value="Advance Tax(100)", key=f"ch_tp_{tax_owner}_{tax_fy}")
        ac4, ac5 = st.columns(2, vertical_alignment="bottom")
        ch_amt = ac4.number_input("Amount (₹)", min_value=0.0, value=0.0, step=10000.0, key=f"ch_am_{tax_owner}_{tax_fy}")
        ch_notes = ac5.text_input("Notes", value="", key=f"ch_nt_{tax_owner}_{tax_fy}")
        if st.button("Add Challan", type="primary", icon=":material/add:", key=f"ch_add_{tax_owner}_{tax_fy}", disabled=ch_amt <= 0, width="stretch") and ch_amt > 0:
            ch_sig = (ch_date.strip(), ch_ref.strip(), round(float(ch_amt)))
            if any((str(x.get("date", "")), str(x.get("ref", "")), round(float(x.get("amount") or 0.0))) == ch_sig for x in challans):
                st.warning("This challan is already logged.")
            else:
                challans.append(
                    {
                        "date": ch_date.strip(),
                        "ref": ch_ref.strip(),
                        "type": ch_type.strip(),
                        "amount": float(ch_amt),
                        "notes": ch_notes.strip(),
                    }
                )
                profile["advance_tax_challans"] = challans
                profile["advance_tax_paid"] = sum(float(c.get("amount") or 0.0) for c in challans)
                upsert_tax_profile(tax_owner, tax_fy, profile, db_path=db_path)
                st.success(f"Added challan {format_inr(ch_amt)} (Total Paid: {format_inr(profile['advance_tax_paid'])})")
                st.rerun()

    st.divider()

    # 5. Simplified Tax Inputs Form (Core visible, rarely-changed inside expander)
    with st.form(key=f"tax_profile_form_{tax_owner}_{tax_fy}"):
        st.markdown("#### Income, Credits & Advance Tax Paid")

        col_a, col_b = st.columns(2)
        with col_a:
            st.markdown("**Salary & Capital Gains**")
            gross_salary = st.number_input("Gross Annual Salary (₹)", min_value=0.0, value=float(profile["gross_salary"]), step=50000.0)
            employer_nps = st.number_input("Employer NPS 80CCD(2) (₹)", min_value=0.0, value=float(profile["employer_nps"]), step=10000.0)
            stcg_equity = st.number_input("STCG Listed Equity @ 20% (₹)", value=float(profile["stcg_equity"]), step=25000.0, help="Auto-clubbed with equity-oriented MF STCG.")
            ltcg_equity = st.number_input("Gross LTCG Listed Equity @ 12.5% (₹)", value=float(profile["ltcg_equity"]), step=25000.0, help="Before ₹1.25L Sec 112A exemption; auto-clubbed with equity-oriented MF LTCG.")
            mc1, mc2 = st.columns(2, vertical_alignment="bottom")
            mf_stcg = mc1.number_input("Equity MF STCG (₹)", value=float(profile.get("mf_stcg") or 0.0), step=10000.0)
            mf_ltcg = mc2.number_input("Equity MF LTCG (₹)", value=float(profile.get("mf_ltcg") or 0.0), step=10000.0)

        with col_b:
            st.markdown("**F&O, Commodity, Dividends & Interest**")
            fno_pnl = st.number_input("Gross F&O P&L (₹)", value=float(profile["fno_pnl"]), step=25000.0)
            commodity_pnl = st.number_input("Gross Commodity P&L (₹)", value=float(profile["commodity_pnl"]), step=25000.0)
            fno_comm_charges = st.number_input("F&O + Commodity STT & Charges (₹)", min_value=0.0, value=float(profile["fno_comm_charges"]), step=5000.0)
            dividend_income = st.number_input("Dividend Income (₹)", min_value=0.0, value=float(profile["dividend_income"]), step=5000.0)
            i1, i2 = st.columns(2, vertical_alignment="bottom")
            bank_interest = i1.number_input("Bank / FD Interest (₹)", min_value=0.0, value=float(profile["bank_interest"]), step=5000.0, help="From HDFC / bank statement.")
            epf_interest = i2.number_input("EPF Taxable Interest (₹)", min_value=0.0, value=float(profile.get("epf_interest") or 0.0), step=5000.0, help="From AIS.")

        st.markdown("**TDS / TCS Credits & Advance Tax Paid**")
        t1, t2, t3, t4 = st.columns(4, vertical_alignment="bottom")
        tds_lrs_tcs = t1.number_input("LRS TCS (₹)", min_value=0.0, value=float(profile["tds_lrs_tcs"]), step=5000.0, help="TCS on foreign remittances (e.g. PPFAS GIFT).")
        tds_dividend = t2.number_input("Dividend TDS (₹)", min_value=0.0, value=float(profile["tds_dividend"]), step=2000.0)
        tds_interest = t3.number_input("Interest TDS (₹)", min_value=0.0, value=float(profile["tds_interest"]), step=2000.0)
        has_challans = bool(profile.get("advance_tax_challans"))
        advance_tax_paid = t4.number_input(
            "Advance Tax Paid (₹)",
            min_value=0.0,
            value=float(calc["advance_tax_paid"]),
            step=10000.0,
            disabled=has_challans,
            help="Auto-summed from logged e-Pay Tax challans." if has_challans else "Total advance tax paid till date.",
        )

        with st.expander("Advanced: Carry-Forward Losses, Salary Overrides & Meru Settings", expanded=False):
            adv_a, adv_b = st.columns(2)
            with adv_a:
                standard_deduction = st.number_input("Standard Deduction (₹)", min_value=0.0, value=float(profile["standard_deduction"]), step=5000.0)
                assume_sal = st.checkbox("Assume company deducts 100% tax on Salary", value=bool(profile["assume_salary_tds_full"]))
                manual_sal_tds = st.number_input("Manual Salary TDS (if unchecked, ₹)", min_value=0.0, value=float(profile["manual_salary_tds"]), step=10000.0)
                other_cg_slab = st.number_input("Other / Debt MF / Slab CG (Sec 50AA, ₹)", value=float(profile["other_cg_slab"]), step=10000.0)
                ltcg_112_other = st.number_input("LTCG Sec 112 (Foreign/Unlisted, no ₹1.25L, ₹)", value=float(profile.get("ltcg_112_other") or 0.0), step=10000.0)
                intraday_pnl = st.number_input("Intraday Speculative P&L (₹)", value=float(profile["intraday_pnl"]), step=10000.0)
                other_income = st.number_input("Other Slab Income (₹)", min_value=0.0, value=float(profile["other_income"]), step=5000.0)
            with adv_b:
                cf_stcl = st.number_input("Prior-Year Carry-Forward STCL (₹)", min_value=0.0, value=float(profile["cf_stcl"]), step=10000.0)
                cf_ltcl = st.number_input("Prior-Year Carry-Forward LTCL (₹)", min_value=0.0, value=float(profile["cf_ltcl"]), step=10000.0)
                cf_fno_loss = st.number_input("Prior-Year Carry-Forward F&O Loss (Sec 72, ₹)", min_value=0.0, value=float(profile["cf_fno_loss"]), step=10000.0)
                cf_spec_loss = st.number_input("Prior-Year Carry-Forward Intraday Loss (₹)", min_value=0.0, value=float(profile.get("cf_spec_loss") or 0.0), step=10000.0)
                tds_other = st.number_input("Other TDS (₹)", min_value=0.0, value=float(profile["tds_other"]), step=2000.0)
                meru_enabled = st.checkbox("Apply Meru Capital 30% tentative fee on uninvoiced profit", value=bool(profile["meru_enabled"]))
                meru_fee_pct = st.number_input("Meru Fee %", min_value=0.0, max_value=100.0, value=float(profile["meru_fee_pct"]), step=1.0)
                meru_include_gst = st.checkbox("Add 18% GST on top of Meru fee (off = 30% is GST-inclusive)", value=bool(profile["meru_include_gst"]))

        submitted = st.form_submit_button("Save Tax Profile & Recalculate", type="primary", icon=":material/save:", width="stretch")
        if submitted:
            div_changed = abs(float(dividend_income) - float(profile.get("dividend_income") or 0.0)) > 0.01
            profile.update(
                {
                    "gross_salary": float(gross_salary),
                    "standard_deduction": float(standard_deduction),
                    "employer_nps": float(employer_nps),
                    "assume_salary_tds_full": bool(assume_sal),
                    "manual_salary_tds": float(manual_sal_tds),
                    "stcg_equity": float(stcg_equity),
                    "ltcg_equity": float(ltcg_equity),
                    "mf_stcg": float(mf_stcg),
                    "mf_ltcg": float(mf_ltcg),
                    "ltcg_112_other": float(ltcg_112_other),
                    "other_cg_slab": float(other_cg_slab),
                    "cf_stcl": float(cf_stcl),
                    "cf_ltcl": float(cf_ltcl),
                    "cf_spec_loss": float(cf_spec_loss),
                    "fno_pnl": float(fno_pnl),
                    "commodity_pnl": float(commodity_pnl),
                    "fno_comm_charges": float(fno_comm_charges),
                    "intraday_pnl": float(intraday_pnl),
                    "meru_enabled": bool(meru_enabled),
                    "meru_fee_pct": float(meru_fee_pct),
                    "meru_include_gst": bool(meru_include_gst),
                    "dividend_income": float(dividend_income),
                    "bank_interest": float(bank_interest),
                    "epf_interest": float(epf_interest),
                    "other_income": float(other_income),
                    "cf_fno_loss": float(cf_fno_loss),
                    "tds_lrs_tcs": float(tds_lrs_tcs),
                    "tds_dividend": float(tds_dividend),
                    "tds_interest": float(tds_interest),
                    "tds_other": float(tds_other),
                    "advance_tax_paid": float(advance_tax_paid),
                }
            )
            if div_changed:
                profile["dividend_source"] = "manual"
                by_src = dict(profile.get("dividend_by_source") or {})
                by_src["manual"] = round(float(dividend_income), 2)
                profile["dividend_by_source"] = by_src
            upsert_tax_profile(tax_owner, tax_fy, profile, db_path=db_path)
            st.success(f"Saved tax profile for {tax_owner} (FY {tax_fy}).")
            st.rerun()

    # 6. Tax Computation Breakdown
    with st.expander("Detailed Tax Computation Breakdown", expanded=False):
        b_rows = [
            {"Component": "Taxable Salary (after Std Ded & NPS)", "Amount (₹)": calc["taxable_salary"]},
            {"Component": "Net F&O & Commodity (after Charges & Meru)", "Amount (₹)": calc["taxable_fno_comm"]},
            {"Component": "Intraday Speculative", "Amount (₹)": calc["taxable_intraday"]},
            {"Component": "Dividend + Bank/FD/EPF Interest (post loss set-off)", "Amount (₹)": calc["taxable_div"] + calc["taxable_bank_other"]},
            {"Component": "Other / Debt MF Slab CG (Sec 50AA)", "Amount (₹)": calc.get("taxable_other_cg_slab", 0.0)},
            {"Component": "Net STCG (20%)", "Amount (₹)": calc["net_stcg"]},
            {"Component": "Net LTCG Sec 112 (Foreign/Unlisted @ 12.5%)", "Amount (₹)": calc["net_ltcg_other"]},
            {"Component": "Net LTCG Sec 112A (12.5% above ₹1.25L)", "Amount (₹)": calc["net_ltcg"]},
            {"Component": "Basic Tax (Slab + STCG + LTCG)", "Amount (₹)": calc["total_basic_tax"]},
            {"Component": f"Surcharge ({calc['uncapped_surcharge_pct']:.0f}% slab / {calc['cg_div_surcharge_pct']:.0f}% CG & Div cap)", "Amount (₹)": calc["surcharge"]},
            {"Component": "Health & Education Cess (4%)", "Amount (₹)": calc["cess"]},
            {"Component": "Total Tax Liability", "Amount (₹)": calc["total_tax_liability"]},
            {"Component": "Less: Salary TDS (Employer)", "Amount (₹)": -calc["salary_tds"]},
            {"Component": "Less: LRS TCS + Dividend/Interest/Other TDS", "Amount (₹)": -calc["non_salary_tds_tcs"]},
            {"Component": "Less: Advance Tax Paid Till Date", "Amount (₹)": -calc["advance_tax_paid"]},
            {"Component": "Net Tax Payable", "Amount (₹)": calc["net_tax_payable"]},
        ]
        b_df = pd.DataFrame(b_rows)
        b_df["Amount"] = b_df["Amount (₹)"].map(lambda v: format_inr(float(v or 0.0), signed=float(v or 0.0) < 0))
        st.dataframe(
            b_df[["Component", "Amount"]],
            width="stretch",
            hide_index=True,
        )

    # 7. LTCG Harvesting Planner & Schedule 112A / Tax Pack Export
    with st.expander("Tax Harvesting (₹1.25L Sec 112A) & Downloadable Tax Pack", expanded=False):
        st.caption(
            "Estimate only — verify FIFO lots, AIS, Form 26AS, and broker Tax P&L before filing. "
            "SGB lots are flagged separately as RBI maturity redemption gains are tax-exempt for individuals."
        )
        harvest_plan: dict[str, Any] | None = None
        if st.button("Scan Open FIFO Lots Using Live Prices", icon=":material/search:", key=f"scan_harvest_{tax_owner}_{tax_fy}", width="stretch"):
            from ui.data_service import get_enriched_snapshot

            snap = get_enriched_snapshot(owner=tax_owner, account_id=None, db_path=db_path)
            live_px = {
                str(h.get("symbol") or "").upper(): float(h["current_price"])
                for h in snap.get("equity_holdings", [])
                if h.get("current_price") is not None
            }
            # profile["ltcg_equity"] already includes non_5p["ltcg"] when merged at tab load — do not double-add
            realized_lt = float(profile.get("ltcg_equity") or 0.0) + float(profile.get("mf_ltcg") or 0.0)
            harvest_plan = compute_tax_harvesting_plan(
                owner=tax_owner,
                live_prices=live_px,
                realized_ltcg=realized_lt,
                db_path=db_path,
            )
            st.session_state[f"_harvest_plan_{tax_owner}_{tax_fy}"] = harvest_plan
        else:
            harvest_plan = st.session_state.get(f"_harvest_plan_{tax_owner}_{tax_fy}")

        if harvest_plan:
            render_kpi_grid(
                [
                    {"label": "Remaining ₹1.25L Exemption", "value": format_inr(harvest_plan["remaining_ltcg_exemption"]), "tone": "pos" if harvest_plan["remaining_ltcg_exemption"] > 0 else "neu"},
                    {"label": "Harvestable LTCG (Open)", "value": format_inr(harvest_plan["total_harvestable_ltcg"]), "tone": "neu"},
                    {"label": "Unrealized Losses (STCL/LTCL)", "value": format_inr(harvest_plan["total_unrealized_stcl"] + harvest_plan["total_unrealized_ltcl"]), "tone": "warn" if (harvest_plan["total_unrealized_stcl"] + harvest_plan["total_unrealized_ltcl"]) > 0 else "neu"},
                ],
                cols=3,
            )
            if harvest_plan["recommended_ltcg_harvest"]:
                st.markdown("**LTCG Tax-Free Harvesting Candidates**")
                st.dataframe(pd.DataFrame(harvest_plan["recommended_ltcg_harvest"]), width="stretch", hide_index=True)
            if harvest_plan["loss_candidates"]:
                st.markdown("**Tax-Loss Harvesting Candidates**")
                st.dataframe(pd.DataFrame(harvest_plan["loss_candidates"][:20]), width="stretch", hide_index=True)
            if harvest_plan["sgb_lots"]:
                st.markdown("**SGB Lots (Exempt on RBI Maturity Redemption)**")
                st.dataframe(pd.DataFrame(harvest_plan["sgb_lots"]), width="stretch", hide_index=True)

        tax_pack = build_tax_pack_export(
            owner=tax_owner,
            fy=tax_fy,
            profile=profile,
            summary=calc,
            non_5p_cg=non_5p,
            harvest_plan=harvest_plan,
        )
        st.divider()
        d1, d2 = st.columns(2)
        with d1:
            st.download_button(
                "Download Full Tax Pack (JSON)",
                icon=":material/download:",
                data=json.dumps(tax_pack, indent=2, default=str).encode("utf-8"),
                file_name=f"tax_pack_{tax_owner.lower()}_{tax_fy}.json",
                mime="application/json",
                key=f"dl_tax_pack_json_{tax_owner}_{tax_fy}",
                width="stretch",
            )
        with d2:
            s112a_csv = pd.DataFrame(tax_pack["schedule_112a"]).to_csv(index=False).encode("utf-8")
            st.download_button(
                "Download Schedule 112A Summary (CSV)",
                icon=":material/download:",
                data=s112a_csv,
                file_name=f"schedule_112a_{tax_owner.lower()}_{tax_fy}.csv",
                mime="text/csv",
                key=f"dl_112a_csv_{tax_owner}_{tax_fy}",
                width="stretch",
            )
