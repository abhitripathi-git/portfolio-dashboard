"""Golden-fixture & regression tests covering all end-to-end audit findings."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pytest

from core.db import (
    get_or_create_account,
    init_db,
    insert_transactions,
    preview_transaction_dedup,
    query_holdings,
    save_other_assets,
    upsert_holdings,
    upsert_tax_profile,
)
from core.server_control import _detect_local_ahead_of_remote, smart_sync
from core.tax import (
    build_tax_pack_export,
    classify_mf_tax_category,
    compute_non_5paisa_realized_cg,
    compute_tax_summary,
    default_tax_profile,
)
from ingestion.cams_cas import _estimate_cost_from_transactions, _map_cas_tx_side
from ingestion.fivepaisa_suite import _parse_tax_report_summary
from ingestion.tax_statements import parse_26as_pdf, parse_bank_statement_income, parse_fivepaisa_tax_pnl


def _build_5paisa_tax_xlsx(shifted_mf_cols: bool = False) -> bytes:
    """Build a minimal realistic multi-sheet 5paisa TaxReport .xlsx workbook."""
    wb = openpyxl.Workbook()
    ws_eq = wb.active
    ws_eq.title = "Equity"
    ws_eq.append(["Client ID : 52309767"])
    ws_eq.append(["Equity Tax Report from 01-04-2026 to 24-12-2026"])
    ws_eq.append(["Turnover", "Total"])
    ws_eq.append(["Intraday", 1000])
    ws_eq.append(["Summary", "Total"])
    ws_eq.append(["Short Term Gain/Loss", -50000.0])
    ws_eq.append(["Long Term Gain/Loss", 200000.0])
    ws_eq.append(["Intraday Gain/Loss", -1000.0])
    ws_eq.append(["Script Name", "Quantity", "Buy Value", "Buy Date", "Sell Value", "Sell Date", "Gross Gain/Loss"])
    ws_eq.append(["TCS", 10, 30000, "2025-01-01", 35000, "2026-06-01", 5000])

    ws_der = wb.create_sheet("Derivatives")
    ws_der.append(["Derivatives Tax Report from 01-04-2026 to 24-12-2026"])
    ws_der.append(["Summary", "Total"])
    ws_der.append(["Realized Gain/Loss", 100000.0])
    ws_der.append(["Charges & Taxes", "Total"])
    ws_der.append(["GST", 500.0])
    ws_der.append(["Option STT", 2500.0])
    ws_der.append(["Script Name", "Quantity", "Buy Value", "Buy Date", "Sell Value", "Sell Date", "Gross Gain/Loss"])
    ws_der.append(["NIFTY~FUT", 50, 1000, "2026-06-01", 1200, "2026-06-02", 100000.0])

    ws_com = wb.create_sheet("Commodity")
    ws_com.append(["Commodity Tax Report from 01-04-2026 to 24-12-2026"])
    ws_com.append(["Summary", "Total"])
    ws_com.append(["Realized Gain/Loss", 40000.0])
    ws_com.append(["Charges & Taxes", "Total"])
    ws_com.append(["Future STT", 1000.0])
    ws_com.append(["Script Name", "Quantity", "Buy Value", "Buy Date", "Sell Value", "Sell Date", "Gross Gain/Loss"])
    ws_com.append(["GOLD~FUT", 1, 50000, "2026-06-01", 90000, "2026-06-02", 40000.0])

    ws_mf = wb.create_sheet("MutualFund")
    ws_mf.append(["MutualFund Tax Report from 01-04-2026 to 24-12-2026"])
    ws_mf.append(["Summary", "Total"])
    ws_mf.append(["Realized Gain/Loss", 50000.0])
    if shifted_mf_cols:
        # Insert an extra ISIN column so Short Term / Long Term shift from cols 6/7 to cols 7/8
        ws_mf.append(["Scheme Name", "ISIN", "Quantity", "Buy Value", "Buy Date", "Sell Value", "Sell Date", "Gross Gain/Loss"])
        ws_mf.append([None, None, None, None, None, None, None, "Short Term", "Long Term"])
        ws_mf.append(["Test Flexi Cap DP", "INF000000001", 100, 100000, "2026-05-01", 130000, "2026-07-01", 30000.0, 0.0])
        ws_mf.append(["Test Mid Cap DP", "INF000000002", 100, 100000, "2024-05-01", 120000, "2026-07-01", 0.0, 20000.0])
        ws_mf.append(["Scheme Total", "", 200, 200000, "", 250000, "", 30000.0, 20000.0])
    else:
        ws_mf.append(["Scheme Name", "Quantity", "Buy Value", "Buy Date", "Sell Value", "Sell Date", "Gross Gain/Loss"])
        ws_mf.append([None, None, None, None, None, None, "Short Term", "Long Term"])
        ws_mf.append(["Test Flexi Cap DP", 100, 100000, "2026-05-01", 130000, "2026-07-01", 30000.0, 0.0])
        ws_mf.append(["Test Mid Cap DP", 100, 100000, "2024-05-01", 120000, "2026-07-01", 0.0, 20000.0])
        ws_mf.append(["Scheme Total", 200, 200000, "", 250000, "", 30000.0, 20000.0])

    ws_h = wb.create_sheet("Holdings")
    ws_h.append(["Company", "Quantity", "Market Price As On 24 Dec 2026", "Market Value"])
    ws_c = wb.create_sheet("Charges")
    ws_c.append(["Date", "Category", "Charge description", "Debit"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_fivepaisa_tax_xlsx_shifted_mf_cols_and_no_double_total() -> None:
    raw = _build_5paisa_tax_xlsx(shifted_mf_cols=True)
    res = parse_fivepaisa_tax_pnl(raw, "TaxReport_52309767_2026-04-01_to_2026-12-24.xlsx")
    assert res["detected_fy"] == "2026-27"
    assert res["stcg_equity"] == -50000.0
    assert res["ltcg_equity"] == 200000.0
    assert res["mf_stcg"] == 30000.0
    assert res["mf_ltcg"] == 20000.0
    assert res["fno_pnl"] == 100000.0
    assert res["commodity_pnl"] == 40000.0
    assert res["intraday_pnl"] == -1000.0
    assert res["fno_comm_charges"] == 4000.0

    wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
    try:
        parsed = _parse_tax_report_summary(wb)
    finally:
        wb.close()
    assert parsed["summary"]["sheets"]["MutualFund"]["reconciliation_ok"] is True


def test_surcharge_25_threshold_and_exact_marginal_relief() -> None:
    # 1.95 Cr salary + 15L LTCG (total = 2.10 Cr, non-capped = 1.95 Cr) -> 15% surcharge, NOT 25%
    prof = default_tax_profile("Test", "2026-27")
    prof["gross_salary"] = 19_575_000.0
    prof["ltcg_equity"] = 1_500_000.0
    calc = compute_tax_summary(prof)
    assert calc["uncapped_surcharge_pct"] == 15.0
    assert calc["cg_div_surcharge_pct"] == 15.0

    # Marginal relief exact checks on pure slab income
    for gross, expected_sr in ((5_125_000.0, 35_000.0), (10_175_000.0, 328_000.0)):
        p2 = default_tax_profile("Test", "2026-27")
        p2["gross_salary"] = gross
        c2 = compute_tax_summary(p2)
        assert c2["surcharge"] == pytest.approx(expected_sr, abs=1.0)


def test_cf_fno_loss_sec72_and_sal_87a_marginal_relief() -> None:
    # Brought-forward F&O loss must NOT offset STCG / LTCG / Dividend / Bank Interest
    prof = default_tax_profile("Test", "2026-27")
    prof["fno_pnl"] = 100_000.0
    prof["meru_enabled"] = False
    prof["cf_fno_loss"] = 500_000.0
    prof["stcg_equity"] = 200_000.0
    prof["bank_interest"] = 100_000.0
    calc = compute_tax_summary(prof)
    assert calc["taxable_fno_comm"] == 0.0
    assert calc["net_stcg"] == 200_000.0
    assert calc["taxable_bank_other"] == 100_000.0
    assert calc["cf_out"]["fno_loss"] == 400_000.0

    # Sec 87A marginal relief on standalone salary TDS (₹12.85L gross -> ₹12.10L taxable -> ₹10k basic * 1.04 = ₹10,400)
    p_sal = default_tax_profile("Test", "2026-27")
    p_sal["gross_salary"] = 1_285_000.0
    c_sal = compute_tax_summary(p_sal)
    assert c_sal["salary_tax_standalone"] == pytest.approx(10_400.0, abs=1.0)


def test_non_5paisa_includes_altiva_mf_and_skips_usd_and_dedups_schedule_112a(tmp_path: Path) -> None:
    db_path = tmp_path / "altiva.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acct_sif = get_or_create_account("Abhishek", "Edelweiss SIF", db_path=db_path)
    acct_usd = get_or_create_account("Abhishek", "PPFAS GIFT", db_path=db_path)
    insert_transactions(
        acct_sif["id"],
        [
            {"trade_date": "2026-06-08", "symbol": "ALTIVA_SIF", "asset_type": "MF", "side": "BUY", "quantity": 100, "price": 10.0, "amount": 1000.0, "fees": 5.0},
            {"trade_date": "2026-12-07", "symbol": "ALTIVA_SIF", "asset_type": "MF", "side": "SELL", "quantity": 100, "price": 12.0, "amount": 1200.0, "fees": 1.0},
        ],
        source="sif",
        db_path=db_path,
    )
    insert_transactions(
        acct_usd["id"],
        [
            {"trade_date": "2026-06-01", "symbol": "PPFAS_GIFT", "asset_type": "MF", "side": "BUY", "quantity": 10, "price": 100.0, "amount": 1000.0, "extra_data": {"currency": "USD"}},
            {"trade_date": "2026-12-01", "symbol": "PPFAS_GIFT", "asset_type": "MF", "side": "SELL", "quantity": 10, "price": 120.0, "amount": 1200.0, "extra_data": {"currency": "USD"}},
        ],
        source="usd",
        db_path=db_path,
    )
    res = compute_non_5paisa_realized_cg("Abhishek", "2026-27", db_path=db_path)
    assert res["stcg"] == 195.0
    assert "ALTIVA_SIF" in res["symbols"]
    assert "PPFAS_GIFT" not in res["symbols"]
    assert any("PPFAS_GIFT" in w for w in res["warnings"])

    # Verify build_tax_pack_export does not double-count non-5paisa LTCG
    prof = default_tax_profile("Abhishek", "2026-27")
    prof["ltcg_equity"] = 300_000.0
    summary = compute_tax_summary(prof)
    pack = build_tax_pack_export(
        "Abhishek",
        "2026-27",
        prof,
        summary,
        non_5p_cg={"ltcg": 50_000.0, "symbols": {"ALTIVA_SIF": {"stcg": 0.0, "ltcg": 50_000.0}}},
    )
    eq_line = pack["schedule_112a"][0]
    assert eq_line["gross_gain"] == 250_000.0


def test_mf_tax_category_classification() -> None:
    assert classify_mf_tax_category("Capitalmind Flexi Cap Fund Direct Growth") == "equity_oriented"
    assert classify_mf_tax_category("HDFC Liquid Fund Direct Growth") == "debt_slab"
    assert classify_mf_tax_category("ICICI Prudential NASDAQ 100 Index Fund") == "foreign_or_other_112"
    assert classify_mf_tax_category("Custom Fund", {"large_pct": 10, "mid_pct": 0, "small_pct": 0, "other_pct": 90}) == "debt_slab"


def test_cams_cas_tax_rows_and_fifo_cost() -> None:
    assert _map_cas_tx_side("STAMP_DUTY_TAX", "*** Stamp Duty ***") == "TAX_STAMP"
    assert _map_cas_tx_side("STT_TAX", "*** STT Paid ***") == "TAX_STT"
    assert _map_cas_tx_side("TDS_TAX", "*** TDS Deducted ***") == "TAX_TDS"
    assert _map_cas_tx_side("MISC", "Exit Load") == "MISC"
    # FIFO: buy 100@10 (1000) + stamp 1, buy 100@20 (2000), sell 100 -> remaining lot is 100@20 = 2000
    cost = _estimate_cost_from_transactions(
        [
            {"type": "PURCHASE", "units": 100, "amount": 1000, "description": "Buy"},
            {"type": "STAMP_DUTY_TAX", "units": 0, "amount": 1.0, "description": "Stamp Duty"},
            {"type": "PURCHASE", "units": 100, "amount": 2000, "description": "Buy"},
            {"type": "REDEMPTION", "units": -100, "amount": -2500, "description": "Sell"},
        ]
    )
    assert cost == pytest.approx(2000.0)


def test_26as_part_iii_and_bank_fy_filter() -> None:
    fake_text = (
        "PART-I Details of Tax Deducted at Source\n"
        "PART-III Details of Tax Paid\n"
        "1 100 0210001 15-Sep-2026 CHAL123 150000 150000\n"
    )

    class _FakePage:
        def extract_text(self) -> str:
            return fake_text

    class _FakePDF:
        pages = [_FakePage()]
        def __enter__(self): return self
        def __exit__(self, *a): return False

    with patch("pdfplumber.open", return_value=_FakePDF()):
        parsed = parse_26as_pdf(b"%PDF-fake", fy="2026-27")
    assert parsed["advance_tax_paid"] == 150_000.0
    assert len(parsed["advance_tax_challans"]) == 1

    csv_data = (
        "Date,Description,Deposit,Withdrawal\n"
        "10/03/2026,DIVIDEND RELIANCE,1000,\n"
        "15/06/2026,DIVIDEND TCS,2500,\n"
        "20/06/2026,FD INTEREST PAYOUT,3000,\n"
        "21/06/2026,CR INT REVERSAL,500,\n"
    ).encode()
    scanned = parse_bank_statement_income(csv_data, "hdfc.csv", fy="2026-27")
    assert scanned["dividend_total"] == 2500.0
    assert scanned["interest_total"] == 3000.0


def test_preview_dedup_occurrence_idx_and_extra_data_preserved(tmp_path: Path) -> None:
    db_path = tmp_path / "dedup.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acct = get_or_create_account("Abhishek", "5paisa", db_path=db_path)
    fills = [
        {"trade_date": "2026-12-01", "symbol": "ITC", "side": "BUY", "quantity": 10, "price": 400.0, "amount": 4000.0},
        {"trade_date": "2026-12-01", "symbol": "ITC", "side": "BUY", "quantity": 10, "price": 400.0, "amount": 4000.0},
    ]
    prev = preview_transaction_dedup(acct["id"], fills, db_path=db_path)
    ins = insert_transactions(acct["id"], fills, source="test", db_path=db_path)
    assert prev["new_count"] == ins["inserted"] == 2

    # Extra data preserved when excluded upsert has empty {}
    upsert_holdings(
        acct["id"],
        [{"symbol": "ALTIVA_SIF", "asset_type": "SIF", "quantity": 100, "avg_price": 10.0, "extra_data": {"manual_ltp": 11.5}}],
        db_path=db_path,
    )
    upsert_holdings(
        acct["id"],
        [{"symbol": "ALTIVA_SIF", "asset_type": "SIF", "quantity": 110, "avg_price": 10.2, "extra_data": {}}],
        db_path=db_path,
    )
    h = query_holdings(account_id=acct["id"], db_path=db_path)[0]
    assert h["extra_data"].get("manual_ltp") == 11.5


def test_smart_sync_3way_state_machine_and_local_ahead_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.backup_crypto.get_backup_passphrase", lambda *a, **k: None)
    loc_db = tmp_path / "local.db"
    drive_dir = tmp_path / "drive"
    drive_dir.mkdir()
    init_db(db_path=loc_db, seed_default_owners=True)

    # 1. First push to empty drive
    r1 = smart_sync(loc_db, backup_dir=drive_dir, repo_url="", sync_code=False)
    assert r1["status"] == "pushed" and r1["ok"] is True

    # 2. Immediate second sync -> up_to_date
    r2 = smart_sync(loc_db, backup_dir=drive_dir, repo_url="", sync_code=False)
    assert r2["status"] == "up_to_date"

    # 3. Local edit only (tax_profiles) -> auto push
    upsert_tax_profile("Abhishek", "2026-27", {"gross_salary": 1000.0}, db_path=loc_db)
    r3 = smart_sync(loc_db, backup_dir=drive_dir, repo_url="", sync_code=False)
    assert r3["status"] == "pushed"

    # 4. Simulate second machine modifying both local and remote -> conflict hard stop!
    upsert_tax_profile("Abhishek", "2026-27", {"gross_salary": 2000.0}, db_path=loc_db)
    remote_db = drive_dir / "portfolio.db"
    save_other_assets([{"owner": "Abhishek", "name": "PPF", "category": "Fixed Income", "current_value": 50000.0}], owner="Abhishek", db_path=remote_db)
    assert _detect_local_ahead_of_remote(loc_db, remote_db, "Drive") is not None
    r4 = smart_sync(loc_db, backup_dir=drive_dir, repo_url="", sync_code=False)
    assert r4["status"] == "conflict" and r4["ok"] is False
    assert "tax" in str(r4["local_summary"])
    assert "alt" in str(r4["remote_summary"])


def test_mf_monitor_rows_and_single_fund_prompt_and_ui_imports(tmp_path: Path) -> None:
    import ast
    import builtins
    import importlib
    from core.db import save_mf_source_snapshot
    from core.mf_stewardship import build_fund_monitor_rows, build_mf_intelligence_prompt_packet

    # 1. Verify every ui/*.py module imports cleanly and references no missing top-level imports like get_data_version
    for mod_name in (
        "ui.tab_overview",
        "ui.tab_holdings",
        "ui.tab_benchmark",
        "ui.tab_stewardship",
        "ui.tab_alt_assets",
        "ui.tab_tax",
        "ui.tab_upload",
        "ui.tab_gemini",
        "ui.sidebar",
        "ui.components",
        "ui.formatters",
    ):
        mod = importlib.import_module(mod_name)
        assert mod is not None
    # Verify tab_stewardship explicitly binds get_data_version
    import ui.tab_stewardship as ts_mod
    assert callable(ts_mod.get_data_version)

    # 2. Verify monitor row sorting (Review -> Watch -> On Track)
    schemes = [
        {
            "scheme_name": "Steady Fund - Direct Growth",
            "portfolio_weight_pct": 40.0,
            "aum_cr": 3000.0,
            "stock_count": 35,
            "top10_weight_pct": 45.0,
            "portfolio_turnover": 30.0,
            "cap_split": {"large": 50, "mid": 30, "small": 15, "cash": 5},
            "returns": {"6m": 5.0, "1y": 14.0, "3y": 18.0},
        },
        {
            "scheme_name": "Capitalmind Flexi Cap Fund - Direct Growth",
            "portfolio_weight_pct": 30.0,
            "aum_cr": 900.0,
            "stock_count": 32,
            "top10_weight_pct": 40.0,
            "portfolio_turnover": 110.0,
            "cap_split": {"large": 35, "mid": 35, "small": 25, "cash": 5},
            "returns": {"6m": 3.0, "1y": 11.0},
        },
        {
            "scheme_name": "Bloated Fund - Direct Growth",
            "portfolio_weight_pct": 30.0,
            "aum_cr": 15000.0,
            "stock_count": 112,
            "top10_weight_pct": 22.0,
            "portfolio_turnover": 40.0,
            "cap_split": {"large": 60, "mid": 25, "small": 10, "cash": 5},
            "returns": {"6m": -2.0, "1y": 4.0},
        },
    ]
    rows = build_fund_monitor_rows(schemes, {}, {})
    assert [r["status"] for r in rows] == ["Review", "Watch", "On Track"]

    # 3. Verify Single Fund prompt builds cleanly from cached DB snapshots
    db_path = tmp_path / "mf_mon.db"
    init_db(db_path=db_path, seed_default_owners=False)
    save_mf_source_snapshot(
        scheme_name="Capitalmind Flexi Cap Fund - Direct Plan - Growth",
        source_url="https://groww.in",
        doc_date="2026-12-01",
        portfolio_as_of_date="2026-11-30",
        content_hash="abc123",
        metrics={
            "category": "Flexi Cap",
            "aum_cr": 950.0,
            "portfolio_turnover": 115.0,
            "stock_count": 33,
            "top10_weight_pct": 41.0,
            "cap_split": {"large": 35.0, "mid": 35.0, "small": 25.0, "cash": 5.0},
            "top_sectors": [{"sector": "Financials", "weight_pct": 22.0}],
            "managers": [{"name": "Anoop Vijaykumar", "since": "2025-07-01"}],
            "returns": {"6m": 4.2, "1y": 11.5},
            "top_holdings": [{"company_name": "ICICI Bank", "weight_pct": 6.2, "sector": "Financials", "cap_bucket": "large"}],
            "all_holdings": [{"company_name": "ICICI Bank", "weight_pct": 6.2, "sector": "Financials", "cap_bucket": "large"}],
        },
        db_path=db_path,
    )
    pkt = build_mf_intelligence_prompt_packet(
        mf_holdings=[{"scheme_name": "Capitalmind Flexi Cap Fund - Direct Plan - Growth", "current_value": 5_000_000, "invested_value": 4_500_000}],
        owner_scope="Combined",
        db_path=db_path,
        prompt_mode="single",
        use_cached_snapshots=True,
        focus_schemes=["Capitalmind Flexi Cap Fund - Direct Plan - Growth"],
    )
    assert pkt["prompt_mode"] == "single"
    assert "Say vs. Do Audit" in pkt["prompt_text"]
    assert "Lag / Outperformance Attribution" in pkt["prompt_text"]
    assert "Capitalmind" in pkt["prompt_text"]
    assert pkt["used_cached_snapshots"] is True

