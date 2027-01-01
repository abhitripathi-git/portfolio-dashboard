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
import io
import re
import tempfile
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
    "sebi registration",
    "amfi regn",
    "nse member",
    "bse member",
    "mcx member",
    "grievance",
    "compliance officer",
    "disclaimer",
    "please note",
    "note:",
)


def _cell_at(row: Any, col: dict[str, int], key: str) -> Any:
    idx = col.get(key)
    if idx is None or idx >= len(row):
        return None
    return row[idx]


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


def _iso_date(val: Any, us_date_first: bool = False) -> str:
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    s = _cell_str(val)
    if not s:
        return ""
    # AM/PM timestamps from 5paisa exports (e.g. "1/5/2027 12:00:00 AM") are US M/D/Y
    fmts = (
        ("%m/%d/%Y %I:%M:%S %p", "%Y-%m-%d %H:%M:%S", "%b %d %Y", "%m/%d/%Y", "%d/%m/%Y")
        if us_date_first
        else ("%m/%d/%Y %I:%M:%S %p", "%Y-%m-%d %H:%M:%S", "%b %d %Y", "%d/%m/%Y")
    )
    for fmt in fmts:
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    norm = normalize_date(s)
    return norm or ""


def _indian_fy_for_iso_date(iso_dt: str) -> str:
    if len(iso_dt) >= 7 and iso_dt[4] == "-":
        try:
            yr, mo = int(iso_dt[:4]), int(iso_dt[5:7])
            fy_start = yr if mo >= 4 else yr - 1
            return f"{fy_start}-{str(fy_start + 1)[-2:]}"
        except ValueError:
            return ""
    return ""


_COMPANY_ABBREV_MAP: dict[str, str] = {
    "hldg": "holdings",
    "hldgs": "holdings",
    "inv": "investment",
    "invst": "investment",
    "fin": "finance",
    "tech": "technologies",
    "techno": "technologies",
    "intl": "international",
    "chem": "chemicals",
    "auto": "automotive",
    "ind": "industries",
    "inds": "industries",
    "indus": "industries",
    "mfg": "manufacturing",
    "solut": "solutions",
    "sol": "solutions",
    "corp": "corporation",
    "infra": "infrastructure",
    "pharm": "pharma",
    "lab": "labs",
    "eng": "engineering",
    "engg": "engineering",
    "mgt": "management",
    "mgmt": "management",
    "mkt": "market",
    "nat": "national",
    "natl": "national",
}
_COMPANY_DROP_TOKENS = frozenset({
    "ltd", "limited", "pvt", "private", "india", "the", "co", "company", "and",
})


def _normalize_company_tokens(name: str) -> list[str]:
    clean = re.sub(r"[^a-z0-9\s]", " ", (name or "").lower())
    out: list[str] = []
    for tok in clean.split():
        if tok in _COMPANY_DROP_TOKENS:
            continue
        out.append(_COMPANY_ABBREV_MAP.get(tok, tok))
    return out


def _normalize_company_key(name: str) -> str:
    return " ".join(_normalize_company_tokens(name))


def _default_canonical_equity_symbol(name: str) -> str:
    """Short uppercase symbol without trailing legal suffix (matches existing DB style)."""
    s = re.sub(r"\s+", " ", (name or "").strip())
    s = re.sub(r"\b(limited|ltd\.?|pvt\.?|private)\s*$", "", s, flags=re.IGNORECASE).strip(" ,.-")
    return (s or name).strip().upper()


def _normalize_mf_key(name: str) -> str:
    s = (name or "").lower()
    s = re.sub(r"\bdirect\s*plan\b", "direct", s)
    s = re.sub(r"\bregular\s*plan\b", "regular", s)
    s = re.sub(r"\bgrowth\s*option\b", "growth", s)
    s = re.sub(r"\(\s*g\s*\)", "growth", s)
    s = re.sub(r"\bdp\b", "direct", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def _match_canonical_equity_symbol(
    raw_name: str,
    exact_map: dict[str, str],
    token_entries: list[tuple[list[str], str]],
) -> str:
    key = _normalize_company_key(raw_name)
    if not key:
        return _default_canonical_equity_symbol(raw_name)
    if key in exact_map:
        return exact_map[key]

    in_toks = _normalize_company_tokens(raw_name)
    if not in_toks:
        return _default_canonical_equity_symbol(raw_name)

    # Prefix/truncated token match only with equal token counts (prevents "RELIANCE POWER" -> "RELIANCE")
    candidates: list[str] = []
    for cand_toks, sym in token_entries:
        if not cand_toks or len(cand_toks) != len(in_toks) or cand_toks[0] != in_toks[0]:
            continue
        if all(
            lt == st or (len(st) >= 3 and lt.startswith(st)) or (len(lt) >= 3 and st.startswith(lt))
            for st, lt in zip(in_toks, cand_toks)
        ):
            candidates.append(sym)
    unique_cands = sorted(set(candidates))
    if len(unique_cands) == 1:
        return unique_cands[0]
    return _default_canonical_equity_symbol(raw_name)


def _match_existing_mf(raw_name: str, mf_exact_map: dict[str, dict[str, str]]) -> dict[str, str] | None:
    key = _normalize_mf_key(raw_name)
    if not key:
        return None
    if key in mf_exact_map:
        return mf_exact_map[key]
    key_toks = set(key.split())
    key_plan = "direct" if "direct" in key_toks else ("regular" if "regular" in key_toks else "")
    key_opt = "idcw" if (key_toks & {"idcw", "dividend", "div"}) else ("growth" if "growth" in key_toks else "")
    # Unique prefix match only when plan/option markers don't conflict
    hits = []
    for k, val in mf_exact_map.items():
        if not (k.startswith(key) or key.startswith(k)):
            continue
        kt = set(k.split())
        k_plan = "direct" if "direct" in kt else ("regular" if "regular" in kt else "")
        k_opt = "idcw" if (kt & {"idcw", "dividend", "div"}) else ("growth" if "growth" in kt else "")
        if (key_plan and k_plan and key_plan != k_plan) or (key_opt and k_opt and key_opt != k_opt):
            continue
        hits.append(val)
    unique_names = {h["scheme_name"] for h in hits}
    if len(unique_names) == 1:
        return hits[0]
    return None


def _is_total_or_subheader(first_cell: str) -> bool:
    low = (first_cell or "").strip().lower()
    return low in {"", "total", "grand total", "sub total", "subtotal", "short term", "long term", "intraday"}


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
    bonus_count = 0
    split_count = 0
    off_market_count = 0
    if hdr_idx is not None:
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            dt = _iso_date(_cell_at(r, col, "transaction date"))
            company = _cell_str(_cell_at(r, col, "company name"))
            if not dt or not re.match(r"^\d{4}-\d{2}-\d{2}$", dt) or not company or _is_total_or_subheader(company):
                continue
            remarks = _cell_str(_cell_at(r, col, "remarks"))
            rem_low = remarks.lower()
            raw_type_cell = _cell_at(r, col, "type")
            raw_side = normalize_side(raw_type_cell) or _cell_str(raw_type_cell).upper()
            qty = abs(_num(_cell_at(r, col, "quantity")))
            price = abs(_num(_cell_at(r, col, "price")))
            taxes = abs(_num(_cell_at(r, col, "tax/charges")))
            brok = abs(_num(_cell_at(r, col, "brokerage")))
            extra_data: dict[str, Any] = {}
            if remarks:
                extra_data["remarks"] = remarks

            if "bonus" in rem_low:
                side = "BONUS"
                price = 0.0
                amount = 0.0
                extra_data["corp_action"] = "BONUS"
                bonus_count += 1
            elif "split" in rem_low:
                side = "SPLIT"
                price = 0.0
                amount = 0.0
                extra_data["corp_action"] = "SPLIT"
                split_count += 1
            else:
                if raw_side not in {"BUY", "SELL", "DIVIDEND", "BONUS", "SPLIT"}:
                    continue
                side = raw_side
                amount = round(qty * price, 2)
                if "offmarket" in rem_low or "off-market" in rem_low or "off market" in rem_low:
                    extra_data["transfer_type"] = "OFF_MARKET"
                    off_market_count += 1

            records.append(
                {
                    "trade_date": dt,
                    "symbol": company,
                    "exchange": _cell_str(_cell_at(r, col, "exchange")).upper() or "NSE",
                    "asset_type": "EQUITY",
                    "side": side,
                    "quantity": qty,
                    "price": round(price, 4),
                    "amount": amount,
                    "fees": round(taxes + brok, 2),
                    "remarks": remarks,
                    "extra_data": extra_data,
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
            "bonus_count": bonus_count,
            "split_count": split_count,
            "off_market_count": off_market_count,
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
            dt = _iso_date(_cell_at(r, col, "transaction date"))
            scheme = _cell_str(_cell_at(r, col, "scheme name"))
            if not dt or not re.match(r"^\d{4}-\d{2}-\d{2}$", dt) or not scheme:
                continue
            raw_side = normalize_side(_cell_at(r, col, "type"))
            if raw_side not in {"BUY", "SELL", "DIVIDEND", "BONUS", "SPLIT"}:
                continue
            side = raw_side
            qty = abs(_num(_cell_at(r, col, "quantity")))
            price = abs(_num(_cell_at(r, col, "price")))
            remarks = _cell_str(_cell_at(r, col, "remarks"))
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
                    "remarks": remarks,
                    "extra_data": {"remarks": remarks} if remarks else {},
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
            dt = _iso_date(_cell_at(r, col, "record date"))
            company = _cell_str(_cell_at(r, col, "company name"))
            if not dt or not re.match(r"^\d{4}-\d{2}-\d{2}$", dt) or not company or company.lower() in {"total", "grand total"}:
                continue
            qty = abs(_num(_cell_at(r, col, "quantity")))
            dps = abs(_num(_cell_at(r, col, "dividend per share")))
            total_div = abs(_num(_cell_at(r, col, "total dividend")))
            div_type = _cell_str(_cell_at(r, col, "type"))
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
                    "dividend_type": div_type,
                    "extra_data": {"dividend_type": div_type} if div_type else {},
                }
            )
    dates = sorted(r["trade_date"] for r in records if r["trade_date"])
    by_fy: dict[str, float] = defaultdict(float)
    for r in records:
        fy = _indian_fy_for_iso_date(r["trade_date"])
        if fy:
            by_fy[fy] += r["amount"]
    return {
        "kind": "dividend_report",
        "client_code": client_code,
        "summary": {
            "row_count": len(records),
            "date_from": dates[0] if dates else "",
            "date_to": dates[-1] if dates else "",
            "total_dividend": round(sum(r["amount"] for r in records), 2),
            "report_summary_dividend": round(summary.get("Dividend", 0.0), 2),
            "by_fy": {k: round(v, 2) for k, v in sorted(by_fy.items())},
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
    settled_count = 0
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
        raw_side_s = _cell_str(r[col["type"]]).lower() if "type" in col and col["type"] < len(r) else ""
        if "settled" in raw_side_s:
            settled_count += 1
            side = "SELL" if "sell" in raw_side_s else "BUY"
        else:
            side = (normalize_side(raw_side_s) if raw_side_s else "") or ""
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
            "settled_count": settled_count,
            "buy_value": round(buy_value, 2),
            "sell_value": round(sell_value, 2),
            "total_tax_charges": round(total_charges, 2),
            "total_brokerage": round(total_brokerage, 2),
            "turnover_note": "Gross contract volume (NOT Sec 44AB tax-audit turnover).",
        },
        "records": [],  # Option 1: intentionally empty
    }


def _parse_fno_portfolio_summary(ws: Any) -> dict[str, Any]:
    rows = list(ws.iter_rows(values_only=True))
    client_code = _extract_client_code(rows)
    hdr_idx = _find_header_row(rows, ("company name", "quantity", "avg price"))
    summary = _read_kv_pairs_before(rows, hdr_idx or 15)
    pos_count = 0
    long_pos = 0
    short_pos = 0
    if hdr_idx is not None:
        headers = [_cell_str(c).lower() for c in rows[hdr_idx]]
        col = {h: i for i, h in enumerate(headers) if h}
        qty_i = col.get("quantity", 1)
        for r in rows[hdr_idx + 1 :]:
            if _is_footer_row(list(r)):
                continue
            name = _cell_str(r[0]) if r else ""
            if not name or _is_total_or_subheader(name):
                continue
            pos_count += 1
            q = _num(r[qty_i]) if qty_i < len(r) else 0.0
            if q < 0:
                short_pos += 1
            else:
                long_pos += 1
    return {
        "kind": "fno_portfolio",
        "client_code": client_code,
        "summary": {
            "open_positions": pos_count,
            "long_positions": long_pos,
            "short_positions": short_pos,
            "gross_buy_exposure": round(summary.get("Buy value", 0.0), 2),
            "gross_sell_exposure": round(summary.get("Sell value", 0.0), 2),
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
    """Stream a single TaxReport sheet, extracting official summary/charges + exact row count."""
    head_rows: list[tuple[Any, ...]] = []
    hdr_idx: int | None = None
    no_data = False
    data_rows = 0
    mf_stcg = 0.0
    mf_ltcg = 0.0
    is_mf_sheet = sheet_name.strip().lower() == "mutualfund"

    st_col_idx: int | None = None
    lt_col_idx: int | None = None

    def _is_data_row(r: tuple[Any, ...]) -> bool:
        if not r or _is_footer_row(list(r)):
            return False
        first = _cell_str(r[0])
        if _is_total_or_subheader(first) or "total" in first.lower():
            return False
        # Skip sub-row header labels like "Short Term | Long Term" shifted into col 6/7
        non_empty = [_cell_str(c).lower() for c in r if c is not None and _cell_str(c) != ""]
        if non_empty and all(x in {"short term", "long term", "intraday"} for x in non_empty):
            return False
        return True

    def _accum_mf_row(r: tuple[Any, ...]) -> None:
        nonlocal mf_stcg, mf_ltcg
        if not is_mf_sheet:
            return
        si = st_col_idx if st_col_idx is not None else 6
        li = lt_col_idx if lt_col_idx is not None else 7
        if si < len(r):
            mf_stcg += _num(r[si])
        if li < len(r):
            mf_ltcg += _num(r[li])

    for i, r in enumerate(ws.iter_rows(values_only=True)):
        if hdr_idx is None and i < 100:
            head_rows.append(r)
            joined = " ".join(_cell_str(c).lower() for c in r if c is not None)
            if "no data found" in joined:
                no_data = True
            if any(tok in joined for tok in ("script name", "scheme name", "company", "charge description")):
                if any(k in joined for k in ("buy value", "market price", "debit")):
                    hdr_idx = i
        elif hdr_idx is not None:
            # Capture sub-header row defining dynamic Short Term / Long Term column indices
            if is_mf_sheet and st_col_idx is None and i == hdr_idx + 1:
                for ci, cell in enumerate(r):
                    cl = _cell_str(cell).lower()
                    if cl == "short term":
                        st_col_idx = ci
                    elif cl == "long term":
                        lt_col_idx = ci
                if st_col_idx is not None or lt_col_idx is not None:
                    continue
            if _is_data_row(r):
                data_rows += 1
                _accum_mf_row(r)

    client_code = _extract_client_code(head_rows)
    head_text = " ".join(_cell_str(c) for r in head_rows[:12] for c in r if c is not None)
    fy = _infer_fy_from_text(head_text)
    if no_data or hdr_idx is None:
        return client_code, fy, {"row_count": 0, "no_data": no_data}

    # Split top block into Turnover / Summary / Charges & Taxes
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

    total_charges = round(sum(charges.values()), 2)
    stt_ctt = round(
        sum(v for k, v in charges.items() if any(tok in k.lower() for tok in ("stt", "ctt"))),
        2,
    )
    other_charges = round(
        sum(v for k, v in charges.items() if "other" in k.lower()),
        2,
    )

    realized_key = next((k for k in summary if "realized gain" in k.lower()), None)
    net_key = next((k for k in summary if "net gain" in k.lower()), None)
    reconciliation_ok: bool | None = None
    reconciliation_diff = 0.0
    if realized_key is not None and net_key is not None:
        reconciliation_diff = round((summary[realized_key] - total_charges) - summary[net_key], 2)
        reconciliation_ok = abs(reconciliation_diff) <= 2.0

    info: dict[str, Any] = {
        "row_count": data_rows,
        "turnover": turnover,
        "summary": summary,
        "charges": charges,
        "total_charges": total_charges,
        "stt_ctt_total": stt_ctt,
        "other_charges": other_charges,
        "reconciliation_ok": reconciliation_ok,
        "reconciliation_diff": reconciliation_diff,
    }
    if is_mf_sheet:
        info["mf_stcg"] = round(mf_stcg, 2)
        info["mf_ltcg"] = round(mf_ltcg, 2)
        if realized_key is not None:
            mf_diff = round((mf_stcg + mf_ltcg) - summary[realized_key], 2)
            info["reconciliation_diff"] = mf_diff
            info["reconciliation_ok"] = abs(mf_diff) <= 2.0
    if sheet_name.strip().lower() == "commodity" and net_key and "without stt" in net_key.lower() and stt_ctt > 0:
        info["label_note"] = (
            "5paisa labels Commodity net P&L '(Without STT)' even though CTT/STT "
            f"(₹{stt_ctt:,.2f}) IS deducted; valid business expense u/s 36(1)(xv)."
        )
    return client_code, fy, info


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
    mf_info = sheets_out.get("MutualFund", {})
    mf_s = mf_info.get("summary", {})
    der_chg = sheets_out.get("Derivatives", {}).get("total_charges", 0.0)
    com_chg = sheets_out.get("Commodity", {}).get("total_charges", 0.0)

    # Exact tax_profiles patch matching core/tax.py (fno_comm_charges is subtracted in core/tax.py)
    tax_profile_patch = {
        "fy": fy or "unknown",
        "stcg_equity": round(eq_s.get("Short Term Gain/Loss", 0.0), 2),
        "ltcg_equity": round(eq_s.get("Long Term Gain/Loss", 0.0), 2),
        "mf_stcg": round(float(mf_info.get("mf_stcg", 0.0)), 2),
        "mf_ltcg": round(float(mf_info.get("mf_ltcg", 0.0)), 2),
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
            long_pos = 0
            short_pos = 0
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
                        qty = _num(row[1])
                        if qty < 0:
                            short_pos += 1
                        else:
                            long_pos += 1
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
                "long_positions": long_pos,
                "short_positions": short_pos,
                "gross_investment": round(tot_inv, 2),
                "gross_current_value": round(cur_val, 2),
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

_COMMODITY_PREFIXES = (
    "CRUDEOIL", "NATURALGAS", "GOLD", "SILVER", "COPPER", "ZINC",
    "ALUMINIUM", "LEAD", "NICKEL", "MENTHAOIL", "COTTON",
)


def _sniff_portfolioreport_is_fno(ws: Any) -> bool:
    """Detect F&O vs Equity PortfolioReport from contract notation if filename is renamed."""
    for i, r in enumerate(ws.iter_rows(values_only=True)):
        if i > 25:
            break
        first = _cell_str(r[0]) if r else ""
        if "~O:" in first or "~F:" in first or re.search(r":(CE|PE):\d+", first):
            return True
    return False


def _sniff_transactionreport_kind(ws: Any, lower_filename: str) -> str:
    """Classify a 5paisa TransactionReport sheet by filename first, then column headers/values."""
    if "derivatives" in lower_filename or "fno" in lower_filename:
        return "derivatives_tx"
    if "commodity" in lower_filename:
        return "commodity_tx"
    if "mutualfund" in lower_filename or "mf_" in lower_filename:
        return "mf_transactions"
    if "equity" in lower_filename:
        return "equity_transactions"

    # Content-based fallback (works even if user renamed the file)
    saw_contract = False
    sample_contracts: list[str] = []
    for i, r in enumerate(ws.iter_rows(values_only=True)):
        if i > 20:
            break
        joined = " ".join(_cell_str(c).lower() for c in r if c is not None)
        if "scheme name" in joined and "transaction date" in joined:
            return "mf_transactions"
        if "contract" in joined and "expiry date" in joined:
            saw_contract = True
            continue
        if saw_contract and r and len(r) > 1:
            sample_contracts.append(_cell_str(r[1]).upper())
        if "company name" in joined and "exchange" in joined:
            return "equity_transactions"
    if saw_contract:
        if any(any(c.startswith(pfx) for pfx in _COMMODITY_PREFIXES) for c in sample_contracts):
            return "commodity_tx"
        return "derivatives_tx"
    return "equity_transactions"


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
            # Check if password-protected holding statement or commodity PDF by content
            try:
                with pdfplumber.open(path, password=pdf_password or "") as pdf:
                    pages = len(pdf.pages)
                    first_txt = (pdf.pages[0].extract_text() or "").lower() if pages else ""
                if "commodity portfolio" in first_txt:
                    res = _parse_commodity_portfolio_pdf(path, password=pdf_password)
                else:
                    res = {
                        "kind": "holding_statement_pdf",
                        "client_code": "",
                        "summary": {"pages": pages, "note": "Skipped (not a Commodity Portfolio report)"},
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

    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        res = {
            "kind": "unreadable_workbook",
            "client_code": "",
            "summary": {"error": f"{type(exc).__name__}: {exc}"},
            "records": [],
        }
        res.update({"filename": path.name, "size_kb": size_kb, "md5": md5})
        return res
    try:
        sheet_map = {s.lower(): s for s in wb.sheetnames}
        sheet_names = list(sheet_map.keys())
        if set(("equity", "derivatives", "commodity", "holdings", "charges")).issubset(sheet_names):
            res = _parse_tax_report_summary(wb)
        elif set(("equity", "derivatives", "commodity", "mutualfunds")).issubset(sheet_names):
            res = _parse_booked_pnl_summary(wb)
        elif "chargesreport" in sheet_map:
            res = _parse_charges_report_summary(wb[sheet_map["chargesreport"]])
        elif "ledgerreport" in sheet_map:
            res = _parse_ledger_report_summary(wb[sheet_map["ledgerreport"]])
        elif "dividendreport" in sheet_map:
            res = _parse_dividend_report(wb[sheet_map["dividendreport"]])
        elif "mf portfolio" in sheet_map:
            res = _parse_mf_portfolio(wb[sheet_map["mf portfolio"]])
        elif "portfolioreport" in sheet_map:
            ws = wb[sheet_map["portfolioreport"]]
            if "fno" in lower or "derivative" in lower or _sniff_portfolioreport_is_fno(ws):
                res = _parse_fno_portfolio_summary(ws)
            else:
                res = _parse_equity_portfolio(ws)
        elif "transactionreport" in sheet_map:
            ws = wb[sheet_map["transactionreport"]]
            tx_kind = _sniff_transactionreport_kind(ws, lower)
            if tx_kind in {"derivatives_tx", "commodity_tx"}:
                res = _parse_derivative_or_commodity_tx_summary(ws, tx_kind)
            elif tx_kind == "mf_transactions":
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


def _is_cams_cas_candidate(filename: str, raw_bytes: bytes) -> bool:
    """Heuristic check for CAMS / KFintech CAS exports."""
    lower = filename.lower()
    if any(k in lower for k in ("cams", "kfintech", "kfin", "cas")):
        return True
    if lower.endswith(".pdf"):
        try:
            with pdfplumber.open(io.BytesIO(raw_bytes)) as pdf:
                if pdf.pages:
                    txt = (pdf.pages[0].extract_text() or "").lower()
                    if any(k in txt for k in ("consolidated account statement", "cams", "kfintech", "folio no")):
                        return True
        except Exception:
            return False
    return False


def _finalize_batch_result(
    source_label: str,
    files_scanned: int,
    parsed_reports: list[dict[str, Any]],
    duplicates_skipped: list[dict[str, str]],
    warnings: list[str],
    client_code_filter: str = "",
) -> dict[str, Any]:
    """Assemble FY-keyed tax_profiles patches, reconciliations, and domain warnings."""
    tax_patches_by_fy: dict[str, dict[str, Any]] = {}
    client_codes: set[str] = set()
    charges_rep: dict[str, Any] | None = None
    charges_reconciliation: dict[str, Any] | None = None

    for rep in parsed_reports:
        cc = str(rep.get("client_code") or "").strip()
        if cc:
            client_codes.add(cc)
        kind = rep["kind"]
        if kind == "tax_report":
            fy = rep.get("fy") or "unknown"
            tax_patches_by_fy[fy] = dict(rep["summary"]["tax_profile_patch"])
            for sn, info in (rep["summary"].get("sheets") or {}).items():
                if info.get("reconciliation_ok") is False:
                    warnings.append(
                        f"{rep['filename']} [{sn}]: Realized - Charges vs Net differs by "
                        f"₹{info.get('reconciliation_diff', 0.0):,.2f}."
                    )
                if info.get("label_note"):
                    warnings.append(f"{rep['filename']} [{sn}]: {info['label_note']}")
            mf_info = (rep["summary"].get("sheets") or {}).get("MutualFund") or {}
            if float(mf_info.get("mf_stcg") or 0.0) != 0.0 or float(mf_info.get("mf_ltcg") or 0.0) != 0.0:
                warnings.append(
                    f"FY {fy} MF realized gain (ST ₹{mf_info.get('mf_stcg', 0):,.2f} / "
                    f"LT ₹{mf_info.get('mf_ltcg', 0):,.2f}) maps to mf_stcg/mf_ltcg; "
                    "move any post-Apr 2023 debt/international MF gains to other_cg_slab."
                )
        elif kind == "charges_report":
            charges_rep = rep
        elif kind == "equity_transactions":
            s = rep.get("summary") or {}
            extras = []
            if s.get("bonus_count"):
                extras.append(f"{s['bonus_count']} BONUS")
            if s.get("split_count"):
                extras.append(f"{s['split_count']} SPLIT")
            if s.get("off_market_count"):
                extras.append(f"{s['off_market_count']} off-market transfer(s)")
            if extras:
                warnings.append(
                    f"{rep['filename']}: Classified {', '.join(extras)} cleanly (not regular BUY/SELL)."
                )

    # Group DividendReport payouts per Indian FY (Apr-Mar), never dump multi-FY into date_to
    for rep in parsed_reports:
        if rep["kind"] == "dividend_report":
            by_fy = rep["summary"].get("by_fy") or {}
            for div_fy, div_amt in by_fy.items():
                if div_fy not in tax_patches_by_fy:
                    tax_patches_by_fy[div_fy] = {"fy": div_fy}
                tax_patches_by_fy[div_fy]["dividend_income"] = round(float(div_amt), 2)

    # Reconcile Charges_Report against matching FY TaxReport Other Charges (double-count guard)
    if charges_rep is not None:
        c_fy = _indian_fy_for_iso_date(str(charges_rep["summary"].get("date_to") or ""))
        matching_tax = next(
            (r for r in parsed_reports if r["kind"] == "tax_report" and r.get("fy") == c_fy),
            None,
        )
        if matching_tax is not None:
            sheets = matching_tax["summary"].get("sheets") or {}
            tax_other = round(
                float(sheets.get("Equity", {}).get("other_charges", 0.0))
                + float(sheets.get("Derivatives", {}).get("other_charges", 0.0)),
                2,
            )
            chg_net = round(float(charges_rep["summary"].get("net_charges", 0.0)), 2)
            diff = round(chg_net - tax_other, 2)
            charges_reconciliation = {
                "fy": c_fy,
                "charges_report_net": chg_net,
                "tax_report_other_charges": tax_other,
                "diff": diff,
                "ok": abs(diff) <= 1.0,
            }
            if abs(diff) <= 1.0:
                warnings.append(
                    f"Charges_Report (₹{chg_net:,.2f}) reconciles with FY {c_fy} TaxReport "
                    "'Other Charges' (already included — not double-counted)."
                )
            else:
                warnings.append(
                    f"Charges_Report (₹{chg_net:,.2f}) vs FY {c_fy} TaxReport Other Charges "
                    f"(₹{tax_other:,.2f}) diff=₹{diff:,.2f}."
                )

    sorted_codes = sorted(client_codes)
    if len(sorted_codes) > 1:
        warnings.append(
            f"Multiple client codes detected in one batch ({', '.join(sorted_codes)}). "
            "Upload one owner/client code at a time."
        )

    return {
        "folder": source_label,
        "client_code_filter": client_code_filter,
        "client_codes": sorted_codes,
        "files_scanned": files_scanned,
        "unique_reports": len(parsed_reports),
        "duplicates_skipped": duplicates_skipped,
        "warnings": warnings,
        "charges_reconciliation": charges_reconciliation,
        "tax_patches_by_fy": tax_patches_by_fy,
        "reports": parsed_reports,
    }


def _dedup_and_append(
    rep: dict[str, Any],
    seen_tax_sig: dict[str, str],
    seen_booked_sig: dict[str, str],
    parsed_reports: list[dict[str, Any]],
    duplicates_skipped: list[dict[str, str]],
    warnings: list[str],
) -> None:
    kind = rep["kind"]
    fname = rep.get("filename", "")
    if kind == "tax_report":
        patch = rep["summary"].get("tax_profile_patch", {})
        sig = f"{rep.get('fy')}|{patch}"
        if sig in seen_tax_sig:
            duplicates_skipped.append(
                {"file": fname, "duplicate_of": seen_tax_sig[sig], "reason": f"identical FY {rep.get('fy')} summary"}
            )
            return
        seen_tax_sig[sig] = fname
    elif kind == "booked_pnl":
        sig = f"{rep.get('fy')}|{rep['summary'].get('segments')}"
        if sig in seen_booked_sig:
            duplicates_skipped.append(
                {"file": fname, "duplicate_of": seen_booked_sig[sig], "reason": "identical BookedPnl summary"}
            )
            return
        seen_booked_sig[sig] = fname
    elif kind in {"holding_statement_pdf_locked", "holding_statement_pdf", "pdf_error", "unknown"}:
        warnings.append(f"{fname}: {rep['summary'].get('note') or rep['summary'].get('error') or kind}")
    parsed_reports.append(rep)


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
        _dedup_and_append(rep, seen_tax_sig, seen_booked_sig, parsed_reports, duplicates_skipped, warnings)

    return _finalize_batch_result(
        source_label=str(folder),
        files_scanned=len(candidates),
        parsed_reports=parsed_reports,
        duplicates_skipped=duplicates_skipped,
        warnings=warnings,
        client_code_filter=client_code_filter or "",
    )


def parse_smart_upload_batch(
    files: list[tuple[str, bytes]],
    pdf_password: str | None = None,
) -> dict[str, Any]:
    """Auto-detect and parse any uploaded batch of broker, 5paisa, CAMS CAS, CSV/XLSX/PDF files.

    Processes files one at a time using temporary disk files where needed (for streaming
    openpyxl read-only and pdfplumber) so large F&O/Commodity exports stay lightweight.
    """
    from ingestion.cams_cas import parse_cams_cas
    from ingestion.fivepaisa import parse_fivepaisa_file

    seen_md5: dict[str, str] = {}
    seen_tax_sig: dict[str, str] = {}
    seen_booked_sig: dict[str, str] = {}
    parsed_reports: list[dict[str, Any]] = []
    duplicates_skipped: list[dict[str, str]] = []
    warnings: list[str] = []

    with tempfile.TemporaryDirectory(prefix="smart_upload_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, (filename, raw_bytes) in enumerate(files):
            md5 = hashlib.md5(raw_bytes).hexdigest()
            if md5 in seen_md5:
                duplicates_skipped.append({"file": filename, "duplicate_of": seen_md5[md5], "reason": "identical bytes"})
                continue
            seen_md5[md5] = filename

            ext = Path(filename).suffix.lower()
            size_kb = round(len(raw_bytes) / 1024.0, 1)
            rep: dict[str, Any] | None = None

            # 1. Try 5paisa suite classifier for .xlsx / .pdf
            if ext in {".xlsx", ".pdf"}:
                tmp_path = tmp_root / f"{idx}_{Path(filename).name}"
                tmp_path.write_bytes(raw_bytes)
                candidate = parse_fivepaisa_report_file(tmp_path, pdf_password=pdf_password)
                candidate["filename"] = filename
                candidate["md5"] = md5
                candidate["size_kb"] = size_kb
                if candidate["kind"] not in {"unknown", "holding_statement_pdf"}:
                    if candidate["kind"] == "holding_statement_pdf_locked" and _is_cams_cas_candidate(filename, raw_bytes):
                        # Try casparser on password-protected CAMS CAS PDFs before giving up
                        rep = None
                    else:
                        rep = candidate

            # 2. Fallback: CAMS / KFintech CAS detector
            if rep is None and ext in {".pdf", ".xlsx", ".xls", ".csv"} and _is_cams_cas_candidate(filename, raw_bytes):
                try:
                    cas = parse_cams_cas(raw_bytes, filename=filename, password=pdf_password or "")
                    mf_h = cas.get("mf_holdings") or []
                    mf_tx = cas.get("mf_transactions") or []
                    if mf_h or mf_tx:
                        rep = {
                            "kind": "cams_cas",
                            "filename": filename,
                            "size_kb": size_kb,
                            "md5": md5,
                            "client_code": "",
                            "summary": {
                                "mf_holdings_count": len(mf_h),
                                "mf_transactions_count": len(mf_tx),
                                "warnings": cas.get("warnings") or [],
                            },
                            "records": [],
                            "_raw_bytes": raw_bytes,
                        }
                except Exception as exc:
                    warnings.append(f"{filename}: CAS parse failed ({exc})")

            # 3. Fallback: generic broker tradebook / holdings (CSV, XLS, XLSX, PDF)
            if rep is None and ext in {".csv", ".xlsx", ".xls", ".pdf"}:
                try:
                    gen = parse_fivepaisa_file(raw_bytes, filename=filename, kind="auto")
                    recs = gen.get("records") or []
                    if recs:
                        rep = {
                            "kind": f"generic_{gen['kind']}",
                            "filename": filename,
                            "size_kb": size_kb,
                            "md5": md5,
                            "client_code": "",
                            "summary": {
                                "detected_kind": gen["kind"],
                                "row_count": len(recs),
                                "extra_columns": gen.get("extra_columns") or [],
                                "warnings": gen.get("warnings") or [],
                            },
                            "records": recs,
                            "_raw_bytes": raw_bytes,
                        }
                except Exception as exc:
                    warnings.append(f"{filename}: Unrecognized format ({exc})")

            if rep is None:
                rep = {
                    "kind": "unknown",
                    "filename": filename,
                    "size_kb": size_kb,
                    "md5": md5,
                    "client_code": "",
                    "summary": {"note": "Could not auto-recognize file format"},
                    "records": [],
                }

            _dedup_and_append(rep, seen_tax_sig, seen_booked_sig, parsed_reports, duplicates_skipped, warnings)

    return _finalize_batch_result(
        source_label="streamlit_upload",
        files_scanned=len(files),
        parsed_reports=parsed_reports,
        duplicates_skipped=duplicates_skipped,
        warnings=warnings,
    )


def _resolve_target_account(
    owner: str,
    broker: str,
    client_code: str,
    db_path: Path,
) -> dict[str, Any]:
    """Reuse an existing owner+broker account instead of spawning a duplicate like '5paisa (1234)'."""
    from core.db import get_connection, get_or_create_account, list_accounts

    owner_l = owner.strip().lower()
    broker_l = (broker or "5paisa").strip().lower()
    code_clean = client_code.strip()

    existing = [
        a for a in list_accounts(db_path=db_path)
        if str(a.get("owner") or "").strip().lower() == owner_l
        and str(a.get("broker") or "").strip().lower() == broker_l
    ]
    if code_clean:
        exact = [a for a in existing if str(a.get("account_code") or "").strip() == code_clean]
        if exact:
            return exact[0]
        # Single existing account with blank account_code (e.g. 'Abhishek - 5paisa') -> reuse & backfill
        blank = [a for a in existing if not str(a.get("account_code") or "").strip()]
        if len(existing) == 1 and len(blank) == 1:
            acct = blank[0]
            with get_connection(db_path) as conn:
                conn.execute(
                    "UPDATE accounts SET account_code = ? WHERE id = ?",
                    (code_clean, int(acct["id"])),
                )
            acct["account_code"] = code_clean
            return acct
    elif len(existing) == 1:
        return existing[0]

    # Default naming matches DB convention: "{Owner} - {Broker}"
    return get_or_create_account(
        owner=owner,
        broker=broker or "5paisa",
        account_name=None,
        account_code=code_clean,
        db_path=db_path,
    )


def apply_smart_upload_batch(
    result: dict[str, Any],
    owner: str,
    db_path: Path,
    broker: str = "5paisa",
    client_code: str = "",
    pdf_password: str | None = None,
    replace_holdings: bool = False,
    replace_mf: bool = False,
    rebuild_holdings: bool = True,
) -> dict[str, Any]:
    """Persist core full-row records + summary-only tax patches into SQLite.

    Never writes raw F&O/Commodity/Charges/Ledger rows into `transactions`.
    """
    from core.db import (
        get_symbol_aliases,
        get_tax_profile,
        init_db,
        insert_transactions,
        query_holdings,
        query_mf_holdings,
        rebuild_holdings_from_transactions,
        upsert_holdings,
        upsert_mf_holdings,
        upsert_tax_profile,
    )
    from core.tax import default_tax_profile, merge_dividend_income
    from ingestion.cams_cas import import_cams_cas
    from ingestion.fivepaisa import import_fivepaisa_file

    init_db(db_path)

    # Guard against mixing two different client codes / owners in one batch
    batch_codes = sorted(
        {str(r.get("client_code") or "").strip() for r in (result.get("reports") or []) if str(r.get("client_code") or "").strip()}
    )
    if len(batch_codes) > 1 and not client_code.strip():
        raise ValueError(
            f"Multiple client codes found in batch ({', '.join(batch_codes)}). "
            "Upload one account's files at a time."
        )

    detected_code = client_code.strip() or (batch_codes[0] if batch_codes else "")
    account = _resolve_target_account(owner=owner, broker=broker or "5paisa", client_code=detected_code, db_path=db_path)
    acct_id = int(account["id"])
    today_iso = datetime.now().strftime("%Y-%m-%d")

    # Build canonical equity symbol map from existing DB holdings + aliases + current batch portfolio
    eq_exact_map: dict[str, str] = {}
    eq_token_entries: list[tuple[list[str], str]] = []

    def _register_eq(name: str, canonical: str) -> None:
        key = _normalize_company_key(name)
        toks = _normalize_company_tokens(name)
        if key and key not in eq_exact_map:
            eq_exact_map[key] = canonical
        if toks:
            eq_token_entries.append((toks, canonical))

    existing_eq_by_sym: dict[str, dict[str, Any]] = {}
    for h in query_holdings(account_id=acct_id, db_path=db_path):
        sym = str(h.get("symbol") or "").strip().upper()
        if sym:
            existing_eq_by_sym[sym] = h
            _register_eq(sym, sym)
            if h.get("company_name"):
                _register_eq(str(h["company_name"]), sym)
    for alias in get_symbol_aliases(db_path=db_path).values():
        raw_sym = str(alias.get("raw_symbol") or "").strip().upper()
        if raw_sym and alias.get("company_name"):
            _register_eq(str(alias["company_name"]), raw_sym)
    for rep in result.get("reports") or []:
        if rep["kind"] == "equity_portfolio":
            for r in rep.get("records") or []:
                canon = _match_canonical_equity_symbol(r["company_name"], eq_exact_map, eq_token_entries)
                _register_eq(r["company_name"], canon)

    # Build canonical MF map from existing DB mf_holdings + current batch mf_portfolio
    mf_exact_map: dict[str, dict[str, str]] = {}
    default_folio = f"{(broker or '5paisa').lower()}-{detected_code}" if detected_code else f"{(broker or '5paisa').lower()}"
    for mf in query_mf_holdings(account_id=acct_id, db_path=db_path):
        s_name = str(mf.get("scheme_name") or "").strip()
        folio = str(mf.get("folio_number") or "").strip()
        k = _normalize_mf_key(s_name)
        if k and k not in mf_exact_map:
            mf_exact_map[k] = {"folio_number": folio, "scheme_name": s_name}
    for rep in result.get("reports") or []:
        if rep["kind"] == "mf_portfolio":
            for r in rep.get("records") or []:
                s_name = str(r["scheme_name"]).strip()
                k = _normalize_mf_key(s_name)
                if k and k not in mf_exact_map:
                    mf_exact_map[k] = {"folio_number": default_folio, "scheme_name": s_name}

    actions: list[str] = []
    touched_equity_tx = False
    replaced_eq_once = False
    replaced_mf_once = False

    for rep in result.get("reports") or []:
        kind = rep["kind"]
        fname = rep.get("filename", "")
        recs = rep.get("records") or []

        if kind == "equity_portfolio" and recs:
            rows = []
            for r in recs:
                sym = _match_canonical_equity_symbol(r["company_name"], eq_exact_map, eq_token_entries)
                prev_h = existing_eq_by_sym.get(sym, {})
                # Preserve existing asset_type (e.g., SGB/SIF) and extra_data (e.g., manual_ltp) to avoid duplicate rows
                rows.append(
                    {
                        "symbol": sym,
                        "company_name": r["company_name"],
                        "exchange": r["exchange"],
                        "asset_type": str(prev_h.get("asset_type") or "EQUITY"),
                        "quantity": r["quantity"],
                        "avg_price": r["avg_price"],
                        "invested_value": r["invested_value"],
                        "as_of_date": today_iso,
                        "extra_data": prev_h.get("extra_data") if isinstance(prev_h.get("extra_data"), dict) else {},
                    }
                )
            out = upsert_holdings(
                acct_id,
                rows,
                replace_account_holdings=(replace_holdings and not replaced_eq_once),
                source="fivepaisa_suite",
                filename=fname,
                db_path=db_path,
            )
            replaced_eq_once = True
            actions.append(f"{fname}: upserted {out.get('upserted', len(rows))} equity holdings")

        elif kind == "mf_portfolio" and recs:
            rows = []
            for r in recs:
                matched = _match_existing_mf(r["scheme_name"], mf_exact_map)
                rows.append(
                    {
                        "folio_number": matched["folio_number"] if matched else default_folio,
                        "scheme_name": matched["scheme_name"] if matched else r["scheme_name"],
                        "units": r["units"],
                        "avg_nav": r["avg_nav"],
                        "invested_value": r["invested_value"],
                        "as_of_date": today_iso,
                    }
                )
            out = upsert_mf_holdings(
                acct_id,
                rows,
                replace_account_mf=(replace_mf and not replaced_mf_once),
                source="fivepaisa_suite",
                filename=fname,
                db_path=db_path,
            )
            replaced_mf_once = True
            actions.append(f"{fname}: upserted {out.get('upserted', len(rows))} MF holdings")

        elif kind in {"equity_transactions", "mf_transactions", "dividend_report"} and recs:
            rows = []
            for r in recs:
                if kind == "mf_transactions":
                    matched_mf = _match_existing_mf(r["symbol"], mf_exact_map)
                    canon_sym = matched_mf["scheme_name"] if matched_mf else r["symbol"]
                else:
                    canon_sym = _match_canonical_equity_symbol(r["symbol"], eq_exact_map, eq_token_entries)
                rows.append(
                    {
                        "trade_date": r["trade_date"],
                        "symbol": canon_sym,
                        "exchange": r["exchange"],
                        "asset_type": r["asset_type"],
                        "side": r["side"],
                        "quantity": r["quantity"],
                        "price": r["price"],
                        "amount": r["amount"],
                        "fees": r["fees"],
                        "extra_data": r.get("extra_data") or {},
                    }
                )
            out = insert_transactions(
                acct_id,
                rows,
                source=kind,
                filename=fname,
                db_path=db_path,
            )
            if kind == "equity_transactions" and out.get("inserted", 0) > 0:
                touched_equity_tx = True
            actions.append(
                f"{fname}: inserted {out.get('inserted', 0)} / skipped {out.get('skipped', 0)} ({kind})"
            )

        elif kind == "cams_cas" and rep.get("_raw_bytes"):
            out = import_cams_cas(
                rep["_raw_bytes"],
                filename=fname,
                owner=owner,
                password=pdf_password or "",
                replace_mf=replace_mf,
                db_path=db_path,
            )
            actions.append(f"{fname}: CAMS CAS upserted {out.get('upserted', 0)} MF holdings")

        elif kind in {"generic_transactions", "generic_holdings"} and rep.get("_raw_bytes"):
            g_kind = "transactions" if kind == "generic_transactions" else "holdings"
            out = import_fivepaisa_file(
                rep["_raw_bytes"],
                filename=fname,
                owner=owner,
                kind=g_kind,
                broker=broker or "5paisa",
                replace_holdings=replace_holdings,
                rebuild_holdings=rebuild_holdings,
                db_path=db_path,
            )
            if g_kind == "transactions":
                actions.append(
                    f"{fname}: inserted {out.get('inserted', 0)} / skipped {out.get('skipped', 0)} generic tx"
                )
            else:
                actions.append(f"{fname}: upserted {out.get('upserted', 0)} generic holdings")

        elif kind in {
            "tax_report", "booked_pnl", "derivatives_tx", "commodity_tx",
            "fno_portfolio", "commodity_portfolio_pdf", "charges_report", "ledger_report",
        }:
            actions.append(f"{fname}: summary only (0 raw rows written to transactions)")

    if touched_equity_tx and rebuild_holdings and not any(r["kind"] == "equity_portfolio" for r in result.get("reports") or []):
        rb = rebuild_holdings_from_transactions(acct_id, db_path=db_path)
        actions.append(f"Rebuilt {rb.get('upserted', 0)} equity holdings from transactions")

    # Merge summary-only tax profiles (preserving manual salary, challans, Meru invoices, etc.)
    tax_keys = (
        "stcg_equity", "ltcg_equity", "mf_stcg", "mf_ltcg", "intraday_pnl",
        "fno_pnl", "commodity_pnl", "fno_comm_charges", "mf_realized_gain_loss",
    )
    tax_updated_fys: list[str] = []
    for fy, patch in sorted((result.get("tax_patches_by_fy") or {}).items()):
        if not fy or fy == "unknown":
            continue
        merged = default_tax_profile(owner=owner, fy=fy)
        existing = get_tax_profile(owner=owner, fy=fy, db_path=db_path)
        if existing:
            merged.update(existing)
        for k in tax_keys:
            if k in patch:
                merged[k] = patch[k]
        div_note = ""
        if "dividend_income" in patch:
            div_note = " · " + merge_dividend_income(merged, patch["dividend_income"], source="5paisa")
        from core.tax import infer_report_as_of_date, sync_meru_settlement_baseline
        rep_as_of = ""
        for _rep in result.get("reports") or []:
            if _rep.get("kind") == "tax_report":
                cand = infer_report_as_of_date(str(_rep.get("filename") or ""))
                if cand and cand > rep_as_of:
                    rep_as_of = cand
        if rep_as_of:
            merged["fno_report_as_of"] = rep_as_of
        sync_meru_settlement_baseline(merged)
        merged["last_5paisa_file"] = f"smart_upload ({detected_code or broker}, {today_iso})"
        upsert_tax_profile(owner=owner, fy=fy, data=merged, db_path=db_path)
        tax_updated_fys.append(fy)
        actions.append(f"Merged FY {fy} tax summary into tax_profiles for {owner}{div_note}")

    return {
        "account": account,
        "actions": actions,
        "tax_updated_fys": tax_updated_fys,
        "duplicates_skipped": len(result.get("duplicates_skipped") or []),
        "warnings": list(result.get("warnings") or []),
    }
