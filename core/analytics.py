"""Quantitative portfolio analytics: XIRR, live snapshots, and benchmark comparison."""

from __future__ import annotations

import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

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
    include_equity: bool = True,
) -> tuple[float | None, float | None, list[str]]:
    """Compute (overall_xirr, equity_xirr, notes) from DB transactions."""
    warnings: list[str] = []
    txs = query_transactions(owner=owner, db_path=db_path)
    if not txs:
        return None, None, warnings

    eq_cfs: list[tuple[date, float]] = []
    mf_cfs: list[tuple[date, float]] = []
    tx_fx: float | None = None
    fx_fallback_warned = False

    def _conv_usd(val: float) -> float:
        nonlocal tx_fx, fx_fallback_warned
        if tx_fx is None:
            fetched_fx = fetch_usdinr_rate()
            if fetched_fx is not None and fetched_fx > 0:
                tx_fx = fetched_fx
            else:
                tx_fx = 85.0
                if not fx_fallback_warned:
                    warnings.append("Live USD/INR unavailable for historical USD transactions; used 85.0 fallback.")
                    fx_fallback_warned = True
        return val * tx_fx

    # Load baselines first so tx_net_qty_before tracks only transactions on/before each position's as_of_date
    try:
        baselines = query_holding_baselines(owner=owner, db_path=db_path) if include_equity else []
    except Exception as exc:
        logger.warning("Failed to load holding_baselines for XIRR: %s", exc)
        warnings.append("Holding baselines unavailable; XIRR may exclude opening cost basis.")
        baselines = []
    base_cutoff: dict[tuple[int, str], date] = {}
    for b in baselines:
        bsym = str(b.get("symbol", "")).strip().upper()
        if bsym in excluded or str(b.get("asset_type", "EQUITY")).strip().upper() == "MF":
            continue
        aid = int(b["account_id"]) if b.get("account_id") is not None else -1
        b_dt = _to_date(b["as_of_date"]) if b.get("as_of_date") else as_of
        if (aid, bsym) not in base_cutoff or b_dt > base_cutoff[(aid, bsym)]:
            base_cutoff[(aid, bsym)] = b_dt

    tx_net_qty_before: dict[tuple[int, str], float] = {}

    for tx in txs:
        sym = str(tx.get("symbol", "")).strip().upper()
        if sym in excluded:
            continue
        asset_type = str(tx.get("asset_type", "EQUITY")).strip().upper()
        if asset_type != "MF" and not include_equity:
            continue
        side = str(tx.get("side", "")).strip().upper()
        extra = tx.get("extra_data") if isinstance(tx.get("extra_data"), dict) else {}
        remarks = str(extra.get("remarks") or extra.get("Remarks") or "").strip().lower()
        # Reinvested dividends are already reflected in current MF units — skip cash inflow to avoid double-counting
        if side in ("DIVIDEND_REINVEST",) or (side == "DIVIDEND" and "reinvest" in remarks):
            continue
        amt = float(tx.get("amount") or (float(tx.get("quantity", 0.0)) * float(tx.get("price", 0.0))))
        qty_tx = abs(float(tx.get("quantity") or 0.0))
        fees = float(tx.get("fees") or 0.0)
        tx_ccy = str(extra.get("cost_currency") or extra.get("currency") or "INR").strip().upper()
        if tx_ccy == "USD":
            amt = _conv_usd(amt)
            fees = _conv_usd(fees)
        dt = _to_date(tx["trade_date"])

        k_q = (int(tx["account_id"]), sym) if (tx.get("account_id") is not None and asset_type != "MF") else None
        cutoff = base_cutoff.get(k_q) if k_q is not None else None
        within_base = (k_q is not None and cutoff is not None and dt <= cutoff)

        if side == "BUY":
            cf = -(amt + fees)
            if within_base and k_q is not None:
                tx_net_qty_before[k_q] = tx_net_qty_before.get(k_q, 0.0) + qty_tx
        elif side == "SELL":
            cf = max(amt - fees, 0.0)
            if within_base and k_q is not None:
                tx_net_qty_before[k_q] = tx_net_qty_before.get(k_q, 0.0) - qty_tx
        elif side == "BONUS" and within_base and k_q is not None:
            tx_net_qty_before[k_q] = tx_net_qty_before.get(k_q, 0.0) + qty_tx
            continue
        elif side == "SPLIT" and within_base and k_q is not None:
            sr_raw = extra.get("split_ratio")
            try:
                sr = float(sr_raw) if sr_raw is not None else 0.0
            except (TypeError, ValueError):
                sr = 0.0
            if sr > 0:
                tx_net_qty_before[k_q] = tx_net_qty_before.get(k_q, 0.0) * sr
            else:
                tx_net_qty_before[k_q] = tx_net_qty_before.get(k_q, 0.0) + qty_tx
            continue
        elif side == "DIVIDEND":
            cf = amt
        else:
            continue

        if asset_type == "MF":
            mf_cfs.append((dt, cf))
        else:
            eq_cfs.append((dt, cf))

    # Include holding_baselines for missing pre-history opening shares (delta vs tx_net_qty_before <= b_dt)
    for b in baselines:
        bsym = str(b.get("symbol", "")).strip().upper()
        if bsym in excluded:
            continue
        b_type = str(b.get("asset_type", "EQUITY")).strip().upper()
        if b_type == "MF":
            continue
        aid = int(b["account_id"]) if b.get("account_id") is not None else -1
        b_dt = _to_date(b["as_of_date"]) if b.get("as_of_date") else as_of
        b_qty = float(b.get("quantity") or 0.0)
        b_avg = float(b.get("avg_price") or 0.0)
        b_val = float(b.get("invested_value") or (b_qty * b_avg))
        b_extra = b.get("extra_data") if isinstance(b.get("extra_data"), dict) else {}
        if str(b_extra.get("cost_currency") or b_extra.get("currency") or "INR").strip().upper() == "USD":
            b_avg = _conv_usd(b_avg)
            b_val = _conv_usd(b_val)
        replayed_qty = tx_net_qty_before.get((aid, bsym), 0.0)
        if replayed_qty <= 1e-6:
            if b_val > 0:
                eq_cfs.append((b_dt, -b_val))
        elif b_qty > replayed_qty + 0.01:
            unit_cost = (b_val / b_qty) if b_qty > 0 else b_avg
            missing_val = (b_qty - replayed_qty) * unit_cost
            if missing_val > 0:
                eq_cfs.append((b_dt, -missing_val))

    # Detect uncovered pre-history sells (ledger starts after historical buys, making XIRR mathematically invalid)
    eq_pre_terminal_net = sum(cf for _, cf in eq_cfs)
    mf_pre_terminal_net = sum(cf for _, cf in mf_cfs)
    has_uncovered_eq_sells = eq_pre_terminal_net > 0 and equity_current_value > 0
    has_uncovered_mf_sells = mf_pre_terminal_net > 0 and mf_current_value > 0

    equity_xirr: float | None = None
    if include_equity and eq_cfs and equity_current_value >= 0:
        raw_eq = compute_xirr(eq_cfs + [(as_of, equity_current_value)])
        if has_uncovered_eq_sells or (raw_eq is not None and abs(raw_eq) > 3.0):
            warnings.append("Equity XIRR hidden: transaction history omits earlier pre-window buys (use TWR in Benchmarks).")
        else:
            equity_xirr = raw_eq

    overall_xirr = equity_xirr
    if include_mf and mf_cfs:
        combined_cfs = eq_cfs + mf_cfs + [(as_of, (equity_current_value if include_equity else 0.0) + mf_current_value)]
        raw_ov = compute_xirr(combined_cfs)
        if has_uncovered_eq_sells or has_uncovered_mf_sells or (raw_ov is not None and abs(raw_ov) > 3.0):
            warnings.append("Portfolio XIRR hidden: transaction history omits earlier pre-window buys (use TWR in Benchmarks).")
            overall_xirr = None
        else:
            overall_xirr = raw_ov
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
        import time as _time

        deadline = _time.monotonic() + 25.0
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
                    latest_prices = eq_fut.result(timeout=max(0.1, deadline - _time.monotonic()))
                except Exception:
                    timed_out = True
                    warnings.append("Live equity price fetch timed out; falling back cleanly.")
            for key, fut in mf_futs.items():
                try:
                    mf_nav_cache[key] = fut.result(timeout=max(0.1, deadline - _time.monotonic()))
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
                "prev_close": round(prev, 4) if (curr_price is not None) else None,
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
            include_equity=include_equity,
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

    max_workers = min(10, len(symbols))
    splits_map: dict[str, pd.Series] = {}
    pool = ThreadPoolExecutor(max_workers=max_workers)
    timed_out = False
    try:
        futures = {
            sym: pool.submit(fetch_stock_splits, sym, earliest_date, db_path)
            for sym in symbols
        }
        for sym, fut in futures.items():
            try:
                splits_map[sym] = fut.result(timeout=15)
            except Exception:
                timed_out = True
                splits_map[sym] = pd.Series(dtype=float)
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)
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

            extra_tx = tx.get("extra_data") if isinstance(tx.get("extra_data"), dict) else {}
            remarks = str(extra_tx.get("remarks") or extra_tx.get("Remarks") or "").strip().lower()
            is_split_row = side == "SPLIT" or (raw_price == 0 and "split" in remarks)
            is_bonus_row = side == "BONUS" or (raw_price == 0 and "bonus" in remarks)

            if adjust_for_splits and is_split_row and _has_matching_yf_split(splits_s, tx_dt):
                # Avoid double-counting only when Yahoo splits already accounts for this split
                continue
            if adjust_for_splits and is_bonus_row and _has_matching_yf_split(splits_s, tx_dt):
                # Many 1:1 bonuses appear as 2.0 in Yahoo Finance splits
                continue

            factor = _future_split_factor(splits_s, tx_dt) if adjust_for_splits else 1.0
            adj_qty = raw_qty * factor
            adj_price = (raw_price / factor) if factor > 0 else raw_price
            raw_split_ratio = extra_tx.get("split_ratio")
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
                    "split_ratio": float(raw_split_ratio) if raw_split_ratio is not None else None,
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
        if side in ("BUY", "SELL") and tx["adj_price"] > 0:
            last_known_price[sym] = tx["adj_price"]

        if side == "BUY":
            qmap[sym] = qmap.get(sym, 0.0) + adj_qty
            return amt + fees
        if side == "SELL":
            held = qmap.get(sym, 0.0)
            qmap[sym] = max(0.0, held - adj_qty)
            return -(max(amt - fees, 0.0))
        if side == "DIVIDEND":
            # Yahoo historical prices use auto_adjust=True (already embeds dividends) — avoid double-counting
            return 0.0
        if side == "BONUS":
            qmap[sym] = qmap.get(sym, 0.0) + adj_qty
            return 0.0
        if side == "SPLIT":
            sr = tx.get("split_ratio")
            if sr and sr > 0:
                qmap[sym] = qmap.get(sym, 0.0) * sr
            else:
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
    rollback_by_aid: dict[int | None, list[dict[str, Any]]] = {}
    for tx in norm_txs:
        aid = tx.get("account_id")
        if account_baselines and aid in account_baselines:
            b_date = account_baselines[aid][0]
            if first_day <= b_date:
                if tx["date"] < first_day:
                    if tx["adj_price"] > 0:
                        last_known_price[tx["symbol"]] = tx["adj_price"]
                elif tx["date"] <= b_date:
                    rollback_by_aid.setdefault(aid, []).append(tx)
            else:
                if b_date < tx["date"] < first_day:
                    apply_tx(tx)
        else:
            if tx["date"] < first_day:
                apply_tx(tx)

    # Invert baseline-window transactions in REVERSE chronological order so SPLIT division undoes multiplication accurately
    for aid, r_txs in rollback_by_aid.items():
        qmap = acct_qty_map.setdefault(aid, {})
        for tx in reversed(r_txs):
            sym = tx["symbol"]
            if tx["adj_price"] > 0:
                last_known_price[sym] = tx["adj_price"]
            if tx["side"] == "SPLIT" and tx.get("split_ratio") and float(tx["split_ratio"]) > 0:
                qmap[sym] = qmap.get(sym, 0.0) / float(tx["split_ratio"])
            elif tx["side"] in ("BUY", "BONUS", "SPLIT"):
                qmap[sym] = qmap.get(sym, 0.0) - tx["adj_qty"]
            elif tx["side"] == "SELL":
                qmap[sym] = qmap.get(sym, 0.0) + tx["adj_qty"]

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
            day_ext_flow += apply_tx(tx)
            tx_idx += 1

        # Use net daily external cashflow so same-day sell+buy switches don't inflate capital_in/out
        if day_ext_flow > 0:
            total_capital_in += day_ext_flow
            xirr_port_cfs.append((day_date, -day_ext_flow))
            xirr_bench_cfs.append((day_date, -day_ext_flow))
        elif day_ext_flow < 0:
            total_capital_out += -day_ext_flow
            xirr_port_cfs.append((day_date, -day_ext_flow))
            xirr_bench_cfs.append((day_date, -day_ext_flow))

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
            if port_val > 0:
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
                "daily_ext_flow": round(day_ext_flow, 2),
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
    mode: str = "transactions",
) -> dict[str, Any]:
    """Compare mutual funds (all combined or a single scheme) vs a benchmark index.

    Modes:
    - ``"transactions"`` (default): Replays actual MF BUY/SELL transactions chronologically
      including fully redeemed/switched funds (e.g. WhiteOak → Invesco), inferring opening
      balances from ``held_units - net_tx_units`` when pre-history buys are missing.
      Falls back to ``"holdings"`` automatically if no MF transactions exist.
    - ``"holdings"``: Static backcast of today's live ``mf_holdings`` units × historical NAVs.
    """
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
    reg_norm = region.strip().lower() if region and region.strip().lower() not in ("all", "combined", "") else None
    adv_norm = advisory_source.strip().lower() if advisory_source and advisory_source.strip().lower() not in ("all", "combined", "") else None
    if reg_norm:
        mf_rows = [m for m in mf_rows if str(m.get("region") or "India").strip().lower() == reg_norm]
    if adv_norm:
        mf_rows = [m for m in mf_rows if str(m.get("advisory_source") or "Self").strip().lower() == adv_norm]
    target_filter = (scheme_filter or "").strip()
    filter_active = bool(target_filter and target_filter.upper() != "ALL")

    if mode != "holdings":
        all_txs = query_transactions(owner=owner, asset_type="MF", db_path=db_path)
        mf_txs = [
            t for t in all_txs
            if str(t.get("side", "")).strip().upper() in ("BUY", "SELL")
        ]
        if reg_norm:
            mf_txs = [t for t in mf_txs if str(t.get("region") or "India").strip().lower() == reg_norm]
        if adv_norm:
            mf_txs = [t for t in mf_txs if str(t.get("advisory_source") or "Self").strip().lower() == adv_norm]

        # Build canonical metadata maps (ISIN -> AMFI code, code -> scheme_name)
        isin_to_code: dict[str, str] = {}
        meta_map: dict[str, tuple[str, str]] = {}
        for m in mf_rows:
            code = str(m.get("amfi_code") or "").strip()
            isin = str(m.get("isin") or "").strip().upper()
            sname = str(m.get("scheme_name") or "").strip()
            extra = m.get("extra_data") if isinstance(m.get("extra_data"), dict) else {}
            if extra.get("manual_ltp") is not None and (not code or not code.isdigit()):
                continue
            key = code or sname
            if not key:
                continue
            if isin and code and code.isdigit():
                isin_to_code[isin] = code
            meta_map[key] = (code, sname or key)

        for t in mf_txs:
            sym = str(t.get("symbol") or "").strip()
            isin = str(t.get("isin") or "").strip().upper()
            extra = t.get("extra_data") if isinstance(t.get("extra_data"), dict) else {}
            sname = str(extra.get("scheme_name") or "").strip()
            if sym.isdigit():
                if isin:
                    isin_to_code.setdefault(isin, sym)
                if sym not in meta_map or (not meta_map[sym][1] or meta_map[sym][1] == sym):
                    meta_map[sym] = (sym, sname or meta_map.get(sym, (sym, sym))[1] or sym)

        def _tx_key(t: dict[str, Any]) -> str | None:
            sym = str(t.get("symbol") or "").strip()
            isin = str(t.get("isin") or "").strip().upper()
            extra = t.get("extra_data") if isinstance(t.get("extra_data"), dict) else {}
            sname = str(extra.get("scheme_name") or "").strip()
            # Skip non-AMFI placeholders (e.g. ALTIVA_SIF, PPFAS_GIFT) — no daily AMFI NAV
            if sym and not sym.isdigit() and sym.upper() in ("ALTIVA_SIF", "PPFAS_GIFT"):
                return None
            if sym.isdigit():
                return sym
            if isin and isin in isin_to_code:
                return isin_to_code[isin]
            if sname:
                return sname
            return None

        non_amfi_skipped: set[str] = set()
        norm_mf_txs: list[dict[str, Any]] = []
        for t in mf_txs:
            k = _tx_key(t)
            if k is None:
                non_amfi_skipped.add(str(t.get("symbol") or "non-AMFI"))
                continue
            code, sname = meta_map.get(k, (k if k.isdigit() else "", k))
            extra = t.get("extra_data") if isinstance(t.get("extra_data"), dict) else {}
            if not sname or sname == k:
                sname = str(extra.get("scheme_name") or "").strip() or sname or k
                meta_map[k] = (code, sname)
            if filter_active:
                if target_filter != k and target_filter != code and target_filter.lower() != sname.lower():
                    continue
            qty = float(t.get("quantity") or 0.0)
            px = float(t.get("price") or 0.0)
            amt = float(t.get("amount") or (qty * px))
            fees = float(t.get("fees") or 0.0)
            if qty <= 0:
                continue
            norm_mf_txs.append(
                {
                    "account_id": int(t["account_id"]) if t.get("account_id") is not None else -1,
                    "key": k,
                    "date": _to_date(t["trade_date"]),
                    "side": str(t["side"]).strip().upper(),
                    "qty": qty,
                    "price": px,
                    "amount": amt,
                    "fees": fees,
                }
            )

        if non_amfi_skipped and not filter_active:
            warnings.append(
                f"Excluded non-AMFI fund(s) without daily NAV history from TWR replay: {', '.join(sorted(non_amfi_skipped))}."
            )

        if norm_mf_txs:
            # Map current live held units by (account_id, key)
            held_by_ak: dict[tuple[int, str], float] = {}
            for m in mf_rows:
                code = str(m.get("amfi_code") or "").strip()
                sname = str(m.get("scheme_name") or "").strip()
                extra = m.get("extra_data") if isinstance(m.get("extra_data"), dict) else {}
                if extra.get("manual_ltp") is not None and (not code or not code.isdigit()):
                    continue
                k = code or sname
                if not k:
                    continue
                if filter_active and target_filter != k and target_filter != code and target_filter.lower() != sname.lower():
                    continue
                aid = int(m["account_id"]) if m.get("account_id") is not None else -1
                held_by_ak[(aid, k)] = held_by_ak.get((aid, k), 0.0) + float(m.get("units") or 0.0)

            # Compute implied pre-history opening units per (account_id, key)
            tx_net_by_ak: dict[tuple[int, str], float] = {}
            for tx in norm_mf_txs:
                ak = (tx["account_id"], tx["key"])
                tx_net_by_ak[ak] = tx_net_by_ak.get(ak, 0.0) + (tx["qty"] if tx["side"] == "BUY" else -tx["qty"])

            opening_by_ak: dict[tuple[int, str], float] = {}
            inferred_opening_names: list[str] = []
            for ak in set(held_by_ak.keys()) | set(tx_net_by_ak.keys()):
                imp = held_by_ak.get(ak, 0.0) - tx_net_by_ak.get(ak, 0.0)
                if imp > 1e-3:
                    opening_by_ak[ak] = imp
                    inferred_opening_names.append(meta_map.get(ak[1], (ak[1], ak[1]))[1])
            if inferred_opening_names:
                uniq_inf = sorted(set(inferred_opening_names))
                warnings.append(
                    f"Inferred pre-history opening units for {len(uniq_inf)} scheme(s) missing earlier buy lots: "
                    f"{', '.join(uniq_inf[:4])}{'...' if len(uniq_inf) > 4 else ''}."
                )

            all_keys = sorted({ak[1] for ak in set(held_by_ak.keys()) | set(tx_net_by_ak.keys())})
            nav_series_map: dict[str, pd.Series] = {}
            bench_series = pd.Series(dtype=float)
            bench_source = "PRI (Yahoo fallback)"
            pool = ThreadPoolExecutor(max_workers=min(9, max(2, len(all_keys) + 1)))
            timed_out = False
            try:
                bench_fut = pool.submit(_fetch_rolling_benchmark_tri, benchmark_key, start_iso, end_iso)
                futs = {
                    k: pool.submit(fetch_mf_historical_nav, meta_map.get(k, (k, k))[0], meta_map.get(k, (k, k))[1], start_iso, end_iso)
                    for k in all_keys
                }
                for k, fut in futs.items():
                    try:
                        s = fut.result(timeout=20)
                        if s is not None and not s.empty:
                            nav_series_map[k] = s
                        else:
                            warnings.append(f"Historical NAV unavailable for '{meta_map.get(k, (k, k))[1]}'.")
                    except Exception:
                        timed_out = True
                        warnings.append(f"Historical NAV unavailable for '{meta_map.get(k, (k, k))[1]}'.")
                try:
                    bench_series, bench_source = bench_fut.result(timeout=20)
                except Exception:
                    timed_out = True
                    bench_series = pd.Series(dtype=float)
                    bench_source = "PRI (Yahoo fallback)"
            finally:
                pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

            if nav_series_map:
                # Filter out schemes with no NAV series so missing data doesn't fabricate -100% drops
                valid_txs = sorted(
                    [tx for tx in norm_mf_txs if tx["key"] in nav_series_map],
                    key=lambda x: x["date"],
                )
                nav_df = pd.DataFrame(nav_series_map)
                calendar = _build_trading_calendar(nav_df, bench_series, start_iso, end_iso)
                if not calendar.empty:
                    aligned_navs = nav_df.reindex(calendar).ffill()
                    aligned_bench = (
                        bench_series.reindex(calendar).ffill().bfill()
                        if bench_series is not None and not bench_series.empty
                        else None
                    )
                    first_day = calendar[0].date()

                    acct_qty: dict[tuple[int, str], float] = {
                        ak: q for ak, q in opening_by_ak.items() if ak[1] in nav_series_map
                    }
                    last_px: dict[str, float] = {}
                    tx_idx = 0
                    while tx_idx < len(valid_txs) and valid_txs[tx_idx]["date"] < first_day:
                        tx = valid_txs[tx_idx]
                        ak = (tx["account_id"], tx["key"])
                        if tx["price"] > 0:
                            last_px[tx["key"]] = tx["price"]
                        if tx["side"] == "BUY":
                            acct_qty[ak] = acct_qty.get(ak, 0.0) + tx["qty"]
                        else:
                            acct_qty[ak] = max(0.0, acct_qty.get(ak, 0.0) - tx["qty"])
                        tx_idx += 1

                    # Clean tiny dust
                    for ak in list(acct_qty.keys()):
                        if acct_qty[ak] < 1e-6:
                            acct_qty[ak] = 0.0

                    def _mark_mf(ts: pd.Timestamp) -> float:
                        tot = 0.0
                        by_k: dict[str, float] = {}
                        for (_, k), q in acct_qty.items():
                            if q > 1e-9:
                                by_k[k] = by_k.get(k, 0.0) + q
                        for k, q in by_k.items():
                            px_val = aligned_navs.at[ts, k] if k in aligned_navs.columns else float("nan")
                            if pd.notna(px_val) and float(px_val) > 0:
                                last_px[k] = float(px_val)
                                tot += q * float(px_val)
                            elif k in last_px:
                                tot += q * last_px[k]
                        return tot

                    # Track which schemes were ever held during [first_day, end_iso]
                    active_in_window: set[str] = {k for (_, k), q in acct_qty.items() if q > 1e-6}
                    for tx in valid_txs[tx_idx:]:
                        active_in_window.add(tx["key"])
                    live_keys = {k for (_, k), q in held_by_ak.items() if q > 1e-6}
                    exited_keys = sorted(active_in_window - live_keys)
                    exited_labels = [meta_map.get(k, (k, k))[1] for k in exited_keys]
                    included_labels = [meta_map.get(k, (k, k))[1] for k in sorted(active_in_window)]

                    opening_val = _mark_mf(calendar[0])
                    net_inv = opening_val
                    total_cap_in = opening_val
                    total_cap_out = 0.0
                    twr_index = 100.0
                    prev_val = opening_val
                    portfolio_active = opening_val > 0

                    bench_units = 0.0
                    bench_base_px: float | None = None
                    if aligned_bench is not None and opening_val > 0:
                        b0_cand = float(aligned_bench.iloc[0])
                        if b0_cand > 0:
                            bench_units = opening_val / b0_cand
                            bench_base_px = b0_cand

                    xirr_p_cfs: list[tuple[date, float]] = [(first_day, -opening_val)] if opening_val > 0 else []
                    xirr_b_cfs: list[tuple[date, float]] = [(first_day, -opening_val)] if (opening_val > 0 and bench_base_px) else []
                    timeseries: list[dict[str, Any]] = []

                    for i, ts in enumerate(calendar):
                        day_dt = ts.date()
                        day_ext_flow = 0.0
                        while tx_idx < len(valid_txs) and valid_txs[tx_idx]["date"] <= day_dt:
                            tx = valid_txs[tx_idx]
                            ak = (tx["account_id"], tx["key"])
                            if tx["price"] > 0:
                                last_px[tx["key"]] = tx["price"]
                            if tx["side"] == "BUY":
                                acct_qty[ak] = acct_qty.get(ak, 0.0) + tx["qty"]
                                day_ext_flow += tx["amount"] + tx["fees"]
                            else:
                                held = acct_qty.get(ak, 0.0)
                                acct_qty[ak] = max(0.0, held - tx["qty"])
                                day_ext_flow -= max(tx["amount"] - tx["fees"], 0.0)
                            tx_idx += 1

                        # Net daily external cashflow — same-day redemptions & redeployments net cleanly!
                        if day_ext_flow > 0:
                            total_cap_in += day_ext_flow
                            xirr_p_cfs.append((day_dt, -day_ext_flow))
                            xirr_b_cfs.append((day_dt, -day_ext_flow))
                        elif day_ext_flow < 0:
                            total_cap_out += -day_ext_flow
                            xirr_p_cfs.append((day_dt, -day_ext_flow))
                            xirr_b_cfs.append((day_dt, -day_ext_flow))

                        net_inv += day_ext_flow
                        pv = _mark_mf(ts)

                        bx: float | None = None
                        b_val: float | None = None
                        if aligned_bench is not None:
                            raw_b = aligned_bench.loc[ts]
                            if pd.notna(raw_b) and float(raw_b) > 0:
                                bx = float(raw_b)
                                if day_ext_flow != 0.0:
                                    bench_units += day_ext_flow / bx
                                b_val = max(0.0, bench_units * bx) if bench_units >= 0 else bench_units * bx

                        if not portfolio_active:
                            if pv > 0:
                                portfolio_active = True
                                if day_ext_flow > 0:
                                    twr_index = 100.0 * (pv / day_ext_flow)
                                if bx is not None and bench_base_px is None:
                                    bench_base_px = bx
                        else:
                            if prev_val > 0:
                                daily_ret = (pv - day_ext_flow) / prev_val - 1.0
                                twr_index *= 1.0 + daily_ret
                            elif day_ext_flow > 0:
                                twr_index *= pv / day_ext_flow

                        prev_val = pv
                        b_idx = (bx / bench_base_px * 100.0) if (bx is not None and bench_base_px and bench_base_px > 0) else None
                        b_ret = (b_idx - 100.0) if b_idx is not None else None
                        timeseries.append(
                            {
                                "date": day_dt.isoformat(),
                                "portfolio_value": round(pv, 2),
                                "net_invested": round(net_inv, 2),
                                "daily_ext_flow": round(day_ext_flow, 2),
                                "benchmark_value": round(b_val, 2) if b_val is not None else None,
                                "portfolio_index": round(twr_index, 4),
                                "benchmark_index": round(b_idx, 4) if b_idx is not None else None,
                                "portfolio_return_pct": round(twr_index - 100.0, 2),
                                "benchmark_return_pct": round(b_ret, 2) if b_ret is not None else None,
                            }
                        )

                    v_end = timeseries[-1]["portfolio_value"]
                    b_end = timeseries[-1]["benchmark_value"]
                    dn = calendar[-1].date()
                    if v_end > 0 or total_cap_out > 0:
                        xirr_p_cfs.append((dn, v_end))
                    if b_end is not None and (b_end > 0 or total_cap_out > 0):
                        xirr_b_cfs.append((dn, b_end))

                    port_xirr = compute_xirr(xirr_p_cfs)
                    bench_xirr = compute_xirr(xirr_b_cfs) if b_end is not None else None
                    total_gain_inr = v_end + total_cap_out - total_cap_in
                    port_simple = (total_gain_inr / total_cap_in * 100.0) if total_cap_in > 0 else None
                    bench_gain_inr = (b_end + total_cap_out - total_cap_in) if b_end is not None else None
                    bench_simple = (bench_gain_inr / total_cap_in * 100.0) if (bench_gain_inr is not None and total_cap_in > 0) else None

                    port_twr = timeseries[-1]["portfolio_return_pct"] if portfolio_active else None
                    bench_twr = timeseries[-1]["benchmark_return_pct"]
                    alpha_twr = round(port_twr - bench_twr, 2) if (port_twr is not None and bench_twr is not None) else None
                    alpha_xirr = (
                        round((port_xirr - bench_xirr) * 100.0, 2)
                        if (port_xirr is not None and bench_xirr is not None)
                        else None
                    )
                    xirr_caution = ""
                    if total_cap_in > 0 and (total_cap_out / total_cap_in) >= 0.4:
                        xirr_caution = (
                            "Heavy redemptions/switches in this window — focus on TWR (%) and Total Gain (₹) "
                            "rather than annualized XIRR."
                        )
                    if exited_labels:
                        warnings.append(
                            f"Actual deployment replay includes {len(exited_labels)} exited/redeemed fund(s): "
                            f"{', '.join(exited_labels[:5])}{'...' if len(exited_labels) > 5 else ''}."
                        )
                    if "TRI" in bench_source:
                        warnings.append(f"Note: Benchmark uses real AMFI Direct-Growth Index Fund NAV ({bench_source}) including reinvested dividends.")
                    else:
                        warnings.append("Note: Benchmark uses Price Return Index (PRI) while Growth MF NAVs include reinvested dividends.")

                    return {
                        "summary": {
                            "owner": owner_label,
                            "mode": "mf_transactions",
                            "benchmark_key": benchmark_key,
                            "benchmark_label": benchmark_label,
                            "benchmark_source": bench_source,
                            "start_date": first_day.isoformat(),
                            "end_date": dn.isoformat(),
                            "portfolio_start_value": round(opening_val, 2),
                            "portfolio_end_value": round(v_end, 2),
                            "net_invested": round(net_inv, 2),
                            "total_capital_in": round(total_cap_in, 2),
                            "total_capital_out": round(total_cap_out, 2),
                            "total_gain_inr": round(total_gain_inr, 2),
                            "portfolio_simple_return_pct": round(port_simple, 2) if port_simple is not None else None,
                            "portfolio_twr_pct": round(port_twr, 2) if port_twr is not None else None,
                            "portfolio_xirr": round(port_xirr, 6) if port_xirr is not None else None,
                            "benchmark_matched_value": round(b_end, 2) if b_end is not None else None,
                            "benchmark_simple_return_pct": round(bench_simple, 2) if bench_simple is not None else None,
                            "benchmark_twr_pct": round(bench_twr, 2) if bench_twr is not None else None,
                            "benchmark_xirr": round(bench_xirr, 6) if bench_xirr is not None else None,
                            "alpha_twr_pct": alpha_twr,
                            "alpha_xirr_pct": alpha_xirr,
                            "exited_funds_included": exited_labels,
                            "xirr_caution": xirr_caution,
                        },
                        "timeseries": timeseries,
                        "included_symbols": included_labels,
                        "excluded_symbols": [],
                        "warnings": list(dict.fromkeys(warnings)),
                    }
        elif mode == "transactions":
            warnings.append("No MF transaction history found; showing static current-holdings backcast.")

    if filter_active:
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
    bench_series = pd.Series(dtype=float)
    bench_source = "PRI (Yahoo fallback)"
    pool = ThreadPoolExecutor(max_workers=min(7, max(2, len(keys) + 1)))
    timed_out = False
    try:
        bench_fut = pool.submit(_fetch_rolling_benchmark_tri, benchmark_key, start_iso, end_iso)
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
        try:
            bench_series, bench_source = bench_fut.result(timeout=20)
        except Exception:
            timed_out = True
            bench_series = pd.Series(dtype=float)
            bench_source = "PRI (Yahoo fallback)"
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
    port_simple = ((v_end - net_inv) / net_inv * 100.0) if net_inv > 0 else port_ret
    bench_ret = timeseries[-1]["benchmark_return_pct"]
    alpha_twr = round(port_ret - bench_ret, 2) if bench_ret is not None else None
    alpha_xirr = (
        round((port_xirr - bench_xirr) * 100.0, 2)
        if port_xirr is not None and bench_xirr is not None
        else None
    )
    warnings.append("Static backcast uses current holdings only — exited/switched funds are excluded.")
    if "TRI" in bench_source:
        warnings.append(f"Note: Benchmark uses real AMFI Direct-Growth Index Fund NAV ({bench_source}) including reinvested dividends.")
    else:
        warnings.append("Note: Benchmark uses Price Return Index (PRI) while Growth MF NAVs include reinvested dividends.")

    return {
        "summary": {
            "owner": owner_label,
            "mode": "mf_holdings",
            "benchmark_key": benchmark_key,
            "benchmark_label": benchmark_label,
            "benchmark_source": bench_source,
            "start_date": start_iso,
            "end_date": end_iso,
            "portfolio_start_value": round(v0, 2),
            "portfolio_end_value": round(v_end, 2),
            "net_invested": round(net_inv, 2),
            "portfolio_simple_return_pct": round(port_simple, 2),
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
    end_iso = pd.Timestamp(end_date).date().isoformat() if end_date else date.today().isoformat()
    start_iso = (
        pd.Timestamp(start_date).date().isoformat()
        if start_date
        else (pd.Timestamp(end_iso) - pd.Timedelta(days=365)).date().isoformat()
    )
    sec_key = secondary_benchmark_key if (secondary_benchmark_key and secondary_benchmark_key != benchmark_key) else None
    sec_label = BENCHMARKS.get(sec_key, {}).get("label", sec_key) if sec_key else None

    pool = ThreadPoolExecutor(max_workers=3)
    timed_out = False
    try:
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
                mode="transactions",
            )
            if include_mf
            else None
        )
        sec_fut = (
            pool.submit(fetch_benchmark_series, sec_key, start_iso, end_iso)
            if sec_key
            else None
        )

        try:
            eq_res = eq_fut.result(timeout=45)
        except Exception:
            timed_out = True
            raise
        mf_res = None
        if mf_fut is not None:
            try:
                mf_res = mf_fut.result(timeout=45)
            except Exception as exc:
                timed_out = True
                logger.warning("MF sleeve benchmark fetch failed: %s", exc)
        sec_ser = None
        if sec_fut is not None:
            try:
                sec_ser = sec_fut.result(timeout=20)
            except Exception as exc:
                timed_out = True
                logger.warning("Secondary benchmark fetch failed (%s): %s", sec_key, exc)
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

    # Track static non-AMFI MF value (e.g. PPFAS GIFT City USD) separately so it does NOT drag TWR down as a fake 0% return
    static_mf_inr = 0.0
    if include_mf:
        mf_rows = query_mf_holdings(owner=owner, db_path=db_path)
        c_reg = region.strip().lower() if region and region.strip().lower() not in ("all", "combined", "") else None
        c_adv = advisory_source.strip().lower() if advisory_source and advisory_source.strip().lower() not in ("all", "combined", "") else None
        if c_reg:
            mf_rows = [m for m in mf_rows if str(m.get("region") or "India").strip().lower() == c_reg]
        if c_adv:
            mf_rows = [m for m in mf_rows if str(m.get("advisory_source") or "Self").strip().lower() == c_adv]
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

    # Forward-fill gaps ONLY — do NOT backfill future values onto day 0 before a sleeve started!
    dt_index = pd.to_datetime(all_dates)
    eq_ser = pd.Series({pd.Timestamp(d): float(eq_map[d]["portfolio_value"]) for d in eq_map}).reindex(dt_index).ffill().fillna(0.0) if eq_map else pd.Series(0.0, index=dt_index)
    eq_idx_ser = pd.Series({pd.Timestamp(d): float(eq_map[d]["portfolio_index"]) for d in eq_map}).reindex(dt_index).ffill().fillna(100.0) if eq_map else pd.Series(100.0, index=dt_index)
    mf_ser = pd.Series({pd.Timestamp(d): float(mf_map[d]["portfolio_value"]) for d in mf_map}).reindex(dt_index).ffill().fillna(0.0) if mf_map else pd.Series(0.0, index=dt_index)
    mf_idx_ser = pd.Series({pd.Timestamp(d): float(mf_map[d]["portfolio_index"]) for d in mf_map}).reindex(dt_index).ffill().fillna(100.0) if mf_map else pd.Series(100.0, index=dt_index)
    bench_ser = pd.Series({pd.Timestamp(d): float(eq_map[d]["benchmark_index"]) for d in eq_map if eq_map[d].get("benchmark_index") is not None}).reindex(dt_index).ffill().bfill() if eq_map else pd.Series(dtype=float)
    if bench_ser.dropna().empty and mf_map:
        bench_ser = pd.Series({pd.Timestamp(d): float(mf_map[d]["benchmark_index"]) for d in mf_map if mf_map[d].get("benchmark_index") is not None}).reindex(dt_index).ffill().bfill()

    sec_aligned = None
    if sec_ser is not None and not sec_ser.empty:
        sec_aligned = sec_ser.reindex(dt_index).ffill().bfill()

    # Dynamic tracked value for TWR excludes static non-AMFI snapshot funds (reported in end value)
    tracked_total_ser = eq_ser + mf_ser
    total_ser = tracked_total_ser + static_mf_inr
    v0 = float(tracked_total_ser.iloc[0]) if not tracked_total_ser.empty else 0.0
    v_end = float(total_ser.iloc[-1]) if not total_ser.empty else 0.0
    v_end_tracked = float(tracked_total_ser.iloc[-1]) if not tracked_total_ser.empty else 0.0
    b0 = float(bench_ser.iloc[0]) if (not bench_ser.empty and float(bench_ser.iloc[0]) > 0) else None
    s0 = float(sec_aligned.iloc[0]) if (sec_aligned is not None and not sec_aligned.dropna().empty and float(sec_aligned.iloc[0]) > 0) else None

    # Chain daily value-weighted TWR returns from active sleeves + build matched benchmark from combined net flows
    eq_ext_map = {str(r["date"]): float(r.get("daily_ext_flow") or 0.0) for r in eq_ts}
    mf_ext_map = {str(r["date"]): float(r.get("daily_ext_flow") or 0.0) for r in mf_ts}
    bench_units = (v0 / 100.0) if (b0 and v0 > 0) else 0.0
    comb_cap_in = v0
    comb_cap_out = 0.0
    comb_xirr_p: list[tuple[date, float]] = [(dt_index[0].date(), -v0)] if v0 > 0 else []
    comb_xirr_b: list[tuple[date, float]] = [(dt_index[0].date(), -v0)] if (v0 > 0 and b0) else []

    combined_ts: list[dict[str, Any]] = []
    cur_p_idx = 100.0
    for i, dt_ts in enumerate(dt_index):
        d_str = dt_ts.date().isoformat()
        pv = float(total_ser.loc[dt_ts])
        b_idx = (float(bench_ser.loc[dt_ts]) / b0 * 100.0) if (b0 and dt_ts in bench_ser.index and pd.notna(bench_ser.loc[dt_ts])) else None
        b_ret = (b_idx - 100.0) if b_idx is not None else None

        day_flow = (eq_ext_map.get(d_str, 0.0) if eq_map else 0.0) + (mf_ext_map.get(d_str, 0.0) if (include_mf and mf_map) else 0.0)
        if i > 0 and day_flow != 0.0:
            if day_flow > 0:
                comb_cap_in += day_flow
            else:
                comb_cap_out += -day_flow
            comb_xirr_p.append((dt_ts.date(), -day_flow))
            comb_xirr_b.append((dt_ts.date(), -day_flow))
            if b_idx is not None and b_idx > 0:
                bench_units += day_flow / b_idx

        if include_mf and mf_ts:
            if i > 0:
                prev_ts = dt_index[i - 1]
                prev_eq_v = float(eq_ser.loc[prev_ts])
                prev_mf_v = float(mf_ser.loc[prev_ts])
                prev_tracked = prev_eq_v + prev_mf_v
                prev_eq_i = float(eq_idx_ser.loc[prev_ts])
                prev_mf_i = float(mf_idx_ser.loc[prev_ts])
                eq_r = ((float(eq_idx_ser.loc[dt_ts]) / prev_eq_i) - 1.0) if prev_eq_i > 0 else 0.0
                mf_r = ((float(mf_idx_ser.loc[dt_ts]) / prev_mf_i) - 1.0) if prev_mf_i > 0 else 0.0
                if prev_tracked > 0:
                    w_eq = prev_eq_v / prev_tracked
                    w_mf = prev_mf_v / prev_tracked
                    cur_p_idx *= 1.0 + (w_eq * eq_r + w_mf * mf_r)
            p_idx = cur_p_idx
        else:
            p_idx = float(eq_map[d_str]["portfolio_index"]) if d_str in eq_map else ((float(tracked_total_ser.loc[dt_ts]) / v0 * 100.0) if v0 > 0 else 100.0)
        p_ret = p_idx - 100.0

        b_val = (bench_units * b_idx) if (b_idx is not None and b0) else None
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
    mf_sum = dict((mf_res or {}).get("summary") or {})
    warns = list(eq_res.get("warnings") or [])
    if mf_res and mf_res.get("warnings"):
        warns.extend(mf_res["warnings"])

    if include_mf and mf_ts:
        dn = dt_index[-1].date()
        comb_xirr_p_val = compute_xirr(comb_xirr_p + [(dn, v_end_tracked)]) if (comb_xirr_p and v_end_tracked >= 0) else None
        b_end_val = last_row["benchmark_value"]
        comb_xirr_b_val = compute_xirr(comb_xirr_b + [(dn, b_end_val)]) if (comb_xirr_b and b_end_val is not None and b_end_val >= 0) else None
        comb_simple = ((v_end_tracked + comb_cap_out - comb_cap_in) / comb_cap_in * 100.0) if comb_cap_in > 0 else None
        b_simple = ((b_end_val + comb_cap_out - comb_cap_in) / comb_cap_in * 100.0) if (b_end_val is not None and comb_cap_in > 0) else None
        comb_alpha_xirr = (
            round((comb_xirr_p_val - comb_xirr_b_val) * 100.0, 2)
            if (comb_xirr_p_val is not None and comb_xirr_b_val is not None)
            else None
        )
        if static_mf_inr > 0:
            warns.append("Non-AMFI static MF balance (e.g. GIFT City USD) is included in end value but excluded from daily TWR so it does not create a fake 0% drag.")
    else:
        comb_xirr_p_val = eq_sum.get("portfolio_xirr")
        comb_xirr_b_val = eq_sum.get("benchmark_xirr")
        comb_simple = eq_sum.get("portfolio_simple_return_pct")
        b_simple = eq_sum.get("benchmark_simple_return_pct")
        comb_alpha_xirr = eq_sum.get("alpha_xirr_pct")

    comb_net_inv = float(eq_sum.get("net_invested") or 0.0) + (
        float(mf_sum.get("net_invested") or 0.0) if (include_mf and mf_ts) else 0.0
    ) + static_mf_inr
    summary = {
        "owner": eq_sum.get("owner"),
        "mode": "combined_transactions" if (include_mf and mf_ts and mf_sum.get("mode") == "mf_transactions") else eq_sum.get("mode"),
        "benchmark_key": benchmark_key,
        "benchmark_label": eq_sum.get("benchmark_label", benchmark_key),
        "start_date": combined_ts[0]["date"],
        "end_date": combined_ts[-1]["date"],
        "portfolio_start_value": round(v0, 2),
        "portfolio_end_value": round(v_end, 2),
        "net_invested": round(comb_net_inv, 2),
        "portfolio_simple_return_pct": round(comb_simple, 2) if comb_simple is not None else None,
        "portfolio_twr_pct": round(port_twr, 2),
        "portfolio_xirr": round(comb_xirr_p_val, 6) if comb_xirr_p_val is not None else None,
        "benchmark_matched_value": last_row["benchmark_value"],
        "benchmark_simple_return_pct": round(b_simple, 2) if b_simple is not None else None,
        "benchmark_twr_pct": round(float(bench_twr), 2) if bench_twr is not None else None,
        "benchmark_xirr": round(comb_xirr_b_val, 6) if comb_xirr_b_val is not None else None,
        "secondary_benchmark_key": sec_key,
        "secondary_benchmark_label": sec_label,
        "secondary_benchmark_twr_pct": round(float(sec_twr), 2) if sec_twr is not None else None,
        "alpha_twr_pct": alpha_twr,
        "alpha_xirr_pct": comb_alpha_xirr,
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
        key = str((h.get("symbol") if is_eq else h.get("scheme_name")) or "").strip().upper()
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


def build_mf_peer_bundle(
    owner: str | None = None,
    db_path: Path | str | None = None,
    end_date: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch 3Y+ NAV history ONCE and return pre-built comparison payloads for 1M, 6M, 1Y, and 3Y."""
    from datetime import timedelta
    from statistics import median

    end_dt = _to_date(end_date) if end_date else date.today()
    start_3y = end_dt - timedelta(days=365 * 3 + 5)
    days_map = {"1M": 30, "6M": 182, "1Y": 365, "3Y": 365 * 3}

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

    bench_sources: dict[str, str] = {}

    def _fetch_bench(bkey: str) -> tuple[str, pd.Series, bool, str, str, str]:
        s, src = _fetch_rolling_benchmark_tri(bkey, start_3y.isoformat(), end_dt.isoformat())
        label = BENCHMARKS.get(bkey, {}).get("label", bkey)
        return label, s, True, label, "Index", src

    extra_peers = [c for c in sorted(peer_codes) if c not in seen_codes]
    # Cap mfapi.in concurrency at 8 to avoid origin tail stalls while keeping cold fetches fast
    pool = ThreadPoolExecutor(max_workers=8)
    timed_out = False
    try:
        mf_futs = [pool.submit(_fetch_mf, m) for m in unique_mfs]
        bench_futs = [pool.submit(_fetch_bench, bk) for bk in bench_keys]
        peer_futs = [pool.submit(_fetch_peer, pc) for pc in extra_peers]

        code_to_name = {m["code"]: m["name"] for m in unique_mfs}
        for fut in mf_futs:
            try:
                full_name, ser, is_bench, short, cat = fut.result(timeout=20)
                if ser is not None and not ser.empty:
                    ser = ser.sort_index()
                    raw_series[full_name] = (ser, is_bench, short, cat)
            except Exception as exc:
                timed_out = True
                logger.debug("MF peer fetch failed: %s", exc)
        for fut in bench_futs:
            try:
                full_name, ser, is_bench, short, cat, src = fut.result(timeout=20)
                if ser is not None and not ser.empty:
                    ser = ser.sort_index()
                    raw_series[full_name] = (ser, is_bench, short, cat)
                    bench_sources[full_name] = src
            except Exception as exc:
                timed_out = True
                logger.debug("MF peer benchmark fetch failed: %s", exc)
        for m_code, m_name in code_to_name.items():
            if m_name in raw_series:
                peer_series[m_code] = raw_series[m_name][0]
        for fut in peer_futs:
            try:
                pcode, ser = fut.result(timeout=20)
                if ser is not None and not ser.empty:
                    peer_series[pcode] = ser.sort_index()
            except Exception as exc:
                timed_out = True
                logger.debug("Category peer fetch failed: %s", exc)
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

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

    # Compute 1M, 6M, 1Y, and 3Y Category Medians from curated peer baskets (all from already-cached NAVs)
    cat_medians: dict[str, tuple[float | None, float | None, float | None, float | None]] = {}
    for cat in needed_cats:
        r1ms: list[float] = []
        r6ms: list[float] = []
        r1s: list[float] = []
        r3s: list[float] = []
        for pc in CATEGORY_PEER_BASKETS[cat]:
            ps = peer_series.get(pc)
            if ps is None or ps.empty:
                continue
            r1m, f1m = _period_return(ps, end_dt - timedelta(days=30), cagr=False)
            r6m, f6m = _period_return(ps, end_dt - timedelta(days=182), cagr=False)
            r1, f1 = _period_return(ps, end_dt - timedelta(days=365), cagr=False)
            r3, f3 = _period_return(ps, end_dt - timedelta(days=365 * 3), cagr=True)
            if r1m is not None and f1m:
                r1ms.append(r1m)
            if r6m is not None and f6m:
                r6ms.append(r6m)
            if r1 is not None and f1:
                r1s.append(r1)
            if r3 is not None and f3:
                r3s.append(r3)
        cat_medians[cat] = (
            round(float(median(r1ms)), 2) if r1ms else None,
            round(float(median(r6ms)), 2) if r6ms else None,
            round(float(median(r1s)), 2) if r1s else None,
            round(float(median(r3s)), 2) if r3s else None,
        )

    n50_entry = raw_series.get("Nifty 50")
    n50_1y = _period_return(n50_entry[0], end_dt - timedelta(days=365))[0] if n50_entry else None

    scoreboard: list[dict[str, Any]] = []
    traces_by_win: dict[str, list[dict[str, Any]]] = {wk: [] for wk in days_map}

    for full_name, (ser, is_bench, short, cat) in raw_series.items():
        ret_1m, full_1m = _period_return(ser, end_dt - timedelta(days=30), cagr=False)
        ret_6m, full_6m = _period_return(ser, end_dt - timedelta(days=182), cagr=False)
        ret_1y, full_1y = _period_return(ser, end_dt - timedelta(days=365), cagr=False)
        cagr_3y, full_3y = _period_return(ser, end_dt - timedelta(days=365 * 3), cagr=True)
        alpha_1y = round(ret_1y - n50_1y, 2) if (ret_1y is not None and n50_1y is not None and not is_bench) else None
        med_1m, med_6m, med_1y, med_3y = cat_medians.get(cat, (None, None, None, None))
        alpha_cat_1y = round(ret_1y - med_1y, 2) if (ret_1y is not None and full_1y and med_1y is not None and not is_bench) else None

        for wk, wdays in days_map.items():
            wstart = end_dt - timedelta(days=wdays)
            sub_win = ser[ser.index >= pd.Timestamp(wstart)]
            win_tol = 7 if wk == "1M" else 20
            has_win = not sub_win.empty and (sub_win.index[0].date() <= wstart + timedelta(days=win_tol))
            if not sub_win.empty and (wk != "3Y" or has_win):
                base = float(sub_win.iloc[0])
                if base > 0:
                    norm = (sub_win / base) * 100.0
                    ret_series = ((sub_win / base) - 1.0) * 100.0
                    label = short if has_win else f"{short} (since {sub_win.index[0].date().isoformat()})"
                    traces_by_win[wk].append(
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
                "ret_1m_pct": ret_1m if full_1m else None,
                "cat_median_1m_pct": med_1m if not is_bench else None,
                "ret_6m_pct": ret_6m if full_6m else None,
                "cat_median_6m_pct": med_6m if not is_bench else None,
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
        wk: {
            "window": wk,
            "start_date": (end_dt - timedelta(days=wdays)).isoformat(),
            "end_date": end_dt.isoformat(),
            "benchmark_sources": bench_sources,
            "traces": traces_by_win[wk],
            "scoreboard": scoreboard,
        }
        for wk, wdays in days_map.items()
    }


def build_mf_peer_comparison(
    owner: str | None = None,
    window: str = "1Y",
    db_path: Path | str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Return MF peer comparison for a single window (`1M`, `6M`, `1Y`, or `3Y`)."""
    bundle = build_mf_peer_bundle(owner=owner, db_path=db_path, end_date=end_date)
    win_key = window if window in bundle else "1Y"
    return bundle[win_key]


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
        parsed_ter: float | None = None
        if explicit_ter is not None and str(explicit_ter).strip() != "":
            try:
                parsed_ter = max(0.0, float(str(explicit_ter).strip().rstrip("%")))
            except (TypeError, ValueError):
                parsed_ter = None
        if parsed_ter is not None:
            ter_pct = parsed_ter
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


def compute_rolling_and_drawdown(
    series: pd.Series,
    window_years: int = 1,
    window_days: int | None = None,
    window_label: str | None = None,
) -> dict[str, Any]:
    """Compute vectorized rolling returns (simple % for <=1Y, actual-day CAGR for >1Y) and drawdown stats.

    - Filters out non-finite (NaN/Inf) and non-positive values; normalizes timestamps to tz-naive midnight ``datetime64[ns]``.
    - Uses ``pd.merge_asof(..., direction="backward", tolerance=7D)`` so holiday gaps resolve cleanly without stale matches.
    - Uses actual elapsed calendar days (``/ 365.25``) for >1Y CAGR annualization and annualizes the 12% hurdle on <1Y windows.
    - Reports full drawdown cycle (``peak_date``, ``trough_date``, ``recovery_date``, ``fall_days``, ``recovery_days``),
      plus ``current_dd_pct``, ``days_underwater_now``, and ``ulcer_index``.
    """
    import numpy as np

    if series is None or series.empty:
        return {"has_data": False, "rolling": None, "drawdown": None}

    s = pd.to_numeric(series, errors="coerce")
    vals_raw = s.to_numpy(dtype=float)
    s = s[np.isfinite(vals_raw) & (vals_raw > 0)]
    if s.empty:
        return {"has_data": False, "rolling": None, "drawdown": None}

    idx = pd.to_datetime(s.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    # Normalize to midnight + exact nanosecond resolution to prevent Pandas 3.x [s] vs [us] merge_asof mismatch
    idx = idx.normalize().astype("datetime64[ns]")
    s = pd.Series(s.to_numpy(dtype=float), index=idx).sort_index()
    s = s[~s.index.duplicated(keep="last")]

    if window_days is not None:
        win_days = max(1, int(window_days))
        eff_years = win_days / 365.25
    else:
        win_y = max(1, int(window_years))
        win_days = int(round(365.25 * win_y))
        eff_years = float(win_y)
    is_cagr = win_days > 366
    eff_label = window_label or (f"{int(round(eff_years))}Y" if win_days >= 360 else f"{int(round(win_days / 30.44))}M")
    # Annualized-equivalent hurdle (~5.83% for 6M, 12.0% for 1Y / 3Y CAGR)
    hurdle_pct = 12.0 if (is_cagr or win_days >= 360) else round(((1.12 ** eff_years) - 1.0) * 100.0, 2)

    # 1. Underwater Drawdown (needs >= 2 points; handles monotonic all-time-high without fake "0d recovery")
    cum_max = s.cummax()
    dd = (s / cum_max - 1.0) * 100.0
    max_dd = float(dd.min())
    current_dd = float(dd.iloc[-1])
    last_peak_val = float(cum_max.iloc[-1])
    at_peak_dates = s[s >= last_peak_val].index
    last_peak_dt = at_peak_dates[-1] if not at_peak_dates.empty else s.index[0]
    days_underwater_now = int((s.index[-1] - last_peak_dt).days) if current_dd < -0.01 else 0
    ulcer_index = float(np.sqrt(np.mean(np.square(dd.to_numpy(dtype=float)))))

    if len(s) < 2 or max_dd >= -1e-6:
        dd_payload = {
            "dates": [d.strftime("%Y-%m-%d") for d in dd.index],
            "values": [round(float(v), 2) for v in dd.to_numpy()],
            "max_dd_pct": round(max_dd, 2),
            "peak_date": s.index[0].strftime("%Y-%m-%d"),
            "trough_date": s.index[0].strftime("%Y-%m-%d"),
            "fall_days": 0,
            "recovery_date": None,
            "recovery_days": None,
            "current_dd_pct": round(current_dd, 2),
            "days_underwater_now": days_underwater_now,
            "ulcer_index": round(ulcer_index, 2),
        }
    else:
        trough_dt = dd.idxmin()
        peak_slice = s.loc[:trough_dt]
        peak_dt = peak_slice.idxmax()
        fall_days = int((trough_dt - peak_dt).days)
        post_trough = s.loc[trough_dt:]
        recovered = post_trough[post_trough >= float(peak_slice.loc[peak_dt])]
        recovery_dt = recovered.index[0] if not recovered.empty else None
        recovery_days = int((recovery_dt - peak_dt).days) if recovery_dt is not None else None
        dd_payload = {
            "dates": [d.strftime("%Y-%m-%d") for d in dd.index],
            "values": [round(float(v), 2) for v in dd.to_numpy()],
            "max_dd_pct": round(max_dd, 2),
            "peak_date": peak_dt.strftime("%Y-%m-%d"),
            "trough_date": trough_dt.strftime("%Y-%m-%d"),
            "fall_days": fall_days,
            "recovery_date": recovery_dt.strftime("%Y-%m-%d") if recovery_dt is not None else None,
            "recovery_days": recovery_days,
            "current_dd_pct": round(current_dd, 2),
            "days_underwater_now": days_underwater_now,
            "ulcer_index": round(ulcer_index, 2),
        }

    # 2. Vectorized Rolling Returns (explicit datetime64[ns] on BOTH keys, 7-day holiday tolerance)
    target_ts = (s.index - pd.Timedelta(days=win_days)).astype("datetime64[ns]")
    df_cur = pd.DataFrame({"dt": s.index, "val": s.to_numpy(), "target_dt": target_ts})
    df_base = pd.DataFrame({"base_dt": s.index.astype("datetime64[ns]"), "base_val": s.to_numpy()})
    merged = pd.merge_asof(
        df_cur.sort_values("target_dt"),
        df_base,
        left_on="target_dt",
        right_on="base_dt",
        direction="backward",
        tolerance=pd.Timedelta(days=7),
    ).dropna(subset=["base_val"])

    if merged.empty:
        rolling_payload = None
    else:
        merged = merged.sort_values("dt")
        ratio = merged["val"].to_numpy(dtype=float) / merged["base_val"].to_numpy(dtype=float)
        if is_cagr:
            elapsed_days = (merged["dt"] - merged["base_dt"]).dt.days.to_numpy(dtype=float)
            actual_years = np.maximum(elapsed_days / 365.25, 1e-6)
            rets = (np.power(ratio, 1.0 / actual_years) - 1.0) * 100.0
        else:
            rets = (ratio - 1.0) * 100.0
        rets = rets[np.isfinite(rets)]
        if len(rets) == 0:
            rolling_payload = None
        else:
            ret_ser = pd.Series(rets, index=merged["dt"].iloc[: len(rets)])
            rolling_payload = {
                "dates": [d.strftime("%Y-%m-%d") for d in ret_ser.index],
                "values": [round(float(v), 2) for v in ret_ser.to_numpy()],
                "obs_count": int(len(ret_ser)),
                "min_pct": round(float(ret_ser.min()), 2),
                "min_date": ret_ser.idxmin().strftime("%Y-%m-%d"),
                "p10_pct": round(float(np.percentile(rets, 10)), 2),
                "median_pct": round(float(ret_ser.median()), 2),
                "mean_pct": round(float(ret_ser.mean()), 2),
                "p90_pct": round(float(np.percentile(rets, 90)), 2),
                "max_pct": round(float(ret_ser.max()), 2),
                "max_date": ret_ser.idxmax().strftime("%Y-%m-%d"),
                "std_pct": round(float(np.std(rets, ddof=1)), 2) if len(rets) > 1 else 0.0,
                "neg_pct": round(float((ret_ser < 0.0).mean() * 100.0), 1),
                "hurdle_pct": hurdle_pct,
                "gt_12_pct": round(float((ret_ser > hurdle_pct).mean() * 100.0), 1),
            }

    return {
        "has_data": True,
        "window_label": eff_label,
        "window_days": win_days,
        "window_years": round(eff_years, 2),
        "is_cagr": is_cagr,
        "hurdle_pct": hurdle_pct,
        "start_date": s.index[0].strftime("%Y-%m-%d"),
        "end_date": s.index[-1].strftime("%Y-%m-%d"),
        "span_years": round((s.index[-1] - s.index[0]).days / 365.25, 2),
        "rolling": rolling_payload,
        "drawdown": dd_payload,
    }


def _compute_rolling_comparison(
    fund_res: dict[str, Any],
    bm_res: dict[str, Any],
) -> dict[str, Any] | None:
    """Compute apples-to-apples rolling outperformance stats on exact overlapping dates."""
    f_roll = fund_res.get("rolling") if isinstance(fund_res, dict) else None
    b_roll = bm_res.get("rolling") if isinstance(bm_res, dict) else None
    if not f_roll or not b_roll:
        return None
    f_df = pd.DataFrame({
        "dt": pd.to_datetime(f_roll["dates"]).normalize().astype("datetime64[ns]"),
        "f_val": pd.to_numeric(f_roll["values"], errors="coerce"),
    }).dropna()
    b_df = pd.DataFrame({
        "dt": pd.to_datetime(b_roll["dates"]).normalize().astype("datetime64[ns]"),
        "b_val": pd.to_numeric(b_roll["values"], errors="coerce"),
    }).dropna()
    merged = f_df.merge(b_df, on="dt", how="inner")
    if merged.empty:
        return None
    diff = merged["f_val"] - merged["b_val"]
    return {
        "overlap_count": int(len(merged)),
        "beat_pct": round(float((diff > 0.0).mean() * 100.0), 1),
        "excess_median_pct": round(float(diff.median()), 2),
        "fund_median_pct": round(float(merged["f_val"].median()), 2),
        "bm_median_pct": round(float(merged["b_val"].median()), 2),
    }


# Verified live AMFI Direct-Growth index funds used as true TRI benchmark proxies (include dividends, zero PRI bias)
_ROLLING_TRI_INDEX_AMFI: dict[str, tuple[str, str]] = {
    "NIFTY_50": ("120716", "UTI Nifty 50 Index (TRI)"),
    "NIFTY_500": ("147625", "MO Nifty 500 Index (TRI)"),
    "NIFTY_MIDCAP_150": ("147622", "MO Nifty Midcap 150 Index (TRI)"),
    "NIFTY_SMALLCAP_250": ("147623", "MO Nifty Smallcap 250 Index (TRI)"),
}


def _fetch_rolling_benchmark_tri(
    benchmark_key: str,
    start_iso: str,
    end_iso: str,
) -> tuple[pd.Series, str]:
    """Fetch AMFI Direct-Growth Index Fund NAV as true TRI proxy; fall back to Yahoo PRI if unavailable or lacking coverage."""
    cfg = _ROLLING_TRI_INDEX_AMFI.get(benchmark_key)
    if cfg is not None:
        idx_code, idx_name = cfg
        try:
            tri_ser = fetch_mf_historical_nav(idx_code, idx_name, start_iso, end_iso)
            if tri_ser is not None and not tri_ser.empty:
                req_start = pd.Timestamp(start_iso) if start_iso else None
                tri_start = pd.Timestamp(tri_ser.index.min())
                # For recent windows (1M/6M/1Y/3Y) or Nifty 50 post-2013, return AMFI TRI immediately (zero Yahoo call)
                if req_start is None or tri_start <= req_start + pd.Timedelta(days=30):
                    return tri_ser, "TRI (AMFI Index Fund)"
                # Only hit Yahoo PRI when the TRI index fund genuinely launched after the requested start date
                pri_ser = fetch_benchmark_series(benchmark_key, start_iso, end_iso)
                if pri_ser is not None and not pri_ser.empty and pd.Timestamp(pri_ser.index.min()) < tri_start - pd.Timedelta(days=30):
                    return pri_ser, "PRI (Yahoo fallback)"
                return tri_ser, "TRI (AMFI Index Fund)"
        except Exception as exc:
            logger.warning("AMFI TRI benchmark fetch failed for %s (%s): %s", benchmark_key, idx_code, exc)
    pri_ser = fetch_benchmark_series(benchmark_key, start_iso, end_iso)
    return (pri_ser if pri_ser is not None else pd.Series(dtype=float)), "PRI (Yahoo fallback)"


def _normalize_clean_price_series(ser: pd.Series | None) -> pd.Series:
    import numpy as np

    if ser is None or ser.empty:
        return pd.Series(dtype=float)
    s = pd.to_numeric(ser, errors="coerce")
    vals = s.to_numpy(dtype=float)
    s = s[np.isfinite(vals) & (vals > 0)]
    if s.empty:
        return pd.Series(dtype=float)
    idx = pd.to_datetime(s.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    out = pd.Series(s.to_numpy(dtype=float), index=idx.normalize().astype("datetime64[ns]")).sort_index()
    return out[~out.index.duplicated(keep="last")]


def _compute_capture_ratios(
    fund_ser: pd.Series,
    bm_ser: pd.Series,
    max_months: int = 36,
) -> dict[str, Any] | None:
    """Compute Morningstar geometric monthly Upside / Downside Capture Ratios (trailing 3Y or available span)."""
    import numpy as np

    fs = _normalize_clean_price_series(fund_ser)
    bs = _normalize_clean_price_series(bm_ser)
    if len(fs) < 60 or len(bs) < 60:
        return None

    # Align on exact daily overlap before month-end resampling so partial start/end months match apples-to-apples
    df = pd.DataFrame({"f": fs, "b": bs}).dropna()
    if len(df) < 60:
        return None
    me = df.resample("ME").last().dropna()
    rets = me.pct_change().dropna()
    if len(rets) > max_months:
        rets = rets.iloc[-max_months:]
    if len(rets) < 6:
        return None

    up = rets[rets["b"] > 0]
    dn = rets[rets["b"] < 0]

    up_cap: float | None = None
    if len(up) >= 3:
        n_up = float(len(up))
        f_g = float(np.prod(1.0 + up["f"].to_numpy(dtype=float)) ** (1.0 / n_up) - 1.0)
        b_g = float(np.prod(1.0 + up["b"].to_numpy(dtype=float)) ** (1.0 / n_up) - 1.0)
        if np.isfinite(f_g) and np.isfinite(b_g) and abs(b_g) > 1e-6:
            up_cap = round(f_g / b_g * 100.0, 1)

    dn_cap: float | None = None
    if len(dn) >= 3:
        n_dn = float(len(dn))
        f_g = float(np.prod(1.0 + dn["f"].to_numpy(dtype=float)) ** (1.0 / n_dn) - 1.0)
        b_g = float(np.prod(1.0 + dn["b"].to_numpy(dtype=float)) ** (1.0 / n_dn) - 1.0)
        if np.isfinite(f_g) and np.isfinite(b_g) and abs(b_g) > 1e-6:
            dn_cap = round(f_g / b_g * 100.0, 1)

    if up_cap is None and dn_cap is None:
        return None
    return {
        "up_capture_pct": up_cap,
        "down_capture_pct": dn_cap,
        "months_used": int(len(rets)),
        "up_months": int(len(up)),
        "down_months": int(len(dn)),
    }


def _compute_calendar_year_returns(
    fund_ser: pd.Series,
    bm_ser: pd.Series,
    max_years: int = 7,
) -> list[dict[str, Any]]:
    """Compute apples-to-apples Calendar-Year returns (Fund vs Benchmark), marking partial/YTD years."""
    fs = _normalize_clean_price_series(fund_ser)
    bs = _normalize_clean_price_series(bm_ser)
    if len(fs) < 2:
        return []

    last_dt = fs.index[-1]
    cur_yr = int(last_dt.year)
    years = sorted({int(y) for y in fs.index.year})[-max_years:]
    rows: list[dict[str, Any]] = []

    for yr in years:
        f_yr = fs[fs.index.year == yr]
        if f_yr.empty:
            continue
        f_prev = fs[fs.index.year < yr]
        is_launch_yr = f_prev.empty
        is_ytd = yr == cur_yr and (last_dt.month < 12 or last_dt.day < 28)

        f_start_dt = f_prev.index[-1] if not is_launch_yr else f_yr.index[0]
        f_start_val = float(f_prev.iloc[-1] if not is_launch_yr else f_yr.iloc[0])
        f_end_dt = f_yr.index[-1]
        f_end_val = float(f_yr.iloc[-1])
        if f_start_val <= 0 or f_start_dt >= f_end_dt:
            continue
        f_ret = (f_end_val / f_start_val - 1.0) * 100.0

        b_ret: float | None = None
        if not bs.empty:
            # Align benchmark strictly to Fund's start/end bounds (prevents partial-year mismatch)
            b_start_slice = bs.loc[:f_start_dt]
            b_end_slice = bs.loc[:f_end_dt]
            if not b_start_slice.empty and not b_end_slice.empty:
                # Reject stale start if benchmark did not exist yet when the fund started
                if abs((f_start_dt - b_start_slice.index[-1]).days) <= 10 and abs((f_end_dt - b_end_slice.index[-1]).days) <= 10:
                    bv0 = float(b_start_slice.iloc[-1])
                    bv1 = float(b_end_slice.iloc[-1])
                    if bv0 > 0:
                        b_ret = (bv1 / bv0 - 1.0) * 100.0

        lbl = f"{yr} YTD" if is_ytd else (f"{yr}*" if is_launch_yr else str(yr))
        rows.append(
            {
                "year": yr,
                "label": lbl,
                "fund_ret_pct": round(f_ret, 2),
                "bm_ret_pct": round(b_ret, 2) if b_ret is not None else None,
                "excess_pct": round(f_ret - b_ret, 2) if b_ret is not None else None,
                "is_partial": bool(is_launch_yr or is_ytd),
            }
        )
    return rows


def _finalize_rolling_lab_payload(
    *,
    amfi_code: str,
    scheme_name: str,
    fund_ser: pd.Series,
    bm_ser: pd.Series,
    bm_source: str,
    benchmark_key: str,
    eff_label: str,
    win_days: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fund_clean = _normalize_clean_price_series(fund_ser)
    fund_res = compute_rolling_and_drawdown(fund_clean, window_days=win_days, window_label=eff_label)

    bm_clean = _normalize_clean_price_series(bm_ser)
    bm_res = {"has_data": False, "rolling": None, "drawdown": None}
    bm_aligned = pd.Series(dtype=float)
    if not bm_clean.empty and fund_res.get("start_date"):
        bm_aligned = bm_clean.loc[pd.Timestamp(fund_res["start_date"]):]
        if not bm_aligned.empty:
            bm_res = compute_rolling_and_drawdown(bm_aligned, window_days=win_days, window_label=eff_label)

    out: dict[str, Any] = {
        "amfi_code": amfi_code,
        "scheme_name": scheme_name,
        "benchmark_key": benchmark_key,
        "benchmark_label": BENCHMARKS.get(benchmark_key, {}).get("label", benchmark_key),
        "benchmark_source": bm_source,
        "benchmark_start_date": bm_aligned.index[0].strftime("%Y-%m-%d") if not bm_aligned.empty else None,
        "window_label": eff_label,
        "window_days": win_days,
        "fund": fund_res,
        "benchmark": bm_res,
        "comparison": _compute_rolling_comparison(fund_res, bm_res),
        "capture_ratios": _compute_capture_ratios(fund_clean, bm_aligned) if not bm_aligned.empty else None,
        "calendar_years": _compute_calendar_year_returns(fund_clean, bm_aligned),
    }
    if extra:
        out.update(extra)
    return out


def build_rolling_drawdown_lab(
    amfi_code: str,
    scheme_name: str = "",
    benchmark_key: str = "NIFTY_500",
    window_years: int = 1,
    window_label: str | None = None,
) -> dict[str, Any]:
    """Fetch MF NAV & TRI benchmark series in parallel (reusing TTL caches) and compute rolling, drawdown, capture & CY stats."""
    code = str(amfi_code or "").strip()
    if not code or not code.isdigit():
        raise ValueError("Enter a valid numeric AMFI scheme code (e.g., 153738).")

    win_map = {"6M": 182, "1Y": 365, "3Y": 1095}
    eff_label = window_label if window_label in win_map else ("3Y" if int(window_years) >= 3 else "1Y")
    win_days = win_map[eff_label]

    end_iso = date.today().isoformat()
    pool = ThreadPoolExecutor(max_workers=2)
    timed_out = False
    bm_ser = pd.Series(dtype=float)
    bm_source = "PRI (Yahoo fallback)"
    try:
        f_mf = pool.submit(fetch_mf_historical_nav, code, scheme_name, "2013-01-01", end_iso)
        f_bm = pool.submit(_fetch_rolling_benchmark_tri, benchmark_key, "2013-01-01", end_iso)
        try:
            mf_ser = f_mf.result(timeout=20)
        except TimeoutError:
            timed_out = True
            raise
        try:
            bm_ser, bm_source = f_bm.result(timeout=20)
        except TimeoutError as exc:
            timed_out = True
            logger.warning("Benchmark fetch timed out in Rolling Lab (%s): %s", benchmark_key, exc)
            bm_ser = pd.Series(dtype=float)
        except Exception as exc:
            logger.warning("Benchmark fetch failed in Rolling Lab (%s): %s", benchmark_key, exc)
            bm_ser = pd.Series(dtype=float)
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

    if mf_ser is None or mf_ser.empty:
        raise ValueError(f"No historical AMFI NAV data returned for scheme code {code}.")

    return _finalize_rolling_lab_payload(
        amfi_code=code,
        scheme_name=scheme_name or f"AMFI {code}",
        fund_ser=mf_ser,
        bm_ser=bm_ser,
        bm_source=bm_source,
        benchmark_key=benchmark_key,
        eff_label=eff_label,
        win_days=win_days,
    )


def _build_combined_mf_index_series(
    nav_map: dict[str, pd.Series],
    units_map: dict[str, float],
) -> pd.Series:
    """Build a vectorized, launch-jump-free Base-100 MF portfolio index weighted by prior-day value.

    Funds with later launch dates contribute 0 return/weight on their launch day so adding a newer
    fund never creates an artificial jump in rolling returns or drawdowns.
    """
    import numpy as np

    clean_navs: dict[str, pd.Series] = {}
    for code, ser in nav_map.items():
        u = float(units_map.get(code) or 0.0)
        if u <= 0 or ser is None or ser.empty:
            continue
        s = _normalize_clean_price_series(ser)
        if s.empty:
            continue
        clean_navs[code] = s

    if not clean_navs:
        return pd.Series(dtype=float)

    # Align on union of AMFI dates; ffill only forward (leaves pre-launch as NaN!)
    nav_df = pd.DataFrame(clean_navs).sort_index().ffill()
    if nav_df.empty:
        return pd.Series(dtype=float)

    units_ser = pd.Series({c: float(units_map[c]) for c in nav_df.columns})
    val_df = nav_df.mul(units_ser, axis=1)
    prev_val = val_df.shift(1)
    ret_df = nav_df.pct_change(fill_method=None)

    valid = ret_df.notna() & prev_val.notna() & (prev_val > 0)
    w_num = (prev_val.where(valid, 0.0) * ret_df.where(valid, 0.0)).sum(axis=1)
    w_den = prev_val.where(valid, 0.0).sum(axis=1)
    w_den_arr = w_den.to_numpy(dtype=float)
    port_ret = np.where(w_den_arr > 0.0, w_num.to_numpy(dtype=float) / np.where(w_den_arr > 0.0, w_den_arr, 1.0), 0.0)
    port_ret = np.where(np.isfinite(port_ret) & (port_ret > -0.99), port_ret, 0.0)
    idx_vals = 100.0 * np.cumprod(1.0 + port_ret)
    return pd.Series(idx_vals, index=nav_df.index, dtype=float, name="COMBINED_MF")


def build_combined_mf_rolling_drawdown_lab(
    mf_holdings: list[dict[str, Any]],
    benchmark_key: str = "NIFTY_500",
    window_years: int = 1,
    window_label: str | None = None,
) -> dict[str, Any]:
    """Fetch all held AMFI MF NAV histories in parallel and compute Combined MF rolling, drawdown, capture & CY stats."""
    units_by_code: dict[str, float] = {}
    name_by_code: dict[str, str] = {}
    skipped_non_amfi: list[str] = []
    for m in mf_holdings or []:
        code = str(m.get("amfi_code") or "").strip()
        sname = str(m.get("scheme_name") or "").strip()
        units = float(m.get("units") if m.get("units") is not None else (m.get("quantity") or 0.0))
        if units <= 0:
            continue
        if not code.isdigit():
            if sname:
                skipped_non_amfi.append(sname)
            continue
        units_by_code[code] = units_by_code.get(code, 0.0) + units
        name_by_code.setdefault(code, sname or f"AMFI {code}")

    if not units_by_code:
        raise ValueError("No numeric AMFI-coded mutual funds found in current scope.")

    win_map = {"6M": 182, "1Y": 365, "3Y": 1095}
    eff_label = window_label if window_label in win_map else ("3Y" if int(window_years) >= 3 else "1Y")
    win_days = win_map[eff_label]
    end_iso = date.today().isoformat()

    nav_map: dict[str, pd.Series] = {}
    bm_ser = pd.Series(dtype=float)
    bm_source = "PRI (Yahoo fallback)"
    pool = ThreadPoolExecutor(max_workers=min(8, len(units_by_code) + 1))
    timed_out = False
    try:
        f_mfs = {
            code: pool.submit(fetch_mf_historical_nav, code, name_by_code[code], "2013-01-01", end_iso)
            for code in units_by_code
        }
        f_bm = pool.submit(_fetch_rolling_benchmark_tri, benchmark_key, "2013-01-01", end_iso)
        for code, fut in f_mfs.items():
            try:
                ser = fut.result(timeout=20)
                if ser is not None and not ser.empty:
                    nav_map[code] = ser
            except TimeoutError:
                timed_out = True
                logger.warning("AMFI NAV fetch timed out in Combined MF Rolling Lab (%s)", code)
            except Exception as exc:
                logger.warning("AMFI NAV fetch failed in Combined MF Rolling Lab (%s): %s", code, exc)
        try:
            bm_ser, bm_source = f_bm.result(timeout=20)
        except TimeoutError as exc:
            timed_out = True
            logger.warning("Benchmark fetch timed out in Combined MF Rolling Lab (%s): %s", benchmark_key, exc)
        except Exception as exc:
            logger.warning("Benchmark fetch failed in Combined MF Rolling Lab (%s): %s", benchmark_key, exc)
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

    comb_ser = _build_combined_mf_index_series(nav_map, units_by_code)
    if comb_ser.empty:
        raise ValueError("No historical AMFI NAV data returned for held mutual funds.")

    return _finalize_rolling_lab_payload(
        amfi_code="__COMBINED_MF__",
        scheme_name=f"Combined MF Portfolio ({len(nav_map)}/{len(units_by_code)} AMFI funds)",
        fund_ser=comb_ser,
        bm_ser=bm_ser,
        bm_source=bm_source,
        benchmark_key=benchmark_key,
        eff_label=eff_label,
        win_days=win_days,
        extra={
            "included_count": len(nav_map),
            "total_amfi_count": len(units_by_code),
            "skipped_non_amfi": sorted(set(skipped_non_amfi)),
        },
    )
