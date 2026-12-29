"""On-demand market data fetcher (yfinance + mftool) with lightweight in-memory TTL caching.

Public market histories and live prices are NEVER persisted to SQLite.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from config import BENCHMARKS, DB_PATH, SYMBOL_OVERRIDES
from core.db import get_symbol_aliases, save_symbol_alias

logger = logging.getLogger(__name__)

DEFAULT_CACHE_TTL_SECONDS = 900  # 15 minutes
DEFAULT_CACHE_MAX_SIZE = 2048


class _TTLCache:
    """Thread-safe bounded in-memory TTL cache with LRU-like eviction."""

    def __init__(self, ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS, max_size: int = DEFAULT_CACHE_MAX_SIZE) -> None:
        self._ttl = ttl_seconds
        self._max_size = max_size
        self._store: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.RLock()

    def get(self, key: Any) -> tuple[bool, Any]:
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            if time.monotonic() > expires_at:
                del self._store[key]
                return False, None
            # Touch key order for approximate LRU eviction
            del self._store[key]
            self._store[key] = entry
            return True, value

    def set(self, key: Any, value: Any, ttl_seconds: int | None = None) -> None:
        ttl = self._ttl if ttl_seconds is None else ttl_seconds
        now = time.monotonic()
        with self._lock:
            if key in self._store:
                del self._store[key]
            elif len(self._store) >= self._max_size:
                # Prune expired entries first, then drop oldest inserted/accessed
                expired = [k for k, (exp, _) in self._store.items() if now > exp]
                for k in expired:
                    del self._store[k]
                while len(self._store) >= self._max_size:
                    oldest_key = next(iter(self._store))
                    del self._store[oldest_key]
            self._store[key] = (now + ttl, value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_CACHE = _TTLCache(ttl_seconds=DEFAULT_CACHE_TTL_SECONDS)
_MFTOOL_LOCK = threading.RLock()
_MFTOOL_INSTANCE: Any = None
_HTTP_LOCK = threading.Lock()
_SHARED_HTTP_SESSION: Any = None
_YF_LOCK = threading.RLock()  # Guards yf.download() global state only
_YF_STRIPE_LOCKS = tuple(threading.RLock() for _ in range(64))
_FX_CACHE_KEY = ("fx", "USDINR=X")
_DISK_PRICE_LOCK = threading.Lock()
_DISK_PRICE_CACHE_MEM: dict[str, Any] | None = None
_MF_HIST_REFRESH_LOCK = threading.Lock()
_MF_HIST_REFRESHING: set[str] = set()
_MF_HIST_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mf-hist-swr")
try:
    _IST: Any = ZoneInfo("Asia/Kolkata")
except Exception:
    _IST = timezone(timedelta(hours=5, minutes=30))


def _latest_price_key(symbol: str, db_path: Path | str | None = None) -> tuple[str, str, str]:
    return ("latest_price", str(symbol).strip().upper(), str(db_path or ""))


def _mf_nav_key(amfi_code: str = "", scheme_name: str = "") -> tuple[str, str]:
    code = str(amfi_code or "").strip()
    if code:
        return ("mf_nav", code)
    return ("mf_nav_name", str(scheme_name or "").strip().lower())


def _get_yf_key_lock(key: str) -> threading.RLock:
    """Return a striped lock (fixed 64-slot pool) to avoid unbounded memory growth."""
    norm = str(key).strip().upper()
    return _YF_STRIPE_LOCKS[hash(norm) % len(_YF_STRIPE_LOCKS)]

try:
    import tempfile as _tempfile
    _DISK_PRICE_CACHE_FILE = Path(_tempfile.gettempdir()) / "portfolio_dashboard_price_cache.json"
    _MF_HIST_DISK_DIR = Path(_tempfile.gettempdir()) / "portfolio_mf_hist_cache"
    if hasattr(yf, "set_tz_cache_location"):
        _yf_cache_dir = Path(_tempfile.gettempdir()) / "portfolio_yf_tz_cache"
        _yf_cache_dir.mkdir(parents=True, exist_ok=True)
        yf.set_tz_cache_location(str(_yf_cache_dir))
except Exception:
    _DISK_PRICE_CACHE_FILE = Path("/tmp/portfolio_dashboard_price_cache.json")
    _MF_HIST_DISK_DIR = Path("/tmp/portfolio_mf_hist_cache")


def _prev_business_day(d: date) -> date:
    """Return the most recent weekday (Mon–Fri) strictly before `d`."""
    cur = d - timedelta(days=1)
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur


def _next_weekday(d: date) -> date:
    """Return the next weekday (Mon–Fri) strictly after `d`."""
    cur = d + timedelta(days=1)
    while cur.weekday() >= 5:
        cur += timedelta(days=1)
    return cur


def _is_amfi_nav_fresh(latest_nav_date: date | None, now_ist: datetime | None = None) -> bool:
    """True when `latest_nav_date` reflects the latest expected AMFI daily publish."""
    if latest_nav_date is None:
        return False
    now = (now_ist.astimezone(_IST) if (now_ist and now_ist.tzinfo) else (now_ist.replace(tzinfo=_IST) if now_ist else datetime.now(_IST)))
    today = now.date()
    if today.weekday() >= 5:
        # Weekend: Friday's NAV (or latest within 4 days for Fri holiday) is fresh
        expected = _prev_business_day(today)
        return (expected - latest_nav_date).days <= 3 and latest_nav_date <= today
    # Weekday after 23:00 IST expects today's NAV
    if now.hour >= 23:
        return latest_nav_date >= today
    # Weekday before 23:00 IST: previous business day (up to 4d gap for market holidays) is fresh
    expected = _prev_business_day(today)
    return latest_nav_date >= expected or (today - latest_nav_date).days <= 4


def seconds_until_next_amfi_publish(
    latest_nav_date: date | None = None,
    now_ist: datetime | None = None,
) -> int:
    """Compute smart TTL (seconds) until next AMFI weekday ~23:00–23:30 IST NAV publish.

    - Fresh data on Fri night / weekend: sleeps until Monday 23:00 IST (up to 72h).
    - Fresh data on weekday before 23:00 IST: sleeps until 23:00 IST tonight.
    - Weekday 23:00–23:59 IST while today's NAV hasn't landed yet: retries in 15 min (900s).
    - Genuinely stale (>4d gap on weekday): retries in 1h (3600s).
    """
    now = (now_ist.astimezone(_IST) if (now_ist and now_ist.tzinfo) else (now_ist.replace(tzinfo=_IST) if now_ist else datetime.now(_IST)))
    today = now.date()

    # Weekend: sleep until Monday 23:00 IST
    if today.weekday() >= 5:
        target = datetime.combine(_next_weekday(today), datetime.min.time(), tzinfo=_IST).replace(hour=23, minute=0)
        return max(300, min(72 * 3600, int((target - now).total_seconds())))

    # Weekday during 23:00–23:59 IST publish window
    if now.hour >= 23:
        if latest_nav_date is not None and latest_nav_date >= today:
            target = datetime.combine(_next_weekday(today), datetime.min.time(), tzinfo=_IST).replace(hour=23, minute=0)
            return max(300, min(72 * 3600, int((target - now).total_seconds())))
        # Today's NAV hasn't landed yet — poll every 15 min until it does
        return 900

    # Weekday before 23:00 IST
    if latest_nav_date is not None and (today - latest_nav_date).days > 4:
        return 3600
    target = datetime.combine(today, datetime.min.time(), tzinfo=_IST).replace(hour=23, minute=0)
    return max(300, min(72 * 3600, int((target - now).total_seconds())))


def _parse_amfi_date_str(dt_str: str) -> date | None:
    txt = str(dt_str or "").strip()
    if not txt:
        return None
    for fmt in ("%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(txt, fmt).date()
        except ValueError:
            continue
    return None


def _mf_hist_disk_path(code: str) -> Path | None:
    c = str(code or "").strip()
    if not c.isdigit():
        return None
    return _MF_HIST_DISK_DIR / f"{c}.json.gz"


def _save_mf_hist_to_disk(code: str, series: pd.Series, meta: dict[str, Any] | None = None) -> None:
    """Atomically write compressed JSON.gz AMFI NAV history to tempdir (never SQLite/pickle)."""
    path = _mf_hist_disk_path(code)
    if path is None or series.empty:
        return
    try:
        _MF_HIST_DISK_DIR.mkdir(parents=True, exist_ok=True)
        epoch = date(1970, 1, 1)
        dates_int = [int((ts.date() - epoch).days) for ts in series.index]
        navs_flt = [round(float(v), 6) for v in series.to_numpy(dtype=float)]
        payload = {"v": 1, "code": str(code), "meta": meta or {}, "d": dates_int, "n": navs_flt}
        tmp_path = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        with gzip.open(tmp_path, "wt", encoding="utf-8", compresslevel=5) as fh:
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(tmp_path, path)
    except Exception as exc:
        logger.debug("MF history disk write failed for %s: %s", code, exc)


def _load_mf_hist_from_disk(code: str) -> tuple[pd.Series, dict[str, Any]] | None:
    """Load compressed JSON.gz AMFI NAV history from tempdir; remove corrupt files cleanly."""
    path = _mf_hist_disk_path(code)
    if path is None or not path.exists():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            payload = json.load(fh)
        if not isinstance(payload, dict) or payload.get("v") != 1:
            raise ValueError("Invalid cache version")
        dates_int = payload.get("d") or []
        navs_flt = payload.get("n") or []
        if not dates_int or len(dates_int) != len(navs_flt):
            raise ValueError("Mismatched arrays")
        idx = pd.to_datetime(dates_int, unit="D", origin="unix").astype("datetime64[ns]")
        vals = pd.to_numeric(navs_flt, errors="coerce")
        s = pd.Series(vals.astype(float), index=idx, dtype=float)
        s = s[s.notna() & (s > 0)]
        s = s[~s.index.duplicated(keep="last")].sort_index()
        if s.empty:
            return None
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        return s, meta
    except Exception as exc:
        logger.debug("Removing corrupt MF history disk cache for %s: %s", code, exc)
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass
        return None


def _build_mf_nav_dict(code: str, name: str, nav_val: float, dt_obj: date, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    m = meta or {}
    scheme_name = str(m.get("scheme_name") or name or code)
    low = scheme_name.lower()
    return {
        "scheme_code": str(m.get("scheme_code") or code),
        "scheme_name": scheme_name,
        "nav": float(nav_val),
        "last_updated": dt_obj.strftime("%d-%m-%Y"),
        "plan": "Direct" if "direct" in low else "",
        "option": "Growth" if "growth" in low else "",
    }


def load_disk_price_cache() -> dict[str, Any]:
    """Load last-known equity prices, MF NAVs, and USD/INR rate from local temp disk cache."""
    global _DISK_PRICE_CACHE_MEM
    with _DISK_PRICE_LOCK:
        if _DISK_PRICE_CACHE_MEM is not None:
            return _DISK_PRICE_CACHE_MEM
        try:
            if _DISK_PRICE_CACHE_FILE.exists():
                data = json.loads(_DISK_PRICE_CACHE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    _DISK_PRICE_CACHE_MEM = data
                    return data
        except Exception:
            pass
        return {"eq": {}, "mf": {}, "fx": None, "saved_at": ""}


def save_disk_price_cache(
    latest_prices: dict[str, dict[str, Any]],
    mf_nav_cache: dict[tuple[str, str], dict[str, Any] | None],
    fx_rate: float | None = None,
) -> None:
    """Persist fetched live prices/NAVs to temp disk so cold restarts paint immediately."""
    with _DISK_PRICE_LOCK:
        global _DISK_PRICE_CACHE_MEM
        existing = load_disk_price_cache_unlocked() if _DISK_PRICE_CACHE_MEM is None else dict(_DISK_PRICE_CACHE_MEM)
        eq_map = dict(existing.get("eq") or {})
        for sym, info in (latest_prices or {}).items():
            if isinstance(info, dict) and info.get("price") is not None:
                eq_map[str(sym).strip().upper()] = {
                    "price": float(info["price"]),
                    "prev_close": float(info["prev_close"]) if info.get("prev_close") is not None else None,
                    "change_pct": float(info.get("change_pct") or 0.0),
                    "currency": str(info.get("currency") or "INR"),
                    "yahoo_symbol": str(info.get("yahoo_symbol") or sym),
                }
        mf_map = dict(existing.get("mf") or {})
        for (code, name), nav_info in (mf_nav_cache or {}).items():
            if isinstance(nav_info, dict) and nav_info.get("nav") is not None:
                mf_map[f"{code}|{name}"] = {
                    "nav": float(nav_info["nav"]),
                    "scheme_code": nav_info.get("scheme_code") or code,
                    "last_updated": str(nav_info.get("last_updated") or ""),
                }
        payload = {
            "eq": eq_map,
            "mf": mf_map,
            "fx": float(fx_rate) if (fx_rate is not None and fx_rate > 0) else existing.get("fx"),
            "saved_at": datetime.now().strftime("%H:%M"),
        }
        _DISK_PRICE_CACHE_MEM = payload
        try:
            fd, tmp_name = _tempfile.mkstemp(dir=str(_DISK_PRICE_CACHE_FILE.parent), suffix=".tmp")
            tmp_path = Path(tmp_name)
            try:
                os.chmod(tmp_path, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
                os.replace(tmp_path, _DISK_PRICE_CACHE_FILE)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
        except Exception:
            pass


def load_disk_price_cache_unlocked() -> dict[str, Any]:
    try:
        if _DISK_PRICE_CACHE_FILE.exists():
            data = json.loads(_DISK_PRICE_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {"eq": {}, "mf": {}, "fx": None, "saved_at": ""}


def get_cached_prices_only(
    symbols: list[str],
    mf_keys: list[tuple[str, str]],
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any] | None], float | None, str]:
    """Return in-memory or disk-cached prices/NAVs with zero network I/O."""
    disk = load_disk_price_cache()
    disk_eq = disk.get("eq") or {}
    disk_mf = disk.get("mf") or {}
    saved_at = str(disk.get("saved_at") or "")

    eq_out: dict[str, dict[str, Any]] = {}
    for sym in symbols:
        s = str(sym).strip().upper()
        hit, val = _CACHE.get(_latest_price_key(s))
        if not hit:
            # Also scan any db_path-scoped key for this symbol
            with _CACHE._lock:
                for ck, (exp, cv) in list(_CACHE._store.items()):
                    if isinstance(ck, tuple) and len(ck) == 3 and ck[0] == "latest_price" and ck[1] == s and time.monotonic() <= exp:
                        hit, val = True, cv
                        break
        if hit and isinstance(val, dict) and val.get("price") is not None:
            eq_out[s] = val
        elif s in disk_eq:
            eq_out[s] = disk_eq[s]

    mf_out: dict[tuple[str, str], dict[str, Any] | None] = {}
    for code, name in mf_keys:
        hit, val = _CACHE.get(_mf_nav_key(code, name))
        if hit and isinstance(val, dict) and val.get("nav") is not None:
            mf_out[(code, name)] = val
        else:
            dkey = f"{code}|{name}"
            if dkey in disk_mf:
                mf_out[(code, name)] = disk_mf[dkey]
            else:
                mf_out[(code, name)] = None

    fx_hit, fx_val = _CACHE.get(_FX_CACHE_KEY)
    fx_rate = float(fx_val) if (fx_hit and fx_val) else disk.get("fx")
    return eq_out, mf_out, (float(fx_rate) if fx_rate else None), saved_at


def _get_http_session() -> Any:
    """Return a single shared requests.Session with keep-alive pooling and 1 retry on transient 502/503/504."""
    global _SHARED_HTTP_SESSION
    if _SHARED_HTTP_SESSION is not None:
        return _SHARED_HTTP_SESSION
    with _HTTP_LOCK:
        if _SHARED_HTTP_SESSION is None:
            import requests
            from requests.adapters import HTTPAdapter
            from urllib3.util.retry import Retry

            sess = requests.Session()
            retry = Retry(
                total=1,
                backoff_factor=0.35,
                status_forcelist=(502, 503, 504),
                allowed_methods=("GET",),
                raise_on_status=False,
            )
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=retry)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _SHARED_HTTP_SESSION = sess
    return _SHARED_HTTP_SESSION


def clear_market_cache(clear_disk: bool = False) -> None:
    """Clear all in-memory market data caches (and optionally compressed AMFI tempdir files)."""
    _CACHE.clear()
    if clear_disk:
        try:
            if _MF_HIST_DISK_DIR.exists():
                for f in _MF_HIST_DISK_DIR.glob("*.json.gz"):
                    f.unlink(missing_ok=True)
        except Exception as exc:
            logger.debug("Failed clearing MF disk cache: %s", exc)


def _get_mftool() -> Any:
    """Return a cached mftool.Mftool instance, or None if initialization fails."""
    global _MFTOOL_INSTANCE
    with _MFTOOL_LOCK:
        if _MFTOOL_INSTANCE is None:
            try:
                from mftool import Mftool

                _MFTOOL_INSTANCE = Mftool()
            except Exception as exc:
                logger.warning("Failed to initialize Mftool: %s", exc)
                return None
        return _MFTOOL_INSTANCE


def _db_exists(db_path: Path | str | None) -> bool:
    path = Path(db_path) if db_path else DB_PATH
    return path.exists()


def _normalize_dt_index(obj: pd.Series | pd.DataFrame) -> pd.Series | pd.DataFrame:
    """Ensure index is a sorted, tz-naive DatetimeIndex normalized to midnight (ns resolution)."""
    if obj.empty:
        return obj
    idx = pd.to_datetime(obj.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    idx = idx.normalize().astype("datetime64[ns]")
    out = obj.copy()
    out.index = idx
    out = out[~out.index.duplicated(keep="last")]
    return out.sort_index()


def _infer_currency(yahoo_symbol: str) -> str:
    upper = yahoo_symbol.upper()
    if upper.endswith((".NS", ".BO")) or upper.startswith(("^NSE", "^BSESN", "^CRSLDX", "^NSMIDCP")):
        return "INR"
    return "USD"


def fetch_usdinr_rate() -> float | None:
    """Fetch latest USD/INR exchange rate via Yahoo Finance (`USDINR=X`), cached in memory."""
    hit, cached = _CACHE.get(_FX_CACHE_KEY)
    if hit:
        return cached
    try:
        with _get_yf_key_lock("USDINR=X"):
            hist = yf.Ticker("USDINR=X").history(period="5d", auto_adjust=True)
        if hist is not None and not hist.empty and "Close" in hist.columns:
            valid = pd.to_numeric(hist["Close"], errors="coerce").dropna()
            if not valid.empty:
                rate = round(float(valid.iloc[-1]), 4)
                _CACHE.set(_FX_CACHE_KEY, rate)
                return rate
    except Exception as exc:
        logger.debug("Failed to fetch USDINR=X: %s", exc)
    _CACHE.set(_FX_CACHE_KEY, None, ttl_seconds=120)
    return None


def _extract_field_series_from_download(
    data: pd.DataFrame | None,
    yahoo_symbol: str,
    field_name: str = "Close",
    requested_count: int = 1,
) -> pd.Series:
    """Extract a clean named field Series (e.g. 'Close' or 'Stock Splits') for one ticker from yf.download output."""
    if data is None or data.empty:
        return pd.Series(dtype=float)

    series: pd.Series | None = None
    cols = data.columns

    if isinstance(cols, pd.MultiIndex):
        level0 = list(cols.get_level_values(0))
        level1 = list(cols.get_level_values(1))
        if field_name in level0:
            sub = data[field_name]
            if isinstance(sub, pd.Series):
                series = sub
            elif yahoo_symbol in sub.columns:
                series = sub[yahoo_symbol]
            elif requested_count == 1 and sub.shape[1] == 1:
                series = sub.iloc[:, 0]
        elif yahoo_symbol in level0:
            sub = data[yahoo_symbol]
            if isinstance(sub, pd.DataFrame) and field_name in sub.columns:
                series = sub[field_name]
        elif field_name in level1 and yahoo_symbol in level0:
            series = data[(yahoo_symbol, field_name)]
    else:
        if field_name in cols:
            col_data = data[field_name]
            series = col_data if isinstance(col_data, pd.Series) else col_data.iloc[:, 0]
        elif yahoo_symbol in cols:
            col_data = data[yahoo_symbol]
            series = col_data if isinstance(col_data, pd.Series) else col_data.iloc[:, 0]

    if series is None or series.empty:
        return pd.Series(dtype=float)

    clean = pd.to_numeric(series, errors="coerce").dropna()
    if clean.empty:
        return pd.Series(dtype=float)
    return _normalize_dt_index(clean)


def _extract_close_series_from_download(
    data: pd.DataFrame | None,
    yahoo_symbol: str,
    requested_count: int = 1,
) -> pd.Series:
    """Extract a clean Close price Series for one ticker from yf.download output."""
    return _extract_field_series_from_download(data, yahoo_symbol, field_name="Close", requested_count=requested_count)


_ABBREV_MAP = {
    "FIN": "FINANCE",
    "TECH": "TECHNOLOGIES",
    "TECHNOLOGI": "TECHNOLOGIES",
    "INDL": "INDUSTRIAL",
    "CORPN": "CORPORATION",
    "MGT": "MANAGEMENT",
    "INTL": "INTERNATIONAL",
    "HLDG": "HOLDINGS",
    "INV": "INVESTMENT",
    "CHEM": "CHEMICALS",
    "AUTO": "AUTOMOTIVE",
    "IND": "INDUSTRIES",
    "HEALTH": "HEALTHCARE",
    "GEM": "GEMOLOGICAL",
    "PHARMA": "PHARMACEUTICALS",
    "SPECIAL": "SPECIALITY",
}


def _expand_company_query(raw: str) -> str:
    """Normalize a truncated broker scrip/company name for NSE & Yahoo search."""
    cleaned = re.sub(r"[()]", " ", raw.upper())
    cleaned = cleaned.replace("&", " AND ")
    tokens = []
    for tok in re.split(r"[\s,]+", cleaned):
        t = tok.strip(".")
        if not t:
            continue
        tokens.append(_ABBREV_MAP.get(t, t))
    return " ".join(tokens)


def _fetch_nse_equity_directory() -> list[dict[str, str]]:
    """Fetch and cache the official NSE EQUITY_L.csv symbol-to-company directory."""
    cache_key = ("nse_equity_l",)
    hit, cached = _CACHE.get(cache_key)
    if hit:
        return cached

    rows: list[dict[str, str]] = []
    try:
        import io
        import requests

        resp = requests.get(
            "https://archives.nseindia.com/content/equities/EQUITY_L.csv",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
        )
        if resp.status_code == 200 and resp.text:
            df = pd.read_csv(io.StringIO(resp.text))
            df.columns = [str(c).strip().upper() for c in df.columns]
            sym_col = "SYMBOL" if "SYMBOL" in df.columns else df.columns[0]
            name_col = "NAME OF COMPANY" if "NAME OF COMPANY" in df.columns else df.columns[1]
            isin_col = "ISIN NUMBER" if "ISIN NUMBER" in df.columns else None
            for _, r in df.iterrows():
                sym = str(r.get(sym_col, "")).strip().upper()
                name = str(r.get(name_col, "")).strip().upper()
                isin = str(r.get(isin_col, "")).strip().upper() if isin_col else ""
                if sym and name:
                    rows.append({"symbol": sym, "name": name, "isin": isin})
    except Exception as exc:
        logger.debug("NSE EQUITY_L fetch failed: %s", exc)

    _CACHE.set(cache_key, rows, ttl_seconds=3600 if rows else 120)
    return rows


def _verify_yahoo_candidate(candidate: str) -> bool:
    """Check whether Yahoo Finance has recent EOD pricing for candidate."""
    try:
        with _get_yf_key_lock(f"probe:{candidate}"):
            hist = yf.Ticker(candidate).history(period="5d", auto_adjust=True)
        if hist is not None and not hist.empty and "Close" in hist.columns:
            valid = pd.to_numeric(hist["Close"], errors="coerce").dropna()
            return not valid.empty
    except Exception as exc:
        logger.debug("Probe failed for %s: %s", candidate, exc)
    return False


def _match_nse_directory(raw: str, clean_isin: str, directory: list[dict[str, str]]) -> str | None:
    """Match ISIN or company name against the cached NSE directory."""
    if not directory:
        return None

    if clean_isin:
        for row in directory:
            if row["isin"] == clean_isin:
                return f"{row['symbol']}.NS"

    query = _expand_company_query(raw)
    query_tokens = [t for t in query.split() if t not in {"LIMITED", "LTD", "INDIA"}]
    best_score = 0.0
    best_symbol: str | None = None

    for row in directory:
        sym = row["symbol"]
        if sym == raw:
            return f"{sym}.NS"
        name = _expand_company_query(row["name"])
        if name.startswith(query):
            return f"{sym}.NS"

        name_tokens = set(name.split())
        if query_tokens and all(
            any(nt.startswith(qt) for nt in name_tokens) for qt in query_tokens
        ):
            score = 0.9 + SequenceMatcher(None, query, name).ratio() * 0.1
        else:
            score = SequenceMatcher(None, query, name).ratio()

        if score > best_score:
            best_score = score
            best_symbol = sym

    if best_symbol and best_score >= 0.72:
        return f"{best_symbol}.NS"
    return None


def _search_yahoo_ticker(raw: str) -> str | None:
    """Fallback company-name lookup using yf.Search, preferring NSE (.NS) then BSE (.BO)."""
    queries = list(dict.fromkeys([raw, _expand_company_query(raw)]))
    for q in queries:
        if not q:
            continue
        try:
            with _get_yf_key_lock(f"search:{q}"):
                res = yf.Search(q, max_results=6)
            quotes = getattr(res, "quotes", None) or []
            ns_cands = [str(item.get("symbol", "")).strip() for item in quotes if str(item.get("symbol", "")).endswith(".NS")]
            bo_cands = [str(item.get("symbol", "")).strip() for item in quotes if str(item.get("symbol", "")).endswith(".BO")]
            for cand in ns_cands + bo_cands:
                if _verify_yahoo_candidate(cand):
                    return cand
        except Exception as exc:
            logger.debug("yf.Search failed for %s: %s", q, exc)
    return None


def resolve_yahoo_symbol(symbol: str, isin: str = "", db_path: Path | str | None = None) -> str:
    """Resolve a broker/raw equity symbol or company name into a Yahoo Finance ticker (.NS / .BO).

    Checks `symbol_aliases` in SQLite, `SYMBOL_OVERRIDES` in config.py, exact ticker
    probes (`.NS`/`.BO`), official NSE `EQUITY_L.csv`, and `yf.Search` fallback.
    """
    raw = str(symbol or "").strip().upper()
    clean_isin = str(isin or "").strip().upper()
    if not raw:
        return ""

    cache_key = ("resolve", raw, clean_isin, str(db_path or ""))
    hit, cached = _CACHE.get(cache_key)
    if hit:
        return cached

    def _remember(resolved_sym: str, persist: bool = True) -> str:
        _CACHE.set(cache_key, resolved_sym)
        if persist and _db_exists(db_path):
            try:
                save_symbol_alias(raw, resolved_sym, isin=clean_isin, db_path=db_path)
            except Exception:
                pass
        return resolved_sym

    # 1. Check DB symbol_aliases if DB exists
    if _db_exists(db_path):
        try:
            aliases = get_symbol_aliases(db_path=db_path)
            if raw in aliases and aliases[raw].get("yahoo_symbol"):
                resolved = str(aliases[raw]["yahoo_symbol"]).strip()
                _CACHE.set(cache_key, resolved)
                return resolved
            if clean_isin:
                for row in aliases.values():
                    if row.get("isin", "").strip().upper() == clean_isin and row.get("yahoo_symbol"):
                        resolved = str(row["yahoo_symbol"]).strip()
                        _CACHE.set(cache_key, resolved)
                        return resolved
        except Exception as exc:
            logger.debug("Could not read symbol_aliases: %s", exc)

    # 2. Check config SYMBOL_OVERRIDES
    if raw in SYMBOL_OVERRIDES:
        return _remember(SYMBOL_OVERRIDES[raw], persist=False)

    # 3. Already exchange-qualified (.NS/.BO) or index ticker (^NSEI)
    if raw.startswith("^") or re.search(r"\.(NS|BO|NSE|BSE)$", raw):
        _CACHE.set(cache_key, raw)
        return raw

    # 4. If it looks like a clean exchange ticker (no spaces/punctuation), probe .NS / .BO
    if re.fullmatch(r"[A-Z0-9&-]+", raw):
        for suffix in (".NS", ".BO"):
            candidate = f"{raw}{suffix}"
            if _verify_yahoo_candidate(candidate):
                return _remember(candidate)

    # 5. Match against official NSE EQUITY_L.csv directory (great for 5paisa company names)
    nse_dir = _fetch_nse_equity_directory()
    nse_match = _match_nse_directory(raw, clean_isin, nse_dir)
    if nse_match and _verify_yahoo_candidate(nse_match):
        return _remember(nse_match)

    # 6. Fallback to yf.Search (handles ETFs, BSE-only, or abbreviated names)
    searched = _search_yahoo_ticker(raw)
    if searched:
        return _remember(searched)

    # Fallback default without persisting unverified mapping
    fallback = f"{re.sub(r'[^A-Z0-9&-]+', '', raw)}.NS" if raw else ""
    _CACHE.set(cache_key, fallback, ttl_seconds=120)
    return fallback


def _price_dict_from_series(series: pd.Series, yahoo_symbol: str) -> dict[str, Any]:
    currency = _infer_currency(yahoo_symbol)
    if series.empty:
        return {
            "price": None,
            "prev_close": None,
            "change_pct": None,
            "yahoo_symbol": yahoo_symbol,
            "currency": currency,
        }
    price = float(series.iloc[-1])
    prev_close = float(series.iloc[-2]) if len(series) >= 2 else price
    change_pct = ((price - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0
    return {
        "price": round(price, 4),
        "prev_close": round(prev_close, 4),
        "change_pct": round(change_pct, 4),
        "yahoo_symbol": yahoo_symbol,
        "currency": currency,
    }


def fetch_latest_prices(
    symbols: list[str],
    db_path: Path | str | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch latest adjusted price and daily change for a list of equity symbols.

    Returns `{symbol: {"price", "prev_close", "change_pct", "yahoo_symbol", "currency"}}`.
    Missing or delisted tickers return `price: None` without raising.
    """
    results: dict[str, dict[str, Any]] = {}
    if not symbols:
        return results

    uncached: list[str] = []
    for sym in symbols:
        if not sym or not str(sym).strip():
            continue
        cache_key = ("latest_price", str(sym).strip().upper(), str(db_path or ""))
        hit, cached = _CACHE.get(cache_key)
        if hit:
            results[sym] = cached
        else:
            uncached.append(sym)

    if not uncached:
        return results

    sym_to_yahoo: dict[str, str] = {}
    # Bulk-load symbol_aliases once per batch instead of opening N SQLite connections (fixes N+1)
    prefetched_aliases: dict[str, dict[str, Any]] = {}
    if _db_exists(db_path):
        try:
            prefetched_aliases = get_symbol_aliases(db_path=db_path)
        except Exception:
            prefetched_aliases = {}
    still_unresolved: list[str] = []
    for sym in uncached:
        raw_u = str(sym).strip().upper()
        a_row = prefetched_aliases.get(raw_u)
        if a_row and a_row.get("yahoo_symbol"):
            resolved = str(a_row["yahoo_symbol"]).strip()
            sym_to_yahoo[sym] = resolved
            _CACHE.set(("resolve", raw_u, "", str(db_path or "")), resolved)
        else:
            still_unresolved.append(sym)
    if len(still_unresolved) > 1:
        import time as _time

        deadline = _time.monotonic() + 12.0
        pool = ThreadPoolExecutor(max_workers=min(6, len(still_unresolved)))
        timed_out = False
        try:
            futs = {sym: pool.submit(resolve_yahoo_symbol, sym, "", db_path) for sym in still_unresolved}
            for sym, fut in futs.items():
                try:
                    sym_to_yahoo[sym] = fut.result(timeout=max(0.1, deadline - _time.monotonic()))
                except TimeoutError:
                    timed_out = True
                    sym_to_yahoo[sym] = sym if ("." in sym or sym.startswith("^") or " " in sym) else f"{sym}.NS"
                except Exception:
                    sym_to_yahoo[sym] = sym if ("." in sym or sym.startswith("^") or " " in sym) else f"{sym}.NS"
        finally:
            pool.shutdown(wait=not timed_out, cancel_futures=timed_out)
    else:
        for sym in still_unresolved:
            sym_to_yahoo[sym] = resolve_yahoo_symbol(sym, db_path=db_path)

    unique_yahoo = sorted(set(sym_to_yahoo.values()))
    batch_df: pd.DataFrame | None = None
    if unique_yahoo:
        try:
            tickers_arg = unique_yahoo[0] if len(unique_yahoo) == 1 else unique_yahoo
            with _YF_LOCK:
                batch_df = yf.download(
                    tickers=tickers_arg,
                    period="5d",
                    auto_adjust=True,
                    progress=False,
                    threads=True,
                )
        except Exception as exc:
            logger.warning("Batch yf.download failed for latest prices: %s", exc)
            batch_df = None

    for sym in uncached:
        ysym = sym_to_yahoo[sym]
        series = _extract_close_series_from_download(batch_df, ysym, requested_count=len(unique_yahoo))

        # Per-ticker fallback if batch missed it
        if series.empty:
            try:
                with _get_yf_key_lock(ysym):
                    hist = yf.Ticker(ysym).history(period="5d", auto_adjust=True)
                if hist is not None and not hist.empty and "Close" in hist.columns:
                    clean = pd.to_numeric(hist["Close"], errors="coerce").dropna()
                    if not clean.empty:
                        series = _normalize_dt_index(clean)
            except Exception as exc:
                logger.debug("Fallback Ticker.history failed for %s (%s): %s", sym, ysym, exc)

        payload = _price_dict_from_series(series, ysym)
        cache_key = ("latest_price", str(sym).strip().upper(), str(db_path or ""))
        ttl = DEFAULT_CACHE_TTL_SECONDS
        _CACHE.set(cache_key, payload, ttl_seconds=ttl)
        results[sym] = payload

    return results


def _inclusive_yf_end(end_date: str | None) -> tuple[str | None, str | None]:
    """Convert inclusive YYYY-MM-DD end_date into yfinance exclusive end (+1 day)."""
    if not end_date:
        return None, None
    parsed = pd.Timestamp(end_date).date()
    return parsed.isoformat(), (parsed + timedelta(days=1)).isoformat()


def fetch_historical_prices(
    symbols: list[str],
    start_date: str,
    end_date: str | None = None,
    db_path: Path | str | None = None,
) -> pd.DataFrame:
    """Fetch split/dividend/bonus-adjusted daily close prices (`auto_adjust=True`).

    Returns a DataFrame indexed by tz-naive date with the requested symbols as columns.
    """
    clean_symbols = [s for s in dict.fromkeys(symbols) if s and str(s).strip()]
    if not clean_symbols:
        return pd.DataFrame()

    start_iso = pd.Timestamp(start_date).date().isoformat()
    end_iso, yf_end_iso = _inclusive_yf_end(end_date)
    end_iso_eff = end_iso or date.today().isoformat()
    db_str = str(db_path or "")

    cache_key = ("hist_prices", tuple(clean_symbols), start_iso, end_iso or "", db_str)
    hit, cached = _CACHE.get(cache_key)
    if hit:
        return cached.copy()

    series_map: dict[str, pd.Series] = {}
    symbols_to_fetch: list[str] = []
    for sym in clean_symbols:
        sp_hit, sp_val = _CACHE.get(("hist_sym_span", sym, db_str))
        if sp_hit and isinstance(sp_val, tuple) and len(sp_val) == 3:
            c_start, c_end, c_ser = sp_val
            if c_start <= start_iso and c_end >= end_iso_eff:
                if not c_ser.empty:
                    sub = c_ser.loc[pd.Timestamp(start_iso) :]
                    if end_iso:
                        sub = sub.loc[: pd.Timestamp(end_iso)]
                    if not sub.empty:
                        series_map[sym] = sub
                continue
        symbols_to_fetch.append(sym)

    if symbols_to_fetch:
        sym_to_yahoo: dict[str, str] = {}
        if len(symbols_to_fetch) > 1:
            rpool = ThreadPoolExecutor(max_workers=min(6, len(symbols_to_fetch)))
            r_timed_out = False
            try:
                rfuts = {sym: rpool.submit(resolve_yahoo_symbol, sym, "", db_path) for sym in symbols_to_fetch}
                for sym, fut in rfuts.items():
                    try:
                        sym_to_yahoo[sym] = fut.result(timeout=10)
                    except TimeoutError:
                        r_timed_out = True
                        sym_to_yahoo[sym] = sym if ("." in sym or sym.startswith("^") or " " in sym) else f"{sym}.NS"
                    except Exception:
                        sym_to_yahoo[sym] = sym if ("." in sym or sym.startswith("^") or " " in sym) else f"{sym}.NS"
            finally:
                rpool.shutdown(wait=not r_timed_out, cancel_futures=r_timed_out)
        else:
            for sym in symbols_to_fetch:
                sym_to_yahoo[sym] = resolve_yahoo_symbol(sym, db_path=db_path)
        unique_yahoo = sorted(set(sym_to_yahoo.values()))

        batch_df: pd.DataFrame | None = None
        try:
            tickers_arg = unique_yahoo[0] if len(unique_yahoo) == 1 else unique_yahoo
            with _YF_LOCK:
                batch_df = yf.download(
                    tickers=tickers_arg,
                    start=start_iso,
                    end=yf_end_iso,
                    auto_adjust=True,
                    actions=True,
                    progress=False,
                    threads=True,
                )
        except Exception as exc:
            logger.warning("Batch historical yf.download failed: %s", exc)

        batch_ok = batch_df is not None and not batch_df.empty
        fallback_count = 0
        for sym in symbols_to_fetch:
            ysym = sym_to_yahoo[sym]
            # Populate split cache from batch download so _build_split_multiplier_fn avoids 150+ individual Ticker.splits calls
            sp_raw = _extract_field_series_from_download(batch_df, ysym, field_name="Stock Splits", requested_count=len(unique_yahoo))
            s = _extract_close_series_from_download(batch_df, ysym, requested_count=len(unique_yahoo))
            # Only cache split data when this ticker actually appeared in the batch response
            if batch_ok and (not s.empty or not sp_raw.empty):
                sp_pos = sp_raw[sp_raw > 0] if not sp_raw.empty else pd.Series(dtype=float)
                _CACHE.set(("splits", ysym, start_iso), sp_pos.copy())
                prev_hit, prev_val = _CACHE.get(("splits_min_dt", ysym))
                if not prev_hit or not isinstance(prev_val, tuple) or start_iso <= prev_val[0]:
                    _CACHE.set(("splits_min_dt", ysym), (start_iso, sp_pos.copy()))
            # Only run per-ticker fallback if batch download itself failed or for <= 3 symbols
            if s.empty and (not batch_ok or (len(unique_yahoo) <= 5 and fallback_count < 3)):
                fallback_count += 1
                try:
                    with _get_yf_key_lock(ysym):
                        hist = yf.Ticker(ysym).history(start=start_iso, end=yf_end_iso, auto_adjust=True)
                    if hist is not None and not hist.empty and "Close" in hist.columns:
                        clean = pd.to_numeric(hist["Close"], errors="coerce").dropna()
                        if not clean.empty:
                            s = _normalize_dt_index(clean)
                except Exception as exc:
                    logger.debug("Historical fallback failed for %s (%s): %s", sym, ysym, exc)
            if not s.empty:
                if end_iso:
                    s = s.loc[: pd.Timestamp(end_iso)]
                series_map[sym] = s
                prev_hit, prev_span = _CACHE.get(("hist_sym_span", sym, db_str))
                if not prev_hit or not isinstance(prev_span, tuple) or start_iso <= prev_span[0]:
                    _CACHE.set(("hist_sym_span", sym, db_str), (start_iso, end_iso_eff, s.copy()))
            else:
                # Brief negative cache (60s) on empty result so dead/partial tickers recover promptly
                _CACHE.set(("hist_sym_span", sym, db_str), (start_iso, end_iso_eff, pd.Series(dtype=float)), ttl_seconds=60)

    if not series_map:
        return pd.DataFrame(columns=clean_symbols)

    df = pd.DataFrame(series_map)
    for sym in clean_symbols:
        if sym not in df.columns:
            df[sym] = float("nan")
    df = df[clean_symbols]
    df = _normalize_dt_index(df)
    _CACHE.set(cache_key, df.copy())
    return df


def fetch_benchmark_series(
    benchmark_key: str = "NIFTY_50",
    start_date: str | None = None,
    end_date: str | None = None,
) -> pd.Series:
    """Fetch adjusted close series for a configured benchmark (trying candidate tickers in order)."""
    start_iso = (
        pd.Timestamp(start_date).date().isoformat()
        if start_date
        else (date.today() - timedelta(days=365)).isoformat()
    )
    end_iso, yf_end_iso = _inclusive_yf_end(end_date)
    end_iso_eff = end_iso or date.today().isoformat()

    cache_key = ("benchmark", benchmark_key, start_iso, end_iso or "")
    hit, cached = _CACHE.get(cache_key)
    if hit:
        return cached.copy()

    sp_hit, sp_val = _CACHE.get(("benchmark_span", benchmark_key))
    if sp_hit and isinstance(sp_val, tuple) and len(sp_val) == 3:
        c_start, c_end, c_ser = sp_val
        if c_start <= start_iso and c_end >= end_iso_eff and not c_ser.empty:
            sub = c_ser.loc[pd.Timestamp(start_iso) :]
            if end_iso:
                sub = sub.loc[: pd.Timestamp(end_iso)]
            if not sub.empty:
                sub.name = benchmark_key
                _CACHE.set(cache_key, sub.copy())
                return sub

    cfg = BENCHMARKS.get(benchmark_key)
    candidates = list(cfg["tickers"]) if cfg and cfg.get("tickers") else [benchmark_key]

    for ticker in candidates:
        try:
            with _YF_LOCK:
                df = yf.download(
                    tickers=ticker,
                    start=start_iso,
                    end=yf_end_iso,
                    auto_adjust=True,
                    progress=False,
                    threads=False,
                )
            series = _extract_close_series_from_download(df, ticker, requested_count=1)
            if series.empty:
                with _get_yf_key_lock(ticker):
                    hist = yf.Ticker(ticker).history(start=start_iso, end=yf_end_iso, auto_adjust=True)
                if hist is not None and not hist.empty and "Close" in hist.columns:
                    clean = pd.to_numeric(hist["Close"], errors="coerce").dropna()
                    if not clean.empty:
                        series = _normalize_dt_index(clean)
            if not series.empty:
                if end_iso:
                    series = series.loc[: pd.Timestamp(end_iso)]
                series.name = benchmark_key
                _CACHE.set(cache_key, series.copy())
                prev_hit, prev_sp = _CACHE.get(("benchmark_span", benchmark_key))
                if not prev_hit or not isinstance(prev_sp, tuple) or start_iso <= prev_sp[0]:
                    _CACHE.set(("benchmark_span", benchmark_key), (start_iso, end_iso_eff, series.copy()))
                return series
        except Exception as exc:
            logger.debug("Benchmark ticker %s failed: %s", ticker, exc)

    return pd.Series(dtype=float, name=benchmark_key)


def _normalize_scheme_text(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


_SCHEME_STOPWORDS = frozenset(
    {"fund", "direct", "regular", "plan", "growth", "option", "idcw", "dividend", "div", "scheme", "fof"}
)


def _best_scheme_match(scheme_name: str, all_schemes: dict[str, str]) -> str | None:
    """Find best matching AMFI scheme code for a scheme name."""
    target_norm = _normalize_scheme_text(scheme_name)
    if not target_norm or not all_schemes:
        return None

    target_tokens = set(target_norm.split())
    core_target = target_tokens - _SCHEME_STOPWORDS
    wants_regular = "regular" in target_tokens
    # Default to Direct Plan unless the caller explicitly specifies Regular
    wants_direct = ("direct" in target_tokens) or not wants_regular
    wants_idcw = bool(target_tokens & {"idcw", "dividend", "div"})

    best_code: str | None = None
    best_score = -1.0

    for code, name in all_schemes.items():
        cand_norm = _normalize_scheme_text(str(name))
        if not cand_norm:
            continue
        if cand_norm == target_norm:
            return str(code)

        cand_tokens = set(cand_norm.split())
        if core_target:
            core_overlap = len(core_target & cand_tokens) / len(core_target)
            # Require meaningful overlap on distinctive fund words, not just "direct plan growth".
            if core_overlap < 0.40:
                continue

        overlap = len(target_tokens & cand_tokens) / max(len(target_tokens), 1)
        seq_ratio = SequenceMatcher(None, target_norm, cand_norm).ratio()
        score = 0.6 * overlap + 0.4 * seq_ratio

        # Plan/option alignment bonus/penalty
        if wants_direct and "direct" in cand_tokens:
            score += 0.15
        elif wants_direct and "regular" in cand_tokens:
            score -= 0.15
        if wants_regular and "regular" in cand_tokens:
            score += 0.15
        if not wants_idcw and (cand_tokens & {"idcw", "dividend"}):
            score -= 0.15
        elif not wants_idcw and "growth" in cand_tokens:
            score += 0.08
        elif wants_idcw and (cand_tokens & {"idcw", "dividend"}):
            score += 0.10

        if score > best_score:
            best_score = score
            best_code = str(code)

    return best_code if best_score >= 0.45 else None


def fetch_mf_nav(amfi_code: str = "", scheme_name: str = "") -> dict[str, Any] | None:
    """Look up latest mutual fund NAV via AMFI (cross-warmed from history cache, IST market-clock TTL)."""
    code = str(amfi_code or "").strip()
    name = str(scheme_name or "").strip()
    if not code and not name:
        return None
    # Non-digit placeholders (e.g. ALTIVA_SIF, PPFAS_GIFT) represent non-AMFI funds; never fuzzy-match.
    if code and not code.isdigit():
        return None

    # Key by AMFI code alone when present so slightly different scheme names share one cached fetch
    cache_key = _mf_nav_key(code, name)
    hit, cached = _CACHE.get(cache_key)
    if hit:
        return dict(cached) if cached is not None else None

    # Cross-warm fast path: reuse latest point from in-memory historical NAV series (0 ms, 0 HTTP calls)
    if code:
        hist_hit, hist_ser = _CACHE.get(("mf_hist_nav", code))
        if hist_hit and isinstance(hist_ser, pd.Series) and not hist_ser.empty:
            _, hist_meta = _CACHE.get(("mf_hist_meta", code))
            last_dt = pd.Timestamp(hist_ser.index[-1]).date()
            last_nav = float(hist_ser.iloc[-1])
            res = _build_mf_nav_dict(code, name, last_nav, last_dt, hist_meta if isinstance(hist_meta, dict) else None)
            _CACHE.set(cache_key, res, ttl_seconds=seconds_until_next_amfi_publish(last_dt))
            return dict(res)

    # Fast path: 200-byte JSON from mfapi.in/latest directly (no eager Mftool() init!)
    if code:
        try:
            resp = _get_http_session().get(f"https://api.mfapi.in/mf/{code}/latest", timeout=(3.0, 5.0))
            if resp.status_code == 200:
                payload = resp.json() or {}
                meta = payload.get("meta") or {}
                data_rows = payload.get("data") or []
                if data_rows:
                    nav_val = float(str(data_rows[0].get("nav", "0")).replace(",", ""))
                    if nav_val > 0:
                        nav_dt = _parse_amfi_date_str(str(data_rows[0].get("date") or "")) or date.today()
                        res = _build_mf_nav_dict(code, name, nav_val, nav_dt, meta)
                        _CACHE.set(cache_key, res, ttl_seconds=seconds_until_next_amfi_publish(nav_dt))
                        return dict(res)
            elif resp.status_code == 429 or resp.status_code >= 500:
                # Avoid cascading into mftool fallback during upstream rate-limit/outage
                _CACHE.set(cache_key, None, ttl_seconds=60)
                return None
        except Exception as exc:
            logger.debug("mfapi.in latest failed for %s: %s", code, exc)

    mf = _get_mftool()
    if mf is None:
        return None

    try:
        quote: dict[str, Any] | None = None
        if code:
            raw_quote = mf.get_scheme_quote(code)
            if isinstance(raw_quote, dict) and raw_quote.get("nav"):
                quote = raw_quote

        if quote is None and name:
            all_codes = mf.get_scheme_codes(as_json=False)
            if isinstance(all_codes, dict):
                matched_code = _best_scheme_match(name, all_codes)
                if matched_code:
                    raw_quote = mf.get_scheme_quote(matched_code)
                    if isinstance(raw_quote, dict) and raw_quote.get("nav"):
                        quote = raw_quote

        if not quote or not quote.get("nav"):
            _CACHE.set(cache_key, None, ttl_seconds=120)
            return None

        nav_val = float(str(quote["nav"]).replace(",", "").strip())
        nav_dt = _parse_amfi_date_str(str(quote.get("last_updated", ""))) or date.today()
        result = {
            "scheme_code": str(quote.get("scheme_code", code)).strip(),
            "scheme_name": str(quote.get("scheme_name", name)).strip(),
            "nav": nav_val,
            "last_updated": str(quote.get("last_updated", "")).strip(),
            "plan": str(quote.get("plan", "")).strip(),
            "option": str(quote.get("option", "")).strip(),
        }
        _CACHE.set(cache_key, result, ttl_seconds=seconds_until_next_amfi_publish(nav_dt))
        return dict(result)
    except Exception as exc:
        logger.warning("MF NAV lookup failed (code=%s, name=%s): %s", code, name, exc)
        _CACHE.set(cache_key, None, ttl_seconds=60)
        return None


def _parse_amfi_nav_items(items: list[Any]) -> pd.Series:
    if not items:
        return pd.Series(dtype=float)
    dt_strs = [str(item.get("date", "")).strip() for item in items]
    nav_strs = [str(item.get("nav", "")).strip().replace(",", "") for item in items]
    dts = pd.to_datetime(dt_strs, format="%d-%m-%Y", errors="coerce")
    vals = pd.to_numeric(nav_strs, errors="coerce")
    mask = dts.notna() & pd.notna(vals) & (vals > 0)
    if not mask.any():
        return pd.Series(dtype=float)
    idx = pd.DatetimeIndex(dts[mask]).normalize().astype("datetime64[ns]")
    s = pd.Series(vals[mask].astype(float), index=idx, dtype=float)
    return s[~s.index.duplicated(keep="last")].sort_index()


def _store_mf_hist_in_mem(code: str, name: str, series: pd.Series, meta: dict[str, Any] | None, ttl_seconds: int) -> None:
    _CACHE.set(("mf_hist_nav", code), series, ttl_seconds=ttl_seconds)
    if meta:
        _CACHE.set(("mf_hist_meta", code), meta, ttl_seconds=ttl_seconds)
    if not series.empty:
        last_dt = pd.Timestamp(series.index[-1]).date()
        last_nav = float(series.iloc[-1])
        spot = _build_mf_nav_dict(code, name, last_nav, last_dt, meta)
        _CACHE.set(("mf_nav", code), spot, ttl_seconds=ttl_seconds)


def _fetch_mf_hist_from_network(code: str) -> tuple[pd.Series, dict[str, Any], bool]:
    """Fetch full AMFI history from mfapi.in (with safe mftool fallback). Returns `(series, meta, rate_limited)`."""
    parsed = pd.Series(dtype=float)
    meta: dict[str, Any] = {}
    skip_mftool = False
    try:
        resp = _get_http_session().get(f"https://api.mfapi.in/mf/{code}", timeout=(3.5, 7.0))
        if resp.status_code == 200:
            payload = resp.json() or {}
            raw_meta = payload.get("meta")
            if isinstance(raw_meta, dict):
                meta = raw_meta
            parsed = _parse_amfi_nav_items(payload.get("data", []) or [])
        elif resp.status_code == 429 or resp.status_code >= 500:
            skip_mftool = True
            return parsed, meta, True
    except Exception as exc:
        logger.debug("mfapi.in history failed for %s: %s", code, exc)

    if parsed.empty and not skip_mftool:
        mf = _get_mftool()
        if mf is not None:
            try:
                raw = mf.get_scheme_historical_nav(code, as_json=False) or {}
                parsed = _parse_amfi_nav_items(raw.get("data", []) or [])
            except Exception as exc:
                logger.debug("mftool history fallback failed for %s: %s", code, exc)
    return parsed, meta, False


def _schedule_mf_hist_refresh(code: str, name: str) -> None:
    """Refresh a stale disk-cached AMFI history non-blockingly in the background (deduplicated per code)."""
    with _MF_HIST_REFRESH_LOCK:
        if code in _MF_HIST_REFRESHING:
            return
        _MF_HIST_REFRESHING.add(code)

    def _bg() -> None:
        try:
            parsed, meta, rate_limited = _fetch_mf_hist_from_network(code)
            if not parsed.empty:
                latest_dt = pd.Timestamp(parsed.index[-1]).date()
                ttl = seconds_until_next_amfi_publish(latest_dt)
                _store_mf_hist_in_mem(code, name, parsed, meta, ttl_seconds=ttl)
                _save_mf_hist_to_disk(code, parsed, meta)
            elif rate_limited:
                logger.debug("Skipping background AMFI refresh for %s due to rate-limit/5xx", code)
        finally:
            with _MF_HIST_REFRESH_LOCK:
                _MF_HIST_REFRESHING.discard(code)

    _MF_HIST_EXECUTOR.submit(_bg)


def fetch_mf_historical_nav(
    amfi_code: str = "",
    scheme_name: str = "",
    start_date: str | None = None,
    end_date: str | None = None,
) -> pd.Series:
    """Fetch historical daily NAV series for an Indian mutual fund via mfapi.in (disk cache + SWR + market-clock TTL)."""
    code = str(amfi_code or "").strip()
    name = str(scheme_name or "").strip()
    if code and not code.isdigit():
        return pd.Series(dtype=float, name=name or code)
    if not code and name:
        mf = _get_mftool()
        if mf is not None:
            try:
                all_codes = mf.get_scheme_codes(as_json=False)
                if isinstance(all_codes, dict):
                    code = _best_scheme_match(name, all_codes) or ""
            except Exception as exc:
                logger.debug("Scheme code lookup failed for %s: %s", name, exc)
    if not code:
        return pd.Series(dtype=float)

    start_iso = pd.Timestamp(start_date).date().isoformat() if start_date else ""
    end_iso = pd.Timestamp(end_date).date().isoformat() if end_date else ""
    cache_key = ("mf_hist_nav", code)

    def _slice_series(ser: pd.Series) -> pd.Series:
        out = ser
        if start_iso:
            out = out.loc[pd.Timestamp(start_iso) :]
        if end_iso:
            out = out.loc[: pd.Timestamp(end_iso)]
        return out.copy()

    hit, cached = _CACHE.get(cache_key)
    if hit and isinstance(cached, pd.Series):
        return _slice_series(cached)

    # Singleflight per AMFI code: prevents duplicate concurrent HTTP calls across tabs/warmup
    code_lock = _get_yf_key_lock(f"mf_hist_{code}")
    with code_lock:
        hit, cached = _CACHE.get(cache_key)
        if hit and isinstance(cached, pd.Series):
            return _slice_series(cached)

        # Disk cache fast path: instant cold restarts with stale-while-revalidate refresh
        disk_loaded = _load_mf_hist_from_disk(code)
        if disk_loaded is not None:
            disk_ser, disk_meta = disk_loaded
            latest_dt = pd.Timestamp(disk_ser.index[-1]).date()
            if _is_amfi_nav_fresh(latest_dt):
                ttl = seconds_until_next_amfi_publish(latest_dt)
                _store_mf_hist_in_mem(code, name, disk_ser, disk_meta, ttl_seconds=ttl)
                return _slice_series(disk_ser)
            # Serve slightly stale disk series immediately while refreshing asynchronously
            _store_mf_hist_in_mem(code, name, disk_ser, disk_meta, ttl_seconds=900)
            _schedule_mf_hist_refresh(code, name)
            return _slice_series(disk_ser)

        parsed, meta, rate_limited = _fetch_mf_hist_from_network(code)
        if parsed.empty:
            _CACHE.set(cache_key, parsed, ttl_seconds=60 if rate_limited else 120)
            return parsed

        latest_dt = pd.Timestamp(parsed.index[-1]).date()
        ttl = seconds_until_next_amfi_publish(latest_dt)
        _store_mf_hist_in_mem(code, name, parsed, meta, ttl_seconds=ttl)
        _save_mf_hist_to_disk(code, parsed, meta)
        return _slice_series(parsed)


def fetch_stock_splits(
    symbol: str,
    start_date: str,
    db_path: Path | str | None = None,
) -> pd.Series:
    """Fetch corporate stock split factors from Yahoo Finance since `start_date`."""
    if not symbol or not str(symbol).strip():
        return pd.Series(dtype=float)

    start_ts = pd.Timestamp(start_date).normalize()
    start_iso = start_ts.date().isoformat()
    ysym = resolve_yahoo_symbol(symbol, db_path=db_path)
    cache_key = ("splits", ysym, start_iso)
    hit, cached = _CACHE.get(cache_key)
    if hit:
        return cached.copy()
    min_hit, min_val = _CACHE.get(("splits_min_dt", ysym))
    if min_hit and isinstance(min_val, tuple) and min_val[0] <= start_iso:
        sp_cached = min_val[1]
        filtered_cached = sp_cached[sp_cached.index >= start_ts] if not sp_cached.empty else pd.Series(dtype=float)
        return filtered_cached.copy()

    try:
        with _get_yf_key_lock(f"splits:{ysym}"):
            splits = yf.Ticker(ysym).splits
        if splits is None or splits.empty:
            empty = pd.Series(dtype=float)
            _CACHE.set(cache_key, empty)
            return empty
        norm = _normalize_dt_index(pd.to_numeric(splits, errors="coerce").dropna())
        filtered = norm[(norm.index >= start_ts) & (norm > 0)]
        _CACHE.set(cache_key, filtered.copy())
        return filtered
    except Exception as exc:
        logger.debug("Failed to fetch splits for %s (%s): %s", symbol, ysym, exc)
        return pd.Series(dtype=float)


def _strip_futures_company_name(raw_name: str) -> str:
    txt = re.sub(r"\s+(Futures?|Fut|Index|ID)\s*$", "", str(raw_name or "").strip(), flags=re.I)
    txt = re.sub(r"\s+(Ltd\.?|Limited)\s*$", "", txt, flags=re.I).strip()
    return txt


def _fetch_bulk_nse_cap_universe(sess: Any, headers: dict[str, str]) -> dict[str, Any]:
    """Fetch India top ~280+ listed stocks sorted by Market Cap DESC in a single ~0.3s request."""
    cache_key = ("bulk_india_cap_universe",)
    hit, cached = _CACHE.get(cache_key)
    if hit and isinstance(cached, dict):
        return cached

    by_sid: dict[str, str] = {}
    by_sym: dict[str, str] = {}
    by_isin: dict[str, str] = {}
    by_name: dict[str, str] = {}

    r = sess.post(
        "https://groww.in/v1/api/stocks_data/v1/all_stocks",
        json={
            "listFilters": {"INDUSTRY": [], "INDEX": []},
            "objFilters": {"CLOSE_PRICE": {"max": 10_000_000, "min": 0}, "MARKET_CAP": {"min": 0, "max": 99_999_999_999_999_999}},
            "page": "0",
            "size": "300",
            "sortBy": "MARKET_CAP",
            "sortType": "DESC",
        },
        headers=headers,
        timeout=8,
    )
    if r.status_code != 200:
        return {}
    recs = (r.json() or {}).get("records") or []
    if len(recs) < 200:
        return {}

    for idx, rec in enumerate(recs):
        rank = idx + 1
        bucket = "large" if rank <= 100 else ("mid" if rank <= 250 else "small")
        sid = str(rec.get("searchId") or "").strip()
        sym = str(rec.get("nseScriptCode") or "").strip().upper()
        isin = str(rec.get("isin") or "").strip().upper()
        cname = _strip_futures_company_name(str(rec.get("companyName") or "")).lower()
        if sid:
            by_sid[sid] = bucket
        if sym:
            by_sym[sym] = bucket
        if isin:
            by_isin[isin] = bucket
        if cname:
            by_name[cname] = bucket

    out = {"by_sid": by_sid, "by_sym": by_sym, "by_isin": by_isin, "by_name": by_name}
    _CACHE.set(cache_key, out)
    return out


def fetch_real_cap_allocations(
    holdings: list[dict[str, Any]],
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Compute real SEBI Large/Mid/Small/Cash % in ~1s from top-300 market cap ranks and live AMC MF disclosures."""
    from core.db import upsert_cap_allocations

    sess = _get_http_session()
    headers = {"User-Agent": "Mozilla/5.0"}

    eq_items: dict[str, dict[str, str]] = {}
    mf_items: dict[str, dict[str, str]] = {}
    for h in holdings:
        if str(h.get("region") or "India").strip().lower() == "foreign":
            continue
        is_eq = h.get("asset_class") == "EQUITY"
        key = str(h.get("symbol") if is_eq else h.get("scheme_name") or "").strip()
        if not key:
            continue
        ukey = key.upper()
        if is_eq:
            eq_items.setdefault(
                ukey,
                {
                    "key": ukey,
                    "symbol": key,
                    "isin": str(h.get("isin") or "").strip().upper(),
                    "name": str(h.get("company_name") or key),
                },
            )
        else:
            mf_items.setdefault(ukey, {"key": ukey, "scheme_name": key, "amfi_code": str(h.get("amfi_code") or "").strip()})

    def _fetch_mf_disclosure(ukey: str, meta: dict[str, str]) -> tuple[str, list[dict[str, Any]]]:
        sname = meta["scheme_name"]
        amfi = meta["amfi_code"]
        short_q = re.sub(r"\s*[-–]\s*(Direct|Regular|Growth|Option|Plan).*$", "", sname, flags=re.I).strip() or sname
        for q_str in (short_q, " ".join(short_q.split()[:4])):
            if not q_str:
                continue
            try:
                r_srch = sess.get(
                    "https://groww.in/v1/api/search/v3/query/global/st_p_query",
                    params={"page": 0, "query": q_str, "size": 6, "web": "true"},
                    headers=headers,
                    timeout=8,
                )
                if r_srch.status_code != 200:
                    continue
                res = r_srch.json()
                candidates = [c.get("search_id") for c in (res.get("data", {}).get("content") or []) if c.get("search_id")]
                ordered = [c for c in candidates if "direct" in c] + [c for c in candidates if "direct" not in c]
                fallback_holdings: list[dict[str, Any]] | None = None
                for sid in ordered:
                    r_sch = sess.get(
                        f"https://groww.in/v1/api/data/mf/web/v4/scheme/search/{sid}",
                        headers=headers,
                        timeout=8,
                    )
                    if r_sch.status_code != 200:
                        continue
                    d = r_sch.json()
                    h_list = d.get("holdings") or []
                    if not h_list:
                        continue
                    if amfi and str(d.get("scheme_code") or "").strip() == amfi:
                        return ukey, h_list
                    if fallback_holdings is None:
                        fallback_holdings = h_list
                if fallback_holdings:
                    return ukey, fallback_holdings
            except Exception as exc:
                logger.debug("Groww scheme lookup failed for %s: %s", sname, exc)
        return ukey, []

    # Run the single bulk top-300 market cap call AND all MF disclosure fetches concurrently with one shared deadline
    import time as _time

    universe: dict[str, Any] = {}
    mf_disclosures: dict[str, list[dict[str, Any]]] = {}
    deadline = _time.monotonic() + 14.0
    pool = ThreadPoolExecutor(max_workers=9)
    timed_out = False
    try:
        uni_fut = pool.submit(_fetch_bulk_nse_cap_universe, sess, headers)
        mf_futs = {ukey: pool.submit(_fetch_mf_disclosure, ukey, meta) for ukey, meta in mf_items.items()}
        try:
            universe = uni_fut.result(timeout=max(0.1, deadline - _time.monotonic())) or {}
        except Exception as exc:
            timed_out = True
            logger.debug("Bulk NSE market cap fetch failed: %s", exc)
        for ukey, fut in mf_futs.items():
            try:
                k, h_list = fut.result(timeout=max(0.1, deadline - _time.monotonic()))
                if h_list:
                    mf_disclosures[k] = h_list
            except Exception:
                timed_out = True
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

    by_sid: dict[str, str] = universe.get("by_sid") or {}
    by_sym: dict[str, str] = universe.get("by_sym") or {}
    by_isin: dict[str, str] = universe.get("by_isin") or {}
    by_name: dict[str, str] = universe.get("by_name") or {}

    rows_to_save: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    resolved_keys: set[str] = set()

    # 1. Direct Indian Equities (0ms lookup in Top-284 SEBI universe; stocks outside Top-250 are Small Cap)
    for ukey, meta in eq_items.items():
        sym_upper = ukey.upper()
        name_upper = str(meta.get("name") or "").upper()
        # Explicit non-equity / ETF / SIF / foreign routing before defaulting (word-boundary match)
        if re.search(r"\b(LIQUID|OVERNIGHT|GOLD|SILVER|GOLDBEES|SILVERBEES|GILT|SGB|BOND|SIF|REIT|INVIT|MON100|NASDAQ|MAFANG|N100)\b", f"{sym_upper} {name_upper}"):
            rows_to_save.append(
                {"asset_key": ukey, "asset_class": "EQUITY", "large_pct": 0.0, "mid_pct": 0.0, "small_pct": 0.0, "other_pct": 100.0}
            )
            resolved_keys.add(ukey)
            continue
        if any(tok in sym_upper for tok in ("NIFTYBEES", "JUNIORBEES", "SETFNIF50", "SENSEX", "BANKBEES")):
            rows_to_save.append(
                {"asset_key": ukey, "asset_class": "EQUITY", "large_pct": 100.0, "mid_pct": 0.0, "small_pct": 0.0, "other_pct": 0.0}
            )
            resolved_keys.add(ukey)
            continue
        if any(tok in sym_upper for tok in ("MID150", "RELETFNM150", "MIDCAP")):
            rows_to_save.append(
                {"asset_key": ukey, "asset_class": "EQUITY", "large_pct": 0.0, "mid_pct": 100.0, "small_pct": 0.0, "other_pct": 0.0}
            )
            resolved_keys.add(ukey)
            continue
        if not universe:
            continue
        ysym = resolve_yahoo_symbol(meta["symbol"], isin=meta.get("isin", ""), db_path=db_path)
        nse_code = ysym.split(".")[0].strip().upper()
        bucket = (
            by_isin.get(meta.get("isin", ""))
            or by_sym.get(nse_code)
            or by_sym.get(ukey)
            or by_name.get(_strip_futures_company_name(meta.get("name", "")).lower())
            or "small"
        )
        rows_to_save.append(
            {
                "asset_key": ukey,
                "asset_class": "EQUITY",
                "large_pct": 100.0 if bucket == "large" else 0.0,
                "mid_pct": 100.0 if bucket == "mid" else 0.0,
                "small_pct": 100.0 if bucket == "small" else 0.0,
                "other_pct": 0.0,
            }
        )
        resolved_keys.add(ukey)

    # 2. Mutual Funds (0ms lookup of all 323+ constituents against Top-284 SEBI universe)
    for ukey, h_list in mf_disclosures.items():
        if not universe:
            continue
        buckets = {"large": 0.0, "mid": 0.0, "small": 0.0, "other": 0.0}
        for item in h_list:
            w = float(item.get("corpus_per") or 0.0)
            if w <= 0:
                continue
            nat = str(item.get("nature_name") or "").upper()
            if nat != "EQUITY":
                buckets["other"] += w
                continue
            cname = str(item.get("company_name") or "").strip()
            sid = str(item.get("stock_search_id") or "").strip()
            if not sid and any(k in cname.upper() for k in ("NIFTY", "SENSEX", "BANKEX")):
                buckets["large"] += w
                continue
            clean_nm = _strip_futures_company_name(cname).lower()
            bucket = by_sid.get(sid) or by_name.get(clean_nm)
            if bucket is None and not sid and clean_nm:
                # Match multi-word normalized company prefix (e.g. "niit technologies" / "bharti airtel india")
                for b_name, b_cls in by_name.items():
                    if b_name and (b_name in clean_nm or clean_nm in b_name):
                        bucket = b_cls
                        break
            # Do not blindly misclassify foreign mega-caps or index futures as Indian Small Cap
            is_foreign_like = bool(re.search(r"\b(inc|corp|plc|adr|alphabet|microsoft|meta|amazon|apple|nvidia)\b", clean_nm))
            if bucket is None:
                if is_foreign_like or "futures" in cname.lower():
                    bucket = "other"
                elif sid:
                    bucket = "small"
                else:
                    bucket = "other"
            buckets[bucket] += w

        tot = sum(buckets.values())
        if tot > 0:
            from core.tax import classify_mf_tax_category

            sc = 100.0 / tot
            cap_entry = {
                "asset_key": ukey,
                "asset_class": "MF",
                "large_pct": round(buckets["large"] * sc, 2),
                "mid_pct": round(buckets["mid"] * sc, 2),
                "small_pct": round(buckets["small"] * sc, 2),
                "other_pct": round(buckets["other"] * sc, 2),
            }
            cap_entry["tax_category"] = classify_mf_tax_category(ukey, cap_entry)
            rows_to_save.append(cap_entry)
            resolved_keys.add(ukey)

    for h in holdings:
        if str(h.get("region") or "India").strip().lower() == "foreign":
            continue
        is_eq = h.get("asset_class") == "EQUITY"
        key = str(h.get("symbol") if is_eq else h.get("scheme_name") or "").strip().upper()
        if key and key not in resolved_keys:
            unresolved.append(h)

    saved = upsert_cap_allocations(rows_to_save, db_path=db_path) if rows_to_save else 0
    return {
        "saved": saved,
        "resolved": len(resolved_keys),
        "unresolved": unresolved,
        "model": "AMFI/Groww",
    }
