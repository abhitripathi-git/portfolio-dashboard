"""Alternative & Fixed Assets tab: Retirement/PPF, Real Estate, Net Worth mix, and live SQLite editor."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from config import DEFAULT_OWNERS
from core.db import list_accounts, save_other_assets
from ui.components import (
    build_breakdown_card_html,
    build_segmented_bar_html,
    render_attention_strip,
    render_card_row,
    render_kpi_grid,
)
from ui.data_service import get_cached_tab_metadata, get_data_version, invalidate_all_caches
from ui.formatters import (
    format_inr,
    format_inr_compact,
    format_pct,
)
from ui.sidebar import SidebarSelection


def render_alt_assets_tab(snapshot: dict[str, Any], selection: SidebarSelection) -> None:
    """Render the dedicated Alternative & Fixed Assets + Total Net Worth tab."""
    db_path: Path = selection.db_path
    totals = snapshot.get("totals", {})
    eq_val = float(totals.get("equity_current_value", 0.0))
    mf_val = float(totals.get("mf_current_value", 0.0))
    market_val = float(totals.get("current_value", 0.0))

    other_rows = get_cached_tab_metadata(
        owner=selection.owner,
        account_id=selection.account_id,
        db_path_str=str(db_path),
        version=get_data_version(db_path),
    )["other_rows"]
    alt_invested = sum(float(r.get("invested_value") or 0.0) for r in other_rows)
    alt_current = sum(float(r.get("current_value") or 0.0) for r in other_rows)
    alt_gain = alt_current - alt_invested
    alt_gain_pct = (alt_gain / alt_invested * 100.0) if alt_invested > 0 else 0.0

    ret_val = sum(
        float(r.get("current_value") or 0.0)
        for r in other_rows
        if "retirement" in str(r.get("category") or "").lower()
        or "ppf" in str(r.get("category") or "").lower()
    )
    re_val = sum(
        float(r.get("current_value") or 0.0)
        for r in other_rows
        if "real estate" in str(r.get("category") or "").lower()
        or "land" in str(r.get("category") or "").lower()
    )
    other_cat_val = max(0.0, alt_current - ret_val - re_val)
    total_net_worth = market_val + (alt_current if selection.account_id is None else 0.0)
    alt_share_pct = (alt_current / total_net_worth * 100.0) if (selection.account_id is None and total_net_worth > 0) else 0.0

    st.subheader("Alternative & Fixed Assets")
    st.caption(
        "Long-term static wealth (NPS, EPFO, PPF, Real Estate & Land) tracked separately from daily market analytics "
        "and rolled into Total Family Net Worth. Update valuations inline below and click Save."
    )

    render_kpi_grid(
        [
            {
                "label": "Retirement & PPF",
                "value": format_inr(ret_val),
                "sub": "NPS · EPFO · PPF",
                "tone": "neu",
            },
            {
                "label": "Real Estate & Land",
                "value": format_inr(re_val),
                "sub": "Residential · Land Parcels",
                "tone": "neu",
            },
            {
                "label": "Alternative Subtotal",
                "value": format_inr(alt_current),
                "sub": f"Gain: {format_inr_compact(alt_gain)} ({format_pct(alt_gain_pct)})" if alt_invested > 0 else "Add cost basis for gain %",
                "tone": "pos" if alt_gain > 0 else ("neg" if alt_gain < 0 else "neu"),
            },
            {
                "label": "Combined Net Worth",
                "value": format_inr(total_net_worth),
                "sub": f"Market: {format_inr_compact(market_val)} · Alt: {alt_share_pct:.1f}%",
                "tone": "neu",
            },
        ],
        cols=4,
    )

    today = date.today()
    stale_names = []
    for r in other_rows:
        if float(r.get("current_value") or 0.0) <= 0:
            continue
        dt_str = str(r.get("as_of_date") or "")[:10]
        try:
            if (today - date.fromisoformat(dt_str)).days > 180:
                stale_names.append(str(r.get("name") or "?"))
        except ValueError:
            stale_names.append(str(r.get("name") or "?"))
    if stale_names:
        render_attention_strip(
            [{"tone": "warn", "text": f"Stale valuations (>6m): {', '.join(stale_names[:3])}" + (f" +{len(stale_names) - 3} more" if len(stale_names) > 3 else "")}]
        )

    # Clean symmetrical 50/50 Net Worth Composition Bar + Category Breakdown Card
    if alt_current > 0 and selection.account_id is None and total_net_worth > 0:
        nw_html = build_segmented_bar_html(
            title="Total Net Worth Composition",
            subtitle=f"{format_inr_compact(total_net_worth)} combined",
            segments=[
                {"label": "Direct Equity & ETFs", "value": eq_val, "color": "#3B6FD8"},
                {"label": "Mutual Funds", "value": mf_val, "color": "#2B8A78"},
                {"label": "Retirement & PPF", "value": ret_val, "color": "#C4843D"},
                {"label": "Real Estate & Land", "value": re_val, "color": "#6C63AC"},
                {"label": "Fixed / Other", "value": other_cat_val, "color": "#94A3B8"},
            ],
        )
        cat_groups: dict[str, dict[str, float]] = {}
        for r in other_rows:
            cat = str(r.get("category") or "Other")
            grp = cat_groups.setdefault(cat, {"count": 0.0, "invested": 0.0, "current": 0.0})
            grp["count"] += 1
            grp["invested"] += float(r.get("invested_value") or 0.0)
            grp["current"] += float(r.get("current_value") or 0.0)
        cat_rows = [
            {
                "label": k,
                "count": int(v["count"]),
                "invested": v["invested"],
                "current": v["current"],
                "weight_pct": (v["current"] / alt_current * 100.0) if alt_current > 0 else 0.0,
                "pnl_pct": ((v["current"] - v["invested"]) / v["invested"] * 100.0) if v["invested"] > 0 else None,
            }
            for k, v in sorted(cat_groups.items(), key=lambda x: x[1]["current"], reverse=True)
        ]
        cat_html = build_breakdown_card_html(
            title="Alt Asset Categories",
            subtitle=f"Share of alt bucket · {format_inr_compact(alt_current)}",
            rows=cat_rows,
            bar_color="#C4843D",
        )
        render_card_row(nw_html, cat_html)

    @st.fragment
    def _render_alt_assets_editor() -> None:
        st.divider()
        st.markdown("##### Edit & Add Alternative Assets")
        alt_show_meta = st.toggle(
            "Show valuation date & notes",
            value=False,
            key=f"alt_show_meta_{selection.owner or 'all'}",
        )
        db_owners = [str(a.get("owner") or "").strip() for a in list_accounts(db_path=db_path)]
        row_owners = [str(r.get("owner") or "").strip() for r in other_rows]
        owner_opts = sorted({*DEFAULT_OWNERS, "Joint", *(o for o in db_owners + row_owners if o)})
        all_editor_cols = ["owner", "name", "category", "invested_value", "current_value", "as_of_date", "notes"]
        visible_cols = (
            all_editor_cols
            if alt_show_meta
            else (["owner"] if selection.owner is None else []) + ["name", "category", "invested_value", "current_value"]
        )
        alt_df = pd.DataFrame(other_rows)[visible_cols].copy() if other_rows else pd.DataFrame(columns=visible_cols)

        edited_alt_df = st.data_editor(
            alt_df,
            key=f"other_assets_editor_{selection.owner or 'all'}_{'meta' if alt_show_meta else 'compact'}",
            width="stretch",
            hide_index=True,
            num_rows="dynamic",
            column_config={
                "owner": st.column_config.SelectboxColumn(
                    "Owner",
                    options=owner_opts,
                    required=True,
                    default=selection.owner or "Abhishek",
                ),
                "name": st.column_config.TextColumn("Asset Name", required=True, width="large"),
                "category": st.column_config.SelectboxColumn(
                    "Category",
                    options=["Retirement & PPF", "Real Estate & Land", "Fixed Income", "Other"],
                    required=True,
                    default="Retirement & PPF",
                ),
                "invested_value": st.column_config.NumberColumn(
                    "Invested / Cost (₹)", min_value=0.0, format="₹%,.0f", default=0.0
                ),
                "current_value": st.column_config.NumberColumn(
                    "Current Est. Value (₹)", min_value=0.0, format="₹%,.0f", default=0.0
                ),
                "as_of_date": st.column_config.TextColumn("Valuation Date", default=date.today().isoformat()),
                "notes": st.column_config.TextColumn("Notes / Folio / Unit"),
            },
        )

        btn_col, msg_col = st.columns([1.2, 3], vertical_alignment="center")
        with btn_col:
            if st.button(
                "Save Alternative Assets",
                type="primary",
                icon=":material/save:",
                width="stretch",
                key=f"save_alt_btn_{selection.owner or 'all'}",
            ):
                existing_meta = {
                    (str(r.get("owner") or "").strip().lower(), str(r.get("name") or "").strip().lower()): r
                    for r in other_rows
                }
                payload: list[dict[str, Any]] = []
                for idx, row in enumerate(edited_alt_df.to_dict(orient="records")):
                    nm = "" if pd.isna(row.get("name")) else str(row.get("name")).strip()
                    if not nm:
                        continue
                    ow = "" if pd.isna(row.get("owner")) else str(row.get("owner")).strip()
                    eff_ow = ow or selection.owner or "Abhishek"
                    prev = existing_meta.get((eff_ow.lower(), nm.lower())) or (other_rows[idx] if idx < len(other_rows) and not alt_show_meta else {})
                    cat = "" if pd.isna(row.get("category")) else str(row.get("category")).strip()
                    inv_v = 0.0 if pd.isna(row.get("invested_value")) else float(row.get("invested_value"))
                    cur_v = 0.0 if pd.isna(row.get("current_value")) else float(row.get("current_value"))
                    dt_v = (
                        ("" if pd.isna(row.get("as_of_date")) else str(row.get("as_of_date")).strip())
                        if "as_of_date" in row
                        else str(prev.get("as_of_date") or "").strip()
                    )
                    note_v = (
                        ("" if pd.isna(row.get("notes")) else str(row.get("notes")).strip())
                        if "notes" in row
                        else str(prev.get("notes") or "").strip()
                    )
                    payload.append(
                        {
                            "owner": eff_ow,
                            "name": nm,
                            "category": cat or "Other",
                            "invested_value": inv_v,
                            "current_value": cur_v,
                            "as_of_date": dt_v or date.today().isoformat(),
                            "notes": note_v,
                            "extra_data": prev.get("extra_data") if isinstance(prev.get("extra_data"), dict) else {},
                        }
                    )
                res = save_other_assets(payload, owner=selection.owner, replace_scope=True, db_path=db_path)
                invalidate_all_caches(clear_live_market=False)
                st.session_state["other_assets_saved_msg"] = f"Saved {res['saved']} alternative asset(s) to database."
                st.rerun(scope="app")
        with msg_col:
            saved_msg = st.session_state.pop("other_assets_saved_msg", None)
            if saved_msg:
                st.success(saved_msg)

    _render_alt_assets_editor()
