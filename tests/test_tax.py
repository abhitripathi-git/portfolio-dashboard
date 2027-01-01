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


def test_basic_exemption_shift_87a_marginal_relief_and_loss_setoff() -> None:
    # 1. Resident individual with ₹0 slab income + ₹10L STCG gets ₹4L basic exemption shifted
    p1 = default_tax_profile("Spouse", "2026-27")
    p1["stcg_equity"] = 1_000_000.0
    r1 = compute_tax_summary(p1)
    assert r1["basic_exemp_shifted_to_cg"] == 400_000.0
    assert r1["basic_stcg_tax"] == 120_000.0  # (10L - 4L) * 20%

    # 2. Marginal relief at ₹50L with ₹12L slab income (Sec 87A zeroes slab tax!)
    p2 = default_tax_profile("Test", "2026-27")
    p2["gross_salary"] = 1_275_000.0  # taxable salary = ₹12L -> slab tax ₹0 after 87A
    p2["stcg_equity"] = 3_850_000.0   # total = ₹50.5L -> excess over ₹50L = ₹50k
    r2 = compute_tax_summary(p2)
    # At ₹50L (excess ₹50k removed from slab first -> ₹11.5L slab [₹0 after 87A] + ₹38.5L STCG [₹7.70L]):
    # max total tax = ₹7.70L + ₹0.50L = ₹8.20L -> surcharge capped at ₹50,000 (vs raw ₹77,000)!
    assert abs(r2["surcharge"] - 50_000.0) < 1.0

    # 3. Negative ltcg_112_other offsets net_ltcg (Sec 70(3))
    p3 = default_tax_profile("Test", "2026-27")
    p3["ltcg_equity"] = 500_000.0
    p3["ltcg_112_other"] = -200_000.0
    r3 = compute_tax_summary(p3)
    assert r3["net_ltcg"] == 300_000.0
    assert r3["net_ltcg_other"] == 0.0

    # 4. STCL offsets positive other_cg_slab (Sec 50AA) before carry-forward
    p4 = default_tax_profile("Test", "2026-27")
    p4["stcg_equity"] = -100_000.0
    p4["other_cg_slab"] = 150_000.0
    r4 = compute_tax_summary(p4)
    assert r4["taxable_other_cg_slab"] == 50_000.0
    assert r4["cf_out"]["stcl"] == 0.0


def test_sec_234c_234b_interest_estimate() -> None:
    p = default_tax_profile("Abhishek", "2026-27")
    p["fno_pnl"] = 5_000_000.0
    p["advance_tax_challans"] = [
        {"date": "2026-12-15", "ref": "C1", "type": "Advance Tax(100)", "amount": 100_000.0, "notes": ""}
    ]
    res = compute_tax_summary(p)
    assert res["sec_234c_est"] > 0.0
    assert res["sec_234b_monthly_est"] > 0.0


def test_parse_salary_tax_sheet_pdf_no_pii(monkeypatch) -> None:
    import pdfplumber
    from ingestion.tax_statements import parse_salary_tax_sheet_pdf

    sample_text = (
        "Income Tax Computation Sheet 30-Nov-2026\n"
        "Employee No. 22916547 Name Test User\n"
        "PAN ABCDE1234F\n"
        "Tax Regime New\n"
        "ANNUAL NPS 99558\n"
        "ESOP 1762819\n"
        "GROSS INCOME 18838910\n"
        "STANDARD DEDUCTION 75000\n"
        "TAXABLE SALARY 18763910\n"
        "SEC80CCD_2 99558\n"
        "TAXABLE INCOME 18664352\n"
        "TOTAL TAX 6194450\n"
        "TAX DEDUCTED TILL DATE 3772816\n"
        "ESOP TAX DEDUCTION 632499\n"
        "NET TAX PAYABLE 1789135\n"
        "CURRENT MONTH TAX 357827\n"
    )

    class FakePage:
        def extract_text(self):
            return sample_text

    class FakePDF:
        pages = [FakePage()]
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(pdfplumber, "open", lambda *a, **kw: FakePDF())
    parsed = parse_salary_tax_sheet_pdf(b"%PDF-fake")
    assert parsed["sheet_date"] == "2026-11-30"
    assert parsed["detected_fy"] == "2026-27"
    assert parsed["gross_salary"] == 18_838_910.0
    assert parsed["standard_deduction"] == 75_000.0
    assert parsed["employer_nps"] == 99_558.0
    assert parsed["total_tax_projected"] == 6_194_450.0
    assert parsed["tds_ytd_total"] == 4_405_315.0
    assert "ABCDE1234F" not in str(parsed)
    assert "22916547" not in str(parsed)


def test_mf_nav_cache_key_alignment_and_crypto_perms(tmp_path) -> None:
    import os
    from core.market_data import _mf_nav_key, get_cached_prices_only, _CACHE
    from core.backup_crypto import encrypt_file, decrypt_file

    key = _mf_nav_key("153738", "Capitalmind Flexi Cap Fund")
    assert key == ("mf_nav", "153738")
    _CACHE.set(key, {"nav": 10.71, "last_updated": "24-12-2026"})
    _, mf_out, _, _ = get_cached_prices_only([], [("153738", "Any Variant Name")])
    assert mf_out[("153738", "Any Variant Name")]["nav"] == 10.71

    src = tmp_path / "plain.db"
    enc = tmp_path / "plain.db.enc"
    dec = tmp_path / "dec.db"
    src.write_bytes(b"SQLite test payload")
    encrypt_file(src, enc, "test-passphrase")
    decrypt_file(enc, dec, "test-passphrase")
    assert (os.stat(enc).st_mode & 0o777) == 0o600
    assert (os.stat(dec).st_mode & 0o777) == 0o600
    assert dec.read_bytes() == b"SQLite test payload"


def test_parse_meru_invoice_pdf_no_pii(monkeypatch) -> None:
    import pdfplumber
    from ingestion.tax_statements import parse_meru_invoice_pdf

    sample_text = (
        "INVOICE\n"
        "Meru Capitals and Investments Private Limited\n"
        "GSTIN Number: 06AANCM6466A1ZF\n"
        "Invoice Serial Number: Meru/2026-27/012\n"
        "Invoice Date: 01-Oct-26\n"
        "Name : Test Receiver\n"
        "1 Consulting Fee Jan-Sep 2026 137,497.00 137,497.00\n"
        "Total Before GST ₹ 137,497.00\n"
        "CGST 0% ₹ -\n"
        "SGST 0% ₹ -\n"
        "IGST 18% ₹ 24,749.00\n"
        "Total After GST ₹ 162,246.00\n"
        "Credit Account Number 50200049537907\n"
    )

    class FakePage:
        def extract_text(self):
            return sample_text

    class FakePDF:
        pages = [FakePage()]
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(pdfplumber, "open", lambda *a, **kw: FakePDF())
    parsed = parse_meru_invoice_pdf(b"%PDF-fake")
    assert parsed["invoice_no"] == "Meru/2026-27/012"
    assert parsed["date"] == "2026-10-01"
    assert parsed["period"] == "Jan-Sep 2026"
    assert parsed["base_amount"] == 137_497.0
    assert parsed["gst_amount"] == 24_749.0
    assert parsed["fee_amount"] == 162_246.0
    assert "50200049537907" not in str(parsed)


def test_dropdown_agnostic_owner_and_period_fy_routing(monkeypatch) -> None:
    import pdfplumber
    from ingestion.tax_statements import (
        _detect_owner_from_text,
        _infer_service_fy_from_period,
        parse_meru_invoice_pdf,
        parse_salary_tax_sheet_pdf,
    )

    owners = ["Abhishek", "Tanu"]
    assert _detect_owner_from_text("Detail of Receiver\nName : Tanu Shukla\n", owners) == "Tanu"
    assert _detect_owner_from_text("Employee Name: Abhishek Tripathi", owners) == "Abhishek"
    assert _detect_owner_from_text("No known name here", owners) == ""

    # Q4 invoice dated 01-Apr-2027 for Jan-Mar 2027 MUST route to FY 2026-27
    assert _infer_service_fy_from_period("Jan-Mar 2027", "2027-04-01") == "2026-27"
    assert _infer_service_fy_from_period("Q3 2026-27", "2027-01-02") == "2026-27"
    assert _infer_service_fy_from_period("Dec 2026", "2027-01-05") == "2026-27"

    q4_text = (
        "INVOICE\n"
        "Invoice Serial Number: Meru/2026-27/025\n"
        "Invoice Date: 01-Apr-27\n"
        "Name : Tanu Shukla\n"
        "1 Performance Fee Jan-Mar 2027 200,000.00 200,000.00\n"
        "Total Before GST ₹ 200,000.00\n"
        "IGST 18% ₹ 36,000.00\n"
        "Total After GST ₹ 236,000.00\n"
    )

    class FakePage:
        def __init__(self, txt): self._txt = txt
        def extract_text(self): return self._txt

    class FakePDF:
        def __init__(self, txt): self.pages = [FakePage(txt)]
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(pdfplumber, "open", lambda *a, **kw: FakePDF(q4_text))
    mp = parse_meru_invoice_pdf(b"%PDF-fake", known_owners=owners)
    assert mp["detected_owner"] == "Tanu"
    assert mp["period"] == "Jan-Mar 2027"
    assert mp["service_fy"] == "2026-27"
    assert mp["fee_amount"] == 236_000.0
    assert "Shukla" not in str(mp)

    sal_text = (
        "Income Tax Computation Sheet 30-Nov-2026\n"
        "Name Abhishek Tripathi\n"
        "GROSS INCOME 18838910\n"
        "STANDARD DEDUCTION 75000\n"
        "SEC80CCD_2 99558\n"
        "TOTAL TAX 6194450\n"
    )
    monkeypatch.setattr(pdfplumber, "open", lambda *a, **kw: FakePDF(sal_text))
    sp = parse_salary_tax_sheet_pdf(b"%PDF-fake", known_owners=owners)
    assert sp["detected_owner"] == "Abhishek"
    assert "Tripathi" not in str(sp)

    # coverage_pct on compute_meru_deduction
    prof = default_tax_profile("Abhishek", "2026-27")
    prof["fno_pnl"] = 1_000_000.0
    prof["meru_invoices"] = [{"date": "2026-10-01", "period": "Jan-Sep 2026", "profit_covered": 0.0, "fee_amount": 150_000.0, "notes": ""}]
    m = compute_meru_deduction(prof)
    assert m["coverage_pct"] == 50.0


def test_meru_billed_through_settlement_and_baseline_delta() -> None:
    """Verify period-settled Meru invoices drop tentative fee to ₹0 and future Q4 uses baseline delta only."""
    from core.tax import infer_billed_through_date, infer_report_as_of_date, sync_meru_settlement_baseline

    assert infer_billed_through_date("Oct-Dec 2026") == "2026-12-31"
    assert infer_billed_through_date("Jan-Sep 2026") == "2026-09-30"
    assert infer_billed_through_date("Jan-Mar 2027") == "2027-03-31"
    assert infer_billed_through_date("Q3 2026-27") == "2026-12-31"
    assert infer_billed_through_date("Q3", invoice_date="2027-01-01") == "2026-12-31"
    assert infer_billed_through_date("Dec 2026") == "2026-12-31"
    assert infer_billed_through_date("2026-12") == "2026-12-31"
    assert infer_billed_through_date("Unparsed") == ""
    assert infer_report_as_of_date("TaxReport_58403453_2026-04-01_to_2027-01-01.xlsx") == "2027-01-01"

    # 1. Invoice covers Oct-Dec 2026 (26.97% actual) & Excel is 2027-01-01 (+1d rollover) -> ₹0 tentative!
    p = default_tax_profile("Tanu", "2026-27")
    p["fno_pnl"] = 4_315_546.65
    p["commodity_pnl"] = 1_447_275.60
    p["fno_comm_charges"] = 765_112.80
    p["fno_report_as_of"] = "2027-01-01"
    p["meru_invoices"] = [
        {"date": "2026-10-01", "period": "Jan-Sep 2026", "profit_covered": 0.0, "fee_amount": 214_655.0, "notes": "013"},
        {"date": "2027-01-01", "period": "Oct-Dec 2026", "profit_covered": 0.0, "fee_amount": 1_132_991.0, "notes": "095"},
    ]
    sync_meru_settlement_baseline(p)
    m_settled = compute_meru_deduction(p)
    assert m_settled["is_settled"] is True
    assert m_settled["settled_through"] == "2026-12-31"
    assert m_settled["tentative_meru_fee"] == 0.0
    assert m_settled["uninvoiced_profit"] == 0.0
    assert m_settled["total_meru_fee"] == 1_347_646.0
    assert m_settled["actual_effective_pct"] == 26.97
    assert m_settled["taxable_fno_comm"] == round(4_997_709.45 - 1_347_646.0, 2)

    # 2. Feb 15, 2027 Excel adds ₹8L new Q4 profit -> tentative 30% applies ONLY to ₹8L (old ~3% gap never returns!)
    p["fno_pnl"] += 800_000.0
    p["fno_report_as_of"] = "2027-02-15"
    sync_meru_settlement_baseline(p)  # Must NOT overwrite Dec 31 baseline!
    m_q4 = compute_meru_deduction(p)
    assert m_q4["is_settled"] is False
    assert m_q4["settlement_mode"] == "baseline_delta"
    assert m_q4["uninvoiced_profit"] == 800_000.0
    assert m_q4["tentative_meru_fee"] == 240_000.0

    # 3. Q4 drawdown below Dec 31 baseline -> ₹0 tentative, actual invoices stay deducted
    p["fno_pnl"] -= 1_100_000.0
    m_dd = compute_meru_deduction(p)
    assert m_dd["tentative_meru_fee"] == 0.0
    assert m_dd["total_meru_fee"] == 1_347_646.0


def test_sec_234c_business_only_split_and_rule_119a() -> None:
    """Verify Sec 234C(1) ex-CG/div business-only split, Rule 119A floor-to-₹100 rounding, and 90% 234B line."""
    # Pure salary (100% TDS) + late-year LTCG -> ZERO business-only Sec 234C interest!
    p_cg = default_tax_profile("Tanu", "2026-27")
    p_cg["gross_salary"] = 1_500_000.0
    p_cg["ltcg_equity"] = 2_000_000.0
    r_cg = compute_tax_summary(p_cg)
    assert r_cg["business_adv_base"] == 0.0
    assert r_cg["sec_234c_business_est"] == 0.0
    assert r_cg["sec_234c_est"] > 0.0

    # F&O + LTCG -> business-only 234C strictly less than upper bound, and 90% 234B line exact
    p_mix = default_tax_profile("Tanu", "2026-27")
    p_mix["fno_pnl"] = 4_000_000.0
    p_mix["ltcg_equity"] = 2_000_000.0
    p_mix["meru_enabled"] = False
    p_mix["advance_tax_challans"] = [
        {"date": "2026-12-15", "ref": "C1", "type": "Advance Tax(100)", "amount": 500_000.0, "notes": ""}
    ]
    r_mix = compute_tax_summary(p_mix)
    assert 0.0 < r_mix["sec_234c_business_est"] < r_mix["sec_234c_est"]
    assert r_mix["sec_234b_threshold_90"] == round(r_mix["advance_tax_base"] * 0.90, 0)
    assert r_mix["sec_234b_gap_to_90"] == max(0.0, r_mix["sec_234b_threshold_90"] - 500_000.0)

