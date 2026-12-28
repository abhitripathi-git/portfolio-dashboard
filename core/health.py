"""Read-only portfolio data health diagnostics inspired by household ledger checks."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import BASE_DIR, DB_PATH
from core.db import (
    get_connection,
    get_symbol_aliases,
    query_holding_baselines,
    query_holdings,
    query_mf_holdings,
    query_transactions,
)


def _check_item(name: str, severity: str, message: str, items: list[str] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "severity": severity,  # "ok" | "warn" | "error"
        "message": message,
        "items": items or [],
    }


def _find_latest_backup_mtime(backup_dir: Path | None = None) -> tuple[Path | None, float | None]:
    from core.server_control import find_google_drive_backup_dir

    candidates: list[Path] = []
    if backup_dir is not None:
        for fn in ("portfolio.db.enc", "portfolio.db"):
            p = Path(backup_dir) / fn
            if p.exists():
                candidates.append(p)
    else:
        drive_dir = find_google_drive_backup_dir()
        if drive_dir is not None:
            for fn in ("portfolio.db.enc", "portfolio.db"):
                p = drive_dir / fn
                if p.exists():
                    candidates.append(p)
        local_dir = BASE_DIR / "backups"
        for fn in ("portfolio.db.enc", "portfolio.db"):
            p = local_dir / fn
            if p.exists():
                candidates.append(p)

    valid_stats: list[tuple[Path, float]] = []
    for p in candidates:
        try:
            st_res = p.stat()
            if st_res.st_size > 0:
                valid_stats.append((p, st_res.st_mtime))
        except OSError:
            continue
    if not valid_stats:
        return None, None
    return max(valid_stats, key=lambda item: item[1])


def run_data_health_checks(
    db_path: Path | str | None = None,
    backup_dir: Path | None = None,
    stale_backup_days: int = 14,
) -> dict[str, Any]:
    """Run non-destructive health diagnostics across SQLite integrity, aliases, cost basis, baselines & backups."""
    target_db = Path(db_path) if db_path else DB_PATH
    checks: list[dict[str, Any]] = []

    # 1. SQLite integrity
    if not target_db.exists():
        checks.append(_check_item("SQLite Integrity", "error", f"Database file not found: {target_db}"))
        return {
            "status": "error",
            "summary": {"ok": 0, "warn": 0, "error": 1},
            "checks": checks,
        }
    try:
        with get_connection(target_db) as conn:
            res_rows = conn.execute("PRAGMA integrity_check").fetchall()
            msgs = [str(r[0]) for r in res_rows if r and r[0] is not None]
            ok = len(msgs) == 1 and msgs[0].lower() == "ok"
        checks.append(
            _check_item(
                "SQLite Integrity",
                "ok" if ok else "error",
                "Database integrity check passed." if ok else f"Integrity check reported: {'; '.join(msgs[:5]) or 'unknown'}",
            )
        )
    except Exception as exc:
        checks.append(_check_item("SQLite Integrity", "error", f"Could not inspect SQLite DB: {exc}"))
        return {
            "status": "error",
            "summary": {"ok": 0, "warn": 0, "error": 1},
            "checks": checks,
        }

    holdings = query_holdings(db_path=target_db)
    mf_holdings = query_mf_holdings(db_path=target_db)
    baselines = query_holding_baselines(db_path=target_db)
    txs = query_transactions(db_path=target_db)
    aliases = get_symbol_aliases(db_path=target_db)

    # 2. Missing symbol aliases (equities/ETFs/SGBs without manual LTP)
    missing_aliases: list[str] = []
    for h in holdings:
        sym = str(h.get("symbol") or "").strip().upper()
        atype = str(h.get("asset_type") or "EQUITY").upper()
        extra = h.get("extra_data") if isinstance(h.get("extra_data"), dict) else {}
        if not sym or atype == "MF":
            continue
        if extra.get("manual_ltp") is not None:
            continue
        if sym not in aliases:
            missing_aliases.append(sym)
    missing_aliases = sorted(set(missing_aliases))
    if missing_aliases:
        checks.append(
            _check_item(
                "Yahoo Symbol Aliases",
                "warn",
                f"{len(missing_aliases)} held symbol(s) have no saved entry in symbol_aliases.",
                missing_aliases[:25],
            )
        )
    else:
        checks.append(_check_item("Yahoo Symbol Aliases", "ok", "All held symbols have saved Yahoo aliases (or manual LTP)."))

    # 3. Missing AMFI codes on mutual funds (excluding foreign/manual LTP/NAV funds)
    missing_amfi: list[str] = []
    for mf in mf_holdings:
        extra = mf.get("extra_data") if isinstance(mf.get("extra_data"), dict) else {}
        region = str(mf.get("region") or "India").lower()
        if (
            region == "foreign"
            or extra.get("manual_ltp") is not None
            or extra.get("manual_nav") is not None
            or str(extra.get("cost_currency") or "").upper() == "USD"
        ):
            continue
        if not str(mf.get("amfi_code") or "").strip():
            missing_amfi.append(str(mf.get("scheme_name") or "Unknown MF")[:50])
    missing_amfi = sorted(set(missing_amfi))
    if missing_amfi:
        checks.append(
            _check_item(
                "Mutual Fund AMFI Codes",
                "warn",
                f"{len(missing_amfi)} domestic MF scheme(s) are missing an AMFI code.",
                missing_amfi[:20],
            )
        )
    else:
        checks.append(_check_item("Mutual Fund AMFI Codes", "ok", "All domestic MF holdings have AMFI codes mapped."))

    # 4. Zero / missing cost basis or negative quantities
    zero_cost: list[str] = []
    neg_qty: list[str] = []
    for h in holdings:
        sym = str(h.get("symbol") or "?")
        qty = float(h.get("quantity") or 0.0)
        inv = float(h.get("invested_value") or 0.0)
        avg = float(h.get("avg_price") or 0.0)
        if qty < -1e-6:
            neg_qty.append(f"{sym} (qty={qty:g})")
        if qty > 0 and inv <= 0 and avg <= 0:
            zero_cost.append(sym)
    for mf in mf_holdings:
        name = str(mf.get("scheme_name") or "?")[:40]
        units = float(mf.get("units") or 0.0)
        inv = float(mf.get("invested_value") or 0.0)
        avg = float(mf.get("avg_nav") or 0.0)
        if units < -1e-6:
            neg_qty.append(f"{name} (units={units:g})")
        if units > 0 and inv <= 0 and avg <= 0:
            zero_cost.append(name)

    if neg_qty:
        checks.append(_check_item("Negative Quantities", "error", f"{len(neg_qty)} position(s) have negative quantity.", neg_qty[:20]))
    if zero_cost:
        checks.append(
            _check_item(
                "Missing Cost Basis",
                "warn",
                f"{len(zero_cost)} position(s) have zero invested value & avg price.",
                sorted(set(zero_cost))[:20],
            )
        )
    if not neg_qty and not zero_cost:
        checks.append(_check_item("Cost Basis & Quantities", "ok", "All positions have non-negative quantities and cost basis."))

    # 5. Baseline vs current holdings consistency
    if baselines:
        base_qty_map: dict[tuple[int, str, str], float] = {}
        base_dates: dict[tuple[int, str, str], str] = {}
        for b in baselines:
            if b.get("account_id") is None:
                continue
            bq = float(b.get("quantity") or 0)
            if bq > 0:
                bk = (int(b["account_id"]), str(b["symbol"]).upper(), str(b.get("asset_type") or "EQUITY").upper())
                b_dt = str(b.get("as_of_date") or "")[:10]
                if bk not in base_dates or b_dt > base_dates[bk]:
                    base_dates[bk] = b_dt
                    base_qty_map[bk] = bq
        hold_keys = {
            (int(h["account_id"]), str(h["symbol"]).upper(), str(h.get("asset_type") or "EQUITY").upper())
            for h in holdings
            if h.get("account_id") is not None and float(h.get("quantity") or 0) > 0
        }
        # Track net post-baseline delta so a partial SELL doesn't hide a missing full position
        post_delta: dict[tuple[int, str, str], float] = {}
        for t in txs:
            if t.get("account_id") is None:
                continue
            tk = (int(t["account_id"]), str(t["symbol"]).upper(), str(t.get("asset_type") or "EQUITY").upper())
            if tk not in base_dates or str(t.get("trade_date") or "")[:10] < base_dates[tk]:
                continue
            side = str(t.get("side") or "").upper()
            tq = abs(float(t.get("quantity") or 0.0))
            if side == "SELL":
                post_delta[tk] = post_delta.get(tk, 0.0) - tq
            elif side in ("BUY", "BONUS"):
                post_delta[tk] = post_delta.get(tk, 0.0) + tq
        missing_from_holdings = sorted(
            f"acct {aid}:{sym}"
            for (aid, sym, _at) in (set(base_dates.keys()) - hold_keys)
            if (base_qty_map[(aid, sym, _at)] + post_delta.get((aid, sym, _at), 0.0)) > 0.01
        )
        if missing_from_holdings:
            checks.append(
                _check_item(
                    "Baseline Reconciliation",
                    "warn",
                    f"{len(missing_from_holdings)} baseline position(s) are absent from current holdings with no SELL recorded.",
                    missing_from_holdings[:20],
                )
            )
        else:
            checks.append(
                _check_item(
                    "Baseline Reconciliation",
                    "ok",
                    f"All {len(base_dates)} depository baseline positions reconcile with current holdings or logged sells.",
                )
            )
    else:
        checks.append(_check_item("Baseline Reconciliation", "ok", "No depository baselines configured (holdings built from trades/uploads)."))

    # 6. Metadata completeness (region & advisory_source)
    missing_meta: list[str] = []
    for h in holdings:
        if not str(h.get("region") or "").strip() or not str(h.get("advisory_source") or "").strip():
            missing_meta.append(str(h.get("symbol") or "?"))
    for mf in mf_holdings:
        if not str(mf.get("region") or "").strip() or not str(mf.get("advisory_source") or "").strip():
            missing_meta.append(str(mf.get("scheme_name") or "?")[:40])
    if missing_meta:
        checks.append(
            _check_item(
                "Region & Advisory Tags",
                "warn",
                f"{len(missing_meta)} position(s) are missing region or advisory_source tags.",
                sorted(set(missing_meta))[:20],
            )
        )
    else:
        checks.append(_check_item("Region & Advisory Tags", "ok", "All equity & MF holdings have region and advisory tags."))

    # 7. SGB metadata completeness (if any SGBs exist)
    sgbs = [h for h in holdings if str(h.get("asset_type") or "").upper() == "SGB"]
    if sgbs:
        incomplete_sgbs = []
        for s in sgbs:
            extra = s.get("extra_data") if isinstance(s.get("extra_data"), dict) else {}
            if not str(extra.get("maturity_date") or "").strip():
                incomplete_sgbs.append(str(s.get("symbol") or "SGB"))
        if incomplete_sgbs:
            checks.append(
                _check_item(
                    "SGB Maturity Metadata",
                    "warn",
                    f"{len(incomplete_sgbs)} SGB(s) missing `extra_data.maturity_date` for redemption tax exemption tracking.",
                    incomplete_sgbs,
                )
            )
        else:
            checks.append(_check_item("SGB Maturity Metadata", "ok", f"All {len(sgbs)} SGB holding(s) have maturity dates."))

    # 8. Backup freshness
    latest_path, latest_mtime = _find_latest_backup_mtime(backup_dir=backup_dir)
    if latest_path is None or latest_mtime is None:
        checks.append(
            _check_item(
                "Backup Freshness",
                "warn",
                "No Google Drive or local backup snapshot found yet. Use Sync Online to create one.",
            )
        )
    else:
        age_days = (datetime.now(timezone.utc).timestamp() - latest_mtime) / 86400.0
        enc_note = " (encrypted)" if latest_path.name.endswith(".enc") else " (unencrypted)"
        if age_days > stale_backup_days:
            checks.append(
                _check_item(
                    "Backup Freshness",
                    "warn",
                    f"Latest backup ({latest_path.name}{enc_note}) is {age_days:.1f} days old.",
                )
            )
        else:
            checks.append(
                _check_item(
                    "Backup Freshness",
                    "ok",
                    f"Latest backup ({latest_path.name}{enc_note}) is {age_days:.1f} days old.",
                )
            )

    summary = {"ok": 0, "warn": 0, "error": 0}
    for c in checks:
        summary[c["severity"]] = summary.get(c["severity"], 0) + 1
    overall = "error" if summary["error"] > 0 else ("warn" if summary["warn"] > 0 else "ok")
    return {"status": overall, "summary": summary, "checks": checks}
