"""Sidebar controls: owner/account filter, live price refresh, sync, and server restart."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import streamlit as st

from config import DB_PATH, DEFAULT_OWNERS
from core.db import init_db, list_accounts
from core.server_control import pull_online, schedule_server_restart, sync_online
from ui.data_service import invalidate_all_caches, load_db_status
from ui.formatters import inject_privacy_mask_css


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
            "Account (optional)",
            options=acct_options,
            format_func=lambda item: item[1],
            index=0,
            key="sidebar_account_select",
        )
        account_id, account_label = selected_acct_pair

        st.divider()
        st.caption("Sync & Actions")
        b_refresh, b_restart = st.columns(2)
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
                help="Kills the running Streamlit server and starts a fresh instance automatically.",
            ):
                host_hdr = ""
                try:
                    host_hdr = str(st.context.headers.get("Host", "") or "")
                except Exception:
                    host_hdr = ""
                port_val: int | None = None
                if ":" in host_hdr:
                    try:
                        port_val = int(host_hdr.rsplit(":", 1)[1])
                    except ValueError:
                        port_val = None
                port = port_val or int(st.get_option("server.port") or 8501)
                schedule_server_restart(port=port, delay_seconds=0.35)
                st.html(
                    "<style>"
                    "div[data-testid='stDialog'],div[role='dialog'],[data-testid='stStatusWidget']{display:none!important;}"
                    "#__agy_restart_ov{position:fixed;inset:0;z-index:999999;background:rgba(15,23,42,0.92);"
                    "color:#f8fafc;display:flex;flex-direction:column;align-items:center;justify-content:center;"
                    "font-family:system-ui,-apple-system,sans-serif;gap:0.5rem;backdrop-filter:blur(6px);}"
                    "</style>"
                    "<div id='__agy_restart_ov'>"
                    "<div style='font-size:1.15rem;font-weight:600;'>Restarting dashboard server…</div>"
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

        c_sync, c_pull = st.columns(2)
        with c_sync:
            if st.button(
                "Sync Online",
                icon=":material/cloud_sync:",
                width="stretch",
                key="sidebar_sync_online_btn",
                help="Push portfolio.db to Google Drive + private GitHub data repo, and push code to GitHub.",
            ):
                with st.spinner("Syncing DB & code..."):
                    sync_res = sync_online(active_db)
                if sync_res.get("ok"):
                    st.toast("Synced DB & code online")
                else:
                    st.toast("Partial sync (check note below)", icon="⚠️")
                st.session_state["sidebar_backup_msg"] = str(sync_res.get("message", ""))

        with c_pull:
            if st.button(
                "Pull Latest",
                icon=":material/cloud_download:",
                width="stretch",
                key="sidebar_pull_latest_btn",
                help="Pull latest code from GitHub and restore latest portfolio.db from Data Repo / Google Drive.",
            ):
                with st.spinner("Pulling latest code & DB..."):
                    pull_res = pull_online(active_db)
                invalidate_all_caches(clear_live_market=False)
                st.session_state["sidebar_backup_msg"] = str(pull_res.get("message", ""))
                if pull_res.get("ok"):
                    if pull_res.get("code_updated"):
                        host_hdr = ""
                        try:
                            host_hdr = str(st.context.headers.get("Host", "") or "")
                        except Exception:
                            host_hdr = ""
                        port_val: int | None = None
                        if ":" in host_hdr:
                            try:
                                port_val = int(host_hdr.rsplit(":", 1)[1])
                            except ValueError:
                                port_val = None
                        port = port_val or int(st.get_option("server.port") or 8501)
                        schedule_server_restart(port=port, delay_seconds=0.35)
                        st.toast("Pulled latest code & DB — restarting server automatically...")
                        st.html("<script>setTimeout(()=>window.location.reload(), 1400);</script>", unsafe_allow_javascript=True)
                        st.stop()
                    st.toast("Pulled latest DB snapshot")
                    st.rerun()
                else:
                    st.toast("Pull check needed (see note below)", icon="⚠️")

        if st.session_state.get("sidebar_backup_msg"):
            st.caption(st.session_state["sidebar_backup_msg"])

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
