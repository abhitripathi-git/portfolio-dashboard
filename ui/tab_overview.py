"""Overview tab: clean, modern data-first wealth summary with minimal chart clutter."""

from __future__ import annotations

from datetime import date
import html
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from core.analytics import compute_cap_distribution
from core.db import query_transactions, upsert_cap_allocations
from core.gemini_chat import load_env_api_key
from ui.components import (
    build_breakdown_card_html,
    build_segmented_bar_html,
    render_attention_strip,
    render_card_row,
    render_kpi_grid,
    render_segmented_bar,
)
from ui.data_service import (
    get_cached_tab_metadata,
    get_cap_split_status,
    get_data_version,
    start_cap_split_refresh,
)
from ui.formatters import (
    COLOR_PALETTE,
    format_inr,
    format_inr_compact,
    format_pct,
    short_scheme_name,
)
from ui.sidebar import SidebarSelection


def render_empty_onboarding(selection: SidebarSelection) -> None:
    """Display clean onboarding instructions when no data is imported yet."""
    st.info(
        f"No holdings or transactions found for **{selection.owner_label}** (`{selection.db_path.name}`)."
    )
    col1, col2 = st.columns(2, gap="medium")
    with col1:
        with st.container(border=True, height="stretch"):
            st.markdown(
                "#### 1. Upload Broker & CAS Files\n"
                "Go to **Data** to import:\n"
                "- **5paisa** tradebook or holdings (`.csv`, `.xlsx`, `.pdf`)\n"
                "- **CAMS / KFintech CAS** statement (`.pdf`, `.xlsx`, `.csv`)"
            )
    with col2:
        with st.container(border=True, height="stretch"):
            st.markdown(
                "#### 2. Quick Monthly Delta\n"
                "Paste one-line trades in **Data**:\n"
                "```text\n"
                "2026-11-20 BUY RELIANCE 10 @ 2950\n"
                "2026-11-21 SELL TCS 5 @ 4100\n"
                "```"
            )


def _group_breakdown_rows(
    holdings: list[dict[str, Any]],
    field: str,
    default_val: str,
) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, float]] = {}
    total_curr = sum(float(h.get("current_value", 0.0)) for h in holdings)
    for h in holdings:
        key_val = str(h.get(field) or default_val).strip() or default_val
        grp = groups.setdefault(key_val, {"count": 0.0, "invested": 0.0, "current": 0.0})
        grp["count"] += 1
        grp["invested"] += float(h.get("invested_value", 0.0))
        grp["current"] += float(h.get("current_value", 0.0))
    rows: list[dict[str, Any]] = []
    for label, vals in sorted(groups.items(), key=lambda x: x[1]["current"], reverse=True):
        inv, cur = vals["invested"], vals["current"]
        rows.append(
            {
                "label": label,
                "count": int(vals["count"]),
                "invested": inv,
                "current": cur,
                "weight_pct": (cur / total_curr * 100.0) if total_curr > 0 else 0.0,
                "pnl_pct": ((cur - inv) / inv * 100.0) if inv > 0 else None,
            }
        )
    return rows


def _asset_class_segments(
    holdings: list[dict[str, Any]],
    alt_current: float,
) -> list[dict[str, Any]]:
    """Split SIF and SGB out from pure Direct Equity so reported equity beta stays accurate."""
    buckets = {"Direct Equity & ETFs": 0.0, "Mutual Funds": 0.0, "SIF": 0.0, "SGB (Gold)": 0.0}
    for h in holdings:
        val = max(0.0, float(h.get("current_value", 0.0)))
        if h.get("asset_class") == "MF":
            buckets["Mutual Funds"] += val
        else:
            atype = str(h.get("asset_type") or "EQUITY").upper()
            if atype == "SIF":
                buckets["SIF"] += val
            elif atype == "SGB":
                buckets["SGB (Gold)"] += val
            else:
                buckets["Direct Equity & ETFs"] += val
    segs = [
        {"label": "Direct Equity & ETFs", "value": buckets["Direct Equity & ETFs"], "color": "#3B6FD8"},
        {"label": "Mutual Funds", "value": buckets["Mutual Funds"], "color": "#2B8A78"},
        {"label": "SIF (Specialized)", "value": buckets["SIF"], "color": "#6C63AC"},
        {"label": "SGB (Gold)", "value": buckets["SGB (Gold)"], "color": "#B8860B"},
    ]
    if alt_current > 0:
        segs.append({"label": "Alt & Fixed Assets", "value": alt_current, "color": "#C4843D"})
    return segs


def _build_attention_items(
    holdings: list[dict[str, Any]],
    other_rows: list[dict[str, Any]],
    cur_total: float,
) -> list[dict[str, str]]:
    """Produce a calm, high-signal action strip without clutter."""
    items: list[dict[str, str]] = []
    # 1. Concentration alert (single equity > 10% of market portfolio)
    if cur_total > 0:
        concentrated = [
            (str(h.get("symbol") or h.get("scheme_name") or "?"), float(h.get("current_value", 0.0)) / cur_total * 100.0)
            for h in holdings
            if h.get("asset_class") != "MF"
            and (float(h.get("current_value", 0.0)) / cur_total * 100.0) > 10.0
        ]
        if concentrated:
            top_sym, top_wt = max(concentrated, key=lambda x: x[1])
            items.append({"tone": "warn", "text": f"Concentration: {top_sym} is {top_wt:.1f}% of market portfolio"})

    # 2. Stale Alt Assets (>180 days since valuation)
    today = date.today()
    stale_cnt = 0
    for r in other_rows:
        if float(r.get("current_value") or 0.0) <= 0:
            continue
        dt_str = str(r.get("as_of_date") or "")[:10]
        try:
            if (today - date.fromisoformat(dt_str)).days > 180:
                stale_cnt += 1
        except ValueError:
            stale_cnt += 1
    if stale_cnt:
        items.append({"tone": "info", "text": f"{stale_cnt} Alt Asset valuation(s) >6 months old"})

    # 3. Upcoming Advance Tax reminder near statutory deadlines
    mmdd = (today.month, today.day)
    if (5, 25) <= mmdd <= (6, 15):
        items.append({"tone": "warn", "text": "Advance Tax Q1 (15%) due 15 Jun — check Tax tab"})
    elif (8, 25) <= mmdd <= (9, 15):
        items.append({"tone": "warn", "text": "Advance Tax Q2 (45%) due 15 Sep — check Tax tab"})
    elif (11, 25) <= mmdd <= (12, 15):
        items.append({"tone": "warn", "text": "Advance Tax Q3 (75%) due 15 Dec — check Tax tab"})
    elif (2, 20) <= mmdd <= (3, 15):
        items.append({"tone": "warn", "text": "Advance Tax Q4 (100%) due 15 Mar — check Tax tab"})
    elif (3, 16) <= mmdd <= (3, 31):
        items.append({"tone": "info", "text": "FY ending 31 Mar — review ₹1.25L LTCG harvesting in Tax tab"})

    # 4. Unpriced fallback positions (exclude manually-priced SIF/bonds)
    cost_fallback = sum(
        1 for h in holdings
        if h.get("current_price") is None
        and h.get("asset_class") != "MF"
        and not (isinstance(h.get("extra_data"), dict) and h["extra_data"].get("manual_ltp") is not None)
    )
    if cost_fallback:
        items.append({"tone": "info", "text": f"{cost_fallback} holding(s) valued at cost — check Data Health"})
    return items[:4]


def render_overview_tab(snapshot: dict[str, Any], selection: SidebarSelection) -> None:
    """Render the decluttered, modern data-first Overview tab."""
    totals = snapshot.get("totals", {})
    holdings = snapshot.get("holdings", [])
    db_path: Path = selection.db_path
    data_ver = get_data_version(db_path)

    if not holdings:
        recent_txs = query_transactions(
            owner=selection.owner, account_id=selection.account_id, db_path=db_path
        )
        if not recent_txs:
            render_empty_onboarding(selection)
            return

    if snapshot.get("warnings"):
        with st.expander(f"Pricing & Analytics Notes ({len(snapshot['warnings'])})", expanded=False):
            for w in snapshot["warnings"]:
                st.caption(f"• {w}")

    meta = get_cached_tab_metadata(
        owner=selection.owner,
        account_id=selection.account_id,
        db_path_str=str(db_path),
        version=data_ver,
    )
    other_rows = meta["other_rows"]
    alt_current = sum(float(r.get("current_value") or 0.0) for r in other_rows)

    inv_total = float(totals.get("invested", 0.0))
    cur_total = float(totals.get("current_value", 0.0))
    pnl_val = float(totals.get("pnl", 0.0))
    pnl_pct = float(totals.get("pnl_pct", 0.0))
    day_val = float(totals.get("day_change", 0.0))
    day_pct = float(totals.get("day_change_pct", 0.0))
    eq_cur = float(totals.get("equity_current_value", 0.0))
    mf_cur = float(totals.get("mf_current_value", 0.0))
    eq_share = (eq_cur / cur_total * 100.0) if cur_total > 0 else 0.0

    # 1. Symmetrical 5-Card KPI Grid (100% Privacy-Mode-aware)
    render_kpi_grid(
        [
            {
                "label": "Invested Capital",
                "value": format_inr(inv_total),
                "sub": f"{format_inr_compact(inv_total)} cost",
                "tone": "neu",
            },
            {
                "label": "Current Value",
                "value": format_inr(cur_total),
                "sub": f"{totals.get('holdings_count', 0)} Eq · {totals.get('mf_count', 0)} MF",
                "tone": "neu",
            },
            {
                "label": "Unrealized Gain",
                "value": format_inr(pnl_val, signed=True),
                "sub": f"{format_pct(pnl_pct)} overall",
                "tone": "pos" if pnl_val > 0 else ("neg" if pnl_val < 0 else "neu"),
            },
            {
                "label": "Day Change (Eq)",
                "value": format_inr(day_val, signed=True),
                "sub": f"{format_pct(day_pct)} today",
                "tone": "pos" if day_val > 0 else ("neg" if day_val < 0 else "neu"),
            },
            {
                "label": "Market Split",
                "value": f"{eq_share:.1f}% Eq/SIF",
                "sub": f"{format_inr_compact(eq_cur)} / {format_inr_compact(mf_cur)}",
                "tone": "neu",
            },
        ],
        cols=5,
    )

    # 2. Clean Total Net Worth Strip (only show owner-wide Alt Assets sum when not filtered to a single account)
    if other_rows and selection.account_id is None:
        total_net_worth = cur_total + alt_current
        alt_status = (
            f"Alt & Fixed: {html.escape(format_inr_compact(alt_current))} ({len(other_rows)} items)"
            if alt_current > 0
            else f"Alt & Fixed: ₹0 ({len(other_rows)} tracked · update in Alt Assets)"
        )
        st.markdown(
            '<div class="nw-strip">'
            '<div><span style="opacity:0.72;font-weight:650;text-transform:uppercase;font-size:0.73rem;'
            'letter-spacing:0.04em;">Total Net Worth</span> &nbsp; '
            f'<strong class="nw-value" style="font-size:1.0rem;font-variant-numeric:tabular-nums;">'
            f'{html.escape(format_inr(total_net_worth))}</strong></div>'
            f'<div class="nw-value" style="opacity:0.78;font-variant-numeric:tabular-nums;">'
            f'Market: {html.escape(format_inr_compact(cur_total))} &nbsp;+&nbsp; {alt_status}'
            '</div>'
            '</div>',
            unsafe_allow_html=True,
        )

    # 3. Calm Attention / Action Strip
    render_attention_strip(_build_attention_items(holdings, other_rows, cur_total))

    # 4. Symmetrical 50/50 Row 1: Asset Allocation + Family Split / Top 5
    eff_alt_current = alt_current if selection.account_id is None else 0.0
    nw_total_val = cur_total + eff_alt_current
    alloc_html = build_segmented_bar_html(
        title="Asset Allocation",
        subtitle=f"Total net worth · {format_inr_compact(nw_total_val)}" if eff_alt_current > 0 else f"Market portfolio · {format_inr_compact(cur_total)}",
        segments=_asset_class_segments(holdings, alt_current=eff_alt_current),
    )
    if selection.owner is None and selection.account_id is None and holdings:
        side_html = build_breakdown_card_html(
            title="Family Split by Owner",
            subtitle=f"Market portfolio · {format_inr_compact(cur_total)}",
            rows=_group_breakdown_rows(holdings, "owner", "Unknown"),
            bar_color=COLOR_PALETTE[0],
        )
    else:
        top_rows = [
            {
                "label": str(h.get("symbol")) if h.get("asset_class") == "EQUITY" else short_scheme_name(str(h.get("scheme_name", "")), max_len=28),
                "current": float(h.get("current_value", 0.0)),
                "invested": float(h.get("invested_value", 0.0)),
                "weight_pct": float(h.get("weight_pct", 0.0)),
                "pnl_pct": float(h.get("unrealized_pnl_pct", 0.0)),
            }
            for h in holdings[:5]
        ]
        side_html = build_breakdown_card_html(
            title="Top 5 Positions",
            subtitle=f"Market portfolio · {format_inr_compact(cur_total)}",
            rows=top_rows,
            bar_color=COLOR_PALETTE[0],
        )
    render_card_row(alloc_html, side_html)

    # 5. Symmetrical 50/50 Row 2: Advisory & Geography Breakdown Cards (aligned vertical seam & heights)
    if holdings:
        adv_html = build_breakdown_card_html(
            title="Advisory Breakdown",
            subtitle="Weight · Value · P&L%",
            rows=_group_breakdown_rows(holdings, "advisory_source", "Self"),
            bar_color=COLOR_PALETTE[0],
        )
        reg_html = build_breakdown_card_html(
            title="Domestic vs. Foreign",
            subtitle="Geographic exposure",
            rows=_group_breakdown_rows(holdings, "region", "India"),
            bar_color=COLOR_PALETTE[1],
        )
        render_card_row(adv_html, reg_html)

    # 6. Unified Responsive Market-Cap Distribution Bar
    if holdings:
        @st.fragment
        def _render_cap_distribution_fragment() -> None:
            c_cap_hdr, c_cap_seg, c_cap_btn = st.columns([2.2, 1.4, 1.1], vertical_alignment="center")
            with c_cap_hdr:
                st.markdown(
                    '<div style="font-size:1.06rem;font-weight:720;letter-spacing:-0.015em;margin:0;padding:0;">'
                    'Market-Cap Distribution</div>',
                    unsafe_allow_html=True,
                )
            with c_cap_seg:
                adv_choices = sorted({str(h.get("advisory_source") or "Self").strip() for h in holdings})
                seg_options = ["All Combined", "India Equities", "Equities Only", "Mutual Funds Only"] + adv_choices
                cap_segment = st.selectbox(
                    "Segment",
                    options=seg_options,
                    index=0,
                    key="overview_cap_segment",
                    label_visibility="collapsed",
                )
            with c_cap_btn:
                cap_status = get_cap_split_status(selection.owner, db_path)
                is_cap_running = cap_status.get("state") == "running"
                refresh_cap = st.button(
                    "Refreshing..." if is_cap_running else "Refresh Cap Split",
                    icon=":material/auto_awesome:",
                    width="stretch",
                    key="overview_refresh_cap_btn",
                    disabled=is_cap_running,
                )

            if refresh_cap:
                api_key = load_env_api_key()
                model_choice = "gemini-3.6-flash"
                start_cap_split_refresh(
                    owner=selection.owner,
                    holdings=holdings,
                    api_key=api_key or "",
                    model=model_choice,
                    db_path=db_path,
                )
                st.rerun(scope="app")

            cap_status = get_cap_split_status(selection.owner, db_path)
            if cap_status.get("state") == "done":
                res = cap_status.get("res") or {}
                get_cap_split_status(selection.owner, db_path, clear_terminal=True)
                get_cached_tab_metadata.clear()
                st.toast(f"Updated cap split for {res.get('saved', 0)} assets via {res.get('model', 'Gemini')}.")
            elif cap_status.get("state") == "error":
                err_msg = cap_status.get("error")
                get_cap_split_status(selection.owner, db_path, clear_terminal=True)
                st.error(f"Cap split refresh failed: {err_msg}")

            frag_meta = get_cached_tab_metadata(
                owner=selection.owner,
                account_id=selection.account_id,
                db_path_str=str(db_path),
                version=get_data_version(db_path),
            )
            cap_dist = compute_cap_distribution(holdings, frag_meta["cap_map"], segment=cap_segment)
            if cap_dist["mapped_count"] == 0:
                st.info("No cached Large/Mid/Small/Cash split yet. Click **Refresh Cap Split** to fetch weights once.")
            else:
                cap_sub = (
                    f"{cap_segment} · {cap_dist['mapped_count']}/{cap_dist['total_count']} mapped ({cap_dist['coverage_pct']:.0f}%)"
                    + (f" · {cap_dist['last_updated']}" if cap_dist["last_updated"] else "")
                )
                render_segmented_bar(
                    title="Cap & Cash Mix",
                    subtitle=cap_sub,
                    segments=[
                        {"label": "Large Cap", "value": cap_dist["large_val"], "color": COLOR_PALETTE[0]},
                        {"label": "Mid Cap", "value": cap_dist["mid_val"], "color": COLOR_PALETTE[1]},
                        {"label": "Small Cap", "value": cap_dist["small_val"], "color": COLOR_PALETTE[2]},
                        {"label": "Cash / Debt", "value": cap_dist["cash_val"], "color": "#94A3B8"},
                        {"label": "Foreign", "value": cap_dist["foreign_val"], "color": COLOR_PALETTE[3]},
                    ],
                )

                editable_rows = [r for r in cap_dist.get("breakdown", []) if not r.get("is_foreign")]
                if editable_rows:
                    with st.expander("Inspect & Override Asset Cap Weights", expanded=False):
                        bd_df = pd.DataFrame(editable_rows)[
                            ["asset_key", "asset_class", "value", "weight_pct", "large_pct", "mid_pct", "small_pct", "other_pct"]
                        ]
                        edited_caps = st.data_editor(
                            bd_df,
                            key=f"cap_breakdown_editor_{cap_segment}",
                            width="stretch",
                            hide_index=True,
                            disabled=["asset_key", "asset_class", "value", "weight_pct"],
                            column_config={
                                "asset_key": "Asset / Fund",
                                "asset_class": "Class",
                                "value": st.column_config.NumberColumn("Value (₹)", format="₹%,.0f"),
                                "weight_pct": st.column_config.NumberColumn("Share %", format="%.1f%%"),
                                "large_pct": st.column_config.NumberColumn("Large %", min_value=0.0, max_value=100.0, format="%.1f%%"),
                                "mid_pct": st.column_config.NumberColumn("Mid %", min_value=0.0, max_value=100.0, format="%.1f%%"),
                                "small_pct": st.column_config.NumberColumn("Small %", min_value=0.0, max_value=100.0, format="%.1f%%"),
                                "other_pct": st.column_config.NumberColumn("Cash/Other %", min_value=0.0, max_value=100.0, format="%.1f%%"),
                            },
                        )
                        if st.button("Save Cap Weight Overrides", type="primary", icon=":material/save:", width="stretch", key=f"save_cap_override_{cap_segment}"):
                            save_rows: list[dict[str, Any]] = []
                            def _safe_pct(val: Any) -> float:
                                return 0.0 if (val is None or pd.isna(val)) else max(0.0, float(val))

                            for r in edited_caps.to_dict(orient="records"):
                                lg = _safe_pct(r.get("large_pct"))
                                md = _safe_pct(r.get("mid_pct"))
                                sm = _safe_pct(r.get("small_pct"))
                                ot = _safe_pct(r.get("other_pct"))
                                tot = lg + md + sm + ot
                                if tot <= 0:
                                    continue
                                sc = 100.0 / tot
                                save_rows.append(
                                    {
                                        "asset_key": str(r["asset_key"]).strip().upper(),
                                        "asset_class": str(r["asset_class"]).strip().upper(),
                                        "large_pct": round(lg * sc, 2),
                                        "mid_pct": round(md * sc, 2),
                                        "small_pct": round(sm * sc, 2),
                                        "other_pct": round(ot * sc, 2),
                                    }
                                )
                            saved = upsert_cap_allocations(save_rows, db_path=db_path)
                            get_cached_tab_metadata.clear()
                            st.toast(f"Saved manual cap overrides for {saved} assets.")
                            st.rerun(scope="fragment")

        _render_cap_distribution_fragment()

        if get_cap_split_status(selection.owner, db_path).get("state") == "running":
            @st.fragment(run_every="1.0s")
            def _poll_cap_split() -> None:
                if get_cap_split_status(selection.owner, db_path).get("state") != "running":
                    st.rerun(scope="app")

            _poll_cap_split()

    # 7. Compact System & Sync Footer
    baselines = meta["baselines"]
    baseline_dt = max((str(b["as_of_date"]) for b in baselines), default="None")
    db_stat = selection.db_status
    last_log = db_stat.get("last_log") or {}
    last_import_str = (
        f"{last_log.get('source_type', '—')} ({last_log.get('rows_inserted', 0)} rows)"
        if last_log
        else "No imports logged"
    )
    with st.expander("System, Sync & Architecture Status", expanded=False):
        st.markdown(
            '<div class="tech-grid">'
            f'<div class="tech-tile"><div class="tech-tile-label">SQLite Store</div>'
            f'<div class="tech-tile-val">{html.escape(db_path.name)}</div>'
            f'<div class="tech-tile-sub">{db_stat.get("eq_count", 0)} Eq · {db_stat.get("mf_count", 0)} MF · {db_stat.get("tx_count", 0)} Txns</div></div>'
            f'<div class="tech-tile"><div class="tech-tile-label">Depository Baseline</div>'
            f'<div class="tech-tile-val">{html.escape(baseline_dt)}</div>'
            f'<div class="tech-tile-sub">{len(baselines)} baseline positions</div></div>'
            '<div class="tech-tile"><div class="tech-tile-label">Market Feeds</div>'
            '<div class="tech-tile-val">Yahoo + AMFI</div>'
            '<div class="tech-tile-sub">In-memory TTL (15m)</div></div>'
            f'<div class="tech-tile"><div class="tech-tile-label">Last Import</div>'
            f'<div class="tech-tile-val">{html.escape(last_import_str)}</div>'
            '<div class="tech-tile-sub">Use Sync in sidebar</div></div>'
            '</div>',
            unsafe_allow_html=True,
        )
