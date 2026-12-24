"""Top-level MF Intelligence tab: 1-second Frontier AI Prompt & Verified Data Packet Builder."""

from __future__ import annotations

import html
from typing import Any

import streamlit as st

from core.db import get_mf_theses, upsert_mf_thesis
from core.mf_stewardship import (
    _aggregate_user_mf_positions,
    build_mf_intelligence_prompt_packet,
)
from ui.components import render_kpi_grid
from ui.formatters import format_inr_compact
from ui.sidebar import SidebarSelection


def render_stewardship_tab(
    selection: SidebarSelection,
    snapshot: dict[str, Any] | None = None,
) -> None:
    """Render the 1-second MF Intelligence Super-Prompt Studio for ChatGPT / Claude / Gemini Web."""
    st.markdown(
        """
        <div class="ui-card" style="margin-bottom:0.9rem;">
          <div class="ui-card-head">
            <span style="font-size:1.12rem;font-weight:720;letter-spacing:-0.015em;">
              Mutual Fund Intelligence &amp; Frontier Prompt Builder
            </span>
            <span class="attn-pill ok">
              ~1.5s Live Fetch · Paste into ChatGPT / Claude / Gemini
            </span>
          </div>
          <div class="ui-card-sub" style="font-size:0.86rem;line-height:1.45;opacity:0.78;">
            Assembles your live AMC holdings, AUM, turnover, manager tenures, snapshot diffs, Direct+MF crowding
            (incl. Capitalmind point-in-time look-through, excl. from structural overlap), approved theses &amp; full
            CIO instructions into one ready-to-paste prompt — zero slow API waits or 503 limits.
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

    c_mode, c_scope, c_btn = st.columns([1.8, 1.8, 1.4], vertical_alignment="bottom")
    with c_mode:
        prompt_style = st.segmented_control(
            "Prompt Mode",
            options=["30k-ft Pulse (Dry)", "Deep Web Audit"],
            default="30k-ft Pulse (Dry)",
            key="steward_prompt_mode",
        ) or "30k-ft Pulse (Dry)"
        mode_key = "pulse" if "Pulse" in prompt_style else "deep"
    with c_scope:
        exclude_noise = st.toggle(
            "Core active MFs only (exclude Liquid / Index / <₹2L)",
            value=True,
            key="steward_exclude_noise",
        )
        preview_active, preview_skipped = _aggregate_user_mf_positions(
            mf_holdings, exclude_noise=exclude_noise
        )
        total_active_val = sum(float(x.get("current_value") or 0) for x in preview_active)
        st.caption(
            f"**{len(preview_active)} active funds** · {format_inr_compact(total_active_val)}"
            + (f" · {len(preview_skipped)} small/liquid excluded" if preview_skipped else "")
        )
    with c_btn:
        save_snapshots = st.checkbox(
            "Save disclosures for diff",
            value=True,
            key="steward_save_snap",
            help="Stores monthly AMC disclosures in SQLite (21-day TTL) so this tab opens instantaneously.",
        )
        build_clicked = st.button(
            "Refresh Disclosures" if mode_key == "deep" else "Rebuild Pulse",
            type="primary",
            icon=":material/content_paste_go:",
            width="stretch",
            key="steward_build_packet_btn",
        )

    _render_thesis_baseline_editor(preview_active, selection.db_path)

    data_ver = get_data_version(selection.db_path)
    packet_key = f"steward_packet::{selection.owner_label}::{selection.account_id}::{mode_key}::excl_{int(bool(exclude_noise))}::v{data_ver}"
    packet = st.session_state.get(packet_key)
    # Instant zero-spinner build from saved monthly factsheets on Pulse mode when tab opens
    if build_clicked or (packet is None and mode_key == "pulse"):
        use_cached = (mode_key == "pulse" and not build_clicked)
        spinner_txt = (
            "Loading saved factsheets..."
            if use_cached
            else "Fetching fresh AMC disclosures & building prompt..."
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
                    include_web_intel=(mode_key == "deep"),
                )
                st.session_state[packet_key] = packet
            except Exception as exc:
                st.error(f"Could not build MF Intelligence packet: {exc}")
                return
    if not packet:
        st.markdown(
            """
            <div class="ui-card" style="border-style:dashed;padding:24px;margin-top:10px;text-align:center;">
              <div style="font-weight:650;font-size:1.02rem;margin-bottom:6px;">One-Click Prompt for ChatGPT / Claude / Gemini</div>
              <div class="ui-card-sub" style="font-size:0.88rem;max-width:700px;margin:0 auto;line-height:1.55;">
                Click <strong>Refresh Disclosures</strong> or <strong>Rebuild Pulse</strong> above (~1.5s). It pulls fresh live disclosures, computes
                your point-in-time look-through and diffs, and gives you a 1-click copy block engineered for
                frontier models with live web search.
              </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        return

    _render_packet_output(packet)


def _render_thesis_baseline_editor(active_funds: list[dict[str, Any]], db_path: Any) -> None:
    """Allow user to view, approve, or edit per-fund thesis baselines embedded in the prompt."""
    theses = get_mf_theses(db_path=db_path)
    approved_cnt = sum(1 for f in active_funds if (theses.get(f["scheme_name"].upper()) or {}).get("status") == "approved")
    label = f"Fund Theses Baseline ({approved_cnt}/{len(active_funds)} approved · Embedded in Prompt)"
    with st.expander(label, expanded=False):
        if not active_funds:
            st.caption("No active funds in current scope.")
            return
        names = [f["scheme_name"] for f in active_funds]
        sel_scheme = st.selectbox("Select Fund", options=names, key="thesis_edit_scheme")
        existing = theses.get(sel_scheme.upper()) or {}
        st_status = str(existing.get("status") or "not yet set").upper()
        st.caption(f"Current thesis status: **`{st_status}`**")

        with st.form("thesis_baseline_form", clear_on_submit=False):
            role = st.text_input(
                "Portfolio Role",
                value=str(existing.get("role") or ""),
                placeholder="e.g., Core high-conviction Large & Mid compounder",
            )
            alpha = st.text_input(
                "Expected Source of Differentiation / Alpha",
                value=str(existing.get("expected_alpha") or ""),
                placeholder="e.g., Concentrated 40-stock quality growth with active sector calls",
            )
            risks = st.text_area(
                "Accepted Risks, Styles & Regimes",
                value=str(existing.get("accepted_risks") or ""),
                height=68,
                placeholder="e.g., Underperforms in deep junk/PSU rally or choppy momentum swings",
            )
            triggers = st.text_area(
                "Invalidation Triggers (What would make me reconsider)",
                value=str(existing.get("invalidation_triggers") or ""),
                height=68,
                placeholder="e.g., Manager exit, tail bloating past 75 stocks, silent cap-drift",
            )
            c1, c2 = st.columns([1.2, 1.2], vertical_alignment="bottom")
            approve_btn = c1.form_submit_button("Approve & Save Thesis", type="primary", width="stretch")
            draft_btn = c2.form_submit_button("Save as Proposed", width="stretch")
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
                for k in list(st.session_state.keys()):
                    if str(k).startswith("steward_packet::"):
                        st.session_state.pop(k, None)
                st.success(f"Saved thesis for {sel_scheme} ({'Approved' if approve_btn else 'Proposed'}).")
                st.rerun()


def _render_packet_output(packet: dict[str, Any]) -> None:
    """Display instant portfolio summary strip and the 1-click copyable Super-Prompt."""
    xray = packet.get("xray") or {}
    cap = xray.get("look_through_cap") or {}
    diff = packet.get("diff") or {}
    schemes = packet.get("schemes") or []
    max_pair = xray.get("max_overlap_pair")

    st.success(
        f"**Packet ready in {packet.get('elapsed_sec', 0):.2f}s** · "
        f"`{len(schemes)}` funds · `~{packet.get('approx_tokens', 0):,}` tokens · "
        f"{'New disclosure changes detected' if diff.get('any_new_documents') else 'Matched prior saved snapshots'}"
    )

    render_kpi_grid(
        [
            {"label": "Look-Through Large", "value": f"{cap.get('large', 0):.1f}%", "sub": "Direct + MF", "tone": "neu"},
            {"label": "Look-Through Mid", "value": f"{cap.get('mid', 0):.1f}%", "sub": "Direct + MF", "tone": "neu"},
            {"label": "Look-Through Small", "value": f"{cap.get('small', 0):.1f}%", "sub": "Direct + MF", "tone": "neu"},
            {
                "label": "Max Verified Overlap",
                "value": f"{max_pair['overlap_pct']:.1f}%" if max_pair else "0.0%",
                "sub": "Excl. Capitalmind",
                "tone": "warn" if (max_pair and max_pair["overlap_pct"] > 30) else "neu",
            },
        ],
        cols=4,
    )

    with st.expander(f"Inspect Live Disclosure Dates & Snapshot Status ({len(schemes)} funds)", expanded=False):
        diff_funds = diff.get("fund_diffs") or {}
        for s in schemes:
            sname = s["scheme_name"]
            fd = diff_funds.get(sname) or {}
            chg = "New snapshot data" if fd.get("has_new_source_data") else "Unchanged vs prior"
            cs = s.get("cap_split") or {}
            st.markdown(
                f"- **{html.escape(sname)}** — `{s.get('portfolio_weight_pct', 0):.1f}%` · "
                f"AUM `₹{s.get('aum_cr', 0):,.0f} Cr` · `{s.get('stock_count', 0)}` stocks · "
                f"L/M/S `{cs.get('large', 0):.0f}/{cs.get('mid', 0):.0f}/{cs.get('small', 0):.0f}%` · "
                f"Pub `{s.get('doc_date') or 'N/A'}` · As-Of `{s.get('portfolio_date') or 'N/A'}` · *{chg}*"
            )

    c_hdr, c_dl = st.columns([3.0, 1.2], vertical_alignment="center")
    with c_hdr:
        st.subheader("Copy & Paste into ChatGPT, Claude, or Gemini")
        st.caption("Hover the top-right corner of the box below and click the Copy icon, then paste directly.")
    with c_dl:
        st.download_button(
            "Download Prompt (.md)",
            data=packet["prompt_text"],
            file_name=f"mf_intelligence_prompt_{packet.get('owner_scope', 'combined').lower()}.md",
            mime="text/markdown",
            icon=":material/download:",
            width="stretch",
            key="steward_download_prompt_md",
        )

    st.code(packet["prompt_text"], language="markdown")
