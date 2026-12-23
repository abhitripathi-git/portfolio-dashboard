"""Standalone 5paisa multi-report parser (Option 1: summaries only for F&O/Commodity/Tax/Charges).

Designed to read large 5paisa Excel/PDF exports locally with openpyxl read-only streaming
so raw multi-thousand-row F&O/Commodity tradebooks never bloat SQLite or LLM chat context.

Core portfolio reports (small):
  - equity_portfolio       -> full holdings records
  - equity_transactions    -> full transaction records
  - mf_portfolio           -> full MF holdings records
  - mf_transactions        -> full MF transaction records
  - dividend_report        -> full dividend records + summary total

Heavy/non-equity reports (SUMMARIES ONLY):
  - tax_report             -> official FY summary + charges breakdown + row counts
  - booked_pnl             -> cross-check summary by segment
  - derivatives_tx         -> count, date range, unique contracts, turnover, charges
  - commodity_tx           -> count, date range, unique contracts, turnover, charges
  - fno_portfolio          -> open positions count + valuation/P&L totals
  - commodity_portfolio    -> PDF open positions count + valuation/P&L totals
  - charges_report         -> category totals + grand debit/credit
  - ledger_report          -> opening/closing balance, debit/credit, segment counts
  - holding_statement_pdf  -> skipped if password-protected (unless password supplied)
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import openpyxl
import pdfplumber

from ingestion._utils import normalize_date, normalize_side, parse_number

_DATE_RANGE_RE = re.compile(
    r"(\d{2}-\d{2}-\d{4})\s+to\s+(\d{2}-\d{2}-\d{4})",
    re.IGNORECASE,
)
_GENERATED_RE = re.compile(r"statement generated", re.IGNORECASE)
_FOOTER_MARKERS = (
    "cin :",
    "copyright",
    "email id for investor",
    "statement generated",
    "regd.office",
    "regd. office",
    "sun infotech",
)


def _cell_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _is_footer_row(cells: list[Any]) -> bool:
    joined = " ".join(_cell_str(c).lower() for c in cells if c is not None)
    if not joined:
        return True
    return any(m in joined for m in _FOOTER_MARKERS)


def _num(val: Any, default: float = 0.0) -> float:
    parsed = parse_number(val, default=default)
    return float(parsed if parsed is not None else default)


def _iso_date(val: Any) -> str:
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    s = _cell_str(val)
    if not s:
        return ""
    # Handle "Dec 23 2026" and "22/12/2026"
    for fmt in ("%b %d %Y", "%d/%m/%Y", "%m/%d/%Y %I:%M:%S %p", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    norm = normalize_date(s)
    return norm or s[:10]


def _extract_client_code(rows: list[tuple[Any, ...]]) -> str:
    for r in rows[:12]:
        txt = " ".join(_cell_str(c) for c in r if c is not None)
        m = re.search(r"client\s*(?:id|code)\s*:\s*([A-Za-z0-9]+)", txt, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return ""


def _infer_fy_from_text(text: str) -> str:
    m = _DATE_RANGE_RE.search(text)
    if m:
        start_s, end_s = m.group(1), m.group(2)
        try:
            dt_start = datetime.strptime(start_s, "%d-%m-%Y")
            dt_end = datetime.strptime(end_s, "%d-%m-%Y")
            fy_start = dt_start.year if dt_start.month >= 4 else dt_start.year - 1
            fy_end = dt_end.year if dt_end.month <= 3 else dt_end.year + 1
            if fy_end >= fy_start:
                return f"{fy_start}-{str(fy_start + 1)[-2:]}"
        except ValueError:
            pass
    return ""


def _md5_file(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_header_row(rows: list[tuple[Any, ...]], required_tokens: tuple[str, ...]) -> int | None:
    for i, r in enumerate(rows[:40]):
        joined = " ".join(_cell_str(c).lower() for c in r if c is not None)
        if all(tok in joined for tok in required_tokens):
            return i
    return None


def _read_kv_pairs_before(rows: list[tuple[Any, ...]], stop_idx: int) -> dict[str, float]:
    """Extract label -> numeric value pairs from 5paisa Summary / Charges header blocks."""
    out: dict[str, float] = {}
    for r in rows[:stop_idx]:
        non_empty = [_cell_str(c) for c in r if c is not None and _cell_str(c) != ""]
        if len(non_empty) >= 2:
            label = non_empty[0]
            # Skip metadata headers like "Summary | Total" or "Client ID : ..."
            if label.lower() in {"turnover", "summary", "charges & taxes", "total"}:
                continue
            if ":" in label:
                continue
            val = parse_number(non_empty[1], default=None)
            if val is not None:
                out[label] = float(val)
    return out


# ---------------------------------------------------------------------------
# Individual report parsers
# ---------------------------------------------------------------------------

def _parse_equity_portfolio(ws: Any) -> dict[str, Any]:
    rows = list(ws.iter_rows(values_only=True))
    client_code = _extract_client_code(rows)
    hdr_idx = _find_header_row(rows, ("company name", "quantity", "avg price"))
    summary = _read_kv_pairs_before(rows, hdr_idx or 15)
    records: list[dict[str, Any]] = []
    if hdr_idx is not None:
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            company = _cell_str(r[col["company name"]]) if "company name" in col and col["company name"] < len(r) else ""
            if not company or company.lower() in {"total", "grand total"}:
                continue
            qty = _num(r[col["quantity"]]) if "quantity" in col else 0.0
            avg_price = _num(r[col["avg price"]]) if "avg price" in col else 0.0
            invested = _num(r[col["total investment"]]) if "total investment" in col else qty * avg_price
            ltp = _num(r[col["ltp"]]) if "ltp" in col else 0.0
            cur_val = _num(r[col["current value"]]) if "current value" in col else qty * ltp
            records.append(
                {
                    "company_name": company,
                    "symbol": company,
                    "exchange": "NSE",
                    "quantity": qty,
                    "avg_price": round(avg_price, 4),
                    "invested_value": round(invested, 2),
                    "ltp": round(ltp, 2),
                    "current_value": round(cur_val, 2),
                }
            )
    return {
        "kind": "equity_portfolio",
        "client_code": client_code,
        "summary": {
            "holdings_count": len(records),
            "invested_value": round(sum(r["invested_value"] for r in records), 2),
            "current_value": round(sum(r["current_value"] for r in records), 2),
            "report_summary": summary,
        },
        "records": records,
    }


def _parse_equity_transactions(ws: Any) -> dict[str, Any]:
    rows = list(ws.iter_rows(values_only=True))
    client_code = _extract_client_code(rows)
    hdr_idx = _find_header_row(rows, ("transaction date", "company name", "exchange"))
    records: list[dict[str, Any]] = []
    if hdr_idx is not None:
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            dt = _iso_date(r[col["transaction date"]])
            company = _cell_str(r[col["company name"]])
            if not dt or not company:
                continue
            side = normalize_side(r[col["type"]]) or _cell_str(r[col["type"]]).upper()
            qty = _num(r[col["quantity"]])
            price = _num(r[col["price"]])
            taxes = _num(r[col["tax/charges"]]) if "tax/charges" in col else 0.0
            brok = _num(r[col["brokerage"]]) if "brokerage" in col else 0.0
            records.append(
                {
                    "trade_date": dt,
                    "symbol": company,
                    "exchange": _cell_str(r[col["exchange"]]).upper() or "NSE",
                    "asset_type": "EQUITY",
                    "side": side,
                    "quantity": qty,
                    "price": round(price, 4),
                    "amount": round(qty * price, 2),
                    "fees": round(taxes + brok, 2),
                    "remarks": _cell_str(r[col["remarks"]]) if "remarks" in col else "",
                }
            )
    dates = sorted(r["trade_date"] for r in records if r["trade_date"])
    return {
        "kind": "equity_transactions",
        "client_code": client_code,
        "summary": {
            "row_count": len(records),
            "date_from": dates[0] if dates else "",
            "date_to": dates[-1] if dates else "",
            "buy_count": sum(1 for r in records if r["side"] == "BUY"),
            "sell_count": sum(1 for r in records if r["side"] == "SELL"),
            "total_fees": round(sum(r["fees"] for r in records), 2),
        },
        "records": records,
    }


def _parse_mf_portfolio(ws: Any) -> dict[str, Any]:
    rows = list(ws.iter_rows(values_only=True))
    client_code = _extract_client_code(rows)
    hdr_idx = _find_header_row(rows, ("scheme name", "units", "invested nav"))
    summary = _read_kv_pairs_before(rows, hdr_idx or 15)
    records: list[dict[str, Any]] = []
    if hdr_idx is not None:
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            scheme = _cell_str(r[col["scheme name"]])
            if not scheme or scheme.lower() in {"total", "grand total"}:
                continue
            units = _num(r[col["units"]])
            inv_nav = _num(r[col["invested nav"]]) if "invested nav" in col else 0.0
            inv_val = _num(r[col["invested value"]]) if "invested value" in col else units * inv_nav
            cur_nav = _num(r[col["current nav"]]) if "current nav" in col else 0.0
            cur_val = _num(r[col["current value"]]) if "current value" in col else units * cur_nav
            records.append(
                {
                    "scheme_name": scheme,
                    "units": units,
                    "avg_nav": round(inv_nav, 4),
                    "invested_value": round(inv_val, 2),
                    "current_nav": round(cur_nav, 4),
                    "current_value": round(cur_val, 2),
                }
            )
    return {
        "kind": "mf_portfolio",
        "client_code": client_code,
        "summary": {
            "scheme_count": len(records),
            "invested_value": round(sum(r["invested_value"] for r in records), 2),
            "current_value": round(sum(r["current_value"] for r in records), 2),
            "report_summary": summary,
        },
        "records": records,
    }


def _parse_mf_transactions(ws: Any) -> dict[str, Any]:
    rows = list(ws.iter_rows(values_only=True))
    client_code = _extract_client_code(rows)
    hdr_idx = _find_header_row(rows, ("transaction date", "scheme name", "quantity"))
    records: list[dict[str, Any]] = []
    if hdr_idx is not None:
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            dt = _iso_date(r[col["transaction date"]])
            scheme = _cell_str(r[col["scheme name"]])
            if not dt or not scheme:
                continue
            side = normalize_side(r[col["type"]]) or _cell_str(r[col["type"]]).upper()
            qty = _num(r[col["quantity"]])
            price = _num(r[col["price"]])
            records.append(
                {
                    "trade_date": dt,
                    "symbol": scheme,
                    "exchange": "AMFI",
                    "asset_type": "MF",
                    "side": side,
                    "quantity": qty,
                    "price": round(price, 4),
                    "amount": round(qty * price, 2),
                    "fees": 0.0,
                    "remarks": _cell_str(r[col["remarks"]]) if "remarks" in col else "",
                }
            )
    dates = sorted(r["trade_date"] for r in records if r["trade_date"])
    return {
        "kind": "mf_transactions",
        "client_code": client_code,
        "summary": {
            "row_count": len(records),
            "date_from": dates[0] if dates else "",
            "date_to": dates[-1] if dates else "",
            "buy_count": sum(1 for r in records if r["side"] == "BUY"),
            "sell_count": sum(1 for r in records if r["side"] == "SELL"),
            "total_amount": round(sum(r["amount"] for r in records), 2),
        },
        "records": records,
    }


def _parse_dividend_report(ws: Any) -> dict[str, Any]:
    rows = list(ws.iter_rows(values_only=True))
    client_code = _extract_client_code(rows)
    hdr_idx = _find_header_row(rows, ("record date", "company name", "total dividend"))
    summary = _read_kv_pairs_before(rows, hdr_idx or 12)
    records: list[dict[str, Any]] = []
    if hdr_idx is not None:
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            dt = _iso_date(r[col["record date"]])
            company = _cell_str(r[col["company name"]])
            if not dt or not company or company.lower() in {"total", "grand total"}:
                continue
            qty = _num(r[col["quantity"]])
            dps = _num(r[col["dividend per share"]]) if "dividend per share" in col else 0.0
            total_div = _num(r[col["total dividend"]])
            records.append(
                {
                    "trade_date": dt,
                    "symbol": company,
                    "exchange": "NSE",
                    "asset_type": "EQUITY",
                    "side": "DIVIDEND",
                    "quantity": qty,
                    "price": round(dps, 4),
                    "amount": round(total_div, 2),
                    "fees": 0.0,
                    "dividend_type": _cell_str(r[col["type"]]) if "type" in col else "",
                }
            )
    dates = sorted(r["trade_date"] for r in records if r["trade_date"])
    return {
        "kind": "dividend_report",
        "client_code": client_code,
        "summary": {
            "row_count": len(records),
            "date_from": dates[0] if dates else "",
            "date_to": dates[-1] if dates else "",
            "total_dividend": round(sum(r["amount"] for r in records), 2),
            "report_summary_dividend": round(summary.get("Dividend", 0.0), 2),
        },
        "records": records,
    }


def _parse_derivative_or_commodity_tx_summary(ws: Any, kind: str) -> dict[str, Any]:
    """Stream thousands of F&O/Commodity rows and emit SUMMARY ONLY (no raw rows kept)."""
    hdr_idx: int | None = None
    col: dict[str, int] = {}
    client_code = ""
    count = 0
    buy_count = 0
    sell_count = 0
    buy_value = 0.0
    sell_value = 0.0
    total_charges = 0.0
    total_brokerage = 0.0
    min_date = ""
    max_date = ""
    contracts: set[str] = set()

    for i, r in enumerate(ws.iter_rows(values_only=True)):
        if i < 12 and not client_code:
            txt = " ".join(_cell_str(c) for c in r if c is not None)
            m = re.search(r"client\s*(?:id|code)\s*:\s*([A-Za-z0-9]+)", txt, re.IGNORECASE)
            if m:
                client_code = m.group(1).strip()
        if hdr_idx is None:
            if i < 20:
                joined = " ".join(_cell_str(c).lower() for c in r if c is not None)
                if "transaction date" in joined and "contract" in joined and "quantity" in joined:
                    hdr_idx = i
                    col = {_cell_str(c).lower(): idx for idx, c in enumerate(r) if c is not None and _cell_str(c)}
            continue
        if _is_footer_row(list(r)):
            continue
        dt_idx = col.get("transaction date", 0)
        if dt_idx >= len(r):
            continue
        dt = _iso_date(r[dt_idx])
        if not dt or not re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
            continue
        contract = _cell_str(r[col["contract"]]) if "contract" in col and col["contract"] < len(r) else ""
        side = (normalize_side(r[col["type"]]) if "type" in col and col["type"] < len(r) else "") or ""
        qty = _num(r[col["quantity"]]) if "quantity" in col and col["quantity"] < len(r) else 0.0
        price = _num(r[col["price"]]) if "price" in col and col["price"] < len(r) else 0.0
        tax = _num(r[col["tax/charges"]]) if "tax/charges" in col and col["tax/charges"] < len(r) else 0.0
        brok = _num(r[col["brokerage"]]) if "brokerage" in col and col["brokerage"] < len(r) else 0.0

        count += 1
        if contract:
            contracts.add(contract)
        if not min_date or dt < min_date:
            min_date = dt
        if not max_date or dt > max_date:
            max_date = dt
        val = qty * price
        if side == "BUY":
            buy_count += 1
            buy_value += val
        elif side == "SELL":
            sell_count += 1
            sell_value += val
        total_charges += tax
        total_brokerage += brok

    return {
        "kind": kind,
        "client_code": client_code,
        "summary": {
            "row_count": count,
            "unique_contracts": len(contracts),
            "date_from": min_date,
            "date_to": max_date,
            "buy_count": buy_count,
            "sell_count": sell_count,
            "buy_value": round(buy_value, 2),
            "sell_value": round(sell_value, 2),
            "total_tax_charges": round(total_charges, 2),
            "total_brokerage": round(total_brokerage, 2),
        },
        "records": [],  # Option 1: intentionally empty
    }


def _parse_fno_portfolio_summary(ws: Any) -> dict[str, Any]:
    rows = list(ws.iter_rows(values_only=True))
    client_code = _extract_client_code(rows)
    hdr_idx = _find_header_row(rows, ("company name", "quantity", "avg price"))
    summary = _read_kv_pairs_before(rows, hdr_idx or 15)
    pos_count = 0
    if hdr_idx is not None:
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            name = _cell_str(r[0])
            if name and name.lower() not in {"total", "grand total"}:
                pos_count += 1
    return {
        "kind": "fno_portfolio",
        "client_code": client_code,
        "summary": {
            "open_positions": pos_count,
            "buy_value": round(summary.get("Buy value", 0.0), 2),
            "sell_value": round(summary.get("Sell value", 0.0), 2),
            "unrealized_pnl": round(summary.get("Unrealized Gain/Loss", 0.0), 2),
            "unrealized_day_pnl": round(summary.get("Unrealized Day Gain/Loss", 0.0), 2),
        },
        "records": [],
    }


def _parse_charges_report_summary(ws: Any) -> dict[str, Any]:
    rows = list(ws.iter_rows(values_only=True))
    client_code = _extract_client_code(rows)
    hdr_idx = _find_header_row(rows, ("date", "category", "charge description", "debit"))
    by_category: dict[str, float] = defaultdict(float)
    row_count = 0
    total_debit = 0.0
    total_credit = 0.0
    min_date = ""
    max_date = ""
    if hdr_idx is not None:
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            first = _cell_str(r[0]).lower()
            if first in {"total", "grand total"}:
                continue
            dt = _iso_date(r[col["date"]])
            if not dt or not re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
                continue
            cat = _cell_str(r[col["category"]]) or "Uncategorized"
            debit = _num(r[col["debit"]]) if "debit" in col else 0.0
            credit = _num(r[col["credit"]]) if "credit" in col else 0.0
            by_category[cat] += debit - credit
            total_debit += debit
            total_credit += credit
            row_count += 1
            if not min_date or dt < min_date:
                min_date = dt
            if not max_date or dt > max_date:
                max_date = dt
    return {
        "kind": "charges_report",
        "client_code": client_code,
        "summary": {
            "row_count": row_count,
            "date_from": min_date,
            "date_to": max_date,
            "total_debit": round(total_debit, 2),
            "total_credit": round(total_credit, 2),
            "net_charges": round(total_debit - total_credit, 2),
            "by_category": {k: round(v, 2) for k, v in sorted(by_category.items())},
        },
        "records": [],
    }


def _parse_ledger_report_summary(ws: Any) -> dict[str, Any]:
    rows = list(ws.iter_rows(values_only=True))
    client_code = _extract_client_code(rows)
    hdr_idx = _find_header_row(rows, ("transaction date", "segment", "debit", "credit", "balance"))
    summary = _read_kv_pairs_before(rows, hdr_idx or 14)
    seg_counts: dict[str, int] = defaultdict(int)
    row_count = 0
    min_date = ""
    max_date = ""
    if hdr_idx is not None:
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            dt = _iso_date(r[col["transaction date"]])
            if not dt or not re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
                continue
            seg = _cell_str(r[col["segment"]]).upper() or "UNKNOWN"
            seg_counts[seg] += 1
            row_count += 1
            if not min_date or dt < min_date:
                min_date = dt
            if not max_date or dt > max_date:
                max_date = dt
    return {
        "kind": "ledger_report",
        "client_code": client_code,
        "summary": {
            "row_count": row_count,
            "date_from": min_date,
            "date_to": max_date,
            "opening_balance": round(summary.get("Opening Balance", 0.0), 2),
            "total_debit": round(summary.get("Total Debit", 0.0), 2),
            "total_credit": round(summary.get("Total Credit", 0.0), 2),
            "closing_balance": round(summary.get("Closing Balance", 0.0), 2),
            "segment_counts": dict(sorted(seg_counts.items())),
        },
        "records": [],
    }


def _parse_booked_pnl_summary(wb: Any) -> dict[str, Any]:
    client_code = ""
    fy = ""
    segments: dict[str, dict[str, Any]] = {}
    for sn in wb.sheetnames:
        ws = wb[sn]
        rows = list(ws.iter_rows(values_only=True))
        if not client_code:
            client_code = _extract_client_code(rows)
        if not fy:
            head_txt = " ".join(_cell_str(c) for r in rows[:12] for c in r if c is not None)
            fy = _infer_fy_from_text(head_txt)
        # Skip empty sheets
        if any("no data found" in " ".join(_cell_str(c).lower() for c in r if c is not None) for r in rows[:15]):
            segments[sn] = {"row_count": 0}
            continue
        hdr_idx = _find_header_row(rows, ("quantity", "buy amount", "sell amount"))
        if hdr_idx is None:
            continue
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        totals: dict[str, float] = defaultdict(float)
        row_count = 0
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            label = _cell_str(r[0]).lower()
            if not label or label in {"total", "grand total"}:
                continue
            row_count += 1
            for key in ("buy amount", "sell amount", "intraday", "short term", "long term", "brought forward", "total"):
                if key in col and col[key] < len(r):
                    totals[key] += _num(r[col[key]])
        segments[sn] = {"row_count": row_count, **{k: round(v, 2) for k, v in totals.items()}}
    return {
        "kind": "booked_pnl",
        "client_code": client_code,
        "fy": fy,
        "summary": {"segments": segments},
        "records": [],
    }


def _parse_tax_report_sheet_summary(ws: Any, sheet_name: str) -> tuple[str, str, dict[str, Any]]:
    """Stream a single TaxReport sheet, extracting official summary/charges + row count."""
    head_rows: list[tuple[Any, ...]] = []
    hdr_idx: int | None = None
    no_data = False
    data_rows = 0
    for i, r in enumerate(ws.iter_rows(values_only=True)):
        if i < 32:
            head_rows.append(r)
            joined = " ".join(_cell_str(c).lower() for c in r if c is not None)
            if "no data found" in joined:
                no_data = True
            if hdr_idx is None and any(
                tok in joined for tok in ("script name", "scheme name", "company", "charge description")
            ):
                if any(k in joined for k in ("buy value", "market price", "debit")):
                    hdr_idx = i
        elif hdr_idx is not None:
            if not _is_footer_row(list(r)):
                data_rows += 1
    if hdr_idx is not None:
        # Count remaining rows between hdr_idx+1 and row 31
        for r in head_rows[hdr_idx + 1 :]:
            first = _cell_str(r[0]).lower() if r else ""
            if first in {"short term", "long term", "intraday", "total", "grand total"}:
                continue
            if not _is_footer_row(list(r)):
                data_rows += 1

    client_code = _extract_client_code(head_rows)
    head_text = " ".join(_cell_str(c) for r in head_rows[:12] for c in r if c is not None)
    fy = _infer_fy_from_text(head_text)
    if no_data or hdr_idx is None:
        return client_code, fy, {"row_count": 0, "no_data": no_data}

    # Split top block into Summary vs Charges & Taxes
    section = "summary"
    turnover: dict[str, float] = {}
    summary: dict[str, float] = {}
    charges: dict[str, float] = {}
    for r in head_rows[:hdr_idx]:
        non_empty = [_cell_str(c) for c in r if c is not None and _cell_str(c) != ""]
        if not non_empty:
            continue
        first_l = non_empty[0].lower()
        if first_l == "turnover":
            section = "turnover"
            continue
        if first_l == "summary":
            section = "summary"
            continue
        if "charges & taxes" in first_l:
            section = "charges"
            continue
        if ":" in non_empty[0]:
            continue
        if len(non_empty) >= 2:
            val = parse_number(non_empty[1], default=None)
            if val is not None:
                lbl = re.sub(r"\s+", " ", non_empty[0]).strip()
                if section == "turnover":
                    turnover[lbl] = round(float(val), 2)
                elif section == "charges":
                    charges[lbl] = round(float(val), 2)
                else:
                    summary[lbl] = round(float(val), 2)

    return client_code, fy, {
        "row_count": data_rows,
        "turnover": turnover,
        "summary": summary,
        "charges": charges,
        "total_charges": round(sum(charges.values()), 2),
    }


def _parse_tax_report_summary(wb: Any) -> dict[str, Any]:
    client_code = ""
    fy = ""
    sheets_out: dict[str, dict[str, Any]] = {}
    for sn in wb.sheetnames:
        cc, s_fy, info = _parse_tax_report_sheet_summary(wb[sn], sn)
        if not client_code and cc:
            client_code = cc
        if not fy and s_fy:
            fy = s_fy
        sheets_out[sn] = info

    eq_s = sheets_out.get("Equity", {}).get("summary", {})
    der_s = sheets_out.get("Derivatives", {}).get("summary", {})
    com_s = sheets_out.get("Commodity", {}).get("summary", {})
    mf_s = sheets_out.get("MutualFund", {}).get("summary", {})
    der_chg = sheets_out.get("Derivatives", {}).get("total_charges", 0.0)
    com_chg = sheets_out.get("Commodity", {}).get("total_charges", 0.0)

    # Exact tax_profiles patch matching core/tax.py (fno_comm_charges is subtracted in core/tax.py)
    tax_profile_patch = {
        "fy": fy or "unknown",
        "stcg_equity": round(eq_s.get("Short Term Gain/Loss", 0.0), 2),
        "ltcg_equity": round(eq_s.get("Long Term Gain/Loss", 0.0), 2),
        "intraday_pnl": round(eq_s.get("Intraday Gain/Loss", 0.0), 2),
        "fno_pnl": round(der_s.get("Realized Gain/Loss", 0.0), 2),
        "commodity_pnl": round(com_s.get("Realized Gain/Loss", 0.0), 2),
        "fno_comm_charges": round(der_chg + com_chg, 2),
        "mf_realized_gain_loss": round(mf_s.get("Realized Gain/Loss", 0.0), 2),
    }
    return {
        "kind": "tax_report",
        "client_code": client_code,
        "fy": fy,
        "summary": {
            "fy": fy,
            "sheets": sheets_out,
            "tax_profile_patch": tax_profile_patch,
        },
        "records": [],
    }


def _parse_commodity_portfolio_pdf(path: Path, password: str | None = None) -> dict[str, Any]:
    try:
        with pdfplumber.open(path, password=password or "") as pdf:
            pg = pdf.pages[0]
            text = pg.extract_text() or ""
            m_cc = re.search(r"Client Code\s*:\s*([A-Za-z0-9]+)", text, re.IGNORECASE)
            client_code = m_cc.group(1).strip() if m_cc else ""
            tables = pg.extract_tables() or []
            pos_count = 0
            tot_inv = 0.0
            cur_val = 0.0
            unrel_pnl = 0.0
            day_pnl = 0.0
            for t in tables:
                for row in t[2:]:
                    if not row or not row[0]:
                        continue
                    label = str(row[0]).replace("\n", " ").strip()
                    if not label or label.lower() in {"total", "grand total", "company name"}:
                        continue
                    if len(row) >= 9:
                        pos_count += 1
                        tot_inv += _num(row[3])
                        cur_val += _num(row[5])
                        unrel_pnl += _num(row[6])
                        day_pnl += _num(row[8])
            pg.flush_cache()
        return {
            "kind": "commodity_portfolio_pdf",
            "client_code": client_code,
            "summary": {
                "open_positions": pos_count,
                "total_investment": round(tot_inv, 2),
                "current_value": round(cur_val, 2),
                "unrealized_pnl": round(unrel_pnl, 2),
                "day_pnl": round(day_pnl, 2),
            },
            "records": [],
        }
    except Exception as exc:
        return {
            "kind": "pdf_error",
            "client_code": "",
            "summary": {"error": str(exc)},
            "records": [],
        }


# ---------------------------------------------------------------------------
# Dispatcher & folder batch parser
# ---------------------------------------------------------------------------

def parse_fivepaisa_report_file(path: Path, pdf_password: str | None = None) -> dict[str, Any]:
    """Classify and parse a single 5paisa xlsx/pdf file."""
    path = Path(path)
    lower = path.name.lower()
    size_kb = round(path.stat().st_size / 1024.0, 1)
    md5 = _md5_file(path)

    if path.suffix.lower() == ".pdf":
        if "commodity_portfolio" in lower:
            res = _parse_commodity_portfolio_pdf(path, password=pdf_password)
        else:
            # Check if password-protected holding statement
            try:
                with pdfplumber.open(path, password=pdf_password or "") as pdf:
                    pages = len(pdf.pages)
                res = {
                    "kind": "holding_statement_pdf",
                    "client_code": "",
                    "summary": {"pages": pages, "note": "Skipped (redundant with Equity/MF xlsx unless needed)"},
                    "records": [],
                }
            except Exception as exc:
                res = {
                    "kind": "holding_statement_pdf_locked",
                    "client_code": "",
                    "summary": {"note": f"Password-protected PDF skipped ({type(exc).__name__})"},
                    "records": [],
                }
        res.update({"filename": path.name, "size_kb": size_kb, "md5": md5})
        return res

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheet_names = [s.lower() for s in wb.sheetnames]
        if set(("equity", "derivatives", "commodity", "holdings", "charges")).issubset(sheet_names):
            res = _parse_tax_report_summary(wb)
        elif set(("equity", "derivatives", "commodity", "mutualfunds")).issubset(sheet_names):
            res = _parse_booked_pnl_summary(wb)
        elif "chargesreport" in sheet_names:
            res = _parse_charges_report_summary(wb[wb.sheetnames[0]])
        elif "ledgerreport" in sheet_names:
            res = _parse_ledger_report_summary(wb[wb.sheetnames[0]])
        elif "dividendreport" in sheet_names:
            res = _parse_dividend_report(wb[wb.sheetnames[0]])
        elif "mf portfolio" in sheet_names:
            res = _parse_mf_portfolio(wb[wb.sheetnames[0]])
        elif "portfolioreport" in sheet_names:
            if "fno" in lower or "derivative" in lower:
                res = _parse_fno_portfolio_summary(wb[wb.sheetnames[0]])
            else:
                res = _parse_equity_portfolio(wb[wb.sheetnames[0]])
        elif "transactionreport" in sheet_names:
            ws = wb[wb.sheetnames[0]]
            if "derivatives" in lower or "fno" in lower:
                res = _parse_derivative_or_commodity_tx_summary(ws, "derivatives_tx")
            elif "commodity" in lower:
                res = _parse_derivative_or_commodity_tx_summary(ws, "commodity_tx")
            elif "mutualfund" in lower or "mf_" in lower:
                res = _parse_mf_transactions(ws)
            else:
                res = _parse_equity_transactions(ws)
        else:
            res = {
                "kind": "unknown",
                "client_code": "",
                "summary": {"sheets": wb.sheetnames},
                "records": [],
            }
    finally:
        wb.close()

    res.update({"filename": path.name, "size_kb": size_kb, "md5": md5})
    return res


def parse_fivepaisa_folder(
    folder: Path,
    client_code_filter: str | None = None,
    pdf_password: str | None = None,
) -> dict[str, Any]:
    """Parse all 5paisa files in a folder one at a time, deduplicating exact & semantic copies."""
    folder = Path(folder)
    candidates = sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in {".xlsx", ".pdf"}
        and (not client_code_filter or client_code_filter in p.name)
    )

    seen_md5: dict[str, str] = {}
    seen_tax_sig: dict[str, str] = {}
    seen_booked_sig: dict[str, str] = {}
    parsed_reports: list[dict[str, Any]] = []
    duplicates_skipped: list[dict[str, str]] = []
    warnings: list[str] = []

    for p in candidates:
        md5 = _md5_file(p)
        if md5 in seen_md5:
            duplicates_skipped.append({"file": p.name, "duplicate_of": seen_md5[md5], "reason": "identical bytes"})
            continue
        seen_md5[md5] = p.name

        rep = parse_fivepaisa_report_file(p, pdf_password=pdf_password)
        kind = rep["kind"]

        # Semantic dedup for TaxReport copies (5paisa exports rows in random SQL order)
        if kind == "tax_report":
            patch = rep["summary"].get("tax_profile_patch", {})
            sig = f"{rep.get('fy')}|{patch}"
            if sig in seen_tax_sig:
                duplicates_skipped.append(
                    {"file": p.name, "duplicate_of": seen_tax_sig[sig], "reason": f"identical FY {rep.get('fy')} summary"}
                )
                continue
            seen_tax_sig[sig] = p.name
        elif kind == "booked_pnl":
            sig = f"{rep.get('fy')}|{rep['summary'].get('segments')}"
            if sig in seen_booked_sig:
                duplicates_skipped.append(
                    {"file": p.name, "duplicate_of": seen_booked_sig[sig], "reason": "identical BookedPnl summary"}
                )
                continue
            seen_booked_sig[sig] = p.name
        elif kind in {"holding_statement_pdf_locked", "pdf_error", "unknown"}:
            warnings.append(f"{p.name}: {rep['summary'].get('note') or rep['summary'].get('error') or kind}")

        parsed_reports.append(rep)

    # Assemble FY-keyed tax profile patches (merging Dividend total into matching FY when applicable)
    tax_patches_by_fy: dict[str, dict[str, Any]] = {}
    for rep in parsed_reports:
        if rep["kind"] == "tax_report":
            fy = rep.get("fy") or "unknown"
            tax_patches_by_fy[fy] = dict(rep["summary"]["tax_profile_patch"])

    for rep in parsed_reports:
        if rep["kind"] == "dividend_report":
            d_to = rep["summary"].get("date_to", "")
            if d_to and len(d_to) >= 4:
                yr, mo = int(d_to[:4]), int(d_to[5:7])
                fy_start = yr if mo >= 4 else yr - 1
                div_fy = f"{fy_start}-{str(fy_start + 1)[-2:]}"
                if div_fy in tax_patches_by_fy:
                    tax_patches_by_fy[div_fy]["dividend_income"] = rep["summary"]["total_dividend"]

    return {
        "folder": str(folder),
        "client_code_filter": client_code_filter or "",
        "files_scanned": len(candidates),
        "unique_reports": len(parsed_reports),
        "duplicates_skipped": duplicates_skipped,
        "warnings": warnings,
        "tax_patches_by_fy": tax_patches_by_fy,
        "reports": parsed_reports,
    }
