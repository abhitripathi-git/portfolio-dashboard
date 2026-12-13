"""Parsers for 5paisa Tax P&L reports and HDFC / Bank statements (Dividend & Interest scanner)."""

from __future__ import annotations

import io
import re
from typing import Any

import pandas as pd


def _to_float(val: Any) -> float:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return 0.0
    s = str(val).strip().replace(",", "").replace("₹", "").replace("Rs.", "").strip()
    if not s or s in ("-", "--", "nan", "None"):
        return 0.0
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return float(s)
    except ValueError:
        return 0.0


def _read_all_sheets(file_bytes: bytes, filename: str) -> dict[str, pd.DataFrame]:
    lower = filename.lower()
    buf = io.BytesIO(file_bytes)
    if lower.endswith(".csv"):
        return {"Sheet1": pd.read_csv(buf, header=None, dtype=str)}
    xls = pd.ExcelFile(buf)
    return {
        str(name): pd.read_excel(xls, sheet_name=name, header=None, dtype=str)
        for name in xls.sheet_names
    }


def parse_fivepaisa_tax_pnl(file_bytes: bytes, filename: str) -> dict[str, Any]:
    """Extract STCG, LTCG, F&O, Commodity, Intraday, and F&O/Comm charges from 5paisa Tax P&L."""
    sheets = _read_all_sheets(file_bytes, filename)

    stcg_eq = 0.0
    ltcg_eq = 0.0
    fno_pnl = 0.0
    commodity_pnl = 0.0
    intraday_pnl = 0.0
    fno_comm_charges = 0.0
    dividend_found = 0.0
    notes: list[str] = []

    def _scan_summary_sheet(df: pd.DataFrame, sname: str) -> bool:
        nonlocal stcg_eq, ltcg_eq, fno_pnl, commodity_pnl, intraday_pnl, fno_comm_charges, dividend_found
        matched = False
        for _, row in df.iterrows():
            cells = [str(c).strip() for c in row.tolist() if pd.notna(c) and str(c).strip()]
            if len(cells) < 2:
                continue
            label = " ".join(cells[:-1]).lower()
            # Try numeric cells from right to left
            nums = [_to_float(c) for c in cells[1:]]
            val = next((n for n in reversed(nums) if abs(n) > 0), 0.0)
            if val == 0.0:
                continue
            if "short term" in label and ("gain" in label or "profit" in label or "stcg" in label):
                stcg_eq += val
                matched = True
            elif "long term" in label and ("gain" in label or "profit" in label or "ltcg" in label):
                ltcg_eq += val
                matched = True
            elif any(k in label for k in ("intraday", "speculative")):
                intraday_pnl += val
                matched = True
            elif any(k in label for k in ("commodity", "mcx", "ncdex")):
                if any(c_kw in label for c_kw in ("stt", "ctt", "brokerage", "charge", "tax", "expense")):
                    fno_comm_charges += abs(val)
                else:
                    commodity_pnl += val
                matched = True
            elif any(k in label for k in ("f&o", "fno", "derivative", "futures", "options", "non-speculative", "non speculative")):
                if any(c_kw in label for c_kw in ("stt", "brokerage", "charge", "tax", "expense", "gst", "sebi", "stamp")):
                    fno_comm_charges += abs(val)
                else:
                    fno_pnl += val
                matched = True
            elif "dividend" in label:
                dividend_found += abs(val)
                matched = True
        if matched:
            notes.append(f"Parsed summary rows from '{sname}'")
        return matched

    for sname, df in sheets.items():
        sl = sname.lower()
        # Look for summary sheet first, or tabular trade-level sheets
        if "summary" in sl or "p&l" in sl or "tax" in sl or len(sheets) == 1:
            if _scan_summary_sheet(df, sname):
                continue

        # Fallback: locate header row in tabular sheet
        hdr_idx = None
        for idx, row in df.head(25).iterrows():
            joined = " ".join(str(c).lower() for c in row.tolist() if pd.notna(c))
            if any(k in joined for k in ("scrip", "symbol", "short term", "long term", "profit", "p&l", "net p&l")):
                hdr_idx = idx
                break
        if hdr_idx is None:
            continue

        headers = [str(c).strip().lower() if pd.notna(c) else "" for c in df.iloc[hdr_idx].tolist()]
        data = df.iloc[hdr_idx + 1 :].copy()
        data.columns = headers

        st_cols = [c for c in headers if "short term" in c or c == "stcg"]
        lt_cols = [c for c in headers if "long term" in c or c == "ltcg"]
        pnl_cols = [c for c in headers if any(k in c for k in ("net p&l", "realised p&l", "realized p&l", "profit/loss", "profit / loss", "gross p&l", "p&l", "pnl"))]
        chg_cols = [c for c in headers if any(k in c for k in ("stt", "ctt", "brokerage", "total charges", "other charges", "expenses"))]

        if st_cols or lt_cols:
            if st_cols:
                stcg_eq += sum(data[c].map(_to_float).sum() for c in st_cols)
            if lt_cols:
                ltcg_eq += sum(data[c].map(_to_float).sum() for c in lt_cols)
            notes.append(f"Parsed CG columns from '{sname}'")
        elif pnl_cols:
            tot_pnl = data[pnl_cols[0]].map(_to_float).sum()
            tot_chg = sum(data[c].map(_to_float).sum() for c in chg_cols)
            if any(k in sl for k in ("comm", "mcx")):
                commodity_pnl += tot_pnl
                fno_comm_charges += abs(tot_chg)
            elif any(k in sl for k in ("intra", "spec")):
                intraday_pnl += tot_pnl
            elif any(k in sl for k in ("f&o", "fno", "deriv", "fut", "opt")):
                fno_pnl += tot_pnl
                fno_comm_charges += abs(tot_chg)
            else:
                stcg_eq += tot_pnl
            notes.append(f"Parsed tabular P&L from '{sname}'")

    return {
        "stcg_equity": round(stcg_eq, 2),
        "ltcg_equity": round(ltcg_eq, 2),
        "fno_pnl": round(fno_pnl, 2),
        "commodity_pnl": round(commodity_pnl, 2),
        "intraday_pnl": round(intraday_pnl, 2),
        "fno_comm_charges": round(fno_comm_charges, 2),
        "dividend_found": round(dividend_found, 2),
        "notes": notes or ["No standard P&L headers auto-matched; verify or enter numbers manually."],
    }


_DIVIDEND_RE = re.compile(
    r"\b(div|divd|dividend|ach[\s\-/]*cr.*div|neft.*div|ecs.*div|idcw)\b",
    re.IGNORECASE,
)
_INTEREST_RE = re.compile(
    r"\b(int\.?pd|interest\s*paid|credit\s*interest|cr\s*int|sb\s*int|fd\s*int|td\s*int|int\s*on\s*fd|rd\s*int|int\.?\s*cr|quarterly\s*int)\b",
    re.IGNORECASE,
)
_INTEREST_EXCLUDE_RE = re.compile(r"\b(int\.?\s*chrg|debit\s*int|od\s*int|loan\s*int|emi)\b", re.IGNORECASE)


def parse_bank_statement_income(file_bytes: bytes, filename: str) -> dict[str, Any]:
    """Scan an HDFC / bank statement row by row to extract Dividend and Bank/FD Interest credits."""
    sheets = _read_all_sheets(file_bytes, filename)
    div_total = 0.0
    int_total = 0.0
    matched_rows: list[dict[str, Any]] = []
    scanned_rows = 0

    for _, df in sheets.items():
        # Locate header row containing narration/description and deposit/credit
        hdr_idx = None
        for idx, row in df.head(40).iterrows():
            joined = " ".join(str(c).lower() for c in row.tolist() if pd.notna(c))
            if any(k in joined for k in ("narration", "particulars", "description", "remarks")) and any(
                k in joined for k in ("deposit", "credit", "cr", "amount")
            ):
                hdr_idx = idx
                break
        if hdr_idx is None:
            continue

        headers = [str(c).strip().lower() if pd.notna(c) else f"col_{i}" for i, c in enumerate(df.iloc[hdr_idx].tolist())]
        data = df.iloc[hdr_idx + 1 :].copy()
        data.columns = headers

        narr_col = next((c for c in headers if any(k in c for k in ("narration", "particulars", "description", "remarks"))), None)
        date_col = next((c for c in headers if "date" in c), None)
        cr_col = next((c for c in headers if any(k in c for k in ("deposit", "credit amt", "credit", "cr amt"))), None)
        dr_col = next((c for c in headers if any(k in c for k in ("withdrawal", "debit amt", "debit", "dr amt"))), None)
        amt_col = next((c for c in headers if "amount" in c), None)
        type_col = next((c for c in headers if c in ("type", "dr/cr", "cr/dr")), None)

        if not narr_col:
            continue

        for _, r in data.iterrows():
            narr = str(r.get(narr_col) or "").strip()
            if not narr or narr.lower() in ("nan", "none"):
                continue
            scanned_rows += 1

            # Determine credit amount
            credit = 0.0
            if cr_col:
                credit = _to_float(r.get(cr_col))
            elif amt_col:
                raw_a = _to_float(r.get(amt_col))
                tval = str(r.get(type_col) or "").strip().upper() if type_col else ""
                if tval in ("CR", "CREDIT", "C") or (not tval and raw_a > 0):
                    credit = abs(raw_a)
            if credit <= 0.0:
                continue
            if dr_col and _to_float(r.get(dr_col)) > 0 and credit == 0.0:
                continue

            dt_str = str(r.get(date_col) or "").strip() if date_col else ""
            if _DIVIDEND_RE.search(narr):
                div_total += credit
                matched_rows.append({"date": dt_str, "category": "Dividend", "narration": narr, "amount": round(credit, 2)})
            elif _INTEREST_RE.search(narr) and not _INTEREST_EXCLUDE_RE.search(narr):
                int_total += credit
                matched_rows.append({"date": dt_str, "category": "Bank / FD Interest", "narration": narr, "amount": round(credit, 2)})

    return {
        "scanned_rows": scanned_rows,
        "dividend_total": round(div_total, 2),
        "interest_total": round(int_total, 2),
        "matched_rows": matched_rows,
    }


def parse_ais_pdf(file_bytes: bytes, password: str = "", fy: str = "2026-27") -> dict[str, Any]:
    """Parse Income Tax AIS PDF (Form 168) for active Dividends, Interest, LRS TCS, and Advance Tax."""
    import pdfplumber

    div_total = 0.0
    div_tds = 0.0
    int_total = 0.0
    epf_int_total = 0.0
    int_tds = 0.0
    lrs_tcs = 0.0
    adv_tax = 0.0
    section = ""
    b1_kind = ""  # "dividend" | "interest" | "lrs_tcs" | ""
    b1_is_epf = False

    _row_re = re.compile(r"^\d+\s+Q[1-4]\([^)]+\)\s+\d{2}/\d{2}/\d{4}\s+(.+?)\s+(Active|Inactive)$", re.I)
    _adv_re = re.compile(r"^\d+\s+(\d{4}-\d{2})\s+.*?Advance Tax\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+", re.I)

    with pdfplumber.open(io.BytesIO(file_bytes), password=password or None) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                low = line.lower()

                if low.startswith("part b1"):
                    section = "b1"
                    b1_kind = ""
                    continue
                if low.startswith("part b2") or low.startswith("part b4") or low.startswith("part b7"):
                    section = "other"
                    b1_kind = ""
                    continue
                if low.startswith("part b3"):
                    section = "b3"
                    b1_kind = ""
                    continue

                if section == "b1":
                    if "dividend received" in low or "units of mutual funds" in low:
                        b1_kind = "dividend"
                        b1_is_epf = False
                        continue
                    if "interest from deposit" in low or "interest other than" in low:
                        b1_kind = "interest"
                        b1_is_epf = ("provident fund" in low or "epfo" in low or "epf " in low)
                        continue
                    if "remittance under lrs" in low or "tcs-394" in low or "tcs-206c" in low:
                        b1_kind = "lrs_tcs"
                        b1_is_epf = False
                        continue
                    if "salary received" in low or "tds-392" in low or "tds-192" in low:
                        b1_kind = ""
                        b1_is_epf = False
                        continue

                    m = _row_re.match(line)
                    if m and b1_kind and m.group(2).lower() == "active":
                        nums = [_to_float(x) for x in m.group(1).split()]
                        if len(nums) >= 3:
                            amt, tax_ded, _ = nums[-3], nums[-2], nums[-1]
                            if b1_kind == "dividend":
                                div_total += amt
                                div_tds += tax_ded
                            elif b1_kind == "interest":
                                if b1_is_epf:
                                    epf_int_total += amt
                                else:
                                    int_total += amt
                                int_tds += tax_ded
                            elif b1_kind == "lrs_tcs":
                                lrs_tcs += tax_ded

                elif section == "b3":
                    m_adv = _adv_re.match(line)
                    if m_adv and m_adv.group(1) == fy.strip():
                        adv_tax += _to_float(m_adv.group(6))

    return {
        "dividend_income": round(div_total, 2),
        "tds_dividend": round(div_tds, 2),
        "bank_interest": round(int_total, 2),
        "epf_interest": round(epf_int_total, 2),
        "tds_interest": round(int_tds, 2),
        "tds_lrs_tcs": round(lrs_tcs, 2),
        "advance_tax_paid": round(adv_tax, 2),
    }
