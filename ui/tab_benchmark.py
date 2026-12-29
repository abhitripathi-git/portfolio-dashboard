"""Benchmark & Simulator tab: Portfolio vs. Benchmark with scrip exclusion simulation."""

from __future__ import annotations

from datetime import date, timedelta
import html
import math
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from config import BENCHMARKS
from core.analytics import (
    build_combined_mf_rolling_drawdown_lab,
    build_mf_peer_comparison,
    build_rolling_drawdown_lab,
    compare_combined_portfolio_vs_benchmark,
    compare_mf_vs_benchmark,
)
from ui.components import render_kpi_grid
from ui.data_service import (
    get_cached_tab_metadata,
    get_data_version,
    is_bg_task_finished,
    request_or_peek_bg_task,
)
from ui.formatters import (
    COLOR_PALETTE,
    GAIN_COLOR,
    LOSS_COLOR,
    format_inr,
    format_pct,
    format_xirr,
    short_scheme_name,
    style_plotly_fig,
)
from ui.sidebar import SidebarSelection


def _run_section_with_live_poll(state_key: str, body_fn: Any) -> None:
    """Render an @st.fragment section, switching temporarily to 0.4s polling only while background work runs."""
    if st.session_state.get(state_key):
        @st.fragment(run_every="0.9s")
        def _live() -> None:
            still_running = body_fn()
            if not still_running:
                st.session_state[state_key] = False
                st.rerun(scope="app")

        _live()
    else:
        @st.fragment
        def _idle() -> None:
            still_running = body_fn()
            if still_running:
                st.session_state[state_key] = True
                st.rerun(scope="app")

        _idle()


def _resolve_date_window(preset: str, custom_start: date, custom_end: date) -> tuple[str | None, str]:
    today = date.today()
    end_iso = today.isoformat()
    if preset == "1M":
        return (today - timedelta(days=30)).isoformat(), end_iso
    if preset == "3M":
        return (today - timedelta(days=90)).isoformat(), end_iso
    if preset == "6M":
        return (today - timedelta(days=180)).isoformat(), end_iso
    if preset == "YTD":
        return date(today.year, 1, 1).isoformat(), end_iso
    if preset == "1Y":
        return (today - timedelta(days=365)).isoformat(), end_iso
    if preset == "All":
        return None, end_iso
    return custom_start.isoformat(), custom_end.isoformat()


def _render_section1_results(
    res: dict[str, Any],
    seg_res: dict[str, Any] | None,
    bench_key: str,
    sec_bench_key: str,
    scope_label: str,
    excluded_scrips: list[str],
    chart_mode: str,
) -> None:
    """Render top-section Portfolio vs. Benchmark KPI cards, chart, and simulation metrics table."""
    summary: dict[str, Any] = res.get("summary", {})
    ts_rows: list[dict[str, Any]] = res.get("timeseries", [])
    warnings: list[str] = res.get("warnings", [])
    seg_summary: dict[str, Any] = (seg_res or {}).get("summary", {})
    seg_ts_rows: list[dict[str, Any]] = (seg_res or {}).get("timeseries", [])

    if excluded_scrips:
        st.caption(
            f"Simulating portfolio **excluding {len(excluded_scrips)} scrip(s)**: "
            f"`{', '.join(excluded_scrips)}` · Remaining active scrips: **{len(res.get('included_symbols', []))}**"
        )

    alpha_twr = summary.get("alpha_twr_pct")
    alpha_xirr = summary.get("alpha_xirr_pct")
    render_kpi_grid(
        [
            {
                "label": "Portfolio TWR",
                "value": format_pct(summary.get("portfolio_twr_pct")),
                "sub": f"XIRR: {format_xirr(summary.get('portfolio_xirr'))}",
                "tone": "pos" if (summary.get("portfolio_twr_pct") or 0) > 0 else ("neg" if (summary.get("portfolio_twr_pct") or 0) < 0 else "neu"),
            },
            {
                "label": summary.get("benchmark_label", bench_key),
                "value": format_pct(summary.get("benchmark_twr_pct")),
                "sub": f"XIRR: {format_xirr(summary.get('benchmark_xirr'))}",
                "tone": "neu",
            },
            {
                "label": "Alpha (TWR)",
                "value": format_pct(alpha_twr),
                "sub": f"XIRR Alpha: {format_pct(alpha_xirr)}",
                "tone": "pos" if (alpha_twr or 0) > 0 else ("neg" if (alpha_twr or 0) < 0 else "neu"),
            },
            {
                "label": "Ending Value",
                "value": format_inr(summary.get("portfolio_end_value")),
                "sub": f"Matched Bench: {format_inr(summary.get('benchmark_matched_value'))}",
                "tone": "neu",
            },
        ],
        cols=4,
    )

    if warnings:
        with st.expander(f"Simulation Notes ({len(warnings)})", expanded=False):
            for w in warnings:
                st.caption(f"• {w}")

    if not ts_rows:
        st.warning("No equity timeseries points returned for the selected date window and symbols.")
        return

    df = pd.DataFrame(ts_rows)
    df["date"] = pd.to_datetime(df["date"])
    seg_df = pd.DataFrame(seg_ts_rows) if seg_ts_rows else pd.DataFrame()
    if not seg_df.empty:
        seg_df["date"] = pd.to_datetime(seg_df["date"])

    fig = go.Figure()
    if chart_mode == "Base 100":
        fig.add_trace(
            go.Scatter(
                x=df["date"],
                y=df["portfolio_index"],
                mode="lines",
                name=scope_label,
                line=dict(color=COLOR_PALETTE[0], width=2.8),
                customdata=df["portfolio_return_pct"],
                hovertemplate=f"{scope_label}: " + "%{y:.2f} (%{customdata:+.2f}%)<extra></extra>",
            )
        )
        if not seg_df.empty:
            fig.add_trace(
                go.Scatter(
                    x=seg_df["date"],
                    y=seg_df["portfolio_index"],
                    mode="lines",
                    name="Overall Portfolio (All)",
                    line=dict(color=COLOR_PALETTE[1], width=2.3, dash="longdash"),
                    customdata=seg_df["portfolio_return_pct"],
                    hovertemplate="Overall Portfolio: %{y:.2f} (%{customdata:+.2f}%)<extra></extra>",
                )
            )
        if df["benchmark_index"].notna().any():
            fig.add_trace(
                go.Scatter(
                    x=df["date"],
                    y=df["benchmark_index"],
                    mode="lines",
                    name=summary.get("benchmark_label", bench_key),
                    line=dict(color=COLOR_PALETTE[2], width=2.2, dash="dot"),
                    customdata=df["benchmark_return_pct"],
                    hovertemplate=f"{summary.get('benchmark_label', bench_key)}: "
                    "%{y:.2f} (%{customdata:+.2f}%)<extra></extra>",
                )
            )
        if "secondary_benchmark_index" in df.columns and df["secondary_benchmark_index"].notna().any():
            sec_lbl = summary.get("secondary_benchmark_label") or sec_bench_key
            fig.add_trace(
                go.Scatter(
                    x=df["date"],
                    y=df["secondary_benchmark_index"],
                    mode="lines",
                    name=sec_lbl,
                    line=dict(color="#94A3B8", width=1.9, dash="dash"),
                    customdata=df["secondary_benchmark_return_pct"],
                    hovertemplate="%{fullData.name}: %{y:.2f} (%{customdata:+.2f}%)<extra></extra>",
                )
            )
        fig.add_hline(y=100.0, line_dash="dash", line_color="rgba(148,163,184,0.45)")
        style_plotly_fig(
            fig,
            title=f"Normalized Performance (Base 100) · {summary.get('start_date')} to {summary.get('end_date')}",
            height=430,
        )
        fig.update_yaxes(title_text="Index (Base = 100)")
    else:
        fig.add_trace(
            go.Scatter(
                x=df["date"],
                y=df["portfolio_value"],
                mode="lines",
                name=f"{scope_label} (₹)",
                line=dict(color=COLOR_PALETTE[0], width=2.8),
                hovertemplate=f"{scope_label}: ₹" + "%{y:,.0f}<extra></extra>",
            )
        )
        if not seg_df.empty:
            fig.add_trace(
                go.Scatter(
                    x=seg_df["date"],
                    y=seg_df["portfolio_value"],
                    mode="lines",
                    name="Overall Portfolio (₹)",
                    line=dict(color=COLOR_PALETTE[1], width=2.3, dash="longdash"),
                    hovertemplate="Overall Portfolio: ₹%{y:,.0f}<extra></extra>",
                )
            )
        if df["benchmark_value"].notna().any():
            fig.add_trace(
                go.Scatter(
                    x=df["date"],
                    y=df["benchmark_value"],
                    mode="lines",
                    name=f"Matched {summary.get('benchmark_label', bench_key)} (₹)",
                    line=dict(color=COLOR_PALETTE[2], width=2.2, dash="dot"),
                    hovertemplate="Benchmark Matched: ₹%{y:,.0f}<extra></extra>",
                )
            )
        if "net_invested" in df.columns and df["net_invested"].notna().any():
            fig.add_trace(
                go.Scatter(
                    x=df["date"],
                    y=df["net_invested"],
                    mode="lines",
                    name="Net Invested (₹)",
                    line=dict(color="#94A3B8", width=1.6, dash="dash"),
                    hovertemplate="Net Invested: ₹%{y:,.0f}<extra></extra>",
                )
            )
        style_plotly_fig(
            fig,
            title=f"Portfolio Value vs. Cashflow-Matched Benchmark (₹) · {summary.get('start_date')} to {summary.get('end_date')}",
            height=430,
        )
        fig.update_yaxes(title_text="Value (₹)")

    st.plotly_chart(fig, width="stretch")

    with st.expander("Detailed Simulation Metrics", expanded=not seg_df.empty):
        comp_rows = [
            {
                "Metric": "Time-Weighted Return (TWR)",
                scope_label: format_pct(summary.get("portfolio_twr_pct")),
                **({"Overall Portfolio": format_pct(seg_summary.get("portfolio_twr_pct"))} if not seg_df.empty else {}),
                "Benchmark": format_pct(summary.get("benchmark_twr_pct")),
                "Alpha": format_pct(summary.get("alpha_twr_pct")),
            },
            {
                "Metric": "Annualized XIRR",
                scope_label: format_xirr(summary.get("portfolio_xirr")),
                **({"Overall Portfolio": format_xirr(seg_summary.get("portfolio_xirr"))} if not seg_df.empty else {}),
                "Benchmark": format_xirr(summary.get("benchmark_xirr")),
                "Alpha": format_pct(summary.get("alpha_xirr_pct")),
            },
            {
                "Metric": "Simple Return",
                scope_label: format_pct(summary.get("portfolio_simple_return_pct")),
                **({"Overall Portfolio": format_pct(seg_summary.get("portfolio_simple_return_pct"))} if not seg_df.empty else {}),
                "Benchmark": format_pct(summary.get("benchmark_simple_return_pct")),
                "Alpha": "—",
            },
            {
                "Metric": "Ending Value",
                scope_label: format_inr(summary.get("portfolio_end_value")),
                **({"Overall Portfolio": format_inr(seg_summary.get("portfolio_end_value"))} if not seg_df.empty else {}),
                "Benchmark": format_inr(summary.get("benchmark_matched_value")),
                "Alpha": format_inr(
                    (summary.get("portfolio_end_value") or 0)
                    - (summary.get("benchmark_matched_value") or 0),
                    signed=True,
                )
                if summary.get("benchmark_matched_value") is not None
                else "—",
            },
        ]
        st.dataframe(pd.DataFrame(comp_rows), width="stretch", hide_index=True)
        if res.get("excluded_symbols"):
            st.caption(f"Excluded symbols: {', '.join(res['excluded_symbols'])}")


def render_benchmark_tab(selection: SidebarSelection) -> None:
    """Render the Benchmark & Simulator tab."""
    st.subheader("Benchmark Comparison & What-If Scrip Simulator")
    if selection.account_id is not None:
        st.caption(
            f"Note: Benchmark replay runs across all equity accounts for **{selection.owner_label}**."
        )

    db_path = selection.db_path
    version = get_data_version(db_path)
    meta = get_cached_tab_metadata(
        owner=selection.owner,
        account_id=selection.account_id,
        db_path_str=str(db_path),
        version=version,
    )
    eq_holdings = meta["eq_holdings"]
    mf_holdings = meta["mf_holdings"]
    all_symbols = meta["all_symbols"]
    advisors_present = meta["advisors_present"]

    if not all_symbols and not mf_holdings:
        st.info(
            "No holdings or transactions found yet for this owner. "
            "Upload a 5paisa tradebook/holdings file or add manual trades in **Data** "
            "to run benchmark simulations."
        )
        return

    # Calm single-row primary controls + clean 'More Filters' popover
    benchmark_keys = list(BENCHMARKS.keys())
    default_idx = benchmark_keys.index("NIFTY_MIDCAP_150") if "NIFTY_MIDCAP_150" in benchmark_keys else 0
    sec_options = ["NONE"] + benchmark_keys
    default_sec_idx = sec_options.index("NIFTY_50") if "NIFTY_50" in sec_options else 0

    scope_options: list[tuple[str, str, str | None, str | None, bool]] = [
        ("OVERALL", "Overall Portfolio (All)", None, None, True),
        ("INDIA_ALL", "Region: India (Direct + MFs)", "India", None, True),
        ("INDIA_EQ", "Region: India (Direct Stocks Only)", "India", None, False),
        ("FOREIGN", "Region: Foreign / US (All)", "Foreign", None, True),
    ]
    for adv in advisors_present:
        scope_options.append((f"ADV:{adv}", f"Advisory: {adv}", None, adv, False))

    c1, c2, c3, c4, c5 = st.columns([1.35, 0.85, 1.45, 0.9, 1.1], vertical_alignment="bottom")
    with c1:
        bench_key = st.selectbox(
            "Benchmark",
            options=benchmark_keys,
            index=default_idx,
            format_func=lambda k: BENCHMARKS[k]["label"],
            key="bench_select",
        )
    with c2:
        preset = st.selectbox(
            "Window",
            options=["1M", "3M", "6M", "YTD", "1Y", "All", "Custom"],
            index=4,
            key="bench_preset",
        )
    with c3:
        selected_scope = st.selectbox(
            "Scope",
            options=scope_options,
            index=0,
            format_func=lambda opt: opt[1],
            key="bench_segment_select",
            help="Pick Overall Portfolio (Equities + ETFs + MFs) or isolate India, Foreign, or an Advisory sleeve.",
        )
    with c4:
        chart_mode = st.selectbox(
            "Scale",
            options=["Base 100", "₹ Value"],
            index=0,
            key="bench_chart_mode",
        )
    scope_code, scope_label, scope_region, scope_adv, scope_inc_mf = selected_scope
    with c5:
        with st.popover("More Filters", width="stretch"):
            sec_bench_key = st.selectbox(
                "Secondary Benchmark",
                options=sec_options,
                index=default_sec_idx,
                format_func=lambda k: "None" if k == "NONE" else BENCHMARKS[k]["label"],
                key="bench_sec_select",
            )
            excluded_scrips = st.multiselect(
                "Exclude Scrips",
                options=all_symbols,
                default=[],
                placeholder="Exclude stocks...",
                key="bench_exclude_scrips",
            )
            adjust_splits = st.checkbox(
                "Adjust tradebook quantities for stock splits",
                value=True,
                key="bench_adjust_splits",
            )
            overlay_overall = False
            if scope_code != "OVERALL":
                overlay_overall = st.checkbox(
                    "Overlay Overall Portfolio line",
                    value=False,
                    key="bench_overlay_overall",
                )

    today = date.today()
    custom_start = today - timedelta(days=365)
    custom_end = today
    if preset == "Custom":
        dc1, dc2, _ = st.columns([1, 1, 2], vertical_alignment="bottom")
        with dc1:
            custom_start = st.date_input(
                "Start Date",
                value=today - timedelta(days=180),
                max_value=today,
                key="bench_custom_start",
            )
        with dc2:
            custom_end = st.date_input(
                "End Date",
                value=today,
                max_value=today,
                key="bench_custom_end",
            )

    if preset == "Custom" and custom_start > custom_end:
        st.warning("Start Date must be on or before End Date.")
        return

    start_iso, end_iso = _resolve_date_window(preset, custom_start, custom_end)
    sec_arg = None if sec_bench_key == "NONE" else sec_bench_key
    excl_tuple = tuple(sorted(excluded_scrips))
    pending_bg_keys: list[tuple[Any, ...]] = []

    comb_bg_key = (
        "comb", selection.owner, bench_key, sec_arg, start_iso, end_iso,
        excl_tuple, adjust_splits, str(db_path), version, scope_region, scope_adv, scope_inc_mf,
    )
    res, res_err, res_running = request_or_peek_bg_task(
        comb_bg_key,
        lambda: compare_combined_portfolio_vs_benchmark(
            owner=selection.owner,
            benchmark_key=bench_key,
            secondary_benchmark_key=sec_arg,
            start_date=start_iso,
            end_date=end_iso,
            exclude_symbols=list(excl_tuple),
            adjust_for_splits=adjust_splits,
            region=scope_region,
            advisory_source=scope_adv,
            include_mf=scope_inc_mf,
            db_path=db_path,
        ),
        quick_wait=0.35,
    )
    seg_res: dict[str, Any] | None = None
    seg_running = False
    if overlay_overall and scope_code != "OVERALL":
        # Reuse warmed NIFTY_50 secondary key so toggling overlay hits cache instead of recomputing
        seg_sec_key = "NIFTY_50" if bench_key != "NIFTY_50" else None
        seg_bg_key = (
            "comb", selection.owner, bench_key, seg_sec_key, start_iso, end_iso,
            excl_tuple, adjust_splits, str(db_path), version, None, None, True,
        )
        seg_res, seg_err, seg_running = request_or_peek_bg_task(
            seg_bg_key,
            lambda: compare_combined_portfolio_vs_benchmark(
                owner=selection.owner,
                benchmark_key=bench_key,
                secondary_benchmark_key=seg_sec_key,
                start_date=start_iso,
                end_date=end_iso,
                exclude_symbols=list(excl_tuple),
                adjust_for_splits=adjust_splits,
                region=None,
                advisory_source=None,
                include_mf=True,
                db_path=db_path,
            ),
            quick_wait=0.35,
        )
        if seg_running:
            pending_bg_keys.append(seg_bg_key)
        elif seg_err:
            st.caption(f"Overall overlay unavailable: {seg_err}")

    if res_running:
        pending_bg_keys.append(comb_bg_key)
        st.info("Computing portfolio replay & benchmark prices in background — lower charts remain active.")
    elif res_err or res is None:
        st.warning(f"Benchmark calculation failed ({res_err or 'unknown error'}). Try again or switch date window.")
    else:
        _render_section1_results(
            res=res,
            seg_res=seg_res,
            bench_key=bench_key,
            sec_bench_key=sec_bench_key,
            scope_label=scope_label,
            excluded_scrips=excluded_scrips,
            chart_mode=chart_mode,
        )

    # Mutual Funds vs Benchmark Section (isolated @st.fragment)
    if mf_holdings:
        st.divider()

        def _sec2_body() -> bool:
            st.subheader("Mutual Funds vs. Benchmark")
            mf_options: list[tuple[str, str]] = [("ALL", "All Mutual Funds (Combined)")]
            seen_mf: set[str] = set()
            for m in mf_holdings:
                code = str(m.get("amfi_code", "")).strip()
                sname = str(m.get("scheme_name", "")).strip()
                key = code or sname
                if key and key not in seen_mf:
                    seen_mf.add(key)
                    label = f"{sname} ({code})" if code else sname
                    mf_options.append((key, label))
            mf_options.append(("NONE", "Hide Mutual Fund Comparison"))

            c_sel, c_win, c_mode = st.columns([2.0, 1.15, 1.45], vertical_alignment="bottom")
            with c_sel:
                mf_choice = st.selectbox(
                    "Select Mutual Fund",
                    options=mf_options,
                    index=0,
                    format_func=lambda item: item[1],
                    key="bench_mf_select",
                )
            with c_win:
                mf_win = st.segmented_control(
                    "Window",
                    options=["1M", "6M", "1Y", "3Y"],
                    default="1Y",
                    key="bench_mf_win",
                ) or "1Y"
            with c_mode:
                mf_mode_label = st.segmented_control(
                    "Replay Mode",
                    options=["Actual (incl. sold)", "Backcast Holdings"],
                    default="Actual (incl. sold)",
                    key="bench_mf_mode",
                    help=(
                        "Actual replays BUY/SELL transactions (keeping redeemed funds like WhiteOak "
                        "during the period you held them). Backcast Holdings replays today's units backward."
                    ),
                ) or "Actual (incl. sold)"
            mf_mode = "transactions" if "Actual" in mf_mode_label else "holdings"
            mf_key, mf_label = mf_choice
            if mf_key == "NONE":
                return False
            mf_short = short_scheme_name(mf_label, max_len=30) if mf_key != "ALL" else mf_label

            mf_days_map = {"1M": 30, "6M": 182, "1Y": 365, "3Y": 365 * 3}
            today_dt = date.today()
            s_end_iso = today_dt.isoformat()
            s_start_iso = (today_dt - timedelta(days=mf_days_map.get(mf_win, 365))).isoformat()
            is_short_win = mf_days_map.get(mf_win, 365) < 90

            mf_bg_key = ("mf", selection.owner, bench_key, s_start_iso, s_end_iso, mf_key, mf_mode, str(db_path), version)
            mf_res, mf_err, mf_running = request_or_peek_bg_task(
                mf_bg_key,
                lambda: compare_mf_vs_benchmark(
                    owner=selection.owner,
                    benchmark_key=bench_key,
                    start_date=s_start_iso,
                    end_date=s_end_iso,
                    scheme_filter=mf_key,
                    db_path=db_path,
                    mode=mf_mode,
                ),
                quick_wait=0.35,
            )
            if mf_running:
                st.info("Fetching AMFI historical NAVs & MF benchmark replay in background...")
                return True
            if mf_err or mf_res is None:
                st.warning(f"MF benchmark failed ({mf_err or 'unknown error'}).")
                return False

            mf_sum = mf_res.get("summary", {})
            mf_ts = mf_res.get("timeseries", [])
            mf_warns = mf_res.get("warnings", [])

            if is_short_win:
                mf_sub_xirr = f"Simple: {format_pct(mf_sum.get('portfolio_simple_return_pct'))} ({mf_win})"
                bm_sub_xirr = f"Simple: {format_pct(mf_sum.get('benchmark_simple_return_pct'))} ({mf_win})"
            else:
                mf_sub_xirr = f"XIRR: {format_xirr(mf_sum.get('portfolio_xirr'))}"
                if mf_sum.get("xirr_caution"):
                    mf_sub_xirr = f"Simple: {format_pct(mf_sum.get('portfolio_simple_return_pct'))} (switched)"
                bm_sub_xirr = f"XIRR: {format_xirr(mf_sum.get('benchmark_xirr'))}"
            mf_end_sub = f"Bench: {format_inr(mf_sum.get('benchmark_matched_value'))}"
            if mf_sum.get("total_gain_inr") is not None:
                mf_end_sub = f"Gain: {format_inr(mf_sum.get('total_gain_inr'), signed=True)} · Bench: {format_inr(mf_sum.get('benchmark_matched_value'))}"

            render_kpi_grid(
                [
                    {
                        "label": f"MF Return ({mf_win} TWR)",
                        "value": format_pct(mf_sum.get("portfolio_twr_pct")),
                        "sub": mf_sub_xirr,
                        "tone": "pos" if (mf_sum.get("portfolio_twr_pct") or 0) > 0 else ("neg" if (mf_sum.get("portfolio_twr_pct") or 0) < 0 else "neu"),
                    },
                    {
                        "label": f"{mf_sum.get('benchmark_label', bench_key)}",
                        "value": format_pct(mf_sum.get("benchmark_twr_pct")),
                        "sub": bm_sub_xirr,
                        "tone": "neu",
                    },
                    {
                        "label": "MF Alpha (TWR)",
                        "value": format_pct(mf_sum.get("alpha_twr_pct")),
                        "sub": "vs Benchmark",
                        "tone": "pos" if (mf_sum.get("alpha_twr_pct") or 0) > 0 else ("neg" if (mf_sum.get("alpha_twr_pct") or 0) < 0 else "neu"),
                    },
                    {
                        "label": "MF End Value",
                        "value": format_inr(mf_sum.get("portfolio_end_value")),
                        "sub": mf_end_sub,
                        "tone": "neu",
                    },
                ],
                cols=4,
            )

            if mf_sum.get("xirr_caution"):
                st.caption(f"ℹ️ {mf_sum['xirr_caution']}")
            if mf_warns:
                for w in mf_warns:
                    st.caption(f"• {w}")

            if mf_ts:
                mf_df = pd.DataFrame(mf_ts)
                mf_df["date"] = pd.to_datetime(mf_df["date"])
                fig_mf = go.Figure()
                if chart_mode == "Base 100":
                    fig_mf.add_trace(
                        go.Scatter(
                            x=mf_df["date"],
                            y=mf_df["portfolio_index"],
                            mode="lines",
                            name=mf_short,
                            line=dict(color=COLOR_PALETTE[3], width=2.8),
                            customdata=mf_df["portfolio_return_pct"],
                            hovertemplate="%{fullData.name}: %{y:.2f} (%{customdata:+.2f}%)<extra></extra>",
                        )
                    )
                    if mf_df["benchmark_index"].notna().any():
                        fig_mf.add_trace(
                            go.Scatter(
                                x=mf_df["date"],
                                y=mf_df["benchmark_index"],
                                mode="lines",
                                name=mf_sum.get("benchmark_label", bench_key),
                                line=dict(color=COLOR_PALETTE[2], width=2.2, dash="dot"),
                                customdata=mf_df["benchmark_return_pct"],
                                hovertemplate="%{fullData.name}: %{y:.2f} (%{customdata:+.2f}%)<extra></extra>",
                            )
                        )
                    fig_mf.add_hline(y=100.0, line_dash="dash", line_color="rgba(148,163,184,0.45)")
                    style_plotly_fig(
                        fig_mf,
                        title=f"Mutual Fund Performance (Base 100) · {mf_sum.get('start_date')} to {mf_sum.get('end_date')}",
                        height=400,
                    )
                    fig_mf.update_yaxes(title_text="Index (Base = 100)")
                else:
                    fig_mf.add_trace(
                        go.Scatter(
                            x=mf_df["date"],
                            y=mf_df["portfolio_value"],
                            mode="lines",
                            name=f"{mf_short} (₹)",
                            line=dict(color=COLOR_PALETTE[3], width=2.8),
                            hovertemplate="%{fullData.name}: ₹%{y:,.0f}<extra></extra>",
                        )
                    )
                    if mf_df["benchmark_value"].notna().any():
                        fig_mf.add_trace(
                            go.Scatter(
                                x=mf_df["date"],
                                y=mf_df["benchmark_value"],
                                mode="lines",
                                name=f"Matched {mf_sum.get('benchmark_label', bench_key)} (₹)",
                                line=dict(color=COLOR_PALETTE[2], width=2.2, dash="dot"),
                                hovertemplate="Benchmark Matched: ₹%{y:,.0f}<extra></extra>",
                            )
                        )
                    style_plotly_fig(
                        fig_mf,
                        title=f"Mutual Fund Value vs. Matched Benchmark (₹) · {mf_sum.get('start_date')} to {mf_sum.get('end_date')}",
                        height=380,
                    )
                    fig_mf.update_yaxes(title_text="Value (₹)")
                st.plotly_chart(fig_mf, width="stretch")
            else:
                st.info("No historical NAV points found for the selected mutual fund and date range.")
            return False

        _run_section_with_live_poll("_poll_mf_bench", _sec2_body)

        st.divider()

        def _sec3_body() -> bool:
            st.subheader("All Mutual Funds vs. Category Median & Nifty Indices")
            c_win, c_mode, _ = st.columns([1.25, 1.55, 1.2], vertical_alignment="center")
            with c_win:
                peer_win = st.segmented_control(
                    "MF Comparison Window",
                    options=["1M", "6M", "1Y", "3Y"],
                    default="1Y",
                    key="mf_peer_win",
                    label_visibility="collapsed",
                ) or "1Y"
            with c_mode:
                peer_chart_mode = st.segmented_control(
                    "MF Chart Style",
                    options=["Bar + Benchmarks", "NAV Curves"],
                    default="Bar + Benchmarks",
                    key="mf_peer_chart_mode",
                    label_visibility="collapsed",
                ) or "Bar + Benchmarks"

            peer_bg_key = ("mf_peer", selection.owner, peer_win, str(db_path), version)
            peer_res, peer_err, peer_running = request_or_peek_bg_task(
                peer_bg_key,
                lambda: build_mf_peer_comparison(
                    owner=selection.owner,
                    window=peer_win,
                    db_path=db_path,
                ),
                quick_wait=0.35,
            )
            if peer_running:
                st.info("Loading AMFI NAVs & Nifty index series in background...")
                return True
            if peer_err or peer_res is None:
                st.warning(f"MF peer comparison failed ({peer_err or 'unknown error'}).")
                return False

            peer_traces = peer_res.get("traces", [])
            peer_board = peer_res.get("scoreboard", [])

            if peer_chart_mode == "Bar + Benchmarks" and peer_traces:
                bar_rows: list[dict[str, Any]] = []
                bench_vals: dict[str, float] = {}
                board_lookup = {str(r.get("name", "")): r for r in peer_board}
                for tr in peer_traces:
                    tname = str(tr.get("name", ""))
                    raw_last = tr["returns"][-1] if tr.get("returns") else None
                    try:
                        raw_end_ret = float(raw_last) if (raw_last is not None and not pd.isna(raw_last)) else None
                    except (TypeError, ValueError):
                        raw_end_ret = None
                    if raw_end_ret is None or not math.isfinite(raw_end_ret):
                        continue
                    # Annualize 3Y cumulative returns to CAGR so bars match cat_median_3y_pct (annualized)
                    is_partial = " (since " in tname
                    if peer_win == "3Y" and tr.get("dates") and len(tr["dates"]) >= 2 and raw_end_ret > -99.9:
                        try:
                            d0 = pd.to_datetime(tr["dates"][0])
                            d1 = pd.to_datetime(tr["dates"][-1])
                            yrs = max((d1 - d0).days / 365.25, 1.0 / 12.0)
                            end_ret = (((1.0 + raw_end_ret / 100.0) ** (1.0 / yrs)) - 1.0) * 100.0 if yrs >= 1.0 else raw_end_ret
                        except Exception:
                            end_ret = raw_end_ret
                    else:
                        end_ret = raw_end_ret
                    if tr.get("is_benchmark"):
                        bench_vals[tname] = end_ret
                    else:
                        base_name = tname.split(" (since ")[0]
                        b_row = board_lookup.get(base_name, {})
                        if peer_win == "1M":
                            cat_med = b_row.get("cat_median_1m_pct") if not is_partial else None
                        elif peer_win == "6M":
                            cat_med = b_row.get("cat_median_6m_pct") if not is_partial else None
                        elif peer_win == "1Y":
                            cat_med = b_row.get("cat_median_1y_pct")
                        else:
                            cat_med = b_row.get("cat_median_3y_pct") if not is_partial else None
                        bar_rows.append({"name": tname, "ret": end_ret, "cat_med": cat_med})

                bar_rows.sort(key=lambda r: r["ret"])
                if bar_rows:
                    y_names = [r["name"] for r in bar_rows]
                    x_rets = [r["ret"] for r in bar_rows]
                    colors = [GAIN_COLOR if v >= 0 else LOSS_COLOR for v in x_rets]
                    fig_bar = go.Figure()
                    fig_bar.add_trace(
                        go.Bar(
                            y=y_names,
                            x=x_rets,
                            orientation="h",
                            name="Fund Return",
                            marker_color=colors,
                            text=[f" {v:+.1f}%" for v in x_rets],
                            textposition="outside",
                            hovertemplate="%{y}: %{x:+.2f}%<extra></extra>",
                        )
                    )
                    med_x = [r["cat_med"] for r in bar_rows if r["cat_med"] is not None]
                    med_y = [r["name"] for r in bar_rows if r["cat_med"] is not None]
                    if med_x:
                        fig_bar.add_trace(
                            go.Scatter(
                                x=med_x,
                                y=med_y,
                                mode="markers",
                                name="Category Median",
                                marker=dict(symbol="line-ns", size=14, color="#D97706", line=dict(width=3, color="#D97706")),
                                hovertemplate="%{y} Cat. Median: %{x:+.2f}%<extra></extra>",
                            )
                        )

                    vline_cfg = {
                        "Nifty 50": ("#64748B", "dash"),
                        "Nifty 500": ("#0EA5E9", "dash"),
                        "Nifty Midcap 150": ("#D97706", "dot"),
                        "Nifty Smallcap 250": ("#DC2626", "dashdot"),
                    }
                    for b_name, b_ret in bench_vals.items():
                        b_col, b_dash = vline_cfg.get(b_name, ("#64748B", "dash"))
                        fig_bar.add_vline(x=b_ret, line_dash=b_dash, line_width=1.8, line_color=b_col)
                        fig_bar.add_trace(
                            go.Scatter(
                                x=[None],
                                y=[None],
                                mode="lines",
                                name=f"{b_name} ({b_ret:+.1f}%)",
                                line=dict(color=b_col, width=2.0, dash=b_dash),
                                hoverinfo="skip",
                            )
                        )

                    all_x = x_rets + list(bench_vals.values()) + (med_x or [0.0])
                    x_min = min(0.0, min(all_x)) * 1.18 - 2.0
                    x_max = max(0.0, max(all_x)) * 1.22 + 3.0
                    style_plotly_fig(
                        fig_bar,
                        title=f"{peer_win} Peer Returns vs. Benchmarks",
                        height=max(360, len(y_names) * 44 + 120),
                        hovermode="closest",
                    )
                    fig_bar.update_xaxes(
                        title_text=f"{peer_win} {'CAGR' if peer_win == '3Y' else 'Return'} (%)",
                        range=[x_min, x_max],
                        zeroline=True,
                        zerolinecolor="rgba(148, 163, 184, 0.65)",
                    )
                    st.plotly_chart(fig_bar, width="stretch")

            elif peer_traces:
                mf_trace_names = [str(t["name"]) for t in peer_traces if not t.get("is_benchmark")]
                bench_trace_names = [str(t["name"]) for t in peer_traces if t.get("is_benchmark")]
                default_picks = mf_trace_names[:3] + [b for b in ("Nifty 500", "Nifty Midcap 150") if b in bench_trace_names]
                picked = st.multiselect(
                    "Pick Funds & Indices to Plot (keep 3–5 for clarity)",
                    options=mf_trace_names + bench_trace_names,
                    default=default_picks,
                    key="mf_peer_line_picks",
                )
                if not picked:
                    st.info("Select at least one fund or benchmark index above to plot.")
                    return False
                fig_peer = go.Figure()
                bench_styles = {
                    "Nifty 50": ("#475569", "dash"),
                    "Nifty 500": ("#0EA5E9", "dash"),
                    "Nifty Midcap 150": ("#D97706", "dot"),
                    "Nifty Smallcap 250": ("#DC2626", "dashdot"),
                }
                mf_idx = 0
                for tr in peer_traces:
                    tname = str(tr.get("name", ""))
                    if tname not in picked:
                        continue
                    is_b = bool(tr.get("is_benchmark"))
                    if is_b:
                        color, dash = bench_styles.get(tname, ("#64748B", "dash"))
                        line_cfg = dict(color=color, width=2.0, dash=dash)
                    else:
                        color = COLOR_PALETTE[mf_idx % len(COLOR_PALETTE)]
                        mf_idx += 1
                        line_cfg = dict(color=color, width=2.6)
                    fig_peer.add_trace(
                        go.Scatter(
                            x=pd.to_datetime(tr["dates"]),
                            y=tr["values"],
                            mode="lines",
                            name=tname,
                            line=line_cfg,
                            customdata=tr["returns"],
                            hovertemplate=f"{tname}: " + "%{y:.2f} (%{customdata:+.2f}%)<extra></extra>",
                        )
                    )
                fig_peer.add_hline(y=100.0, line_dash="dash", line_color="rgba(148,163,184,0.45)")
                style_plotly_fig(
                    fig_peer,
                    title=f"NAV & Index Comparison ({peer_win}, Base 100) · {peer_res.get('start_date')} to {peer_res.get('end_date')}",
                    height=420,
                )
                fig_peer.update_yaxes(title_text="Normalized Value (Base = 100)")
                st.plotly_chart(fig_peer, width="stretch")

            b_srcs = peer_res.get("benchmark_sources") or {}
            if b_srcs:
                fallback_names = [k for k, v in b_srcs.items() if "PRI" in str(v)]
                if fallback_names:
                    st.caption(f"• Note: AMFI Direct-Growth Index Funds (TRI) used where available; Yahoo PRI fallback for {', '.join(fallback_names)}.")
                else:
                    st.caption("• Note: Benchmarks use real AMFI Direct-Growth Index Funds (TRI proxy including reinvested dividends).")

            if peer_board:
                board_df = pd.DataFrame(peer_board)
                extra_win_cols = []
                if peer_win == "1M":
                    extra_win_cols = ["ret_1m_pct", "cat_median_1m_pct"]
                elif peer_win == "6M":
                    extra_win_cols = ["ret_6m_pct", "cat_median_6m_pct"]
                show_cols = [
                    "name", "type", "since_date",
                    *extra_win_cols,
                    "ret_1y_pct", "cat_median_1y_pct", "alpha_vs_cat_1y",
                    "cagr_3y_pct", "cat_median_3y_pct", "alpha_vs_nifty50_1y",
                ]
                st.dataframe(
                    board_df[[c for c in show_cols if c in board_df.columns]],
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "name": "Fund / Index",
                        "type": "Category",
                        "since_date": "Data Since",
                        "ret_1m_pct": st.column_config.NumberColumn("1M Return %", format="%.2f%%"),
                        "cat_median_1m_pct": st.column_config.NumberColumn("Cat. Med 1M", format="%.2f%%"),
                        "ret_6m_pct": st.column_config.NumberColumn("6M Return %", format="%.2f%%"),
                        "cat_median_6m_pct": st.column_config.NumberColumn("Cat. Med 6M", format="%.2f%%"),
                        "ret_1y_pct": st.column_config.NumberColumn("1Y Return %", format="%.2f%%"),
                        "cat_median_1y_pct": st.column_config.NumberColumn("Cat. Med 1Y", format="%.2f%%"),
                        "alpha_vs_cat_1y": st.column_config.NumberColumn("Alpha vs Cat 1Y", format="%+.2f%%"),
                        "cagr_3y_pct": st.column_config.NumberColumn("3Y CAGR %", format="%.2f%%"),
                        "cat_median_3y_pct": st.column_config.NumberColumn("Cat. Med 3Y", format="%.2f%%"),
                        "alpha_vs_nifty50_1y": st.column_config.NumberColumn("1Y Alpha vs Nifty 50", format="%+.2f%%"),
                    },
                )
            return False

        _run_section_with_live_poll("_poll_mf_peer", _sec3_body)

    # ── SECTION 4: Rolling Returns & Underwater Drawdown Lab ──
    st.divider()

    def _sec4_rolling_lab() -> bool:
        st.subheader("Rolling Returns & Drawdown Lab")
        st.caption(
            "Eliminates starting-point luck by computing every daily rolling window and peak-to-trough drawdown. "
            "Works on any held MF or any external AMFI code."
        )
        lab_mf_opts: list[tuple[str, str]] = []
        seen_codes: set[str] = set()
        for m in mf_holdings:
            code = str(m.get("amfi_code") or "").strip()
            sname = str(m.get("scheme_name") or "").strip()
            if code.isdigit() and code not in seen_codes:
                seen_codes.add(code)
                lab_mf_opts.append((code, f"{sname} ({code})"))
        if lab_mf_opts:
            lab_mf_opts.insert(0, ("__COMBINED_MF__", f"Combined MF Portfolio ({len(lab_mf_opts)} AMFI funds)"))

        l1, l2, l3, l4 = st.columns([2.1, 0.95, 1.25, 1.0], vertical_alignment="bottom")
        with l1:
            if lab_mf_opts:
                picked = st.selectbox(
                    "Held Mutual Fund",
                    options=lab_mf_opts,
                    format_func=lambda x: x[1],
                    key="roll_lab_mf_select",
                )
            else:
                picked = ("153738", "Capitalmind Flexi Cap (153738)")
        with l2:
            custom_amfi = st.text_input(
                "Or AMFI Code",
                value="",
                placeholder="e.g. 151753",
                key="roll_lab_amfi_override",
                help="Overrides the dropdown so you can inspect any external fund (e.g., Samco 151753, Nippon 153274).",
            ).strip()
        with l3:
            lab_bm = st.selectbox(
                "Benchmark",
                options=["NIFTY_500", "NIFTY_50", "NIFTY_MIDCAP_150", "NIFTY_SMALLCAP_250"],
                format_func=lambda k: BENCHMARKS.get(k, {}).get("label", k),
                key="roll_lab_bm_select",
            )
        with l4:
            win_lbl = st.segmented_control(
                "Window",
                options=["6M", "1Y", "3Y"],
                default="1Y",
                key="roll_lab_win",
            ) or "1Y"

        is_combined_mf = (not custom_amfi) and picked[0] == "__COMBINED_MF__"
        use_code = custom_amfi if custom_amfi else picked[0]
        use_name = (
            picked[1]
            if is_combined_mf
            else (f"AMFI {custom_amfi}" if custom_amfi else picked[1].rsplit(" (", 1)[0])
        )
        use_short = "Combined MF" if is_combined_mf else short_scheme_name(use_name, max_len=28)
        is_cagr_win = win_lbl == "3Y"

        if not is_combined_mf and not use_code.isdigit():
            st.warning("Enter a valid numeric AMFI scheme code (e.g., `151753`).")
            return False

        if is_combined_mf:
            lab_bg_key = ("roll_lab_combined_mf", selection.owner, selection.account_id, lab_bm, win_lbl, version)
            lab_res, lab_err, lab_running = request_or_peek_bg_task(
                lab_bg_key,
                lambda: build_combined_mf_rolling_drawdown_lab(
                    mf_holdings=mf_holdings,
                    benchmark_key=lab_bm,
                    window_label=win_lbl,
                ),
                quick_wait=0.35,
            )
        else:
            lab_bg_key = ("roll_lab", use_code, lab_bm, win_lbl, version)
            lab_res, lab_err, lab_running = request_or_peek_bg_task(
                lab_bg_key,
                lambda: build_rolling_drawdown_lab(
                    amfi_code=use_code,
                    scheme_name=use_name,
                    benchmark_key=lab_bm,
                    window_label=win_lbl,
                ),
                quick_wait=0.35,
            )
        if lab_running:
            st.info("Computing rolling returns & drawdown curves in background...")
            return True
        if lab_err or lab_res is None:
            st.warning(f"Could not load Rolling Lab data: {lab_err or 'unknown error'}.")
            return False

        f_res = lab_res["fund"]
        b_res = lab_res["benchmark"]
        cmp_stats = lab_res.get("comparison")
        cap_stats = lab_res.get("capture_ratios")
        cy_rows = lab_res.get("calendar_years") or []
        bm_source = str(lab_res.get("benchmark_source") or "TRI (AMFI Index Fund)")
        bm_start_dt = lab_res.get("benchmark_start_date")
        roll = f_res.get("rolling")
        b_roll = b_res.get("rolling")
        dd = f_res.get("drawdown")
        b_dd = b_res.get("drawdown")
        b_label = lab_res["benchmark_label"]

        if dd:
            if dd["max_dd_pct"] >= -1e-6:
                rec_sub = "No drawdown yet"
            elif dd.get("recovery_days") is not None:
                rec_sub = f"Recovered in {dd['recovery_days']}d (fall {dd.get('fall_days', 0)}d)"
            else:
                rec_sub = f"Now {dd.get('current_dd_pct', 0):.1f}% ({dd.get('days_underwater_now', 0)}d below peak)"
        else:
            rec_sub = "—"

        hurdle_pct = float(roll.get("hurdle_pct", 12.0)) if roll else 12.0
        hurdle_lbl = f">{hurdle_pct:g}% hit rate" + (" (~12% ann.)" if hurdle_pct < 12.0 else "")

        if roll:
            render_kpi_grid(
                [
                    {
                        "label": f"Median {win_lbl} Rolling",
                        "value": f"{roll['median_pct']:+.2f}%",
                        "sub": f"{roll['obs_count']} windows · P10 {roll.get('p10_pct', roll['min_pct']):+.1f}%",
                        "tone": "pos" if roll["median_pct"] > 0 else "neg",
                    },
                    {
                        "label": f"Min / Max {win_lbl}",
                        "value": f"{roll['min_pct']:+.1f}% / {roll['max_pct']:+.1f}%",
                        "sub": f"Mean {roll['mean_pct']:+.1f}% · Std {roll.get('std_pct', 0.0):.1f}%",
                        "tone": "neu",
                    },
                    {
                        "label": f"% Negative {win_lbl}",
                        "value": f"{roll['neg_pct']:.1f}%",
                        "sub": f"{hurdle_lbl}: {roll['gt_12_pct']:.1f}%",
                        "tone": "warn" if roll["neg_pct"] >= 25 else "pos",
                    },
                    {
                        "label": "Max Drawdown",
                        "value": f"{dd['max_dd_pct']:.2f}%" if dd else "—",
                        "sub": rec_sub,
                        "tone": "neg" if (dd and dd["max_dd_pct"] <= -20) else "neu",
                    },
                ],
                cols=4,
            )
        else:
            st.info(
                f"**{use_name}** has **{f_res.get('span_years', 0):.2f} yrs** of history "
                f"({f_res.get('start_date')} → {f_res.get('end_date')}) — needs ≥{win_lbl} for rolling {win_lbl} returns. "
                "Showing underwater drawdown below."
            )

        # Crisp 1-line verdict strip (instant answer: how often did the fund beat the benchmark?)
        verdict_pills: list[str] = []
        if cmp_stats:
            bp = float(cmp_stats["beat_pct"])
            bp_tone = "ok" if bp >= 55.0 else ("warn" if bp >= 45.0 else "info")
            verdict_pills.append(
                f'<span class="attn-pill {bp_tone}">Beat {html.escape(b_label)} in <b>{bp:.1f}%</b> of {win_lbl} windows ({cmp_stats["overlap_count"]}d)</span>'
            )
            em = float(cmp_stats["excess_median_pct"])
            em_tone = "ok" if em > 0 else "warn"
            verdict_pills.append(
                f'<span class="attn-pill {em_tone}">Median Edge: <b>{em:+.2f}%</b></span>'
            )
        if dd and b_dd:
            verdict_pills.append(
                f'<span class="attn-pill info">Current DD: {dd.get("current_dd_pct", 0):.1f}% vs {html.escape(b_label)} {b_dd.get("current_dd_pct", 0):.1f}%</span>'
            )
        if cap_stats:
            up_c = cap_stats.get("up_capture_pct")
            dn_c = cap_stats.get("down_capture_pct")
            if up_c is not None or dn_c is not None:
                up_s = f"{up_c:.0f}%" if up_c is not None else "—"
                dn_s = f"{dn_c:.0f}%" if dn_c is not None else "—"
                cap_tone = "ok" if (up_c is not None and dn_c is not None and up_c > dn_c) else "info"
                verdict_pills.append(
                    f'<span class="attn-pill {cap_tone}">Capture ({cap_stats["months_used"]}m): Up <b>{up_s}</b> · Down <b>{dn_s}</b></span>'
                )
        if verdict_pills:
            st.markdown(f'<div class="attn-strip">{"".join(verdict_pills)}</div>', unsafe_allow_html=True)

        c_left, c_right = st.columns(2, gap="medium")
        with c_left:
            if roll:
                fig_r = go.Figure()
                fig_r.add_trace(
                    go.Scatter(
                        x=pd.to_datetime(roll["dates"]),
                        y=roll["values"],
                        mode="lines",
                        name=use_short,
                        line=dict(color=COLOR_PALETTE[0], width=2.4),
                        hovertemplate="%{fullData.name} · %{x|%d %b %Y}: %{y:+.2f}%<extra></extra>",
                    )
                )
                b_roll = b_res.get("rolling")
                if b_roll:
                    fig_r.add_trace(
                        go.Scatter(
                            x=pd.to_datetime(b_roll["dates"]),
                            y=b_roll["values"],
                            mode="lines",
                            name=b_label,
                            line=dict(color="#94A3B8", width=1.8, dash="dash"),
                            hovertemplate="%{fullData.name}: %{y:+.2f}%<extra></extra>",
                        )
                    )
                fig_r.add_hline(y=0.0, line_dash="dot", line_color="rgba(148,163,184,0.55)")
                style_plotly_fig(
                    fig_r,
                    title=f"Rolling {win_lbl} {'CAGR' if is_cagr_win else 'Return'} (%)",
                    height=370,
                )
                fig_r.update_xaxes(tickformat="%b '%y", nticks=4)
                fig_r.update_yaxes(title_text="%")
                st.plotly_chart(fig_r, width="stretch")
            else:
                st.caption(f"Switch window to **6M** / **1Y** or pick a fund with ≥{win_lbl} history to view rolling curves.")

        with c_right:
            if dd:
                fig_dd = go.Figure()
                fig_dd.add_trace(
                    go.Scatter(
                        x=pd.to_datetime(dd["dates"]),
                        y=dd["values"],
                        mode="lines",
                        fill="tozeroy",
                        fillcolor="rgba(220, 38, 38, 0.14)",
                        name=use_short,
                        line=dict(color=LOSS_COLOR, width=2.0),
                        hovertemplate="%{fullData.name} · %{x|%d %b %Y}: %{y:.2f}%<extra></extra>",
                    )
                )
                b_dd = b_res.get("drawdown")
                if b_dd:
                    fig_dd.add_trace(
                        go.Scatter(
                            x=pd.to_datetime(b_dd["dates"]),
                            y=b_dd["values"],
                            mode="lines",
                            name=b_label,
                            line=dict(color="#94A3B8", width=1.5, dash="dash"),
                            hovertemplate="%{fullData.name}: %{y:.2f}%<extra></extra>",
                        )
                    )
                style_plotly_fig(
                    fig_dd,
                    title="Underwater Drawdown (%)",
                    height=370,
                )
                fig_dd.update_xaxes(tickformat="%b '%y", nticks=4)
                fig_dd.update_yaxes(title_text="Drawdown %")
                st.plotly_chart(fig_dd, width="stretch")

        # Ultra-clean side-by-side Fund vs Benchmark scorecard (exact numbers, zero clutter)
        def _fmt_edge(val: float | None, suffix: str = "%", higher_is_better: bool = True) -> str:
            if val is None:
                return "—"
            good = val > 0.005 if higher_is_better else val < -0.005
            bad = val < -0.005 if higher_is_better else val > 0.005
            cls = "cmp-pos" if good else ("cmp-neg" if bad else "")
            return f'<span class="{cls}">{val:+.2f}{suffix}</span>' if suffix == "%" else (
                f'<span class="{cls}">{val:+.1f}{suffix}</span>' if "pts" in suffix else f'<span class="{cls}">{val:+.2f}</span>'
            )

        if dd:
            f_med = f"{roll['median_pct']:+.2f}%" if roll else "—"
            b_med = f"{b_roll['median_pct']:+.2f}%" if b_roll else "—"
            f_min = f"{roll['min_pct']:+.1f}%" if roll else "—"
            b_min = f"{b_roll['min_pct']:+.1f}%" if b_roll else "—"
            f_max = f"{roll['max_pct']:+.1f}%" if roll else "—"
            b_max = f"{b_roll['max_pct']:+.1f}%" if b_roll else "—"
            f_neg = f"{roll['neg_pct']:.1f}%" if roll else "—"
            b_neg = f"{b_roll['neg_pct']:.1f}%" if b_roll else "—"
            f_mdd = f"{dd['max_dd_pct']:.2f}%"
            b_mdd = f"{b_dd['max_dd_pct']:.2f}%" if b_dd else "—"
            f_ulc = f"{dd.get('ulcer_index', 0.0):.2f}"
            b_ulc = f"{b_dd.get('ulcer_index', 0.0):.2f}" if b_dd else "—"

            e_med = _fmt_edge(cmp_stats["excess_median_pct"]) if cmp_stats else (_fmt_edge(roll["median_pct"] - b_roll["median_pct"]) if (roll and b_roll) else "—")
            e_min = _fmt_edge(roll["min_pct"] - b_roll["min_pct"], "%") if (roll and b_roll) else "—"
            e_max = _fmt_edge(roll["max_pct"] - b_roll["max_pct"], "%") if (roll and b_roll) else "—"
            e_neg = _fmt_edge(roll["neg_pct"] - b_roll["neg_pct"], " pts", higher_is_better=False) if (roll and b_roll) else "—"
            e_mdd = _fmt_edge(dd["max_dd_pct"] - b_dd["max_dd_pct"], "%", higher_is_better=True) if b_dd else "—"
            e_ulc = _fmt_edge(float(dd.get("ulcer_index", 0.0)) - float(b_dd.get("ulcer_index", 0.0)), "", higher_is_better=False) if b_dd else "—"

            bm_row_html = (
                f"<tr><td>{html.escape(b_label)}</td><td>{b_med}</td><td>{b_min}</td><td>{b_max}</td><td>{b_neg}</td><td>{b_mdd}</td><td>{b_ulc}</td></tr>"
                f'<tr class="cmp-edge"><td>Edge (Fund − BM)</td><td>{e_med}</td><td>{e_min}</td><td>{e_max}</td><td>{e_neg}</td><td>{e_mdd}</td><td>{e_ulc}</td></tr>'
                if b_dd
                else ""
            )
            st.markdown(
                f'<div class="ui-card" style="padding:0.85rem 1.05rem;margin-top:0.25rem;">'
                f'<div class="ui-card-head" style="margin-bottom:0.2rem;">'
                f'<span class="ui-card-title">{html.escape(win_lbl)} Head-to-Head Scorecard</span>'
                f'<span class="ui-card-sub">Green = better · BM: {html.escape(bm_source)}</span>'
                f'</div>'
                f'<div class="cmp-wrap"><table class="cmp-table">'
                f'<thead><tr><th>Series</th><th>Median</th><th>Worst</th><th>Best</th><th>% Negative</th><th>Max Drop</th><th>Pain (Ulcer)</th></tr></thead>'
                f'<tbody>'
                f'<tr><td><b>{html.escape(use_short)}</b></td><td><b>{f_med}</b></td><td>{f_min}</td><td>{f_max}</td><td>{f_neg}</td><td>{f_mdd}</td><td>{f_ulc}</td></tr>'
                f'{bm_row_html}'
                f'</tbody></table></div></div>',
                unsafe_allow_html=True,
            )

            # Calendar-Year Returns Strip (shows consistency across cycles vs one lucky year)
            if cy_rows:
                cy_hdr = "".join(f"<th>{html.escape(str(c['label']))}</th>" for c in cy_rows)
                cy_f = "".join(
                    f"<td><b>{c['fund_ret_pct']:+.1f}%</b></td>" for c in cy_rows
                )
                has_cy_bm = any(c.get("bm_ret_pct") is not None for c in cy_rows)
                cy_b = "".join(
                    f"<td>{c['bm_ret_pct']:+.1f}%</td>" if c.get("bm_ret_pct") is not None else "<td>—</td>"
                    for c in cy_rows
                )
                cy_e = "".join(
                    f"<td>{_fmt_edge(c['excess_pct'], '%')}</td>" if c.get("excess_pct") is not None else "<td>—</td>"
                    for c in cy_rows
                )
                cy_bm_html = (
                    f"<tr><td>{html.escape(b_label)}</td>{cy_b}</tr>"
                    f'<tr class="cmp-edge"><td>Edge (Fund − BM)</td>{cy_e}</tr>'
                    if has_cy_bm
                    else ""
                )
                st.markdown(
                    f'<div class="ui-card" style="padding:0.85rem 1.05rem;margin-top:0.55rem;">'
                    f'<div class="ui-card-head" style="margin-bottom:0.2rem;">'
                    f'<span class="ui-card-title">Calendar-Year Returns (%)</span>'
                    f'<span class="ui-card-sub">* = partial launch year · aligns BM to same dates</span>'
                    f'</div>'
                    f'<div class="cmp-wrap"><table class="cmp-table">'
                    f'<thead><tr><th>Series</th>{cy_hdr}</tr></thead>'
                    f'<tbody>'
                    f'<tr><td><b>{html.escape(use_short)}</b></td>{cy_f}</tr>'
                    f'{cy_bm_html}'
                    f'</tbody></table></div></div>',
                    unsafe_allow_html=True,
                )

            foot_parts = [f"Worst fall: {dd['peak_date']} → {dd['trough_date']}"]
            if b_dd and b_dd.get("peak_date"):
                foot_parts.append(f"{b_label}: {b_dd['peak_date']} → {b_dd['trough_date']}")
            if bm_start_dt and f_res.get("start_date") and bm_start_dt > f_res["start_date"]:
                foot_parts.append(f"TRI index starts {bm_start_dt}")
            if is_combined_mf:
                foot_parts.append("Backcast uses current holdings (excludes sold funds; active funds only prior to launch)")
                if lab_res.get("skipped_non_amfi"):
                    foot_parts.append(f"Excludes non-AMFI: {', '.join(lab_res['skipped_non_amfi'][:3])}")
            else:
                foot_parts.append(f"Fund: {use_name}")
            st.caption(" · ".join(foot_parts))
        return False

    _run_section_with_live_poll("_poll_rolling_lab", _sec4_rolling_lab)

    if pending_bg_keys:
        @st.fragment(run_every="1.0s")
        def _poll_sec1_benchmark() -> None:
            if all(is_bg_task_finished(k) for k in pending_bg_keys):
                st.rerun(scope="app")

        _poll_sec1_benchmark()
