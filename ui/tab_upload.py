"""Upload & Refresh tab: 5paisa, CAMS CAS, Quick Monthly Delta, Accounts, Aliases & Logs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from config import DEFAULT_OWNERS
from core.db import (
    get_import_logs,
    get_or_create_account,
    get_symbol_aliases,
    list_accounts,
    preview_transaction_dedup,
    query_holdings,
    query_transactions,
    rebuild_holdings_from_transactions,
    save_symbol_alias,
    undo_import_log,
)
from ingestion import (
    add_manual_trades,
    apply_smart_upload_batch,
    import_cams_cas,
    import_fivepaisa_file,
    parse_cams_cas,
    parse_fivepaisa_file,
    parse_manual_trades,
    parse_smart_upload_batch,
)
from ui.components import render_kpi_grid
from ui.data_service import cached_data_health, get_data_version, invalidate_all_caches
from ui.sidebar import SidebarSelection


def _owner_picker(key_prefix: str, db_path: Path, default_owner: str | None) -> str:
    """Reusable owner selector supporting existing owners + creating a new owner inline."""
    accounts = list_accounts(db_path=db_path)
    owners = sorted({a["owner"] for a in accounts if a.get("owner")} | set(DEFAULT_OWNERS))
    options = owners + ["+ New Owner"]
    default_idx = 0
    if default_owner and default_owner in owners:
        default_idx = owners.index(default_owner)

    choice = st.selectbox(
        "Owner",
        options=options,
        index=default_idx,
        key=f"{key_prefix}_owner_select",
    )
    if choice == "+ New Owner":
        new_owner = st.text_input(
            "New Owner Name",
            placeholder="e.g. Aarav",
            key=f"{key_prefix}_new_owner",
        ).strip()
        return new_owner
    return choice


def _render_fivepaisa_section(selection: SidebarSelection) -> None:
    st.markdown("#### 1. 5paisa / Broker File Upload (Tradebook or Holdings)")
    db_path = selection.db_path

    with st.container(border=True):
        c_own, c_brk, c_knd = st.columns(3, vertical_alignment="bottom")
        with c_own:
            owner_name = _owner_picker("fivepaisa", db_path, selection.owner)
        with c_brk:
            broker = st.text_input("Broker", value="5paisa", key="fivepaisa_broker").strip() or "5paisa"
        with c_knd:
            kind = st.selectbox(
                "File Kind",
                options=["auto", "transactions", "holdings"],
                index=0,
                key="fivepaisa_kind",
            )
        up_file = st.file_uploader(
            "Drag & drop 5paisa CSV, Excel, or PDF",
            type=["csv", "xlsx", "xls", "pdf"],
            key="fivepaisa_uploader",
        )
        cb1, cb2 = st.columns(2)
        with cb1:
            replace_holdings = st.checkbox(
                "Replace holdings",
                value=False,
                key="fivepaisa_replace_holdings",
                help="For holdings files: clears existing holdings for this account before upserting.",
            )
        with cb2:
            rebuild_holdings = st.checkbox(
                "Rebuild holdings",
                value=True,
                key="fivepaisa_rebuild_holdings",
                help="For transaction files: recompute net equity holdings from all account transactions.",
            )

    if up_file is not None:
        raw_bytes = up_file.getvalue()
        b_prev, b_imp = st.columns(2, vertical_alignment="center")
        with b_prev:
            if st.button("Preview File", icon=":material/preview:", width="stretch", key="fivepaisa_preview_btn"):
                try:
                    parsed = parse_fivepaisa_file(raw_bytes, filename=up_file.name, kind=kind)
                    diff_note = ""
                    if parsed["kind"] == "transactions" and owner_name:
                        accts = [
                            a for a in list_accounts(db_path=db_path)
                            if a["owner"].lower() == owner_name.lower() and a["broker"].lower() == broker.lower()
                        ]
                        if accts:
                            diff = preview_transaction_dedup(int(accts[0]["id"]), parsed["records"], db_path=db_path)
                            diff_note = f" · Diff: **{diff['new_count']} new** / **{diff['duplicate_count']} duplicate**"
                    st.info(
                        f"Detected **{parsed['kind']}** · **{len(parsed['records'])}** rows{diff_note}"
                        + (
                            f" · Extra columns: `{', '.join(parsed['extra_columns'])}`"
                            if parsed.get("extra_columns")
                            else ""
                        )
                    )
                    if parsed["records"]:
                        st.dataframe(pd.DataFrame(parsed["records"][:15]), width="stretch", hide_index=True)
                    for w in parsed.get("warnings", []):
                        st.caption(f"Warning: {w}")
                except Exception as exc:
                    st.error(f"Preview failed: {exc}")

        with b_imp:
            if st.button("Import to Database", type="primary", width="stretch", key="fivepaisa_import_btn"):
                if not owner_name:
                    st.error("Please enter an owner name.")
                else:
                    try:
                        res = import_fivepaisa_file(
                            raw_bytes,
                            filename=up_file.name,
                            owner=owner_name,
                            kind=kind,
                            broker=broker,
                            replace_holdings=replace_holdings,
                            rebuild_holdings=rebuild_holdings,
                            db_path=db_path,
                        )
                        invalidate_all_caches(clear_live_market=False)
                        if res["kind"] == "transactions":
                            msg = (
                                f"Imported **{res.get('inserted', 0)}** new transactions "
                                f"({res.get('skipped', 0)} duplicates skipped) for **{res['account']['owner']}**."
                            )
                            if "rebuilt" in res:
                                msg += f" Rebuilt **{res['rebuilt'].get('upserted', 0)}** equity holdings."
                        else:
                            msg = (
                                f"Upserted **{res.get('upserted', 0)}** holdings "
                                f"for **{res['account']['owner']}**."
                            )
                        st.success(msg)
                        if res.get("extra_columns"):
                            st.caption(f"Preserved extra columns in `extra_data`: {', '.join(res['extra_columns'])}")
                        for w in res.get("warnings", []):
                            st.caption(f"Warning: {w}")
                    except Exception as exc:
                        st.error(f"Import failed: {exc}")


def _render_cams_section(selection: SidebarSelection) -> None:
    st.markdown("#### 2. CAMS / KFintech CAS Upload (Mutual Funds)")
    db_path = selection.db_path

    with st.container(border=True):
        c_own, c_pw = st.columns(2, vertical_alignment="bottom")
        with c_own:
            owner_name = _owner_picker("cams", db_path, selection.owner)
        with c_pw:
            password = st.text_input(
                "PDF Password (optional)",
                type="password",
                placeholder="Usually PAN or DOB if encrypted",
                key="cams_password",
            )
        cas_file = st.file_uploader(
            "Drag & drop CAMS/KFintech CAS PDF, Excel, or CSV",
            type=["pdf", "xlsx", "xls", "csv"],
            key="cams_uploader",
        )
        replace_mf = st.checkbox(
            "Replace existing MF holdings for this CAS account",
            value=True,
            key="cams_replace_mf",
        )

    if cas_file is not None:
        raw_bytes = cas_file.getvalue()
        b_prev, b_imp = st.columns(2, vertical_alignment="center")
        with b_prev:
            if st.button("Preview CAS", icon=":material/preview:", width="stretch", key="cams_preview_btn"):
                try:
                    parsed = parse_cams_cas(raw_bytes, filename=cas_file.name, password=password)
                    st.info(
                        f"Parsed **{len(parsed.get('mf_holdings', []))}** MF schemes & "
                        f"**{len(parsed.get('mf_transactions', []))}** MF transactions."
                    )
                    if parsed.get("mf_holdings"):
                        st.dataframe(pd.DataFrame(parsed["mf_holdings"][:15]), width="stretch", hide_index=True)
                    for w in parsed.get("warnings", []):
                        st.caption(f"Warning: {w}")
                except Exception as exc:
                    st.error(f"CAS preview failed: {exc}")

        with b_imp:
            if st.button("Import CAS to Database", type="primary", width="stretch", key="cams_import_btn"):
                if not owner_name:
                    st.error("Please enter an owner name.")
                else:
                    try:
                        res = import_cams_cas(
                            raw_bytes,
                            filename=cas_file.name,
                            owner=owner_name,
                            password=password,
                            replace_mf=replace_mf,
                            db_path=db_path,
                        )
                        invalidate_all_caches(clear_live_market=False)
                        st.success(
                            f"Upserted **{res.get('upserted', 0)}** mutual fund holdings "
                            f"for **{res['account']['owner']}**."
                        )
                        for w in res.get("warnings", []):
                            st.caption(f"Warning: {w}")
                    except Exception as exc:
                        st.error(f"CAS import failed: {exc}")


def _render_manual_delta_section(selection: SidebarSelection) -> None:
    st.markdown("#### 3. Quick Monthly Delta (Manual Trade Entry)")
    db_path = selection.db_path

    col_txt, col_opts = st.columns([1.5, 1.0])
    with col_txt:
        delta_text = st.text_area(
            "Paste shorthand trades or CSV/TSV rows (one per line)",
            height=135,
            placeholder=(
                "2026-11-20 BUY RELIANCE 10 @ 2950\n"
                "2026-11-21 SELL TCS 5 @ 4100 fees=25\n"
                "2026-11-22 BONUS HDFCBANK 10"
            ),
            key="manual_delta_text",
        )
    with col_opts:
        owner_name = _owner_picker("manual", db_path, selection.owner)
        broker = st.text_input("Account Broker", value="5paisa", key="manual_broker").strip() or "5paisa"
        rebuild_flag = st.checkbox(
            "Rebuild equity holdings after insert",
            value=True,
            key="manual_rebuild_holdings",
        )

    b1, b2 = st.columns(2, vertical_alignment="center")
    with b1:
        if st.button("Preview Trades", icon=":material/preview:", width="stretch", key="manual_preview_btn"):
            if not delta_text.strip():
                st.warning("Enter at least one trade line to preview.")
            else:
                try:
                    trades = parse_manual_trades(delta_text)
                    diff_note = ""
                    if owner_name and trades:
                        accts = [
                            a for a in list_accounts(db_path=db_path)
                            if a["owner"].lower() == owner_name.lower() and a["broker"].lower() == broker.lower()
                        ]
                        if accts:
                            diff = preview_transaction_dedup(int(accts[0]["id"]), trades, db_path=db_path)
                            diff_note = f" — **{diff['new_count']} new**, **{diff['duplicate_count']} duplicate**"
                    st.info(f"Parsed **{len(trades)}** trade(s){diff_note}.")
                    if trades:
                        st.dataframe(pd.DataFrame(trades), width="stretch", hide_index=True)
                except Exception as exc:
                    st.error(f"Parse error: {exc}")

    with b2:
        if st.button("Commit Trades", type="primary", width="stretch", key="manual_commit_btn"):
            if not delta_text.strip():
                st.warning("Enter at least one trade line.")
            elif not owner_name:
                st.error("Please enter an owner name.")
            else:
                try:
                    res = add_manual_trades(
                        text=delta_text,
                        owner=owner_name,
                        broker=broker,
                        rebuild_holdings=rebuild_flag,
                        db_path=db_path,
                    )
                    invalidate_all_caches(clear_live_market=False)
                    msg = (
                        f"Inserted **{res.get('inserted', 0)}** trade(s) "
                        f"({res.get('skipped', 0)} skipped) for **{res['account']['owner']}**."
                    )
                    if "rebuilt" in res:
                        msg += f" Holdings updated ({res['rebuilt'].get('upserted', 0)} positions)."
                    st.success(msg)
                except Exception as exc:
                    st.error(f"Failed to add manual trades: {exc}")


def _render_accounts_aliases_logs(selection: SidebarSelection) -> None:
    st.markdown("#### 4. Accounts, Symbol Aliases & Import Logs")
    db_path = selection.db_path

    tab_acct, tab_alias, tab_logs = st.tabs(
        ["Accounts Manager", "Symbol Aliases (Yahoo Mapping)", "Import Logs"]
    )

    with tab_acct:
        accounts = list_accounts(db_path=db_path)
        if accounts:
            acct_df = pd.DataFrame(accounts)[
                ["id", "owner", "broker", "account_name", "account_code", "created_at"]
            ]
            st.dataframe(acct_df, width="stretch", hide_index=True)
        else:
            st.caption("No accounts found.")

        with st.form("create_account_form", clear_on_submit=True):
            st.markdown("**Create New Owner / Account**")
            c1, c2, c3, c4 = st.columns(4, vertical_alignment="bottom")
            with c1:
                new_owner = st.text_input("Owner Name", placeholder="e.g. Abhishek")
            with c2:
                new_broker = st.text_input("Broker", value="5paisa")
            with c3:
                new_acct_name = st.text_input("Account Label (optional)", placeholder="e.g. Zerodha")
            with c4:
                new_code = st.text_input("Client Code (optional)", placeholder="e.g. 5P12345")
            submitted = st.form_submit_button("Create / Fetch Account", type="primary")
            if submitted:
                if not new_owner.strip():
                    st.error("Owner name is required.")
                else:
                    acct = get_or_create_account(
                        owner=new_owner,
                        broker=new_broker or "5paisa",
                        account_name=new_acct_name.strip() or None,
                        account_code=new_code.strip(),
                        db_path=db_path,
                    )
                    invalidate_all_caches(clear_live_market=False)
                    st.success(f"Account ready: **{acct['account_name']}** (id={acct['id']}).")
                    st.rerun()

        # Quick helper to rebuild holdings from transactions for an account
        if accounts:
            with st.expander("Rebuild Equity Holdings from Transactions", expanded=False):
                target_acct = st.selectbox(
                    "Select Account",
                    options=accounts,
                    format_func=lambda a: f"{a['owner']} — {a['account_name']} ({a['broker']})",
                    key="rebuild_acct_select",
                )
                if st.button("Rebuild Holdings Now", key="rebuild_now_btn"):
                    res = rebuild_holdings_from_transactions(target_acct["id"], db_path=db_path)
                    invalidate_all_caches(clear_live_market=False)
                    st.success(f"Rebuilt {res.get('upserted', 0)} holding(s) for {target_acct['account_name']}.")
                    st.rerun()

    with tab_alias:
        aliases = get_symbol_aliases(db_path=db_path)
        held_syms = {h["symbol"] for h in query_holdings(db_path=db_path) if h.get("symbol")}
        tx_syms = {
            t["symbol"]
            for t in query_transactions(db_path=db_path)
            if t.get("symbol") and str(t.get("asset_type", "EQUITY")).upper() != "MF"
        }
        unmapped = sorted((held_syms | tx_syms) - set(aliases.keys()))
        if unmapped:
            st.warning(
                f"Symbols without saved alias in `symbol_aliases`: **{', '.join(unmapped)}**"
            )

        if aliases:
            alias_rows = sorted(aliases.values(), key=lambda x: x["raw_symbol"])
            st.dataframe(
                pd.DataFrame(alias_rows)[
                    ["raw_symbol", "yahoo_symbol", "isin", "company_name", "sector", "updated_at"]
                ],
                width="stretch",
                hide_index=True,
            )
        else:
            st.caption("No saved symbol aliases yet.")

        with st.form("save_alias_form", clear_on_submit=False):
            st.markdown("**Add or Fix Symbol Alias (`raw_symbol -> yahoo_symbol`)**")
            a1, a2, a3, a4, a5 = st.columns([1.0, 1.1, 1.0, 1.2, 0.9], vertical_alignment="bottom")
            with a1:
                raw_sym = st.text_input(
                    "Raw Symbol",
                    value=unmapped[0] if unmapped else "",
                    placeholder="e.g. TATAMOTORS",
                )
            with a2:
                yahoo_sym = st.text_input(
                    "Yahoo Symbol",
                    placeholder="e.g. TATAMOTORS.NS or BOM:500570",
                )
            with a3:
                isin_val = st.text_input("ISIN (optional)", placeholder="INE155A01022")
            with a4:
                comp_val = st.text_input("Company Name (optional)")
            with a5:
                sector_val = st.text_input("Sector (optional)")

            save_btn = st.form_submit_button("Save Alias", type="primary")
            if save_btn:
                if not raw_sym.strip() or not yahoo_sym.strip():
                    st.error("Both Raw Symbol and Yahoo Symbol are required.")
                else:
                    save_symbol_alias(
                        raw_symbol=raw_sym,
                        yahoo_symbol=yahoo_sym,
                        isin=isin_val,
                        company_name=comp_val,
                        sector=sector_val,
                        db_path=db_path,
                    )
                    invalidate_all_caches(clear_live_market=True)
                    st.success(f"Saved alias `{raw_sym.strip().upper()} -> {yahoo_sym.strip()}`.")
                    st.rerun()

    with tab_logs:
        logs = get_import_logs(limit=50, db_path=db_path)
        if logs:
            st.dataframe(
                pd.DataFrame(logs)[
                    ["id", "imported_at", "owner", "account_name", "source_type", "filename", "rows_inserted", "rows_skipped", "notes"]
                ],
                width="stretch",
                hide_index=True,
            )
            undoable = [
                lg for lg in logs
                if str(lg.get("source_type") or "").startswith("transactions:")
                and int(lg.get("rows_inserted") or 0) > 0
                and "[UNDONE]" not in str(lg.get("notes") or "")
            ]
            if undoable:
                with st.expander("Undo Recent Transaction Import", expanded=False):
                    u_sel = st.selectbox(
                        "Select import batch to roll back",
                        options=undoable,
                        format_func=lambda lg: (
                            f"#{lg['id']} · {lg.get('imported_at', '')[:16]} · {lg.get('owner', '')} · "
                            f"{lg.get('source_type', '')} ({lg.get('rows_inserted', 0)} inserted)"
                        ),
                        key="undo_import_select",
                    )
                    u_rebuild = st.checkbox("Rebuild holdings after undo", value=True, key="undo_import_rebuild")
                    if st.button("Undo Selected Import", key="undo_import_btn"):
                        res = undo_import_log(int(u_sel["id"]), rebuild_holdings=u_rebuild, db_path=db_path)
                        invalidate_all_caches(clear_live_market=False)
                        if res.get("ok"):
                            st.success(str(res.get("message", "Undone.")))
                            st.rerun()
                        else:
                            st.warning(str(res.get("message", "Could not undo import.")))
        else:
            st.caption("No import logs recorded yet.")


def _render_data_health_section(selection: SidebarSelection) -> None:
    h_hdr, h_btn = st.columns([3.5, 1.0], vertical_alignment="center")
    with h_hdr:
        st.markdown("#### 5. Data Health Diagnostics")
    with h_btn:
        if st.button("Re-run Checks", key="rerun_health_checks_btn", width="stretch"):
            cached_data_health.clear()
    health = cached_data_health(str(selection.db_path), get_data_version(selection.db_path))
    summary = health["summary"]
    render_kpi_grid(
        [
            {"label": "Checks OK", "value": str(summary.get("ok", 0)), "sub": "Healthy", "tone": "pos" if summary.get("ok", 0) else "neu"},
            {"label": "Warnings", "value": str(summary.get("warn", 0)), "sub": "Review if >0", "tone": "warn" if summary.get("warn", 0) else "neu"},
            {"label": "Errors", "value": str(summary.get("error", 0)), "sub": "Action needed" if summary.get("error", 0) else "Clean", "tone": "neg" if summary.get("error", 0) else "pos"},
        ],
        cols=3,
    )

    badge_map = {"ok": "✅", "warn": "⚠️", "error": "❌"}
    for chk in health["checks"]:
        icon = badge_map.get(chk["severity"], "•")
        with st.expander(f"{icon} {chk['name']} — {chk['message']}", expanded=chk["severity"] == "error"):
            if chk["items"]:
                st.code(", ".join(str(x) for x in chk["items"]), language=None)
            else:
                st.caption("No flagged items.")


_SMART_KIND_LABELS: dict[str, tuple[str, str]] = {
    "equity_portfolio": ("Equity Holdings", "Full rows → holdings"),
    "equity_transactions": ("Equity Tradebook", "Full rows → transactions"),
    "mf_portfolio": ("MF Holdings", "Full rows → mf_holdings"),
    "mf_transactions": ("MF Transactions", "Full rows → transactions"),
    "dividend_report": ("Dividend Report", "Full rows + tax summary"),
    "cams_cas": ("CAMS / KFintech CAS", "Full rows → mf_holdings"),
    "generic_holdings": ("Broker Holdings", "Full rows → holdings"),
    "generic_transactions": ("Broker Tradebook", "Full rows → transactions"),
    "tax_report": ("5paisa Tax Report", "Summary only → tax_profiles"),
    "booked_pnl": ("Booked P&L", "Summary only (cross-check)"),
    "derivatives_tx": ("F&O Tradebook", "Summary only (0 raw rows)"),
    "commodity_tx": ("Commodity Tradebook", "Summary only (0 raw rows)"),
    "fno_portfolio": ("Open F&O Positions", "Summary only (0 raw rows)"),
    "commodity_portfolio_pdf": ("Open Commodity (PDF)", "Summary only (0 raw rows)"),
    "charges_report": ("Charges Report", "Summary only (0 raw rows)"),
    "ledger_report": ("Cash Ledger", "Summary only (0 raw rows)"),
    "holding_statement_pdf_locked": ("Locked PDF", "Skipped (password required)"),
    "holding_statement_pdf": ("Holding PDF", "Skipped"),
    "pdf_error": ("PDF Error", "Skipped"),
    "unknown": ("Unrecognized", "Skipped"),
}


def _summarize_smart_report(rep: dict[str, Any]) -> str:
    kind = rep.get("kind", "")
    s = rep.get("summary") or {}
    if kind == "equity_portfolio":
        return f"{s.get('holdings_count', 0)} stocks · Inv ₹{s.get('invested_value', 0):,.0f}"
    if kind == "mf_portfolio":
        return f"{s.get('scheme_count', 0)} schemes · Inv ₹{s.get('invested_value', 0):,.0f}"
    if kind == "equity_transactions":
        extra = []
        if s.get("bonus_count"):
            extra.append(f"{s['bonus_count']} Bonus")
        if s.get("split_count"):
            extra.append(f"{s['split_count']} Split")
        if s.get("off_market_count"):
            extra.append(f"{s['off_market_count']} Off-Mkt")
        tail = f" · {', '.join(extra)}" if extra else ""
        return f"{s.get('row_count', 0)} rows ({s.get('buy_count', 0)}B/{s.get('sell_count', 0)}S{tail})"
    if kind == "mf_transactions":
        return f"{s.get('row_count', 0)} rows ({s.get('buy_count', 0)}B/{s.get('sell_count', 0)}S)"
    if kind == "dividend_report":
        fys = ", ".join((s.get("by_fy") or {}).keys())
        return f"{s.get('row_count', 0)} payouts · ₹{s.get('total_dividend', 0):,.2f}" + (f" ({fys})" if fys else "")
    if kind == "tax_report":
        p = s.get("tax_profile_patch") or {}
        mf_note = f" · MF ₹{p.get('mf_realized_gain_loss', 0):,.0f}" if p.get("mf_realized_gain_loss") else ""
        return (
            f"FY {s.get('fy', '?')} · STCG ₹{p.get('stcg_equity', 0):,.0f} · "
            f"LTCG ₹{p.get('ltcg_equity', 0):,.0f} · F&O ₹{p.get('fno_pnl', 0):,.0f}{mf_note}"
        )
    if kind == "booked_pnl":
        segs = s.get("segments") or {}
        return ", ".join(f"{k}: {v.get('row_count', 0)}" for k, v in segs.items() if v.get("row_count", 0) > 0)
    if kind in {"derivatives_tx", "commodity_tx"}:
        sett = f" ({s.get('settled_count', 0)} settled)" if s.get("settled_count") else ""
        return f"{s.get('row_count', 0):,} rows{sett} · {s.get('unique_contracts', 0)} contracts · Tax ₹{s.get('total_tax_charges', 0):,.0f}"
    if kind == "fno_portfolio":
        return (
            f"{s.get('open_positions', 0)} open ({s.get('long_positions', 0)}L/{s.get('short_positions', 0)}S) · "
            f"Gross Exp ₹{s.get('gross_buy_exposure', 0) + s.get('gross_sell_exposure', 0):,.0f} · Unrel ₹{s.get('unrealized_pnl', 0):,.0f}"
        )
    if kind == "commodity_portfolio_pdf":
        return (
            f"{s.get('open_positions', 0)} open ({s.get('long_positions', 0)}L/{s.get('short_positions', 0)}S) · "
            f"Gross Exp ₹{s.get('gross_investment', 0):,.0f} · Unrel ₹{s.get('unrealized_pnl', 0):,.0f}"
        )
    if kind == "charges_report":
        return f"{s.get('row_count', 0)} rows · Net ₹{s.get('net_charges', 0):,.2f} (reconciled, not double-counted)"
    if kind == "ledger_report":
        return f"{s.get('row_count', 0)} rows · Close ₹{s.get('closing_balance', 0):,.2f}"
    if kind == "cams_cas":
        return f"{s.get('mf_holdings_count', 0)} MF schemes · {s.get('mf_transactions_count', 0)} txns"
    if kind in {"generic_holdings", "generic_transactions"}:
        return f"{s.get('row_count', 0)} rows"
    return str(s.get("note") or s.get("error") or "")


def _render_smart_upload_section(selection: SidebarSelection) -> None:
    st.markdown("#### 1. Smart Auto-Detect Upload (Drop Any File or Batch)")
    st.caption(
        "Drop one file or a full batch (5paisa exports, Tax Reports, Dividends, Booked P&L, "
        "F&O/Commodity, Charges, Ledger, CAMS CAS, or generic broker CSV/Excel/PDF). "
        "Duplicates are skipped automatically; F&O/Commodity/Tax/Charges/Ledger are saved as **summaries only**."
    )
    db_path = selection.db_path

    with st.container(border=True):
        # Row 1: 3 equal-width inputs on one aligned baseline
        c_own, c_brk, c_pw = st.columns(3, vertical_alignment="bottom")
        with c_own:
            owner_name = _owner_picker("smart", db_path, selection.owner)
        with c_brk:
            broker = st.text_input("Broker", value="5paisa", key="smart_broker").strip() or "5paisa"
        with c_pw:
            pdf_pw = st.text_input(
                "PDF Password (optional)",
                type="password",
                placeholder="For CAS / locked PDF",
                key="smart_pdf_password",
            )

        # Row 2: Full-width dropzone (no dead vertical gap beside stacked inputs)
        up_files = st.file_uploader(
            "Drag & drop one or more CSV, Excel, or PDF files",
            type=["xlsx", "xls", "csv", "pdf"],
            accept_multiple_files=True,
            key="smart_auto_uploader",
        )

        # Row 3: Balanced options + equal-width action buttons on one horizontal baseline
        c_eq, c_mf, c_prev, c_imp = st.columns([1.1, 1.1, 1.1, 1.1], vertical_alignment="center")
        with c_eq:
            replace_holdings = st.checkbox(
                "Replace equity holdings",
                value=False,
                key="smart_replace_holdings",
                help="Clears existing equity holdings for this account before importing.",
            )
        with c_mf:
            replace_mf = st.checkbox(
                "Replace MF holdings",
                value=False,
                key="smart_replace_mf",
                help="Clears existing MF holdings for this account before importing.",
            )
        has_files = bool(up_files)
        with c_prev:
            prev_clicked = st.button(
                "Preview Batch",
                icon=":material/preview:",
                width="stretch",
                key="smart_preview_btn",
                disabled=not has_files,
            )
        with c_imp:
            imp_clicked = st.button(
                "Import Batch",
                type="primary",
                icon=":material/upload:",
                width="stretch",
                key="smart_import_btn",
                disabled=not has_files,
            )

    if not up_files:
        st.session_state.pop("smart_upload_preview", None)
        st.session_state.pop("smart_upload_sig", None)
        return

    file_sig = tuple((f.name, f.size) for f in up_files) + (pdf_pw,)
    if st.session_state.get("smart_upload_sig") != file_sig:
        st.session_state.pop("smart_upload_preview", None)
        st.session_state["smart_upload_sig"] = file_sig

    if prev_clicked:
        with st.spinner(f"Analyzing {len(up_files)} file(s) locally..."):
            payload = [(f.name, f.getvalue()) for f in up_files]
            st.session_state["smart_upload_preview"] = parse_smart_upload_batch(
                payload, pdf_password=pdf_pw or None
            )

    if imp_clicked:
        if not owner_name:
            st.error("Please enter an owner name.")
        else:
            preview = st.session_state.get("smart_upload_preview")
            if preview is None:
                with st.spinner(f"Analyzing {len(up_files)} file(s) locally..."):
                    payload = [(f.name, f.getvalue()) for f in up_files]
                    preview = parse_smart_upload_batch(payload, pdf_password=pdf_pw or None)
                    st.session_state["smart_upload_preview"] = preview
            if len(preview.get("client_codes") or []) > 1:
                st.error(
                    f"Import blocked: multiple client codes detected ({', '.join(preview['client_codes'])}). "
                    "Upload one account's files at a time."
                )
            else:
                try:
                    with st.spinner("Importing core rows & summary-only tax patches..."):
                        res = apply_smart_upload_batch(
                            result=preview,
                            owner=owner_name,
                            db_path=db_path,
                            broker=broker,
                            pdf_password=pdf_pw or None,
                            replace_holdings=replace_holdings,
                            replace_mf=replace_mf,
                            rebuild_holdings=True,
                        )
                    invalidate_all_caches(clear_live_market=False)
                    st.session_state.pop("smart_upload_preview", None)
                    st.success(
                        f"Imported batch for **{res['account']['owner']}** "
                        f"(`{res['account']['account_name']}`) · "
                        f"{res['duplicates_skipped']} duplicate(s) skipped"
                        + (f" · Tax FYs updated: {', '.join(res['tax_updated_fys'])}" if res["tax_updated_fys"] else "")
                    )
                    with st.expander("Import details", expanded=True):
                        for act in res["actions"]:
                            st.caption(f"• {act}")
                except Exception as exc:
                    st.error(f"Smart import failed: {exc}")

    preview = st.session_state.get("smart_upload_preview")
    if preview is not None:
        if len(preview.get("client_codes") or []) > 1:
            st.error(
                f"Multiple client codes detected ({', '.join(preview['client_codes'])}). "
                "Upload one account's files at a time before importing."
            )
        render_kpi_grid(
            [
                {"label": "Files Uploaded", "value": str(preview["files_scanned"]), "sub": "Batch size", "tone": "neu"},
                {"label": "Unique Recognized", "value": str(preview["unique_reports"]), "sub": "Ready to process", "tone": "pos" if preview["unique_reports"] else "warn"},
                {"label": "Duplicates Skipped", "value": str(len(preview["duplicates_skipped"])), "sub": "Exact + summary dedup", "tone": "neu"},
                {"label": "Tax FYs Detected", "value": str(len(preview["tax_patches_by_fy"])), "sub": ", ".join(sorted(preview["tax_patches_by_fy"].keys())) or "None", "tone": "neu"},
            ],
            cols=4,
        )
        rows = []
        for rep in preview["reports"]:
            label, mode = _SMART_KIND_LABELS.get(rep["kind"], (rep["kind"], "Skipped"))
            rows.append(
                {
                    "File": rep["filename"],
                    "Size (KB)": rep.get("size_kb", 0.0),
                    "Detected Type": label,
                    "Import Mode": mode,
                    "Summary": _summarize_smart_report(rep),
                }
            )
        if rows:
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

        if preview["duplicates_skipped"]:
            with st.expander(f"Skipped Duplicates ({len(preview['duplicates_skipped'])})", expanded=False):
                st.dataframe(pd.DataFrame(preview["duplicates_skipped"]), width="stretch", hide_index=True)

        if preview["tax_patches_by_fy"]:
            with st.expander("Tax Profile Patches (Summary Only)", expanded=False):
                st.json(preview["tax_patches_by_fy"])

        for w in preview.get("warnings") or []:
            st.caption(f"Warning: {w}")


def render_upload_tab(selection: SidebarSelection) -> None:
    """Render the Upload & Refresh tab."""
    st.subheader(f"Upload, Manual Trades & Data Manager (`{selection.db_path.name}`)")
    _render_smart_upload_section(selection)
    st.markdown("<div style='height:8px'></div>", unsafe_allow_html=True)
    with st.expander("Manual Single-File Uploaders (5paisa / CAMS CAS)", expanded=False):
        _render_fivepaisa_section(selection)
        st.divider()
        _render_cams_section(selection)
    st.divider()
    _render_manual_delta_section(selection)
    st.divider()
    _render_accounts_aliases_logs(selection)
    st.divider()
    _render_data_health_section(selection)
