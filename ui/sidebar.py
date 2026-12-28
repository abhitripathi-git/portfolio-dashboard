"""Sidebar controls: owner/account filter, live price refresh, sync, and server restart."""

from __future__ import annotations

from dataclasses import dataclass
import html
from pathlib import Path
from typing import Any

import streamlit as st

from config import DB_PATH, DEFAULT_OWNERS
from core.db import init_db, list_accounts
from core.server_control import (
    get_last_smart_sync_result,
    record_smart_sync_result,
    schedule_server_restart,
    smart_sync,
)
from ui.data_service import invalidate_all_caches, load_db_status
from ui.formatters import inject_privacy_mask_css


def _resolve_server_port() -> int:
    """Resolve active Streamlit server port from Host header or server option."""
    host_hdr = ""
    try:
        host_hdr = str(st.context.headers.get("Host", "") or "")
    except Exception:
        host_hdr = ""
    if ":" in host_hdr:
        try:
            return int(host_hdr.rsplit(":", 1)[1])
        except ValueError:
            pass
    return int(st.get_option("server.port") or 8501)


def _trigger_ui_restart(message: str = "Restarting dashboard server…") -> None:
    """Schedule server restart and show a clean auto-reload overlay."""
    schedule_server_restart(port=_resolve_server_port(), delay_seconds=0.35)
    st.html(
        "<style>"
        "div[data-testid='stDialog'],div[role='dialog'],[data-testid='stStatusWidget']{display:none!important;}"
        "#__agy_restart_ov{position:fixed;inset:0;z-index:999999;background:rgba(15,23,42,0.92);"
        "color:#f8fafc;display:flex;flex-direction:column;align-items:center;justify-content:center;"
        "font-family:system-ui,-apple-system,sans-serif;gap:0.5rem;backdrop-filter:blur(6px);}"
        "</style>"
        "<div id='__agy_restart_ov'>"
        f"<div style='font-size:1.15rem;font-weight:600;'>{html.escape(message)}</div>"
        "<div style='font-size:0.88rem;opacity:0.75;'>Waiting for fresh server process &amp; reloading automatically</div>"
        "</div>"
        "<script>(function(){"
        "const u=window.location.href;"
        "async function p(){"
        "try{const r=await fetch(u,{cache:'no-store'});if(r.ok){window.location.reload();return;}}catch(e){}"
        "setTimeout(p,300);"
        "}"
        "setTimeout(p,900);"
        "})();</script>",
        unsafe_allow_javascript=True,
    )
    st.stop()


@dataclass
class SidebarSelection:
    owner: str | None  # None means All (Combined)
    owner_label: str
    account_id: int | None
    account_label: str
    db_path: Path
    is_demo_mode: bool
    db_status: dict[str, Any]


def render_sidebar() -> SidebarSelection:
    """Render clean sidebar controls and return active filter & DB selection."""
    with st.sidebar:
        st.title(":material/insights: Portfolio Lens")
        st.caption("Family Equity & Mutual Fund Analytics")

        active_db: Path = DB_PATH
        init_db(db_path=active_db, seed_default_owners=True)

        accounts = list_accounts(db_path=active_db)
        distinct_owners = sorted(
            {a["owner"] for a in accounts if a.get("owner")} | set(DEFAULT_OWNERS)
        )

        st.divider()
        st.subheader(":material/person: Portfolio Scope")

        owner_options = ["All (Combined)"] + distinct_owners
        selected_owner_opt = st.selectbox(
            "Owner",
            options=owner_options,
            index=0,
            key="sidebar_owner_select",
        )
        owner_val: str | None = None if selected_owner_opt == "All (Combined)" else selected_owner_opt
        owner_label = "Combined" if owner_val is None else owner_val

        filtered_accounts = (
            accounts
            if owner_val is None
            else [a for a in accounts if a["owner"].lower() == owner_val.lower()]
        )
        acct_options: list[tuple[int | None, str]] = [(None, "All Accounts")]
        for acct in filtered_accounts:
            acct_options.append(
                (int(acct["id"]), f"{acct['account_name']} ({acct['broker']})")
            )

        selected_acct_pair = st.selectbox(
            "Account",
            options=acct_options,
            format_func=lambda item: item[1],
            index=0,
            key="sidebar_account_select",
        )
        account_id, account_label = selected_acct_pair

        st.divider()
        st.caption("Sync & Actions")
        b_refresh, b_restart = st.columns(2, gap="small")
        with b_refresh:
            if st.button("Refresh", icon=":material/sync:", width="stretch", type="primary", key="sidebar_refresh_btn", help="Clear live price & NAV cache and fetch fresh quotes"):
                invalidate_all_caches(clear_live_market=True)
                st.toast("Cleared live price & NAV cache — fetching fresh quotes.")
                st.rerun()
        with b_restart:
            if st.button(
                "Restart",
                icon=":material/restart_alt:",
                width="stretch",
                key="sidebar_restart_btn",
                help="Restart the dashboard server and automatically run Smart Sync in the background.",
            ):
                _trigger_ui_restart("Restarting dashboard server…")

        def _handle_sync_result(res: dict[str, object]) -> None:
            record_smart_sync_result(active_db, res)
            st.session_state["sidebar_backup_msg"] = str(res.get("message", ""))
            status = res.get("status")
            if status in ("pulled", "up_to_date", "pushed"):
                if status == "pulled":
                    invalidate_all_caches(clear_live_market=False)
                st.toast(str(res.get("message", "Synced")))
            elif status == "conflict":
                st.toast("Sync conflict — choose Keep Local or Use Cloud", icon="⚠️")
            else:
                st.toast(str(res.get("message", "Sync check needed")), icon="⚠️")
            # Always restart when code updated on disk, even if DB sync had a warning/conflict
            if res.get("code_updated"):
                _trigger_ui_restart("Code updated — restarting server…")
            if status == "pulled":
                st.rerun()

        if st.button(
            "Sync",
            icon=":material/cloud_sync:",
            width="stretch",
            key="sidebar_smart_sync_btn",
            help="3-way Smart Sync: auto-pushes local changes, auto-pulls cloud changes, or pauses on conflict. Also runs automatically on Restart.",
        ):
            with st.spinner("Running 3-way Smart Sync..."):
                _handle_sync_result(smart_sync(active_db))

        last_sync = get_last_smart_sync_result(active_db) or {}
        if last_sync.get("status") == "conflict":
            st.warning(str(last_sync.get("message", "Sync conflict detected.")))
            c_keep, c_cloud = st.columns(2, gap="small")
            with c_keep:
                if st.button("Keep Local", icon=":material/upload:", key="sidebar_sync_keep_local", width="stretch"):
                    with st.spinner("Pushing local DB to cloud..."):
                        _handle_sync_result(smart_sync(active_db, force_direction="push"))
            with c_cloud:
                if st.button("Use Cloud", icon=":material/download:", key="sidebar_sync_use_cloud", width="stretch"):
                    with st.spinner("Restoring cloud DB (local backed up)..."):
                        _handle_sync_result(smart_sync(active_db, force_direction="pull"))
        else:
            status_msg = st.session_state.get("sidebar_backup_msg") or str(last_sync.get("message") or "")
            if status_msg:
                st.caption(status_msg)
            if last_sync.get("status") == "syncing":
                @st.fragment(run_every="1.5s")
                def _poll_startup_sync() -> None:
                    cur = get_last_smart_sync_result(active_db) or {}
                    if cur.get("status") != "syncing":
                        if cur.get("status") == "pulled":
                            invalidate_all_caches(clear_live_market=False)
                        st.rerun(scope="app")

                _poll_startup_sync()

        st.divider()
        privacy_on = st.toggle(
            "Privacy Mode (Hide ₹)",
            value=False,
            key="sidebar_privacy_mode",
            help="Blur ₹ amounts and tables for safe screenshots or screen-sharing (hover to peek).",
        )
        inject_privacy_mask_css(bool(privacy_on))

        db_status = load_db_status(active_db)

    return SidebarSelection(
        owner=owner_val,
        owner_label=owner_label,
        account_id=account_id,
        account_label=account_label,
        db_path=active_db,
        is_demo_mode=False,
        db_status=db_status,
    )
