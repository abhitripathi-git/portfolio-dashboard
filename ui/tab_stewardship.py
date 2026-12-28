"""Minimalist MF Manager Monitor tab: shows ONLY real exceptions + copy-ready prompt."""

from __future__ import annotations

import html
from typing import Any

import streamlit as st

from core.db import get_mf_theses, upsert_mf_thesis
from core.mf_stewardship import (
    _aggregate_user_mf_positions,
    build_fund_monitor_rows,
    build_mf_intelligence_prompt_packet,
)
from ui.data_service import get_data_version
from ui.formatters import short_scheme_name
from ui.sidebar import SidebarSelection


def _invalidate_steward_packets() -> None:
    for k in list(st.session_state.keys()):
        if str(k).startswith("steward_packet::"):
            st.session_state.pop(k, None)


def render_stewardship_tab(
    selection: SidebarSelection,
    snapshot: dict[str, Any] | None = None,
) -> None:
    """Render a calm, exception-only MF Monitor + focused prompt builder."""
    mf_holdings = (snapshot or {}).get("mf_holdings") or []
    direct_holdings = (snapshot or {}).get("equity_holdings") or [
        h for h in ((snapshot or {}).get("holdings") or [])
        if str(h.get("asset_class") or "EQUITY").strip().upper() == "EQUITY"
    ]
    if not mf_holdings:
        st.info("No mutual fund holdings found for the current scope. Switch owner or load portfolio data first.")
        return

    st.subheader("MF Intelligence")
    st.caption("Exception-only manager monitor & focused AI prompt builder for active mutual funds.")
    c_mode, c_target, c_btn = st.columns([1.9, 1.9, 1.1], vertical_alignment="bottom")
    with c_mode:
        prompt_style = st.segmented_control(
            "Prompt Mode",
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

    exclude_noise = bool(st.session_state.get("_steward_exclude_noise_saved", True))
    preview_active, _ = _aggregate_user_mf_positions(mf_holdings, exclude_noise=exclude_noise)
    active_names = [f["scheme_name"] for f in preview_active]

    focus_schemes: list[str] | None = None
    with c_target:
        if mode_key == "single" and active_names:
            chosen_single = st.selectbox(
                "Focus Fund",
                options=active_names,
                format_func=lambda s: short_scheme_name(s, max_len=34),
                key="steward_single_fund",
            )
            focus_schemes = [chosen_single] if chosen_single else None
        else:
            exclude_noise = st.toggle(
                "Core active MFs only",
                value=exclude_noise,
                key="steward_exclude_noise",
                help="Hides Liquid, Index, and positions under ₹2L.",
            )
            st.session_state["_steward_exclude_noise_saved"] = bool(exclude_noise)
            preview_active, _ = _aggregate_user_mf_positions(mf_holdings, exclude_noise=exclude_noise)

    with c_btn:
        build_clicked = st.button(
            "Refresh Data",
            type="primary",
            icon=":material/sync:",
            width="stretch",
            key="steward_build_packet_btn",
        )

    data_ver = get_data_version(selection.db_path)
    focus_sig = ",".join(focus_schemes or [])
    packet_key = (
        f"steward_packet::{selection.owner_label}::{selection.account_id}"
        f"::{mode_key}::excl_{int(bool(exclude_noise))}::{focus_sig}::v{data_ver}"
    )
    packet = st.session_state.get(packet_key)

    if build_clicked or packet is None:
        use_cached = not build_clicked
        with st.spinner("Updating disclosures..." if not use_cached else "Loading saved disclosures..."):
            try:
                packet = build_mf_intelligence_prompt_packet(
                    mf_holdings=mf_holdings,
                    owner_scope=selection.owner_label,
                    direct_holdings=direct_holdings,
                    exclude_noise=exclude_noise,
                    save_snapshots=True,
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

    _render_minimal_summary_and_prompt(packet, preview_active, selection.db_path)


def _render_minimal_summary_and_prompt(
    packet: dict[str, Any],
    active_funds: list[dict[str, Any]],
    db_path: Any,
) -> None:
    """Show only key things that actually need attention + the copy-ready prompt."""
    diff = packet.get("diff") or {}
    schemes = packet.get("schemes") or []
    monitor_rows = packet.get("monitor_rows") or build_fund_monitor_rows(
        schemes, diff.get("fund_diffs") or {}, get_mf_theses(db_path=db_path)
    )

    flagged = [r for r in monitor_rows if r["status"] in ("Review", "Watch")]
    steady = [r for r in monitor_rows if r["status"] == "On Track"]

    # Clean, calm exception summary — zero bloated table
    if not flagged:
        st.success(f"All **{len(steady)}** core funds look steady — no material changes detected.")
    else:
        bullets = []
        for r in flagged:
            icon = "🔴" if r["status"] == "Review" else "🟡"
            detail = r["delta_summary"] if r["delta_summary"] not in ("No change", "Baseline saved") else r["signal_summary"]
            # Trim verbose helper suffix for ultra-tight scan
            detail = detail.split(" · Rapid-churn")[0]
            bullets.append(f"<li>{icon} <strong>{html.escape(r['short_name'])}</strong> — {html.escape(detail)}</li>")
        steady_note = (
            f'<div class="ui-card-sub" style="margin-top:0.5rem;">'
            f'Everything else steady ({len(steady)}): {html.escape(", ".join(r["short_name"] for r in steady))}.'
            f"</div>"
            if steady
            else ""
        )
        st.markdown(
            f'<div class="ui-card" style="margin:0.4rem 0 0.9rem 0;">'
            f'<div class="ui-card-head" style="margin-bottom:0.35rem;">'
            f'<span class="ui-card-title">Worth Checking ({len(flagged)} of {len(monitor_rows)})</span>'
            f'</div>'
            f'<ul style="margin:0;padding-left:1.2rem;line-height:1.65;font-size:0.9rem;">{"".join(bullets)}</ul>'
            f'{steady_note}'
            f"</div>",
            unsafe_allow_html=True,
        )

    # Copy-ready prompt directly above the fold
    words = int(packet.get("word_count") or len(str(packet.get("prompt_text") or "").split()))
    src_tag = "saved" if packet.get("used_cached_snapshots") else "fresh"
    c_hdr, c_dl = st.columns([3.2, 1.1], vertical_alignment="center")
    with c_hdr:
        st.caption(f"Copy into ChatGPT / Claude / Gemini · ~{words} words · {src_tag} data")
    with c_dl:
        st.download_button(
            "Download .md",
            data=packet["prompt_text"],
            file_name=f"mf_prompt_{packet.get('prompt_mode', 'pulse')}_{packet.get('owner_scope', 'combined').lower()}.md",
            mime="text/markdown",
            icon=":material/download:",
            width="stretch",
            key="steward_download_prompt_md",
        )
    st.code(packet["prompt_text"], language="markdown")

    # Optional collapsed red-lines editor (out of the way unless user wants to edit)
    theses = get_mf_theses(db_path=db_path)
    proposed_funds = [
        f for f in active_funds if (theses.get(f["scheme_name"].upper()) or {}).get("status") == "proposed"
    ]
    approved_cnt = sum(
        1 for f in active_funds if (theses.get(f["scheme_name"].upper()) or {}).get("status") == "approved"
    )
    with st.expander(f"Edit Red Lines / Roles ({approved_cnt}/{len(active_funds)} approved)", expanded=False):
        if proposed_funds and st.button(
            f"Approve All Proposed ({len(proposed_funds)})",
            type="primary",
            icon=":material/done_all:",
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
            st.rerun()

        if active_funds:
            sel_scheme = st.selectbox(
                "Fund",
                options=[f["scheme_name"] for f in active_funds],
                format_func=lambda s: short_scheme_name(s, max_len=40),
                key="thesis_edit_scheme",
            )
            existing = theses.get(sel_scheme.upper()) or {}
            with st.form(f"thesis_baseline_form_{sel_scheme}", clear_on_submit=False):
                role = st.text_input("Role", value=str(existing.get("role") or ""), key=f"thesis_role_{sel_scheme}")
                triggers = st.text_input("Red Line / Trigger", value=str(existing.get("invalidation_triggers") or ""), key=f"thesis_triggers_{sel_scheme}")
                if st.form_submit_button("Save & Approve", type="primary", icon=":material/check_circle:", width="stretch"):
                    upsert_mf_thesis(
                        scheme_name=sel_scheme,
                        role=role,
                        expected_alpha=str(existing.get("expected_alpha") or ""),
                        accepted_risks=str(existing.get("accepted_risks") or ""),
                        invalidation_triggers=triggers,
                        status="approved",
                        only_if_unapproved=False,
                        db_path=db_path,
                    )
                    _invalidate_steward_packets()
                    st.rerun()
