"""On-demand Mutual Fund Intelligence & Stewardship engine.

Features:
1. Three review cadences: Monthly Change Review (default), Quarterly Portfolio
   Review, and Event-Triggered Review.
2. Versioned per-scheme source snapshots (`mf_source_snapshots`) with SHA-256
   content hashing, publication date vs. portfolio as-of date tracking, and
   unchanged-input detection.
3. Editable per-fund thesis baselines (`mf_theses`: role, expected alpha,
   accepted risks/regimes, invalidation triggers) with Proposed -> Approved flow.
4. Direct Equity + MF look-through overlap & crowding that respects the
   Capitalmind Flexi Cap rule (included in momentum/style exposure, excluded
   from point-in-time constituent stock overlap).
5. Two-pass iterative Gemini pipeline (Draft -> Skeptical CIO Self-Critique)
   using Gemini 4 Hydrogen, non-blocking in the background, storing only the
   single latest brief per owner scope.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from config import DB_PATH
from core.db import (
    get_latest_mf_source_snapshots,
    get_latest_mf_stewardship_run,
    get_mf_theses,
    save_mf_source_snapshot,
    save_mf_stewardship_run,
    upsert_mf_thesis,
)
from core.gemini_chat import _generate_content_with_fallback, _json_safe
from core.market_data import (
    _fetch_bulk_nse_cap_universe,
    _get_http_session,
    _strip_futures_company_name,
)

logger = logging.getLogger(__name__)

BEST_STEWARDSHIP_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

MODEL_DISPLAY_NAMES = {
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    "gemini-3.7-flash": "Gemini 3.7 Flash",
    "gemini-3.6-flash": "Gemini 3.6 Flash",
    "gemini-3.5-flash": "Gemini 3.5 Flash",
    "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
    "gemini-3.1-flash-lite": "Gemini 3.1 Flash-Lite",
}

REVIEW_CADENCES = [
    "Monthly Change Review",
    "Quarterly Portfolio Review",
    "Event-Triggered Review",
]

ALLOWED_STATUSES = ("Stable", "Watch", "Review", "Insufficient Data")
ALLOWED_PEER_STANDINGS = (
    "Top Quartile",
    "Above Average",
    "Middle of Pack",
    "Lagging Category",
    "Short Track Record",
)

_NOISE_SCHEME_MARKERS = ("liquid", "overnight", "money market", "arbitrage", "nasdaq", "nifty 50 index")
_COMMENTARY_KEYWORDS = (
    "outlook",
    "commentary",
    "fund manager",
    "strategy",
    "market view",
    "positioning",
    "valuation",
    "portfolio",
)

_JOB_LOCK = threading.RLock()
_ACTIVE_JOBS: dict[tuple[str, str], dict[str, Any]] = {}


def _sha256_json(obj: Any) -> str:
    payload = json.dumps(_json_safe(obj), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_capitalmind_scheme(scheme_name: str) -> bool:
    return "capitalmind" in scheme_name.lower() or "capital mind" in scheme_name.lower()


def _normalize_stock_key(holding: dict[str, Any]) -> str:
    """Return canonical stock key matching both Groww MF search_ids and Direct Equity company names."""
    cname = _strip_futures_company_name(str(holding.get("company_name") or ""))
    raw = cname or str(holding.get("stock_search_id") or "").replace("-", " ")
    raw = re.sub(r"\b(ltd|limited|india|inc|corp|plc|industries|enterprises)\b", "", raw, flags=re.I)
    return re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()


def _is_noise_scheme(scheme_name: str, current_value: float, min_value_inr: float) -> bool:
    low = scheme_name.lower()
    if current_value < min_value_inr:
        return True
    return any(marker in low for marker in _NOISE_SCHEME_MARKERS)


def _aggregate_user_mf_positions(
    mf_holdings: list[dict[str, Any]],
    exclude_noise: bool = True,
    min_value_inr: float = 200_000.0,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Aggregate MF holdings by scheme_name without exposing folio/account IDs."""
    grouped: dict[str, dict[str, Any]] = {}
    for h in mf_holdings or []:
        if not isinstance(h, dict):
            continue
        sname = str(h.get("scheme_name") or "").strip()
        if not sname:
            continue
        curr = float(h.get("current_value") or 0.0)
        inv = float(h.get("invested_value") or 0.0)
        if curr <= 0 and inv <= 0:
            continue
        entry = grouped.setdefault(
            sname,
            {
                "scheme_name": sname,
                "amfi_code": str(h.get("amfi_code") or "").strip(),
                "current_value": 0.0,
                "invested_value": 0.0,
                "owners": set(),
            },
        )
        entry["current_value"] += curr
        entry["invested_value"] += inv
        if not entry["amfi_code"] and h.get("amfi_code"):
            entry["amfi_code"] = str(h.get("amfi_code")).strip()
        owner = str(h.get("owner") or "").strip()
        if owner:
            entry["owners"].add(owner)

    active: list[dict[str, Any]] = []
    skipped: list[str] = []
    total_active_val = 0.0

    for item in grouped.values():
        item["owners"] = sorted(item["owners"])
        item["pnl"] = item["current_value"] - item["invested_value"]
        item["pnl_pct"] = (item["pnl"] / item["invested_value"] * 100.0) if item["invested_value"] > 0 else 0.0
        if exclude_noise and _is_noise_scheme(item["scheme_name"], item["current_value"], min_value_inr):
            skipped.append(item["scheme_name"])
            continue
        total_active_val += item["current_value"]
        active.append(item)

    active.sort(key=lambda x: x["current_value"], reverse=True)
    for item in active:
        item["portfolio_weight_pct"] = (
            round(item["current_value"] / total_active_val * 100.0, 2) if total_active_val > 0 else 0.0
        )
    return active, skipped


def _fetch_single_groww_scheme(
    sess: Any,
    headers: dict[str, str],
    scheme_name: str,
    amfi_code: str,
) -> tuple[dict[str, Any], str]:
    """Fetch full Groww scheme payload + canonical source URL."""
    short_q = re.sub(r"\s*[-–]\s*(Direct|Regular|Growth|Option|Plan).*$", "", scheme_name, flags=re.I).strip() or scheme_name
    for q_str in (short_q, " ".join(short_q.split()[:4])):
        if not q_str:
            continue
        try:
            res = sess.get(
                "https://groww.in/v1/api/search/v3/query/global/st_p_query",
                params={"page": 0, "query": q_str, "size": 6, "web": "true"},
                headers=headers,
                timeout=8,
            ).json()
            candidates = [c.get("search_id") for c in (res.get("data", {}).get("content") or []) if c.get("search_id")]
            ordered = [c for c in candidates if "direct" in c] + [c for c in candidates if "direct" not in c]
            fallback: tuple[dict[str, Any], str] | None = None
            for sid in ordered[:4]:
                url = f"https://groww.in/v1/api/data/mf/web/v4/scheme/search/{sid}"
                d = sess.get(url, headers=headers, timeout=8).json()
                if not isinstance(d, dict) or not (d.get("holdings") or d.get("aum")):
                    continue
                if amfi_code and str(d.get("scheme_code") or "").strip() == amfi_code:
                    return d, url
                if fallback is None:
                    fallback = (d, url)
            if fallback is not None:
                return fallback
        except Exception as exc:
            logger.debug("Groww scheme detail fetch failed for %s: %s", scheme_name, exc)
    return {}, ""


def _news_rss_snippets(sess: Any, query: str, max_results: int = 4) -> list[dict[str, str]]:
    """Fetch fresh Indian financial news, AMC commentary & fund articles via Google News RSS."""
    try:
        resp = sess.get(
            "https://news.google.com/rss/search",
            params={"q": query, "hl": "en-IN", "gl": "IN", "ceid": "IN:en"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=8,
        )
        if resp.status_code != 200 or not resp.text:
            return []
        root = ET.fromstring(resp.text)
        out: list[dict[str, str]] = []
        for it in root.findall(".//item")[:max_results]:
            title = (it.findtext("title") or "").strip()
            pub_date = (it.findtext("pubDate") or "").strip()[:16]
            source_el = it.find("source")
            source = (source_el.text or "").strip() if source_el is not None and source_el.text else ""
            if title:
                out.append({"title": title[:160], "date": pub_date, "source": source})
        return out
    except Exception as exc:
        logger.debug("Google News RSS fetch failed for %s: %s", query, exc)
        return []


def _extract_pdf_commentary_from_url(sess: Any, url: str, max_chars: int = 5000) -> str:
    """Download an official AMC PDF URL when available and extract commentary/outlook pages."""
    if not url or not url.lower().startswith("http"):
        return ""
    try:
        resp = sess.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        ctype = str(resp.headers.get("Content-Type") or "").lower()
        if resp.status_code != 200 or ("pdf" not in ctype and not url.lower().endswith(".pdf")):
            return ""
        if len(resp.content) > 8_000_000:
            return ""
        import pdfplumber

        scored: list[tuple[int, int, str]] = []
        with pdfplumber.open(io.BytesIO(resp.content)) as pdf:
            for idx, page in enumerate(pdf.pages[:20]):
                txt = (page.extract_text() or "").strip()
                if not txt:
                    continue
                low = txt.lower()
                score = sum(1 for kw in _COMMENTARY_KEYWORDS if kw in low)
                if score > 0:
                    scored.append((score, idx, txt))
        scored.sort(key=lambda x: (-x[0], x[1]))
        chunks: list[str] = []
        used = 0
        for _, idx, txt in scored:
            block = f"[p.{idx + 1}] {txt}"
            if used + len(block) > max_chars:
                rem = max_chars - used
                if rem > 250:
                    chunks.append(block[:rem])
                break
            chunks.append(block)
            used += len(block) + 2
        return "\n".join(chunks)
    except Exception as exc:
        logger.debug("PDF fetch failed for %s: %s", url, exc)
        return ""


def _fetch_fund_web_intelligence(
    sess: Any,
    scheme_name: str,
    manager_names: list[str],
    doc_url: str = "",
) -> dict[str, Any]:
    """Fetch live factsheet commentary, manager views, forum signals & optional AMC PDF text."""
    base_name = re.sub(r"\s*[-–]\s*(Direct|Regular|Growth|Option|Plan).*$", "", scheme_name, flags=re.I).strip()
    mgr_hint = manager_names[0] if manager_names else ""
    q_commentary = f"{base_name} OR {mgr_hint}".strip() if mgr_hint else base_name
    q_strategy = f"{base_name} factsheet OR commentary OR portfolio"
    q_forums = f"{base_name} review OR valuepickr OR reddit"
    commentary_hits = _news_rss_snippets(sess, q_commentary, max_results=4)
    strategy_hits = _news_rss_snippets(sess, q_strategy, max_results=3)
    forum_hits = _news_rss_snippets(sess, q_forums, max_results=2)
    doc_excerpt = _extract_pdf_commentary_from_url(sess, doc_url) if doc_url else ""
    out: dict[str, Any] = {
        "news_and_commentary": commentary_hits,
        "strategy_articles": strategy_hits,
        "forum_hits": forum_hits,
    }
    if doc_excerpt:
        out["amc_doc_excerpt"] = doc_excerpt
    return out


def _classify_scheme_holdings(
    raw_holdings: list[dict[str, Any]],
    universe: dict[str, Any],
) -> dict[str, Any]:
    """Compute stock count, Top-10%, SEBI L/M/S/Cash %, sectors, and normalized stock weights."""
    by_sid = universe.get("by_sid") or {}
    by_name = universe.get("by_name") or {}

    eq_rows: list[dict[str, Any]] = []
    cap_totals = {"large": 0.0, "mid": 0.0, "small": 0.0, "cash": 0.0}
    sector_totals: dict[str, float] = {}

    for h in raw_holdings or []:
        if not isinstance(h, dict):
            continue
        w = float(h.get("corpus_per") or 0.0)
        if w <= 0:
            continue
        nature = str(h.get("nature_name") or "EQUITY").strip().upper()
        inst = str(h.get("instrument_name") or "").strip().upper()
        cname = str(h.get("company_name") or "").strip()
        if nature not in ("EQUITY", "EQ") and "EQUITY" not in inst:
            cap_totals["cash"] += w
            continue

        sid = str(h.get("stock_search_id") or "").strip()
        clean_name = _strip_futures_company_name(cname).lower()
        bucket = by_sid.get(sid) or by_name.get(clean_name) or "small"
        cap_totals[bucket] += w

        sector = str(h.get("sector_name") or "Other").strip() or "Other"
        sector_totals[sector] = sector_totals.get(sector, 0.0) + w
        eq_rows.append(
            {
                "stock_key": _normalize_stock_key(h),
                "company_name": cname,
                "sector": sector,
                "weight_pct": round(w, 2),
                "cap_bucket": bucket,
            }
        )

    eq_rows.sort(key=lambda x: x["weight_pct"], reverse=True)
    tot_w = sum(cap_totals.values())
    if tot_w > 0 and tot_w < 99.5:
        cap_totals["cash"] += max(0.0, 100.0 - tot_w)
    norm_total = sum(cap_totals.values()) or 100.0
    cap_split = {k: round(v * 100.0 / norm_total, 1) for k, v in cap_totals.items()}

    top_sectors = [
        {"sector": sec, "weight_pct": round(wt, 1)}
        for sec, wt in sorted(sector_totals.items(), key=lambda x: x[1], reverse=True)[:5]
    ]
    top10_weight = round(sum(r["weight_pct"] for r in eq_rows[:10]), 1)

    return {
        "stock_count": len(eq_rows),
        "top10_weight_pct": top10_weight,
        "cap_split": cap_split,
        "top_sectors": top_sectors,
        "top_holdings": eq_rows[:12],
        "all_holdings": eq_rows,
    }


def _extract_managers(payload: dict[str, Any]) -> list[dict[str, str]]:
    details = payload.get("fund_manager_details") or []
    managers: list[dict[str, str]] = []
    if isinstance(details, list):
        for m in details:
            if not isinstance(m, dict):
                continue
            name = str(m.get("person_name") or "").strip()
            if not name:
                continue
            raw_from = str(m.get("date_from") or "").strip()[:10]
            managers.append({"name": name, "since": raw_from})
    if not managers and payload.get("fund_manager"):
        for part in str(payload.get("fund_manager")).split(","):
            name = part.strip()
            if name:
                managers.append({"name": name, "since": ""})
    return managers


def fetch_mf_deep_disclosures(
    mf_holdings: list[dict[str, Any]],
    exclude_noise: bool = True,
    min_value_inr: float = 200_000.0,
    include_web_intel: bool = True,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Fetch live AMC disclosures + parallel commentary/forum intel with source hashes."""
    positions, skipped = _aggregate_user_mf_positions(
        mf_holdings, exclude_noise=exclude_noise, min_value_inr=min_value_inr
    )
    if not positions:
        return {"schemes": [], "skipped": skipped, "market_regime_hits": [], "timings": {}}

    sess = _get_http_session()
    headers = {"User-Agent": "Mozilla/5.0"}

    t0 = time.perf_counter()
    if progress_cb:
        progress_cb(f"Fetching live disclosures & source docs for {len(positions)} funds...")

    universe: dict[str, Any] = {}
    payloads: dict[str, tuple[dict[str, Any], str]] = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        uni_fut = pool.submit(_fetch_bulk_nse_cap_universe, sess, headers)
        scheme_futs = {
            p["scheme_name"]: pool.submit(_fetch_single_groww_scheme, sess, headers, p["scheme_name"], p["amfi_code"])
            for p in positions
        }
        regime_fut = (
            pool.submit(_news_rss_snippets, sess, "India equity market regime momentum smallcap midcap outlook", 4)
            if include_web_intel
            else None
        )
        try:
            universe = uni_fut.result(timeout=10) or {}
        except Exception as exc:
            logger.debug("Bulk NSE universe fetch failed: %s", exc)
        for sname, fut in scheme_futs.items():
            try:
                payloads[sname] = fut.result(timeout=12) or ({}, "")
            except Exception:
                payloads[sname] = ({}, "")
        market_regime_hits = regime_fut.result(timeout=10) if regime_fut else []
    t_disclosures = round(time.perf_counter() - t0, 2)

    t1 = time.perf_counter()
    web_intel_map: dict[str, dict[str, Any]] = {}
    if include_web_intel:
        if progress_cb:
            progress_cb("Checking AMC commentary, manager views & forum sentiment...")
        with ThreadPoolExecutor(max_workers=8) as pool:
            intel_futs = {}
            for p in positions:
                pl, _ = payloads.get(p["scheme_name"]) or ({}, "")
                doc_url = str(pl.get("brochure_link") or pl.get("scheme_info_link") or "").strip()
                intel_futs[p["scheme_name"]] = pool.submit(
                    _fetch_fund_web_intelligence,
                    sess,
                    p["scheme_name"],
                    [m["name"] for m in _extract_managers(pl)],
                    doc_url,
                )
            for sname, fut in intel_futs.items():
                try:
                    web_intel_map[sname] = fut.result(timeout=15) or {}
                except Exception:
                    web_intel_map[sname] = {}
    t_web = round(time.perf_counter() - t1, 2)

    retrieved_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    enriched: list[dict[str, Any]] = []
    for pos in positions:
        payload, src_url = payloads.get(pos["scheme_name"]) or ({}, "")
        parsed_h = _classify_scheme_holdings(payload.get("holdings") or [], universe)
        stats_list = payload.get("return_stats") or []
        stats = stats_list[0] if isinstance(stats_list, list) and stats_list and isinstance(stats_list[0], dict) else {}
        raw_h = payload.get("holdings") or []
        port_date = ""
        if raw_h and isinstance(raw_h[0], dict):
            port_date = str(raw_h[0].get("portfolio_date") or "")[:10]
        doc_date = str(payload.get("nav_date") or port_date or "").strip()[:10]
        aum_cr = round(float(payload.get("aum") or 0.0), 1)
        managers = _extract_managers(payload)
        web_intel = web_intel_map.get(pos["scheme_name"]) or {}

        # Early/small fund TER guard to prevent noise warnings on NFOs
        ter = payload.get("expense_ratio")
        ter_note = "early_small_fund_ignore_high_ter" if aum_cr > 0 and aum_cr < 1000.0 else "established_scale"

        hash_basis = {
            "portfolio_date": port_date,
            "aum_cr": aum_cr,
            "managers": managers,
            "turnover": payload.get("portfolio_turnover"),
            "cap_split": parsed_h["cap_split"],
            "top_holdings": [(h["stock_key"], h["weight_pct"]) for h in (parsed_h["all_holdings"] or [])[:25]],
            "amc_doc_excerpt": web_intel.get("amc_doc_excerpt", ""),
        }
        content_hash = _sha256_json(hash_basis)

        enriched.append(
            {
                **pos,
                "category": str(payload.get("sub_category") or payload.get("category") or "").strip(),
                "aum_cr": aum_cr,
                "expense_ratio": ter,
                "ter_note": ter_note,
                "portfolio_turnover": payload.get("portfolio_turnover"),
                "source_url": src_url or "Groww AMC Disclosure Feed",
                "doc_date": doc_date,
                "portfolio_date": port_date,
                "retrieved_at": retrieved_at,
                "content_hash": content_hash,
                "excluded_from_stock_overlap": _is_capitalmind_scheme(pos["scheme_name"]),
                "managers": managers,
                "returns": {
                    "3m": stats.get("return3m"),
                    "6m": stats.get("return6m"),
                    "1y": stats.get("return1y"),
                    "3y": stats.get("return3y"),
                    "5y": stats.get("return5y"),
                    "sharpe": stats.get("sharpe_ratio"),
                    "beta": stats.get("beta"),
                    "std_dev": stats.get("standard_deviation"),
                    "category_info": payload.get("category_info") if isinstance(payload.get("category_info"), dict) else {},
                },
                "web_intel": web_intel,
                **parsed_h,
            }
        )

    return {
        "schemes": enriched,
        "skipped": skipped,
        "market_regime_hits": market_regime_hits,
        "timings": {"disclosures_sec": t_disclosures, "web_factsheets_sec": t_web},
    }


def compute_portfolio_xray(
    schemes: list[dict[str, Any]],
    direct_holdings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute look-through cap, sector, direct+MF crowding & pairwise overlap.

    Honors the Capitalmind Flexi Cap rule:
    - Included in look-through cap/style/momentum factor exposure.
    - Excluded from constituent stock overlap conclusions (due to rapid momentum churn).
    """
    total_val = sum(float(s.get("current_value") or 0.0) for s in schemes)
    total_inv = sum(float(s.get("invested_value") or 0.0) for s in schemes)
    if total_val <= 0:
        return {
            "total_value_inr": 0.0,
            "total_invested_inr": 0.0,
            "look_through_cap": {"large": 0.0, "mid": 0.0, "small": 0.0, "cash": 0.0},
            "look_through_sectors": [],
            "look_through_stocks": [],
            "direct_vs_mf_crowding": [],
            "pairwise_overlap": [],
            "excluded_from_stock_overlap": [],
            "weighted_aum_cr": 0.0,
            "avg_stock_count": 0.0,
            "max_overlap_pair": None,
        }

    cap_acc = {"large": 0.0, "mid": 0.0, "small": 0.0, "cash": 0.0}
    sector_val: dict[str, float] = {}
    sector_funds: dict[str, set[str]] = {}
    stock_acc: dict[str, dict[str, Any]] = {}
    weighted_aum = 0.0
    weighted_stocks = 0.0
    scheme_maps: list[tuple[str, dict[str, float], dict[str, str]]] = []
    excluded_overlap_funds: list[str] = []

    overlap_eligible_val = 0.0
    for s in schemes:
        sname = s["scheme_name"]
        sval = float(s.get("current_value") or 0.0)
        f_wt = sval / total_val
        weighted_aum += float(s.get("aum_cr") or 0.0) * f_wt
        weighted_stocks += float(s.get("stock_count") or 0.0) * f_wt

        # Cap & style ALWAYS include all active funds (including Capitalmind)
        cs = s.get("cap_split") or {}
        for k in cap_acc:
            cap_acc[k] += float(cs.get(k) or 0.0) * f_wt

        is_excluded_overlap = _is_capitalmind_scheme(sname) or bool(s.get("excluded_from_stock_overlap"))
        if is_excluded_overlap:
            excluded_overlap_funds.append(sname)
        else:
            overlap_eligible_val += sval

        # Point-in-time look-through (sectors, total stock exposure, direct+MF crowding)
        # ALWAYS includes every fund (including Capitalmind), while structural pairwise
        # overlap conclusions exclude Capitalmind due to rapid momentum churn.
        s_map: dict[str, float] = {}
        name_map: dict[str, str] = {}
        for h in s.get("all_holdings") or []:
            w_pct = float(h.get("weight_pct") or 0.0)
            if w_pct <= 0:
                continue
            sec = h.get("sector") or "Other"
            inr_part = sval * (w_pct / 100.0)
            sector_val[sec] = sector_val.get(sec, 0.0) + inr_part
            sector_funds.setdefault(sec, set()).add(sname)

            sk = _normalize_stock_key(h)
            s_map[sk] = s_map.get(sk, 0.0) + w_pct
            name_map[sk] = h["company_name"]

            st_entry = stock_acc.setdefault(
                sk,
                {
                    "company_name": h["company_name"],
                    "sector": sec,
                    "cap_bucket": h.get("cap_bucket") or "small",
                    "mf_value_inr": 0.0,
                    "direct_value_inr": 0.0,
                    "held_by": [],
                },
            )
            st_entry["mf_value_inr"] += inr_part
            st_entry["held_by"].append(f"{sname.split(' - ')[0]} ({w_pct:.1f}%)")

        if not is_excluded_overlap:
            scheme_maps.append((sname, s_map, name_map))

    # Merge India Direct Equity holdings for Direct + MF combined concentration analysis
    direct_by_key: dict[str, dict[str, Any]] = {}
    total_direct_eq_val = 0.0
    for dh in direct_holdings or []:
        if not isinstance(dh, dict):
            continue
        if str(dh.get("region") or "India").strip().lower() == "foreign":
            continue
        dval = float(dh.get("current_value") or 0.0)
        if dval <= 0:
            continue
        total_direct_eq_val += dval
        cname = str(dh.get("company_name") or dh.get("symbol") or "").strip()
        sk = _normalize_stock_key({"company_name": cname})
        d_entry = direct_by_key.setdefault(sk, {"company_name": cname, "value_inr": 0.0})
        d_entry["value_inr"] += dval

    combined_eq_base = total_val + total_direct_eq_val
    direct_vs_mf_crowding: list[dict[str, Any]] = []
    for sk, st_entry in stock_acc.items():
        d_match = direct_by_key.get(sk)
        d_val = d_match["value_inr"] if d_match else 0.0
        st_entry["direct_value_inr"] = d_val
        if d_val > 0:
            direct_vs_mf_crowding.append(
                {
                    "company_name": st_entry["company_name"],
                    "direct_value_inr": round(d_val, 0),
                    "mf_value_inr": round(st_entry["mf_value_inr"], 0),
                    "combined_value_inr": round(d_val + st_entry["mf_value_inr"], 0),
                    "combined_weight_pct": round((d_val + st_entry["mf_value_inr"]) / combined_eq_base * 100.0, 2)
                    if combined_eq_base > 0
                    else 0.0,
                    "held_by_mfs": st_entry["held_by"],
                }
            )
    direct_vs_mf_crowding.sort(key=lambda x: x["combined_value_inr"], reverse=True)

    sec_base = total_val
    look_through_sectors = [
        {
            "sector": sec,
            "value_inr": round(val, 0),
            "weight_pct": round(val / sec_base * 100.0, 2),
            "fund_count": len(sector_funds.get(sec) or ()),
        }
        for sec, val in sorted(sector_val.items(), key=lambda x: x[1], reverse=True)[:10]
    ]

    look_through_stocks = [
        {
            "company_name": item["company_name"],
            "sector": item["sector"],
            "cap_bucket": item["cap_bucket"].title(),
            "combined_value_inr": round(item["mf_value_inr"] + item["direct_value_inr"], 0),
            "combined_weight_pct": round((item["mf_value_inr"] + item["direct_value_inr"]) / combined_eq_base * 100.0, 2)
            if combined_eq_base > 0
            else 0.0,
            "held_by_count": len(item["held_by"]) + (1 if item["direct_value_inr"] > 0 else 0),
            "in_direct_equity": item["direct_value_inr"] > 0,
            "held_by": item["held_by"],
        }
        for item in sorted(
            stock_acc.values(),
            key=lambda x: x["mf_value_inr"] + x["direct_value_inr"],
            reverse=True,
        )[:15]
    ]

    pairwise: list[dict[str, Any]] = []
    for i in range(len(scheme_maps)):
        name_a, map_a, n_a = scheme_maps[i]
        if not map_a:
            continue
        for j in range(i + 1, len(scheme_maps)):
            name_b, map_b, n_b = scheme_maps[j]
            if not map_b:
                continue
            common_keys = set(map_a).intersection(map_b)
            shared_pairs = [(min(map_a[k], map_b[k]), n_a.get(k) or n_b.get(k) or k) for k in common_keys]
            overlap_pct = round(sum(wt for wt, _ in shared_pairs), 1)
            shared_pairs.sort(reverse=True)
            pairwise.append(
                {
                    "fund_a": name_a,
                    "fund_b": name_b,
                    "overlap_pct": overlap_pct,
                    "common_stocks": len(common_keys),
                    "top_common": [nm for _, nm in shared_pairs[:4]],
                }
            )
    pairwise.sort(key=lambda x: x["overlap_pct"], reverse=True)

    return {
        "total_value_inr": round(total_val, 0),
        "total_invested_inr": round(total_inv, 0),
        "total_direct_equity_inr": round(total_direct_eq_val, 0),
        "look_through_cap": {k: round(v, 1) for k, v in cap_acc.items()},
        "look_through_sectors": look_through_sectors,
        "look_through_stocks": look_through_stocks,
        "direct_vs_mf_crowding": direct_vs_mf_crowding[:10],
        "pairwise_overlap": pairwise,
        "excluded_from_stock_overlap": excluded_overlap_funds,
        "weighted_aum_cr": round(weighted_aum, 1),
        "avg_stock_count": round(weighted_stocks, 1),
        "max_overlap_pair": pairwise[0] if pairwise else None,
    }


def compute_snapshot_diff(
    schemes: list[dict[str, Any]],
    prev_snapshots_by_key: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compare current disclosures against stored versioned source snapshots per scheme."""
    fund_diffs: dict[str, dict[str, Any]] = {}
    changed_count = 0
    for cur in schemes:
        sname = cur["scheme_name"]
        skey = sname.upper()
        prv_row = prev_snapshots_by_key.get(skey)
        if not prv_row:
            changed_count += 1
            fund_diffs[sname] = {"has_prior_snapshot": False, "has_new_source_data": True}
            continue
        prv = prv_row.get("metrics") or {}
        same_hash = str(prv_row.get("content_hash") or "") == str(cur.get("content_hash") or "")
        if not same_hash:
            changed_count += 1

        cur_mgrs = {m["name"] for m in (cur.get("managers") or [])}
        prv_mgrs = {m["name"] for m in (prv.get("managers") or [])}
        cur_top10 = {h["company_name"] for h in (cur.get("top_holdings") or [])[:10]}
        prv_top10 = {h["company_name"] for h in (prv.get("top_holdings") or [])[:10]}
        cur_cap = cur.get("cap_split") or {}
        prv_cap = prv.get("cap_split") or {}
        fund_diffs[sname] = {
            "has_prior_snapshot": True,
            "has_new_source_data": not same_hash,
            "prior_doc_date": prv_row.get("doc_date", ""),
            "prior_as_of_date": prv_row.get("portfolio_as_of_date", ""),
            "aum_delta_cr": round(float(cur.get("aum_cr") or 0) - float(prv.get("aum_cr") or 0), 1),
            "stock_count_delta": int(cur.get("stock_count") or 0) - int(prv.get("stock_count") or 0),
            "top10_delta_pct": round(
                float(cur.get("top10_weight_pct") or 0) - float(prv.get("top10_weight_pct") or 0), 1
            ),
            "large_delta_pct": round(float(cur_cap.get("large") or 0) - float(prv_cap.get("large") or 0), 1),
            "mid_delta_pct": round(float(cur_cap.get("mid") or 0) - float(prv_cap.get("mid") or 0), 1),
            "small_delta_pct": round(float(cur_cap.get("small") or 0) - float(prv_cap.get("small") or 0), 1),
            "managers_added": sorted(cur_mgrs - prv_mgrs),
            "managers_removed": sorted(prv_mgrs - cur_mgrs),
            "top10_entries": sorted(cur_top10 - prv_top10)[:5],
            "top10_exits": sorted(prv_top10 - cur_top10)[:5],
        }

    return {
        "changed_schemes_count": changed_count,
        "any_new_documents": changed_count > 0,
        "fund_diffs": fund_diffs,
    }


def _build_deterministic_fund_signals(s: dict[str, Any], fd: dict[str, Any]) -> dict[str, Any]:
    """Compute zero-cost Python structural alerts & exact change facts before calling Gemini."""
    flags: list[str] = []
    aum = float(s.get("aum_cr") or 0.0)
    stk = int(s.get("stock_count") or 0)
    t10 = float(s.get("top10_weight_pct") or 0.0)
    turn = s.get("portfolio_turnover")
    if aum > 0 and aum < 1000.0:
        flags.append(f"Small/New AUM (₹{aum:.0f} Cr — ignore initial high TER as noise)")
    elif aum >= 12000.0:
        flags.append(f"Large AUM scale (₹{aum:,.0f} Cr — monitor agility in mid/small sleeve)")
    if stk >= 100:
        flags.append(f"Extreme tail dilution ({stk} stocks — closet-indexing risk)")
    elif 0 < stk <= 40:
        flags.append(f"High-conviction book ({stk} stocks, Top-10 {t10:.1f}%)")
    if turn is not None:
        try:
            tv = float(turn)
            if tv >= 80.0:
                flags.append(f"Hyperchurn ({tv:.0f}% portfolio turnover)")
        except Exception:
            pass
    if _is_capitalmind_scheme(s["scheme_name"]):
        flags.append("Quant/momentum churn: exclude from static stock overlap; evaluate momentum factor fidelity")

    deltas: list[str] = []
    if not fd or not fd.get("has_prior_snapshot"):
        deltas.append("Baseline snapshot recorded")
    elif not fd.get("has_new_source_data"):
        deltas.append("No change vs prior disclosure snapshot")
    else:
        if fd.get("managers_added") or fd.get("managers_removed"):
            deltas.append(f"Managers +{fd.get('managers_added')} / -{fd.get('managers_removed')}")
        if abs(float(fd.get("large_delta_pct") or 0)) >= 4.0:
            deltas.append(f"Large-cap Δ {fd['large_delta_pct']:+.1f}%")
        if abs(float(fd.get("small_delta_pct") or 0)) >= 4.0:
            deltas.append(f"Small-cap Δ {fd['small_delta_pct']:+.1f}%")
        if abs(int(fd.get("stock_count_delta") or 0)) >= 5:
            deltas.append(f"Stocks Δ {fd['stock_count_delta']:+d}")
        if fd.get("top10_entries"):
            deltas.append("Top-10 new: " + ", ".join(fd["top10_entries"][:3]))
        if fd.get("top10_exits"):
            deltas.append("Top-10 exits: " + ", ".join(fd["top10_exits"][:3]))

    facts_summary = (
        f"Pub: {s.get('doc_date') or 'N/A'} | As-Of: {s.get('portfolio_date') or 'N/A'} | "
        + ("; ".join(deltas) if deltas else "No material numerical deltas")
    )
    return {"structural_flags": flags, "facts_summary": facts_summary, "has_new_data": bool(fd.get("has_new_source_data", True))}


def _compact_schemes_for_prompt(
    schemes: list[dict[str, Any]],
    theses_map: dict[str, dict[str, Any]],
    diff_funds: dict[str, dict[str, Any]],
    include_web: bool = True,
) -> list[dict[str, Any]]:
    """Prepare lean, pre-digested scheme data (no folios/accounts/txns) for Gemini."""
    out: list[dict[str, Any]] = []
    for s in schemes:
        sname = s["scheme_name"]
        fd = diff_funds.get(sname) or {}
        det = _build_deterministic_fund_signals(s, fd)
        thesis = theses_map.get(sname.upper())
        ret = s.get("returns") or {}
        item: dict[str, Any] = {
            "scheme_name": sname,
            "portfolio_weight_pct": s.get("portfolio_weight_pct"),
            "category": s.get("category"),
            "aum_cr": s.get("aum_cr"),
            "ter_interpretation_rule": s.get("ter_note"),
            "portfolio_turnover_pct": s.get("portfolio_turnover"),
            "doc_publication_date": s.get("doc_date"),
            "portfolio_as_of_date": s.get("portfolio_date"),
            "managers": [m.get("name") for m in (s.get("managers") or [])],
            "stock_count": s.get("stock_count"),
            "top10_weight_pct": s.get("top10_weight_pct"),
            "cap_split": s.get("cap_split"),
            "top_sectors": (s.get("top_sectors") or [])[:3],
            "top5_holdings": [
                {"company_name": h.get("company_name"), "weight_pct": h.get("weight_pct")}
                for h in (s.get("top_holdings") or [])[:5]
            ],
            "nav_returns_pct": {k: ret.get(k) for k in ("3m", "6m", "1y", "3y") if ret.get(k) is not None},
            "structural_flags": det["structural_flags"],
            "deterministic_facts_summary": det["facts_summary"],
            "has_new_source_data": det["has_new_data"],
            "approved_or_proposed_thesis": (
                {
                    "status": thesis.get("status"),
                    "role": thesis.get("role"),
                    "expected_alpha": thesis.get("expected_alpha"),
                    "accepted_risks": thesis.get("accepted_risks"),
                    "invalidation_triggers": thesis.get("invalidation_triggers"),
                }
                if thesis
                else None
            ),
        }
        if include_web and s.get("web_intel"):
            wi = s["web_intel"]
            headlines = [
                h.get("title")
                for bucket in ("news_and_commentary", "strategy_articles", "forum_hits")
                for h in (wi.get(bucket) or [])[:2]
                if h.get("title")
            ][:5]
            web_compact: dict[str, Any] = {"recent_headlines": headlines}
            if wi.get("amc_doc_excerpt"):
                web_compact["amc_doc_excerpt"] = wi["amc_doc_excerpt"][:2000]
            item["web_intel"] = web_compact
        out.append(item)
    return out


def _call_gemini_json(
    client: Any,
    model: str,
    system_prompt: str,
    contents: str,
    thinking_budget: int = 1024,
    timeout_ms: int = 45_000,
    phase_label: str = "Step",
    progress_cb: Callable[[str], None] | None = None,
    sticky_state: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Call Gemini with circuit-breaker memory across steps (skips dead 429/503 tiers)."""
    from google.genai import types
    from core.gemini_chat import _is_transient_error

    dead_models: set[str] = sticky_state.setdefault("dead", set()) if sticky_state is not None else set()
    preferred = sticky_state.get("working") if sticky_state is not None else None
    start_model = preferred or model
    candidates = [start_model] + [m for m in BEST_STEWARDSHIP_MODELS if m != start_model]
    order = [m for m in candidates if m not in dead_models] or [BEST_STEWARDSHIP_MODELS[-1]]

    last_exc: Exception | None = None
    for idx, cand in enumerate(order):
        disp = MODEL_DISPLAY_NAMES.get(cand, cand)
        if progress_cb:
            progress_cb(f"{phase_label}: Querying {disp}...")
        try:
            config = types.GenerateContentConfig(
                system_instruction=system_prompt,
                response_mime_type="application/json",
                temperature=0.3,
                thinking_config=types.ThinkingConfig(thinking_budget=thinking_budget),
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
            resp = client.models.generate_content(model=cand, contents=contents, config=config)
        except Exception as exc:
            msg_low = str(exc).lower()
            if "thinking" in msg_low or "400" in msg_low:
                try:
                    config_plain = types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        response_mime_type="application/json",
                        temperature=0.3,
                        http_options=types.HttpOptions(timeout=timeout_ms),
                    )
                    resp = client.models.generate_content(model=cand, contents=contents, config=config_plain)
                except Exception as exc2:
                    exc = exc2
                    msg_low = str(exc2).lower()
            else:
                exc = exc

            if "resp" not in locals():
                is_quota_or_gone = "429" in msg_low or "resource_exhausted" in msg_low or "404" in msg_low
                if is_quota_or_gone:
                    dead_models.add(cand)
                if (_is_transient_error(exc) or is_quota_or_gone) and idx < len(order) - 1:
                    last_exc = exc
                    if not is_quota_or_gone:
                        time.sleep(0.8)
                    continue
                raise

        if sticky_state is not None:
            sticky_state["working"] = cand
        raw_text = (getattr(resp, "text", None) or "").strip()
        if raw_text.startswith("```"):
            raw_text = raw_text.strip("`").lstrip("json").strip()
        parsed = json.loads(raw_text or "{}")
        if isinstance(parsed, list):
            parsed = next((x for x in parsed if isinstance(x, dict)), {})
        return parsed, cand

    raise last_exc or RuntimeError("All Gemini models failed to respond within timeout.")


def _validate_and_normalize_brief(raw_brief: dict[str, Any], expected_schemes: list[str]) -> dict[str, Any]:
    """Validate structured Gemini output and strip forbidden labels."""
    brief = dict(raw_brief or {})
    meta = dict(brief.get("meta_verdict") or {})
    raw_status = str(meta.get("status") or "Watch").strip()
    if raw_status not in ALLOWED_STATUSES:
        low = raw_status.lower()
        if "strong" in low or "stable" in low:
            raw_status = "Stable"
        elif "action" in low or "review" in low:
            raw_status = "Review"
        else:
            raw_status = "Watch"
    meta["status"] = raw_status
    brief["meta_verdict"] = meta

    cleaned_funds: list[dict[str, Any]] = []
    for fv in brief.get("fund_verdicts") or []:
        if not isinstance(fv, dict):
            continue
        st_raw = str(fv.get("status") or "Watch").strip()
        if st_raw not in ALLOWED_STATUSES:
            st_raw = "Review" if "rev" in st_raw.lower() else ("Stable" if "stab" in st_raw.lower() else "Watch")
        fv["status"] = st_raw

        ps_raw = str(fv.get("peer_standing") or "Middle of Pack").strip()
        if ps_raw not in ALLOWED_PEER_STANDINGS:
            low_p = ps_raw.lower()
            if "top" in low_p:
                ps_raw = "Top Quartile"
            elif "above" in low_p or "beat" in low_p or "outperform" in low_p:
                ps_raw = "Above Average"
            elif "lag" in low_p or "bottom" in low_p or "under" in low_p or "path" in low_p:
                ps_raw = "Lagging Category"
            elif "short" in low_p or "new" in low_p or "early" in low_p or "nfo" in low_p:
                ps_raw = "Short Track Record"
            else:
                ps_raw = "Middle of Pack"
        fv["peer_standing"] = ps_raw
        cleaned_funds.append(fv)

    # Ensure every expected scheme appears cleanly
    present = {f.get("scheme_name") for f in cleaned_funds}
    for sname in expected_schemes:
        if sname not in present:
            cleaned_funds.append(
                {
                    "scheme_name": sname,
                    "status": "Insufficient Data",
                    "peer_standing": "Short Track Record",
                    "peer_context": "Insufficient return/disclosure history in this pass.",
                    "no_material_change": False,
                    "role_in_portfolio": "Active Equity Sleeve",
                    "what_changed_facts": "Missing structured review entry from model pass.",
                    "management_commentary": "N/A",
                    "process_and_thesis_check": "Unable to verify in this pass.",
                    "out_of_box_insight": "Re-run with event or quarterly cadence to inspect.",
                    "portfolio_impact": "Unknown",
                    "confidence_and_gaps": "Low confidence due to omitted entry.",
                }
            )
    brief["fund_verdicts"] = cleaned_funds
    return brief


def _fallback_fund_verdict(scheme_item: dict[str, Any], err_msg: str) -> dict[str, Any]:
    """Build deterministic card when every Gemini tier fails temporarily for a single fund."""
    sname = scheme_item["scheme_name"]
    flags = scheme_item.get("structural_flags") or []
    return {
        "scheme_name": sname,
        "status": "Watch" if flags else "Insufficient Data",
        "peer_standing": "Middle of Pack",
        "peer_context": "LLM temporarily unavailable; verify NAV returns against category peers.",
        "no_material_change": not bool(scheme_item.get("has_new_source_data")),
        "role_in_portfolio": str(scheme_item.get("category") or "Active Equity Sleeve"),
        "what_changed_facts": str(scheme_item.get("deterministic_facts_summary") or "Snapshot captured."),
        "management_commentary": "N/A (LLM endpoint throttled during this step).",
        "process_and_thesis_check": "; ".join(flags) if flags else "Deterministic checks only; re-run when quota resets.",
        "out_of_box_insight": flags[0] if flags else "No structural anomaly flagged locally.",
        "portfolio_impact": f"Portfolio weight {scheme_item.get('portfolio_weight_pct', 0):.1f}%.",
        "confidence_and_gaps": f"Deterministic facts verified; AI synthesis skipped ({err_msg[:90]}).",
        "proposed_thesis": {},
    }


def generate_mf_stewardship_brief(
    mf_holdings: list[dict[str, Any]],
    owner_scope: str,
    api_key: str,
    model: str = "gemini-4-hydrogen",
    review_depth: str = "Full Stewardship Review",
    event_note: str = "",
    exclude_noise: bool = True,
    force_refresh: bool = False,
    direct_holdings: list[dict[str, Any]] | None = None,
    db_path: Path | str = DB_PATH,
    save_run: bool = True,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run unified full-depth MF Intelligence (change diffs + event detection + portfolio differentiation)."""
    if not api_key or not api_key.strip():
        raise ValueError("Missing Gemini API key.")

    t_total_start = time.perf_counter()
    disclosures = fetch_mf_deep_disclosures(
        mf_holdings,
        exclude_noise=exclude_noise,
        include_web_intel=True,
        progress_cb=progress_cb,
    )
    schemes = disclosures["schemes"]
    if not schemes:
        raise ValueError("No eligible active Mutual Fund holdings found for this scope.")

    xray = compute_portfolio_xray(schemes, direct_holdings=direct_holdings)
    prev_snapshots = get_latest_mf_source_snapshots(db_path=db_path)
    diff = compute_snapshot_diff(schemes, prev_snapshots)
    theses_map = get_mf_theses(db_path=db_path)

    # Hash check: source-document hashes + portfolio weights + theses + cadence
    input_hash = _sha256_json(
        {
            "owner_scope": owner_scope,
            "review_depth": review_depth,
            "event_note": event_note.strip(),
            "schemes": [(s["scheme_name"], s["portfolio_weight_pct"], s["content_hash"]) for s in schemes],
            "theses": {k: (v.get("status"), v.get("updated_at")) for k, v in theses_map.items()},
        }
    )

    prev_run = get_latest_mf_stewardship_run(owner_scope=owner_scope, db_path=db_path)
    if (
        not force_refresh
        and prev_run
        and (prev_run.get("snapshot") or {}).get("input_hash") == input_hash
        and isinstance(prev_run.get("brief"), dict)
    ):
        cached = prev_run["brief"]
        if progress_cb:
            progress_cb("No new source documents or portfolio changes detected — returning verified brief.")
        return {
            "run_id": prev_run["id"],
            "owner_scope": prev_run["owner_scope"],
            "model_used": prev_run["model_used"],
            "created_at": str(prev_run.get("created_at") or "")[:16].replace("T", " "),
            "review_depth": cached.get("review_depth") or review_depth,
            "event_note": cached.get("event_note") or event_note,
            "timings": {"cache_hit": True, "total_sec": round(time.perf_counter() - t_total_start, 2)},
            "schemes": cached.get("schemes") or [],
            "skipped": disclosures["skipped"],
            "xray": cached.get("xray") or xray,
            "diff": diff,
            "brief": cached.get("brief") or {},
            "nothing_new": True,
        }

    # Persist any new source snapshots per scheme before analysis
    for s in schemes:
        save_mf_source_snapshot(
            scheme_name=s["scheme_name"],
            source_url=s.get("source_url", ""),
            doc_date=s.get("doc_date", ""),
            portfolio_as_of_date=s.get("portfolio_date", ""),
            content_hash=s.get("content_hash", ""),
            metrics={
                "aum_cr": s.get("aum_cr"),
                "stock_count": s.get("stock_count"),
                "top10_weight_pct": s.get("top10_weight_pct"),
                "cap_split": s.get("cap_split"),
                "managers": s.get("managers"),
                "top_holdings": (s.get("top_holdings") or [])[:10],
            },
            db_path=db_path,
        )

    from google import genai

    compact_for_prompt = _compact_schemes_for_prompt(schemes, theses_map, diff["fund_diffs"], include_web=True)
    portfolio_overlap_block = {
        "capitalmind_rule": (
            "Capitalmind Flexi Cap IS INCLUDED in point-in-time look-through (cap split, sector exposure, "
            "direct+MF crowding) and momentum/style analysis, and EXCLUDED only from structural "
            "fund-vs-fund pairwise overlap conclusions due to rapid momentum churn."
        ),
        "look_through_cap": xray["look_through_cap"],
        "excluded_from_stock_overlap": xray["excluded_from_stock_overlap"],
        "top_sectors": xray["look_through_sectors"][:8],
        "top_crowded_stocks_incl_direct": xray["look_through_stocks"][:10],
        "direct_equity_vs_mf_crowding": xray["direct_vs_mf_crowding"][:8],
        "pairwise_mf_overlap_top8": xray["pairwise_overlap"][:8],
    }
    regime_signals = disclosures.get("market_regime_hits") or []
    review_date_str = datetime.now().strftime("%Y-%m-%d")

    system_per_fund = (
        "You are an independent, skeptical Chief Investment Officer auditing ONE Indian mutual fund in an HNI's book.\n\n"
        "STRICT RULES:\n"
        "1. STATUS: Use ONLY ['Stable', 'Watch', 'Review', 'Insufficient Data']. NEVER output Trim, Buy, Sell, Hold, or Add.\n"
        "2. FALSE-ALARM FILTER: If `ter_interpretation_rule == 'early_small_fund_ignore_high_ter'`, NEVER flag high initial TER / NFO expense ratio as a risk. Focus on hyperchurn, tail bloat, cap-curve drift, manager shifts, or process betrayal.\n"
        "3. UNIFIED REVIEW: Highlight new deltas vs `diff_vs_prior_snapshot` (set `no_material_change: true` if unchanged), escalate any material event in disclosures/web news, and test consistency against `approved_or_proposed_thesis` and `market_regime_signals`.\n"
        "4. FACT vs COMMENTARY: Cite `doc_publication_date`, `portfolio_as_of_date`, and `source`. Label AMC/PM views as management commentary.\n"
        "5. DIRECTIONAL CATEGORY STANDING: Set `peer_standing` to one of ['Top Quartile', 'Above Average', 'Middle of Pack', 'Lagging Category', 'Short Track Record'] and explain in `peer_context` whether lag is honest regime headwind or stock-selection drag (never invent exact numeric ranks).\n"
        "6. PROPOSED THESIS: If `approved_or_proposed_thesis` is null or 'proposed', draft a sharp `proposed_thesis` object.\n\n"
        "Return STRICT JSON for THIS SINGLE FUND:\n"
        "{\n"
        '  "scheme_name": "Exact scheme_name from input",\n'
        '  "status": "Stable | Watch | Review | Insufficient Data",\n'
        '  "peer_standing": "Top Quartile | Above Average | Middle of Pack | Lagging Category | Short Track Record",\n'
        '  "peer_context": "1 sharp sentence on directional peer standing (no invented exact ranks)",\n'
        '  "no_material_change": false,\n'
        '  "role_in_portfolio": "Short role label",\n'
        '  "what_changed_facts": "Official facts & old->new deltas with source, doc_date & portfolio_as_of_date",\n'
        '  "management_commentary": "AMC/PM view (explicitly labeled Management view) vs observable portfolio actions",\n'
        '  "process_and_thesis_check": "Is the fund staying true to its process & approved thesis in this regime?",\n'
        '  "out_of_box_insight": "High-signal non-obvious takeaway (zero NFO TER noise)",\n'
        '  "portfolio_impact": "How this affects portfolio diversification or crowding",\n'
        '  "confidence_and_gaps": "Data confidence + explicit stale/missing limitations",\n'
        '  "proposed_thesis": {"role": "", "expected_alpha": "", "accepted_risks": "", "invalidation_triggers": ""}\n'
        "}"
    )

    client = genai.Client(api_key=api_key.strip())
    sticky_state: dict[str, Any] = {"dead": set(), "working": None}
    t_p1_start = time.perf_counter()
    total_funds = len(compact_for_prompt)
    fund_verdicts_draft: list[dict[str, Any]] = []
    model_p1 = model

    for idx, scheme_item in enumerate(compact_for_prompt):
        short_nm = scheme_item["scheme_name"].split(" - ")[0]
        if progress_cb:
            progress_cb(f"Step {idx + 1}/{total_funds + 2}: Auditing {short_nm}...")
        single_payload = {
            "review_date": review_date_str,
            "market_regime_signals": regime_signals[:3],
            "scheme": scheme_item,
        }
        try:
            res_json, used_m = _call_gemini_json(
                client=client,
                model=model,
                system_prompt=system_per_fund,
                contents=json.dumps(_json_safe(single_payload), ensure_ascii=False),
                thinking_budget=1024,
                timeout_ms=45_000 if idx == 0 and sticky_state.get("working") else 30_000,
                phase_label=f"Step {idx + 1}/{total_funds + 2} ({short_nm})",
                progress_cb=progress_cb,
                sticky_state=sticky_state,
            )
            res_json.setdefault("scheme_name", scheme_item["scheme_name"])
            if not res_json.get("what_changed_facts"):
                res_json["what_changed_facts"] = scheme_item.get("deterministic_facts_summary", "")
            model_p1 = used_m
            fund_verdicts_draft.append(res_json)
        except Exception as exc:
            logger.warning("Fund %s fell back to deterministic summary: %s", short_nm, exc)
            fund_verdicts_draft.append(_fallback_fund_verdict(scheme_item, str(exc)))
        if idx < total_funds - 1:
            time.sleep(0.35)

    # Step N+1: Meta-Portfolio Differentiation & Overlap Synthesis
    system_meta = (
        "You are an independent CIO synthesizing the META-PORTFOLIO view across the fund reviews and overlap metrics.\n"
        "RULES:\n"
        "1. STATUS: Use ONLY ['Stable', 'Watch', 'Review', 'Insufficient Data']. NEVER output Trim/Buy/Sell/Hold/Add.\n"
        "2. CAPITALMIND RULE: Include Capitalmind Flexi Cap's momentum/style & point-in-time cap/sector exposure in portfolio style conclusions, and EXCLUDE its stock holdings from fund-vs-fund structural overlap conclusions.\n"
        "3. Distinguish verified stock overlap (including Direct Equity crowding) vs style/factor similarity.\n\n"
        "Return STRICT JSON:\n"
        "{\n"
        '  "headline": "Sharp 1-sentence executive takeaway on consequential decisions",\n'
        '  "meta_verdict": {\n'
        '    "status": "Stable | Watch | Review | Insufficient Data",\n'
        '    "summary": "2-4 sentences on verified changes + overall thesis alignment",\n'
        '    "differentiation_assessment": "Verified stock overlap (excl. Capitalmind) vs style/factor similarity + direct equity crowding",\n'
        '    "key_risks": ["2-4 material, non-obvious risks"],\n'
        '    "monitoring_priorities": ["2-3 concrete monitoring priorities (no Trim/Add/Hold wording)"]\n'
        "  }\n"
        "}"
    )
    meta_payload = {
        "owner_scope": owner_scope,
        "review_date": review_date_str,
        "any_new_source_documents": diff["any_new_documents"],
        "market_regime_signals": regime_signals[:3],
        "portfolio_overlap_and_crowding": portfolio_overlap_block,
        "fund_summaries": [
            {
                "scheme_name": f.get("scheme_name"),
                "status": f.get("status"),
                "peer_standing": f.get("peer_standing"),
                "role_in_portfolio": f.get("role_in_portfolio"),
                "out_of_box_insight": f.get("out_of_box_insight"),
                "portfolio_impact": f.get("portfolio_impact"),
            }
            for f in fund_verdicts_draft
        ],
    }
    try:
        meta_json, model_meta = _call_gemini_json(
            client=client,
            model=model,
            system_prompt=system_meta,
            contents=json.dumps(_json_safe(meta_payload), ensure_ascii=False),
            thinking_budget=1024,
            timeout_ms=45_000,
            phase_label=f"Step {total_funds + 1}/{total_funds + 2} (Meta Synthesis)",
            progress_cb=progress_cb,
            sticky_state=sticky_state,
        )
    except Exception as exc:
        logger.warning("Meta synthesis fallback: %s", exc)
        meta_json = {
            "headline": f"Reviewed {total_funds} active funds deterministically (Gemini throttled on meta synthesis).",
            "meta_verdict": {
                "status": "Watch",
                "summary": "Deterministic look-through and snapshot diffs computed cleanly; LLM synthesis throttled.",
                "differentiation_assessment": "Capitalmind included in look-through cap/sector/crowding and excluded from pairwise overlap.",
                "key_risks": [s for f in compact_for_prompt for s in (f.get("structural_flags") or [])[:1]][:4],
                "monitoring_priorities": ["Re-run when API demand spikes subside for full commentary synthesis."],
            },
        }
        model_meta = model_p1

    draft_json = {
        "headline": meta_json.get("headline") or "MF Intelligence Brief",
        "meta_verdict": meta_json.get("meta_verdict") or {},
        "fund_verdicts": fund_verdicts_draft,
    }
    t_p1 = round(time.perf_counter() - t_p1_start, 2)

    # Step N+2: Skeptical CIO Self-Audit (45s bounded)
    t_p2_start = time.perf_counter()
    system_pass2 = (
        "You are an adversarial Senior Investment Reviewer auditing a draft Mutual Fund Intelligence report.\n"
        "Refine the draft JSON IN PLACE:\n"
        "1. DELETE any false alarms about high initial Expense Ratio / TER on small or new NFO funds (`ter_interpretation_rule == 'early_small_fund_ignore_high_ter'`).\n"
        "2. REMOVE any Buy/Sell/Trim/Add/Hold trade recommendations; ensure `status` is strictly in ['Stable', 'Watch', 'Review', 'Insufficient Data'].\n"
        "3. VERIFY the Capitalmind rule: Capitalmind Flexi Cap is included in point-in-time look-through & momentum style, and excluded from structural fund-vs-fund stock overlap.\n"
        "4. ELIMINATE generic textbook filler; keep `peer_standing` directional with zero invented exact ranks.\n"
        "Return ONLY the refined STRICT JSON matching the exact same schema."
    )
    critic_payload = {
        "draft_brief": draft_json,
        "ter_rules": {s["scheme_name"]: s["ter_interpretation_rule"] for s in compact_for_prompt},
    }
    try:
        refined_json, model_p2 = _call_gemini_json(
            client=client,
            model=model,
            system_prompt=system_pass2,
            contents=json.dumps(_json_safe(critic_payload), ensure_ascii=False),
            thinking_budget=512,
            timeout_ms=45_000,
            phase_label=f"Step {total_funds + 2}/{total_funds + 2} (Self-Audit)",
            progress_cb=progress_cb,
            sticky_state=sticky_state,
        )
        final_brief_raw = refined_json if refined_json.get("fund_verdicts") else draft_json
        used_model = model_p2
    except Exception as exc:
        logger.warning("Critic self-audit fallback to assembled draft: %s", exc)
        final_brief_raw = draft_json
        used_model = model_meta or model_p1
    t_p2 = round(time.perf_counter() - t_p2_start, 2)

    validated_brief = _validate_and_normalize_brief(
        final_brief_raw, expected_schemes=[s["scheme_name"] for s in schemes]
    )

    # Save proposed theses (never overwrites user-approved theses)
    for fv in validated_brief.get("fund_verdicts") or []:
        pt = fv.get("proposed_thesis")
        sname = str(fv.get("scheme_name") or "").strip()
        if sname and isinstance(pt, dict) and any(str(pt.get(k) or "").strip() for k in ("role", "expected_alpha")):
            upsert_mf_thesis(
                scheme_name=sname,
                role=str(pt.get("role") or fv.get("role_in_portfolio") or ""),
                expected_alpha=str(pt.get("expected_alpha") or ""),
                accepted_risks=str(pt.get("accepted_risks") or ""),
                invalidation_triggers=str(pt.get("invalidation_triggers") or ""),
                status="proposed",
                only_if_unapproved=True,
                db_path=db_path,
            )

    timings = {
        **(disclosures.get("timings") or {}),
        "llm_draft_sec": t_p1,
        "llm_critic_sec": t_p2,
        "total_sec": round(time.perf_counter() - t_total_start, 2),
    }

    compact_to_store = _compact_schemes_for_prompt(schemes, theses_map, diff["fund_diffs"], include_web=False)
    snapshot_to_save = {
        "input_hash": input_hash,
        "schemes": compact_to_store,
        "skipped": disclosures["skipped"],
    }

    run_id = 0
    if save_run:
        run_id = save_mf_stewardship_run(
            owner_scope=owner_scope,
            model_used=used_model,
            headline=str(validated_brief.get("headline") or "MF Intelligence Brief"),
            snapshot_data=snapshot_to_save,
            brief_data={
                "review_depth": review_depth,
                "event_note": event_note.strip(),
                "brief": validated_brief,
                "xray": xray,
                "diff": diff,
                "schemes": compact_to_store,
                "timings": timings,
            },
            db_path=db_path,
        )

    return {
        "run_id": run_id,
        "owner_scope": owner_scope,
        "model_used": used_model,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "review_depth": review_depth,
        "event_note": event_note.strip(),
        "timings": timings,
        "schemes": compact_to_store,
        "skipped": disclosures["skipped"],
        "xray": xray,
        "diff": diff,
        "brief": validated_brief,
        "nothing_new": False,
    }


def start_stewardship_job(
    owner_scope: str,
    mf_holdings: list[dict[str, Any]],
    api_key: str,
    model: str = "gemini-4-hydrogen",
    review_depth: str = "Full Stewardship Review",
    event_note: str = "",
    exclude_noise: bool = True,
    force_refresh: bool = False,
    direct_holdings: list[dict[str, Any]] | None = None,
    db_path: Path | str = DB_PATH,
) -> dict[str, Any]:
    """Launch 2-pass MF Intelligence generation in a non-blocking background thread."""
    job_key = (owner_scope.strip(), str(db_path))
    with _JOB_LOCK:
        existing = _ACTIVE_JOBS.get(job_key)
        if existing and existing.get("running"):
            return dict(existing)
        state: dict[str, Any] = {
            "running": True,
            "step": "Queued background MF Intelligence run...",
            "started_at": time.perf_counter(),
            "error": None,
            "report": None,
        }
        _ACTIVE_JOBS[job_key] = state

    def _progress(msg: str) -> None:
        with _JOB_LOCK:
            if job_key in _ACTIVE_JOBS:
                _ACTIVE_JOBS[job_key]["step"] = msg

    def _worker() -> None:
        try:
            rep = generate_mf_stewardship_brief(
                mf_holdings=mf_holdings,
                owner_scope=owner_scope,
                api_key=api_key,
                model=model,
                review_depth=review_depth,
                event_note=event_note,
                exclude_noise=exclude_noise,
                force_refresh=force_refresh,
                direct_holdings=direct_holdings,
                db_path=db_path,
                save_run=True,
                progress_cb=_progress,
            )
            with _JOB_LOCK:
                _ACTIVE_JOBS[job_key]["report"] = rep
                _ACTIVE_JOBS[job_key]["step"] = "Completed"
                _ACTIVE_JOBS[job_key]["running"] = False
        except Exception as exc:
            logger.exception("Background stewardship job failed")
            with _JOB_LOCK:
                _ACTIVE_JOBS[job_key]["error"] = str(exc)
                _ACTIVE_JOBS[job_key]["running"] = False

    threading.Thread(target=_worker, daemon=True).start()
    return dict(state)


def get_stewardship_job_status(
    owner_scope: str,
    db_path: Path | str = DB_PATH,
) -> dict[str, Any]:
    """Return current non-blocking background job state for this owner scope."""
    job_key = (owner_scope.strip(), str(db_path))
    with _JOB_LOCK:
        job = _ACTIVE_JOBS.get(job_key)
        if not job:
            return {"running": False, "step": "", "elapsed_sec": 0.0, "error": None, "report": None}
        out = dict(job)
        out["elapsed_sec"] = round(time.perf_counter() - float(job.get("started_at") or time.perf_counter()), 1)
        return out


def format_brief_markdown(report: dict[str, Any]) -> str:
    """Render a clean downloadable & chat-ready Markdown executive brief."""
    brief = report.get("brief") or {}
    meta = brief.get("meta_verdict") or {}
    xray = report.get("xray") or {}
    cap = xray.get("look_through_cap") or {}

    lines = [
        f"# MF Intelligence — {report.get('review_depth', 'Monthly Change Review')} ({report.get('owner_scope', 'Combined')})",
        f"*Reviewed: {report.get('created_at', '')}*",
        "",
        f"## {brief.get('headline', 'Executive Summary')}",
        f"**Status:** `{meta.get('status', 'Watch')}` · "
        f"**Look-Through Cap:** `L {cap.get('large', 0)}% / M {cap.get('mid', 0)}% / S {cap.get('small', 0)}% / Cash {cap.get('cash', 0)}%`",
        "",
        meta.get("summary", ""),
        "",
        f"**Portfolio Differentiation:** {meta.get('differentiation_assessment', '')}",
        "",
        "### Material Risks & Crowding",
        *[f"- {r}" for r in (meta.get("key_risks") or [])],
        "",
        "### Monitoring Priorities",
        *[f"- {a}" for a in (meta.get("monitoring_priorities") or [])],
        "",
        "---",
        "## Fund-by-Fund Review",
    ]
    for fv in brief.get("fund_verdicts") or []:
        lines.extend(
            [
                f"### {fv.get('scheme_name', '')} — `{fv.get('status', 'Watch')}` · `{fv.get('peer_standing', 'Middle of Pack')}` ({fv.get('role_in_portfolio', '')})",
                f"- **Category Standing:** {fv.get('peer_standing', '')} — {fv.get('peer_context', '')}",
                f"- **What Changed (Facts):** {fv.get('what_changed_facts', '')}",
                f"- **Management Commentary (AMC View):** {fv.get('management_commentary', '')}",
                f"- **Process & Thesis Check:** {fv.get('process_and_thesis_check', '')}",
                f"- **Key Insight:** {fv.get('out_of_box_insight', '')}",
                f"- **Portfolio Impact & Confidence:** {fv.get('portfolio_impact', '')} ({fv.get('confidence_and_gaps', '')})",
                "",
            ]
        )
    return "\n".join(lines).strip()


def _summarize_direct_equity_context(direct_holdings: list[dict[str, Any]] | None) -> str:
    """Return a concise macro summary of direct equity exposure (no stock trivia)."""
    india_val = 0.0
    india_cnt = 0
    foreign_val = 0.0
    for dh in direct_holdings or []:
        if not isinstance(dh, dict):
            continue
        val = float(dh.get("current_value") or 0.0)
        if val <= 0:
            continue
        if str(dh.get("region") or "India").strip().lower() == "foreign":
            foreign_val += val
        else:
            india_val += val
            india_cnt += 1
    parts: list[str] = []
    if india_val > 0:
        parts.append(f"India Direct Equities: `₹{india_val / 1e7:.2f} Cr` across `{india_cnt}` stocks")
    if foreign_val > 0:
        parts.append(f"Foreign Equities/ETFs: `₹{foreign_val / 1e7:.2f} Cr`")
    return " · ".join(parts) if parts else "None recorded in this scope"


def build_mf_intelligence_prompt_packet(
    mf_holdings: list[dict[str, Any]],
    owner_scope: str,
    direct_holdings: list[dict[str, Any]] | None = None,
    exclude_noise: bool = True,
    save_snapshots: bool = True,
    db_path: Path | str = DB_PATH,
) -> dict[str, Any]:
    """Build a razor-sharp, forest-not-trees CIO Super-Prompt in ~1-2 seconds."""
    t0 = time.perf_counter()
    disclosures = fetch_mf_deep_disclosures(
        mf_holdings,
        exclude_noise=exclude_noise,
        include_web_intel=True,
    )
    schemes = disclosures["schemes"]
    if not schemes:
        raise ValueError("No eligible active Mutual Fund holdings found for this scope.")

    xray = compute_portfolio_xray(schemes, direct_holdings=direct_holdings)
    prev_snapshots = get_latest_mf_source_snapshots(db_path=db_path)
    diff = compute_snapshot_diff(schemes, prev_snapshots)
    theses_map = get_mf_theses(db_path=db_path)

    if save_snapshots:
        for s in schemes:
            save_mf_source_snapshot(
                scheme_name=s["scheme_name"],
                source_url=s.get("source_url", ""),
                doc_date=s.get("doc_date", ""),
                portfolio_as_of_date=s.get("portfolio_date", ""),
                content_hash=s.get("content_hash", ""),
                metrics={
                    "aum_cr": s.get("aum_cr"),
                    "stock_count": s.get("stock_count"),
                    "top10_weight_pct": s.get("top10_weight_pct"),
                    "cap_split": s.get("cap_split"),
                    "managers": s.get("managers"),
                    "top_holdings": (s.get("top_holdings") or [])[:10],
                },
                db_path=db_path,
            )

    cap = xray.get("look_through_cap") or {}
    diff_funds = diff.get("fund_diffs") or {}
    review_dt = datetime.now().strftime("%Y-%m-%d")
    last_checked_at = max(
        (str(v.get("retrieved_at") or "") for v in prev_snapshots.values()),
        default="",
    )[:16].replace("T", " ")

    mf_total_cr = float(xray.get("total_value_inr") or 0.0) / 1e7
    major_stock_outliers = [
        st for st in (xray.get("look_through_stocks") or [])
        if float(st.get("combined_weight_pct") or 0.0) >= 5.0
    ]
    meaningful_overlaps = [
        p for p in (xray.get("pairwise_overlap") or [])[:5]
        if float(p.get("overlap_pct") or 0.0) >= 15.0
    ]

    lines: list[str] = [
        f"# CIO PORTFOLIO PULSE — INDIAN ACTIVE EQUITY MFs ({owner_scope} · {review_dt})",
        "",
        "## HOW TO THINK & RESPOND (READ FIRST — FOREST, NOT TREES)",
        "Act as an opinionated, senior CIO reviewing my Indian mutual fund book. **Assume I already know every fund house's baseline philosophy** (Old Bridge's value cycle, Helios's elimination investing, Capitalmind's quant momentum, Unifi/Carnelian/Invesco/TRUSTMF styles).",
        "",
        "### STRICT RULES:",
        "1. **NO Philosophy Lectures & NO Stock-Picking Trivia:** Do NOT explain what a fund believes in or dissect a random 5–6% single stock holding (e.g. HDFC Bank in a flexicap). Focus strictly on **behavioral shifts, regime fit, hidden portfolio risk, and real red flags**.",
        "2. **What Are They Actually DOING (Use Live Web Search):** Search the live web for each fund's **latest AMC monthly factsheet commentary, manager interviews, and ValuePickr/investor forum critiques**. Tell me what the manager is *saying vs. actually doing* with cap allocation, cash, churn, or concentration. Separate **Verified Facts** from **Management View** and your **CIO Judgment**.",
        "3. **Spotlight Only What Matters (80/20 Rule):** For healthy funds where nothing broke or shifted, give **1 crisp confirmation line (`Stable`)**. Spend 80% of your depth on the **2–3 funds with real signal**: cap-curve drift, hyperchurn (`>=80%` turnover), tail bloat (`100+` stocks closet-indexing), AUM capacity walls, manager changes, or commentary/action contradictions.",
        "4. **Ignore Early/Small-Fund TER Noise:** If a fund is `< ₹1,000 Cr` AUM (e.g. NFO-era TER), NEVER flag high initial expense ratio as a risk — it normalizes with scale.",
        "5. **Status Labels Only (NO Buy/Sell/Trim/Hold/Add):** Classify strictly as `Stable`, `Watch`, `Review`, or `Insufficient Data` (I rebalance annually, never monthly). Never invent composite scores.",
        "6. **Directional Peer Standing:** State directionally where each fund stands vs category peers (`Top Quartile`, `Above Average`, `Middle of Pack`, `Lagging Category`, or `Short Track Record`) + date window + benchmark context, clarifying whether lag is honest regime pain or stock-selection drag (no invented exact ranks).",
        "7. **Capitalmind Rule:** Include **Capitalmind Flexi Cap** in **point-in-time Look-Through** (cap split, sectors, momentum/style exposure) and **EXCLUDE** its stocks from structural fund-vs-fund overlap conclusions.",
        "8. **Length & Tone Budget:** **450–750 words total.** Sharp CIO memo — every sentence must add insight, never repeat the data below.",
        "",
        "---",
        "## PORTFOLIO MACRO CONTEXT",
        f"- **Active MF Sleeve:** `{len(schemes)}` funds totaling `₹{mf_total_cr:.2f} Cr` *(excluded {len(disclosures['skipped'])} liquid/index/<₹2L positions)*",
        f"- **Rest of Equity Book:** {_summarize_direct_equity_context(direct_holdings)}",
        f"- **Disclosures vs Prior Snapshot:** {'Updated (' + str(diff['changed_schemes_count']) + ' scheme(s) changed)' if diff['any_new_documents'] else 'No new documents since last check' + (f' ({last_checked_at})' if last_checked_at else '')}",
        f"- **MF Point-in-Time Look-Through Cap (incl. Capitalmind):** `Large {cap.get('large', 0):.1f}% · Mid {cap.get('mid', 0):.1f}% · Small {cap.get('small', 0):.1f}% · Cash {cap.get('cash', 0):.1f}%`",
        "- **Top MF Sectors (incl. Capitalmind):** " + ", ".join(
            f"{sec['sector']} `{sec['weight_pct']:.1f}%`" for sec in (xray.get("look_through_sectors") or [])[:5]
        ),
        "- **Structural Overlap >=15% (Excl. Capitalmind):** " + (
            " · ".join(
                f"{p['fund_a'].split(' - ')[0]} × {p['fund_b'].split(' - ')[0]} `{p['overlap_pct']:.1f}%`"
                for p in meaningful_overlaps
            )
            if meaningful_overlaps
            else "None >=15% (or constituent data incomplete where `stock_count == 0`)"
        ),
    ]

    if major_stock_outliers:
        lines.append(
            "- **Single-Stock Concentration >=5% Across Combined Equity+MF Book:** "
            + ", ".join(f"{st['company_name']} `{st['combined_weight_pct']:.1f}%`" for st in major_stock_outliers[:5])
        )

    regime_titles = [h.get("title", "") for h in (disclosures.get("market_regime_hits") or [])[:3] if h.get("title")]
    if regime_titles:
        lines.append("- **Market Backdrop Leads:** " + " | ".join(regime_titles))

    lines.extend(["", "---", "## ACTIVE FUNDS (BEHAVIORAL SNAPSHOT)"])

    for idx, s in enumerate(schemes, 1):
        sname = s["scheme_name"]
        fd = diff_funds.get(sname) or {}
        det = _build_deterministic_fund_signals(s, fd)
        cs = s.get("cap_split") or {}
        ret = s.get("returns") or {}
        mgrs = ", ".join(
            f"{m.get('name')} ({m.get('since')[:7]})" if m.get("since") else m.get("name", "")
            for m in (s.get("managers") or [])
        ) or "N/A"
        sectors_str = ", ".join(
            f"{sec.get('sector')} {sec.get('weight_pct')}%" for sec in (s.get("top_sectors") or [])[:3]
        ) or "N/A"

        ret_parts = [
            f"{lbl} {ret.get(k)}%"
            for k, lbl in (("6m", "6M"), ("1y", "1Y"), ("3y", "3Y"))
            if ret.get(k) is not None
        ]
        ret_str = " · ".join(ret_parts) if ret_parts else "Short history"
        turn = s.get("portfolio_turnover")
        turn_str = f" · Turnover `{turn}%`" if turn is not None else ""
        ter_tag = " *(small AUM: ignore high TER)*" if s.get("ter_note") == "early_small_fund_ignore_high_ter" else ""

        wi = s.get("web_intel") or {}
        headlines = [
            h.get("title", "")
            for bucket in ("news_and_commentary", "strategy_articles", "forum_hits")
            for h in (wi.get(bucket) or [])[:2]
            if h.get("title")
        ][:3]

        lines.extend(
            [
                f"### {idx}. {sname} — `{s.get('portfolio_weight_pct', 0):.1f}%` weight",
                f"- **Dials:** `AUM ₹{s.get('aum_cr', 0):,.0f} Cr`{ter_tag} · `{s.get('stock_count', 0)}` stocks (Top-10 `{s.get('top10_weight_pct', 0):.1f}%`){turn_str} · `L/M/S/Cash: {cs.get('large', 0):.0f}/{cs.get('mid', 0):.0f}/{cs.get('small', 0):.0f}/{cs.get('cash', 0):.0f}%` · **Top Sectors:** {sectors_str}",
                f"- **Track & Diff:** **NAV:** `{ret_str}` · **Mgr:** {mgrs} · **Pub/As-Of:** `{s.get('doc_date') or 'N/A'}` / `{s.get('portfolio_date') or 'N/A'}` · **Diff:** {det['facts_summary']}"
                + (f" · **Signals:** {', '.join(det['structural_flags'])}" if det["structural_flags"] else ""),
            ]
        )
        thesis = theses_map.get(sname.upper())
        if thesis and str(thesis.get("status") or "").lower() == "approved":
            lines.append(
                f"- **My Approved Checkpoints:** Role={thesis.get('role', '')} | Watch-outs={thesis.get('invalidation_triggers', '')}"
            )
        if headlines:
            lines.append("- **News/Commentary Leads:** " + " ; ".join(headlines))
        lines.append("")

    lines.extend(
        [
            "---",
            "## DELIVER EXACTLY THIS 3-PART EXECUTIVE MEMO (450–750 WORDS TOTAL)",
            "1. **The Forest (Big Picture — 3–4 bullets):** What macro/factor/cap-curve bet is my combined book unknowingly making right now? Are these managers genuinely differentiated or crowding the same factor? What is my single biggest blind spot?",
            "2. **What Managers Are Actually Doing & Major Risks (Fund-by-Fund Pulse):** For 100% healthy/unchanged funds give 1 crisp line (`Stable` + peer standing). For the 2–3 funds showing drift, high churn, AUM/tail bloat, lag, or commentary pivots: give `Status` · `Directional Peer Standing` · `What they are actually doing vs. saying (from live web)` · `Major Risk / Confidence Note`.",
            "3. **Pre-Mortem (2 bullets):** Assuming my MF sleeve underperforms Nifty 500 over the next 12 months, what are the 2 most likely reasons why?",
        ]
    )

    prompt_text = "\n".join(lines).strip()
    elapsed_sec = round(time.perf_counter() - t0, 2)
    return {
        "prompt_text": prompt_text,
        "char_count": len(prompt_text),
        "approx_tokens": max(1, len(prompt_text) // 4),
        "elapsed_sec": elapsed_sec,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "owner_scope": owner_scope,
        "schemes": schemes,
        "skipped": disclosures["skipped"],
        "xray": xray,
        "diff": diff,
    }
