"""Mutual Fund Intelligence & Frontier Super-Prompt engine.

Combines:
1. Live Groww AMC scheme disclosures (AUM, managers & tenure, turnover,
   returns, and full stock holdings) + Google News RSS commentary leads,
   cached in memory for 15 minutes (`_CACHE`) so owner/filter toggles are instant.
2. Point-in-time Look-Through (Large/Mid/Small/Cash, sectors, Direct+MF crowding)
   across all active funds, while excluding rapid-churn momentum schemes
   (Capitalmind & >=100% turnover funds like TRUSTMF) from static pairwise overlap.
3. Versioned per-scheme source snapshots (`mf_source_snapshots`) with SHA-256
   content hashing and editable Fund Theses (`mf_theses`).
4. Forest-not-trees CIO Super-Prompt builder (`build_mf_intelligence_prompt_packet`)
   for ChatGPT / Claude / Gemini Web Apps.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import DB_PATH
from core.db import (
    get_latest_mf_source_snapshots,
    get_mf_theses,
    save_mf_source_snapshots_batch,
)
from core.market_data import (
    _CACHE,
    _fetch_bulk_nse_cap_universe,
    _get_http_session,
    _strip_futures_company_name,
)

logger = logging.getLogger(__name__)

_NOISE_SCHEME_MARKERS = ("liquid", "overnight", "money market", "arbitrage", "nasdaq", "nifty 50 index")
_HYPERCHURN_TURNOVER_THRESHOLD = 100.0


def _sha256_json(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_capitalmind_scheme(scheme_name: str) -> bool:
    low = scheme_name.lower()
    return "capitalmind" in low or "capital mind" in low


def _is_rapid_churn_scheme(scheme: dict[str, Any]) -> bool:
    """Return True for quant/high-velocity momentum funds whose stock list changes too fast for static overlap."""
    if _is_capitalmind_scheme(str(scheme.get("scheme_name") or "")) or bool(scheme.get("excluded_from_stock_overlap")):
        return True
    turn = scheme.get("portfolio_turnover")
    try:
        return turn is not None and float(turn) >= _HYPERCHURN_TURNOVER_THRESHOLD
    except (TypeError, ValueError):
        return False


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
    """Fetch full Groww scheme payload + canonical source URL (15-min TTL cached)."""
    cache_key = ("groww_scheme_deep", scheme_name.upper(), amfi_code)
    hit, cached = _CACHE.get(cache_key)
    if hit and isinstance(cached, tuple):
        return cached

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
                try:
                    r_d = sess.get(url, headers=headers, timeout=8)
                    if r_d.status_code != 200:
                        continue
                    d = r_d.json()
                except Exception:
                    continue
                if not isinstance(d, dict) or not (d.get("holdings") or d.get("aum")):
                    continue
                if amfi_code and str(d.get("scheme_code") or "").strip() == amfi_code:
                    out = (d, url)
                    _CACHE.set(cache_key, out)
                    return out
                if fallback is None:
                    fallback = (d, url)
            if fallback is not None:
                _CACHE.set(cache_key, fallback)
                return fallback
        except Exception as exc:
            logger.debug("Groww scheme detail fetch failed for %s: %s", scheme_name, exc)
    return {}, ""


def _news_rss_snippets(sess: Any, query: str, max_results: int = 4) -> list[dict[str, str]]:
    """Fetch fresh Indian financial news, AMC commentary & fund articles via Google News RSS (15-min cached)."""
    cache_key = ("gnews_rss", query.lower(), max_results)
    hit, cached = _CACHE.get(cache_key)
    if hit and isinstance(cached, list):
        return cached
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
        _CACHE.set(cache_key, out)
        return out
    except Exception as exc:
        logger.debug("Google News RSS fetch failed for %s: %s", query, exc)
        return []


def _fetch_fund_web_intelligence(
    sess: Any,
    scheme_name: str,
    manager_names: list[str],
) -> dict[str, Any]:
    """Fetch recent news, commentary & strategy headlines for a fund."""
    base_name = re.sub(r"\s*[-–]\s*(Direct|Regular|Growth|Option|Plan).*$", "", scheme_name, flags=re.I).strip()
    mgr_hint = manager_names[0] if manager_names else ""
    q_commentary = f"{base_name} OR {mgr_hint}".strip() if mgr_hint else base_name
    q_strategy = f"{base_name} factsheet OR commentary OR portfolio"
    return {
        "news_and_commentary": _news_rss_snippets(sess, q_commentary, max_results=3),
        "strategy_articles": _news_rss_snippets(sess, q_strategy, max_results=2),
    }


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
        is_foreign_like = bool(re.search(r"\b(inc|corp|plc|adr|alphabet|microsoft|meta|amazon|apple|nvidia)\b", clean_name))
        if not by_sid and not by_name:
            bucket = "other"
        else:
            bucket = by_sid.get(sid) or by_name.get(clean_name)
            if bucket is None:
                bucket = "cash" if (is_foreign_like or "futures" in cname.lower() or not sid) else "small"
        if bucket != "other":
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

    cap_lookup_ok = bool(by_sid or by_name)
    return {
        "stock_count": len(eq_rows),
        "top10_weight_pct": top10_weight,
        "cap_split": cap_split if cap_lookup_ok else {},
        "cap_lookup_ok": cap_lookup_ok,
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
) -> dict[str, Any]:
    """Fetch live AMC disclosures + parallel commentary headlines with source hashes."""
    positions, skipped = _aggregate_user_mf_positions(
        mf_holdings, exclude_noise=exclude_noise, min_value_inr=min_value_inr
    )
    if not positions:
        return {"schemes": [], "skipped": skipped, "market_regime_hits": [], "timings": {}}

    headers = {"User-Agent": "Mozilla/5.0"}

    t0 = time.perf_counter()
    universe: dict[str, Any] = {}
    payloads: dict[str, tuple[dict[str, Any], str]] = {}
    pool = ThreadPoolExecutor(max_workers=10)
    timed_out = False
    try:
        uni_fut = pool.submit(lambda: _fetch_bulk_nse_cap_universe(_get_http_session(), headers))
        scheme_futs = {
            p["scheme_name"]: pool.submit(
                lambda sn=p["scheme_name"], ac=p["amfi_code"]: _fetch_single_groww_scheme(_get_http_session(), headers, sn, ac)
            )
            for p in positions
        }
        regime_fut = (
            pool.submit(lambda: _news_rss_snippets(_get_http_session(), "India equity market regime momentum smallcap midcap outlook", 4))
            if include_web_intel
            else None
        )
        try:
            universe = uni_fut.result(timeout=10) or {}
        except TimeoutError as exc:
            timed_out = True
            logger.debug("Bulk NSE universe fetch timed out: %s", exc)
        except Exception as exc:
            logger.debug("Bulk NSE universe fetch failed: %s", exc)
        for sname, fut in scheme_futs.items():
            try:
                payloads[sname] = fut.result(timeout=12) or ({}, "")
            except TimeoutError:
                timed_out = True
                payloads[sname] = ({}, "")
            except Exception:
                payloads[sname] = ({}, "")
        try:
            market_regime_hits = regime_fut.result(timeout=10) if regime_fut else []
        except TimeoutError as exc:
            timed_out = True
            logger.debug("Market regime RSS fetch timed out: %s", exc)
            market_regime_hits = []
        except Exception as exc:
            logger.debug("Market regime RSS fetch failed: %s", exc)
            market_regime_hits = []
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)
    t_disclosures = round(time.perf_counter() - t0, 2)

    t1 = time.perf_counter()
    web_intel_map: dict[str, dict[str, Any]] = {}
    if include_web_intel:
        wpool = ThreadPoolExecutor(max_workers=8)
        w_timed_out = False
        try:
            intel_futs = {
                p["scheme_name"]: wpool.submit(
                    lambda sn=p["scheme_name"], mgrs=[m["name"] for m in _extract_managers((payloads.get(p["scheme_name"]) or ({}, ""))[0])]: _fetch_fund_web_intelligence(
                        _get_http_session(), sn, mgrs
                    )
                )
                for p in positions
            }
            for sname, fut in intel_futs.items():
                try:
                    web_intel_map[sname] = fut.result(timeout=12) or {}
                except TimeoutError:
                    w_timed_out = True
                    web_intel_map[sname] = {}
                except Exception:
                    web_intel_map[sname] = {}
        finally:
            wpool.shutdown(wait=not w_timed_out, cancel_futures=w_timed_out)
    t_web = round(time.perf_counter() - t1, 2)

    retrieved_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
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
        ter = payload.get("expense_ratio")
        ter_note = "early_small_fund_ignore_high_ter" if aum_cr > 0 and aum_cr < 1000.0 else "established_scale"

        hash_basis = {
            "portfolio_date": port_date,
            "aum_cr": aum_cr,
            "managers": managers,
            "turnover": payload.get("portfolio_turnover"),
            "cap_split": parsed_h["cap_split"],
            "top_holdings": [(h["stock_key"], h["weight_pct"]) for h in (parsed_h["all_holdings"] or [])[:25]],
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
    """Compute point-in-time Look-Through (all funds) & structural overlap (excl. rapid-churn funds)."""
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

    for s in schemes:
        sname = s["scheme_name"]
        sval = float(s.get("current_value") or 0.0)
        f_wt = sval / total_val
        weighted_aum += float(s.get("aum_cr") or 0.0) * f_wt
        weighted_stocks += float(s.get("stock_count") or 0.0) * f_wt

        cs = s.get("cap_split") or {}
        for k in cap_acc:
            cap_acc[k] += float(cs.get(k) or 0.0) * f_wt

        is_rapid_churn = _is_rapid_churn_scheme(s)
        if is_rapid_churn:
            excluded_overlap_funds.append(sname)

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

        if not is_rapid_churn:
            scheme_maps.append((sname, s_map, name_map))

    direct_by_key: dict[str, dict[str, Any]] = {}
    total_direct_eq_val = 0.0
    for dh in direct_holdings or []:
        if not isinstance(dh, dict):
            continue
        if str(dh.get("asset_class") or "EQUITY").strip().upper() != "EQUITY":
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

    look_through_sectors = [
        {
            "sector": sec,
            "value_inr": round(val, 0),
            "weight_pct": round(val / total_val * 100.0, 2),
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
        # Guard against corrupt prior snapshots where NSE cap lookup failed (0/0/99+ small-cap fallback)
        prv_cap_valid = not (
            float(prv_cap.get("large") or 0) == 0.0
            and float(prv_cap.get("mid") or 0) == 0.0
            and float(prv_cap.get("small") or 0) >= 80.0
        )
        cur_cap_valid = not (
            float(cur_cap.get("large") or 0) == 0.0
            and float(cur_cap.get("mid") or 0) == 0.0
            and float(cur_cap.get("small") or 0) >= 80.0
        )
        cap_diff_ok = prv_cap_valid and cur_cap_valid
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
            "large_delta_pct": round(float(cur_cap.get("large") or 0) - float(prv_cap.get("large") or 0), 1) if cap_diff_ok else 0.0,
            "mid_delta_pct": round(float(cur_cap.get("mid") or 0) - float(prv_cap.get("mid") or 0), 1) if cap_diff_ok else 0.0,
            "small_delta_pct": round(float(cur_cap.get("small") or 0) - float(prv_cap.get("small") or 0), 1) if cap_diff_ok else 0.0,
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
    """Compute zero-cost Python structural alerts & exact change facts."""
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
    if _is_rapid_churn_scheme(s):
        flags.append("Rapid-churn momentum sleeve: exclude from static stock overlap; evaluate momentum factor fidelity")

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


def _summarize_direct_equity_context(direct_holdings: list[dict[str, Any]] | None) -> str:
    """Return a concise macro summary of direct equity exposure (no stock trivia)."""
    india_val = 0.0
    india_cnt = 0
    foreign_val = 0.0
    for dh in direct_holdings or []:
        if not isinstance(dh, dict):
            continue
        if str(dh.get("asset_class") or "EQUITY").strip().upper() != "EQUITY":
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


def _schemes_from_cached_snapshots(
    mf_holdings: list[dict[str, Any]],
    prev_snapshots: dict[str, dict[str, Any]],
    exclude_noise: bool = True,
    min_value_inr: float = 200_000.0,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Hydrate scheme disclosure records straight from SQLite `mf_source_snapshots` (<10ms, zero network)."""
    positions, skipped = _aggregate_user_mf_positions(
        mf_holdings, exclude_noise=exclude_noise, min_value_inr=min_value_inr
    )
    if not positions:
        return [], skipped, True
    schemes: list[dict[str, Any]] = []
    missing_any = False
    for pos in positions:
        snap = prev_snapshots.get(pos["scheme_name"].upper())
        if not snap:
            missing_any = True
            continue
        metrics = snap.get("metrics") or {}
        top_h = list(metrics.get("top_holdings") or [])
        all_h = list(metrics.get("all_holdings") or top_h)
        schemes.append(
            {
                **pos,
                "category": str(metrics.get("category") or ""),
                "aum_cr": float(metrics.get("aum_cr") or 0.0),
                "expense_ratio": metrics.get("expense_ratio"),
                "ter_note": "early_small_fund_ignore_high_ter" if 0 < float(metrics.get("aum_cr") or 0.0) < 1000.0 else "established_scale",
                "portfolio_turnover": metrics.get("portfolio_turnover"),
                "source_url": str(snap.get("source_url") or ""),
                "doc_date": str(snap.get("doc_date") or ""),
                "portfolio_date": str(snap.get("portfolio_as_of_date") or ""),
                "retrieved_at": str(snap.get("retrieved_at") or ""),
                "content_hash": str(snap.get("content_hash") or ""),
                "excluded_from_stock_overlap": _is_capitalmind_scheme(pos["scheme_name"]),
                "managers": list(metrics.get("managers") or []),
                "returns": dict(metrics.get("returns") or {}),
                "web_intel": {},
                "stock_count": int(metrics.get("stock_count") or 0),
                "top10_weight_pct": float(metrics.get("top10_weight_pct") or 0.0),
                "cap_split": dict(metrics.get("cap_split") or {"large": 0.0, "mid": 0.0, "small": 0.0, "cash": 0.0}),
                "top_sectors": list(metrics.get("top_sectors") or []),
                "top_holdings": top_h,
                "all_holdings": all_h,
            }
        )
    return schemes, skipped, missing_any


def build_fund_monitor_rows(
    schemes: list[dict[str, Any]],
    diff_funds: dict[str, dict[str, Any]],
    theses_map: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build a priority-sorted Manager Exception Board (Review -> Watch -> On Track)."""
    rows: list[dict[str, Any]] = []
    priority_order = {"Review": 0, "Watch": 1, "On Track": 2}
    for s in schemes:
        sname = s["scheme_name"]
        short = sname.split(" - ")[0].replace(" Fund", "").strip()
        fd = diff_funds.get(sname) or {}
        det = _build_deterministic_fund_signals(s, fd)
        flags = det["structural_flags"]

        has_mgr_chg = bool(fd.get("managers_added") or fd.get("managers_removed"))
        large_delta = abs(float(fd.get("large_delta_pct") or 0.0))
        small_delta = abs(float(fd.get("small_delta_pct") or 0.0))
        stock_delta = abs(int(fd.get("stock_count_delta") or 0))
        aum = float(s.get("aum_cr") or 0.0)
        stk = int(s.get("stock_count") or 0)
        turn_raw = s.get("portfolio_turnover")
        turn_val: float | None = None
        if turn_raw is not None:
            try:
                turn_val = float(turn_raw)
            except (TypeError, ValueError):
                turn_val = None

        # Classify status strictly by material behavioral/structural change (ignore small-AUM TER noise)
        if has_mgr_chg or stk >= 100 or large_delta >= 7.0 or small_delta >= 7.0:
            status = "Review"
        elif (
            aum >= 12000.0
            or (turn_val is not None and turn_val >= 80.0)
            or large_delta >= 4.0
            or small_delta >= 4.0
            or stock_delta >= 5
            or bool(fd.get("has_new_source_data") and fd.get("has_prior_snapshot"))
        ):
            status = "Watch"
        else:
            status = "On Track"

        if not fd.get("has_prior_snapshot"):
            delta_txt = "Baseline saved"
        elif not fd.get("has_new_source_data"):
            delta_txt = "No change"
        else:
            d_bits: list[str] = []
            if has_mgr_chg:
                d_bits.append("Manager change")
            if large_delta >= 2.0:
                d_bits.append(f"Large {fd.get('large_delta_pct', 0):+.1f}%")
            if small_delta >= 2.0:
                d_bits.append(f"Small {fd.get('small_delta_pct', 0):+.1f}%")
            if stock_delta >= 3:
                d_bits.append(f"Stocks {fd.get('stock_count_delta', 0):+d}")
            if fd.get("top10_entries"):
                d_bits.append(f"Top-10 +{len(fd['top10_entries'])} new")
            delta_txt = " · ".join(d_bits) if d_bits else "Minor shift"

        cs = s.get("cap_split") or {}
        ret = s.get("returns") or {}
        ret_parts = [f"{lbl} {ret[k]:+.1f}%" for k, lbl in (("6m", "6M"), ("1y", "1Y"), ("3y", "3Y")) if ret.get(k) is not None]
        thesis = theses_map.get(sname.upper()) or {}
        t_status = str(thesis.get("status") or "none").lower()

        rows.append(
            {
                "scheme_name": sname,
                "short_name": short,
                "status": status,
                "_priority": priority_order.get(status, 2),
                "weight_pct": float(s.get("portfolio_weight_pct") or 0.0),
                "aum_cr": aum,
                "stock_count": stk,
                "top10_pct": float(s.get("top10_weight_pct") or 0.0),
                "turnover_pct": turn_val,
                "cap_str": f"{cs.get('large', 0):.0f}/{cs.get('mid', 0):.0f}/{cs.get('small', 0):.0f}/{cs.get('cash', 0):.0f}",
                "returns_str": " · ".join(ret_parts) if ret_parts else "Short history",
                "delta_summary": delta_txt,
                "signal_summary": " · ".join(flags[:2]) if flags else "No material anomaly",
                "thesis_status": t_status,
                "thesis_role": str(thesis.get("role") or ""),
                "thesis_triggers": str(thesis.get("invalidation_triggers") or ""),
                "doc_date": str(s.get("doc_date") or "N/A"),
                "portfolio_date": str(s.get("portfolio_date") or "N/A"),
                "is_flagged": status in ("Review", "Watch"),
            }
        )
    rows.sort(key=lambda r: (r["_priority"], -r["weight_pct"]))
    return rows


def _build_dry_pulse_prompt(
    owner_scope: str,
    review_dt: str,
    schemes: list[dict[str, Any]],
    skipped_count: int,
    direct_holdings: list[dict[str, Any]] | None,
    xray: dict[str, Any],
    diff_funds: dict[str, dict[str, Any]],
    theses_map: dict[str, dict[str, Any]],
    monitor_rows: list[dict[str, Any]] | None = None,
) -> str:
    """Build a razor-sharp ~220–320 word Exception Pulse prompt focused strictly on what changed, drifted, or lagged."""
    mf_total_cr = float(xray.get("total_value_inr") or 0.0) / 1e7
    cap = xray.get("look_through_cap") or {}
    sectors_txt = ", ".join(
        f"{sec['sector']} {sec['weight_pct']:.0f}%"
        for sec in (xray.get("look_through_sectors") or [])[:4]
    ) or "N/A"
    excl_names = [x.split(" - ")[0] for x in (xray.get("excluded_from_stock_overlap") or [])]
    overlaps = [
        f"{p['fund_a'].split(' - ')[0]} × {p['fund_b'].split(' - ')[0]} {p['overlap_pct']:.0f}%"
        for p in (xray.get("pairwise_overlap") or [])[:4]
        if float(p.get("overlap_pct") or 0.0) >= 15.0
    ]

    m_rows = monitor_rows if monitor_rows is not None else build_fund_monitor_rows(schemes, diff_funds, theses_map)
    flagged_lines: list[str] = []
    steady_lines: list[str] = []
    for r in m_rows:
        wt = f"{r['weight_pct']:.0f}%"
        turn_s = f" | Turn {r['turnover_pct']:.0f}%" if r["turnover_pct"] is not None else ""
        if r["is_flagged"]:
            bits = [
                f"{r['status']}",
                f"AUM ₹{r['aum_cr']:,.0f} Cr",
                f"{r['stock_count']} stk (Top10 {r['top10_pct']:.0f}%)",
                f"L/M/S/C {r['cap_str']}",
                f"Ret: {r['returns_str']}",
                f"Δ: {r['delta_summary']}",
            ]
            if r["signal_summary"]:
                bits.append(r["signal_summary"])
            if r["thesis_triggers"]:
                bits.append(f"My red line: {r['thesis_triggers']}")
            flagged_lines.append(f"- **{r['short_name']} ({wt}):** " + " | ".join(bits) + turn_s)
        else:
            steady_lines.append(f"{r['short_name']} ({wt}, {r['returns_str']})")

    lines = [
        f"I already know why I own each of these Indian active equity MFs ({owner_scope}, {review_dt}, ₹{mf_total_cr:.2f} Cr across {len(schemes)} core {'fund' if len(schemes) == 1 else 'funds'}"
        + (f", {skipped_count} liquid/index/<₹2L excluded" if skipped_count else "")
        + ").",
        f"Rest of equity: {_summarize_direct_equity_context(direct_holdings)}.",
        "My question is simple: **has anything MATERIALLY changed, drifted, or lagged in a worrying way?**",
        "Rules: Annual rebalance only. NO philosophy lectures, NO buy/sell/trim recommendations, NO repeating stats below.",
        "",
        f"Book look-through: L/M/S/Cash = {cap.get('large', 0):.0f}/{cap.get('mid', 0):.0f}/{cap.get('small', 0):.0f}/{cap.get('cash', 0):.0f}% | Top sectors: {sectors_txt}.",
        f"Structural overlap >=15%" + (f" (excl. rapid-churn {', '.join(excl_names)})" if excl_names else "") + ": " + ("; ".join(overlaps) if overlaps else "None."),
    ]
    if flagged_lines:
        lines.append("\nFlagged / changed funds to scrutinize:")
        lines.extend(flagged_lines)
    if steady_lines:
        lines.append("\nSteady funds (verify nothing broke on the live web): " + "; ".join(steady_lines) + ".")

    lines.extend(
        [
            "",
            "Use live web search if available and write a blunt **300–450 word exception memo**:",
            "1. **Bottom Line (2 lines):** Did anything materially change or break since last quarter? Call it cleanly.",
            "2. **Flagged / Lagging Funds Only:** For each fund with a real anomaly, lag, cap-drift, turnover spike, AUM/tail bloat, or manager shift — tell me what the manager is **saying vs. actually doing**, and whether any lag is **honest regime pain** or **execution/selection drag**.",
            "3. **Verdict Label per Fund:** `No Change — Ignore` | `Watch Next Quarter` | `Escalate for Annual Review`.",
            "4. **One Blind Spot:** The single macro/factor bet or behavioral risk across the combined book I'm most likely missing right now.",
        ]
    )
    return "\n".join(lines).strip()


def _build_single_fund_prompt(
    scheme: dict[str, Any],
    owner_scope: str,
    review_dt: str,
    diff_info: dict[str, Any],
    thesis: dict[str, Any] | None,
    xray: dict[str, Any],
) -> str:
    """Build a laser-focused single-fund Say-vs-Do, Drift & Lag-Attribution prompt."""
    sname = scheme["scheme_name"]
    short = sname.split(" - ")[0].replace(" Fund", "").strip()
    det = _build_deterministic_fund_signals(scheme, diff_info)
    cs = scheme.get("cap_split") or {}
    ret = scheme.get("returns") or {}
    mgrs = ", ".join(
        f"{m.get('name')} (since {str(m.get('since'))[:7]})" if m.get("since") else str(m.get("name") or "")
        for m in (scheme.get("managers") or [])
    ) or "N/A"
    sectors = ", ".join(f"{sec.get('sector')} {sec.get('weight_pct')}%" for sec in (scheme.get("top_sectors") or [])[:5]) or "N/A"
    top_h = ", ".join(f"{h.get('company_name')} ({h.get('weight_pct', 0):.1f}%)" for h in (scheme.get("top_holdings") or [])[:10]) or "N/A"
    ret_str = " · ".join(f"{lbl} {ret[k]:+.1f}%" for k, lbl in (("6m", "6M"), ("1y", "1Y"), ("3y", "3Y")) if ret.get(k) is not None) or "Short history"
    turn = scheme.get("portfolio_turnover")
    turn_str = f"{turn}%" if turn is not None else "N/A"
    ter_note = " *(small AUM <₹1,000 Cr: ignore high early TER)*" if scheme.get("ter_note") == "early_small_fund_ignore_high_ter" else ""

    lines = [
        f"# SINGLE-FUND MANAGER CHECK: {short} ({owner_scope} · {review_dt})",
        "",
        "I already know this fund's core philosophy and why I own it. **Skip any textbook explanation of what the fund is.**",
        "I want to know: **are they doing what they claim, has anything materially changed, and if lagging/winning — why right now?**",
        "",
        "## CURRENT VERIFIED SNAPSHOT",
        f"- **Scheme:** {sname} (`{scheme.get('portfolio_weight_pct', 0):.1f}%` of my active MF book)",
        f"- **AUM:** `₹{scheme.get('aum_cr', 0):,.0f} Cr`{ter_note} · **Stocks:** `{scheme.get('stock_count', 0)}` (Top-10 `{scheme.get('top10_weight_pct', 0):.1f}%`) · **Turnover:** `{turn_str}`",
        f"- **Cap / Cash:** `Large {cs.get('large', 0):.0f}% / Mid {cs.get('mid', 0):.0f}% / Small {cs.get('small', 0):.0f}% / Cash {cs.get('cash', 0):.0f}%`",
        f"- **Top Sectors:** {sectors}",
        f"- **Top 10 Holdings:** {top_h}",
        f"- **NAV Returns:** `{ret_str}` · **Managers:** {mgrs}",
        f"- **Disclosure Dates:** Pub `{scheme.get('doc_date') or 'N/A'}` · As-Of `{scheme.get('portfolio_date') or 'N/A'}`",
        f"- **Diff vs Prior Snapshot:** {det['facts_summary']}",
    ]
    if det["structural_flags"]:
        lines.append("- **Pre-Flagged Signals:** " + " · ".join(det["structural_flags"]))
    if thesis and (thesis.get("role") or thesis.get("invalidation_triggers")):
        lines.append(
            f"- **My Stated Role & Red Lines:** Role: {thesis.get('role', 'N/A')} | Watch-outs: {thesis.get('invalidation_triggers', 'N/A')}"
        )

    wi = scheme.get("web_intel") or {}
    headlines = [
        h.get("title", "")
        for bucket in ("news_and_commentary", "strategy_articles")
        for h in (wi.get(bucket) or [])[:3]
        if h.get("title")
    ][:4]
    if headlines:
        lines.append("- **Recent Web Leads:** " + " ; ".join(headlines))

    lines.extend(
        [
            "",
            "## SEARCH THE LIVE WEB & ANSWER THESE 5 QUESTIONS (400–600 WORDS, NO FLUFF)",
            "1. **Material Changes (Last 2 Quarters):** Any manager change, mandate/process tweak, AUM capacity signal, unexpected cash build, cap-curve drift, or turnover jump? Cite latest AMC factsheet/letter dates.",
            "2. **Say vs. Do Audit:** Compare what the manager has publicly said in recent interviews/letters/commentary against what the actual holdings, sectors, and churn above show.",
            "3. **Lag / Outperformance Attribution:** Versus category peers and its benchmark over 6M/1Y/3Y — is recent performance **honest regime pain/tailwind** (style in or out of favor) or **stock-selection / sizing / execution drag**?",
            "4. **Red Flags & Disconfirming View:** Search ValuePickr / investor forums / analyst critiques — what is the sharpest *bear case* against staying invested with this manager right now?",
            "5. **Verdict (NO buy/sell/trim advice — annual rebalance only):** Label strictly as `No Change — Ignore` | `Watch Next Quarter` | `Escalate for Annual Review`, plus the **1 concrete metric/event** I should watch next quarter.",
        ]
    )
    return "\n".join(lines).strip()


def build_mf_intelligence_prompt_packet(
    mf_holdings: list[dict[str, Any]],
    owner_scope: str,
    direct_holdings: list[dict[str, Any]] | None = None,
    exclude_noise: bool = True,
    save_snapshots: bool = True,
    db_path: Path | str = DB_PATH,
    prompt_mode: str = "deep",
    use_cached_snapshots: bool = False,
    max_snapshot_age_days: int = 21,
    include_web_intel: bool | None = None,
    focus_schemes: list[str] | None = None,
) -> dict[str, Any]:
    """Build an Exception `pulse` prompt, full `deep` CIO audit, or `single` fund check.

    When `use_cached_snapshots=True`, serves saved `mf_source_snapshots` in <15ms if fresh
    (<= `max_snapshot_age_days`) without hitting Groww or Google News RSS.
    """
    t0 = time.perf_counter()
    prev_snapshots = get_latest_mf_source_snapshots(db_path=db_path)
    want_web = (prompt_mode != "pulse") if include_web_intel is None else bool(include_web_intel)

    used_cache = False
    skipped: list[str] = []
    market_regime_hits: list[dict[str, str]] = []
    schemes: list[dict[str, Any]] = []

    if use_cached_snapshots and prev_snapshots:
        cand_schemes, cand_skipped, missing_any = _schemes_from_cached_snapshots(
            mf_holdings, prev_snapshots, exclude_noise=exclude_noise
        )
        # Check freshness of oldest retrieved snapshot using UTC date consistently
        now_utc_date = datetime.now(timezone.utc).date()
        stale = False
        for cs in cand_schemes:
            raw_ts = str(cs.get("retrieved_at") or "")[:10]
            try:
                if (now_utc_date - datetime.fromisoformat(raw_ts).date()).days > max_snapshot_age_days:
                    stale = True
                    break
            except ValueError:
                stale = True
                break
        if cand_schemes and not missing_any and not stale:
            schemes = cand_schemes
            skipped = cand_skipped
            used_cache = True

    if not used_cache:
        disclosures = fetch_mf_deep_disclosures(
            mf_holdings,
            exclude_noise=exclude_noise,
            include_web_intel=want_web,
        )
        schemes = disclosures["schemes"]
        skipped = disclosures["skipped"]
        market_regime_hits = disclosures.get("market_regime_hits") or []
        if not schemes:
            raise ValueError("No eligible active Mutual Fund holdings found for this scope.")
        if save_snapshots:
            batch_items = [
                {
                    "scheme_name": s["scheme_name"],
                    "source_url": s.get("source_url", ""),
                    "doc_date": s.get("doc_date", ""),
                    "portfolio_as_of_date": s.get("portfolio_date", ""),
                    "content_hash": s.get("content_hash", ""),
                    "metrics": {
                        "category": s.get("category"),
                        "aum_cr": s.get("aum_cr"),
                        "expense_ratio": s.get("expense_ratio"),
                        "portfolio_turnover": s.get("portfolio_turnover"),
                        "stock_count": s.get("stock_count"),
                        "top10_weight_pct": s.get("top10_weight_pct"),
                        "cap_split": s.get("cap_split"),
                        "top_sectors": s.get("top_sectors"),
                        "managers": s.get("managers"),
                        "returns": s.get("returns"),
                        "top_holdings": (s.get("top_holdings") or [])[:10],
                        "all_holdings": s.get("all_holdings") or [],
                    },
                }
                for s in schemes
                if s.get("cap_lookup_ok", True)
            ]
            if batch_items:
                save_mf_source_snapshots_batch(batch_items, db_path=db_path)

    xray = compute_portfolio_xray(schemes, direct_holdings=direct_holdings)
    diff = compute_snapshot_diff(schemes, prev_snapshots)
    theses_map = get_mf_theses(db_path=db_path)

    cap = xray.get("look_through_cap") or {}
    diff_funds = diff.get("fund_diffs") or {}
    review_dt = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    monitor_rows = build_fund_monitor_rows(schemes, diff_funds, theses_map)

    if prompt_mode == "single":
        target_set = {x.strip().upper() for x in (focus_schemes or []) if x and x.strip()}
        target_scheme = next(
            (s for s in schemes if s["scheme_name"].upper() in target_set),
            schemes[0],
        )
        t_name = target_scheme["scheme_name"]
        prompt_text = _build_single_fund_prompt(
            scheme=target_scheme,
            owner_scope=owner_scope,
            review_dt=review_dt,
            diff_info=diff_funds.get(t_name) or {},
            thesis=theses_map.get(t_name.upper()),
            xray=xray,
        )
        return {
            "prompt_text": prompt_text,
            "prompt_mode": "single",
            "focus_scheme": t_name,
            "used_cached_snapshots": used_cache,
            "char_count": len(prompt_text),
            "word_count": len(prompt_text.split()),
            "approx_tokens": max(1, len(prompt_text) // 4),
            "elapsed_sec": round(time.perf_counter() - t0, 2),
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "owner_scope": owner_scope,
            "schemes": schemes,
            "monitor_rows": monitor_rows,
            "skipped": skipped,
            "xray": xray,
            "diff": diff,
        }

    if prompt_mode == "pulse":
        target_set = {x.strip().upper() for x in (focus_schemes or []) if x and x.strip()}
        scoped_monitor = [r for r in monitor_rows if not target_set or r["scheme_name"].upper() in target_set]
        prompt_text = _build_dry_pulse_prompt(
            owner_scope=owner_scope,
            review_dt=review_dt,
            schemes=schemes,
            skipped_count=len(skipped),
            direct_holdings=direct_holdings,
            xray=xray,
            diff_funds=diff_funds,
            theses_map=theses_map,
            monitor_rows=scoped_monitor,
        )
        return {
            "prompt_text": prompt_text,
            "prompt_mode": "pulse",
            "used_cached_snapshots": used_cache,
            "char_count": len(prompt_text),
            "word_count": len(prompt_text.split()),
            "approx_tokens": max(1, len(prompt_text) // 4),
            "elapsed_sec": round(time.perf_counter() - t0, 2),
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "owner_scope": owner_scope,
            "schemes": schemes,
            "monitor_rows": monitor_rows,
            "skipped": skipped,
            "xray": xray,
            "diff": diff,
        }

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
    excl_names = [x.split(" - ")[0] for x in (xray.get("excluded_from_stock_overlap") or [])]
    excl_label = ", ".join(excl_names) if excl_names else "Capitalmind"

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
        f"7. **Rapid-Churn Momentum Rule:** Include **{excl_label}** in **point-in-time Look-Through** (cap split, sectors, momentum/style exposure) and **EXCLUDE** their point-in-time stocks from structural fund-vs-fund overlap conclusions due to rapid churn.",
        "8. **Length & Tone Budget:** **450–750 words total.** Sharp CIO memo — every sentence must add insight, never repeat the data below.",
        "",
        "---",
        "## PORTFOLIO MACRO CONTEXT",
        f"- **Active MF Sleeve:** `{len(schemes)}` funds totaling `₹{mf_total_cr:.2f} Cr` *(excluded {len(skipped)} liquid/index/<₹2L positions)*",
        f"- **Rest of Equity Book:** {_summarize_direct_equity_context(direct_holdings)}",
        f"- **Disclosures vs Prior Snapshot:** {'Updated (' + str(diff['changed_schemes_count']) + ' scheme(s) changed)' if diff['any_new_documents'] else 'No new documents since last check' + (f' ({last_checked_at})' if last_checked_at else '')}",
        f"- **MF Point-in-Time Look-Through Cap (all active MFs):** `Large {cap.get('large', 0):.1f}% · Mid {cap.get('mid', 0):.1f}% · Small {cap.get('small', 0):.1f}% · Cash {cap.get('cash', 0):.1f}%`",
        "- **Top MF Sectors (all active MFs):** " + ", ".join(
            f"{sec['sector']} `{sec['weight_pct']:.1f}%`" for sec in (xray.get("look_through_sectors") or [])[:5]
        ),
        f"- **Structural Overlap >=15% (Excl. {excl_label}):** " + (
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

    regime_titles = [h.get("title", "") for h in market_regime_hits[:3] if h.get("title")]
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
            for bucket in ("news_and_commentary", "strategy_articles")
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
        "prompt_mode": "deep",
        "used_cached_snapshots": used_cache,
        "char_count": len(prompt_text),
        "word_count": len(prompt_text.split()),
        "approx_tokens": max(1, len(prompt_text) // 4),
        "elapsed_sec": elapsed_sec,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "owner_scope": owner_scope,
        "schemes": schemes,
        "monitor_rows": monitor_rows,
        "skipped": skipped,
        "xray": xray,
        "diff": diff,
    }
