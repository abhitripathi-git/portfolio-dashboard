"""Holdings & Movers tab: Equity & MF tables with extra_data and gainers/losers chart."""

from __future__ import annotations

from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from core.analytics import compute_fee_drag
from ui.components import render_kpi_grid
from ui.data_service import get_cached_tab_metadata, get_data_version
from ui.formatters import (
    GAIN_COLOR,
    LOSS_COLOR,
    expand_extra_data_columns,
    format_inr_compact,
    short_scheme_name,
    style_plotly_fig,
)
from ui.sidebar import SidebarSelection


@st.fragment
def _render_movers_chart(holdings: list[dict[str, Any]]) -> None:
    st.subheader("Top Gainers & Top Losers")
    if not holdings:
        st.caption("No holdings available to chart movers.")
        return

    c_metric, c_scope = st.columns([1.2, 1.0], vertical_alignment="center")
    with c_metric:
        metric_choice = st.radio(
            "Rank By",
            options=["Unrealized P&L %", "Unrealized P&L ₹", "Day Change %"],
            horizontal=True,
            key="movers_metric_radio",
        )
    with c_scope:
        scope_choice = st.radio(
            "Asset Scope",
            options=["All Holdings", "Equities Only", "Mutual Funds Only"],
            horizontal=True,
            key="movers_scope_radio",
        )

    filtered = holdings
    if scope_choice == "Equities Only":
        filtered = [h for h in holdings if h.get("asset_class") == "EQUITY"]
    elif scope_choice == "Mutual Funds Only":
        filtered = [h for h in holdings if h.get("asset_class") == "MF"]

    if not filtered:
        st.caption("No positions match the selected asset scope.")
        return

    field_map = {
        "Unrealized P&L %": "unrealized_pnl_pct",
        "Unrealized P&L ₹": "unrealized_pnl",
        "Day Change %": "day_change_pct",
    }
    field = field_map[metric_choice]

    # Aggregate by symbol/scheme across accounts so Combined view doesn't duplicate tickers
    agg: dict[str, dict[str, Any]] = {}
    for h in filtered:
        is_eq = h.get("asset_class") == "EQUITY"
        label = str(h.get("symbol")) if is_eq else str(h.get("scheme_name", ""))[:32]
        entry = agg.setdefault(
            label,
            {
                "label": label,
                "invested": 0.0,
                "current": 0.0,
                "pnl": 0.0,
                "day_change": 0.0,
            },
        )
        entry["invested"] += float(h.get("invested_value", 0.0))
        entry["current"] += float(h.get("current_value", 0.0))
        entry["pnl"] += float(h.get("unrealized_pnl", 0.0))
        entry["day_change"] += float(h.get("day_change", 0.0))

    items: list[dict[str, Any]] = []
    for e in agg.values():
        inv = e["invested"]
        prev = e["current"] - e["day_change"]
        if field == "unrealized_pnl_pct":
            val = (e["pnl"] / inv * 100.0) if inv > 0 else 0.0
        elif field == "unrealized_pnl":
            val = e["pnl"]
        else:
            val = (e["day_change"] / prev * 100.0) if prev > 0 else 0.0
        items.append({"label": e["label"], "value": round(val, 2), "pnl": e["pnl"]})

    gainers = sorted([x for x in items if x["value"] > 0], key=lambda x: x["value"], reverse=True)[:8]
    losers = sorted([x for x in items if x["value"] < 0], key=lambda x: x["value"])[:8]

    if not gainers and not losers:
        st.caption("All positions currently have 0% change for the selected metric.")
        return

    combined = list(reversed(losers)) + list(reversed(gainers))
    labels = [x["label"] for x in combined]
    vals = [x["value"] for x in combined]
    colors = [GAIN_COLOR if v >= 0 else LOSS_COLOR for v in vals]
    is_pct = metric_choice != "Unrealized P&L ₹"
    text_labels = [f"{v:+.2f}%" if is_pct else f"₹{v:+,.0f}" for v in vals]

    fig = go.Figure(
        go.Bar(
            x=vals,
            y=labels,
            orientation="h",
            marker_color=colors,
            text=text_labels,
            textposition="outside",
            hovertemplate="%{y}: %{text}<extra></extra>",
        )
    )
    fig.add_vline(x=0, line_color="rgba(148,163,184,0.6)", line_width=1)
    style_plotly_fig(
        fig,
        title=f"Movers by {metric_choice}",
        height=max(340, 28 * len(combined) + 110),
        hovermode="closest",
    )
    if vals:
        lo = min(0.0, min(vals))
        hi = max(0.0, max(vals))
        span = max(hi - lo, 1.0)
        fig.update_xaxes(range=[lo - (span * 0.22 if lo < 0 else span * 0.04), hi + span * 0.26])
    fig.update_layout(xaxis_title=metric_choice, yaxis_title="")
    st.plotly_chart(fig, width="stretch")


def render_holdings_tab(snapshot: dict[str, Any], selection: SidebarSelection) -> None:
    """Render the Holdings & Movers tab."""
    eq_holdings: list[dict[str, Any]] = snapshot.get("equity_holdings", [])
    mf_holdings: list[dict[str, Any]] = snapshot.get("mf_holdings", [])
    all_holdings: list[dict[str, Any]] = snapshot.get("holdings", [])

    # 1. Equity Holdings Table
    @st.fragment
    def _render_equity_holdings_section() -> None:
        st.subheader(f"Equity Holdings ({len(eq_holdings)})")
        if not eq_holdings:
            st.info("No equity holdings found for this selection.")
            return
        fc_eq1, fc_eq2, fc_eq3 = st.columns([1.8, 0.85, 0.95], vertical_alignment="bottom")
        with fc_eq1:
            search_eq = st.text_input(
                "Search equities",
                placeholder="Symbol, company, owner, advisory, or custom field...",
                key="eq_holdings_search",
            ).strip().lower()
        with fc_eq2:
            region_options = sorted({str(h.get("region") or "India").strip() for h in eq_holdings})
            region_filter = st.multiselect(
                "Region",
                options=region_options,
                default=region_options,
                key="eq_region_filter",
            )
        with fc_eq3:
            adv_options = sorted({str(h.get("advisory_source") or "Self").strip() for h in eq_holdings})
            adv_filter = st.multiselect(
                "Advisory Source",
                options=adv_options,
                default=adv_options,
                key="eq_advisory_filter",
            )

        eq_df, eq_extra_cols = expand_extra_data_columns(
            eq_holdings,
            reserved_keys={
                "owner", "account_name", "symbol", "company_name", "asset_type", "exchange",
                "region", "advisory_source", "advisory_notes",
                "quantity", "avg_price", "current_price", "invested_value",
                "current_value", "unrealized_pnl", "unrealized_pnl_pct",
                "day_change", "day_change_pct", "weight_pct",
            },
        )
        if "region" in eq_df.columns:
            norm_reg = eq_df["region"].fillna("India").astype(str).str.strip().replace("", "India")
            eq_df = eq_df[norm_reg.isin(region_filter)]
        if "advisory_source" in eq_df.columns:
            norm_adv = eq_df["advisory_source"].fillna("Self").astype(str).str.strip().replace("", "Self")
            eq_df = eq_df[norm_adv.isin(adv_filter)]
        if search_eq:
            mask = eq_df.astype(str).apply(lambda col: col.str.lower().str.contains(search_eq, regex=False, na=False)).any(axis=1)
            eq_df = eq_df[mask]

        eq_show_all = st.toggle(
            "Show detailed columns (Company, Account, Advisory, Type, Extra)",
            value=False,
            key="eq_show_details",
        )
        compact_eq_cols = (["owner"] if selection.owner is None else []) + [
            "symbol", "quantity", "avg_price", "current_price",
            "invested_value", "current_value", "unrealized_pnl",
            "unrealized_pnl_pct", "day_change_pct", "weight_pct",
        ]
        detailed_eq_cols = [
            "owner", "account_name", "symbol", "company_name", "asset_type", "region",
            "advisory_source", "advisory_notes", "exchange", "quantity",
            "avg_price", "current_price", "invested_value",
            "current_value", "unrealized_pnl", "unrealized_pnl_pct",
            "day_change_pct", "weight_pct", *eq_extra_cols,
        ]
        target_eq_cols = detailed_eq_cols if eq_show_all else compact_eq_cols
        show_eq_cols = [c for c in target_eq_cols if c in eq_df.columns]
        st.dataframe(
            eq_df[show_eq_cols],
            width="stretch",
            hide_index=True,
            column_config={
                "owner": "Owner",
                "account_name": "Account",
                "symbol": "Symbol",
                "company_name": "Company",
                "asset_type": "Type",
                "region": "Region",
                "advisory_source": "Advisory",
                "advisory_notes": "Advisory Notes",
                "exchange": "Exch",
                "quantity": st.column_config.NumberColumn("Qty", format="%.2f"),
                "avg_price": st.column_config.NumberColumn("Avg Price (₹)", format="₹%.2f"),
                "current_price": st.column_config.NumberColumn("LTP (₹)", format="₹%.2f"),
                "invested_value": st.column_config.NumberColumn("Invested (₹)", format="₹%,.0f"),
                "current_value": st.column_config.NumberColumn("Current (₹)", format="₹%,.0f"),
                "unrealized_pnl": st.column_config.NumberColumn("P&L (₹)", format="₹%,.0f"),
                "unrealized_pnl_pct": st.column_config.NumberColumn("P&L %", format="%.2f%%"),
                "day_change_pct": st.column_config.NumberColumn("Day %", format="%.2f%%"),
                "weight_pct": st.column_config.NumberColumn("Weight %", format="%.2f%%"),
            },
        )
        st.download_button(
            "Download Equity Holdings CSV",
            icon=":material/download:",
            data=eq_df[show_eq_cols].to_csv(index=False).encode("utf-8"),
            file_name=f"equity_holdings_{selection.owner_label.lower()}.csv",
            mime="text/csv",
            key="dl_eq_holdings_csv",
            width="stretch",
        )

    _render_equity_holdings_section()

    st.divider()

    # 2. Mutual Fund Holdings Table
    @st.fragment
    def _render_mf_holdings_section() -> None:
        st.subheader(f"Mutual Fund Holdings ({len(mf_holdings)})")
        if not mf_holdings:
            st.info("No mutual fund holdings found for this selection.")
            return
        c_mf_view, c_mf_base = st.columns([1.2, 1.3], vertical_alignment="center")
        with c_mf_view:
            mf_view = st.segmented_control(
                "MF View",
                options=["Grouped by Fund", "Account Split"],
                default="Grouped by Fund" if selection.owner is None else "Account Split",
                key="mf_exposure_view",
                label_visibility="collapsed",
            ) or "Grouped by Fund"
        with c_mf_base:
            weight_base = st.segmented_control(
                "Weight % Denominator",
                options=["Net Worth", "India Equity", "MF Book"],
                default="Net Worth",
                key="mf_weight_base",
                label_visibility="collapsed",
            ) or "Net Worth"

        fin_total = float(snapshot.get("totals", {}).get("current_value") or 0.0)
        meta = get_cached_tab_metadata(
            owner=selection.owner,
            account_id=selection.account_id,
            db_path_str=str(selection.db_path),
            version=get_data_version(selection.db_path),
        )
        alt_total = sum(float(r.get("current_value") or 0.0) for r in meta["other_rows"]) if selection.account_id is None else 0.0
        net_worth_total = fin_total + alt_total
        india_eq_total = sum(
            float(h.get("current_value") or 0.0)
            for h in all_holdings
            if str(h.get("region") or "India").strip().lower() != "foreign"
        )
        mf_book_total = sum(float(m.get("current_value") or 0.0) for m in mf_holdings)

        denom_map = {
            "Net Worth": net_worth_total,
            "India Equity": india_eq_total,
            "MF Book": mf_book_total,
        }
        denom = denom_map.get(weight_base, net_worth_total)
        st.caption(f"`Weight %` = share of **{weight_base}** ({format_inr_compact(denom)})")

        if mf_view == "Grouped by Fund":
            raw_mf = pd.DataFrame(mf_holdings)
            raw_mf["owner_clean"] = raw_mf["owner"].fillna("Unknown").astype(str)
            grp = (
                raw_mf.groupby("scheme_name", as_index=False)
                .agg(
                    invested_value=("invested_value", "sum"),
                    current_value=("current_value", "sum"),
                    unrealized_pnl=("unrealized_pnl", "sum"),
                )
                .sort_values("current_value", ascending=False)
                .reset_index(drop=True)
            )
            grp["unrealized_pnl_pct"] = grp.apply(
                lambda r: (r["unrealized_pnl"] / r["invested_value"] * 100.0) if r["invested_value"] > 0 else 0.0,
                axis=1,
            )
            grp["weight_pct"] = grp["current_value"].apply(
                lambda v: (v / denom * 100.0) if denom > 0 else 0.0
            )

            # Stacked horizontal bar showing Abhishek vs Tanu split inside each Fund bar
            owner_piv = raw_mf.pivot_table(
                index="scheme_name",
                columns="owner_clean",
                values="current_value",
                aggfunc="sum",
                fill_value=0.0,
            )
            chart_schemes = grp["scheme_name"].tolist()[::-1]
            raw_labels = [short_scheme_name(s, max_len=32) for s in chart_schemes]
            seen_lbl: dict[str, int] = {}
            short_labels: list[str] = []
            for base_lbl in raw_labels:
                cnt = seen_lbl.get(base_lbl, 0)
                seen_lbl[base_lbl] = cnt + 1
                short_labels.append(base_lbl if cnt == 0 else f"{base_lbl[:30]} ({cnt + 1})")
            palette = ["#0F766E", "#2563EB", "#D97706", "#7C3AED"]
            fig = go.Figure()
            owner_cols = list(owner_piv.columns)
            for idx, own_name in enumerate(owner_cols):
                vals = [float(owner_piv.loc[s, own_name]) for s in chart_schemes]
                pcts = [(v / denom * 100.0) if denom > 0 else 0.0 for v in vals]
                fig.add_trace(
                    go.Bar(
                        name=own_name,
                        y=short_labels,
                        x=pcts,
                        orientation="h",
                        marker_color=palette[idx % len(palette)],
                        customdata=[[format_inr_compact(v), f"{p:.2f}%"] for v, p in zip(vals, pcts)],
                        hovertemplate="%{y}<br>" + own_name + ": %{customdata[0]} (%{customdata[1]})<extra></extra>",
                    )
                )
            # Annotate total value + % at the end of each stacked bar
            tot_pcts = [float(grp.loc[grp["scheme_name"] == s, "weight_pct"].iloc[0]) for s in chart_schemes]
            tot_vals = [float(grp.loc[grp["scheme_name"] == s, "current_value"].iloc[0]) for s in chart_schemes]
            fig.add_trace(
                go.Scatter(
                    x=tot_pcts,
                    y=short_labels,
                    mode="text",
                    text=[f"  {format_inr_compact(v)} ({p:.1f}%)" for v, p in zip(tot_vals, tot_pcts)],
                    textposition="middle right",
                    cliponaxis=False,
                    showlegend=False,
                    hoverinfo="skip",
                    textfont=dict(size=11),
                )
            )
            fig.update_layout(barmode="stack")
            fig = style_plotly_fig(
                fig,
                title=f"Fund Exposure as % of {weight_base} (Stacked by Owner)",
                height=max(300, len(chart_schemes) * 34 + 110),
                hovermode="closest",
            )
            max_pct = max(tot_pcts) if tot_pcts else 10.0
            fig.update_xaxes(title_text=f"% of {weight_base}", range=[0, max(max_pct, 1.0) * 1.40])
            st.plotly_chart(fig, width="stretch")

            st.dataframe(
                grp[["scheme_name", "invested_value", "current_value", "unrealized_pnl", "unrealized_pnl_pct", "weight_pct"]],
                width="stretch",
                hide_index=True,
                column_config={
                    "scheme_name": "Scheme",
                    "invested_value": st.column_config.NumberColumn("Invested (₹)", format="₹%,.0f"),
                    "current_value": st.column_config.NumberColumn("Current (₹)", format="₹%,.0f"),
                    "unrealized_pnl": st.column_config.NumberColumn("P&L (₹)", format="₹%,.0f"),
                    "unrealized_pnl_pct": st.column_config.NumberColumn("P&L %", format="%.2f%%"),
                    "weight_pct": st.column_config.NumberColumn("Weight %", format="%.2f%%"),
                },
            )
            st.download_button(
                "Download MF Holdings CSV",
                icon=":material/download:",
                data=grp.to_csv(index=False).encode("utf-8"),
                file_name=f"mf_holdings_grouped_{selection.owner_label.lower()}.csv",
                mime="text/csv",
                key="dl_mf_holdings_grouped_csv",
                width="stretch",
            )
        else:
            mf_df, mf_extra_cols = expand_extra_data_columns(
                mf_holdings,
                reserved_keys={
                    "owner", "account_name", "scheme_name", "folio_number", "amfi_code",
                    "region", "advisory_source", "advisory_notes",
                    "quantity", "avg_price", "current_price", "invested_value",
                    "current_value", "unrealized_pnl", "unrealized_pnl_pct",
                    "weight_pct", "nav_date",
                },
                skip_extra_keys={"constituents", "constituents_source", "constituents_confidence"},
            )
            if denom > 0 and "current_value" in mf_df.columns:
                mf_df["weight_pct"] = mf_df["current_value"].astype(float) / denom * 100.0
            mf_show_all = st.toggle(
                "Show detailed columns (Folio, AMFI Code, Account, Advisory, Extra)",
                value=False,
                key="mf_show_details",
            )
            compact_mf_cols = (["owner"] if selection.owner is None else []) + [
                "scheme_name", "quantity", "avg_price", "current_price",
                "invested_value", "current_value", "unrealized_pnl",
                "unrealized_pnl_pct", "weight_pct",
            ]
            detailed_mf_cols = [
                "owner", "account_name", "scheme_name", "folio_number", "amfi_code",
                "region", "advisory_source", "advisory_notes",
                "quantity", "avg_price", "current_price", "invested_value",
                "current_value", "unrealized_pnl", "unrealized_pnl_pct",
                "weight_pct", "nav_date", *mf_extra_cols,
            ]
            target_mf_cols = detailed_mf_cols if mf_show_all else compact_mf_cols
            show_mf_cols = [c for c in target_mf_cols if c in mf_df.columns]
            st.dataframe(
                mf_df[show_mf_cols],
                width="stretch",
                hide_index=True,
                column_config={
                    "owner": "Owner",
                    "account_name": "Account",
                    "scheme_name": "Scheme",
                    "folio_number": "Folio",
                    "amfi_code": "AMFI Code",
                    "region": "Region",
                    "advisory_source": "Advisory",
                    "advisory_notes": "Advisory Notes",
                    "quantity": st.column_config.NumberColumn("Units", format="%.3f"),
                    "avg_price": st.column_config.NumberColumn("Avg NAV (₹)", format="₹%.2f"),
                    "current_price": st.column_config.NumberColumn("Live NAV (₹)", format="₹%.2f"),
                    "invested_value": st.column_config.NumberColumn("Invested (₹)", format="₹%,.0f"),
                    "current_value": st.column_config.NumberColumn("Current (₹)", format="₹%,.0f"),
                    "unrealized_pnl": st.column_config.NumberColumn("P&L (₹)", format="₹%,.0f"),
                    "unrealized_pnl_pct": st.column_config.NumberColumn("P&L %", format="%.2f%%"),
                    "weight_pct": st.column_config.NumberColumn("Weight %", format="%.2f%%"),
                    "nav_date": "NAV Date",
                },
            )
            st.download_button(
                "Download MF Holdings CSV",
                icon=":material/download:",
                data=mf_df[show_mf_cols].to_csv(index=False).encode("utf-8"),
                file_name=f"mf_holdings_{selection.owner_label.lower()}.csv",
                mime="text/csv",
                key="dl_mf_holdings_csv",
                width="stretch",
            )

    _render_mf_holdings_section()

    # Estimated Annual Fee Drag (MF TER)
    total_port_val = sum(float(h.get("current_value") or 0.0) for h in all_holdings)
    mf_only_rows = [h for h in all_holdings if h.get("asset_class") == "MF"]
    if mf_only_rows:
        fee_info = compute_fee_drag(mf_only_rows, total_portfolio_value=total_port_val)
        with st.expander(
            f"Estimated Annual Fee Drag (MF TER): {format_inr_compact(fee_info['mf_annual_ter_cost'])} / yr ({fee_info['total_drag_pct']:.2f}% of portfolio)",
            expanded=False,
        ):
            st.caption(
                "Uses custom `extra_data.ter_pct` when set on an MF holding; otherwise defaults to "
                "0.70% (Direct) / 1.65% (Regular). Advisory/Meru fees are tracked separately on the Tax tab."
            )
            render_kpi_grid(
                [
                    {"label": "MF Value Tracked", "value": format_inr_compact(fee_info["mf_total_value"]), "tone": "neu"},
                    {"label": "Weighted MF TER", "value": f"{fee_info['mf_weighted_ter_pct']:.2f}%", "tone": "neu"},
                    {"label": "Est. Annual TER Cost", "value": format_inr_compact(fee_info["mf_annual_ter_cost"]), "tone": "warn"},
                ],
                cols=3,
            )
            st.dataframe(pd.DataFrame(fee_info["schemes"]), width="stretch", hide_index=True)

    st.divider()

    # 3. Movers Bar Chart
    _render_movers_chart(all_holdings)
