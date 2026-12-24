"""Unit tests for additive ledger, health, encryption, harvesting, fee-drag, and sync-guard upgrades."""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import date
from pathlib import Path

import pytest

from core.analytics import compute_fee_drag
from core.backup_crypto import (
    decrypt_bytes,
    decrypt_file,
    encrypt_bytes,
    encrypt_file,
    is_encrypted_bytes,
    is_encrypted_file,
)
from core.db import (
    get_or_create_account,
    init_db,
    insert_transactions,
    preview_transaction_dedup,
    query_holdings,
    query_transactions,
    undo_import_log,
    upsert_holding_baselines,
    upsert_holdings,
    upsert_mf_holdings,
)
from core.health import run_data_health_checks
from core.server_control import (
    check_remote_backup_freshness,
    pull_data_from_cloud,
    sync_backup_to_cloud,
)
from core.tax import (
    build_tax_pack_export,
    compute_tax_harvesting_plan,
    compute_tax_summary,
    default_tax_profile,
)


def test_backup_crypto_roundtrip_and_wrong_key(tmp_path: Path) -> None:
    raw = b"SQLite format 3\x00portfolio-secret-payload"
    enc = encrypt_bytes(raw, "correct horse battery staple")
    assert is_encrypted_bytes(enc)
    assert enc != raw
    assert decrypt_bytes(enc, "correct horse battery staple") == raw

    with pytest.raises(ValueError, match="Incorrect BACKUP_PASSPHRASE"):
        decrypt_bytes(enc, "wrong-passphrase")

    src = tmp_path / "plain.db"
    dst_enc = tmp_path / "plain.db.enc"
    dst_dec = tmp_path / "restored.db"
    src.write_bytes(raw)
    encrypt_file(src, dst_enc, "my-strong-key")
    assert is_encrypted_file(dst_enc)
    assert not is_encrypted_file(src)
    decrypt_file(dst_enc, dst_dec, "my-strong-key")
    assert dst_dec.read_bytes() == raw


def test_encrypted_backup_pull_and_remote_newer_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "portfolio.db"
    init_db(db_path=db_path, seed_default_owners=True)
    backup_dir = tmp_path / "drive_backup"
    backup_dir.mkdir()

    monkeypatch.setenv("BACKUP_PASSPHRASE", "test-sync-pass-123")
    res = sync_backup_to_cloud(db_path, backup_dir=backup_dir, force=True)
    assert res["ok"] is True
    assert res["encrypted"] is True
    enc_path = backup_dir / "portfolio.db.enc"
    assert enc_path.exists()
    assert not (backup_dir / "portfolio.db").exists()

    # Restore to a separate Mac path via pull_data_from_cloud
    restored_db = tmp_path / "other_mac" / "portfolio.db"
    pull_res = pull_data_from_cloud(
        restored_db,
        repo_url="",
        stage_dir=tmp_path / "stage",
        backup_dir=backup_dir,
    )
    assert pull_res["ok"] is True
    assert "encrypted" in str(pull_res["source"]).lower()
    conn = sqlite3.connect(str(restored_db))
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()

    # Mutate local DB (so content hash differs) and make mtime older than remote -> overwrite guard must block
    get_or_create_account("LocalEdit", "5paisa", db_path=db_path)
    old_ts = time.time() - 3600
    os.utime(db_path, (old_ts, old_ts))
    fresh = check_remote_backup_freshness(db_path, backup_dir=backup_dir)
    assert fresh["remote_newer"] is True
    blocked = sync_backup_to_cloud(db_path, backup_dir=backup_dir, force=False)
    assert blocked["ok"] is False
    assert blocked["blocked_remote_newer"] is True


def test_preview_dedup_and_undo_import_log(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acct = get_or_create_account("Abhishek", "5paisa", db_path=db_path)

    tx1 = [
        {"trade_date": "2026-01-10", "symbol": "INFY", "side": "BUY", "quantity": 10, "price": 1500.0, "amount": 15000.0},
    ]
    diff_before = preview_transaction_dedup(acct["id"], tx1, db_path=db_path)
    assert diff_before["new_count"] == 1
    assert diff_before["duplicate_count"] == 0

    ins1 = insert_transactions(acct["id"], tx1, source="manual", db_path=db_path)
    assert ins1["inserted"] == 1
    assert ins1["import_log_id"] is not None

    tx2 = [
        tx1[0],  # duplicate
        {"trade_date": "2026-02-15", "symbol": "TCS", "side": "BUY", "quantity": 5, "price": 3800.0, "amount": 19000.0},
    ]
    diff_mid = preview_transaction_dedup(acct["id"], tx2, db_path=db_path)
    assert diff_mid["new_count"] == 1
    assert diff_mid["duplicate_count"] == 1

    ins2 = insert_transactions(acct["id"], tx2, source="5paisa", db_path=db_path)
    assert ins2["inserted"] == 1
    assert ins2["skipped"] == 1

    # Undo second batch only — INFY remains intact
    undo_res = undo_import_log(int(ins2["import_log_id"]), rebuild_holdings=True, db_path=db_path)
    assert undo_res["ok"] is True
    assert undo_res["deleted"] == 1
    remaining_syms = [t["symbol"] for t in query_transactions(db_path=db_path)]
    assert remaining_syms == ["INFY"]
    held_syms = [h["symbol"] for h in query_holdings(db_path=db_path)]
    assert held_syms == ["INFY"]

    # Double undo is refused cleanly
    undo_again = undo_import_log(int(ins2["import_log_id"]), db_path=db_path)
    assert undo_again["ok"] is False


def test_data_health_diagnostics(tmp_path: Path) -> None:
    db_path = tmp_path / "health.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acct = get_or_create_account("Tanu", "5paisa", db_path=db_path)

    upsert_holdings(
        acct["id"],
        [
            {"symbol": "RELIANCE", "asset_type": "EQUITY", "quantity": 10, "avg_price": 0.0, "invested_value": 0.0},
            {"symbol": "SGBMAR31", "asset_type": "SGB", "quantity": 5, "avg_price": 5600.0, "invested_value": 28000.0},
        ],
        db_path=db_path,
    )
    upsert_holding_baselines(
        acct["id"],
        [{"symbol": "MISSINGBASE", "asset_type": "EQUITY", "quantity": 3, "avg_price": 100.0, "invested_value": 300.0, "as_of_date": "2026-01-01"}],
        db_path=db_path,
    )
    upsert_mf_holdings(
        acct["id"],
        [{"folio_number": "123", "scheme_name": "Test Direct Fund", "amfi_code": "", "units": 100, "avg_nav": 25.0}],
        db_path=db_path,
    )

    report = run_data_health_checks(db_path=db_path, backup_dir=tmp_path / "empty_backups")
    assert report["status"] == "warn"
    names = {c["name"]: c["severity"] for c in report["checks"]}
    assert names["SQLite Integrity"] == "ok"
    assert names["Yahoo Symbol Aliases"] == "warn"
    assert names["Mutual Fund AMFI Codes"] == "warn"
    assert names["Missing Cost Basis"] == "warn"
    assert names["Baseline Reconciliation"] == "warn"
    assert names["SGB Maturity Metadata"] == "warn"
    assert names["Backup Freshness"] == "warn"


def test_tax_harvesting_sgb_and_tax_pack_export(tmp_path: Path) -> None:
    db_path = tmp_path / "tax.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acct = get_or_create_account("Abhishek", "5paisa", db_path=db_path)

    insert_transactions(
        acct["id"],
        [
            {"trade_date": "2024-01-10", "symbol": "HDFCBANK", "asset_type": "EQUITY", "side": "BUY", "quantity": 100, "price": 1400.0, "amount": 140000.0},
            {"trade_date": "2026-10-01", "symbol": "WIPRO", "asset_type": "EQUITY", "side": "BUY", "quantity": 50, "price": 600.0, "amount": 30000.0},
            {"trade_date": "2023-03-01", "symbol": "SGBMAR31", "asset_type": "SGB", "side": "BUY", "quantity": 10, "price": 5500.0, "amount": 55000.0},
        ],
        source="manual",
        db_path=db_path,
    )

    plan = compute_tax_harvesting_plan(
        owner="Abhishek",
        live_prices={"HDFCBANK": 2000.0, "WIPRO": 500.0, "SGBMAR31": 7500.0},
        realized_ltcg=25000.0,
        as_of_date=date(2026, 12, 23),
        db_path=db_path,
    )
    assert plan["remaining_ltcg_exemption"] == 100000.0
    assert plan["total_harvestable_ltcg"] == 60000.0
    assert len(plan["recommended_ltcg_harvest"]) == 1
    assert plan["total_unrealized_stcl"] == -5000.0
    assert len(plan["sgb_lots"]) == 1
    # Finance Act 2026: SGB is taxable unless original RBI subscriber held to full 8-year maturity
    assert plan["sgb_lots"][0]["est_tax_impact"] == 2500.0

    profile = default_tax_profile("Abhishek", "2026-27")
    profile["ltcg_equity"] = 25000.0
    summary = compute_tax_summary(profile)
    pack = build_tax_pack_export("Abhishek", "2026-27", profile, summary, harvest_plan=plan)
    assert pack["regime"] == "New Tax Regime (115BAC)"
    assert pack["schedule_112a"][0]["gross_gain"] == 25000.0
    assert pack["harvesting_summary"]["remaining_ltcg_exemption"] == 100000.0


def test_fee_drag_estimation() -> None:
    mf_rows = [
        {"scheme_name": "Parag Parikh Flexi Cap Direct Growth", "current_value": 100_000.0, "extra_data": {"ter_pct": 0.62}},
        {"scheme_name": "HDFC Mid Cap Regular Growth", "current_value": 100_000.0, "extra_data": {}},
    ]
    drag = compute_fee_drag(
        mf_rows,
        total_portfolio_value=400_000.0,
        advisory_fees_annual=1_000.0,
        transaction_fees_annual=500.0,
    )
    assert drag["mf_annual_ter_cost"] == pytest.approx(620.0 + 1650.0, abs=0.01)
    assert drag["total_annual_drag"] == pytest.approx(620.0 + 1650.0 + 1500.0, abs=0.01)
    assert drag["total_drag_pct"] == pytest.approx((3770.0 / 400_000.0) * 100.0, abs=0.01)


def test_per_symbol_baseline_and_split_ratio(tmp_path: Path) -> None:
    """Refreshing one symbol's baseline must NOT drop later trades for other symbols; SPLIT ratio multiplies qty."""
    from core.db import rebuild_holdings_from_transactions

    db_path = tmp_path / "per_sym.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acct = get_or_create_account("Abhishek", "5paisa", db_path=db_path)

    upsert_holding_baselines(
        acct["id"],
        [
            {"symbol": "AAA", "asset_type": "EQUITY", "quantity": 10, "avg_price": 100.0, "invested_value": 1000.0, "as_of_date": "2026-01-01"},
            {"symbol": "BBB", "asset_type": "EQUITY", "quantity": 20, "avg_price": 50.0, "invested_value": 1000.0, "as_of_date": "2026-06-01"},
        ],
        db_path=db_path,
    )
    insert_transactions(
        acct["id"],
        [
            {"trade_date": "2026-03-01", "symbol": "AAA", "side": "BUY", "quantity": 5, "price": 120.0, "amount": 600.0},
            {"trade_date": "2026-04-01", "symbol": "AAA", "side": "SPLIT", "quantity": 0, "price": 0.0, "amount": 0.0, "extra_data": {"split_ratio": 2.0}},
            {"trade_date": "2026-03-01", "symbol": "BBB", "side": "BUY", "quantity": 10, "price": 60.0, "amount": 600.0},
        ],
        source="manual",
        db_path=db_path,
    )
    rebuild_holdings_from_transactions(acct["id"], db_path=db_path)
    by_sym = {h["symbol"]: h for h in query_holdings(db_path=db_path)}
    assert by_sym["AAA"]["quantity"] == pytest.approx(30.0)
    assert by_sym["AAA"]["invested_value"] == pytest.approx(1600.0)
    assert by_sym["BBB"]["quantity"] == pytest.approx(20.0)


def test_identical_intraday_partial_fills_preserved(tmp_path: Path) -> None:
    """Two identical anonymous fills in one batch must both insert; re-importing the same batch skips both."""
    db_path = tmp_path / "fills.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acct = get_or_create_account("Abhishek", "5paisa", db_path=db_path)
    batch = [
        {"trade_date": "2026-05-10", "symbol": "INFY", "side": "BUY", "quantity": 1, "price": 1500.0, "amount": 1500.0},
        {"trade_date": "2026-05-10", "symbol": "INFY", "side": "BUY", "quantity": 1, "price": 1500.0, "amount": 1500.0},
    ]
    first = insert_transactions(acct["id"], batch, source="5paisa", db_path=db_path)
    assert first["inserted"] == 2
    second = insert_transactions(acct["id"], batch, source="5paisa", db_path=db_path)
    assert second["inserted"] == 0
    assert second["skipped"] == 2


def test_fx_cache_key_consistency_and_data_service_epoch(tmp_path: Path) -> None:
    import core.market_data as md
    import ui.data_service as ds

    md.clear_market_cache()
    md._CACHE.set(md._FX_CACHE_KEY, 86.25)
    _, _, fx_rate, _ = md.get_cached_prices_only([], [])
    assert fx_rate == pytest.approx(86.25)

    # Simulate stale background write finishing after _CACHE_EPOCH bump
    ds._BG_BENCH_RESULTS.clear()
    with ds._BG_LOCK:
        old_epoch = ds._CACHE_EPOCH
        ds._CACHE_EPOCH += 1
    ds._store_bg_if_fresh(("stale",), {"v": 1}, expected_epoch=old_epoch)
    assert ("stale",) not in ds._BG_BENCH_RESULTS
    with ds._BG_LOCK:
        cur_epoch = ds._CACHE_EPOCH
    ds._store_bg_if_fresh(("fresh",), {"v": 2}, expected_epoch=cur_epoch)
    assert ("fresh",) in ds._BG_BENCH_RESULTS


def test_harvesting_seeds_holding_baselines(tmp_path: Path) -> None:
    db_path = tmp_path / "harv_base.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acct = get_or_create_account("Abhishek", "5paisa", db_path=db_path)
    upsert_holding_baselines(
        acct["id"],
        [
            {"symbol": "MON100", "asset_type": "ETF", "quantity": 100, "avg_price": 100.0, "invested_value": 10000.0, "as_of_date": "2024-01-01"},
            {"symbol": "NIFTYBEES", "asset_type": "ETF", "quantity": 100, "avg_price": 200.0, "invested_value": 20000.0, "as_of_date": "2024-01-01"},
        ],
        db_path=db_path,
    )
    plan = compute_tax_harvesting_plan(
        owner="Abhishek",
        live_prices={"MON100": 180.0, "NIFTYBEES": 280.0},
        realized_ltcg=0.0,
        as_of_date=date(2026, 12, 23),
        db_path=db_path,
    )
    assert plan["total_harvestable_ltcg"] == pytest.approx(8000.0)
    assert plan["ltcg_candidates"][0]["symbol"] == "NIFTYBEES"
    assert plan["ltcg_candidates"][0]["source"] == "baseline"
    assert len(plan["excluded_foreign_lots"]) == 1
    assert plan["excluded_foreign_lots"][0]["symbol"] == "MON100"


def test_sync_meta_revision_and_sha256_no_false_conflict(tmp_path: Path) -> None:
    db_path = tmp_path / "rev.db"
    init_db(db_path=db_path, seed_default_owners=True)
    backup_dir = tmp_path / "drive"
    backup_dir.mkdir()

    r1 = sync_backup_to_cloud(db_path, backup_dir=backup_dir, force=True)
    assert r1["ok"] is True
    # Touch local mtime to look older even though content SHA-256 is identical -> NO false conflict
    old_ts = time.time() - 7200
    os.utime(db_path, (old_ts, old_ts))
    fresh = check_remote_backup_freshness(db_path, backup_dir=backup_dir)
    assert fresh["remote_newer"] is False
    assert fresh["remote_revision"] == 1
    assert fresh["remote_sha256"] == fresh["local_sha256"]


def test_pull_data_from_cloud_blocks_when_local_has_unpushed_tx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "portfolio.db"
    init_db(db_path=db_path, seed_default_owners=True)
    backup_dir = tmp_path / "drive_backup"
    backup_dir.mkdir()

    monkeypatch.setenv("BACKUP_PASSPHRASE", "test-guard-pass-456")
    push_res = sync_backup_to_cloud(db_path, backup_dir=backup_dir, force=True)
    assert push_res["ok"] is True

    # Add a local-only transaction that does not exist in remote backup
    acct = get_or_create_account("Abhishek", "5paisa", db_path=db_path)
    insert_transactions(
        account_id=acct["id"],
        transactions=[
            {
                "trade_date": "2026-12-23",
                "symbol": "TIPSMUSIC",
                "exchange": "NSE",
                "asset_type": "EQUITY",
                "side": "BUY",
                "quantity": 10.0,
                "price": 768.0,
                "amount": 7680.0,
            }
        ],
        source="manual",
        db_path=db_path,
    )

    # Pull without force MUST be blocked and preserve the local transaction
    blocked = pull_data_from_cloud(
        db_path,
        repo_url="",
        stage_dir=tmp_path / "stage",
        backup_dir=backup_dir,
    )
    assert blocked["ok"] is False
    assert blocked.get("blocked") is True
    assert "1 transaction(s)" in str(blocked["message"])

    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE symbol = 'TIPSMUSIC'").fetchone()[0] == 1
    conn.close()

    # Pull with force=True explicitly overrides the safeguard
    forced = pull_data_from_cloud(
        db_path,
        repo_url="",
        stage_dir=tmp_path / "stage",
        backup_dir=backup_dir,
        force=True,
    )
    assert forced["ok"] is True
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE symbol = 'TIPSMUSIC'").fetchone()[0] == 0
    conn.close()
