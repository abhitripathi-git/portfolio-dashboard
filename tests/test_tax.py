"""Unit tests for New Regime tax engine, Meru invoice anti-double-counting, bank scanner, and DB persistence."""

from __future__ import annotations

from core.db import get_connection, get_or_create_account, get_tax_profile, init_db, upsert_tax_profile
from core.tax import compute_meru_deduction, compute_non_5paisa_realized_cg, compute_tax_summary, default_tax_profile
from ingestion.tax_statements import parse_bank_statement_income, parse_fivepaisa_tax_pnl


def test_meru_tentative_vs_actual_no_double_count() -> None:
    p = default_tax_profile("Abhishek", "2026-27")
    p["fno_pnl"] = 1_200_000.0
    p["commodity_pnl"] = 0.0
    p["fno_comm_charges"] = 200_000.0  # Net pre-Meru profit = 10,00,000

    # Case 1: No invoices yet -> full 30% = 3,00,000 tentative
    m1 = compute_meru_deduction(p)
    assert m1["net_trading_profit_pre_meru"] == 1_000_000.0
    assert m1["actual_invoiced_fee"] == 0.0
    assert m1["tentative_meru_fee"] == 300_000.0
    assert m1["taxable_fno_comm"] == 700_000.0
    assert m1["has_tentative"] is True

    # Case 2: Q1+Q2 invoice uploaded covering 6,00,000 profit (fee = 1,80,000)
    # Tentative must apply ONLY to remaining 4,00,000 profit (fee = 1,20,000) -> total still 3,00,000
    p["meru_invoices"] = [
        {"date": "2026-09-30", "period": "Q1+Q2", "profit_covered": 600_000.0, "fee_amount": 180_000.0, "notes": ""}
    ]
    m2 = compute_meru_deduction(p)
    assert m2["actual_invoiced_fee"] == 180_000.0
    assert m2["tentative_meru_fee"] == 120_000.0
    assert m2["total_meru_fee"] == 300_000.0
    assert m2["has_tentative"] is True

    # Case 3: Full year invoiced -> tentative drops to 0
    p["meru_invoices"].append(
        {"date": "2026-12-31", "period": "Q3", "profit_covered": 400_000.0, "fee_amount": 120_000.0, "notes": ""}
    )
    m3 = compute_meru_deduction(p)
    assert m3["actual_invoiced_fee"] == 300_000.0
    assert m3["tentative_meru_fee"] == 0.0
    assert m3["has_tentative"] is False


def test_surcharge_cap_15_on_cg_and_dividend() -> None:
    p = default_tax_profile("Abhishek", "2026-27")
    p["gross_salary"] = 25_075_000.0  # Taxable salary = 2.5 Cr (>2 Cr -> 25% slab surcharge)
    p["stcg_equity"] = 1_000_000.0    # 20% = 2,00,000 basic tax; surcharge capped at 15%
    p["ltcg_equity"] = 1_125_000.0    # Above 1.25L = 10L * 12.5% = 1,25,000 basic tax; surcharge capped at 15%
    p["dividend_income"] = 500_000.0  # 30% = 1,50,000 basic tax; surcharge capped at 15%
    p["tds_lrs_tcs"] = 100_000.0

    res = compute_tax_summary(p)
    assert res["uncapped_surcharge_pct"] == 25.0
    assert res["cg_div_surcharge_pct"] == 15.0
    # Company covers full salary tax; non-salary tax is STCG+LTCG+Div at 15% surcharge + 4% cess minus 1L LRS TCS
    expected_non_sal = (200_000.0 + 125_000.0 + 150_000.0) * 1.15 * 1.04 - 100_000.0
    assert abs(res["net_tax_payable"] - expected_non_sal) < 5.0


def test_loss_setoff_rules() -> None:
    p = default_tax_profile("Tanu", "2026-27")
    p["gross_salary"] = 2_075_000.0  # Taxable salary = 20L
    p["stcg_equity"] = 400_000.0
    p["ltcg_equity"] = 300_000.0
    p["cf_ltcl"] = 500_000.0  # LTCL offsets LTCG (300k) only, NOT STCG (400k)
    p["fno_pnl"] = -100_000.0  # F&O loss offsets STCG (400k -> 300k), NOT salary

    res = compute_tax_summary(p)
    assert res["net_ltcg"] == 0.0
    assert res["cf_out"]["ltcl"] == 200_000.0
    assert res["net_stcg"] == 300_000.0
    assert res["taxable_salary"] == 2_000_000.0


def test_hdfc_bank_statement_scanner() -> None:
    csv_data = (
        "Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance\n"
        "10/06/26,ACH C-HDFC BANK LTD-DIVIDEND,123,10/06/26,,12500.00,100000\n"
        "30/06/26,CREDIT INTEREST CAPITALISED,456,30/06/26,,4200.50,104200.50\n"
        "15/07/26,FD INT-503001234567,789,15/07/26,,18500.00,122700.50\n"
        "20/07/26,NEFT CR-SALARY EMPLOYER,999,20/07/26,,350000.00,472700.50\n"
    ).encode("utf-8")
    scan = parse_bank_statement_income(csv_data, "hdfc_stmt.csv")
    assert scan["scanned_rows"] == 4
    assert scan["dividend_total"] == 12_500.0
    assert scan["interest_total"] == 22_700.50
    assert len(scan["matched_rows"]) == 3


def test_tax_profile_db_persistence(tmp_path) -> None:
    db_file = tmp_path / "test_tax.db"
    init_db(db_path=db_file, seed_default_owners=False)
    p = default_tax_profile("Abhishek", "2026-27")
    p["gross_salary"] = 5_000_000.0
    p["advance_tax_paid"] = 250_000.0
    upsert_tax_profile("Abhishek", "2026-27", p, db_path=db_file)

    loaded = get_tax_profile("Abhishek", "2026-27", db_path=db_file)
    assert loaded is not None
    assert loaded["gross_salary"] == 5_000_000.0
    assert loaded["advance_tax_paid"] == 250_000.0


def test_non_5paisa_realized_cg_fifo_and_excludes_5paisa(tmp_path) -> None:
    db_file = tmp_path / "test_cg.db"
    init_db(db_path=db_file, seed_default_owners=False)
    sif_acc = get_or_create_account("Abhishek", "Edelweiss SIF", "Altiva SIF", db_path=db_file)["id"]
    fp_acc = get_or_create_account("Abhishek", "5paisa", "5paisa Main", db_path=db_file)["id"]
    with get_connection(db_file) as conn:
        # Non-5paisa SIF buy + sell within FY 2026-27
        conn.execute(
            """INSERT INTO transactions (account_id, trade_date, symbol, side, quantity, price, amount, fees, dedup_hash, created_at)
               VALUES (?, '2026-06-08', 'ALTIVA_SIF', 'BUY', 100.0, 10.0, 995.0, 5.0, 'h1', '2026-06-08T00:00:00Z')""",
            (sif_acc,),
        )
        conn.execute(
            """INSERT INTO transactions (account_id, trade_date, symbol, side, quantity, price, amount, fees, dedup_hash, created_at)
               VALUES (?, '2026-12-07', 'ALTIVA_SIF', 'SELL', 100.0, 12.0, 1200.0, 1.0, 'h2', '2026-12-07T00:00:00Z')""",
            (sif_acc,),
        )
        # 5paisa trades must be excluded to prevent double-counting with 5paisa Tax P&L
        conn.execute(
            """INSERT INTO transactions (account_id, trade_date, symbol, side, quantity, price, amount, fees, dedup_hash, created_at)
               VALUES (?, '2026-05-01', 'RELIANCE', 'BUY', 10.0, 100.0, 1000.0, 0.0, 'h3', '2026-05-01T00:00:00Z')""",
            (fp_acc,),
        )
        conn.execute(
            """INSERT INTO transactions (account_id, trade_date, symbol, side, quantity, price, amount, fees, dedup_hash, created_at)
               VALUES (?, '2026-09-01', 'RELIANCE', 'SELL', 10.0, 150.0, 1500.0, 0.0, 'h4', '2026-09-01T00:00:00Z')""",
            (fp_acc,),
        )

    cg = compute_non_5paisa_realized_cg("Abhishek", "2026-27", db_path=db_file)
    assert cg["stcg"] == 200.0  # 1200 - (995 + 5)
    assert cg["ltcg"] == 0.0
    assert list(cg["symbols"].keys()) == ["ALTIVA_SIF"]


def test_epf_interest_challans_and_meru_gst_note_inference() -> None:
    p = default_tax_profile("Tanu", "2026-27")
    p["fno_pnl"] = 1_000_000.0
    p["bank_interest"] = 10_000.0
    p["epf_interest"] = 22_002.0
    # Meru total invoice (120,000) IS 30% GST-inclusive (~101,695 + 18% GST = 120,000) -> covers 4,00,000 profit
    p["meru_invoices"] = [
        {"date": "2026-10-01", "period": "Jan-Sep 2026", "profit_covered": 0.0, "fee_amount": 120_000.0, "notes": "Meru/013 (101,695 + 18,305 IGST)"}
    ]
    p["advance_tax_challans"] = [
        {"date": "2026-09-15", "ref": "2074089695", "type": "Advance Tax(100)", "amount": 100_000.0, "notes": ""},
        {"date": "2026-09-15", "ref": "P2625800027952", "type": "Advance Tax(100)", "amount": 130_000.0, "notes": ""},
    ]
    res = compute_tax_summary(p)
    assert res["taxable_bank_other"] == 32_002.0
    assert res["advance_tax_paid"] == 230_000.0
    # covered_profit inferred as 120,000 / 0.30 = 4,00,000 -> remaining 6,00,000 * 30% = 1,80,000
    assert abs(res["meru"]["covered_profit"] - 400_000.0) < 1.0
    assert abs(res["meru"]["tentative_meru_fee"] - 180_000.0) < 1.0


def test_fivepaisa_tax_pnl_detected_fy_and_pretax_label() -> None:
    csv_data = (
        "5paisa Tax P&L Summary for FY 2025-26,\n"
        "Short Term Capital Gain,150000\n"
        "Long Term Capital Gain,250000\n"
        "F&O Non-Speculative Pre-Tax Profit,800000\n"
        "F&O STT & Brokerage Charges,50000\n"
    ).encode("utf-8")
    parsed = parse_fivepaisa_tax_pnl(csv_data, "5p_tax_2526.csv")
    assert parsed["detected_fy"] == "2025-26"
    assert parsed["stcg_equity"] == 150_000.0
    assert parsed["ltcg_equity"] == 250_000.0
    assert parsed["fno_pnl"] == 800_000.0
    assert parsed["fno_comm_charges"] == 50_000.0
