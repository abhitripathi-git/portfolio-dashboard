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


def test_all_seven_tabs_render_cleanly_apptest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Execute every tab in headless Streamlit AppTest so undefined names / runtime crashes fail CI immediately."""
    import pandas as pd
    from streamlit.testing.v1 import AppTest
    import core.analytics as analytics
    import ui.tab_benchmark as tb
    from core.db import get_or_create_account, init_db, save_other_assets, upsert_holdings, upsert_mf_holdings, upsert_tax_profile
    from core.tax import default_tax_profile

    db = tmp_path / "smoke.db"
    init_db(db, seed_default_owners=True)
    acc = get_or_create_account("Abhishek", broker="5paisa", account_name="Abhishek - 5paisa", db_path=db)
    upsert_holdings(
        acc["id"],
        [{"symbol": "RELIANCE", "quantity": 10, "avg_price": 1200, "invested_value": 12000, "region": "India", "advisory_source": "Self"}],
        db_path=db,
    )
    upsert_mf_holdings(
        acc["id"],
        [{"folio_number": "F1", "scheme_name": "Capitalmind Flexi Cap Fund - Direct Plan - Growth", "amfi_code": "153738", "units": 1000, "avg_nav": 10.0, "invested_value": 10000, "region": "India", "advisory_source": "Self"}],
        db_path=db,
    )
    save_other_assets([{"owner": "Abhishek", "name": "PPF", "category": "Retirement & PPF", "invested_value": 50000, "current_value": 60000}], owner="Abhishek", db_path=db)
    prof = default_tax_profile("Abhishek", "2026-27")
    prof["gross_salary"] = 1_500_000.0
    prof["fno_pnl"] = 1_000_000.0
    prof["meru_invoices"] = [{"date": "2026-10-01", "period": "Jan-Sep 2026", "profit_covered": 0.0, "fee_amount": 100_000.0, "notes": "Meru/2026-27/012"}]
    prof["advance_tax_challans"] = [{"date": "2026-12-15", "ref": "C1", "type": "Advance Tax(100)", "amount": 50_000.0, "notes": ""}]
    upsert_tax_profile("Abhishek", "2026-27", prof, db_path=db)

    dates = pd.date_range("2024-01-01", "2026-12-24", freq="D")
    ser = pd.Series([10.0 + i * 0.005 for i in range(len(dates))], index=dates)
    eq_rows = [{"asset_class": "EQUITY", "asset_type": "EQUITY", "owner": "Abhishek", "account_id": acc["id"], "account_name": "Abhishek - 5paisa", "symbol": "RELIANCE", "company_name": "Reliance", "region": "India", "advisory_source": "Self", "quantity": 10, "avg_price": 1200, "current_price": 1300, "invested_value": 12000, "current_value": 13000, "unrealized_pnl": 1000, "unrealized_pnl_pct": 8.33, "day_change": 100, "day_change_pct": 0.77, "weight_pct": 54.2, "extra_data": {}}]
    mf_rows = [{"asset_class": "MF", "owner": "Abhishek", "account_id": acc["id"], "account_name": "Abhishek - 5paisa", "scheme_name": "Capitalmind Flexi Cap Fund - Direct Plan - Growth", "amfi_code": "153738", "folio_number": "F1", "region": "India", "advisory_source": "Self", "units": 1000, "avg_nav": 10.0, "current_nav": 11.0, "invested_value": 10000, "current_value": 11000, "unrealized_pnl": 1000, "unrealized_pnl_pct": 10.0, "weight_pct": 45.8, "extra_data": {}}]
    snap = {
        "owner": "Combined",
        "as_of_date": "2026-12-24",
        "fetched_at": "12:00",
        "totals": {"invested": 22000.0, "current_value": 24000.0, "pnl": 2000.0, "pnl_pct": 9.09, "day_change": 100.0, "day_change_pct": 0.42, "xirr": 12.0, "equity_invested": 12000.0, "equity_current_value": 13000.0, "mf_invested": 10000.0, "mf_current_value": 11000.0, "holdings_count": 1, "mf_count": 1},
        "equity_holdings": eq_rows,
        "mf_holdings": mf_rows,
        "holdings": eq_rows + mf_rows,
        "warnings": [],
    }

    monkeypatch.setattr("config.DB_PATH", db)
    monkeypatch.setattr("core.db.DB_PATH", db)
    monkeypatch.setattr("ui.sidebar.DB_PATH", db, raising=False)
    monkeypatch.setattr("app.get_enriched_snapshot", lambda **_kw: snap)
    monkeypatch.setattr("app.trigger_background_warmup", lambda *_a, **_kw: None)
    monkeypatch.setattr("app.trigger_startup_smart_sync", lambda *_a, **_kw: None)
    monkeypatch.setattr(analytics, "fetch_mf_historical_nav", lambda *_a, **_kw: ser)
    monkeypatch.setattr(analytics, "fetch_benchmark_series", lambda *_a, **_kw: ser)
    monkeypatch.setattr(tb, "request_or_peek_bg_task", lambda k, fn, **_kw: (fn(), None, False) if k[0] in ("roll_lab", "roll_lab_combined_mf") else (None, None, False))

    app_file = Path(__file__).resolve().parent.parent / "app.py"
    at = AppTest.from_file(app_file, default_timeout=25).run()
    assert not at.exception
    for tab in ("overview", "benchmarks", "holdings", "stewardship", "alt_assets", "tax", "upload"):
        at.segmented_control[0].set_value(tab).run()
        assert not at.exception, f"Tab '{tab}' raised: {at.exception[0].message}"


def test_full_sweep_regression_guards(tmp_path: Path) -> None:
    import pandas as pd
    from core.analytics import _compute_portfolio_xirr_from_transactions
    from core.db import _normalize_extra_data, get_connection, upsert_holding_baselines, upsert_mf_holdings
    from core.health import run_data_health_checks
    from core.mf_stewardship import _classify_scheme_holdings
    from ingestion._utils import build_extra_data, is_cell_empty, is_summary_or_total_row, normalize_date, normalize_side
    from ingestion.cams_cas import import_cams_cas
    from ingestion.manual_delta import add_manual_mf_transactions
    from ingestion.tax_statements import parse_bank_statement_income, parse_fivepaisa_tax_pnl
    from ui.formatters import format_xirr

    # 1. Pandas 3.x NaT/NA + side priority + integer Excel serial date + "Total Transport"
    assert is_cell_empty(pd.NaT) is True
    assert is_cell_empty(pd.NA) is True
    assert build_extra_data([pd.NaT, pd.NA, float("inf"), "ok"], {0: "a", 1: "b", 2: "c", 3: "d"}) == {"d": "ok"}
    assert normalize_side("LONG TERM SELL") == "SELL"
    assert normalize_side("SHORT TERM BUY") == "BUY"
    assert normalize_date(45658) == "2025-01-01"
    assert is_summary_or_total_row(["Total Transport Systems", 100]) is False
    assert is_summary_or_total_row(["Grand Total:", 100]) is True

    # 2. _normalize_extra_data validates strings and preserves nested dicts
    assert _normalize_extra_data("not-valid-json") == "{}"
    assert '"nested": {"a": 1}' in _normalize_extra_data({"nested": {"a": 1}})

    # 3. Health check does not create an empty DB file for a nonexistent path
    missing_db = tmp_path / "does_not_exist.db"
    h_res = run_data_health_checks(db_path=missing_db)
    assert h_res["status"] == "error"
    assert not missing_db.exists()

    # 4. Empty NSE cap universe must NOT poison cap_split as 100% small cap
    parsed_h = _classify_scheme_holdings(
        [{"nature_name": "EQUITY", "company_name": "Reliance Industries", "stock_search_id": "reliance-industries", "corpus_per": 100.0}],
        {},
    )
    assert parsed_h["cap_lookup_ok"] is False
    assert parsed_h["cap_split"] == {}

    # 5. XIRR preserves opening baseline when post-baseline BUY exists & respects include_equity=False
    db_x = tmp_path / "xirr.db"
    init_db(db_x, seed_default_owners=False)
    acc = get_or_create_account("Abhishek", "5paisa", db_path=db_x)
    upsert_holding_baselines(
        acc["id"],
        [{"symbol": "TCS", "quantity": 10, "avg_price": 3000.0, "invested_value": 30000.0, "as_of_date": "2024-01-01"}],
        db_path=db_x,
    )
    insert_transactions(
        acc["id"],
        [{"trade_date": "2025-01-01", "symbol": "TCS", "side": "BUY", "quantity": 10, "price": 4000.0, "amount": 40000.0}],
        source="test",
        db_path=db_x,
    )
    from datetime import date
    _, eq_xirr, _ = _compute_portfolio_xirr_from_transactions(
        "Abhishek", set(), True, 90000.0, 0.0, date(2026, 1, 1), db_x, include_equity=True
    )
    assert eq_xirr is not None and 0.10 < eq_xirr < 0.30
    ov_no_eq, eq_no_eq, _ = _compute_portfolio_xirr_from_transactions(
        "Abhishek", set(), True, 0.0, 0.0, date(2026, 1, 1), db_x, include_equity=False
    )
    assert ov_no_eq is None and eq_no_eq is None

    # 6. Manual MF tx preserves existing tax_category="debt_slab"
    db_mf = tmp_path / "mf_cat.db"
    init_db(db_mf, seed_default_owners=False)
    acc_mf = get_or_create_account("Abhishek", "cams_cas", db_path=db_mf)
    upsert_mf_holdings(
        acc_mf["id"],
        [{"folio_number": "F1", "scheme_name": "HDFC Liquid Fund - Direct Growth", "amfi_code": "119063", "units": 10.0, "avg_nav": 4000.0, "invested_value": 40000.0, "tax_category": "debt_slab", "as_of_date": "2026-01-01"}],
        db_path=db_mf,
    )
    add_manual_mf_transactions(
        [{"scheme_name": "HDFC Liquid Fund - Direct Growth", "amfi_code": "119063", "folio_number": "F1", "trade_date": "2026-02-01", "side": "BUY", "units": 5.0, "nav": 4100.0}],
        owner="Abhishek",
        broker="cams_cas",
        db_path=db_mf,
    )
    with get_connection(db_mf) as c:
        tc = c.execute("SELECT tax_category FROM mf_holdings WHERE folio_number='F1'").fetchone()[0]
    assert tc == "debt_slab"

    # 7. Transaction-only CAMS CSV import does not wipe existing mf_holdings
    tx_csv = (
        "Date,Scheme Name,Transaction Type,Units,NAV,Amount\n"
        "2026-03-01,HDFC Liquid Fund - Direct Growth,PURCHASE,1,4150,4150\n"
        "2026-03-02,HDFC Liquid Fund - Direct Growth,STAMP_DUTY_TAX,0,0,0.2\n"
    ).encode()
    import_cams_cas(tx_csv, "mf_tx.csv", owner="Abhishek", replace_mf=True, db_path=db_mf)
    with get_connection(db_mf) as c:
        cnt = c.execute("SELECT COUNT(*) FROM mf_holdings").fetchone()[0]
        bad_sides = c.execute("SELECT COUNT(*) FROM transactions WHERE side NOT IN ('BUY','SELL','DIVIDEND','BONUS','SPLIT')").fetchone()[0]
    assert cnt == 1 and bad_sides == 0

    # 8. Duplicate headers in tabular P&L and bank statement + March 31 timestamp
    dup_csv = b"Scrip,Short Term,Short Term\nTCS,100,200\n"
    parsed_pnl = parse_fivepaisa_tax_pnl(dup_csv, "pnl.csv")
    assert parsed_pnl["stcg_equity"] == 300.0
    assert "client_code" in parsed_pnl

    bank_csv = (
        "Date,Narration,Credit,Credit\n"
        "31/03/2027 14:30:00,DIVIDEND INFY,1200,\n"
    ).encode()
    scanned = parse_bank_statement_income(bank_csv, "bank.csv", fy="2026-27")
    assert scanned["dividend_total"] == 1200.0

    # 9. format_xirr handles non-numeric input safely
    assert format_xirr("bad") == "N/A"  # type: ignore[arg-type]


def test_visual_layout_and_adversarial_regression_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pandas as pd
    import plotly.graph_objects as go
    from core import analytics as A
    from ui.components import build_segmented_bar_html
    from ui.formatters import short_scheme_name, style_plotly_fig

    # 1. style_plotly_fig puts legend BELOW chart (prevents title-vs-legend overlap)
    fig = style_plotly_fig(go.Figure(), title="Underwater Drawdown (%)", height=370)
    assert fig.layout.legend.y is not None and float(fig.layout.legend.y) < 0
    assert fig.layout.legend.yanchor == "top"
    assert fig.layout.margin.b is not None and int(fig.layout.margin.b) >= 58

    # 2. short_scheme_name cleans verbose AMFI names
    assert "Direct" not in short_scheme_name("Capitalmind Flexi Cap Fund - Direct Plan - Growth", 30)
    assert len(short_scheme_name("Motilal Oswal Nifty Midcap 150 Momentum 50 Index Fund - Direct Plan - Growth", 30)) <= 30

    # 3. Segmented bar hover tooltip must NOT double-escape "&"
    html_out = build_segmented_bar_html("Mix", [{"label": "Retirement & PPF", "value": 100.0, "color": "#3B6FD8"}])
    assert "&amp;amp;" not in html_out
    assert "Retirement &amp; PPF" in html_out

    # 4. _simulate_holdings_vs_benchmark must NOT multiply matched benchmark by b0/100 (~240x bug)
    dates = pd.date_range("2026-01-01", periods=5, freq="D")
    px_df = pd.DataFrame({"TCS": [100.0, 102.0, 104.0, 106.0, 110.0]}, index=dates)
    bm_ser = pd.Series([24000.0, 24240.0, 24480.0, 24720.0, 25200.0], index=dates)
    sim = A._simulate_holdings_vs_benchmark(
        qty_map={"TCS": 100.0},
        fallback_price_map={"TCS": 100.0},
        price_df=px_df,
        bench_series=bm_ser,
        owner_label="Test",
        benchmark_key="NIFTY_50",
        benchmark_label="Nifty 50",
        start_iso="2026-01-01",
        end_iso="2026-01-05",
        included_symbols=["TCS"],
        excluded_list=[],
        warnings=[],
    )
    assert sim["summary"]["benchmark_matched_value"] == pytest.approx(10500.0, abs=1.0)
    assert sim["summary"]["portfolio_end_value"] == pytest.approx(11000.0, abs=1.0)

    # 5. XIRR must suppress bogus >300% / uncovered-sell returns instead of showing +1256%
    db_inc = tmp_path / "inc_xirr.db"
    init_db(db_inc, seed_default_owners=False)
    acc = get_or_create_account("Abhishek", "5paisa", db_path=db_inc)
    insert_transactions(
        acc["id"],
        [
            {"trade_date": "2025-04-01", "symbol": "TCS", "side": "BUY", "quantity": 1, "price": 1000.0, "amount": 1000.0},
            {"trade_date": "2025-04-05", "symbol": "TCS", "side": "SELL", "quantity": 100, "price": 1000.0, "amount": 100000.0},
        ],
        source="test",
        db_path=db_inc,
    )
    from datetime import date
    ov_x, eq_x, x_warns = A._compute_portfolio_xirr_from_transactions(
        "Abhishek", set(), True, 50000.0, 0.0, date(2026, 1, 1), db_inc, include_equity=True
    )
    assert ov_x is None and eq_x is None
    assert any("pre-window" in w for w in x_warns)

    # 6. compute_non_5paisa_realized_cg skips cost_currency="USD"
    from core.tax import compute_non_5paisa_realized_cg
    db_usd = tmp_path / "usd_cg.db"
    init_db(db_usd, seed_default_owners=False)
    acc_u = get_or_create_account("Abhishek", "PPFAS GIFT", db_path=db_usd)
    insert_transactions(
        acc_u["id"],
        [
            {"trade_date": "2026-06-01", "symbol": "GIFT_FOF", "asset_type": "MF", "side": "BUY", "quantity": 10, "price": 10.0, "amount": 100.0, "extra_data": {"cost_currency": "USD"}},
            {"trade_date": "2026-10-01", "symbol": "GIFT_FOF", "asset_type": "MF", "side": "SELL", "quantity": 10, "price": 15.0, "amount": 150.0, "extra_data": {"cost_currency": "USD"}},
        ],
        source="test",
        db_path=db_usd,
    )
    res_u = compute_non_5paisa_realized_cg("Abhishek", "2026-27", db_path=db_usd)
    assert res_u["stcg"] == 0.0 and "GIFT_FOF" not in res_u["symbols"]
    assert any("GIFT_FOF" in w for w in res_u["warnings"])


def test_rolling_and_drawdown_domain_auditor_edge_cases() -> None:
    import numpy as np
    import pandas as pd
    from core.analytics import compute_rolling_and_drawdown

    # 1. Filters out Inf and <= 0 values cleanly (no NaN cummax poisoning)
    dates = pd.date_range("2025-01-01", periods=10, freq="D")
    bad_ser = pd.Series([100.0, np.inf, 102.0, -5.0, 0.0, 105.0, np.nan, 103.0, 104.0, 106.0], index=dates)
    r_bad = compute_rolling_and_drawdown(bad_ser, window_days=5, window_label="5D")
    assert r_bad["has_data"] is True
    assert all(np.isfinite(v) for v in r_bad["drawdown"]["values"])

    # 2. Monotonic all-time-high series must NOT report fake "Recovered in 0d"
    mono = pd.Series([100.0 + i for i in range(40)], index=pd.date_range("2026-01-01", periods=40, freq="D"))
    r_mono = compute_rolling_and_drawdown(mono, window_days=10, window_label="10D")
    assert r_mono["drawdown"]["max_dd_pct"] == 0.0
    assert r_mono["drawdown"]["recovery_days"] is None
    assert r_mono["drawdown"]["days_underwater_now"] == 0
    assert r_mono["drawdown"]["ulcer_index"] == 0.0

    # 3. 6M window uses annualized-equivalent 12% hurdle (~5.81%-5.83%), NOT 12.0%
    idx_6m = pd.date_range("2025-01-01", periods=250, freq="D")
    ser_6m = pd.Series([100.0 * (1.0004 ** i) for i in range(250)], index=idx_6m)
    r_6m = compute_rolling_and_drawdown(ser_6m, window_days=182, window_label="6M")
    assert 5.7 <= r_6m["hurdle_pct"] <= 5.9
    assert r_6m["rolling"]["hurdle_pct"] == r_6m["hurdle_pct"]
    assert "p10_pct" in r_6m["rolling"] and "std_pct" in r_6m["rolling"]
    assert r_6m["rolling"]["gt_12_pct"] == 100.0  # ~7.55% 6M return beats ~5.81% annualized 12% hurdle

    # 4. Drawdown peak -> trough -> still underwater reports fall_days, current_dd_pct, days_underwater_now, ulcer_index
    dd_idx = pd.date_range("2026-01-01", periods=6, freq="D")
    dd_ser = pd.Series([100.0, 120.0, 96.0, 90.0, 108.0, 102.0], index=dd_idx)
    r_dd = compute_rolling_and_drawdown(dd_ser, window_days=365, window_label="1Y")
    dd = r_dd["drawdown"]
    assert dd["max_dd_pct"] == pytest.approx(-25.0, abs=0.01)
    assert dd["fall_days"] == 2  # Jan 2 -> Jan 4
    assert dd["recovery_days"] is None
    assert dd["current_dd_pct"] == pytest.approx(-15.0, abs=0.01)
    assert dd["days_underwater_now"] == 4  # Jan 2 -> Jan 6
    assert dd["ulcer_index"] > 0

    # 5. Stale >7-day gap must NOT match via merge_asof backward tolerance
    gap_idx = pd.to_datetime(["2025-01-01", "2026-01-15"])
    gap_ser = pd.Series([100.0, 110.0], index=gap_idx)
    r_gap = compute_rolling_and_drawdown(gap_ser, window_days=365, window_label="1Y")
    assert r_gap["rolling"] is None


def test_no_undefined_names_across_codebase() -> None:
    """Permanent static guard catching missing imports / NameErrors even inside unexecuted button callbacks."""
    import ast
    import builtins

    bi = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__", "__spec__", "__all__", "__path__", "__annotations__"}
    root = Path(__file__).resolve().parent.parent

    def _scan_file(p: Path) -> list[tuple[int, str]]:
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        errs: list[tuple[int, str]] = []

        class _V(ast.NodeVisitor):
            def __init__(self) -> None:
                self.scopes: list[set[str]] = [set(bi)]

            def _bind(self, target: ast.AST) -> None:
                if isinstance(target, ast.Name):
                    self.scopes[-1].add(target.id)
                elif isinstance(target, (ast.Tuple, ast.List)):
                    for e in target.elts:
                        self._bind(e)
                elif isinstance(target, ast.Starred):
                    self._bind(target.value)

            def _prebind(self, stmts: list[ast.stmt]) -> None:
                for n in stmts:
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        self.scopes[-1].add(n.name)
                    elif isinstance(n, ast.Import):
                        for a in n.names:
                            self.scopes[-1].add(a.asname or a.name.split(".")[0])
                    elif isinstance(n, ast.ImportFrom):
                        for a in n.names:
                            if a.name != "*":
                                self.scopes[-1].add(a.asname or a.name)
                    elif isinstance(n, ast.Try):
                        self._prebind(n.body)
                        self._prebind(n.orelse)
                        self._prebind(n.finalbody)
                        for h in n.handlers:
                            self._prebind(h.body)
                    elif isinstance(n, ast.If):
                        self._prebind(n.body)
                        self._prebind(n.orelse)

            def visit_Module(self, node: ast.Module) -> None:
                self._prebind(node.body)
                self.generic_visit(node)

            def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                for d in node.decorator_list:
                    self.visit(d)
                for d in node.args.defaults:
                    self.visit(d)
                for d in node.args.kw_defaults:
                    if d:
                        self.visit(d)
                self.scopes[-1].add(node.name)
                self.scopes.append(set())
                args = node.args
                for a in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                    self.scopes[-1].add(a.arg)
                if args.vararg:
                    self.scopes[-1].add(args.vararg.arg)
                if args.kwarg:
                    self.scopes[-1].add(args.kwarg.arg)

                def _locals(stmts: list[ast.stmt]) -> None:
                    for s in stmts:
                        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            self.scopes[-1].add(s.name)
                        elif isinstance(s, ast.Import):
                            for a in s.names:
                                self.scopes[-1].add(a.asname or a.name.split(".")[0])
                        elif isinstance(s, ast.ImportFrom):
                            for a in s.names:
                                if a.name != "*":
                                    self.scopes[-1].add(a.asname or a.name)
                        elif isinstance(s, ast.Assign):
                            for t in s.targets:
                                self._bind(t)
                        elif isinstance(s, ast.AnnAssign) and s.value:
                            self._bind(s.target)
                        elif isinstance(s, ast.AugAssign):
                            self._bind(s.target)
                        elif isinstance(s, (ast.For, ast.AsyncFor)):
                            self._bind(s.target)
                            _locals(s.body)
                            _locals(s.orelse)
                        elif isinstance(s, (ast.With, ast.AsyncWith)):
                            for it in s.items:
                                if it.optional_vars:
                                    self._bind(it.optional_vars)
                            _locals(s.body)
                        elif isinstance(s, ast.If):
                            _locals(s.body)
                            _locals(s.orelse)
                        elif isinstance(s, ast.While):
                            _locals(s.body)
                            _locals(s.orelse)
                        elif isinstance(s, ast.Try):
                            _locals(s.body)
                            _locals(s.orelse)
                            _locals(s.finalbody)
                            for h in s.handlers:
                                if h.name:
                                    self.scopes[-1].add(h.name)
                                _locals(h.body)
                        elif isinstance(s, ast.NamedExpr):
                            self._bind(s.target)

                _locals(node.body)
                for s in node.body:
                    self.visit(s)
                self.scopes.pop()

            visit_FunctionDef = _visit_func
            visit_AsyncFunctionDef = _visit_func

            def visit_Lambda(self, node: ast.Lambda) -> None:
                self.scopes.append(set())
                args = node.args
                for a in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                    self.scopes[-1].add(a.arg)
                if args.vararg:
                    self.scopes[-1].add(args.vararg.arg)
                if args.kwarg:
                    self.scopes[-1].add(args.kwarg.arg)
                self.visit(node.body)
                self.scopes.pop()

            def _visit_comp(self, node: Any) -> None:
                self.scopes.append(set())
                for g in node.generators:
                    self.visit(g.iter)
                    self._bind(g.target)
                    for cond in g.ifs:
                        self.visit(cond)
                if hasattr(node, "key"):
                    self.visit(node.key)
                    self.visit(node.value)
                else:
                    self.visit(node.elt)
                self.scopes.pop()

            visit_ListComp = _visit_comp
            visit_SetComp = _visit_comp
            visit_GeneratorExp = _visit_comp
            visit_DictComp = _visit_comp

            def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
                self.visit(node.value)
                self._bind(node.target)

            def visit_Assign(self, node: ast.Assign) -> None:
                self.visit(node.value)
                for t in node.targets:
                    self._bind(t)

            def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
                if node.value:
                    self.visit(node.value)
                self._bind(node.target)

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                for b in node.bases:
                    self.visit(b)
                self.scopes[-1].add(node.name)
                self.scopes.append(set())
                self._prebind(node.body)
                for s in node.body:
                    self.visit(s)
                self.scopes.pop()

            def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
                if node.type:
                    self.visit(node.type)
                if node.name:
                    self.scopes[-1].add(node.name)
                for s in node.body:
                    self.visit(s)

            def visit_Name(self, node: ast.Name) -> None:
                if isinstance(node.ctx, ast.Load) and not any(node.id in sc for sc in self.scopes):
                    errs.append((node.lineno, node.id))

        _V().visit(tree)
        return errs

    found: dict[str, list[tuple[int, str]]] = {}
    for p in sorted(root.rglob("*.py")):
        if any(part in {".venv", "data", ".git", "__pycache__"} for part in p.parts):
            continue
        errs = _scan_file(p)
        if errs:
            found[str(p.relative_to(root))] = errs
    assert not found, f"Undefined names detected: {found}"


def test_combined_mf_rolling_index_no_launch_jump(monkeypatch: pytest.MonkeyPatch) -> None:
    import pandas as pd
    from core import analytics as A

    # Fund A runs flat 100 -> 100 across 10 days (with datetime64[s]); Fund B launches on day 5 at NAV 500 with huge units
    d_all = pd.date_range("2025-01-01", periods=10, freq="D")
    s_a = pd.Series([100.0] * 10, index=d_all.as_unit("s"))
    s_b = pd.Series([500.0, 550.0, 550.0, 550.0, 550.0], index=d_all[5:].as_unit("us"))

    # If Fund B caused a launch jump on day 5, index would leap above 100 immediately on day 5
    idx = A._build_combined_mf_index_series({"111": s_a, "222": s_b}, {"111": 1.0, "222": 100.0})
    assert float(idx.iloc[5]) == pytest.approx(100.0, abs=1e-6)
    # On day 6, Fund B rises +10% at ~99.8% weight -> combined rises ~+9.98%
    assert float(idx.iloc[6]) > 109.5

    # Full builder skips non-AMFI funds cleanly and returns valid stats
    monkeypatch.setattr(A, "fetch_mf_historical_nav", lambda code, *a, **kw: s_a if code == "111" else s_b)
    monkeypatch.setattr(A, "fetch_benchmark_series", lambda *a, **kw: s_a)
    res = A.build_combined_mf_rolling_drawdown_lab(
        mf_holdings=[
            {"amfi_code": "111", "scheme_name": "Fund A", "units": 1.0},
            {"amfi_code": "222", "scheme_name": "Fund B", "units": 100.0},
            {"amfi_code": "PPFAS_GIFT", "scheme_name": "PPFAS GIFT City", "units": 10.0},
        ],
        benchmark_key="NIFTY_500",
        window_label="1Y",
    )
    assert res["included_count"] == 2
    assert res["total_amfi_count"] == 2
    assert res["skipped_non_amfi"] == ["PPFAS GIFT City"]
    assert res["fund"]["has_data"] is True

    # Rolling comparison computes exact overlapping beat % and median edge
    cmp_out = A._compute_rolling_comparison(
        {"rolling": {"dates": ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"], "values": [12.0, 8.0, 15.0, 10.0]}},
        {"rolling": {"dates": ["2026-01-02", "2026-01-03", "2026-01-04", "2026-01-05"], "values": [10.0, 10.0, 6.0, 99.0]}},
    )
    assert cmp_out is not None
    assert cmp_out["overlap_count"] == 3
    assert cmp_out["beat_pct"] == pytest.approx(66.7, abs=0.1)
    assert cmp_out["excess_median_pct"] == pytest.approx(4.0, abs=0.01)


def test_tri_benchmark_capture_ratios_and_calendar_years(monkeypatch: pytest.MonkeyPatch) -> None:
    import pandas as pd
    from core import analytics as A

    # 1. _fetch_rolling_benchmark_tri falls back cleanly to Yahoo PRI when AMFI fails
    dates = pd.date_range("2022-01-01", "2025-12-31", freq="D")
    bm = pd.Series([100.0 * (1.0005 ** i) for i in range(len(dates))], index=dates)
    monkeypatch.setattr(A, "fetch_mf_historical_nav", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr(A, "fetch_benchmark_series", lambda *a, **kw: bm)
    got_s, got_src = A._fetch_rolling_benchmark_tri("NIFTY_500", "2022-01-01", "2025-12-31")
    assert not got_s.empty and "PRI" in got_src

    # 2. Capture ratios: fund rises 1.2x in up months & falls 0.5x in down months -> Up ~120%, Down ~50%
    m_dates = pd.date_range("2022-01-01", periods=1095, freq="D")
    b_rets = [0.002 if (d.month % 2 == 1) else -0.001 for d in m_dates]
    f_rets = [0.0024 if (d.month % 2 == 1) else -0.0005 for d in m_dates]
    b_vals = [100.0]
    f_vals = [100.0]
    for br, fr in zip(b_rets[1:], f_rets[1:]):
        b_vals.append(b_vals[-1] * (1.0 + br))
        f_vals.append(f_vals[-1] * (1.0 + fr))
    b_ser = pd.Series(b_vals, index=m_dates)
    f_ser = pd.Series(f_vals, index=m_dates)
    cap = A._compute_capture_ratios(f_ser, b_ser, max_months=36)
    assert cap is not None
    assert 115.0 <= cap["up_capture_pct"] <= 125.0
    assert 45.0 <= cap["down_capture_pct"] <= 55.0

    # 3. Calendar-year returns align partial launch year & compute exact excess
    cy = A._compute_calendar_year_returns(f_ser, b_ser, max_years=7)
    assert len(cy) == 3
    assert cy[0]["label"].endswith("*") and cy[0]["is_partial"] is True
    assert cy[1]["label"] == "2023" and cy[1]["is_partial"] is False
    assert cy[1]["excess_pct"] == pytest.approx(cy[1]["fund_ret_pct"] - cy[1]["bm_ret_pct"], abs=0.02)

    # 4. _best_scheme_match defaults to Direct Plan - Growth when plan/option omitted
    from core.market_data import _best_scheme_match
    choices = {
        "100001": "Sample Flexi Cap Fund - Regular Plan - Growth",
        "100002": "Sample Flexi Cap Fund - Direct Plan - IDCW",
        "100003": "Sample Flexi Cap Fund - Direct Plan - Growth",
    }
    assert _best_scheme_match("Sample Flexi Cap Fund", choices) == "100003"
    assert _best_scheme_match("Sample Flexi Cap Fund Regular Plan Growth", choices) == "100001"








