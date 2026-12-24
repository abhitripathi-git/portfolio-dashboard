"""Gemini helper utilities: `.env` API key loader and cap-allocation fallback."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from config import BASE_DIR, DB_PATH
from core.db import upsert_cap_allocations

ENV_FILE_PATH = BASE_DIR / ".env"

_DEFAULT_MODEL = "gemini-3.6-flash"
_TRANSIENT_ERROR_MARKERS = (
    "503",
    "504",
    "429",
    "UNAVAILABLE",
    "RESOURCE_EXHAUSTED",
    "DEADLINE_EXCEEDED",
    "TIMEOUT",
)


def load_env_api_key() -> str:
    """Load GEMINI_API_KEY or GOOGLE_API_KEY from `.env` or environment."""
    if ENV_FILE_PATH.exists():
        load_dotenv(dotenv_path=ENV_FILE_PATH, override=False)
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()


def _model_order(model: str) -> list[str]:
    return [model] + [
        m for m in ("gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash") if m != model
    ]


def _is_transient_error(exc: Exception) -> bool:
    """Return True when Gemini error is transient (rate-limit, overload, or timeout)."""
    msg = str(exc).upper()
    return any(marker in msg for marker in _TRANSIENT_ERROR_MARKERS)


def _generate_content_with_fallback(
    client: Any,
    model: str,
    contents: Any,
    config: Any,
) -> tuple[Any, str]:
    """Call generate_content with transient 429/503/504/timeout model fallback."""
    order = _model_order(model)
    last_exc: Exception | None = None
    for idx, cand in enumerate(order):
        try:
            return client.models.generate_content(model=cand, contents=contents, config=config), cand
        except Exception as exc:
            if _is_transient_error(exc) and idx < len(order) - 1:
                last_exc = exc
                continue
            raise
    raise last_exc or RuntimeError("Gemini failed to generate content.")


def fetch_cap_allocations_via_gemini(
    holdings: list[dict[str, Any]],
    api_key: str,
    model: str = _DEFAULT_MODEL,
    db_path: Path | str = DB_PATH,
) -> dict[str, Any]:
    """Fetch approximate Large/Mid/Small/Other % split for unique holdings in one Gemini JSON call."""
    if not api_key or not api_key.strip():
        raise ValueError("Missing Gemini API key.")

    seen: dict[str, dict[str, str]] = {}
    for h in holdings:
        if str(h.get("region") or "India").strip().lower() == "foreign":
            continue
        is_eq = h.get("asset_class") == "EQUITY"
        key = str(h.get("symbol") if is_eq else h.get("scheme_name") or "").strip()
        if not key:
            continue
        ukey = key.upper()
        if ukey not in seen:
            seen[ukey] = {
                "key": ukey,
                "name": str(h.get("company_name") or key) if is_eq else key,
                "cls": "EQUITY" if is_eq else "MF",
            }
    if not seen:
        return {"saved": 0, "model": model}

    from google import genai
    from google.genai import types

    prompt = (
        "Estimate the latest actual SEBI-aligned market-cap allocation percentages (large, mid, small, other) "
        "for each Indian/foreign stock, ETF, or mutual fund below based on its real portfolio disclosure.\n"
        "- Do NOT guess generic Flexi-Cap category averages (~55% large): many Indian boutique Flexi Cap / Multi Cap funds "
        "(e.g. Capitalmind Flexi Cap ~13%L/42%M/44%S, Old Bridge Flexi Cap ~34%L/21%M/42%S, Unifi Flexi Cap ~43%L/9%M/45%S) "
        "run heavy Mid+Small tilts, whereas Helios Mid Cap is ~10-15%L/65-72%M and WhiteOak Flexi Cap is ~55%L/11%M/27%S.\n"
        "- For an individual stock or pure index ETF (e.g. Nifty 50 / NASDAQ 100), put 100 in its primary cap "
        "bucket (or 100 in 'other' for Liquid ETFs).\n"
        "- Return ONLY a JSON object mapping each exact 'key' string to {\"large\": number, \"mid\": number, "
        "\"small\": number, \"other\": number} where values sum to 100.\n\n"
        f"ASSETS={json.dumps(list(seen.values()), ensure_ascii=False, separators=(',', ':'))}"
    )

    client = genai.Client(api_key=api_key.strip())
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        temperature=0.1,
        http_options=types.HttpOptions(timeout=25_000),
    )
    resp, used_model = _generate_content_with_fallback(
        client=client,
        model=model,
        contents=prompt,
        config=config,
    )

    raw_text = (getattr(resp, "text", None) or "").strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`").lstrip("json").strip()
    parsed = json.loads(raw_text or "{}")

    rows_to_save: list[dict[str, Any]] = []
    for ukey, meta in seen.items():
        entry = parsed.get(ukey) or parsed.get(meta["name"])
        if not isinstance(entry, dict):
            continue
        lg = max(0.0, float(entry.get("large") or 0.0))
        md = max(0.0, float(entry.get("mid") or 0.0))
        sm = max(0.0, float(entry.get("small") or 0.0))
        ot = max(0.0, float(entry.get("other") or 0.0))
        tot = lg + md + sm + ot
        if tot <= 0:
            continue
        scale = 100.0 / tot
        rows_to_save.append(
            {
                "asset_key": ukey,
                "asset_class": meta["cls"],
                "large_pct": round(lg * scale, 2),
                "mid_pct": round(md * scale, 2),
                "small_pct": round(sm * scale, 2),
                "other_pct": round(ot * scale, 2),
            }
        )

    saved = upsert_cap_allocations(rows_to_save, db_path=db_path)
    return {"saved": saved, "requested": len(seen), "model": used_model}
