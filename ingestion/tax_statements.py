"""Parsers for 5paisa Tax P&L reports and HDFC / Bank statements (Dividend & Interest scanner)."""

from __future__ import annotations

import io
import re
from typing import Any

import pandas as pd


def _to_float(val: Any) -> float:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return 0.0
    s = str(val).strip()
    if not s or s.lower() in ("-", "--", "nan", "none"):
        return 0.0
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    if re.search(r"\bdr\b\.?$", s, re.I):
        neg = True
        s = re.sub(r"\bdr\b\.?$", "", s, flags=re.I).strip()
    elif re.search(r"\bcr\b\.?$", s, re.I):
        s = re.sub(r"\bcr\b\.?$", "", s, flags=re.I).strip()
    s = s.replace(",", "").replace("₹", "").replace("Rs.", "").replace("INR", "").strip()
    s = re.sub(r"^-\s+", "-", s)
    if s.startswith("-"):
        neg = True
        s = s[1:].strip()
    if not s or s in ("-", "--"):
        return 0.0
    try:
        out = float(s)
        return -out if neg else out
    except ValueError:
        return 0.0


def _detect_owner_from_text(text: str, known_owners: list[str] | None = None) -> str:
    """Match a known family owner's name in-memory from document text without returning PII."""
    if not text or not known_owners:
        return ""
    clean_owners = sorted({str(o).strip() for o in known_owners if str(o).strip()}, key=len, reverse=True)
    if not clean_owners:
        return ""
    # Prefer header/name lines first to avoid false matches in body notes/addresses
    header_lines = "\n".join(
        line for line in text.splitlines()[:45]
        if any(k in line.lower() for k in ("name", "assessee", "employee", "receiver", "billed to", "client", "beneficiary"))
    )
    search_scopes = [header_lines, "\n".join(text.splitlines()[:45]), text[:4000]]
    for scope in search_scopes:
        if not scope:
            continue
        hits = [
            o for o in clean_owners
            if re.search(rf"\b{re.escape(o)}\b", scope, flags=re.IGNORECASE)
        ]
        if len(hits) == 1:
            return hits[0]
    return ""


def _infer_report_as_of(filename: str) -> str:
    from core.tax import infer_report_as_of_date
    return infer_report_as_of_date(filename)


def _infer_service_fy_from_period(period: str, fallback_date_iso: str = "") -> str:
    """Infer Indian Financial Year ('YYYY-YY') from a service period first, then fallback date."""
    p = str(period or "").strip()
    if p:
        # Match explicit FY/quarter format like "Q3 2026-27" or "FY 2026-27"
        m_fy = re.search(r"\b(20\d{2})\s*[-/]\s*(\d{2,4})\b", p)
        if m_fy:
            y1 = int(m_fy.group(1))
            y2_raw = m_fy.group(2)
            y2 = int(y2_raw) if len(y2_raw) == 2 else int(y2_raw[-2:])
            if y2 == (y1 + 1) % 100:
                return f"{y1}-{y2:02d}"
        # Match ending month + year like "Jan-Mar 2027" -> 2026-27, "Jan-Sep 2026" -> 2026-27, "Dec 2026" -> 2026-27
        m_end = re.findall(r"([A-Za-z]{3,9})\s+(20\d{2})", p)
        if m_end:
            mon_str, yr_str = m_end[-1]
            pdt = pd.to_datetime(f"01 {mon_str} {yr_str}", errors="coerce")
            if pd.notna(pdt):
                start_yr = pdt.year if pdt.month >= 4 else pdt.year - 1
                return f"{start_yr}-{str(start_yr + 1)[-2:]}"
    if fallback_date_iso:
        pdt = pd.to_datetime(fallback_date_iso, errors="coerce")
        if pd.notna(pdt):
            start_yr = pdt.year if pdt.month >= 4 else pdt.year - 1
            return f"{start_yr}-{str(start_yr + 1)[-2:]}"
    return ""


def _dedupe_headers(headers: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out: list[str] = []
    for h in headers:
        if h not in seen:
            seen[h] = 1
            out.append(h)
        else:
            seen[h] += 1
            out.append(f"{h}__{seen[h]}")
    return out


def _read_all_sheets(file_bytes: bytes, filename: str) -> dict[str, pd.DataFrame]:
    lower = filename.lower()
    if lower.endswith(".csv"):
        text = ""
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                text = file_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = file_bytes.decode("utf-8", errors="replace")
        return {"Sheet1": pd.read_csv(io.StringIO(text), header=None, dtype=str)}
    with pd.ExcelFile(io.BytesIO(file_bytes)) as xls:
        return {
            str(name): pd.read_excel(xls, sheet_name=name, header=None, dtype=str)
            for name in xls.sheet_names
        }


def _try_parse_fivepaisa_tax_report_xlsx(
    file_bytes: bytes,
    filename: str,
    known_owners: list[str] | None = None,
) -> dict[str, Any] | None:
    """Delegate multi-sheet 5paisa Tax Report .xlsx workbooks to fivepaisa_suite's exact parser."""
    if not filename.lower().endswith(".xlsx"):
        return None
    import openpyxl
    from ingestion.fivepaisa_suite import _parse_tax_report_summary

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
    detected_owner = ""
    try:
        snames = {str(s).strip().lower() for s in wb.sheetnames}
        # Match 5paisa TaxReport signature strictly so non-5paisa Excel files fall back cleanly
        if not {"equity", "derivatives", "commodity", "holdings", "charges"}.issubset(snames):
            return None
        if known_owners and wb.sheetnames:
            head_chunks: list[str] = []
            for sname in wb.sheetnames[:2]:
                ws = wb[sname]
                for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if r_idx >= 12:
                        break
                    head_chunks.append(" ".join(str(v) for v in row if v is not None))
            detected_owner = _detect_owner_from_text("\n".join(head_chunks), known_owners)
        parsed = _parse_tax_report_summary(wb)
    finally:
        wb.close()

    patch = parsed.get("summary", {}).get("tax_profile_patch", {})
    cc = parsed.get("client_code") or ""
    fy = parsed.get("fy") or ""
    notes = [
        f"Parsed 5paisa multi-sheet Tax Report"
        + (f" (Client {cc}" if cc else " (")
        + (f", FY {fy})" if fy else ")"),
        "Includes Equity STCG/LTCG, MF STCG/LTCG, F&O, Commodity, Intraday & Derivatives/Commodity charges (Charges sheet not double-counted)",
    ]
    mf_info = parsed.get("summary", {}).get("sheets", {}).get("MutualFund", {})
    if mf_info.get("reconciliation_ok") is False:
        notes.append(f"⚠ MF STCG+LTCG vs Realized Gain diff: ₹{mf_info.get('reconciliation_diff', 0):,.2f}")
    return {
        "stcg_equity": round(float(patch.get("stcg_equity") or 0.0), 2),
        "ltcg_equity": round(float(patch.get("ltcg_equity") or 0.0), 2),
        "mf_stcg": round(float(patch.get("mf_stcg") or 0.0), 2),
        "mf_ltcg": round(float(patch.get("mf_ltcg") or 0.0), 2),
        "fno_pnl": round(float(patch.get("fno_pnl") or 0.0), 2),
        "commodity_pnl": round(float(patch.get("commodity_pnl") or 0.0), 2),
        "intraday_pnl": round(float(patch.get("intraday_pnl") or 0.0), 2),
        "fno_comm_charges": round(float(patch.get("fno_comm_charges") or 0.0), 2),
        "dividend_found": 0.0,
        "detected_fy": fy,
        "detected_owner": detected_owner,
        "client_code": cc,
        "report_as_of": _infer_report_as_of(filename),
        "notes": notes,
    }


def parse_fivepaisa_tax_pnl(
    file_bytes: bytes,
    filename: str,
    known_owners: list[str] | None = None,
) -> dict[str, Any]:
    """Extract STCG, LTCG, MF STCG/LTCG, F&O, Commodity, Intraday, and F&O/Comm charges from 5paisa Tax P&L."""
    suite_res = _try_parse_fivepaisa_tax_report_xlsx(file_bytes, filename, known_owners=known_owners)
    if suite_res is not None:
        return suite_res

    sheets = _read_all_sheets(file_bytes, filename)

    stcg_eq = 0.0
    ltcg_eq = 0.0
    mf_stcg_val = 0.0
    fno_pnl = 0.0
    commodity_pnl = 0.0
    intraday_pnl = 0.0
    fno_comm_charges = 0.0
    dividend_found = 0.0
    detected_fy = ""
    detected_owner = ""
    notes: list[str] = []
    _fy_re = re.compile(r"\b(20\d{2})\s*[-/]\s*(\d{2,4})\b")

    for df in sheets.values():
        head_txt = " ".join(str(c) for c in df.head(15).to_numpy().ravel() if pd.notna(c))
        if not detected_owner and known_owners:
            detected_owner = _detect_owner_from_text(head_txt, known_owners)
        if not detected_fy:
            m_fy = _fy_re.search(head_txt)
            if m_fy:
                y1 = int(m_fy.group(1))
                y2_raw = m_fy.group(2)
                y2 = int(y2_raw) if len(y2_raw) == 2 else int(y2_raw[-2:])
                if y2 == (y1 + 1) % 100:
                    detected_fy = f"{y1}-{y2:02d}"
        if detected_fy and (detected_owner or not known_owners):
            break

    def _scan_summary_sheet(df: pd.DataFrame, sname: str) -> bool:
        nonlocal stcg_eq, ltcg_eq, fno_pnl, commodity_pnl, intraday_pnl, fno_comm_charges, dividend_found
        matched = False
        for _, row in df.iterrows():
            cells = [str(c).strip() for c in row.tolist() if pd.notna(c) and str(c).strip()]
            if len(cells) < 2:
                continue
            label = " ".join(cells[:-1]).lower()
            if "total" in label:
                continue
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
            elif ("intraday" in label or ("speculative" in label and "non-speculative" not in label and "non speculative" not in label)):
                intraday_pnl += val
                matched = True
            elif any(k in label for k in ("commodity", "mcx", "ncdex")):
                if any(c_kw in label for c_kw in ("stt", "ctt", "brokerage", "charge", "gst", "service tax", "stamp", "sebi", "expense")):
                    fno_comm_charges += abs(val)
                else:
                    commodity_pnl += val
                matched = True
            elif any(k in label for k in ("f&o", "fno", "derivative", "futures", "options", "non-speculative", "non speculative")):
                if any(c_kw in label for c_kw in ("stt", "brokerage", "charge", "gst", "service tax", "stamp", "sebi", "expense")):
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

    mf_ltcg_val = 0.0
    for sname, df in sheets.items():
        sl = sname.lower()
        # Look for summary sheet first (avoid false positives on single-sheet trade CSVs with a clear header)
        if "summary" in sl or "p&l" in sl or "tax" in sl or len(sheets) == 1:
            has_tabular_hdr = any(
                all(k in " ".join(str(c).lower() for c in row.tolist() if pd.notna(c)) for k in ("scrip", "quantity"))
                for _, row in df.head(20).iterrows()
            )
            if not has_tabular_hdr and _scan_summary_sheet(df, sname):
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

        raw_headers = [str(c).strip().lower() if pd.notna(c) else f"col_{i}" for i, c in enumerate(df.iloc[hdr_idx].tolist())]
        headers = _dedupe_headers(raw_headers)
        data = df.iloc[hdr_idx + 1 :].copy()
        data.columns = headers

        st_cols = [c for c in headers if "short term" in c or c == "stcg" or c.startswith("stcg__")]
        lt_cols = [c for c in headers if "long term" in c or c == "ltcg" or c.startswith("ltcg__")]
        # Prefer gross P&L before net P&L so charges aren't double-subtracted
        gross_pnl_cols = [c for c in headers if any(k in c for k in ("gross p&l", "gross pnl", "realised p&l", "realized p&l", "profit/loss", "profit / loss", "p&l", "pnl")) and "net" not in c]
        pnl_cols = gross_pnl_cols or [c for c in headers if "net p&l" in c or "net pnl" in c]
        used_net_pnl = not bool(gross_pnl_cols)
        has_total_chg = any("total charges" in c for c in headers)
        chg_cols = [c for c in headers if ("total charges" in c if has_total_chg else any(k in c for k in ("stt", "ctt", "brokerage", "other charges", "expenses")))]

        if st_cols or lt_cols:
            is_mf_sheet = any(k in sl for k in ("mutual", "mf"))
            if st_cols:
                st_sum = sum(data[c].map(_to_float).sum() for c in st_cols)
                if is_mf_sheet:
                    mf_stcg_val += st_sum
                else:
                    stcg_eq += st_sum
            if lt_cols:
                lt_sum = sum(data[c].map(_to_float).sum() for c in lt_cols)
                if is_mf_sheet:
                    mf_ltcg_val += lt_sum
                else:
                    ltcg_eq += lt_sum
            notes.append(f"Parsed CG columns from '{sname}'")
        elif pnl_cols:
            tot_pnl = data[pnl_cols[0]].map(_to_float).sum()
            tot_chg = 0.0 if used_net_pnl else sum(data[c].map(_to_float).sum() for c in chg_cols)
            if any(k in sl for k in ("comm", "mcx")):
                commodity_pnl += tot_pnl
                fno_comm_charges += abs(tot_chg)
            elif any(k in sl for k in ("intra", "spec")):
                intraday_pnl += tot_pnl
            elif any(k in sl for k in ("f&o", "fno", "deriv", "fut", "opt")):
                fno_pnl += tot_pnl
                fno_comm_charges += abs(tot_chg)
            elif any(k in sl for k in ("mutual", "mf")):
                mf_stcg_val += tot_pnl
            else:
                stcg_eq += tot_pnl
            notes.append(f"Parsed tabular P&L from '{sname}'")

    return {
        "stcg_equity": round(stcg_eq, 2),
        "ltcg_equity": round(ltcg_eq, 2),
        "mf_stcg": round(mf_stcg_val, 2),
        "mf_ltcg": round(mf_ltcg_val, 2),
        "fno_pnl": round(fno_pnl, 2),
        "commodity_pnl": round(commodity_pnl, 2),
        "intraday_pnl": round(intraday_pnl, 2),
        "fno_comm_charges": round(fno_comm_charges, 2),
        "dividend_found": round(dividend_found, 2),
        "detected_fy": detected_fy,
        "detected_owner": detected_owner,
        "client_code": "",
        "report_as_of": _infer_report_as_of(filename),
        "notes": notes or ["No standard P&L headers auto-matched; verify or enter numbers manually."],
    }


_DIVIDEND_RE = re.compile(
    r"\b(div|divd|dividend|ach[\s\-/]*cr.*div|neft.*div|ecs.*div|idcw)\b",
    re.IGNORECASE,
)
_INTEREST_RE = re.compile(
    r"\b(int\.?pd|interest\s*paid|credit\s*interest|cr\s*int|sb\s*int|fd\s*int|fd\s*interest|savings.*interest|td\s*int|int\s*on\s*fd|rd\s*int|int\.?\s*cr|quarterly\s*int)\b",
    re.IGNORECASE,
)
_INTEREST_EXCLUDE_RE = re.compile(r"\b(int\.?\s*chrg|debit\s*int|od\s*int|loan\s*int|emi|reversal|refund|revers)\b", re.IGNORECASE)


def parse_bank_statement_income(file_bytes: bytes, filename: str, fy: str | None = None) -> dict[str, Any]:
    """Scan an HDFC / bank statement row by row to extract Dividend and Bank/FD Interest credits (optional FY filter)."""
    sheets = _read_all_sheets(file_bytes, filename)
    fy_start = fy_end = None
    if fy and "-" in fy:
        try:
            y0 = int(fy.split("-")[0])
            fy_start = pd.Timestamp(f"{y0}-04-01")
            fy_end = pd.Timestamp(f"{y0 + 1}-03-31 23:59:59")
        except ValueError:
            fy_start = fy_end = None
    div_total = 0.0
    int_total = 0.0
    matched_rows: list[dict[str, Any]] = []
    scanned_rows = 0

    for _, df in sheets.items():
        # Locate header row containing narration/description and deposit/credit
        hdr_idx = None
        for idx, row in df.head(40).iterrows():
            joined = " ".join(str(c).lower() for c in row.tolist() if pd.notna(c))
            if any(k in joined for k in ("narration", "particulars", "description", "remarks")) and (
                any(k in joined for k in ("deposit", "credit", "amount")) or bool(re.search(r"\bcr\b", joined))
            ):
                hdr_idx = idx
                break
        if hdr_idx is None:
            continue

        raw_headers = [str(c).strip().lower() if pd.notna(c) else f"col_{i}" for i, c in enumerate(df.iloc[hdr_idx].tolist())]
        headers = _dedupe_headers(raw_headers)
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

            dt_str = str(r.get(date_col) or "").strip() if date_col else ""
            if fy_start is not None and fy_end is not None and dt_str:
                dt_ts = pd.to_datetime(dt_str, dayfirst=True, errors="coerce")
                if pd.notna(dt_ts) and not (fy_start <= dt_ts <= fy_end):
                    continue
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
    """Parse Income Tax AIS PDF (Form 168) for active Dividends, Interest, EPF, LRS TCS, and Advance Tax."""
    import pdfplumber

    div_total = 0.0
    div_tds = 0.0
    int_total = 0.0
    epf_int_total = 0.0
    int_tds = 0.0
    lrs_tcs = 0.0
    adv_tax = 0.0
    sal_ytd = 0.0
    sal_tds_ytd = 0.0
    adv_challans: list[dict[str, Any]] = []
    section = ""
    b1_kind = ""  # "salary" | "dividend" | "interest" | "lrs_tcs" | ""
    b1_is_epf = False

    _row_re = re.compile(r"^\d+\s+Q[1-4]\([^)]+\)\s+\d{2}/\d{2}/\d{4}\s+(.+?)\s+(Active|Inactive)$", re.I)
    _adv_re = re.compile(
        r"^\d+\s+(\d{4}-\d{2})\s+.*?Advance Tax\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)(?:\s|$)",
        re.I,
    )
    _adv_dt_re = re.compile(r"(\d{2}/\d{2}/\d{4})")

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
                    b1_is_epf = False
                    continue
                if low.startswith("part b2") or low.startswith("part b4") or low.startswith("part b7"):
                    section = "other"
                    b1_kind = ""
                    b1_is_epf = False
                    continue
                if low.startswith("part b3"):
                    section = "b3"
                    b1_kind = ""
                    b1_is_epf = False
                    continue

                if section == "b1":
                    if "dividend received" in low or "units of mutual funds" in low or "tds-194k" in low or ("dividend" in low and ("tds-393" in low or "tds-194" in low)):
                        b1_kind = "dividend"
                        b1_is_epf = False
                        continue
                    if "interest from deposit" in low or "interest other than" in low or "tds-393" in low or "tds-194a" in low:
                        b1_kind = "interest"
                        b1_is_epf = ("provident fund" in low or "epfo" in low or "epf " in low)
                        continue
                    if "remittance under lrs" in low or "tcs-394" in low or "tcs-206c" in low:
                        b1_kind = "lrs_tcs"
                        b1_is_epf = False
                        continue
                    if "salary received" in low or "tds-392" in low or "tds-192" in low:
                        b1_kind = "salary"
                        b1_is_epf = False
                        continue

                    if b1_kind == "interest":
                        row_is_epf = b1_is_epf or ("provident fund" in low or "epfo" in low or "epf " in low)
                    else:
                        row_is_epf = False

                    m = _row_re.match(line)
                    if m and b1_kind and m.group(2).lower() == "active":
                        nums = [_to_float(x) for x in m.group(1).split()]
                        if len(nums) >= 3:
                            amt, tax_ded, _ = nums[-3], nums[-2], nums[-1]
                            if b1_kind == "salary":
                                sal_ytd += amt
                                sal_tds_ytd += tax_ded
                            elif b1_kind == "dividend":
                                div_total += amt
                                div_tds += tax_ded
                            elif b1_kind == "interest":
                                if row_is_epf:
                                    epf_int_total += amt
                                else:
                                    int_total += amt
                                int_tds += tax_ded
                            elif b1_kind == "lrs_tcs":
                                lrs_tcs += tax_ded

                elif section == "b3":
                    m_adv = _adv_re.match(line)
                    if m_adv and m_adv.group(1) == fy.strip():
                        amt = _to_float(m_adv.group(6))
                        adv_tax += amt
                        m_dt = _adv_dt_re.search(line)
                        dt_iso = ""
                        if m_dt:
                            d_p = m_dt.group(1).split("/")
                            dt_iso = f"{d_p[2]}-{d_p[1]}-{d_p[0]}"
                        adv_challans.append(
                            {
                                "date": dt_iso,
                                "ref": m_adv.group(2).strip() + "-" + m_adv.group(3).strip(),
                                "type": "Advance Tax(100)",
                                "amount": round(amt, 2),
                                "notes": "AIS Part B3",
                            }
                        )

    return {
        "doc_type": "AIS (Form 168)",
        "dividend_income": round(div_total, 2),
        "tds_dividend": round(div_tds, 2),
        "bank_interest": round(int_total, 2),
        "epf_interest": round(epf_int_total, 2),
        "tds_interest": round(int_tds, 2),
        "tds_lrs_tcs": round(lrs_tcs, 2),
        "advance_tax_paid": round(adv_tax, 2),
        "advance_tax_challans": adv_challans,
        "salary_ytd_info": round(sal_ytd, 2),
        "salary_tds_ytd_info": round(sal_tds_ytd, 2),
    }


def parse_26as_pdf(file_bytes: bytes, password: str = "", fy: str = "2026-27") -> dict[str, Any]:
    """Parse TRACES Form 26AS PDF for TDS (Part A), TCS (Part E/VI), and Tax Paid challans (Part C/III)."""
    import pdfplumber

    div_total = 0.0
    div_tds = 0.0
    int_total = 0.0
    epf_int_total = 0.0
    int_tds = 0.0
    lrs_tcs = 0.0
    adv_tax = 0.0
    sal_ytd = 0.0
    sal_tds_ytd = 0.0
    adv_challans: list[dict[str, Any]] = []

    section = ""
    cur_is_epf = False
    _sec_row_re = re.compile(r"^\d+\s+(19[2-9][A-Z]?|206C\w*|39[2-4](?:\([^)]+\))?)\s+\d{2}-[A-Za-z]{3}-\d{4}\s+(.+)$", re.I)
    _challan_re = re.compile(
        r"^\d+\s+(100|300|400)\s+\d{6,7}\s+(\d{2}-[A-Za-z]{3}-\d{4})\s+(\S+)\s+([\d,.]+)\s+([\d,.]+)(?:\s|$)",
        re.I,
    )

    with pdfplumber.open(io.BytesIO(file_bytes), password=password or None) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                low = line.lower()

                # Match exact Form 26AS roman numerals in descending order (prevents 'part-i' matching 'part-iii')
                if re.search(r"\bpart[\s\-]+(ii|iv|v|vii|viii|ix|x)\b", low):
                    section = ""
                    cur_is_epf = False
                    continue
                if re.search(r"\bpart[\s\-]+vi\b", low) or "details of tax collected at source" in low:
                    section = "tcs"
                    cur_is_epf = False
                    continue
                if re.search(r"\bpart[\s\-]+iii\b", low) or "details of tax paid" in low:
                    section = "tax_paid"
                    cur_is_epf = False
                    continue
                if re.search(r"\bpart[\s\-]+i\b", low) or "details of tax deducted at source" in low:
                    section = "tds"
                    cur_is_epf = False
                    continue

                if section == "tds":
                    if "name of deductor" in low or "total" in low:
                        cur_is_epf = False
                    elif re.match(r"^\d+\s+", line):
                        row_is_epf = ("provident fund" in low or "epfo" in low or "epf " in low)
                    else:
                        row_is_epf = cur_is_epf
                    if "provident fund" in low or "epfo" in low or "epf " in low:
                        cur_is_epf = True
                    m = _sec_row_re.match(line)
                    if m:
                        cur_sec_code = m.group(1).upper()
                        nums = [_to_float(x) for x in m.group(2).split() if re.match(r"^[\d,.]+$", x)]
                        if len(nums) >= 2:
                            amt, tax_ded = nums[0], nums[1]
                            if cur_sec_code.startswith(("192", "392")):
                                sal_ytd += amt
                                sal_tds_ytd += tax_ded
                            elif cur_sec_code in ("194", "194K") or (cur_sec_code.startswith("393") and ("dividend" in low or "mutual fund" in low or "idcw" in low)):
                                div_total += amt
                                div_tds += tax_ded
                            elif cur_sec_code.startswith(("194A", "393")):
                                if row_is_epf:
                                    epf_int_total += amt
                                else:
                                    int_total += amt
                                int_tds += tax_ded
                                cur_is_epf = False
                elif section == "tcs":
                    m = _sec_row_re.match(line)
                    if m:
                        code_u = m.group(1).upper()
                        # Count only LRS TCS (206C(1G) / 394) unless line mentions LRS
                        if "206C" in code_u and "1G" not in low and "lrs" not in low:
                            continue
                        nums = [_to_float(x) for x in m.group(2).split() if re.match(r"^[\d,.]+$", x)]
                        if len(nums) >= 2:
                            lrs_tcs += nums[1]
                elif section == "tax_paid":
                    mc = _challan_re.match(line)
                    if mc:
                        minor_head = mc.group(1)
                        dt_raw = mc.group(2)
                        ref = mc.group(3)
                        amt = _to_float(mc.group(5)) or _to_float(mc.group(4))
                        dt_parsed = pd.to_datetime(dt_raw, format="%d-%b-%Y", errors="coerce")
                        dt_iso = str(dt_parsed.date()) if pd.notna(dt_parsed) else dt_raw
                        if minor_head == "100" and amt > 0:
                            adv_tax += amt
                            adv_challans.append(
                                {
                                    "date": dt_iso,
                                    "ref": ref,
                                    "type": "Advance Tax(100)",
                                    "amount": round(amt, 2),
                                    "notes": "Form 26AS Part C",
                                }
                            )

    return {
        "doc_type": "Form 26AS",
        "dividend_income": round(div_total, 2),
        "tds_dividend": round(div_tds, 2),
        "bank_interest": round(int_total, 2),
        "epf_interest": round(epf_int_total, 2),
        "tds_interest": round(int_tds, 2),
        "tds_lrs_tcs": round(lrs_tcs, 2),
        "advance_tax_paid": round(adv_tax, 2),
        "advance_tax_challans": adv_challans,
        "salary_ytd_info": round(sal_ytd, 2),
        "salary_tds_ytd_info": round(sal_tds_ytd, 2),
    }


def parse_ais_or_26as_pdf(
    file_bytes: bytes,
    password: str = "",
    fy: str = "2026-27",
    known_owners: list[str] | None = None,
) -> dict[str, Any]:
    """Auto-detect AIS (Form 168) vs TRACES Form 26AS PDF and parse tax credits & income."""
    import pdfplumber

    first_text = ""
    with pdfplumber.open(io.BytesIO(file_bytes), password=password or None) as pdf:
        if pdf.pages:
            first_text = pdf.pages[0].extract_text() or ""
    low = first_text.lower()
    detected_owner = _detect_owner_from_text(first_text, known_owners)
    detected_fy = ""
    # Prefer explicit Financial Year / Tax Year label before Assessment Year
    m_ty = re.search(r"(?:financial|tax)\s*year\s*[:\-]?\s*(20\d{2})\s*[-/]\s*(\d{2,4})", low)
    if m_ty:
        y1 = int(m_ty.group(1))
        y2 = int(m_ty.group(2)[-2:])
        if y2 == (y1 + 1) % 100:
            detected_fy = f"{y1}-{y2:02d}"
    else:
        m_ay = re.search(r"assessment\s*year\s*[:\-]?\s*(20\d{2})\s*[-/]\s*(\d{2,4})", low)
        if m_ay:
            ay1 = int(m_ay.group(1))
            detected_fy = f"{ay1 - 1}-{str(ay1)[-2:]}"

    eff_fy = detected_fy or fy
    if "form 26as" in low or "annual tax statement" in low or "traces" in low:
        res = parse_26as_pdf(file_bytes, password=password, fy=eff_fy)
    else:
        res = parse_ais_pdf(file_bytes, password=password, fy=eff_fy)
    res["detected_owner"] = detected_owner
    res["detected_fy"] = detected_fy
    return res


def parse_salary_tax_sheet_pdf(
    file_bytes: bytes,
    password: str = "",
    known_owners: list[str] | None = None,
) -> dict[str, Any]:
    """Parse an employer Income Tax Computation Sheet PDF (e.g., Tesco Bengaluru monthly projection).

    Intentionally excludes PII (PAN, Employee No., Name) from the returned dictionary.
    """
    import pdfplumber

    full_text_parts: list[str] = []
    with pdfplumber.open(io.BytesIO(file_bytes), password=password or None) as pdf:
        for page in pdf.pages:
            txt = page.extract_text() or ""
            if txt:
                full_text_parts.append(txt)
    full_text = "\n".join(full_text_parts)
    if not full_text.strip():
        raise ValueError("No readable text found in PDF.")

    # Detect sheet date (e.g., "Income Tax Computation Sheet 30-Nov-2026")
    sheet_date_iso = ""
    detected_fy = ""
    dm = re.search(r"(\d{1,2}[\-\s][A-Za-z]{3,9}[\-\s]\d{4})", full_text)
    if dm:
        parsed_dt = pd.to_datetime(dm.group(1), errors="coerce")
        if pd.notna(parsed_dt):
            d = parsed_dt.date()
            sheet_date_iso = d.isoformat()
            start_yr = d.year if d.month >= 4 else d.year - 1
            detected_fy = f"{start_yr}-{str(start_yr + 1)[-2:]}"

    def _extract_last_amount(patterns: tuple[str, ...]) -> float | None:
        for line in full_text.splitlines():
            clean = line.strip()
            low = clean.lower()
            for pat in patterns:
                if re.search(pat, low):
                    nums = re.findall(r"-?\d[\d,]*(?:\.\d+)?", clean)
                    # Ignore colons like "0:0:0"
                    if "0:0:0" in clean and not nums:
                        return 0.0
                    # Strip pattern label digits (e.g., "80CCD_2", "US 80", "SEC. 16", "DEDUCTION 10", "PERQUISITE 1")
                    tail = re.sub(pat, "", low, count=1)
                    tail = tail.replace(":", " ")
                    t_nums = re.findall(r"-?\d[\d,]*(?:\.\d+)?", tail)
                    if t_nums:
                        return round(_to_float(t_nums[-1]), 2)
        return None

    regime_m = re.search(r"tax\s*regime\s*[:\-]?\s*(new|old)", full_text, flags=re.IGNORECASE)
    regime = regime_m.group(1).title() if regime_m else ""
    detected_owner = _detect_owner_from_text(full_text, known_owners)

    gross_salary = _extract_last_amount((r"\bgross\s+income\b", r"\bgross\s+salary\b"))
    std_ded = _extract_last_amount((r"\bstandard\s+deduction\b",))
    nps_80ccd2 = _extract_last_amount((r"\bsec\s*80\s*ccd[_\s\(\)]*2\b", r"\bannual\s+nps\b"))
    esop_val = _extract_last_amount((r"^\s*esop\b(?!\s+tax)",))
    taxable_salary = _extract_last_amount((r"\btaxable\s+salary\b", r"\bsalary\s+after\s+sec\.?\s*16\b"))
    taxable_income = _extract_last_amount((r"\btaxable\s+income\b",))
    total_tax = _extract_last_amount((r"^\s*total\s+tax\b",))
    tds_till_date = _extract_last_amount((r"\btax\s+deducted\s+till\s+date\b",))
    esop_tax = _extract_last_amount((r"\besop\s+tax\s+deduction\b",))
    net_tax_rem = _extract_last_amount((r"^\s*net\s+tax\s+payable\b",))
    cur_month_tax = _extract_last_amount((r"\bcurrent\s+month\s+tax\b",))

    if gross_salary is None and taxable_income is None:
        raise ValueError("Could not locate 'GROSS INCOME' or 'TAXABLE INCOME' in this PDF.")

    tds_ytd_total = round((tds_till_date or 0.0) + (esop_tax or 0.0), 2)
    return {
        "doc_type": "Employer Tax Sheet",
        "sheet_date": sheet_date_iso,
        "detected_fy": detected_fy,
        "detected_owner": detected_owner,
        "regime": regime,
        "gross_salary": gross_salary or 0.0,
        "standard_deduction": std_ded if std_ded is not None else 75_000.0,
        "employer_nps": nps_80ccd2 or 0.0,
        "esop_value": esop_val or 0.0,
        "taxable_salary": taxable_salary or 0.0,
        "taxable_income": taxable_income or 0.0,
        "total_tax_projected": total_tax or 0.0,
        "tds_deducted_till_date": tds_till_date or 0.0,
        "esop_tax_deduction": esop_tax or 0.0,
        "tds_ytd_total": tds_ytd_total,
        "net_tax_remaining": net_tax_rem or 0.0,
        "current_month_tax": cur_month_tax or 0.0,
    }


def parse_meru_invoice_pdf(
    file_bytes: bytes,
    password: str = "",
    known_owners: list[str] | None = None,
) -> dict[str, Any]:
    """Parse a Meru Capitals consulting fee invoice PDF (GST-inclusive total = 30% profit share).

    Intentionally excludes receiver PII (full name, address, PAN, bank account details).
    """
    import pdfplumber

    parts: list[str] = []
    with pdfplumber.open(io.BytesIO(file_bytes), password=password or None) as pdf:
        for page in pdf.pages:
            txt = page.extract_text() or ""
            if txt:
                parts.append(txt)
    full_text = "\n".join(parts)
    if not full_text.strip():
        raise ValueError("No readable text found in Meru invoice PDF.")

    detected_owner = _detect_owner_from_text(full_text, known_owners)

    inv_no_m = re.search(r"(Meru/[0-9\-]+/[0-9A-Za-z]+)", full_text, flags=re.IGNORECASE)
    inv_no = inv_no_m.group(1).strip() if inv_no_m else ""

    inv_date_iso = ""
    dm = re.search(r"invoice\s*date\s*[:\-]?\s*(\d{1,2}[\-\s][A-Za-z]{3,9}[\-\s]\d{2,4})", full_text, flags=re.IGNORECASE)
    if dm:
        pdt = pd.to_datetime(dm.group(1), errors="coerce")
        if pd.notna(pdt):
            inv_date_iso = pdt.date().isoformat()

    period = ""
    _period_patterns = (
        r"(?:consulting|performance|advisory|management)\s*fee\s+([A-Za-z]{3,9}(?:\s+\d{4})?\s*[\-–to]+\s*[A-Za-z]{3,9}\s+\d{4})",
        r"profit\s*share\s+([A-Za-z]{3,9}(?:\s+\d{4})?\s*[\-–to]+\s*[A-Za-z]{3,9}\s+\d{4})",
        r"(?:consulting|performance|advisory|management)\s*fee\s+(Q[1-4]\s*20\d{2}(?:\s*[-/]\s*\d{2,4})?)",
        r"(?:consulting|performance|advisory|management)\s*fee\s+([A-Za-z]{3,9}\s+20\d{2})",
        r"profit\s*share\s+(Q[1-4]\s*20\d{2}(?:\s*[-/]\s*\d{2,4})?|[A-Za-z]{3,9}\s+20\d{2})",
    )
    for pat in _period_patterns:
        pm = re.search(pat, full_text, flags=re.IGNORECASE)
        if pm:
            period = re.sub(r"\s+", " ", pm.group(1)).strip()
            break

    service_fy = _infer_service_fy_from_period(period, inv_date_iso)
    from core.tax import infer_billed_through_date as _infer_bt
    billed_through = _infer_bt(period, inv_date_iso)

    def _amt_after(pattern: str) -> float | None:
        for line in full_text.splitlines():
            low = line.lower()
            if re.search(pattern, low):
                tail = re.sub(pattern, "", low, count=1)
                nums = re.findall(r"\d[\d,]*(?:\.\d{1,2})?", tail)
                if nums:
                    return round(_to_float(nums[-1]), 2)
        return None

    base_amt = _amt_after(r"total\s+before\s+gst") or 0.0
    igst_amt = _amt_after(r"\bigst\b(?:\s*\d+%)?") or 0.0
    cgst_amt = _amt_after(r"\bcgst\b(?:\s*\d+%)?") or 0.0
    sgst_amt = _amt_after(r"\bsgst\b(?:\s*\d+%)?") or 0.0
    total_after_gst = _amt_after(r"total\s+after\s+gst") or 0.0

    if total_after_gst <= 0.0 and base_amt > 0.0:
        total_after_gst = round(base_amt + igst_amt + cgst_amt + sgst_amt, 2)
    if total_after_gst <= 0.0:
        raise ValueError("Could not locate 'Total After GST' amount in this PDF.")

    gst_total = round(igst_amt + cgst_amt + sgst_amt, 2)
    gst_label = "IGST" if igst_amt > 0 else ("CGST+SGST" if (cgst_amt + sgst_amt) > 0 else "GST")
    note_parts = []
    if inv_no:
        note_parts.append(inv_no)
    if base_amt > 0 and gst_total > 0:
        note_parts.append(f"({base_amt:,.0f} + {gst_total:,.0f} {gst_label})")

    return {
        "doc_type": "Meru Invoice",
        "invoice_no": inv_no,
        "date": inv_date_iso,
        "period": period or (inv_date_iso[:7] if inv_date_iso else "Invoice"),
        "billed_through": billed_through,
        "service_fy": service_fy,
        "detected_owner": detected_owner,
        "base_amount": base_amt,
        "gst_amount": gst_total,
        "fee_amount": total_after_gst,
        "profit_covered": 0.0,
        "notes": " ".join(note_parts),
    }
