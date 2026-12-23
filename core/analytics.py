"""Quantitative portfolio analytics: XIRR, live snapshots, and benchmark comparison."""

from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from config import BENCHMARKS
from core.db import (
    query_holding_baselines,
    query_holdings,
    query_mf_holdings,
    query_transactions,
)
from core.market_data import (
    fetch_benchmark_series,
    fetch_historical_prices,
    fetch_latest_prices,
    fetch_mf_historical_nav,
    fetch_mf_nav,
    fetch_stock_splits,
    fetch_usdinr_rate,
    get_cached_prices_only,
    save_disk_price_cache,
)


def _to_date(val: date | datetime | str) -> date:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return pd.Timestamp(val).date()


def compute_xirr(cashflows: list[tuple[date | datetime | str, float]]) -> float | None:
    """Compute annualized XIRR using Newton-Raphson with bisection fallback.

    Args:
        cashflows: Sequence of `(date, amount)` pairs where outflows (buys/investments)
            are negative and inflows (sells/dividends/current value) are positive.

    Returns:
        Annualized decimal return rate (e.g. `0.154` for 15.4%), or `None` if invalid.
    """
    cleaned: list[tuple[date, float]] = []
    for dt_raw, amt_raw in cashflows:
        try:
            amt = float(amt_raw)
            if math.isnan(amt) or math.isinf(amt) or abs(amt) <= 1e-12:
                continue
            cleaned.append((_to_date(dt_raw), amt))
        except Exception:
            continue

    if len(cleaned) < 2:
        return None

    has_pos = any(amt > 0 for _, amt in cleaned)
    has_neg = any(amt < 0 for _, amt in cleaned)
    if not (has_pos and has_neg):
        return None

    cleaned.sort(key=lambda x: x[0])
    d0 = cleaned[0][0]
    dn = cleaned[-1][0]
    if dn <= d0:
        return None

    dated_terms = [((d - d0).days / 365.0, amt) for d, amt in cleaned]

    def npv(rate: float) -> float:
        if rate <= -1.0:
            return float("inf")
        total = 0.0
        log_base = math.log1p(rate)
        for t, amt in dated_terms:
            exp_arg = -t * log_base
            if exp_arg > 700:
                return float("inf") if amt > 0 else float("-inf")
            if exp_arg < -700:
                continue
            total += amt * math.exp(exp_arg)
        return total

    def d_npv(rate: float) -> float:
        if rate <= -1.0:
            return float("nan")
        total = 0.0
        log_base = math.log1p(rate)
        one_plus_r = 1.0 + rate
        for t, amt in dated_terms:
            if t == 0.0:
                continue
            exp_arg = -t * log_base
            if exp_arg > 700 or exp_arg < -700:
                continue
            total += -t * amt * math.exp(exp_arg) / one_plus_r
        return total

    # 1. Newton-Raphson from multiple candidate starting points
    for guess in (0.1, 0.0, 0.25, -0.2, 0.5, -0.5, 1.0, -0.8):
        r = guess
        for _ in range(100):
            if r <= -0.999999 or r > 100.0:
                break
            val = npv(r)
            if not math.isfinite(val):
                break
            if abs(val) < 1e-7:
                return float(r)
            deriv = d_npv(r)
            if not math.isfinite(deriv) or abs(deriv) < 1e-12:
                break
            step = val / deriv
            next_r = r - step
            if next_r <= -1.0:
                next_r = -0.999
            if abs(next_r - r) < 1e-9 and abs(npv(next_r)) < 1e-5:
                return float(next_r)
            r = next_r

    # 2. Bisection fallback across candidate brackets
    grid = [
        -0.999, -0.99, -0.95, -0.9, -0.8, -0.7, -0.5, -0.3, -0.1,
        0.0, 0.05, 0.1, 0.2, 0.35, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0, 25.0, 50.0,
    ]
    roots: list[float] = []
    for i in range(len(grid) - 1):
        lo, hi = grid[i], grid[i + 1]
        flo = npv(lo)
        fhi = npv(hi)
        if not (math.isfinite(flo) and math.isfinite(fhi)):
            continue
        if abs(flo) < 1e-7:
            roots.append(lo)
            continue
        if flo * fhi < 0:
            a, b, fa = lo, hi, flo
            for _ in range(120):
                mid = 0.5 * (a + b)
                fmid = npv(mid)
                if not math.isfinite(fmid):
                    break
                if abs(fmid) < 1e-8 or (b - a) < 1e-10:
                    roots.append(mid)
                    break
                if fa * fmid < 0:
                    b = mid
                else:
                    a, fa = mid, fmid

    if roots:
        # Pick the financially most plausible root (closest to 10% CAGR)
        best = min(roots, key=lambda r: abs(r - 0.1))
        return float(best)

    return None


def _compute_portfolio_xirr_from_transactions(
    owner: str | None,
    excluded: set[str],
    include_mf: bool,
    equity_current_value: float,
    mf_current_value: float,
    as_of: date,
    db_path: Path | str | None,
) -> tuple[float | None, float | None, list[str]]:
    """Compute (overall_xirr, equity_xirr, notes) from DB transactions."""
    warnings: list[str] = []
    txs = query_transactions(owner=owner, db_path=db_path)
    if not txs:
        return None, None, warnings

    eq_cfs: list[tuple[date, float]] = []
    mf_cfs: list[tuple[date, float]] = []
    tx_fx: float | None = None

    for tx in txs:
        sym = str(tx.get("symbol", "")).strip().upper()
        if sym in excluded:
            continue
        asset_type = str(tx.get("asset_type", "EQUITY")).strip().upper()
        side = str(tx.get("side", "")).strip().upper()
        amt = float(tx.get("amount") or (float(tx.get("quantity", 0.0)) * float(tx.get("price", 0.0))))
        fees = float(tx.get("fees") or 0.0)
        extra = tx.get("extra_data") if isinstance(tx.get("extra_data"), dict) else {}
        if str(extra.get("currency") or "INR").strip().upper() == "USD":
            if tx_fx is None:
                fetched_fx = fetch_usdinr_rate()
                tx_fx = fetched_fx if (fetched_fx is not None and fetched_fx > 0) else 85.0
            amt *= tx_fx
            fees *= tx_fx
        dt = _to_date(tx["trade_date"])

        if side == "BUY":
            cf = -(amt + fees)
        elif side in ("SELL", "DIVIDEND"):
            cf = max(amt - fees, 0.0) if side == "SELL" else amt
        else:
            continue

        if asset_type == "MF":
            mf_cfs.append((dt, cf))
        else:
            eq_cfs.append((dt, cf))

    equity_xirr: float | None = None
    if eq_cfs and equity_current_value >= 0:
        equity_xirr = compute_xirr(eq_cfs + [(as_of, equity_current_value)])

    overall_xirr = equity_xirr
    if include_mf and mf_cfs:
        combined_cfs = eq_cfs + mf_cfs + [(as_of, equity_current_value + mf_current_value)]
        overall_xirr = compute_xirr(combined_cfs)
    elif include_mf and mf_current_value > 0 and not mf_cfs and eq_cfs:
        warnings.append("MF transaction history unavailable; XIRR reflects equity cashflows only.")

    return overall_xirr, equity_xirr, warnings


def get_portfolio_snapshot(
    owner: str | None = None,
    exclude_symbols: list[str] | None = None,
    include_mf: bool = True,
    db_path: Path | str | None = None,
    include_xirr: bool = True,
    include_equity: bool = True,
    live_prices: bool = True,
) -> dict[str, Any]:
    """Build a live portfolio snapshot for an owner (or combined) with on-demand pricing."""
    excluded_list = sorted({s.strip().upper() for s in (exclude_symbols or []) if s and s.strip()})
    excluded_set = set(excluded_list)
    warnings: list[str] = []

    eq_rows = query_holdings(owner=owner, exclude_symbols=excluded_list, db_path=db_path) if include_equity else []
    mf_rows = query_mf_holdings(owner=owner, db_path=db_path) if include_mf else []
    if mf_rows and excluded_set:
        mf_rows = [
            m for m in mf_rows
            if str(m.get("amfi_code", "")).strip().upper() not in excluded_set
            and str(m.get("scheme_name", "")).strip().upper() not in excluded_set
        ]

    unique_eq_symbols = sorted(
        {
            str(r["symbol"]).strip().upper()
            for r in eq_rows
            if r.get("symbol")
            and not (isinstance(r.get("extra_data"), dict) and r["extra_data"].get("manual_ltp") is not None)
        }
    )
    unique_mf_keys: list[tuple[str, str]] = list(
        dict.fromkeys(
            (str(m.get("amfi_code", "")).strip(), str(m.get("scheme_name", "")).strip())
            for m in mf_rows
            if not (isinstance(m.get("extra_data"), dict) and m["extra_data"].get("manual_ltp") is not None)
        )
    )

    latest_prices: dict[str, dict[str, Any]] = {}
    mf_nav_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
    usdinr_rate: float | None = None
    cached_at_label = ""

    if not live_prices:
        latest_prices, mf_nav_cache, usdinr_rate, cached_at_label = get_cached_prices_only(
            unique_eq_symbols, unique_mf_keys
        )
    elif unique_eq_symbols or unique_mf_keys:
        pool = ThreadPoolExecutor(max_workers=8)
        timed_out = False
        try:
            eq_fut = (
                pool.submit(fetch_latest_prices, unique_eq_symbols, db_path=db_path)
                if unique_eq_symbols
                else None
            )
            mf_futs = {
                key: pool.submit(fetch_mf_nav, amfi_code=key[0], scheme_name=key[1])
                for key in unique_mf_keys
            }
            if eq_fut is not None:
                try:
                    latest_prices = eq_fut.result(timeout=25)
                except Exception:
                    timed_out = True
                    warnings.append("Live equity price fetch timed out; falling back cleanly.")
            for key, fut in mf_futs.items():
                try:
                    mf_nav_cache[key] = fut.result(timeout=20)
                except Exception:
                    timed_out = True
                    mf_nav_cache[key] = None
        finally:
            pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

    equity_holdings: list[dict[str, Any]] = []
    equity_invested = 0.0
    equity_current_value = 0.0
    equity_day_change = 0.0

    def _get_fx() -> float:
        nonlocal usdinr_rate
        if usdinr_rate is None:
            fetched = fetch_usdinr_rate() if live_prices else None
            if fetched is not None and fetched > 0:
                usdinr_rate = fetched
            else:
                usdinr_rate = 85.0
                if live_prices:
                    warnings.append("Live USD/INR FX unavailable; used fallback ₹85.00/USD.")
        return usdinr_rate

    for row in eq_rows:
        sym = str(row["symbol"]).strip().upper()
        qty = float(row.get("quantity", 0.0))
        extra = row.get("extra_data") if isinstance(row.get("extra_data"), dict) else {}
        cost_ccy = str(extra.get("cost_currency") or extra.get("currency") or "INR").strip().upper()
        avg_price = float(row.get("avg_price", 0.0))
        invested = float(row.get("invested_value") or round(qty * avg_price, 2))
        if cost_ccy == "USD":
            fx = _get_fx()
            avg_price *= fx
            invested *= fx

        pinfo = latest_prices.get(sym, {})
        live_price = pinfo.get("price")
        prev_close = pinfo.get("prev_close")
        live_ccy = str(pinfo.get("currency", "INR")).strip().upper()

        if live_price is None and extra.get("manual_ltp") is not None:
            try:
                live_price = float(extra["manual_ltp"])
                prev_close = live_price
                live_ccy = str(
                    extra.get("live_currency") or extra.get("currency") or cost_ccy or "INR"
                ).strip().upper()
            except (TypeError, ValueError):
                live_price = None

        if live_price is not None:
            curr_price = float(live_price)
            prev = float(prev_close) if prev_close is not None else curr_price
            if live_ccy == "USD":
                fx = _get_fx()
                curr_price *= fx
                prev *= fx
            curr_val = qty * curr_price
            day_chg = qty * (curr_price - prev)
            day_chg_pct = float(pinfo.get("change_pct") or 0.0)
            price_missing = False
        else:
            curr_price = None
            curr_val = invested
            day_chg = 0.0
            day_chg_pct = 0.0
            price_missing = True
            warnings.append(
                f"Live price unavailable for {sym} ({pinfo.get('yahoo_symbol', sym)}); valued at cost."
            )

        pnl = curr_val - invested
        pnl_pct = (pnl / invested * 100.0) if invested > 0 else 0.0

        equity_invested += invested
        equity_current_value += curr_val
        equity_day_change += day_chg

        equity_holdings.append(
            {
                "asset_class": "EQUITY",
                "asset_type": str(row.get("asset_type") or "EQUITY").strip().upper(),
                "owner": row.get("owner", ""),
                "account_id": row.get("account_id"),
                "account_name": row.get("account_name", ""),
                "symbol": sym,
                "yahoo_symbol": pinfo.get("yahoo_symbol", sym),
                "isin": row.get("isin", ""),
                "company_name": row.get("company_name") or sym,
                "region": str(row.get("region") or "India").strip(),
                "advisory_source": str(row.get("advisory_source") or "Self").strip(),
                "advisory_notes": str(row.get("advisory_notes") or "").strip(),
                "quantity": round(qty, 6),
                "avg_price": round(avg_price, 4),
                "invested_value": round(invested, 2),
                "current_price": round(curr_price, 4) if curr_price is not None else None,
                "prev_close": round(float(prev_close), 4) if prev_close is not None else None,
                "current_value": round(curr_val, 2),
                "unrealized_pnl": round(pnl, 2),
                "unrealized_pnl_pct": round(pnl_pct, 2),
                "day_change": round(day_chg, 2),
                "day_change_pct": round(day_chg_pct, 2),
                "weight_pct": 0.0,
                "price_missing": price_missing,
                "currency": "INR",
            }
        )

    mf_holdings_out: list[dict[str, Any]] = []
    mf_invested = 0.0
    mf_current_value = 0.0

    for m in mf_rows:
        units = float(m.get("units", 0.0))
        extra = m.get("extra_data") if isinstance(m.get("extra_data"), dict) else {}
        cost_ccy = str(extra.get("cost_currency") or extra.get("currency") or "INR").strip().upper()
        avg_nav = float(m.get("avg_nav", 0.0))
        invested = float(m.get("invested_value") or round(units * avg_nav, 2))
        if cost_ccy == "USD":
            fx = _get_fx()
            avg_nav *= fx
            invested *= fx

        key = (str(m.get("amfi_code", "")).strip(), str(m.get("scheme_name", "")).strip())
        nav_info = mf_nav_cache.get(key)
        live_nav_raw = nav_info.get("nav") if (nav_info and nav_info.get("nav") is not None) else None
        live_ccy = "INR"
        if live_nav_raw is None and extra.get("manual_ltp") is not None:
            try:
                live_nav_raw = float(extra["manual_ltp"])
                live_ccy = str(
                    extra.get("live_currency") or extra.get("currency") or cost_ccy or "INR"
                ).strip().upper()
            except (TypeError, ValueError):
                live_nav_raw = None

        if live_nav_raw is not None:
            curr_nav = float(live_nav_raw)
            if live_ccy == "USD":
                curr_nav *= _get_fx()
            curr_val = units * curr_nav
            price_missing = False
            resolved_code = (nav_info.get("scheme_code") if nav_info else None) or key[0]
            nav_date = (nav_info.get("last_updated") if nav_info else None) or str(extra.get("nav_date") or "")
        else:
            curr_nav = None
            curr_val = invested
            price_missing = True
            resolved_code = key[0]
            nav_date = ""
            warnings.append(f"Latest NAV unavailable for '{key[1]}'; valued at cost.")

        pnl = curr_val - invested
        pnl_pct = (pnl / invested * 100.0) if invested > 0 else 0.0

        mf_invested += invested
        mf_current_value += curr_val

        mf_holdings_out.append(
            {
                "asset_class": "MF",
                "owner": m.get("owner", ""),
                "account_id": m.get("account_id"),
                "account_name": m.get("account_name", ""),
                "symbol": resolved_code or key[1],
                "scheme_name": key[1],
                "amfi_code": resolved_code,
                "folio_number": m.get("folio_number", ""),
                "isin": m.get("isin", ""),
                "company_name": key[1],
                "region": str(m.get("region") or "India").strip(),
                "advisory_source": str(m.get("advisory_source") or "Self").strip(),
                "advisory_notes": str(m.get("advisory_notes") or "").strip(),
                "quantity": round(units, 6),
                "avg_price": round(avg_nav, 4),
                "invested_value": round(invested, 2),
                "current_price": round(curr_nav, 4) if curr_nav is not None else None,
                "current_value": round(curr_val, 2),
                "unrealized_pnl": round(pnl, 2),
                "unrealized_pnl_pct": round(pnl_pct, 2),
                "day_change": 0.0,
                "day_change_pct": 0.0,
                "weight_pct": 0.0,
                "price_missing": price_missing,
                "nav_date": nav_date,
                "currency": "INR",
            }
        )

    total_invested = equity_invested + mf_invested
    total_current = equity_current_value + mf_current_value
    total_pnl = total_current - total_invested
    total_pnl_pct = (total_pnl / total_invested * 100.0) if total_invested > 0 else 0.0
    prev_total = total_current - equity_day_change
    total_day_change_pct = (equity_day_change / prev_total * 100.0) if prev_total > 0 else 0.0

    combined = equity_holdings + mf_holdings_out
    for item in combined:
        item["weight_pct"] = (
            round(item["current_value"] / total_current * 100.0, 2) if total_current > 0 else 0.0
        )

    combined.sort(key=lambda x: x["current_value"], reverse=True)
    equity_holdings.sort(key=lambda x: x["current_value"], reverse=True)
    mf_holdings_out.sort(key=lambda x: x["current_value"], reverse=True)

    today = date.today()
    overall_xirr: float | None = None
    equity_xirr: float | None = None
    if include_xirr:
        overall_xirr, equity_xirr, xirr_notes = _compute_portfolio_xirr_from_transactions(
            owner=owner,
            excluded=excluded_set,
            include_mf=include_mf,
            equity_current_value=equity_current_value,
            mf_current_value=mf_current_value,
            as_of=today,
            db_path=db_path,
        )
        warnings.extend(xirr_notes)

    if live_prices and (latest_prices or mf_nav_cache):
        save_disk_price_cache(latest_prices, mf_nav_cache, usdinr_rate)

    return {
        "owner": owner.strip().title() if owner and owner.strip().lower() not in ("all", "combined", "both", "*") else "Combined",
        "as_of_date": today.isoformat(),
        "fetched_at": pd.Timestamp.now().strftime("%H:%M") if live_prices else (cached_at_label or "cached"),
        "is_live": live_prices,
        "totals": {
            "invested": round(total_invested, 2),
            "current_value": round(total_current, 2),
            "pnl": round(total_pnl, 2),
            "pnl_pct": round(total_pnl_pct, 2),
            "day_change": round(equity_day_change, 2),
            "day_change_pct": round(total_day_change_pct, 2),
            "xirr": round(overall_xirr, 6) if overall_xirr is not None else None,
            "equity_xirr": round(equity_xirr, 6) if equity_xirr is not None else None,
            "equity_invested": round(equity_invested, 2),
            "equity_current_value": round(equity_current_value, 2),
            "mf_invested": round(mf_invested, 2),
            "mf_current_value": round(mf_current_value, 2),
            "holdings_count": len(equity_holdings),
            "mf_count": len(mf_holdings_out),
        },
        "equity_holdings": equity_holdings,
        "mf_holdings": mf_holdings_out,
        "holdings": combined,
        "excluded_symbols": excluded_list,
        "warnings": list(dict.fromkeys(warnings)),
    }


def _empty_benchmark_response(
    owner_label: str,
    mode: str,
    benchmark_key: str,
    benchmark_label: str,
    start_iso: str,
    end_iso: str,
    excluded_list: list[str],
    included_symbols: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    return {
        "summary": {
            "owner": owner_label,
            "mode": mode,
            "benchmark_key": benchmark_key,
            "benchmark_label": benchmark_label,
            "start_date": start_iso,
            "end_date": end_iso,
            "portfolio_start_value": 0.0,
            "portfolio_end_value": 0.0,
            "net_invested": 0.0,
            "portfolio_simple_return_pct": None,
            "portfolio_twr_pct": None,
            "portfolio_xirr": None,
            "benchmark_matched_value": None,
            "benchmark_simple_return_pct": None,
            "benchmark_twr_pct": None,
            "benchmark_xirr": None,
            "alpha_twr_pct": None,
            "alpha_xirr_pct": None,
        },
        "timeseries": [],
        "included_symbols": included_symbols,
        "excluded_symbols": excluded_list,
        "warnings": list(dict.fromkeys(warnings)),
    }


def _build_split_multiplier_fn(
    symbols: list[str],
    earliest_date: str,
    adjust_for_splits: bool,
    db_path: Path | str | None,
) -> dict[str, pd.Series]:
    if not adjust_for_splits or not symbols:
        return {}
    from concurrent.futures import ThreadPoolExecutor

    max_workers = min(10, len(symbols))
    splits_map: dict[str, pd.Series] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            sym: pool.submit(fetch_stock_splits, sym, earliest_date, db_path)
            for sym in symbols
        }
        for sym, fut in futures.items():
            try:
                splits_map[sym] = fut.result()
            except Exception:
                splits_map[sym] = pd.Series(dtype=float)
    return splits_map


def _future_split_factor(splits: pd.Series | None, tx_date: date) -> float:
    if splits is None or splits.empty:
        return 1.0
    ts = pd.Timestamp(tx_date)
    later = splits[splits.index > ts]
    if later.empty:
        return 1.0
    factor = float(later.prod())
    return factor if factor > 0 else 1.0


def _has_matching_yf_split(splits: pd.Series | None, tx_date: date, window_days: int = 10) -> bool:
    if splits is None or splits.empty:
        return False
    ts = pd.Timestamp(tx_date)
    diff = (splits.index - ts).days
    return bool(((diff >= -window_days) & (diff <= window_days)).any())


def compare_portfolio_vs_benchmark(
    owner: str | None = None,
    benchmark_key: str = "NIFTY_MIDCAP_150",
    start_date: str | None = None,
    end_date: str | None = None,
    exclude_symbols: list[str] | None = None,
    adjust_for_splits: bool = True,
    region: str | None = None,
    advisory_source: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Compare equity portfolio returns vs. a benchmark index over `[start_date, end_date]`.

    Uses baseline-aware transaction replay (with split-adjusted tradebook quantities
    matching Yahoo `auto_adjust=True` prices) when transactions exist, or falls back
    to backtesting current holdings if no transactions are recorded.
    """
    owner_label = (
        owner.strip().title()
        if owner and owner.strip().lower() not in ("all", "combined", "both", "*")
        else "Combined"
    )
    excluded_list = sorted({s.strip().upper() for s in (exclude_symbols or []) if s and s.strip()})
    excluded_set = set(excluded_list)
    region_filter = region.strip().lower() if region and region.strip().lower() not in ("all", "combined", "") else None
    adv_filter = advisory_source.strip().lower() if advisory_source and advisory_source.strip().lower() not in ("all", "combined", "") else None

    benchmark_label = BENCHMARKS.get(benchmark_key, {}).get("label", benchmark_key)
    end_iso = pd.Timestamp(end_date).date().isoformat() if end_date else date.today().isoformat()
    warnings: list[str] = []

    all_baselines = query_holding_baselines(owner=owner, db_path=db_path)
    all_holdings = query_holdings(owner=owner, exclude_symbols=excluded_list, db_path=db_path)

    sym_meta: dict[str, tuple[str, str]] = {}
    for src_row in [*all_holdings, *all_baselines]:
        sym = str(src_row.get("symbol", "")).strip().upper()
        if sym:
            sym_meta[sym] = (
                str(src_row.get("region") or "India").strip(),
                str(src_row.get("advisory_source") or "Self").strip(),
            )

    def _matches_segment(sym: str, row_region: Any, row_adv: Any) -> bool:
        meta_reg, meta_adv = sym_meta.get(sym, ("India", "Self"))
        eff_reg = str(row_region or meta_reg or "India").strip()
        if eff_reg == "India" and meta_reg != "India":
            eff_reg = meta_reg
        eff_adv = str(row_adv or meta_adv or "Self").strip()
        if eff_adv == "Self" and meta_adv != "Self":
            eff_adv = meta_adv
        if region_filter and eff_reg.lower() != region_filter:
            return False
        if adv_filter and eff_adv.lower() != adv_filter:
            return False
        return True

    filtered_baselines = [
        b for b in all_baselines
        if str(b.get("asset_type", "EQUITY")).strip().upper() != "MF"
        and str(b.get("symbol", "")).strip().upper() not in excluded_set
        and _matches_segment(
            str(b.get("symbol", "")).strip().upper(),
            b.get("region"),
            b.get("advisory_source"),
        )
    ]
    account_baselines: dict[int | None, tuple[date, dict[str, float]]] = {}
    acct_dates: dict[int | None, date] = {}
    acct_qtys: dict[int | None, dict[str, float]] = {}
    for b in filtered_baselines:
        aid = int(b["account_id"]) if b.get("account_id") is not None else None
        sym = str(b["symbol"]).strip().upper()
        qmap = acct_qtys.setdefault(aid, {})
        qmap[sym] = qmap.get(sym, 0.0) + float(b.get("quantity", 0.0))
        b_dt = _to_date(b["as_of_date"])
        if aid not in acct_dates or b_dt > acct_dates[aid]:
            acct_dates[aid] = b_dt
    for aid, qmap in acct_qtys.items():
        account_baselines[aid] = (acct_dates[aid], qmap)

    baseline_symbols = {
        sym for _, qmap in account_baselines.values() for sym, q in qmap.items() if q > 1e-9
    }

    raw_txs = query_transactions(owner=owner, end_date=end_iso, db_path=db_path)
    eq_txs = [
        tx for tx in raw_txs
        if str(tx.get("asset_type", "EQUITY")).strip().upper() != "MF"
        and str(tx.get("symbol", "")).strip().upper() not in excluded_set
        and _matches_segment(
            str(tx.get("symbol", "")).strip().upper(),
            tx.get("region"),
            tx.get("advisory_source"),
        )
    ]

    if eq_txs:
        mode = "transactions"
        earliest_tx_date = min(str(tx["trade_date"]) for tx in eq_txs)
        start_iso = pd.Timestamp(start_date).date().isoformat() if start_date else earliest_tx_date
        if start_iso > end_iso:
            warnings.append(f"start_date ({start_iso}) is after end_date ({end_iso}).")
            return _empty_benchmark_response(
                owner_label, mode, benchmark_key, benchmark_label, start_iso, end_iso,
                excluded_list, [], warnings,
            )

        included_symbols = sorted(
            {str(tx["symbol"]).strip().upper() for tx in eq_txs} | baseline_symbols
        )
        split_since = min(earliest_tx_date, start_iso)
        full_price_df = fetch_historical_prices(included_symbols, start_date=split_since, end_date=end_iso, db_path=db_path)
        splits_map = _build_split_multiplier_fn(included_symbols, split_since, adjust_for_splits, db_path)

        # Normalize transactions to adjusted share basis
        norm_txs: list[dict[str, Any]] = []
        for tx in eq_txs:
            sym = str(tx["symbol"]).strip().upper()
            side = str(tx["side"]).strip().upper()
            tx_dt = _to_date(tx["trade_date"])
            raw_qty = float(tx.get("quantity", 0.0))
            raw_price = float(tx.get("price", 0.0))
            raw_amt = float(tx.get("amount") or (raw_qty * raw_price))
            fees = float(tx.get("fees") or 0.0)
            splits_s = splits_map.get(sym)

            remarks = str((tx.get("extra_data") or {}).get("Remarks", "")).strip().lower()
            is_split_row = side == "SPLIT" or (raw_price == 0 and "split" in remarks)
            is_bonus_row = side == "BONUS" or (raw_price == 0 and "bonus" in remarks)

            if adjust_for_splits and is_split_row:
                # Avoid double-counting if Yahoo auto_adjust + splits already accounts for splits
                continue
            if adjust_for_splits and is_bonus_row and _has_matching_yf_split(splits_s, tx_dt):
                # Many 1:1 bonuses appear as 2.0 in Yahoo Finance splits
                continue

            factor = _future_split_factor(splits_s, tx_dt) if adjust_for_splits else 1.0
            adj_qty = raw_qty * factor
            adj_price = (raw_price / factor) if factor > 0 else raw_price
            norm_txs.append(
                {
                    "account_id": int(tx["account_id"]) if tx.get("account_id") is not None else None,
                    "date": tx_dt,
                    "symbol": sym,
                    "side": side,
                    "adj_qty": adj_qty,
                    "adj_price": adj_price,
                    "amount": raw_amt,
                    "fees": fees,
                }
            )

        norm_txs.sort(key=lambda x: x["date"])

        price_df = full_price_df.loc[pd.Timestamp(start_iso) :] if (full_price_df is not None and not full_price_df.empty) else pd.DataFrame()
        if price_df.empty:
            price_df = fetch_historical_prices(included_symbols, start_date=start_iso, end_date=end_iso, db_path=db_path)
        bench_series = fetch_benchmark_series(benchmark_key=benchmark_key, start_date=start_iso, end_date=end_iso)

        return _simulate_transactions_vs_benchmark(
            norm_txs=norm_txs,
            price_df=price_df,
            bench_series=bench_series,
            owner_label=owner_label,
            benchmark_key=benchmark_key,
            benchmark_label=benchmark_label,
            start_iso=start_iso,
            end_iso=end_iso,
            included_symbols=included_symbols,
            excluded_list=excluded_list,
            warnings=warnings,
            account_baselines=account_baselines if account_baselines else None,
            splits_map=splits_map if all_baselines else None,
        )

    # Fallback: current holdings backtest
    mode = "holdings_fallback"
    holdings = [
        h for h in all_holdings
        if _matches_segment(
            str(h.get("symbol", "")).strip().upper(),
            h.get("region"),
            h.get("advisory_source"),
        )
    ]
    if not holdings:
        start_iso = pd.Timestamp(start_date).date().isoformat() if start_date else (
            pd.Timestamp(end_iso) - pd.Timedelta(days=365)
        ).date().isoformat()
        warnings.append("No equity transactions or holdings found for the selected filter.")
        return _empty_benchmark_response(
            owner_label, mode, benchmark_key, benchmark_label, start_iso, end_iso,
            excluded_list, [], warnings,
        )

    if not region_filter and not adv_filter:
        warnings.append("No transaction history found; backtesting current holdings snapshot over the selected window.")
    start_iso = pd.Timestamp(start_date).date().isoformat() if start_date else (
        pd.Timestamp(end_iso) - pd.Timedelta(days=365)
    ).date().isoformat()
    if start_iso > end_iso:
        warnings.append(f"start_date ({start_iso}) is after end_date ({end_iso}).")
        return _empty_benchmark_response(
            owner_label, mode, benchmark_key, benchmark_label, start_iso, end_iso,
            excluded_list, [], warnings,
        )

    qty_map: dict[str, float] = {}
    fallback_price_map: dict[str, float] = {}
    for h in holdings:
        sym = str(h["symbol"]).strip().upper()
        qty_map[sym] = qty_map.get(sym, 0.0) + float(h.get("quantity", 0.0))
        if float(h.get("avg_price", 0.0)) > 0:
            fallback_price_map[sym] = float(h["avg_price"])

    included_symbols = sorted(qty_map.keys())
    price_df = fetch_historical_prices(included_symbols, start_date=start_iso, end_date=end_iso, db_path=db_path)
    bench_series = fetch_benchmark_series(benchmark_key=benchmark_key, start_date=start_iso, end_date=end_iso)

    return _simulate_holdings_vs_benchmark(
        qty_map=qty_map,
        fallback_price_map=fallback_price_map,
        price_df=price_df,
        bench_series=bench_series,
        owner_label=owner_label,
        benchmark_key=benchmark_key,
        benchmark_label=benchmark_label,
        start_iso=start_iso,
        end_iso=end_iso,
        included_symbols=included_symbols,
        excluded_list=excluded_list,
        warnings=warnings,
    )


def _build_trading_calendar(
    price_df: pd.DataFrame,
    bench_series: pd.Series,
    start_iso: str,
    end_iso: str,
) -> pd.DatetimeIndex:
    start_ts = pd.Timestamp(start_iso)
    end_ts = pd.Timestamp(end_iso)
    dates: set[pd.Timestamp] = set()
    if bench_series is not None and not bench_series.empty:
        dates.update(bench_series.index)
    if price_df is not None and not price_df.empty:
        dates.update(price_df.index)
    if not dates:
        return pd.DatetimeIndex([])
    cal = pd.DatetimeIndex(sorted(dates))
    return cal[(cal >= start_ts) & (cal <= end_ts)]


def _prepare_aligned_prices(
    price_df: pd.DataFrame,
    bench_series: pd.Series,
    calendar: pd.DatetimeIndex,
    symbols: list[str],
    warnings: list[str],
    benchmark_key: str,
) -> tuple[pd.DataFrame, pd.Series | None]:
    aligned_cols: dict[str, pd.Series] = {}
    for sym in symbols:
        if price_df is not None and not price_df.empty and sym in price_df.columns:
            s = price_df[sym].reindex(calendar).ffill()
            if s.dropna().empty:
                warnings.append(f"No historical prices found for {sym} in window.")
            aligned_cols[sym] = s
        else:
            aligned_cols[sym] = pd.Series(float("nan"), index=calendar)
            warnings.append(f"No historical prices found for {sym} in window.")
    aligned_prices = pd.DataFrame(aligned_cols, index=calendar)

    aligned_bench: pd.Series | None = None
    if bench_series is not None and not bench_series.empty:
        b = bench_series.reindex(calendar).ffill().bfill()
        if not b.dropna().empty:
            aligned_bench = b
    if aligned_bench is None:
        warnings.append(f"Benchmark series unavailable for {benchmark_key}.")
    return aligned_prices, aligned_bench


def _simulate_transactions_vs_benchmark(
    norm_txs: list[dict[str, Any]],
    price_df: pd.DataFrame,
    bench_series: pd.Series,
    owner_label: str,
    benchmark_key: str,
    benchmark_label: str,
    start_iso: str,
    end_iso: str,
    included_symbols: list[str],
    excluded_list: list[str],
    warnings: list[str],
    baseline_qty_map: dict[str, float] | None = None,
    baseline_date: date | None = None,
    splits_map: dict[str, pd.Series] | None = None,
    account_baselines: dict[int | None, tuple[date, dict[str, float]]] | None = None,
) -> dict[str, Any]:
    calendar = _build_trading_calendar(price_df, bench_series, start_iso, end_iso)
    if calendar.empty:
        warnings.append("No market trading dates available in the selected window.")
        return _empty_benchmark_response(
            owner_label, "transactions", benchmark_key, benchmark_label, start_iso, end_iso,
            excluded_list, included_symbols, warnings,
        )

    aligned_prices, aligned_bench = _prepare_aligned_prices(
        price_df, bench_series, calendar, included_symbols, warnings, benchmark_key
    )

    first_day = calendar[0].date()
    acct_qty_map: dict[int | None, dict[str, float]] = {}
    last_known_price: dict[str, float] = {}

    if account_baselines is None and baseline_qty_map is not None and baseline_date is not None:
        account_baselines = {None: (baseline_date, baseline_qty_map)}

    def apply_tx(tx: dict[str, Any]) -> float:
        """Apply a transaction to its account's qty_map and return net external capital inflow (+buy / -sell / -div)."""
        aid = tx.get("account_id")
        qmap = acct_qty_map.setdefault(aid, {})
        sym = tx["symbol"]
        side = tx["side"]
        adj_qty = tx["adj_qty"]
        amt = tx["amount"]
        fees = tx["fees"]
        if tx["adj_price"] > 0:
            last_known_price[sym] = tx["adj_price"]

        if side == "BUY":
            qmap[sym] = qmap.get(sym, 0.0) + adj_qty
            return amt + fees
        if side == "SELL":
            held = qmap.get(sym, 0.0)
            qmap[sym] = max(0.0, held - adj_qty)
            return -(max(amt - fees, 0.0))
        if side == "DIVIDEND":
            return -amt
        if side in ("BONUS", "SPLIT"):
            qmap[sym] = qmap.get(sym, 0.0) + adj_qty
            return 0.0
        return 0.0

    # Initialize each account independently using its own baseline (or pre-window replay if no baseline)
    for aid, (b_date, b_qmap) in (account_baselines or {}).items():
        qmap = acct_qty_map.setdefault(aid, {})
        for sym, bq in b_qmap.items():
            factor = _future_split_factor((splits_map or {}).get(sym), b_date)
            qmap[sym] = float(bq) * factor

    tx_idx = 0
    for tx in norm_txs:
        aid = tx.get("account_id")
        if account_baselines and aid in account_baselines:
            b_date = account_baselines[aid][0]
            if first_day <= b_date:
                if tx["date"] < first_day:
                    if tx["adj_price"] > 0:
                        last_known_price[tx["symbol"]] = tx["adj_price"]
                elif tx["date"] <= b_date:
                    qmap = acct_qty_map.setdefault(aid, {})
                    sym = tx["symbol"]
                    if tx["adj_price"] > 0:
                        last_known_price[sym] = tx["adj_price"]
                    if tx["side"] in ("BUY", "BONUS", "SPLIT"):
                        qmap[sym] = qmap.get(sym, 0.0) - tx["adj_qty"]
                    elif tx["side"] == "SELL":
                        qmap[sym] = qmap.get(sym, 0.0) + tx["adj_qty"]
            else:
                if b_date < tx["date"] < first_day:
                    apply_tx(tx)
        else:
            if tx["date"] < first_day:
                apply_tx(tx)

    for qmap in acct_qty_map.values():
        for sym in list(qmap.keys()):
            if qmap[sym] < 1e-6:
                qmap[sym] = 0.0

    while tx_idx < len(norm_txs) and norm_txs[tx_idx]["date"] < first_day:
        tx_idx += 1

    def mark_portfolio(ts: pd.Timestamp) -> float:
        total = 0.0
        sym_totals: dict[str, float] = {}
        for qmap in acct_qty_map.values():
            for sym, q in qmap.items():
                if q > 1e-9:
                    sym_totals[sym] = sym_totals.get(sym, 0.0) + q
        for sym, q in sym_totals.items():
            px = aligned_prices.at[ts, sym]
            if pd.notna(px) and float(px) > 0:
                last_known_price[sym] = float(px)
                total += q * float(px)
            elif sym in last_known_price:
                total += q * last_known_price[sym]
        return total

    opening_value = mark_portfolio(calendar[0])
    net_invested = opening_value
    total_capital_in = opening_value
    total_capital_out = 0.0

    bench_units = 0.0
    bench_base_price: float | None = None
    if aligned_bench is not None and opening_value > 0:
        b0 = float(aligned_bench.iloc[0])
        if b0 > 0:
            bench_units = opening_value / b0
            bench_base_price = b0

    xirr_port_cfs: list[tuple[date, float]] = []
    xirr_bench_cfs: list[tuple[date, float]] = []
    if opening_value > 0:
        xirr_port_cfs.append((first_day, -opening_value))
        xirr_bench_cfs.append((first_day, -opening_value))

    timeseries: list[dict[str, Any]] = []
    twr_index = 100.0
    prev_value = opening_value
    portfolio_active = opening_value > 0

    for i, ts in enumerate(calendar):
        day_date = ts.date()
        day_ext_flow = 0.0
        while tx_idx < len(norm_txs) and norm_txs[tx_idx]["date"] <= day_date:
            tx = norm_txs[tx_idx]
            flow = apply_tx(tx)
            day_ext_flow += flow
            if flow > 0:
                total_capital_in += flow
                xirr_port_cfs.append((day_date, -flow))
                xirr_bench_cfs.append((day_date, -flow))
            elif flow < 0:
                total_capital_out += -flow
                xirr_port_cfs.append((day_date, -flow))
                xirr_bench_cfs.append((day_date, -flow))
            tx_idx += 1

        net_invested += day_ext_flow
        port_val = mark_portfolio(ts)

        bench_px: float | None = None
        bench_val: float | None = None
        if aligned_bench is not None:
            raw_b = aligned_bench.loc[ts]
            if pd.notna(raw_b) and float(raw_b) > 0:
                bench_px = float(raw_b)
                if day_ext_flow != 0.0:
                    bench_units += day_ext_flow / bench_px
                bench_val = bench_units * bench_px

        # Update TWR
        if not portfolio_active:
            if day_ext_flow > 0 or port_val > 0:
                portfolio_active = True
                if day_ext_flow > 0:
                    daily_ret = (port_val / day_ext_flow) - 1.0
                    twr_index = 100.0 * (1.0 + daily_ret)
                if bench_px is not None and bench_base_price is None:
                    bench_base_price = bench_px
        else:
            if i == 0:
                # Opening portfolio entered on day 0
                denom = prev_value + day_ext_flow
                if denom > 0 and prev_value == 0:
                    twr_index = 100.0 * (port_val / denom)
                elif prev_value > 0:
                    daily_ret = (port_val - day_ext_flow) / prev_value - 1.0
                    twr_index *= 1.0 + daily_ret
            else:
                if prev_value > 0:
                    daily_ret = (port_val - day_ext_flow) / prev_value - 1.0
                    twr_index *= 1.0 + daily_ret
                elif day_ext_flow > 0:
                    daily_ret = (port_val / day_ext_flow) - 1.0
                    twr_index *= 1.0 + daily_ret

        prev_value = port_val

        bench_idx: float | None = None
        bench_ret_pct: float | None = None
        if bench_px is not None and bench_base_price and bench_base_price > 0:
            bench_idx = (bench_px / bench_base_price) * 100.0
            bench_ret_pct = bench_idx - 100.0

        timeseries.append(
            {
                "date": day_date.isoformat(),
                "portfolio_value": round(port_val, 2),
                "net_invested": round(net_invested, 2),
                "benchmark_value": round(bench_val, 2) if bench_val is not None else None,
                "portfolio_index": round(twr_index, 4),
                "benchmark_index": round(bench_idx, 4) if bench_idx is not None else None,
                "portfolio_return_pct": round(twr_index - 100.0, 2),
                "benchmark_return_pct": round(bench_ret_pct, 2) if bench_ret_pct is not None else None,
            }
        )

    end_day = calendar[-1].date()
    end_port_val = timeseries[-1]["portfolio_value"] if timeseries else 0.0
    end_bench_val = timeseries[-1]["benchmark_value"] if timeseries else None

    if end_port_val > 0 or total_capital_out > 0:
        xirr_port_cfs.append((end_day, end_port_val))
    if end_bench_val is not None and (end_bench_val > 0 or total_capital_out > 0):
        xirr_bench_cfs.append((end_day, end_bench_val))

    port_xirr = compute_xirr(xirr_port_cfs)
    bench_xirr = compute_xirr(xirr_bench_cfs) if end_bench_val is not None else None

    port_simple = (
        ((end_port_val + total_capital_out - total_capital_in) / total_capital_in * 100.0)
        if total_capital_in > 0
        else None
    )
    port_twr = (timeseries[-1]["portfolio_return_pct"] if portfolio_active and timeseries else None)
    bench_ret = timeseries[-1]["benchmark_return_pct"] if timeseries else None
    alpha_twr = (round(port_twr - bench_ret, 2) if port_twr is not None and bench_ret is not None else None)
    alpha_xirr = (
        round((port_xirr - bench_xirr) * 100.0, 2)
        if port_xirr is not None and bench_xirr is not None
        else None
    )

    return {
        "summary": {
            "owner": owner_label,
            "mode": "transactions",
            "benchmark_key": benchmark_key,
            "benchmark_label": benchmark_label,
            "start_date": start_iso,
            "end_date": end_iso,
            "portfolio_start_value": round(opening_value, 2),
            "portfolio_end_value": round(end_port_val, 2),
            "net_invested": round(net_invested, 2),
            "portfolio_simple_return_pct": round(port_simple, 2) if port_simple is not None else None,
            "portfolio_twr_pct": round(port_twr, 2) if port_twr is not None else None,
            "portfolio_xirr": round(port_xirr, 6) if port_xirr is not None else None,
            "benchmark_matched_value": round(end_bench_val, 2) if end_bench_val is not None else None,
            "benchmark_simple_return_pct": round(bench_ret, 2) if bench_ret is not None else None,
            "benchmark_twr_pct": round(bench_ret, 2) if bench_ret is not None else None,
            "benchmark_xirr": round(bench_xirr, 6) if bench_xirr is not None else None,
            "alpha_twr_pct": alpha_twr,
            "alpha_xirr_pct": alpha_xirr,
        },
        "timeseries": timeseries,
        "included_symbols": included_symbols,
        "excluded_symbols": excluded_list,
        "warnings": list(dict.fromkeys(warnings)),
    }


def _simulate_holdings_vs_benchmark(
    qty_map: dict[str, float],
    fallback_price_map: dict[str, float],
    price_df: pd.DataFrame,
    bench_series: pd.Series,
    owner_label: str,
    benchmark_key: str,
    benchmark_label: str,
    start_iso: str,
    end_iso: str,
    included_symbols: list[str],
    excluded_list: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    calendar = _build_trading_calendar(price_df, bench_series, start_iso, end_iso)
    if calendar.empty:
        warnings.append("No market trading dates available in the selected window.")
        return _empty_benchmark_response(
            owner_label, "holdings_fallback", benchmark_key, benchmark_label, start_iso, end_iso,
            excluded_list, included_symbols, warnings,
        )

    aligned_prices, aligned_bench = _prepare_aligned_prices(
        price_df, bench_series, calendar, included_symbols, warnings, benchmark_key
    )
    # Small backfill at window start for holiday mismatches
    aligned_prices = aligned_prices.bfill(limit=5)

    def val_on(ts: pd.Timestamp) -> float:
        total = 0.0
        for sym, qty in qty_map.items():
            px = aligned_prices.at[ts, sym]
            if pd.notna(px) and float(px) > 0:
                total += qty * float(px)
            elif sym in fallback_price_map:
                total += qty * fallback_price_map[sym]
        return total

    v0 = val_on(calendar[0])
    b0 = float(aligned_bench.iloc[0]) if aligned_bench is not None and float(aligned_bench.iloc[0]) > 0 else None
    bench_units = (v0 / b0) if (b0 and v0 > 0) else 0.0

    timeseries: list[dict[str, Any]] = []
    for ts in calendar:
        pv = val_on(ts)
        p_idx = (pv / v0 * 100.0) if v0 > 0 else 100.0
        p_ret = p_idx - 100.0

        b_val: float | None = None
        b_idx: float | None = None
        b_ret: float | None = None
        if aligned_bench is not None and b0:
            bx = float(aligned_bench.loc[ts])
            if pd.notna(bx) and bx > 0:
                b_val = bench_units * bx
                b_idx = bx / b0 * 100.0
                b_ret = b_idx - 100.0

        timeseries.append(
            {
                "date": ts.date().isoformat(),
                "portfolio_value": round(pv, 2),
                "net_invested": round(v0, 2),
                "benchmark_value": round(b_val, 2) if b_val is not None else None,
                "portfolio_index": round(p_idx, 4),
                "benchmark_index": round(b_idx, 4) if b_idx is not None else None,
                "portfolio_return_pct": round(p_ret, 2),
                "benchmark_return_pct": round(b_ret, 2) if b_ret is not None else None,
            }
        )

    v_end = timeseries[-1]["portfolio_value"]
    b_end = timeseries[-1]["benchmark_value"]
    d0 = calendar[0].date()
    dn = calendar[-1].date()

    port_xirr = compute_xirr([(d0, -v0), (dn, v_end)]) if v0 > 0 else None
    bench_xirr = compute_xirr([(d0, -v0), (dn, b_end)]) if (v0 > 0 and b_end is not None) else None
    port_ret = timeseries[-1]["portfolio_return_pct"]
    bench_ret = timeseries[-1]["benchmark_return_pct"]
    alpha_twr = round(port_ret - bench_ret, 2) if bench_ret is not None else None
    alpha_xirr = (
        round((port_xirr - bench_xirr) * 100.0, 2)
        if port_xirr is not None and bench_xirr is not None
        else None
    )

    return {
        "summary": {
            "owner": owner_label,
            "mode": "holdings_fallback",
            "benchmark_key": benchmark_key,
            "benchmark_label": benchmark_label,
            "start_date": start_iso,
            "end_date": end_iso,
            "portfolio_start_value": round(v0, 2),
            "portfolio_end_value": round(v_end, 2),
            "net_invested": round(v0, 2),
            "portfolio_simple_return_pct": round(port_ret, 2),
            "portfolio_twr_pct": round(port_ret, 2),
            "portfolio_xirr": round(port_xirr, 6) if port_xirr is not None else None,
            "benchmark_matched_value": round(b_end, 2) if b_end is not None else None,
            "benchmark_simple_return_pct": round(bench_ret, 2) if bench_ret is not None else None,
            "benchmark_twr_pct": round(bench_ret, 2) if bench_ret is not None else None,
            "benchmark_xirr": round(bench_xirr, 6) if bench_xirr is not None else None,
            "alpha_twr_pct": alpha_twr,
            "alpha_xirr_pct": alpha_xirr,
        },
        "timeseries": timeseries,
        "included_symbols": included_symbols,
        "excluded_symbols": excluded_list,
        "warnings": list(dict.fromkeys(warnings)),
    }


def compare_mf_vs_benchmark(
    owner: str | None = None,
    benchmark_key: str = "NIFTY_MIDCAP_150",
    start_date: str | None = None,
    end_date: str | None = None,
    scheme_filter: str | None = None,
    db_path: Path | str | None = None,
    region: str | None = None,
    advisory_source: str | None = None,
) -> dict[str, Any]:
    """Compare mutual fund holdings (all combined or a single scheme) vs a benchmark index."""
    from concurrent.futures import ThreadPoolExecutor

    owner_label = (
        owner.strip().title()
        if owner and owner.strip().lower() not in ("all", "combined", "both", "*")
        else "Combined"
    )
    benchmark_label = BENCHMARKS.get(benchmark_key, {}).get("label", benchmark_key)
    end_iso = pd.Timestamp(end_date).date().isoformat() if end_date else date.today().isoformat()
    start_iso = (
        pd.Timestamp(start_date).date().isoformat()
        if start_date
        else (pd.Timestamp(end_iso) - pd.Timedelta(days=365)).date().isoformat()
    )
    warnings: list[str] = []

    mf_rows = query_mf_holdings(owner=owner, db_path=db_path)
    if region and region.strip():
        reg_l = region.strip().lower()
        mf_rows = [m for m in mf_rows if str(m.get("region") or "India").strip().lower() == reg_l]
    if advisory_source and advisory_source.strip():
        adv_l = advisory_source.strip().lower()
        mf_rows = [m for m in mf_rows if str(m.get("advisory_source") or "Self").strip().lower() == adv_l]
    target_filter = (scheme_filter or "").strip()
    if target_filter and target_filter.upper() != "ALL":
        mf_rows = [
            m for m in mf_rows
            if str(m.get("amfi_code", "")).strip() == target_filter
            or str(m.get("scheme_name", "")).strip().lower() == target_filter.lower()
        ]

    if not mf_rows:
        warnings.append("No mutual fund holdings found for the selected filter.")
        return _empty_benchmark_response(
            owner_label, "mf_holdings", benchmark_key, benchmark_label, start_iso, end_iso,
            [], [], warnings,
        )

    # Aggregate units by scheme key (amfi_code or scheme_name), skipping non-AMFI snapshot funds
    units_map: dict[str, float] = {}
    meta_map: dict[str, tuple[str, str]] = {}
    for m in mf_rows:
        code = str(m.get("amfi_code", "")).strip()
        sname = str(m.get("scheme_name", "")).strip()
        extra = m.get("extra_data") if isinstance(m.get("extra_data"), dict) else {}
        if extra.get("manual_ltp") is not None and (not code or not code.isdigit()):
            warnings.append(f"Daily historical NAV curve unavailable for non-AMFI fund '{sname}'.")
            continue
        key = code or sname
        units_map[key] = units_map.get(key, 0.0) + float(m.get("units", 0.0))
        meta_map[key] = (code, sname)

    keys = sorted(units_map.keys())
    if not keys:
        return _empty_benchmark_response(
            owner_label, "mf_holdings", benchmark_key, benchmark_label, start_iso, end_iso,
            [], [], warnings,
        )
    nav_series_map: dict[str, pd.Series] = {}
    pool = ThreadPoolExecutor(max_workers=min(6, len(keys)))
    timed_out = False
    try:
        futs = {
            k: pool.submit(fetch_mf_historical_nav, meta_map[k][0], meta_map[k][1], start_iso, end_iso)
            for k in keys
        }
        for k, fut in futs.items():
            try:
                s = fut.result(timeout=20)
                if s is not None and not s.empty:
                    nav_series_map[k] = s
                else:
                    warnings.append(f"Historical NAV unavailable for '{meta_map[k][1]}'.")
            except Exception:
                timed_out = True
                warnings.append(f"Historical NAV unavailable for '{meta_map[k][1]}'.")
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

    if not nav_series_map:
        return _empty_benchmark_response(
            owner_label, "mf_holdings", benchmark_key, benchmark_label, start_iso, end_iso,
            [], [meta_map[k][1] for k in keys], warnings,
        )

    # Adjust effective start if selected MF(s) launched after requested start_iso
    if len(nav_series_map) == 1:
        only_series = next(iter(nav_series_map.values()))
        earliest_nav = only_series.index.min().date().isoformat()
        if earliest_nav > start_iso:
            warnings.append(f"NAV history starts on {earliest_nav}; comparison adjusted to {earliest_nav}.")
            start_iso = earliest_nav
    else:
        # For combined MFs, begin once the largest-unit fund has NAV data
        largest_k = max(nav_series_map.keys(), key=lambda k: units_map[k] * float(nav_series_map[k].iloc[-1]))
        earliest_major = nav_series_map[largest_k].index.min().date().isoformat()
        if earliest_major > start_iso:
            warnings.append(f"Primary MF NAV history starts on {earliest_major}; comparison adjusted to {earliest_major}.")
            start_iso = earliest_major

    nav_df = pd.DataFrame(nav_series_map)
    bench_series = fetch_benchmark_series(benchmark_key=benchmark_key, start_date=start_iso, end_date=end_iso)

    included_labels = [meta_map[k][1] or k for k in keys if k in nav_series_map]
    # Value each fund at its available NAV (or earliest NAV if a smaller fund launched mid-window)
    calendar = _build_trading_calendar(nav_df, bench_series, start_iso, end_iso)
    if calendar.empty:
        warnings.append("No overlapping NAV dates available in the selected window.")
        return _empty_benchmark_response(
            owner_label, "mf_holdings", benchmark_key, benchmark_label, start_iso, end_iso,
            [], included_labels, warnings,
        )

    # Forward-fill missing holiday gaps ONLY (do NOT back-fill pre-launch dates; new launches enter via TWR chaining)
    aligned_navs = nav_df.reindex(calendar).ffill()
    aligned_bench = (
        bench_series.reindex(calendar).ffill().bfill()
        if bench_series is not None and not bench_series.empty
        else None
    )

    def _active_values(ts: pd.Timestamp) -> dict[str, float]:
        out: dict[str, float] = {}
        for k, s_nav in aligned_navs.items():
            px = s_nav.loc[ts]
            if pd.notna(px) and float(px) > 0:
                out[k] = units_map[k] * float(px)
        return out

    prev_vals = _active_values(calendar[0])
    v0 = sum(prev_vals.values())
    net_inv = v0
    b0 = float(aligned_bench.iloc[0]) if (aligned_bench is not None and not aligned_bench.dropna().empty and float(aligned_bench.iloc[0]) > 0) else None
    bench_units = (v0 / b0) if (b0 and v0 > 0) else 0.0
    twr_index = 100.0
    xirr_p_cfs: list[tuple[date, float]] = [(calendar[0].date(), -v0)] if v0 > 0 else []
    xirr_b_cfs: list[tuple[date, float]] = [(calendar[0].date(), -v0)] if (v0 > 0 and b0) else []

    timeseries: list[dict[str, Any]] = []
    for idx_i, ts in enumerate(calendar):
        curr_vals = prev_vals if idx_i == 0 else _active_values(ts)
        pv = sum(curr_vals.values())
        bx = float(aligned_bench.loc[ts]) if aligned_bench is not None else float("nan")
        has_bx = pd.notna(bx) and bx > 0

        if idx_i > 0:
            prev_active_sum = sum(prev_vals.values())
            same_active_sum = sum(curr_vals[k] for k in prev_vals if k in curr_vals)
            new_launch_sum = sum(v for k, v in curr_vals.items() if k not in prev_vals)
            if prev_active_sum > 0:
                twr_index *= same_active_sum / prev_active_sum
            elif pv > 0 and v0 <= 0:
                v0 = pv
            if new_launch_sum > 0:
                net_inv += new_launch_sum
                xirr_p_cfs.append((ts.date(), -new_launch_sum))
                if has_bx:
                    bench_units += new_launch_sum / bx
                    xirr_b_cfs.append((ts.date(), -new_launch_sum))

        prev_vals = curr_vals
        p_idx = twr_index
        p_ret = p_idx - 100.0

        b_val: float | None = None
        b_idx: float | None = None
        b_ret: float | None = None
        if has_bx and b0:
            b_val = bench_units * bx
            b_idx = bx / b0 * 100.0
            b_ret = b_idx - 100.0

        timeseries.append(
            {
                "date": ts.date().isoformat(),
                "portfolio_value": round(pv, 2),
                "net_invested": round(net_inv, 2),
                "benchmark_value": round(b_val, 2) if b_val is not None else None,
                "portfolio_index": round(p_idx, 4),
                "benchmark_index": round(b_idx, 4) if b_idx is not None else None,
                "portfolio_return_pct": round(p_ret, 2),
                "benchmark_return_pct": round(b_ret, 2) if b_ret is not None else None,
            }
        )

    v_end = timeseries[-1]["portfolio_value"]
    b_end = timeseries[-1]["benchmark_value"]
    dn = calendar[-1].date()
    port_xirr = compute_xirr(xirr_p_cfs + [(dn, v_end)]) if (xirr_p_cfs and v_end >= 0) else None
    bench_xirr = compute_xirr(xirr_b_cfs + [(dn, b_end)]) if (xirr_b_cfs and b_end is not None) else None
    port_ret = timeseries[-1]["portfolio_return_pct"]
    bench_ret = timeseries[-1]["benchmark_return_pct"]
    alpha_twr = round(port_ret - bench_ret, 2) if bench_ret is not None else None
    alpha_xirr = (
        round((port_xirr - bench_xirr) * 100.0, 2)
        if port_xirr is not None and bench_xirr is not None
        else None
    )

    return {
        "summary": {
            "owner": owner_label,
            "mode": "mf_holdings",
            "benchmark_key": benchmark_key,
            "benchmark_label": benchmark_label,
            "start_date": start_iso,
            "end_date": end_iso,
            "portfolio_start_value": round(v0, 2),
            "portfolio_end_value": round(v_end, 2),
            "net_invested": round(net_inv, 2),
            "portfolio_simple_return_pct": round(port_ret, 2),
            "portfolio_twr_pct": round(port_ret, 2),
            "portfolio_xirr": round(port_xirr, 6) if port_xirr is not None else None,
            "benchmark_matched_value": round(b_end, 2) if b_end is not None else None,
            "benchmark_simple_return_pct": round(bench_ret, 2) if bench_ret is not None else None,
            "benchmark_twr_pct": round(bench_ret, 2) if bench_ret is not None else None,
            "benchmark_xirr": round(bench_xirr, 6) if bench_xirr is not None else None,
            "alpha_twr_pct": alpha_twr,
            "alpha_xirr_pct": alpha_xirr,
        },
        "timeseries": timeseries,
        "included_symbols": included_labels,
        "excluded_symbols": [],
        "warnings": list(dict.fromkeys(warnings)),
    }


def compare_combined_portfolio_vs_benchmark(
    owner: str | None = None,
    benchmark_key: str = "NIFTY_MIDCAP_150",
    secondary_benchmark_key: str | None = "NIFTY_50",
    start_date: str | None = None,
    end_date: str | None = None,
    exclude_symbols: list[str] | None = None,
    adjust_for_splits: bool = True,
    region: str | None = None,
    advisory_source: str | None = None,
    include_mf: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Compare Equities + ETFs + Mutual Funds (or Equities-only) against primary & secondary benchmarks."""
    from concurrent.futures import ThreadPoolExecutor
    from core.market_data import fetch_benchmark_series, fetch_usdinr_rate

    end_iso = pd.Timestamp(end_date).date().isoformat() if end_date else date.today().isoformat()
    start_iso = (
        pd.Timestamp(start_date).date().isoformat()
        if start_date
        else (pd.Timestamp(end_iso) - pd.Timedelta(days=365)).date().isoformat()
    )
    sec_key = secondary_benchmark_key if (secondary_benchmark_key and secondary_benchmark_key != benchmark_key) else None
    sec_label = BENCHMARKS.get(sec_key, {}).get("label", sec_key) if sec_key else None

    with ThreadPoolExecutor(max_workers=3) as pool:
        eq_fut = pool.submit(
            compare_portfolio_vs_benchmark,
            owner=owner,
            benchmark_key=benchmark_key,
            start_date=start_iso,
            end_date=end_iso,
            exclude_symbols=exclude_symbols,
            adjust_for_splits=adjust_for_splits,
            db_path=db_path,
            region=region,
            advisory_source=advisory_source,
        )
        mf_fut = (
            pool.submit(
                compare_mf_vs_benchmark,
                owner=owner,
                benchmark_key=benchmark_key,
                start_date=start_iso,
                end_date=end_iso,
                scheme_filter="ALL",
                db_path=db_path,
                region=region,
                advisory_source=advisory_source,
            )
            if include_mf
            else None
        )
        sec_fut = (
            pool.submit(fetch_benchmark_series, sec_key, start_iso, end_iso)
            if sec_key
            else None
        )

        eq_res = eq_fut.result()
        mf_res = mf_fut.result() if mf_fut is not None else None
        sec_ser = None
        if sec_fut is not None:
            try:
                sec_ser = sec_fut.result()
            except Exception as exc:
                logger.warning("Secondary benchmark fetch failed (%s): %s", sec_key, exc)

    # Include static non-AMFI MF value (e.g. PPFAS GIFT City USD) when include_mf=True
    static_mf_inr = 0.0
    if include_mf:
        mf_rows = query_mf_holdings(owner=owner, db_path=db_path)
        if region and region.strip():
            reg_l = region.strip().lower()
            mf_rows = [m for m in mf_rows if str(m.get("region") or "India").strip().lower() == reg_l]
        if advisory_source and advisory_source.strip():
            adv_l = advisory_source.strip().lower()
            mf_rows = [m for m in mf_rows if str(m.get("advisory_source") or "Self").strip().lower() == adv_l]
        usdinr: float | None = None
        for m in mf_rows:
            code = str(m.get("amfi_code") or "").strip()
            extra = m.get("extra_data") if isinstance(m.get("extra_data"), dict) else {}
            if extra.get("manual_ltp") is not None and (not code or not code.isdigit()):
                raw_val = float(m.get("units") or 0.0) * float(extra.get("manual_ltp") or m.get("avg_nav") or 0.0)
                if str(extra.get("live_currency") or extra.get("cost_currency") or "").upper() == "USD":
                    if usdinr is None:
                        usdinr = fetch_usdinr_rate() or 85.0
                    raw_val *= usdinr
                static_mf_inr += raw_val

    eq_ts = eq_res.get("timeseries") or []
    mf_ts = (mf_res.get("timeseries") or []) if mf_res else []

    eq_map = {str(r["date"]): r for r in eq_ts}
    mf_map = {str(r["date"]): r for r in mf_ts}

    all_dates = sorted(set(eq_map.keys()) | set(mf_map.keys()))
    if not all_dates:
        out = dict(eq_res)
        out["summary"] = dict(eq_res["summary"], secondary_benchmark_label=sec_label)
        return out

    # Forward-fill / backfill daily equity & MF values and TWR indices onto unified calendar
    dt_index = pd.to_datetime(all_dates)
    eq_ser = pd.Series({pd.Timestamp(d): float(eq_map[d]["portfolio_value"]) for d in eq_map}).reindex(dt_index).ffill().bfill() if eq_map else pd.Series(0.0, index=dt_index)
    eq_idx_ser = pd.Series({pd.Timestamp(d): float(eq_map[d]["portfolio_index"]) for d in eq_map}).reindex(dt_index).ffill().bfill() if eq_map else pd.Series(100.0, index=dt_index)
    mf_ser = pd.Series({pd.Timestamp(d): float(mf_map[d]["portfolio_value"]) for d in mf_map}).reindex(dt_index).ffill().bfill() if mf_map else pd.Series(0.0, index=dt_index)
    mf_idx_ser = pd.Series({pd.Timestamp(d): float(mf_map[d]["portfolio_index"]) for d in mf_map}).reindex(dt_index).ffill().bfill() if mf_map else pd.Series(100.0, index=dt_index)
    bench_ser = pd.Series({pd.Timestamp(d): float(eq_map[d]["benchmark_index"]) for d in eq_map if eq_map[d].get("benchmark_index") is not None}).reindex(dt_index).ffill().bfill() if eq_map else pd.Series(dtype=float)
    if bench_ser.empty and mf_map:
        bench_ser = pd.Series({pd.Timestamp(d): float(mf_map[d]["benchmark_index"]) for d in mf_map if mf_map[d].get("benchmark_index") is not None}).reindex(dt_index).ffill().bfill()

    sec_aligned = None
    if sec_ser is not None and not sec_ser.empty:
        sec_aligned = sec_ser.reindex(dt_index).ffill().bfill()

    total_ser = eq_ser + mf_ser + static_mf_inr
    v0 = float(total_ser.iloc[0]) if not total_ser.empty else 0.0
    v_end = float(total_ser.iloc[-1]) if not total_ser.empty else 0.0
    b0 = float(bench_ser.iloc[0]) if (not bench_ser.empty and float(bench_ser.iloc[0]) > 0) else None
    s0 = float(sec_aligned.iloc[0]) if (sec_aligned is not None and not sec_aligned.dropna().empty and float(sec_aligned.iloc[0]) > 0) else None

    # Chain daily value-weighted TWR returns from eq_idx_ser & mf_idx_ser so cashflows/sales never cause fake cliffs
    combined_ts: list[dict[str, Any]] = []
    cur_p_idx = 100.0
    for i, dt_ts in enumerate(dt_index):
        d_str = dt_ts.date().isoformat()
        pv = float(total_ser.loc[dt_ts])
        if include_mf and mf_ts:
            if i > 0:
                prev_ts = dt_index[i - 1]
                prev_eq_v = float(eq_ser.loc[prev_ts])
                prev_mf_v = float(mf_ser.loc[prev_ts])
                prev_tot = prev_eq_v + prev_mf_v + static_mf_inr
                prev_eq_i = float(eq_idx_ser.loc[prev_ts])
                prev_mf_i = float(mf_idx_ser.loc[prev_ts])
                eq_r = ((float(eq_idx_ser.loc[dt_ts]) / prev_eq_i) - 1.0) if prev_eq_i > 0 else 0.0
                mf_r = ((float(mf_idx_ser.loc[dt_ts]) / prev_mf_i) - 1.0) if prev_mf_i > 0 else 0.0
                if prev_tot > 0:
                    w_eq = prev_eq_v / prev_tot
                    w_mf = prev_mf_v / prev_tot
                    cur_p_idx *= 1.0 + (w_eq * eq_r + w_mf * mf_r)
            p_idx = cur_p_idx
        else:
            p_idx = float(eq_map[d_str]["portfolio_index"]) if d_str in eq_map else ((pv / v0 * 100.0) if v0 > 0 else 100.0)
        p_ret = p_idx - 100.0

        b_idx = (float(bench_ser.loc[dt_ts]) / b0 * 100.0) if (b0 and dt_ts in bench_ser.index and pd.notna(bench_ser.loc[dt_ts])) else None
        b_ret = (b_idx - 100.0) if b_idx is not None else None
        b_val = (v0 * (b_idx / 100.0)) if (b_idx is not None and v0 > 0) else None

        s_idx = (float(sec_aligned.loc[dt_ts]) / s0 * 100.0) if (s0 and sec_aligned is not None and pd.notna(sec_aligned.loc[dt_ts])) else None
        s_ret = (s_idx - 100.0) if s_idx is not None else None

        combined_ts.append(
            {
                "date": d_str,
                "portfolio_value": round(pv, 2),
                "portfolio_index": round(p_idx, 2),
                "portfolio_return_pct": round(p_ret, 2),
                "benchmark_value": round(b_val, 2) if b_val is not None else None,
                "benchmark_index": round(b_idx, 2) if b_idx is not None else None,
                "benchmark_return_pct": round(b_ret, 2) if b_ret is not None else None,
                "secondary_benchmark_index": round(s_idx, 2) if s_idx is not None else None,
                "secondary_benchmark_return_pct": round(s_ret, 2) if s_ret is not None else None,
            }
        )

    last_row = combined_ts[-1]
    port_twr = float(last_row["portfolio_return_pct"])
    bench_twr = last_row["benchmark_return_pct"]
    sec_twr = last_row["secondary_benchmark_return_pct"]
    alpha_twr = round(port_twr - float(bench_twr), 2) if bench_twr is not None else None

    eq_sum = dict(eq_res.get("summary") or {})
    warns = list(eq_res.get("warnings") or [])
    if mf_res and mf_res.get("warnings"):
        warns.extend(mf_res["warnings"])
    if include_mf and mf_ts:
        warns.append("MF sleeve is simulated using current units × historical AMFI NAVs (snapshot unit replay).")

    comb_net_inv = float(eq_sum.get("net_invested") or 0.0) + (
        float((mf_res or {}).get("summary", {}).get("net_invested") or 0.0) if (include_mf and mf_ts) else 0.0
    ) + static_mf_inr
    summary = {
        **eq_sum,
        "portfolio_start_value": round(v0, 2),
        "portfolio_end_value": round(v_end, 2),
        "net_invested": round(comb_net_inv, 2),
        "portfolio_twr_pct": round(port_twr, 2),
        "benchmark_matched_value": last_row["benchmark_value"],
        "benchmark_twr_pct": round(float(bench_twr), 2) if bench_twr is not None else None,
        "secondary_benchmark_key": sec_key,
        "secondary_benchmark_label": sec_label,
        "secondary_benchmark_twr_pct": round(float(sec_twr), 2) if sec_twr is not None else None,
        "alpha_twr_pct": alpha_twr,
        "include_mf": include_mf,
    }
    return {
        "summary": summary,
        "timeseries": combined_ts,
        "included_symbols": eq_res.get("included_symbols", []),
        "excluded_symbols": eq_res.get("excluded_symbols", []),
        "warnings": list(dict.fromkeys(warns)),
    }


def compute_cap_distribution(
    holdings: list[dict[str, Any]],
    cap_map: dict[str, dict[str, Any]],
    segment: str = "All Combined",
) -> dict[str, Any]:
    """Compute value-weighted Large/Mid/Small/Cash/Foreign cap distribution."""
    seg = (segment or "All Combined").strip()
    if seg == "Equities Only":
        filtered = [h for h in holdings if h.get("asset_class") == "EQUITY"]
    elif seg == "Mutual Funds Only":
        filtered = [h for h in holdings if h.get("asset_class") == "MF"]
    elif seg == "India Equities":
        filtered = [
            h for h in holdings
            if str(h.get("region") or "India").strip().lower() != "foreign"
        ]
    elif seg in ("All Combined", "All", ""):
        filtered = list(holdings)
    else:
        seg_l = seg.lower()
        filtered = [
            h for h in holdings
            if str(h.get("advisory_source") or "Self").strip().lower() == seg_l
        ]

    large_val = mid_val = small_val = cash_val = foreign_val = unmapped_val = 0.0
    mapped_count = 0
    latest_ts = ""
    by_asset: dict[str, dict[str, Any]] = {}

    for h in filtered:
        val = max(0.0, float(h.get("current_value") or 0.0))
        region = str(h.get("region") or "India").strip().lower()
        is_eq = h.get("asset_class") == "EQUITY"
        key = str(h.get("symbol") if is_eq else h.get("scheme_name") or "").strip().upper()
        cls_name = "EQUITY" if is_eq else "MF"
        if region == "foreign":
            foreign_val += val
            mapped_count += 1
            entry = by_asset.setdefault(
                key or "FOREIGN",
                {
                    "asset_key": key or "FOREIGN",
                    "asset_class": cls_name,
                    "value": 0.0,
                    "large_pct": 0.0,
                    "mid_pct": 0.0,
                    "small_pct": 0.0,
                    "other_pct": 0.0,
                    "is_foreign": True,
                },
            )
            entry["value"] += val
            continue
        cap = cap_map.get(key)
        if not cap:
            unmapped_val += val
            continue
        mapped_count += 1
        ts = str(cap.get("updated_at") or "")
        if ts > latest_ts:
            latest_ts = ts
        lg_p = float(cap.get("large_pct") or 0.0)
        md_p = float(cap.get("mid_pct") or 0.0)
        sm_p = float(cap.get("small_pct") or 0.0)
        ot_p = float(cap.get("other_pct") or 0.0)
        large_val += val * lg_p / 100.0
        mid_val += val * md_p / 100.0
        small_val += val * sm_p / 100.0
        cash_val += val * ot_p / 100.0
        entry = by_asset.setdefault(
            key,
            {
                "asset_key": key,
                "asset_class": cls_name,
                "value": 0.0,
                "large_pct": lg_p,
                "mid_pct": md_p,
                "small_pct": sm_p,
                "other_pct": ot_p,
                "is_foreign": False,
            },
        )
        entry["value"] += val

    mapped_total = large_val + mid_val + small_val + cash_val + foreign_val
    total_val = mapped_total + unmapped_val
    denom = mapped_total if mapped_total > 0 else 1.0
    cash_pct = round(cash_val / denom * 100.0, 2) if mapped_total > 0 else 0.0
    breakdown = sorted(
        (
            {
                **row,
                "value": round(row["value"], 2),
                "weight_pct": round((row["value"] / denom * 100.0) if mapped_total > 0 else 0.0, 2),
            }
            for row in by_asset.values()
        ),
        key=lambda r: r["value"],
        reverse=True,
    )

    return {
        "segment": seg,
        "total_value": round(total_val, 2),
        "mapped_value": round(mapped_total, 2),
        "unmapped_value": round(unmapped_val, 2),
        "large_val": round(large_val, 2),
        "mid_val": round(mid_val, 2),
        "small_val": round(small_val, 2),
        "cash_val": round(cash_val, 2),
        "other_val": round(cash_val, 2),
        "foreign_val": round(foreign_val, 2),
        "large_pct": round(large_val / denom * 100.0, 2) if mapped_total > 0 else 0.0,
        "mid_pct": round(mid_val / denom * 100.0, 2) if mapped_total > 0 else 0.0,
        "small_pct": round(small_val / denom * 100.0, 2) if mapped_total > 0 else 0.0,
        "cash_pct": cash_pct,
        "other_pct": cash_pct,
        "foreign_pct": round(foreign_val / denom * 100.0, 2) if mapped_total > 0 else 0.0,
        "coverage_pct": round(mapped_total / total_val * 100.0, 1) if total_val > 0 else 0.0,
        "mapped_count": mapped_count,
        "total_count": len(filtered),
        "last_updated": latest_ts[:10] if latest_ts else "",
        "breakdown": breakdown,
    }


CATEGORY_PEER_BASKETS: dict[str, tuple[str, ...]] = {
    "Flexi Cap": ("122639", "118955", "120166", "150346", "119076", "149094", "118535"),
    "Mid Cap": ("118989", "119775", "118668", "140228", "120505", "119071", "153326"),
    "Small Cap": ("118778", "125497", "130503", "125354", "145206", "147946", "120828"),
}


def _infer_mf_category(scheme_name: str) -> str:
    low = (scheme_name or "").lower()
    if "flexi" in low or "multi cap" in low or "multicap" in low:
        return "Flexi Cap"
    if "mid cap" in low or "midcap" in low or "mid-cap" in low:
        return "Mid Cap"
    if "small cap" in low or "smallcap" in low:
        return "Small Cap"
    return "Other"


def build_mf_peer_comparison(
    owner: str | None = None,
    window: str = "1Y",
    db_path: Path | str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Fetch 3Y+ NAV history for held MFs, curated category peers, and 4 Nifty indices (50/500/Mid150/Small250)."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from statistics import median

    from config import BENCHMARKS
    from core.market_data import fetch_benchmark_series, fetch_mf_historical_nav

    end_dt = _to_date(end_date) if end_date else date.today()
    start_3y = end_dt - timedelta(days=365 * 3 + 5)
    days_map = {"6M": 182, "1Y": 365, "3Y": 365 * 3}
    win_key = window if window in days_map else "1Y"
    win_start = end_dt - timedelta(days=days_map[win_key])

    mf_rows = query_mf_holdings(owner=owner, db_path=db_path)
    unique_mfs: list[dict[str, str]] = []
    seen_codes: set[str] = set()
    needed_cats: set[str] = set()
    for r in mf_rows:
        code = str(r.get("amfi_code") or "").strip()
        name = str(r.get("scheme_name") or "").strip()
        low_n = name.lower()
        reg = str(r.get("region") or "India").strip().lower()
        if not code.isdigit() or code in seen_codes:
            continue
        # Exclude foreign/global funds and passive index funds (e.g. NASDAQ 100 Index) from active Indian MF peer comparison
        if reg == "foreign" or "nasdaq" in low_n or "index fund" in low_n:
            continue
        seen_codes.add(code)
        cat = _infer_mf_category(name)
        if cat in CATEGORY_PEER_BASKETS:
            needed_cats.add(cat)
        unique_mfs.append({"code": code, "name": name, "category": cat})

    peer_codes: set[str] = set()
    for cat in needed_cats:
        peer_codes.update(CATEGORY_PEER_BASKETS[cat])

    bench_keys = ["NIFTY_50", "NIFTY_500", "NIFTY_MIDCAP_150", "NIFTY_SMALLCAP_250"]
    raw_series: dict[str, tuple[pd.Series, bool, str, str]] = {}
    peer_series: dict[str, pd.Series] = {}

    def _fetch_mf(item: dict[str, str]) -> tuple[str, pd.Series, bool, str, str]:
        s = fetch_mf_historical_nav(
            amfi_code=item["code"],
            scheme_name=item["name"],
            start_date=start_3y.isoformat(),
            end_date=end_dt.isoformat(),
        )
        short = item["name"].split(" - ")[0].replace(" Direct Plan-Growth", "").replace(" Direct Growth", "")
        return item["name"], s, False, short, item["category"]

    def _fetch_peer(pcode: str) -> tuple[str, pd.Series]:
        s = fetch_mf_historical_nav(
            amfi_code=pcode,
            start_date=start_3y.isoformat(),
            end_date=end_dt.isoformat(),
        )
        return pcode, s

    def _fetch_bench(bkey: str) -> tuple[str, pd.Series, bool, str, str]:
        s = fetch_benchmark_series(bkey, start_date=start_3y.isoformat(), end_date=end_dt.isoformat())
        label = BENCHMARKS.get(bkey, {}).get("label", bkey)
        return label, s, True, label, "Index"

    extra_peers = [c for c in sorted(peer_codes) if c not in seen_codes]
    with ThreadPoolExecutor(max_workers=12) as pool:
        mf_futs = [pool.submit(_fetch_mf, m) for m in unique_mfs]
        bench_futs = [pool.submit(_fetch_bench, bk) for bk in bench_keys]
        peer_futs = [pool.submit(_fetch_peer, pc) for pc in extra_peers]

        code_to_cat = {m["code"]: m["name"] for m in unique_mfs}
        for fut in mf_futs + bench_futs:
            try:
                full_name, ser, is_bench, short, cat = fut.result()
                if ser is not None and not ser.empty:
                    ser = ser.sort_index()
                    raw_series[full_name] = (ser, is_bench, short, cat)
            except Exception as exc:
                logger.debug("MF peer fetch failed: %s", exc)
        for m_code, m_name in code_to_cat.items():
            if m_name in raw_series:
                peer_series[m_code] = raw_series[m_name][0]
        for fut in peer_futs:
            try:
                pcode, ser = fut.result()
                if ser is not None and not ser.empty:
                    peer_series[pcode] = ser.sort_index()
            except Exception as exc:
                logger.debug("Category peer fetch failed: %s", exc)

    def _period_return(ser: pd.Series, target_start: date, cagr: bool = False) -> tuple[float | None, bool]:
        if ser.empty:
            return None, False
        first_dt = ser.index[0].date()
        has_full = first_dt <= (target_start + timedelta(days=20))
        sub = ser[ser.index >= pd.Timestamp(target_start)]
        if len(sub) < 2:
            return None, False
        start_val = float(sub.iloc[0])
        end_val = float(sub.iloc[-1])
        if start_val <= 0:
            return None, has_full
        if not has_full and cagr:
            return None, False
        total_ret = (end_val / start_val) - 1.0
        if cagr:
            yrs = max(0.1, (sub.index[-1].date() - sub.index[0].date()).days / 365.25)
            return round(((end_val / start_val) ** (1.0 / yrs) - 1.0) * 100.0, 2), has_full
        return round(total_ret * 100.0, 2), has_full

    # Compute 1Y and 3Y Category Medians from curated peer baskets
    cat_medians: dict[str, tuple[float | None, float | None]] = {}
    for cat in needed_cats:
        r1s: list[float] = []
        r3s: list[float] = []
        for pc in CATEGORY_PEER_BASKETS[cat]:
            ps = peer_series.get(pc)
            if ps is None or ps.empty:
                continue
            r1, f1 = _period_return(ps, end_dt - timedelta(days=365), cagr=False)
            r3, f3 = _period_return(ps, end_dt - timedelta(days=365 * 3), cagr=True)
            if r1 is not None and f1:
                r1s.append(r1)
            if r3 is not None and f3:
                r3s.append(r3)
        cat_medians[cat] = (
            round(float(median(r1s)), 2) if r1s else None,
            round(float(median(r3s)), 2) if r3s else None,
        )

    n50_entry = raw_series.get("Nifty 50")
    n50_1y = _period_return(n50_entry[0], end_dt - timedelta(days=365))[0] if n50_entry else None

    scoreboard: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []

    for full_name, (ser, is_bench, short, cat) in raw_series.items():
        ret_1y, full_1y = _period_return(ser, end_dt - timedelta(days=365), cagr=False)
        cagr_3y, full_3y = _period_return(ser, end_dt - timedelta(days=365 * 3), cagr=True)
        alpha_1y = round(ret_1y - n50_1y, 2) if (ret_1y is not None and n50_1y is not None and not is_bench) else None
        med_1y, med_3y = cat_medians.get(cat, (None, None))
        alpha_cat_1y = round(ret_1y - med_1y, 2) if (ret_1y is not None and full_1y and med_1y is not None and not is_bench) else None

        sub_win = ser[ser.index >= pd.Timestamp(win_start)]
        has_win = not sub_win.empty and (sub_win.index[0].date() <= win_start + timedelta(days=20))
        if not sub_win.empty and (win_key != "3Y" or has_win):
            base = float(sub_win.iloc[0])
            if base > 0:
                norm = (sub_win / base) * 100.0
                ret_series = ((sub_win / base) - 1.0) * 100.0
                label = short if has_win else f"{short} (since {sub_win.index[0].date().isoformat()})"
                traces.append(
                    {
                        "name": label,
                        "is_benchmark": is_bench,
                        "dates": [d.date().isoformat() for d in norm.index],
                        "values": [round(float(v), 2) for v in norm.values],
                        "returns": [round(float(r), 2) for r in ret_series.values],
                    }
                )

        scoreboard.append(
            {
                "name": short,
                "type": "Index" if is_bench else cat,
                "since_date": ser.index[0].date().isoformat(),
                "ret_1y_pct": ret_1y if full_1y else None,
                "cat_median_1y_pct": med_1y if not is_bench else None,
                "alpha_vs_cat_1y": alpha_cat_1y,
                "cagr_3y_pct": cagr_3y if full_3y else None,
                "cat_median_3y_pct": med_3y if not is_bench else None,
                "alpha_vs_nifty50_1y": alpha_1y if full_1y else None,
            }
        )

    scoreboard.sort(
        key=lambda r: (1 if r["type"] == "Index" else 0, -(r["ret_1y_pct"] if r["ret_1y_pct"] is not None else -999.0))
    )
    return {
        "window": win_key,
        "start_date": win_start.isoformat(),
        "end_date": end_dt.isoformat(),
        "traces": traces,
        "scoreboard": scoreboard,
    }


def compute_fee_drag(
    mf_holdings: list[dict[str, Any]],
    total_portfolio_value: float = 0.0,
    advisory_fees_annual: float = 0.0,
    transaction_fees_annual: float = 0.0,
    default_direct_ter_pct: float = 0.70,
    default_regular_ter_pct: float = 1.65,
) -> dict[str, Any]:
    """Estimate annual MF expense ratio (TER) drag plus advisory/brokerage fees.

    Reads optional `extra_data.ter_pct` per MF scheme; otherwise infers Direct vs Regular
    from `scheme_name` and applies conservative defaults.
    """
    mf_total_val = 0.0
    mf_annual_cost = 0.0
    schemes: list[dict[str, Any]] = []
    for mf in mf_holdings:
        val = max(0.0, float(mf.get("current_value") or mf.get("invested_value") or 0.0))
        if val <= 0:
            continue
        name = str(mf.get("scheme_name") or "MF")
        extra = mf.get("extra_data") if isinstance(mf.get("extra_data"), dict) else {}
        explicit_ter = extra.get("ter_pct")
        if explicit_ter is not None and str(explicit_ter).strip() != "":
            ter_pct = max(0.0, float(explicit_ter))
            ter_source = "custom"
        elif "regular" in name.lower():
            ter_pct = default_regular_ter_pct
            ter_source = "est-regular"
        else:
            ter_pct = default_direct_ter_pct
            ter_source = "est-direct"
        cost = val * (ter_pct / 100.0)
        mf_total_val += val
        mf_annual_cost += cost
        schemes.append(
            {
                "scheme_name": name,
                "current_value": round(val, 2),
                "ter_pct": round(ter_pct, 2),
                "est_annual_cost": round(cost, 2),
                "source": ter_source,
            }
        )

    adv_fee = max(0.0, float(advisory_fees_annual or 0.0))
    tx_fee = max(0.0, float(transaction_fees_annual or 0.0))
    total_annual_drag = mf_annual_cost + adv_fee + tx_fee
    denom = float(total_portfolio_value) if total_portfolio_value > 0 else mf_total_val
    mf_weighted_ter_pct = (mf_annual_cost / mf_total_val * 100.0) if mf_total_val > 0 else 0.0
    total_drag_pct = (total_annual_drag / denom * 100.0) if denom > 0 else 0.0

    schemes.sort(key=lambda r: r["est_annual_cost"], reverse=True)
    return {
        "mf_total_value": round(mf_total_val, 2),
        "mf_annual_ter_cost": round(mf_annual_cost, 2),
        "mf_weighted_ter_pct": round(mf_weighted_ter_pct, 3),
        "advisory_fees_annual": round(adv_fee, 2),
        "transaction_fees_annual": round(tx_fee, 2),
        "total_annual_drag": round(total_annual_drag, 2),
        "total_drag_pct": round(total_drag_pct, 3),
        "schemes": schemes,
    }
