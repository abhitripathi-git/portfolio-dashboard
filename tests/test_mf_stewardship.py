"""Unit tests for 3-cadence MF Intelligence: DB theses/snapshots, Capitalmind overlap exclusion & normalization."""

from __future__ import annotations

from pathlib import Path

from core.db import (
    get_latest_mf_source_snapshots,
    get_mf_theses,
    init_db,
    list_mf_stewardship_runs,
    save_mf_source_snapshot,
    save_mf_stewardship_run,
    upsert_mf_thesis,
)
from core.mf_stewardship import (
    _aggregate_user_mf_positions,
    compute_portfolio_xray,
    compute_snapshot_diff,
)


def test_aggregate_user_mf_positions_filters_noise_and_strips_folios() -> None:
    holdings = [
        {
            "scheme_name": "Invesco India Large & Mid Cap Fund - Direct Growth",
            "current_value": 5_000_000,
            "invested_value": 4_000_000,
            "owner": "Abhishek",
            "folio": "123456/78",
        },
        {
            "scheme_name": "Invesco India Large & Mid Cap Fund - Direct Growth",
            "current_value": 3_000_000,
            "invested_value": 2_500_000,
            "owner": "Tanu",
        },
        {
            "scheme_name": "ICICI Prudential NASDAQ 100 Index Fund - Direct Growth",
            "current_value": 100_000,
            "invested_value": 90_000,
            "owner": "Abhishek",
        },
        {
            "scheme_name": "HDFC Liquid Fund - Direct Growth",
            "current_value": 1_000_000,
            "invested_value": 980_000,
            "owner": "Abhishek",
        },
    ]
    active, skipped = _aggregate_user_mf_positions(holdings, exclude_noise=True)
    assert len(active) == 1
    assert active[0]["current_value"] == 8_000_000
    assert "folio" not in active[0]
    assert active[0]["portfolio_weight_pct"] == 100.0
    assert len(skipped) == 2


def test_compute_portfolio_xray_excludes_capitalmind_stock_overlap_and_tracks_direct() -> None:
    schemes = [
        {
            "scheme_name": "Fund Alpha - Direct Growth",
            "current_value": 5_000_000,
            "invested_value": 4_000_000,
            "aum_cr": 1500.0,
            "stock_count": 30,
            "cap_split": {"large": 40.0, "mid": 30.0, "small": 25.0, "cash": 5.0},
            "all_holdings": [
                {"stock_key": "icici-bank", "company_name": "ICICI Bank", "sector": "Financials", "weight_pct": 8.0, "cap_bucket": "large"},
                {"stock_key": "max-health", "company_name": "Max Healthcare", "sector": "Healthcare", "weight_pct": 6.0, "cap_bucket": "mid"},
            ],
        },
        {
            "scheme_name": "Capitalmind Flexi Cap Fund - Direct Growth",
            "current_value": 5_000_000,
            "invested_value": 4_500_000,
            "aum_cr": 400.0,
            "stock_count": 33,
            "cap_split": {"large": 40.0, "mid": 40.0, "small": 20.0, "cash": 0.0},
            "all_holdings": [
                {"stock_key": "icici-bank", "company_name": "ICICI Bank", "sector": "Financials", "weight_pct": 9.0, "cap_bucket": "large"},
            ],
        },
    ]
    direct = [
        {"company_name": "ICICI Bank", "symbol": "ICICIBANK", "current_value": 2_000_000, "region": "India"},
    ]
    xray = compute_portfolio_xray(schemes, direct_holdings=direct)
    # Capitalmind MUST still be included in look-through cap, sectors & point-in-time stock crowding
    assert xray["look_through_cap"]["large"] == 40.0
    assert xray["look_through_cap"]["mid"] == 35.0
    assert xray["look_through_sectors"][0]["fund_count"] == 2
    # Capitalmind MUST be excluded from pairwise structural fund-overlap conclusions
    assert xray["excluded_from_stock_overlap"] == ["Capitalmind Flexi Cap Fund - Direct Growth"]
    assert xray["pairwise_overlap"] == []
    # Direct + MF point-in-time combined exposure includes BOTH funds' current ICICI Bank holdings
    assert len(xray["direct_vs_mf_crowding"]) == 1
    assert xray["direct_vs_mf_crowding"][0]["company_name"] == "ICICI Bank"
    assert xray["direct_vs_mf_crowding"][0]["mf_value_inr"] == 850_000.0


def test_single_latest_brief_replacement_and_thesis_approval(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    init_db(db_path=db_path, seed_default_owners=False)

    # 1. Brief replacement: keeps only 1 latest brief per owner_scope
    save_mf_stewardship_run(
        owner_scope="Combined",
        model_used="gemini-4-hydrogen",
        headline="First brief",
        snapshot_data={"input_hash": "h1"},
        brief_data={"brief": {"headline": "First brief"}},
        db_path=db_path,
    )
    save_mf_stewardship_run(
        owner_scope="Combined",
        model_used="gemini-4-hydrogen",
        headline="Second brief",
        snapshot_data={"input_hash": "h2"},
        brief_data={"brief": {"headline": "Second brief"}},
        db_path=db_path,
    )
    runs = list_mf_stewardship_runs("Combined", db_path=db_path)
    assert len(runs) == 1
    assert runs[0]["headline"] == "Second brief"

    # 2. Approved thesis cannot be overwritten by auto-proposed drafts
    upsert_mf_thesis(
        scheme_name="Helios Mid Cap Fund",
        role="Core Mid Cap Alpha",
        expected_alpha="Eliminate bad governance + focused midcaps",
        status="approved",
        only_if_unapproved=False,
        db_path=db_path,
    )
    upsert_mf_thesis(
        scheme_name="Helios Mid Cap Fund",
        role="Generic Draft Role",
        status="proposed",
        only_if_unapproved=True,
        db_path=db_path,
    )
    theses = get_mf_theses(db_path=db_path)
    assert theses["HELIOS MID CAP FUND"]["status"] == "approved"
    assert theses["HELIOS MID CAP FUND"]["role"] == "Core Mid Cap Alpha"


def test_versioned_source_snapshot_diff_and_hyperchurn_exclusion(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    init_db(db_path=db_path, seed_default_owners=False)

    _, is_new1 = save_mf_source_snapshot(
        scheme_name="Unifi Flexi Cap Fund",
        source_url="https://example.com/unifi",
        doc_date="2026-11-30",
        portfolio_as_of_date="2026-11-29",
        content_hash="hash_v1",
        metrics={"aum_cr": 276.0, "stock_count": 50, "cap_split": {"large": 48.0}, "managers": [{"name": "PM A"}]},
        db_path=db_path,
    )
    _, is_new_same = save_mf_source_snapshot(
        scheme_name="Unifi Flexi Cap Fund",
        source_url="https://example.com/unifi",
        doc_date="2026-11-30",
        portfolio_as_of_date="2026-11-29",
        content_hash="hash_v1",
        metrics={"aum_cr": 276.0, "stock_count": 50},
        db_path=db_path,
    )
    assert is_new1 is True
    assert is_new_same is False

    prev_map = get_latest_mf_source_snapshots(db_path=db_path)
    diff_same = compute_snapshot_diff(
        [{"scheme_name": "Unifi Flexi Cap Fund", "content_hash": "hash_v1", "aum_cr": 276.0, "stock_count": 50, "cap_split": {"large": 48.0}, "managers": [{"name": "PM A"}]}],
        prev_map,
    )
    assert diff_same["any_new_documents"] is False

    # Hyperchurn (>=100% turnover) fund like TRUSTMF should be excluded from pairwise overlap
    xray = compute_portfolio_xray(
        [
            {
                "scheme_name": "Helios Mid Cap Fund",
                "current_value": 5_000_000,
                "portfolio_turnover": 43.0,
                "cap_split": {"large": 20.0, "mid": 55.0, "small": 25.0, "cash": 0.0},
                "all_holdings": [{"company_name": "MCX", "sector": "Financial", "weight_pct": 4.0, "cap_bucket": "mid"}],
            },
            {
                "scheme_name": "TRUSTMF Small Cap Fund",
                "current_value": 5_000_000,
                "portfolio_turnover": 207.0,
                "cap_split": {"large": 10.0, "mid": 35.0, "small": 55.0, "cash": 0.0},
                "all_holdings": [{"company_name": "MCX", "sector": "Financial", "weight_pct": 4.0, "cap_bucket": "mid"}],
            },
        ]
    )
    assert xray["excluded_from_stock_overlap"] == ["TRUSTMF Small Cap Fund"]
    assert xray["pairwise_overlap"] == []
    assert xray["look_through_cap"]["small"] == 40.0


def test_build_mf_intelligence_prompt_packet(tmp_path: Path, monkeypatch) -> None:
    from core import mf_stewardship as ms

    db_path = tmp_path / "prompt_test.db"
    init_db(db_path=db_path, seed_default_owners=False)

    fake_schemes = [
        {
            "scheme_name": "Capitalmind Flexi Cap Fund - Direct Growth",
            "current_value": 5_000_000,
            "invested_value": 4_500_000,
            "pnl_pct": 11.1,
            "portfolio_weight_pct": 100.0,
            "category": "Flexi Cap",
            "aum_cr": 400.0,
            "expense_ratio": 3.26,
            "ter_note": "early_small_fund_ignore_high_ter",
            "portfolio_turnover": 120.0,
            "source_url": "https://groww.in/test",
            "doc_date": "2026-11-30",
            "portfolio_date": "2026-11-29",
            "content_hash": "abc123",
            "managers": [{"name": "Anoop Vijaykumar", "since": "2025-07-01"}],
            "stock_count": 33,
            "top10_weight_pct": 41.0,
            "cap_split": {"large": 40.0, "mid": 40.0, "small": 20.0, "cash": 0.0},
            "top_sectors": [{"sector": "Financials", "weight_pct": 30.0}],
            "top_holdings": [{"company_name": "ICICI Bank", "weight_pct": 6.0}],
            "all_holdings": [
                {"stock_key": "icici bank", "company_name": "ICICI Bank", "sector": "Financials", "weight_pct": 6.0, "cap_bucket": "large"}
            ],
            "returns": {"3m": 2.0, "6m": 4.0, "1y": 14.0, "3y": None},
            "web_intel": {},
        }
    ]
    monkeypatch.setattr(
        ms,
        "fetch_mf_deep_disclosures",
        lambda *a, **kw: {"schemes": fake_schemes, "skipped": [], "market_regime_hits": [], "timings": {}},
    )

    pkt = ms.build_mf_intelligence_prompt_packet(
        mf_holdings=[{"scheme_name": "Capitalmind Flexi Cap Fund - Direct Growth", "current_value": 5_000_000}],
        owner_scope="Combined",
        save_snapshots=True,
        db_path=db_path,
    )
    txt = pkt["prompt_text"]
    assert "Capitalmind" in txt
    assert "small AUM: ignore high TER" in txt
    assert "NO Buy/Sell/Trim/Hold/Add" in txt
    assert "Top-10 Holdings" not in txt
    assert "450–750 words" in txt
    assert len(get_latest_mf_source_snapshots(db_path=db_path)) == 1

    # Verify dry 'pulse' mode serves cached snapshots with ZERO network call and far fewer tokens
    monkeypatch.setattr(
        ms,
        "fetch_mf_deep_disclosures",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Should reuse cached SQLite snapshots!")),
    )
    pulse_pkt = ms.build_mf_intelligence_prompt_packet(
        mf_holdings=[{"scheme_name": "Capitalmind Flexi Cap Fund - Direct Growth", "current_value": 5_000_000}],
        owner_scope="Combined",
        save_snapshots=False,
        db_path=db_path,
        prompt_mode="pulse",
        use_cached_snapshots=True,
        max_snapshot_age_days=21,
    )
    assert pulse_pkt["used_cached_snapshots"] is True
    assert pulse_pkt["prompt_mode"] == "pulse"
    assert pulse_pkt["char_count"] < pkt["char_count"]
    assert "One Blind Spot" in pulse_pkt["prompt_text"]
    assert "Old Bridge" not in pulse_pkt["prompt_text"]


def test_sync_data_to_github_private_repo_single_commit(tmp_path: Path) -> None:
    import subprocess
    from core.server_control import sync_data_to_github_private_repo

    db_path = tmp_path / "portfolio.db"
    init_db(db_path=db_path, seed_default_owners=False)

    bare_remote = tmp_path / "portfolio-data.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
    stage_dir = tmp_path / "stage"

    res1 = sync_data_to_github_private_repo(db_path, repo_url=str(bare_remote), stage_dir=stage_dir)
    assert res1["ok"] is True
    res2 = sync_data_to_github_private_repo(db_path, repo_url=str(bare_remote), stage_dir=stage_dir)
    assert res2["ok"] is True

    cnt = subprocess.run(
        ["git", "--git-dir", str(bare_remote), "rev-list", "--count", "main"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert int(cnt.stdout.strip()) == 1

    # Verify pull_data_from_cloud restores DB cleanly onto a second Mac path
    from core.server_control import pull_data_from_cloud

    target_db = tmp_path / "other_mac" / "portfolio.db"
    pull_res = pull_data_from_cloud(
        target_db,
        repo_url=str(bare_remote),
        stage_dir=tmp_path / "other_stage",
    )
    assert pull_res["ok"] is True
    assert target_db.exists() and target_db.stat().st_size > 0


def test_send_mf_prompt_to_telegram(monkeypatch) -> None:
    from types import SimpleNamespace
    from scripts import send_mf_prompt_telegram as tg

    calls: list[tuple[str, dict]] = []

    def fake_post(url: str, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(tg.requests, "post", fake_post)
    monkeypatch.setattr(tg, "get_portfolio_snapshot", lambda **kw: {"mf_holdings": [{"scheme_name": "X"}], "holdings": []})
    monkeypatch.setattr(
        tg,
        "build_mf_intelligence_prompt_packet",
        lambda **kw: {
            "schemes": [{"scheme_name": "X"}],
            "approx_tokens": 1200,
            "prompt_text": "# Prompt Body",
            "xray": {"look_through_cap": {"large": 30.0, "mid": 35.0, "small": 35.0}},
        },
    )

    res = tg.send_mf_prompt_to_telegram(bot_token="123:ABC", chat_id="999")
    assert res["ok"] is True
    assert len(calls) == 2
    assert calls[0][0].endswith("/sendMessage")
    assert calls[1][0].endswith("/sendDocument")
