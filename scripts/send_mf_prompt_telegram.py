"""Generate the MF Intelligence Super-Prompt from portfolio.db and send it via Telegram."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import DB_PATH
from core.analytics import get_portfolio_snapshot
from core.mf_stewardship import build_mf_intelligence_prompt_packet


def send_mf_prompt_to_telegram(
    db_path: Path | str = DB_PATH,
    bot_token: str | None = None,
    chat_id: str | None = None,
    owner: str | None = None,
) -> dict[str, object]:
    """Build the MF Intelligence Super-Prompt and send summary + .txt file to Telegram."""
    token = (bot_token or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    cid = (chat_id or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not cid:
        raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set.")

    snap = get_portfolio_snapshot(owner=owner, db_path=db_path)
    pkt = build_mf_intelligence_prompt_packet(
        mf_holdings=snap.get("mf_holdings") or [],
        owner_scope=owner or "Combined",
        direct_holdings=snap.get("holdings") or [],
        exclude_noise=True,
        save_snapshots=False,
        db_path=db_path,
    )

    cap = (pkt.get("xray") or {}).get("look_through_cap") or {}
    today_str = datetime.now().strftime("%Y-%m-%d")
    summary = (
        f"Monthly MF Intelligence Prompt ({today_str})\n"
        f"• {len(pkt['schemes'])} active funds · ~{pkt['approx_tokens']:,} tokens\n"
        f"• Look-Through Cap: L {cap.get('large', 0):.1f}% / M {cap.get('mid', 0):.1f}% / S {cap.get('small', 0):.1f}%\n"
        "Open the attached .txt file, Select All → Copy, and paste into ChatGPT / Claude / Gemini."
    )

    base_api = f"https://api.telegram.org/bot{token}"
    msg_resp = requests.post(
        f"{base_api}/sendMessage",
        json={"chat_id": cid, "text": summary},
        timeout=15,
    )
    msg_resp.raise_for_status()

    doc_resp = requests.post(
        f"{base_api}/sendDocument",
        data={"chat_id": cid, "caption": f"MF Intelligence Prompt ({today_str})"},
        files={"document": (f"mf_prompt_{today_str}.txt", pkt["prompt_text"].encode("utf-8"), "text/plain")},
        timeout=20,
    )
    doc_resp.raise_for_status()

    return {
        "ok": True,
        "funds": len(pkt["schemes"]),
        "approx_tokens": pkt["approx_tokens"],
        "filename": f"mf_prompt_{today_str}.txt",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Send monthly MF Intelligence prompt to Telegram.")
    parser.add_argument("--db-path", default=str(DB_PATH), help="Path to portfolio.db")
    parser.add_argument("--owner", default=None, help="Optional owner filter (default: Combined)")
    args = parser.parse_args()
    res = send_mf_prompt_to_telegram(db_path=args.db_path, owner=args.owner)
    print(res)


if __name__ == "__main__":
    main()
