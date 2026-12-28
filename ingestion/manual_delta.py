"""Quick manual trade entry parser (shorthand lines & pasted CSV/TSV) and SQLite importer."""

from __future__ import annotations

import csv
import io
import re
from datetime import date
from pathlib import Path
from typing import Any

from config import TRADEBOOK_COLUMN_ALIASES
from core.db import (
    compute_tx_dedup_hash,
    get_connection,
    get_or_create_account,
    init_db,
    insert_transactions,
    rebuild_holdings_from_transactions,
    upsert_mf_holdings,
)
from ingestion._utils import (
    clean_symbol,
    detect_header_and_kind,
    normalize_date,
    normalize_side,
    parse_csv_rows,
    parse_number,
)
from ingestion.fivepaisa import parse_fivepaisa_file


_EXCHANGE_TOKENS = {"NSE", "BSE", "NSE_CASH", "BSE_CASH", "NFO", "MCX"}
_FILLER_TOKENS = {"ON", "OF", "AT", "FOR", "SHARES", "UNITS", "INR", "RS", "RS."}
_ISIN_RE = re.compile(r"^IN[A-Z0-9]{10}$", re.IGNORECASE)
_KV_RE = re.compile(r"^(fees?|brokerage|charges|exch|exchange|isin|note|notes)[:=](.+)$", re.IGNORECASE)
_DATE_LIKE_RE = re.compile(
    r"^(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/\.]\d{1,2}[-/\.]\d{2,4}|\d{1,2}[-/\s][A-Za-z]{3,9}[-/\s]\d{2,4})$"
)


def _split_manual_line(line: str) -> list[str]:
    """Tokenize a single manual entry line (tab/comma separated or whitespace shorthand)."""
    if "\t" in line:
        raw_parts = [p.strip() for p in line.split("\t") if p.strip()]
    elif "," in line and not re.search(r"\d,\d{3}(?!\d)", line):
        raw_parts = [p.strip() for p in next(csv.reader([line])) if p.strip()]
    elif line.count(",") >= 3:
        raw_parts = [p.strip() for p in next(csv.reader([line])) if p.strip()]
    else:
        normalized = re.sub(r"\s*@\s*", " @ ", line)
        raw_parts = normalized.split()

    tokens: list[str] = []
    for part in raw_parts:
        # Handle tokens like "10@2950" inside CSV cells too
        if "@" in part and part != "@":
            sub = re.sub(r"\s*@\s*", " @ ", part).split()
            tokens.extend(sub)
        else:
            tokens.append(part)
    return tokens


def _parse_single_line(line: str, line_no: int) -> dict[str, Any]:
    tokens = _split_manual_line(line)
    if not tokens:
        raise ValueError(f"Line {line_no}: empty line.")

    trade_date: str | None = None
    side: str | None = None
    symbol: str = ""
    exchange: str = "NSE"
    isin: str = ""
    fees: float = 0.0
    extra_data: dict[str, Any] = {}

    nums: list[float] = []
    at_price_idx: int | None = None
    expect_price_next = False
    symbol_candidates: list[str] = []

    for tok in tokens:
        tok_clean = tok.strip()
        if not tok_clean:
            continue
        if tok_clean == "@":
            expect_price_next = True
            continue

        upper = tok_clean.upper()
        if upper in _FILLER_TOKENS:
            continue

        kv_match = _KV_RE.match(tok_clean)
        if kv_match:
            k, v = kv_match.group(1).lower(), kv_match.group(2).strip()
            if k in {"fee", "fees", "brokerage", "charges"}:
                fees = abs(parse_number(v, default=0.0) or 0.0)
            elif k in {"exch", "exchange"}:
                exchange = "NSE" if v.upper().startswith("NSE") else "BSE" if v.upper().startswith("BSE") else v.upper()
            elif k == "isin":
                isin = v.upper()
            else:
                extra_data[k] = v
            continue

        # 1. Check date
        if trade_date is None and _DATE_LIKE_RE.match(tok_clean):
            parsed_d = normalize_date(tok_clean)
            if parsed_d:
                trade_date = parsed_d
                continue

        # 2. Check side (exact word match so symbols like DIVISLAB are safe)
        if side is None and upper in {"B", "BUY", "BOUGHT", "PURCHASE", "S", "SELL", "SOLD", "SALE", "DIV", "DIVIDEND", "BONUS", "SPLIT"}:
            side = normalize_side(upper)
            continue

        # 3. Check exchange
        if upper in _EXCHANGE_TOKENS:
            exchange = "NSE" if upper.startswith("NSE") else "BSE" if upper.startswith("BSE") else upper
            continue

        # 4. Check ISIN
        if _ISIN_RE.match(tok_clean):
            isin = upper
            continue

        # 5. Check numeric value (strip trailing '@' or leading '₹'/'Rs.')
        num_val = parse_number(tok_clean, default=None)
        if num_val is not None:
            if expect_price_next:
                at_price_idx = len(nums)
                expect_price_next = False
            nums.append(abs(float(num_val)))
            continue

        # 6. Symbol candidate
        cleaned = clean_symbol(tok_clean)
        if cleaned:
            symbol_candidates.append(cleaned)

    if symbol_candidates:
        symbol = symbol_candidates[0]
        if len(symbol_candidates) > 1:
            extra_data["note"] = " ".join(symbol_candidates[1:])

    if not symbol:
        raise ValueError(f"Line {line_no}: could not identify stock symbol in '{line}'.")
    if side is None:
        raise ValueError(f"Line {line_no}: could not identify trade side (BUY/SELL/DIVIDEND/BONUS/SPLIT) in '{line}'.")
    if not nums:
        raise ValueError(f"Line {line_no}: missing quantity/price in '{line}'.")

    trade_date = trade_date or date.today().isoformat()

    qty = 0.0
    price = 0.0
    amount = 0.0

    if at_price_idx is not None and at_price_idx < len(nums):
        price = nums[at_price_idx]
        other_nums = [n for idx, n in enumerate(nums) if idx != at_price_idx]
        qty = other_nums[0] if other_nums else (1.0 if side == "DIVIDEND" else 0.0)
        if len(other_nums) >= 2:
            amount = other_nums[1]
        else:
            amount = round(qty * price, 4)
    elif side in {"BONUS", "SPLIT"}:
        qty = nums[0]
        price = nums[1] if len(nums) >= 2 else 0.0
        amount = round(qty * price, 4)
    elif side == "DIVIDEND":
        if len(nums) == 1:
            qty = 1.0
            price = nums[0]
            amount = nums[0]
        else:
            qty = nums[0]
            price = nums[1]
            amount = nums[2] if len(nums) >= 3 else round(qty * price, 4)
    else:
        qty = nums[0]
        price = nums[1] if len(nums) >= 2 else 0.0
        amount = nums[2] if len(nums) >= 3 else round(qty * price, 4)
        if len(nums) >= 4 and fees == 0.0:
            fees = nums[3]

    if qty <= 0:
        raise ValueError(f"Line {line_no}: quantity must be positive in '{line}'.")

    return {
        "trade_date": trade_date,
        "symbol": symbol,
        "isin": isin,
        "exchange": exchange,
        "asset_type": "EQUITY",
        "side": side,
        "quantity": round(qty, 6),
        "price": round(price, 4),
        "amount": round(amount, 4),
        "fees": round(fees, 4),
        "source": "manual",
        "extra_data": extra_data,
    }


def parse_manual_trades(text: str) -> list[dict[str, Any]]:
    """Parse pasted shorthand lines or CSV/TSV broker rows into normalized transactions.

    Supports formats such as:
    - ``2026-11-20 BUY RELIANCE 10 @ 2950``
    - ``SELL TCS 5 4100``
    - ``2026-11-20 BONUS RELIANCE 10``
    - ``2026-11-20 SPLIT TATAMOTORS 50``
    - Pasted CSV/TSV tradebook snippets (with or without headers)
    """
    if not text or not text.strip():
        return []

    raw_lines = [
        re.sub(r"(?:^|\s)#.*$", "", ln).strip()
        for ln in text.splitlines()
    ]
    non_empty = [ln for ln in raw_lines if ln]
    if not non_empty:
        return []

    # Check if the pasted block includes a CSV/TSV header matching TRADEBOOK_COLUMN_ALIASES
    clean_block = "\n".join(non_empty)
    if any(sep in clean_block for sep in (",", "\t")):
        csv_rows = parse_csv_rows(clean_block.encode("utf-8"))
        detection = detect_header_and_kind(
            csv_rows,
            alias_maps={"transactions": TRADEBOOK_COLUMN_ALIASES},
            min_matches=3,
            max_scan=10,
        )
        if detection is not None:
            parsed = parse_fivepaisa_file(
                io.BytesIO(clean_block.encode("utf-8")),
                filename="manual_paste.csv",
                kind="transactions",
            )
            for rec in parsed["records"]:
                rec["source"] = "manual"
            return parsed["records"]

    trades: list[dict[str, Any]] = []
    for idx, line in enumerate(non_empty, start=1):
        trades.append(_parse_single_line(line, line_no=idx))
    return trades


def add_manual_trades(
    text: str,
    owner: str,
    broker: str = "5paisa",
    rebuild_holdings: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Parse manual trades and insert them into SQLite, optionally rebuilding holdings."""
    init_db(db_path=db_path, seed_default_owners=False)
    trades = parse_manual_trades(text)
    account = get_or_create_account(owner=owner, broker=broker, db_path=db_path)

    tx_res = insert_transactions(
        account_id=account["id"],
        transactions=trades,
        source="manual",
        filename="manual_entry",
        db_path=db_path,
    )

    result: dict[str, Any] = {
        "account": account,
        "parsed_count": len(trades),
        "trades": trades,
        **tx_res,
    }
    if rebuild_holdings and trades and tx_res.get("inserted", 0) > 0:
        result["rebuilt"] = rebuild_holdings_from_transactions(
            account_id=account["id"],
            db_path=db_path,
        )
    return result


def _normalize_mf_tx(raw: dict[str, Any], idx: int, source: str) -> dict[str, Any]:
    """Normalize a structured mutual fund transaction dict for SQLite insertion."""
    scheme_name = str(raw.get("scheme_name") or raw.get("scheme") or "").strip()
    if not scheme_name:
        raise ValueError(f"MF transaction #{idx}: 'scheme_name' is required.")

    raw_date = str(raw.get("trade_date") or raw.get("date") or "").strip()
    trade_date = normalize_date(raw_date) if raw_date else None
    if not trade_date:
        raise ValueError(f"MF transaction #{idx}: invalid or missing 'trade_date' ({raw_date!r}).")

    raw_side = str(raw.get("side") or raw.get("type") or "").strip()
    side = normalize_side(raw_side)
    if side not in {"BUY", "SELL"}:
        raise ValueError(f"MF transaction #{idx}: 'side' must be BUY or SELL (got {raw_side!r}).")

    amfi_code = str(raw.get("amfi_code") or "").strip()
    isin = str(raw.get("isin") or "").strip().upper()
    folio_number = str(raw.get("folio_number") or raw.get("folio") or "").strip()
    exchange = str(raw.get("exchange") or "MF").strip().upper() or "MF"

    raw_units = raw.get("units") if raw.get("units") is not None else raw.get("quantity")
    units = abs(float(parse_number(raw_units, default=0.0) or 0.0))
    if units <= 0:
        raise ValueError(f"MF transaction #{idx}: 'units' / 'quantity' must be positive.")

    raw_nav = raw.get("nav") if raw.get("nav") is not None else raw.get("price")
    nav = abs(float(parse_number(raw_nav, default=0.0) or 0.0))

    raw_amount = raw.get("amount")
    if raw_amount is not None and str(raw_amount).strip() != "":
        parsed_amt = abs(float(parse_number(raw_amount, default=0.0) or 0.0))
        amount = round(parsed_amt if parsed_amt > 0 else units * nav, 2)
    else:
        amount = round(units * nav, 2)

    fees = round(abs(float(parse_number(raw.get("fees"), default=0.0) or 0.0)), 4)

    extra_data: dict[str, Any] = {}
    if isinstance(raw.get("extra_data"), dict):
        extra_data.update(raw["extra_data"])
    extra_data.setdefault("scheme_name", scheme_name)
    if raw.get("remarks"):
        extra_data.setdefault("remarks", str(raw["remarks"]).strip())
    for ref_k in ("trade_id", "order_id"):
        if raw.get(ref_k):
            extra_data.setdefault(ref_k, str(raw[ref_k]).strip())
    if folio_number:
        extra_data.setdefault("folio_number", folio_number)

    symbol = amfi_code or isin or scheme_name.upper()
    return {
        "trade_date": trade_date,
        "symbol": symbol,
        "isin": isin,
        "exchange": exchange,
        "asset_type": "MF",
        "side": side,
        "quantity": round(units, 6),
        "price": round(nav, 4),
        "amount": amount,
        "fees": fees,
        "source": str(raw.get("source") or source).strip(),
        "extra_data": extra_data,
        "_scheme_name": scheme_name,
        "_amfi_code": amfi_code,
        "_folio_number": folio_number,
    }


def _find_matching_mf_holding(
    existing_rows: list[dict[str, Any]],
    amfi_code: str,
    isin: str,
    scheme_name: str,
    folio_number: str,
) -> dict[str, Any] | None:
    """Find an existing mf_holdings row matching by AMFI code, ISIN, or scheme name."""
    if folio_number:
        candidates = [r for r in existing_rows if (r.get("folio_number") or "").strip() == folio_number]
    else:
        candidates = existing_rows

    if amfi_code:
        for r in candidates:
            if (r.get("amfi_code") or "").strip() == amfi_code:
                return r
    if isin:
        for r in candidates:
            if (r.get("isin") or "").strip().upper() == isin.upper():
                return r
    target_name = scheme_name.strip().lower()
    for r in candidates:
        if (r.get("scheme_name") or "").strip().lower() == target_name:
            return r
    return None


def add_manual_mf_transactions(
    mf_transactions: list[dict[str, Any]],
    owner: str = "Abhishek",
    broker: str = "5paisa",
    source: str = "manual_mf",
    filename: str = "manual_mf_entry",
    update_holdings: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Insert structured mutual fund transactions with dedup and optional mf_holdings delta update.

    Only newly inserted (non-duplicate) transactions update ``mf_holdings``, so
    re-running with overlapping statement rows is safe and idempotent.
    """
    init_db(db_path=db_path, seed_default_owners=False)
    account = get_or_create_account(owner=owner, broker=broker, db_path=db_path)
    account_id = int(account["id"])

    normalized = [
        _normalize_mf_tx(item, idx=i, source=source)
        for i, item in enumerate(mf_transactions, start=1)
    ]

    inserted_txs: list[dict[str, Any]] = []
    batch_occ: dict[str, int] = {}
    mf_updates: list[dict[str, Any]] = []
    mf_deleted: list[dict[str, Any]] = []

    with get_connection(db_path) as conn:
        # Determine which rows are genuinely new before inserting so we only
        # apply mf_holdings deltas for non-duplicate transactions.
        new_flags: list[bool] = []
        txs_to_insert: list[dict[str, Any]] = []
        for item in normalized:
            base_hash = compute_tx_dedup_hash(item, account_id)
            occ = batch_occ.get(base_hash, 0)
            batch_occ[base_hash] = occ + 1
            extra = item.get("extra_data") if isinstance(item.get("extra_data"), dict) else {}
            has_ref = bool(extra.get("trade_id") or extra.get("order_id"))
            dedup_hash = base_hash if (has_ref or occ == 0) else compute_tx_dedup_hash(item, account_id, occurrence_idx=occ)

            exists = conn.execute(
                "SELECT 1 FROM transactions WHERE dedup_hash = ? LIMIT 1",
                (dedup_hash,),
            ).fetchone()
            is_new = exists is None
            new_flags.append(is_new)

            tx_clean = {k: v for k, v in item.items() if not k.startswith("_")}
            tx_clean["dedup_hash"] = dedup_hash
            txs_to_insert.append(tx_clean)
            if is_new:
                inserted_txs.append(item)

        tx_res = insert_transactions(
            account_id=account_id,
            transactions=txs_to_insert,
            source=source,
            filename=filename,
            conn=conn,
        )

        if update_holdings and inserted_txs:
            rows = conn.execute(
                """
                SELECT id, folio_number, scheme_name, amfi_code, isin, units, avg_nav,
                       invested_value, as_of_date, source, region, advisory_source,
                       advisory_notes, tax_category, extra_data
                FROM mf_holdings
                WHERE account_id = ?
                """,
                (account_id,),
            ).fetchall()
            existing = [dict(r) for r in rows]

            # Apply in chronological order (BUY before SELL on same day) for accurate avg NAV
            for item in sorted(inserted_txs, key=lambda x: (x["trade_date"], 0 if x["side"] == "BUY" else 1)):
                scheme_name = item["_scheme_name"]
                amfi_code = item["_amfi_code"]
                folio_number = item["_folio_number"]
                isin = item["isin"]
                qty = float(item["quantity"])
                nav = float(item["price"])
                amount = float(item["amount"])
                trade_date = item["trade_date"]
                side = item["side"]

                match = _find_matching_mf_holding(existing, amfi_code, isin, scheme_name, folio_number)
                if side == "BUY":
                    if match is not None:
                        old_units = float(match["units"])
                        old_invested = float(match["invested_value"])
                        new_units = round(old_units + qty, 6)
                        new_invested = round(old_invested + amount, 2)
                        new_avg = round(new_invested / new_units, 4) if new_units > 0 else nav
                        match["units"] = new_units
                        match["invested_value"] = new_invested
                        match["avg_nav"] = new_avg
                        match["as_of_date"] = max(str(match.get("as_of_date") or ""), trade_date)
                        match["amfi_code"] = match.get("amfi_code") or amfi_code
                        match["isin"] = match.get("isin") or isin
                        match["source"] = source
                    else:
                        new_row = {
                            "id": None,
                            "folio_number": folio_number,
                            "scheme_name": scheme_name,
                            "amfi_code": amfi_code,
                            "isin": isin,
                            "units": round(qty, 6),
                            "avg_nav": round(nav, 4),
                            "invested_value": round(amount, 2),
                            "as_of_date": trade_date,
                            "source": source,
                            "region": "India",
                            "advisory_source": "Self",
                            "advisory_notes": "",
                            "extra_data": {},
                        }
                        existing.append(new_row)
                        match = new_row
                    if match not in mf_updates:
                        mf_updates.append(match)
                else:  # SELL
                    if match is None:
                        continue
                    old_units = float(match["units"])
                    old_invested = float(match["invested_value"])
                    sell_qty = min(old_units, qty)
                    new_units = round(old_units - sell_qty, 6)
                    if new_units <= 1e-6:
                        if match.get("id") is not None:
                            conn.execute("DELETE FROM mf_holdings WHERE id = ?", (match["id"],))
                            mf_deleted.append(
                                {"scheme_name": match["scheme_name"], "amfi_code": match.get("amfi_code", "")}
                            )
                        existing.remove(match)
                        if match in mf_updates:
                            mf_updates.remove(match)
                    else:
                        ratio = new_units / old_units if old_units > 0 else 0.0
                        match["units"] = new_units
                        match["invested_value"] = round(old_invested * ratio, 2)
                        match["as_of_date"] = max(str(match.get("as_of_date") or ""), trade_date)
                        match["source"] = source
                        if match not in mf_updates:
                            mf_updates.append(match)

            if mf_updates:
                upsert_mf_holdings(
                    account_id=account_id,
                    mf_holdings=mf_updates,
                    replace_account_mf=False,
                    source=source,
                    filename=filename,
                    conn=conn,
                )

        conn.commit()

    return {
        "account": account,
        "parsed_count": len(normalized),
        **tx_res,
        "mf_holdings_updated": [
            {
                "scheme_name": r["scheme_name"],
                "amfi_code": r.get("amfi_code", ""),
                "isin": r.get("isin", ""),
                "units": r["units"],
                "avg_nav": r["avg_nav"],
                "invested_value": r["invested_value"],
                "as_of_date": r["as_of_date"],
            }
            for r in mf_updates
        ],
        "mf_holdings_deleted": mf_deleted,
    }
