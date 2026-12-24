"""Cached Streamlit data-access helpers wrapping `core/` analytics and DB queries."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, timedelta
import logging
from pathlib import Path
import threading
import time
from typing import Any

import streamlit as st

from core.analytics import (
    build_mf_peer_comparison,
    compare_combined_portfolio_vs_benchmark,
    compare_mf_vs_benchmark,
    compare_portfolio_vs_benchmark,
    get_portfolio_snapshot,
)
from core.db import (
    get_connection,
    get_import_logs,
    query_cap_allocations,
    query_holding_baselines,
    query_holdings,
    query_mf_holdings,
    query_other_assets,
    query_transactions,
)
from core.market_data import clear_market_cache

logger = logging.getLogger(__name__)

_BG_TTL_SECONDS = 900.0
_BG_ERR_BACKOFF_SECONDS = 45.0
_BG_MAX_ENTRIES = 128
_BG_LOCK = threading.Lock()
_CACHE_EPOCH = 0
_BG_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bench-warm")
_FG_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bench-fg")
_SNAP_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="snap-live")
_CAP_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cap-split")
_BG_BENCH_RESULTS: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_BG_INFLIGHT_FUTURES: dict[tuple[Any, ...], Future[dict[str, Any]]] = {}
_BG_TASK_ERRORS: dict[tuple[Any, ...], str] = {}
_BG_TASK_ERR_TS: dict[tuple[Any, ...], float] = {}
_CAP_JOBS: dict[tuple[Any, ...], dict[str, Any]] = {}
DEFAULT_WARMUP_BENCHMARK = "NIFTY_MIDCAP_150"


def _prune_bg_caches_unlocked() -> None:
    """Drop expired or excess background cache entries to keep RAM bounded."""
    now = time.monotonic()
    stale_res = [k for k, (ts, _) in _BG_BENCH_RESULTS.items() if (now - ts) >= _BG_TTL_SECONDS]
    for k in stale_res:
        _BG_BENCH_RESULTS.pop(k, None)
    while len(_BG_BENCH_RESULTS) > _BG_MAX_ENTRIES:
        oldest_k = min(_BG_BENCH_RESULTS.keys(), key=lambda k: _BG_BENCH_RESULTS[k][0])
        _BG_BENCH_RESULTS.pop(oldest_k, None)
    stale_err = [k for k, ts in _BG_TASK_ERR_TS.items() if (now - ts) >= _BG_ERR_BACKOFF_SECONDS * 4]
    for k in stale_err:
        _BG_TASK_ERR_TS.pop(k, None)
        _BG_TASK_ERRORS.pop(k, None)


def _db_file_signature(db_path: Path | str | None = None) -> tuple[int, int, int, int]:
    """Return `(db_mtime_ns, db_size, wal_mtime_ns, wal_size)` so external MCP writes bust caches immediately."""
    from config import DB_PATH

    p = Path(db_path) if db_path else DB_PATH
    try:
        st_db = p.stat()
        db_m, db_s = st_db.st_mtime_ns, st_db.st_size
    except OSError:
        db_m, db_s = 0, 0
    wal = p.with_name(p.name + "-wal")
    try:
        st_w = wal.stat()
        w_m, w_s = st_w.st_mtime_ns, st_w.st_size
    except OSError:
        w_m, w_s = 0, 0
    return (db_m, db_s, w_m, w_s)


def get_data_version(db_path: Path | str | None = None) -> int:
    manual_ver = int(st.session_state.get("data_version", 0))
    sig = _db_file_signature(db_path)
    # Combine manual UI invalidations with external file/WAL fingerprint (e.g., MCP writes)
    return abs(hash((manual_ver, sig))) % 1_000_000_000


def invalidate_all_caches(clear_live_market: bool = False) -> None:
    """Invalidate Streamlit caches (and optionally the in-memory market TTL cache)."""
    global _CACHE_EPOCH
    if clear_live_market:
        clear_market_cache()
    with _BG_LOCK:
        _CACHE_EPOCH += 1
        _BG_BENCH_RESULTS.clear()
        _BG_INFLIGHT_FUTURES.clear()
        _BG_TASK_ERRORS.clear()
        _BG_TASK_ERR_TS.clear()
    st.session_state["data_version"] = int(st.session_state.get("data_version", 0)) + 1
    st.cache_data.clear()


def _ensure_bg_future(
    bg_key: tuple[Any, ...],
    fn: Any,
    executor: ThreadPoolExecutor,
) -> tuple[dict[str, Any] | None, Future[dict[str, Any]] | None]:
    """Return `(fresh_result, None)` or `(None, inflight_future)` without duplicating concurrent work."""
    now = time.monotonic()
    with _BG_LOCK:
        cached = _BG_BENCH_RESULTS.get(bg_key)
        if cached is not None:
            ts, payload = cached
            if (now - ts) < _BG_TTL_SECONDS:
                return payload, None
            _BG_BENCH_RESULTS.pop(bg_key, None)

        fut = _BG_INFLIGHT_FUTURES.get(bg_key)
        if fut is None:
            _BG_TASK_ERRORS.pop(bg_key, None)
            _BG_TASK_ERR_TS.pop(bg_key, None)
            captured_epoch = _CACHE_EPOCH

            def _wrapped() -> dict[str, Any]:
                try:
                    res = fn()
                    with _BG_LOCK:
                        # Guard against stale pre-invalidation writes finishing after cache clear
                        if _CACHE_EPOCH == captured_epoch:
                            _BG_BENCH_RESULTS[bg_key] = (time.monotonic(), res)
                    return res
                except Exception as exc:
                    with _BG_LOCK:
                        if _CACHE_EPOCH == captured_epoch:
                            _BG_TASK_ERRORS[bg_key] = str(exc) or type(exc).__name__
                            _BG_TASK_ERR_TS[bg_key] = time.monotonic()
                    logger.warning("Benchmark task failed for %s: %s", bg_key[:3], exc)
                    raise
                finally:
                    with _BG_LOCK:
                        if _BG_INFLIGHT_FUTURES.get(bg_key) is fut:
                            _BG_INFLIGHT_FUTURES.pop(bg_key, None)

            fut = executor.submit(_wrapped)
            _BG_INFLIGHT_FUTURES[bg_key] = fut
        return None, fut


def _run_or_join_single_flight(
    bg_key: tuple[Any, ...],
    fn: Any,
    wait: bool,
    executor_override: ThreadPoolExecutor | None = None,
) -> dict[str, Any] | None:
    """Share an in-flight Future or return fresh (<900s TTL) result; never duplicate concurrent work."""
    executor = executor_override or (_FG_EXECUTOR if wait else _BG_EXECUTOR)
    payload, fut = _ensure_bg_future(bg_key, fn, executor)
    if payload is not None:
        return payload
    if not wait or fut is None:
        return None
    return fut.result(timeout=35)


def request_or_peek_bg_task(
    bg_key: tuple[Any, ...],
    fn: Any,
    quick_wait: float = 0.35,
) -> tuple[dict[str, Any] | None, str | None, bool]:
    """Wait briefly (`<= quick_wait`s) so fast slices render inline; otherwise return `(None, None, True)` without blocking UI."""
    from concurrent.futures import TimeoutError as FuturesTimeoutError

    payload, fut = _ensure_bg_future(bg_key, fn, _FG_EXECUTOR)
    if payload is not None:
        return payload, None, False
    assert fut is not None
    try:
        res = fut.result(timeout=quick_wait)
        return res, None, False
    except FuturesTimeoutError:
        return None, None, True
    except Exception as exc:
        return None, (str(exc) or type(exc).__name__), False


def is_bg_task_finished(bg_key: tuple[Any, ...]) -> bool:
    """Return True once `bg_key` has either completed with a result/error or is not running."""
    now = time.monotonic()
    with _BG_LOCK:
        cached = _BG_BENCH_RESULTS.get(bg_key)
        if cached is not None and (now - cached[0]) < _BG_TTL_SECONDS:
            return True
        if bg_key in _BG_TASK_ERRORS:
            return True
        fut = _BG_INFLIGHT_FUTURES.get(bg_key)
        return fut is None or fut.done()


def default_warmup_specs(
    owner: str | None,
    db_path: Path,
    version: int,
    ref_date: date | None = None,
) -> list[tuple[tuple[Any, ...], Any]]:
    """Canonical default 1Y keys shared between background warmup and Benchmarks tab."""
    today = ref_date or date.today()
    start_1y = (today - timedelta(days=365)).isoformat()
    end_iso = today.isoformat()
    db_str = str(db_path)

    return [
        (
            ("eq", owner, DEFAULT_WARMUP_BENCHMARK, start_1y, end_iso, (), True, db_str, version, None, None),
            lambda: compare_portfolio_vs_benchmark(
                owner=owner, benchmark_key=DEFAULT_WARMUP_BENCHMARK,
                start_date=start_1y, end_date=end_iso, adjust_for_splits=True, db_path=db_path,
            ),
        ),
        (
            ("eq", owner, DEFAULT_WARMUP_BENCHMARK, start_1y, end_iso, (), True, db_str, version, "India", None),
            lambda: compare_portfolio_vs_benchmark(
                owner=owner, benchmark_key=DEFAULT_WARMUP_BENCHMARK,
                start_date=start_1y, end_date=end_iso, adjust_for_splits=True, region="India", db_path=db_path,
            ),
        ),
        (
            ("mf", owner, DEFAULT_WARMUP_BENCHMARK, start_1y, end_iso, "ALL", db_str, version),
            lambda: compare_mf_vs_benchmark(
                owner=owner, benchmark_key=DEFAULT_WARMUP_BENCHMARK,
                start_date=start_1y, end_date=end_iso, scheme_filter="ALL", db_path=db_path,
            ),
        ),
    ]


def _store_bg_if_fresh(bg_key: tuple[Any, ...], res: dict[str, Any], expected_epoch: int | None = None) -> None:
    with _BG_LOCK:
        if expected_epoch is not None and _CACHE_EPOCH != expected_epoch:
            return
        _BG_BENCH_RESULTS[bg_key] = (time.monotonic(), res)


def trigger_background_warmup(owner: str | None, db_path: Path, version: int) -> None:
    """Launch non-blocking warmup: 2 priority workers + chained slice jobs using cached market history."""
    if not db_path.exists():
        return
    with _BG_LOCK:
        epoch_snap = _CACHE_EPOCH
    today = date.today()
    start_1y = (today - timedelta(days=365)).isoformat()
    end_iso = today.isoformat()
    db_str = str(db_path)

    def _run_comb_and_followups() -> dict[str, Any]:
        primary = compare_combined_portfolio_vs_benchmark(
            owner=owner, benchmark_key=DEFAULT_WARMUP_BENCHMARK, secondary_benchmark_key="NIFTY_50",
            start_date=start_1y, end_date=end_iso, adjust_for_splits=True, include_mf=True, db_path=db_path,
        )
        # Chain cheap slices that reuse the already-cached market series (~20ms each)
        for follow_key, follow_fn in (
            (
                ("mf", owner, DEFAULT_WARMUP_BENCHMARK, start_1y, end_iso, "ALL", db_str, version),
                lambda: compare_mf_vs_benchmark(
                    owner=owner, benchmark_key=DEFAULT_WARMUP_BENCHMARK,
                    start_date=start_1y, end_date=end_iso, scheme_filter="ALL", db_path=db_path,
                ),
            ),
            (
                ("comb", owner, DEFAULT_WARMUP_BENCHMARK, "NIFTY_50", start_1y, end_iso, (), True, db_str, version, "India", None, True),
                lambda: compare_combined_portfolio_vs_benchmark(
                    owner=owner, benchmark_key=DEFAULT_WARMUP_BENCHMARK, secondary_benchmark_key="NIFTY_50",
                    start_date=start_1y, end_date=end_iso, adjust_for_splits=True, region="India", include_mf=True, db_path=db_path,
                ),
            ),
        ):
            try:
                _store_bg_if_fresh(follow_key, follow_fn(), expected_epoch=epoch_snap)
            except Exception:
                pass
        return primary

    def _run_peer_and_followups() -> dict[str, Any]:
        primary = build_mf_peer_comparison(owner=owner, window="1Y", db_path=db_path)
        for win in ("3Y", "6M"):
            try:
                _store_bg_if_fresh(
                    ("mf_peer", owner, win, db_str, version),
                    build_mf_peer_comparison(owner=owner, window=win, db_path=db_path),
                    expected_epoch=epoch_snap,
                )
            except Exception:
                pass
        return primary

    _run_or_join_single_flight(
        ("comb", owner, DEFAULT_WARMUP_BENCHMARK, "NIFTY_50", start_1y, end_iso, (), True, db_str, version, None, None, True),
        _run_comb_and_followups,
        wait=False,
    )
    _run_or_join_single_flight(
        ("mf_peer", owner, "1Y", db_str, version),
        _run_peer_and_followups,
        wait=False,
    )


@st.cache_data(ttl=900, show_spinner=False)
def cached_snapshot(
    owner: str | None,
    include_mf: bool,
    db_path_str: str,
    version: int,
) -> dict[str, Any]:
    _ = version
    bg_key = ("snap", owner, include_mf, db_path_str, version)
    res = _run_or_join_single_flight(
        bg_key,
        lambda: get_portfolio_snapshot(
            owner=owner,
            include_mf=include_mf,
            db_path=Path(db_path_str),
            include_xirr=False,
            live_prices=True,
        ),
        wait=True,
        executor_override=_SNAP_EXECUTOR,
    )
    assert res is not None
    return res


def is_snapshot_live_ready(owner: str | None, db_path: Path, version: int) -> bool:
    """Return True when the background live snapshot has finished (or is not running)."""
    bg_key = ("snap", owner, True, str(db_path), version)
    with _BG_LOCK:
        cached = _BG_BENCH_RESULTS.get(bg_key)
        if cached is not None and (time.monotonic() - cached[0]) < _BG_TTL_SECONDS:
            return True
        fut = _BG_INFLIGHT_FUTURES.get(bg_key)
        return fut is None or fut.done()


@st.cache_data(ttl=900, show_spinner=False)
def cached_combined_benchmark_comparison(
    owner: str | None,
    benchmark_key: str,
    secondary_benchmark_key: str | None,
    start_date: str | None,
    end_date: str | None,
    exclude_symbols: tuple[str, ...],
    adjust_for_splits: bool,
    db_path_str: str,
    version: int,
    region: str | None = None,
    advisory_source: str | None = None,
    include_mf: bool = True,
) -> dict[str, Any]:
    _ = version
    bg_key = (
        "comb", owner, benchmark_key, secondary_benchmark_key, start_date, end_date,
        exclude_symbols, adjust_for_splits, db_path_str, version, region, advisory_source, include_mf,
    )
    res = _run_or_join_single_flight(
        bg_key,
        lambda: compare_combined_portfolio_vs_benchmark(
            owner=owner,
            benchmark_key=benchmark_key,
            secondary_benchmark_key=secondary_benchmark_key,
            start_date=start_date,
            end_date=end_date,
            exclude_symbols=list(exclude_symbols),
            adjust_for_splits=adjust_for_splits,
            region=region,
            advisory_source=advisory_source,
            include_mf=include_mf,
            db_path=Path(db_path_str),
        ),
        wait=True,
    )
    assert res is not None
    return res


@st.cache_data(ttl=900, show_spinner=False)
def cached_benchmark_comparison(
    owner: str | None,
    benchmark_key: str,
    start_date: str | None,
    end_date: str | None,
    exclude_symbols: tuple[str, ...],
    adjust_for_splits: bool,
    db_path_str: str,
    version: int,
    region: str | None = None,
    advisory_source: str | None = None,
) -> dict[str, Any]:
    _ = version
    bg_key = ("eq", owner, benchmark_key, start_date, end_date, exclude_symbols, adjust_for_splits, db_path_str, version, region, advisory_source)
    res = _run_or_join_single_flight(
        bg_key,
        lambda: compare_portfolio_vs_benchmark(
            owner=owner,
            benchmark_key=benchmark_key,
            start_date=start_date,
            end_date=end_date,
            exclude_symbols=list(exclude_symbols),
            adjust_for_splits=adjust_for_splits,
            region=region,
            advisory_source=advisory_source,
            db_path=Path(db_path_str),
        ),
        wait=True,
    )
    assert res is not None
    return res


@st.cache_data(ttl=900, show_spinner=False)
def cached_mf_benchmark_comparison(
    owner: str | None,
    benchmark_key: str,
    start_date: str | None,
    end_date: str | None,
    scheme_filter: str | None,
    db_path_str: str,
    version: int,
) -> dict[str, Any]:
    _ = version
    bg_key = ("mf", owner, benchmark_key, start_date, end_date, scheme_filter, db_path_str, version)
    res = _run_or_join_single_flight(
        bg_key,
        lambda: compare_mf_vs_benchmark(
            owner=owner,
            benchmark_key=benchmark_key,
            start_date=start_date,
            end_date=end_date,
            scheme_filter=scheme_filter,
            db_path=Path(db_path_str),
        ),
        wait=True,
    )
    assert res is not None
    return res


@st.cache_data(ttl=300, show_spinner=False)
def cached_mf_peer_comparison(
    owner: str | None,
    window: str,
    db_path_str: str,
    version: int,
) -> dict[str, Any]:
    _ = version
    bg_key = ("mf_peer", owner, window, db_path_str, version)
    res = _run_or_join_single_flight(
        bg_key,
        lambda: build_mf_peer_comparison(
            owner=owner,
            window=window,
            db_path=Path(db_path_str),
        ),
        wait=True,
    )
    assert res is not None
    return res


@st.cache_data(ttl=900, show_spinner=False)
def _cached_eq_mf_rows(
    owner: str | None,
    account_id: int | None,
    db_path_str: str,
    version: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    _ = version
    path = Path(db_path_str)
    return (
        query_holdings(owner=owner, account_id=account_id, db_path=path),
        query_mf_holdings(owner=owner, account_id=account_id, db_path=path),
    )


def _enrich_raw_snapshot(
    raw_snap: dict[str, Any],
    owner: str | None,
    account_id: int | None,
    db_path: Path,
    version: int,
) -> dict[str, Any]:
    """Enrich a raw snapshot with `extra_data` and optionally filter to `account_id`."""
    eq_db_rows, mf_db_rows = _cached_eq_mf_rows(
        owner=owner,
        account_id=account_id,
        db_path_str=str(db_path),
        version=version,
    )

    eq_extra_map: dict[tuple[Any, str], dict[str, Any]] = {}
    eq_meta_map: dict[tuple[Any, str], dict[str, Any]] = {}
    for r in eq_db_rows:
        key = (r.get("account_id"), str(r.get("symbol", "")).strip().upper())
        eq_extra_map[key] = r.get("extra_data") if isinstance(r.get("extra_data"), dict) else {}
        eq_meta_map[key] = {
            "broker": r.get("broker", ""),
            "exchange": r.get("exchange", "NSE"),
            "as_of_date": r.get("as_of_date", ""),
            "source": r.get("source", ""),
            "region": r.get("region", "India"),
            "advisory_source": r.get("advisory_source", "Self"),
            "advisory_notes": r.get("advisory_notes", ""),
        }

    mf_extra_map: dict[tuple[Any, str, str], dict[str, Any]] = {}
    mf_meta_map: dict[tuple[Any, str, str], dict[str, Any]] = {}
    for r in mf_db_rows:
        key = (
            r.get("account_id"),
            str(r.get("folio_number", "")).strip(),
            str(r.get("scheme_name", "")).strip(),
        )
        mf_extra_map[key] = r.get("extra_data") if isinstance(r.get("extra_data"), dict) else {}
        mf_meta_map[key] = {
            "broker": r.get("broker", ""),
            "as_of_date": r.get("as_of_date", ""),
            "source": r.get("source", ""),
            "region": r.get("region", "India"),
            "advisory_source": r.get("advisory_source", "Self"),
            "advisory_notes": r.get("advisory_notes", ""),
        }

    eq_out: list[dict[str, Any]] = []
    for item in raw_snap.get("equity_holdings", []):
        if account_id is not None and item.get("account_id") != account_id:
            continue
        key = (item.get("account_id"), str(item.get("symbol", "")).strip().upper())
        enriched = dict(item)
        enriched["extra_data"] = dict(eq_extra_map.get(key, {}))
        enriched.update(eq_meta_map.get(key, {}))
        eq_out.append(enriched)

    mf_out: list[dict[str, Any]] = []
    for item in raw_snap.get("mf_holdings", []):
        if account_id is not None and item.get("account_id") != account_id:
            continue
        key = (
            item.get("account_id"),
            str(item.get("folio_number", "")).strip(),
            str(item.get("scheme_name", "")).strip(),
        )
        enriched = dict(item)
        enriched["extra_data"] = dict(mf_extra_map.get(key, {}))
        enriched.update(mf_meta_map.get(key, {}))
        mf_out.append(enriched)

    if account_id is None:
        return {
            **raw_snap,
            "equity_holdings": eq_out,
            "mf_holdings": mf_out,
            "holdings": sorted(eq_out + mf_out, key=lambda x: x["current_value"], reverse=True),
        }

    # Recompute totals for single-account filter
    eq_inv = sum(x["invested_value"] for x in eq_out)
    eq_val = sum(x["current_value"] for x in eq_out)
    eq_day = sum(x["day_change"] for x in eq_out)
    mf_inv = sum(x["invested_value"] for x in mf_out)
    mf_val = sum(x["current_value"] for x in mf_out)
    tot_inv = eq_inv + mf_inv
    tot_val = eq_val + mf_val
    tot_pnl = tot_val - tot_inv
    tot_pnl_pct = (tot_pnl / tot_inv * 100.0) if tot_inv > 0 else 0.0
    prev_tot = tot_val - eq_day
    tot_day_pct = (eq_day / prev_tot * 100.0) if prev_tot > 0 else 0.0

    combined = eq_out + mf_out
    for item in combined:
        item["weight_pct"] = round(item["current_value"] / tot_val * 100.0, 2) if tot_val > 0 else 0.0
    combined.sort(key=lambda x: x["current_value"], reverse=True)

    return {
        "owner": raw_snap["owner"],
        "as_of_date": raw_snap["as_of_date"],
        "fetched_at": raw_snap.get("fetched_at", ""),
        "is_live": raw_snap.get("is_live", True),
        "totals": {
            "invested": round(tot_inv, 2),
            "current_value": round(tot_val, 2),
            "pnl": round(tot_pnl, 2),
            "pnl_pct": round(tot_pnl_pct, 2),
            "day_change": round(eq_day, 2),
            "day_change_pct": round(tot_day_pct, 2),
            "xirr": None,
            "equity_xirr": None,
            "equity_invested": round(eq_inv, 2),
            "equity_current_value": round(eq_val, 2),
            "mf_invested": round(mf_inv, 2),
            "mf_current_value": round(mf_val, 2),
            "holdings_count": len(eq_out),
            "mf_count": len(mf_out),
        },
        "equity_holdings": eq_out,
        "mf_holdings": mf_out,
        "holdings": combined,
        "excluded_symbols": raw_snap.get("excluded_symbols", []),
        "warnings": raw_snap.get("warnings", []),
    }


def get_enriched_snapshot(
    owner: str | None,
    account_id: int | None,
    db_path: Path,
) -> dict[str, Any]:
    """Return live snapshot enriched with `extra_data` and optionally filtered to `account_id`."""
    version = get_data_version(db_path)
    raw_snap = cached_snapshot(
        owner=owner,
        include_mf=True,
        db_path_str=str(db_path),
        version=version,
    )
    return _enrich_raw_snapshot(raw_snap, owner, account_id, db_path, version)


def get_enriched_snapshot_progressive(
    owner: str | None,
    account_id: int | None,
    db_path: Path,
) -> tuple[dict[str, Any], bool]:
    """Return `(snapshot, is_live_refreshing)`: paints instant cached/DB snapshot on cold start while refreshing live prices."""
    version = get_data_version(db_path)
    snap_key = ("snap", owner, True, str(db_path), version)
    now = time.monotonic()
    with _BG_LOCK:
        _prune_bg_caches_unlocked()
        cached = _BG_BENCH_RESULTS.get(snap_key)
        is_ready = cached is not None and (now - cached[0]) < _BG_TTL_SECONDS
        last_err = _BG_TASK_ERRORS.get(snap_key)
        err_ts = _BG_TASK_ERR_TS.get(snap_key, 0.0)
        # If a live snapshot recently failed, back off instead of triggering an infinite 0.9s rerun loop!
        if last_err and (now - err_ts) < _BG_ERR_BACKOFF_SECONDS:
            is_backed_off = True
        else:
            is_backed_off = False
            if last_err and snap_key in _BG_TASK_ERRORS:
                _BG_TASK_ERRORS.pop(snap_key, None)
                _BG_TASK_ERR_TS.pop(snap_key, None)
    if is_ready:
        return get_enriched_snapshot(owner, account_id, db_path), False
    if is_backed_off:
        fast_raw = get_portfolio_snapshot(
            owner=owner,
            include_mf=True,
            db_path=db_path,
            include_xirr=False,
            live_prices=False,
        )
        return _enrich_raw_snapshot(fast_raw, owner, account_id, db_path, version), False

    _run_or_join_single_flight(
        snap_key,
        lambda: get_portfolio_snapshot(
            owner=owner,
            include_mf=True,
            db_path=db_path,
            include_xirr=False,
            live_prices=True,
        ),
        wait=False,
        executor_override=_SNAP_EXECUTOR,
    )
    fast_raw = get_portfolio_snapshot(
        owner=owner,
        include_mf=True,
        db_path=db_path,
        include_xirr=False,
        live_prices=False,
    )
    return _enrich_raw_snapshot(fast_raw, owner, account_id, db_path, version), True


def start_cap_split_refresh(
    owner: str | None,
    holdings: list[dict[str, Any]],
    api_key: str,
    model: str,
    db_path: Path,
) -> None:
    """Launch live AMC disclosure + SEBI market-cap split fetch in background (Gemini fallback for unresolved items)."""
    from core.gemini_chat import fetch_cap_allocations_via_gemini
    from core.market_data import fetch_real_cap_allocations

    job_key = (owner, str(db_path))
    with _BG_LOCK:
        existing = _CAP_JOBS.get(job_key)
        if existing and existing.get("state") == "running":
            return
        _CAP_JOBS[job_key] = {"state": "running", "res": None, "error": None}

    holdings_copy = [dict(h) for h in holdings]

    def _run() -> None:
        try:
            real_res = fetch_real_cap_allocations(holdings=holdings_copy, db_path=db_path)
            saved_total = int(real_res.get("saved") or 0)
            model_note = str(real_res.get("model") or "AMFI/Groww+Yahoo")
            unresolved = list(real_res.get("unresolved") or [])
            if unresolved and api_key and api_key.strip():
                try:
                    gem_res = fetch_cap_allocations_via_gemini(
                        holdings=unresolved,
                        api_key=api_key,
                        model=model,
                        db_path=db_path,
                    )
                    saved_total += int(gem_res.get("saved") or 0)
                    model_note = f"{model_note} + {gem_res.get('model', model)}"
                except Exception as gem_exc:
                    if saved_total == 0:
                        raise gem_exc
            elif saved_total == 0 and unresolved and not (api_key and api_key.strip()):
                raise ValueError("Could not resolve public disclosures and GEMINI_API_KEY is missing for fallback.")
            with _BG_LOCK:
                _CAP_JOBS[job_key] = {
                    "state": "done",
                    "res": {"saved": saved_total, "model": model_note},
                    "error": None,
                }
        except Exception as exc:
            with _BG_LOCK:
                _CAP_JOBS[job_key] = {"state": "error", "res": None, "error": str(exc) or type(exc).__name__}

    _CAP_EXECUTOR.submit(_run)


def get_cap_split_status(owner: str | None, db_path: Path, clear_terminal: bool = False) -> dict[str, Any]:
    """Inspect current background Market-Cap Split refresh state for `(owner, db_path)`."""
    job_key = (owner, str(db_path))
    with _BG_LOCK:
        entry = dict(_CAP_JOBS.get(job_key) or {"state": "idle", "res": None, "error": None})
        if clear_terminal and entry.get("state") in ("done", "error"):
            _CAP_JOBS.pop(job_key, None)
    return entry


@st.cache_data(ttl=900, show_spinner=False)
def get_cached_tab_metadata(
    owner: str | None,
    account_id: int | None,
    db_path_str: str,
    version: int,
) -> dict[str, Any]:
    """Cached SQLite metadata shared across Overview, Holdings, and Benchmarks tabs."""
    _ = version
    path = Path(db_path_str)
    eq_all = query_holdings(owner=owner, db_path=path)
    mf_all = query_mf_holdings(owner=owner, db_path=path)
    eq_txs = [
        tx
        for tx in query_transactions(owner=owner, db_path=path)
        if str(tx.get("asset_type", "EQUITY")).strip().upper() != "MF"
    ]
    all_symbols = sorted(
        {str(h["symbol"]).strip().upper() for h in eq_all if h.get("symbol")}
        | {str(tx["symbol"]).strip().upper() for tx in eq_txs if tx.get("symbol")}
    )
    advisors_present = sorted(
        {str(h.get("advisory_source") or "Self").strip() for h in eq_all} or {"Self"}
    )
    return {
        "other_rows": query_other_assets(owner=owner, db_path=path),
        "cap_map": query_cap_allocations(db_path=path),
        "baselines": query_holding_baselines(owner=owner, account_id=account_id, db_path=path),
        "eq_holdings": eq_all,
        "mf_holdings": mf_all,
        "all_symbols": all_symbols,
        "advisors_present": advisors_present,
    }


@st.cache_data(ttl=60, show_spinner=False)
def _cached_db_status(db_path_str: str, version: int) -> dict[str, Any]:
    _ = version
    db_path = Path(db_path_str)
    size_bytes = db_path.stat().st_size if db_path.exists() else 0
    accounts_count = eq_count = mf_count = tx_count = aliases_count = 0
    if db_path.exists():
        with get_connection(db_path) as conn:
            row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM accounts) AS acc_c,
                    (SELECT COUNT(*) FROM holdings) AS eq_c,
                    (SELECT COUNT(*) FROM mf_holdings) AS mf_c,
                    (SELECT COUNT(*) FROM transactions) AS tx_c,
                    (SELECT COUNT(*) FROM symbol_aliases) AS al_c
                """
            ).fetchone()
            if row:
                accounts_count, eq_count, mf_count, tx_count, aliases_count = (
                    int(row["acc_c"]),
                    int(row["eq_c"]),
                    int(row["mf_c"]),
                    int(row["tx_c"]),
                    int(row["al_c"]),
                )
    logs = get_import_logs(limit=1, db_path=db_path)
    last_log = logs[0] if logs else None
    return {
        "path": str(db_path),
        "size_bytes": size_bytes,
        "accounts_count": accounts_count,
        "eq_count": eq_count,
        "mf_count": mf_count,
        "tx_count": tx_count,
        "aliases_count": aliases_count,
        "last_log": last_log,
        "is_empty": (eq_count == 0 and mf_count == 0 and tx_count == 0),
    }


def load_db_status(db_path: Path) -> dict[str, Any]:
    """Collect lightweight DB stats cached for 60s (busted immediately on DB writes via `get_data_version`)."""
    return _cached_db_status(str(db_path), get_data_version(db_path))


@st.cache_data(ttl=120, show_spinner=False)
def cached_data_health(db_path_str: str, version: int) -> dict[str, Any]:
    """Cache Data Health diagnostics (incl. PRAGMA integrity_check & Drive stat) for 120s per DB version."""
    from core.health import run_data_health_checks

    _ = version
    return run_data_health_checks(db_path=Path(db_path_str))
