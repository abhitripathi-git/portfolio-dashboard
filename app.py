"""Main Streamlit entry point for the multi-user Indian Stock & MF Portfolio Dashboard."""

from __future__ import annotations

from datetime import datetime
import html

import streamlit as st

from core.db import init_db
from core.server_control import trigger_startup_smart_sync
from ui import (
    render_alt_assets_tab,
    render_benchmark_tab,
    render_holdings_tab,
    render_overview_tab,
    render_sidebar,
    render_tax_tab,
    render_upload_tab,
)
from ui.tab_stewardship import render_stewardship_tab
import ui.data_service as _data_service
from ui.data_service import (
    get_data_version,
    get_enriched_snapshot,
    trigger_background_warmup,
)
_ORIG_GET_ENRICHED_SNAPSHOT = get_enriched_snapshot
from ui.formatters import inject_custom_css


_PERSISTENT_WIDGET_KEYS = (
    "overview_cap_segment",
    "bench_select",
    "bench_sec_select",
    "bench_preset",
    "bench_segment_select",
    "bench_overlay_overall",
    "bench_mf_select",
    "bench_mf_mode",
    "bench_custom_start",
    "bench_custom_end",
    "mf_peer_win",
    "mf_peer_chart_mode",
    "mf_peer_line_picks",
    "bench_exclude_scrips",
    "bench_adjust_splits",
    "bench_chart_mode",
    "eq_holdings_search",
    "eq_region_filter",
    "eq_advisory_filter",
    "eq_show_details",
    "mf_show_details",
    "mf_exposure_view",
    "mf_weight_base",
    "movers_metric_radio",
    "movers_scope_radio",
)


def _sync_tab_widget_state(scope_sig: tuple[object, ...]) -> None:
    """Keep tab filter/selection state intact when conditionally rendering only the active tab."""
    if st.session_state.get("_widget_scope_sig") != scope_sig:
        st.session_state["_widget_scope_sig"] = scope_sig
        st.session_state["_saved_tab_widgets"] = {}
        return
    saved = st.session_state.setdefault("_saved_tab_widgets", {})
    for key in _PERSISTENT_WIDGET_KEYS:
        if key in st.session_state:
            saved[key] = st.session_state[key]
        elif key in saved:
            st.session_state[key] = saved[key]


def main() -> None:
    st.set_page_config(
        page_title="Family Portfolio Dashboard",
        page_icon="📈",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    init_db()
    inject_custom_css()

    selection = render_sidebar()
    _sync_tab_widget_state((selection.owner, selection.account_id))
    trigger_startup_smart_sync(selection.db_path)

    _prog_fn = getattr(_data_service, "get_enriched_snapshot_progressive", None)
    if get_enriched_snapshot is not _ORIG_GET_ENRICHED_SNAPSHOT or _prog_fn is None:
        snapshot = get_enriched_snapshot(
            owner=selection.owner,
            account_id=selection.account_id,
            db_path=selection.db_path,
        )
        is_live_refreshing = False
    else:
        snapshot, is_live_refreshing = _prog_fn(
            owner=selection.owner,
            account_id=selection.account_id,
            db_path=selection.db_path,
        )

    totals = snapshot.get("totals", {})
    eq_cnt = totals.get("holdings_count", 0)
    mf_cnt = totals.get("mf_count", 0)
    all_h = snapshot.get("holdings", [])
    manual_cnt = sum(
        1 for h in all_h
        if isinstance(h.get("extra_data"), dict) and h["extra_data"].get("manual_ltp") is not None
    )
    cost_cnt = sum(
        1 for h in all_h
        if h.get("current_price") is None
        and not (isinstance(h.get("extra_data"), dict) and h["extra_data"].get("manual_ltp") is not None)
    )
    live_cnt = max(0, len(all_h) - manual_cnt - cost_cnt)
    fresh_parts = [f"{live_cnt} live"]
    if manual_cnt:
        fresh_parts.append(f"{manual_cnt} manual/SIF")
    if cost_cnt:
        fresh_parts.append(f"{cost_cnt} cost-valued")
    fetched_at = str(snapshot.get("fetched_at") or datetime.now().strftime("%H:%M"))
    is_fallback = bool(snapshot.get("is_fallback"))
    poll_timed_out = bool(st.session_state.get("_live_poll_timed_out", False))
    if is_live_refreshing and not poll_timed_out:
        freshness_str = "cached · updating live…"
        sync_pill = '<span class="owner-pill">Updating live…</span>'
    elif is_live_refreshing and poll_timed_out:
        freshness_str = f"cached · refresh timed out · {' · '.join(fresh_parts)}"
        sync_pill = f'<span class="owner-pill">⚠ Cached · {html.escape(fetched_at)}</span>'
    elif is_fallback:
        freshness_str = f"fallback · {' · '.join(fresh_parts)}"
        sync_pill = f'<span class="owner-pill" title="{html.escape(str(snapshot.get("fallback_reason") or "Live quote fetch failed"))}">⚠ Cached · {html.escape(fetched_at)}</span>'
    else:
        freshness_str = " · ".join(fresh_parts)
        sync_pill = f'<span class="live-pill">● Live · {html.escape(fetched_at)}</span>'

    title_text = (
        f"{selection.owner_label}’s Portfolio"
        if selection.owner is not None
        else "Combined Portfolio"
    )
    scope_text = selection.account_label if selection.account_id is not None else "All Accounts"
    hero_html = (
        '<div class="hero-header" style="padding:0.78rem 1.15rem;margin-bottom:0.78rem;border-radius:12px;">'
        '<div>'
        f'<div class="hero-title" style="font-size:1.25rem;">{html.escape(title_text)}</div>'
        f'<div class="hero-sub">{html.escape(scope_text)} · {eq_cnt} Equities · {mf_cnt} MFs · {html.escape(freshness_str)}</div>'
        '</div>'
        '<div class="hero-badges">'
        f'{sync_pill}'
        '</div>'
        '</div>'
    )
    st.markdown(hero_html, unsafe_allow_html=True)

    # Start warming Benchmarks in a background thread once Overview live snapshot isn't competing for Yahoo lock (or immediately on Benchmarks tab)
    nav_items = [
        ("overview", ":material/dashboard: Overview"),
        ("benchmarks", ":material/monitoring: Benchmarks"),
        ("holdings", ":material/account_balance_wallet: Holdings"),
        ("stewardship", ":material/psychology: MF Intel"),
        ("alt_assets", ":material/account_balance: Alt Assets"),
        ("tax", ":material/receipt_long: Tax"),
        ("upload", ":material/upload_file: Data"),
    ]
    nav_labels = dict(nav_items)
    nav_keys = [k for k, _ in nav_items]
    if "active_nav_tab" not in st.session_state or st.session_state["active_nav_tab"] not in nav_labels:
        st.session_state["active_nav_tab"] = "overview"
    if "main_nav_control" not in st.session_state or st.session_state["main_nav_control"] not in nav_labels:
        st.session_state["main_nav_control"] = st.session_state["active_nav_tab"]

    chosen_tab = st.segmented_control(
        "Navigation",
        options=nav_keys,
        format_func=lambda k: nav_labels.get(k, k),
        key="main_nav_control",
        label_visibility="collapsed",
    )
    if chosen_tab:
        st.session_state["active_nav_tab"] = chosen_tab
    active_tab = st.session_state["active_nav_tab"]

    if not is_live_refreshing or active_tab == "benchmarks":
        trigger_background_warmup(selection.owner, selection.db_path, get_data_version(selection.db_path))

    if active_tab == "overview":
        render_overview_tab(snapshot, selection)
    elif active_tab == "benchmarks":
        render_benchmark_tab(selection)
    elif active_tab == "holdings":
        render_holdings_tab(snapshot, selection)
    elif active_tab == "stewardship":
        render_stewardship_tab(selection, snapshot=snapshot)
    elif active_tab == "alt_assets":
        render_alt_assets_tab(snapshot, selection)
    elif active_tab == "tax":
        render_tax_tab(selection)
    elif active_tab == "upload":
        render_upload_tab(selection)

    if is_live_refreshing and not st.session_state.get("_live_poll_timed_out", False):
        _ready_fn = getattr(_data_service, "is_snapshot_live_ready", None)
        if _ready_fn is not None:
            import time as _time
            _poll_start = st.session_state.setdefault("_live_poll_started_at", _time.monotonic())

            @st.fragment(run_every="0.9s")
            def _poll_live_snapshot() -> None:
                if _ready_fn(selection.owner, selection.db_path, get_data_version(selection.db_path)):
                    st.session_state.pop("_live_poll_started_at", None)
                    st.session_state.pop("_live_poll_timed_out", None)
                    st.rerun(scope="app")
                elif (_time.monotonic() - _poll_start) > 45.0:
                    st.session_state.pop("_live_poll_started_at", None)
                    st.session_state["_live_poll_timed_out"] = True
                    st.rerun(scope="app")

            _poll_live_snapshot()
    elif not is_live_refreshing:
        st.session_state.pop("_live_poll_started_at", None)
        st.session_state.pop("_live_poll_timed_out", None)


if __name__ == "__main__":
    main()
