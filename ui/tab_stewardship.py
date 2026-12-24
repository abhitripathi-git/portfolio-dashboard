"""Top-level MF Manager Monitor tab: Exception Board & Focused Prompt Builder."""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from core.db import get_mf_theses, upsert_mf_thesis
from core.mf_stewardship import (
    _aggregate_user_mf_positions,
    build_fund_monitor_rows,
    build_mf_intelligence_prompt_packet,
)
from ui.components import render_kpi_grid
from ui.data_service import get_data_version
from ui.formatters import format_inr_compact
from ui.sidebar import SidebarSelection


def _invalidate_steward_packets() -> None:
    for k in list(st.session_state.keys()):
        if str(k).startswith("steward_packet::"):
            st.session_state.pop(k, None)


def render_stewardship_tab(
    selection: SidebarSelection,
    snapshot: dict[str, Any] | None = None,
) -> None:
    """Render the Mutual Fund Manager Monitor & Focused Prompt Studio."""
    st.markdown(
        """
        <div class="ui-card" style="margin-bottom:0.9rem;">
          <div class="ui-card-head">
            <span style="font-size:1.12rem;font-weight:720;letter-spacing:-0.015em;">
              Mutual Fund Manager Monitor
            </span>
            <span class="attn-pill ok">
              Spot Drift · Lag · Say-vs-Do Gaps
            </span>
          </div>
          <div class="ui-card-sub" style="font-size:0.86rem;line-height:1.45;opacity:0.78;">
            You already know why you bought each fund. Use this board to catch material changes, cap/style drift,
            turnover spikes, AUM scale pressure, or lag — then copy a focused prompt straight into ChatGPT, Claude, or Gemini.
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    mf_holdings = (snapshot or {}).get("mf_holdings") or []
    direct_holdings = (snapshot or {}).get("equity_holdings") or [
        h for h in ((snapshot or {}).get("holdings") or [])
        if str(h.get("asset_class") or "EQUITY").strip().upper() == "EQUITY"
    ]
    if not mf_holdings:
        st.info("No mutual fund holdings found for the current scope. Switch owner or load portfolio data first.")
        return

    c_mode, c_target, c_btn = st.columns([1.85, 1.9, 1.15], vertical_alignment="bottom")
    with c_mode:
        prompt_style = st.segmented_control(
            "Audit Mode",
            options=["Exception Pulse", "Deep Web Audit", "Single Fund"],
            default="Exception Pulse",
            key="steward_prompt_mode",
        ) or "Exception Pulse"
        if "Single" in prompt_style:
            mode_key = "single"
        elif "Deep" in prompt_style:
            mode_key = "deep"
        else:
            mode_key = "pulse"

    exclude_noise = st.session_state.get("steward_exclude_noise", True)
    preview_active, preview_skipped = _aggregate_user_mf_positions(
        mf_holdings, exclude_noise=exclude_noise
    )
    active_names = [f["scheme_name"] for f in preview_active]

    focus_schemes: list[str] | None = None
    with c_target:
        if mode_key == "single" and active_names:
            chosen_single = st.selectbox(
                "Focus Fund",
                options=active_names,
                format_func=lambda s: s.split(" - ")[0].replace(" Fund", "").strip(),
                key="steward_single_fund",
            )
            focus_schemes = [chosen_single] if chosen_single else None
        else:
            exclude_noise = st.toggle(
                "Core active MFs only",
                value=True,
                key="steward_exclude_noise",
                help="Excludes Liquid, Index, and positions under ₹2L from the monitor and prompt.",
            )
            preview_active, preview_skipped = _aggregate_user_mf_positions(
                mf_holdings, exclude_noise=exclude_noise
            )
            total_active_val = sum(float(x.get("current_value") or 0) for x in preview_active)
            st.caption(
                f"{len(preview_active)} core funds · {format_inr_compact(total_active_val)}"
                + (f" · {len(preview_skipped)} small/liquid hidden" if preview_skipped else "")
            )

    with c_btn:
        save_snapshots = st.session_state.get("steward_save_snap", True)
        build_clicked = st.button(
            "Refresh Live Data",
            type="primary",
            icon=":material/sync:",
            width="stretch",
            key="steward_build_packet_btn",
            help="Fetches latest AMC disclosures & news leads from Groww/RSS and saves snapshot for future diffs.",
        )

    data_ver = get_data_version(selection.db_path)
    focus_sig = ",".join(focus_schemes or [])
    packet_key = (
        f"steward_packet::{selection.owner_label}::{selection.account_id}"
        f"::{mode_key}::excl_{int(bool(exclude_noise))}::{focus_sig}::v{data_ver}"
    )
    packet = st.session_state.get(packet_key)

    # Instant build from saved SQLite snapshots whenever switching mode/fund; network fetch on explicit Refresh
    if build_clicked or packet is None:
        use_cached = not build_clicked
        spinner_txt = (
            "Building monitor from saved disclosures..."
            if use_cached
            else "Fetching fresh AMC disclosures & news leads..."
        )
        with st.spinner(spinner_txt):
            try:
                packet = build_mf_intelligence_prompt_packet(
                    mf_holdings=mf_holdings,
                    owner_scope=selection.owner_label,
                    direct_holdings=direct_holdings,
                    exclude_noise=exclude_noise,
                    save_snapshots=save_snapshots,
                    db_path=selection.db_path,
                    prompt_mode=mode_key,
                    use_cached_snapshots=use_cached,
                    max_snapshot_age_days=21,
                    include_web_intel=(mode_key in ("deep", "single") and not use_cached),
                    focus_schemes=focus_schemes,
                )
                st.session_state[packet_key] = packet
            except Exception as exc:
                st.error(f"Could not build MF Intelligence packet: {exc}")
                return

    _render_monitor_and_prompt(packet, preview_active, selection.db_path)


def _render_thesis_baseline_editor(active_funds: list[dict[str, Any]], db_path: Any) -> None:
    """Compact summary table of all funds' roles & red lines + 1-click Approve All + inline editor."""
    theses = get_mf_theses(db_path=db_path)
    approved_cnt = sum(
        1 for f in active_funds if (theses.get(f["scheme_name"].upper()) or {}).get("status") == "approved"
    )
    proposed_funds = [
        f for f in active_funds if (theses.get(f["scheme_name"].upper()) or {}).get("status") == "proposed"
    ]
    label = f"Your Roles & Red Lines ({approved_cnt}/{len(active_funds)} approved · Embedded in Prompt)"
    with st.expander(label, expanded=False):
        if not active_funds:
            st.caption("No active funds in current scope.")
            return

        t_rows = []
        for f in active_funds:
            sname = f["scheme_name"]
            ex = theses.get(sname.upper()) or {}
            t_rows.append(
                {
                    "Fund": sname.split(" - ")[0].replace(" Fund", "").strip(),
                    "Status": str(ex.get("status") or "unset").title(),
                    "Your Role": str(ex.get("role") or "—"),
                    "Red Line / Trigger": str(ex.get("invalidation_triggers") or "—"),
                }
            )
        st.dataframe(pd.DataFrame(t_rows), width="stretch", hide_index=True)

        if proposed_funds:
            c_note, c_all = st.columns([3.0, 1.4], vertical_alignment="center")
            with c_note:
                st.caption(f"{len(proposed_funds)} fund(s) have proposed roles ready to lock in.")
            with c_all:
                if st.button(
                    f"Approve All Proposed ({len(proposed_funds)})",
                    type="primary",
                    width="stretch",
                    key="approve_all_proposed_theses",
                ):
                    for f in proposed_funds:
                        sname = f["scheme_name"]
                        ex = theses.get(sname.upper()) or {}
                        upsert_mf_thesis(
                            scheme_name=sname,
                            role=str(ex.get("role") or ""),
                            expected_alpha=str(ex.get("expected_alpha") or ""),
                            accepted_risks=str(ex.get("accepted_risks") or ""),
                            invalidation_triggers=str(ex.get("invalidation_triggers") or ""),
                            status="approved",
                            only_if_unapproved=False,
                            db_path=db_path,
                        )
                    _invalidate_steward_packets()
                    st.success(f"Approved {len(proposed_funds)} fund role(s).")
                    st.rerun()

        st.divider()
        names = [f["scheme_name"] for f in active_funds]
        sel_scheme = st.selectbox("Edit single fund role / red line", options=names, key="thesis_edit_scheme")
        existing = theses.get(sel_scheme.upper()) or {}
        with st.form("thesis_baseline_form", clear_on_submit=False):
            role = st.text_input(
                "Portfolio Role",
                value=str(existing.get("role") or ""),
                placeholder="e.g., High-conviction quant momentum flexi-cap",
            )
            alpha = st.text_input(
                "Expected Edge / Alpha Source",
                value=str(existing.get("expected_alpha") or ""),
                placeholder="e.g., Systematic factor rotation with disciplined drawdown exits",
            )
            risks = st.text_area(
                "Accepted Risks & Regimes",
                value=str(existing.get("accepted_risks") or ""),
                height=68,
                placeholder="e.g., Whipsaw drag in sideways/mean-reverting markets",
            )
            triggers = st.text_area(
                "Red Line / Invalidation Trigger",
                value=str(existing.get("invalidation_triggers") or ""),
                height=68,
                placeholder="e.g., Manager exit, discretionary override of rules, or tail bloat >75 stocks",
            )
            c1, c2 = st.columns(2, vertical_alignment="bottom")
            approve_btn = c1.form_submit_button("Approve & Save", type="primary", width="stretch")
            draft_btn = c2.form_submit_button("Save as Draft", width="stretch")
            if approve_btn or draft_btn:
                upsert_mf_thesis(
                    scheme_name=sel_scheme,
                    role=role,
                    expected_alpha=alpha,
                    accepted_risks=risks,
                    invalidation_triggers=triggers,
                    status="approved" if approve_btn else "proposed",
                    only_if_unapproved=False,
                    db_path=db_path,
                )
                _invalidate_steward_packets()
                st.success(f"Saved role for {sel_scheme} ({'Approved' if approve_btn else 'Draft'}).")
                st.rerun()


def _render_monitor_and_prompt(
    packet: dict[str, Any],
    active_funds: list[dict[str, Any]],
    db_path: Any,
) -> None:
    """Display Exception Board KPIs, scannable Manager Health Table, Role Editor, and Copy-Ready Prompt."""
    xray = packet.get("xray") or {}
    cap = xray.get("look_through_cap") or {}
    diff = packet.get("diff") or {}
    schemes = packet.get("schemes") or []
    monitor_rows = packet.get("monitor_rows") or build_fund_monitor_rows(
        schemes, diff.get("fund_diffs") or {}, get_mf_theses(db_path=db_path)
    )

    review_cnt = sum(1 for r in monitor_rows if r["status"] == "Review")
    watch_cnt = sum(1 for r in monitor_rows if r["status"] == "Watch")
    flagged_cnt = review_cnt + watch_cnt
    changed_cnt = sum(1 for r in monitor_rows if r["delta_summary"] not in ("No change", "Baseline saved"))

    render_kpi_grid(
        [
            {
                "label": "Core Funds Tracked",
                "value": str(len(schemes)),
                "sub": f"{format_inr_compact(float(xray.get('total_value_inr') or 0.0))} active",
                "tone": "neu",
            },
            {
                "label": "Needs Attention",
                "value": str(flagged_cnt),
                "sub": f"{review_cnt} Review · {watch_cnt} Watch" if flagged_cnt else "All steady",
                "tone": "neg" if review_cnt else ("warn" if watch_cnt else "pos"),
            },
            {
                "label": "Material Changes",
                "value": str(changed_cnt),
                "sub": "vs prior snapshot" if diff.get("any_new_documents") else "No new disclosures",
                "tone": "warn" if changed_cnt else "pos",
            },
            {
                "label": "Book Shape (L/M/S)",
                "value": f"{cap.get('large', 0):.0f} / {cap.get('mid', 0):.0f} / {cap.get('small', 0):.0f}%",
                "sub": f"Cash {cap.get('cash', 0):.1f}%",
                "tone": "neu",
            },
        ],
        cols=4,
    )

    # Scannable Manager Exception Board (Review -> Watch -> On Track)
    st.markdown("#### Manager Exception Board")
    status_badge = {"Review": "🔴 Review", "Watch": "🟡 Watch", "On Track": "🟢 On Track"}
    board_rows = [
        {
            "Status": status_badge.get(r["status"], r["status"]),
            "Fund": r["short_name"],
            "Wt %": f"{r['weight_pct']:.1f}%",
            "AUM": f"₹{r['aum_cr']:,.0f} Cr" if r["aum_cr"] > 0 else "N/A",
            "Stocks (Top-10)": f"{r['stock_count']} ({r['top10_pct']:.0f}%)",
            "Turn %": f"{r['turnover_pct']:.0f}%" if r["turnover_pct"] is not None else "—",
            "L/M/S/Cash": r["cap_str"],
            "6M / 1Y / 3Y": r["returns_str"],
            "What Changed": r["delta_summary"],
            "Signal / Watch-Out": r["signal_summary"],
        }
        for r in monitor_rows
    ]
    st.dataframe(pd.DataFrame(board_rows), width="stretch", hide_index=True)

    _render_thesis_baseline_editor(active_funds, db_path)

    st.divider()

    mode_name = {
        "pulse": "Exception Pulse Prompt",
        "deep": "Deep Web Audit Prompt",
        "single": f"Single Fund Prompt ({str(packet.get('focus_scheme') or '').split(' - ')[0]})",
    }.get(str(packet.get("prompt_mode") or "pulse"), "Manager Audit Prompt")
    src_label = "Saved disclosures (instant)" if packet.get("used_cached_snapshots") else f"Live refresh ({packet.get('elapsed_sec', 0):.2f}s)"
    words = int(packet.get("word_count") or len(str(packet.get("prompt_text") or "").split()))

    c_hdr, c_dl = st.columns([3.0, 1.2], vertical_alignment="center")
    with c_hdr:
        st.markdown(f"#### {mode_name}")
        st.caption(f"{src_label} · ~{words} words (~{packet.get('approx_tokens', 0):,} tokens) · Hover top-right to copy.")
    with c_dl:
        st.download_button(
            "Download Prompt (.md)",
            data=packet["prompt_text"],
            file_name=f"mf_monitor_{packet.get('prompt_mode', 'pulse')}_{packet.get('owner_scope', 'combined').lower()}.md",
            mime="text/markdown",
            icon=":material/download:",
            width="stretch",
            key="steward_download_prompt_md",
        )

    st.code(packet["prompt_text"], language="markdown")
