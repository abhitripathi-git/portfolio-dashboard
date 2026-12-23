"""CLI runner for standalone 5paisa multi-report parser (Option 1: summaries only).

DEFAULT IS STRICTLY --dry-run (never opens or modifies portfolio.db).

Usage:
  # Dry-run preview (default, safe)
  .venv/bin/python scripts/parse_5paisa_downloads.py --folder ~/Downloads --client <CLIENT_CODE> --owner Abhishek

  # Optional: write compact summary JSON (still no DB changes)
  .venv/bin/python scripts/parse_5paisa_downloads.py --folder ~/Downloads --client <CLIENT_CODE> --owner Abhishek --export-json out.json

  # Apply to SQLite (ONLY after reviewing dry-run! Automatically backs up DB first)
  .venv/bin/python scripts/parse_5paisa_downloads.py --folder ~/Downloads --client <CLIENT_CODE> --owner Abhishek --apply
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import DB_PATH  # noqa: E402
from ingestion.fivepaisa_suite import parse_fivepaisa_folder  # noqa: E402


def _fmt_inr(val: float) -> str:
    return f"₹{val:,.2f}"


def _print_compact_summary(result: dict[str, Any], owner: str) -> None:
    print(f"=== 5paisa Suite Dry-Run Summary (Owner: {owner}) ===")
    print(f"Folder: {result['folder']}")
    print(
        f"Scanned: {result['files_scanned']} files | "
        f"Unique parsed: {result['unique_reports']} | "
        f"Duplicates skipped: {len(result['duplicates_skipped'])}"
    )

    if result["duplicates_skipped"]:
        print("\n-- Duplicates Skipped --")
        for d in result["duplicates_skipped"]:
            print(f"  - {d['file']} -> dup of {d['duplicate_of']} ({d['reason']})")

    print("\n-- Core Portfolio (Full Rows Ready for DB) --")
    core_kinds = {"equity_portfolio", "equity_transactions", "mf_portfolio", "mf_transactions", "dividend_report"}
    for rep in result["reports"]:
        if rep["kind"] not in core_kinds:
            continue
        s = rep["summary"]
        print(f"  [{rep['kind']}] {rep['filename']} ({rep['size_kb']} KB)")
        if rep["kind"] == "equity_portfolio":
            print(f"    Holdings: {s['holdings_count']} | Invested: {_fmt_inr(s['invested_value'])} | Current: {_fmt_inr(s['current_value'])}")
        elif rep["kind"] == "mf_portfolio":
            print(f"    Schemes: {s['scheme_count']} | Invested: {_fmt_inr(s['invested_value'])} | Current: {_fmt_inr(s['current_value'])}")
        elif rep["kind"] == "equity_transactions":
            extras = []
            if s.get("bonus_count"):
                extras.append(f"{s['bonus_count']} BONUS")
            if s.get("split_count"):
                extras.append(f"{s['split_count']} SPLIT")
            if s.get("off_market_count"):
                extras.append(f"{s['off_market_count']} off-market")
            tail = f" | {', '.join(extras)}" if extras else ""
            print(f"    Rows: {s['row_count']} ({s['buy_count']} BUY / {s['sell_count']} SELL{tail}) | {s['date_from']} -> {s['date_to']}")
        elif rep["kind"] == "mf_transactions":
            print(f"    Rows: {s['row_count']} ({s['buy_count']} BUY / {s['sell_count']} SELL) | {s['date_from']} -> {s['date_to']}")
        elif rep["kind"] == "dividend_report":
            print(
                f"    Rows: {s['row_count']} | {s['date_from']} -> {s['date_to']} | "
                f"Total Dividend: {_fmt_inr(s['total_dividend'])} (report summary: {_fmt_inr(s['report_summary_dividend'])})"
            )

    print("\n-- Heavy / Non-Equity Reports (SUMMARIES ONLY — 0 Raw Rows to DB) --")
    for rep in result["reports"]:
        if rep["kind"] in core_kinds or rep["kind"] in {"holding_statement_pdf_locked", "pdf_error"}:
            continue
        s = rep["summary"]
        print(f"  [{rep['kind']}] {rep['filename']} ({rep['size_kb']} KB)")
        if rep["kind"] == "tax_report":
            p = s["tax_profile_patch"]
            row_info = ", ".join(f"{k}:{v.get('row_count', 0)}" for k, v in s["sheets"].items() if v.get("row_count", 0) > 0)
            print(f"    FY {s['fy']} | Rows scanned: {row_info}")
            print(
                f"    STCG: {_fmt_inr(p['stcg_equity'])} | LTCG: {_fmt_inr(p['ltcg_equity'])} | "
                f"Intraday: {_fmt_inr(p['intraday_pnl'])} | MF Realized: {_fmt_inr(p['mf_realized_gain_loss'])}"
            )
            print(
                f"    F&O Realized: {_fmt_inr(p['fno_pnl'])} | Commodity Realized: {_fmt_inr(p['commodity_pnl'])} | "
                f"F&O+Comm Charges: {_fmt_inr(p['fno_comm_charges'])}"
            )
        elif rep["kind"] == "booked_pnl":
            parts = []
            for seg, vals in s["segments"].items():
                if vals.get("row_count", 0) > 0:
                    parts.append(f"{seg}({vals['row_count']} rows, Total={_fmt_inr(vals.get('total', 0.0))})")
            print(f"    FY {rep.get('fy', '?')} | " + " | ".join(parts))
        elif rep["kind"] in {"derivatives_tx", "commodity_tx"}:
            sett = f" ({s.get('settled_count', 0)} settled)" if s.get("settled_count") else ""
            print(
                f"    Rows: {s['row_count']}{sett} | Contracts: {s['unique_contracts']} | {s['date_from']} -> {s['date_to']} | "
                f"GrossBuyVol: {_fmt_inr(s['buy_value'])} | GrossSellVol: {_fmt_inr(s['sell_value'])} | Tax/Chg: {_fmt_inr(s['total_tax_charges'])}"
            )
        elif rep["kind"] == "fno_portfolio":
            print(
                f"    Open pos: {s['open_positions']} ({s.get('long_positions', 0)}L/{s.get('short_positions', 0)}S) | "
                f"GrossBuyExp: {_fmt_inr(s['gross_buy_exposure'])} | GrossSellExp: {_fmt_inr(s['gross_sell_exposure'])} | Unrealized: {_fmt_inr(s['unrealized_pnl'])}"
            )
        elif rep["kind"] == "commodity_portfolio_pdf":
            print(
                f"    Open pos: {s['open_positions']} ({s.get('long_positions', 0)}L/{s.get('short_positions', 0)}S) | "
                f"GrossExp: {_fmt_inr(s['gross_investment'])} | GrossCur: {_fmt_inr(s['gross_current_value'])} | Unrealized: {_fmt_inr(s['unrealized_pnl'])}"
            )
        elif rep["kind"] == "charges_report":
            cats = ", ".join(f"{k}={_fmt_inr(v)}" for k, v in s["by_category"].items())
            print(
                f"    Rows: {s['row_count']} | {s['date_from']} -> {s['date_to']} | "
                f"Net: {_fmt_inr(s['net_charges'])} | [{cats}]"
            )
        elif rep["kind"] == "ledger_report":
            print(
                f"    Rows: {s['row_count']} | {s['date_from']} -> {s['date_to']} | "
                f"Open: {_fmt_inr(s['opening_balance'])} | Close: {_fmt_inr(s['closing_balance'])} | "
                f"Segments: {s['segment_counts']}"
            )

    if result["tax_patches_by_fy"]:
        print("\n-- Ready-to-Merge tax_profiles Patches --")
        for fy, patch in sorted(result["tax_patches_by_fy"].items()):
            print(f"  FY {fy}: {json.dumps(patch)}")

    if result["warnings"]:
        print("\n-- Warnings / Skipped --")
        for w in result["warnings"]:
            print(f"  - {w}")


def _apply_to_db(result: dict[str, Any], owner: str, db_path: Path, client_code: str) -> None:
    """Apply parsed core records + summary-only tax patches to SQLite (with automatic backup)."""
    from ingestion.fivepaisa_suite import apply_smart_upload_batch

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    if db_path.exists():
        backup = db_path.with_name(f"{db_path.name}.pre_5paisa_{ts}.bak")
        shutil.copy2(db_path, backup)
        print(f"\nBacked up DB -> {backup}")

    out = apply_smart_upload_batch(
        result=result,
        owner=owner,
        db_path=db_path,
        broker="5paisa",
        client_code=client_code,
        replace_holdings=False,
        replace_mf=False,
        rebuild_holdings=True,
    )
    print(f"Account: {out['account']['account_name']} (id={out['account']['id']})")
    for line in out["actions"]:
        print(f"  - {line}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Parse 5paisa exports locally (Option 1: summaries only).")
    ap.add_argument("--folder", type=Path, default=Path("~/Downloads").expanduser())
    ap.add_argument("--client", type=str, default="", help="Optional client code substring filter for filenames.")
    ap.add_argument("--owner", type=str, default="Abhishek")
    ap.add_argument("--pdf-password", type=str, default=None)
    ap.add_argument("--db-path", type=Path, default=DB_PATH)
    ap.add_argument("--export-json", type=Path, default=None)
    ap.add_argument("--apply", action="store_true", help="Actually write to SQLite (default is dry-run).")
    args = ap.parse_args()

    result = parse_fivepaisa_folder(
        folder=args.folder.expanduser(),
        client_code_filter=args.client or None,
        pdf_password=args.pdf_password,
    )
    _print_compact_summary(result, owner=args.owner)

    if args.export_json:
        # Export summary-only JSON (drop full records lists to keep file tiny)
        compact = dict(result)
        compact["reports"] = [
            {k: v for k, v in r.items() if k != "records"} | {"record_count": len(r.get("records") or [])}
            for r in result["reports"]
        ]
        args.export_json.write_text(json.dumps(compact, indent=2), encoding="utf-8")
        print(f"\nSaved compact JSON summary -> {args.export_json}")

    if args.apply:
        _apply_to_db(result, owner=args.owner, db_path=args.db_path, client_code=args.client)
    else:
        print("\n[DRY-RUN] portfolio.db was NOT touched. Re-run with --apply when ready.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
