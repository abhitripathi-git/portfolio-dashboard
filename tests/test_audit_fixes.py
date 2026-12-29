"""Regression tests covering SDE-3 architecture and financial domain audit fixes."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from core import market_data, server_control
from core.analytics import _simulate_transactions_vs_benchmark, compare_mf_vs_benchmark
from core.db import get_or_create_account, init_db, insert_transactions, upsert_mf_holdings
from core.mf_stewardship import _summarize_direct_equity_context, compute_portfolio_xray
from core.tax import compute_tax_summary


def test_mf_benchmark_transaction_replay_includes_sold_and_switched_funds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "mf_replay.db"
    init_db(db_path=db_path, seed_default_owners=True)
    acct = get_or_create_account("Tanu", "5paisa", db_path=db_path)

    # Buy WhiteOak (150346) on Jan 2 @ 100 -> rises to 110 (+10%) on Jan 10 ->
    # Switch SAME DAY into Invesco (120357) @ 200 -> rises to 210 (+5%) on Jan 20.
    insert_transactions(
        account_id=acct["id"],
        transactions=[
            {
                "trade_date": "2026-01-02",
                "symbol": "150346",
                "isin": "INF03VN01530",
                "asset_type": "MF",
                "side": "BUY",
                "quantity": 1000.0,
                "price": 100.0,
                "amount": 100000.0,
                "extra_data": {"scheme_name": "WhiteOak Capital Flexi Cap Fund"},
            },
            {
                "trade_date": "2026-01-10",
                "symbol": "150346",
                "isin": "INF03VN01530",
                "asset_type": "MF",
                "side": "SELL",
                "quantity": 1000.0,
                "price": 110.0,
                "amount": 110000.0,
                "extra_data": {"scheme_name": "WhiteOak Capital Flexi Cap Fund"},
            },
            {
                "trade_date": "2026-01-10",
                "symbol": "120357",
                "isin": "INF205K01MA0",
                "asset_type": "MF",
                "side": "BUY",
                "quantity": 550.0,
                "price": 200.0,
                "amount": 110000.0,
                "extra_data": {"scheme_name": "Invesco India Large & Mid Cap Fund"},
            },
        ],
        source="test",
        db_path=db_path,
    )
    # Only Invesco remains in live mf_holdings (WhiteOak is completely redeemed)
    upsert_mf_holdings(
        account_id=acct["id"],
        mf_holdings=[
            {
                "scheme_name": "Invesco India Large & Mid Cap Fund",
                "amfi_code": "120357",
                "isin": "INF205K01MA0",
                "units": 550.0,
                "avg_nav": 200.0,
                "invested_value": 110000.0,
                "as_of_date": "2026-01-20",
            }
        ],
        db_path=db_path,
    )

    dates = pd.to_datetime(["2026-01-02", "2026-01-10", "2026-01-20"])
    whiteoak_nav = pd.Series([100.0, 110.0, 110.0], index=dates)
    invesco_nav = pd.Series([190.0, 200.0, 210.0], index=dates)
    bench = pd.Series([1000.0, 1000.0, 1000.0], index=dates)

    def _fake_nav(code="", name="", start_date="", end_date=""):
        return whiteoak_nav if str(code) == "150346" else invesco_nav

    monkeypatch.setattr("core.analytics.fetch_mf_historical_nav", _fake_nav)
    monkeypatch.setattr("core.analytics._fetch_rolling_benchmark_tri", lambda *a, **k: (bench, "TRI (AMFI Index Fund)"))

    res_tx = compare_mf_vs_benchmark(
        owner="Tanu",
        benchmark_key="NIFTY_50",
        start_date="2026-01-02",
        end_date="2026-01-20",
        mode="transactions",
        db_path=db_path,
    )
    s = res_tx["summary"]
    assert s["mode"] == "mf_transactions"
    assert "WhiteOak Capital Flexi Cap Fund" in s["exited_funds_included"]
    # True compounded deployment: 100k -> 110k -> 115.5k (+15.5%), NOT stripped to +5%!
    assert s["portfolio_twr_pct"] == pytest.approx(15.5, abs=0.2)
    assert s["portfolio_simple_return_pct"] == pytest.approx(15.5, abs=0.2)
    assert s["total_capital_in"] == pytest.approx(100000.0, abs=1.0)
    assert s["total_gain_inr"] == pytest.approx(15500.0, abs=1.0)

    # Confirm explicit "holdings" mode still works as static backcast (excludes WhiteOak)
    res_h = compare_mf_vs_benchmark(
        owner="Tanu",
        benchmark_key="NIFTY_50",
        start_date="2026-01-02",
        end_date="2026-01-20",
        mode="holdings",
        db_path=db_path,
    )
    assert res_h["summary"]["mode"] == "mf_holdings"
    assert "WhiteOak Capital Flexi Cap Fund" not in res_h["included_symbols"]


def test_stewardship_excludes_mf_from_direct_equity() -> None:
    mixed_holdings = [
        {"asset_class": "EQUITY", "symbol": "INFY", "company_name": "Infosys Ltd", "region": "India", "current_value": 100_000.0},
        {"asset_class": "MF", "symbol": "153326", "company_name": "Helios Mid Cap", "region": "India", "current_value": 900_000.0},
    ]
    ctx = _summarize_direct_equity_context(mixed_holdings)
    assert "1" in ctx  # Only 1 India direct equity stock, NOT 2!
    assert "0.01 Cr" in ctx  # ₹1L, NOT ₹10L!

    schemes = [
        {
            "scheme_name": "Test MF",
            "current_value": 100_000.0,
            "all_holdings": [
                {"stock_key": "infosys", "company_name": "Infosys Ltd", "sector": "IT", "cap_bucket": "large", "weight_pct": 10.0}
            ],
        }
    ]
    xray = compute_portfolio_xray(schemes, direct_holdings=mixed_holdings)
    # combined_eq_base must be 100k (MF) + 100k (INFY direct) = 200k, NOT 1.1M
    infy_row = next(r for r in xray["direct_vs_mf_crowding"] if "Infosys" in r["company_name"])
    assert infy_row["combined_weight_pct"] == pytest.approx(55.0, abs=0.5)


def test_equity_dividend_not_double_counted_and_dps_ignored() -> None:
    idx = pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06"])
    # Price flat at 1000, missing on Jan 05 to verify DPS=10 does NOT overwrite last_known_price
    prices = pd.DataFrame({"TCS": [1000.0, float("nan"), 1000.0]}, index=idx)
    bench = pd.Series([100.0, 100.0, 100.0], index=idx)
    norm_txs = [
        {"account_id": 1, "date": date(2026, 1, 2), "symbol": "TCS", "side": "BUY", "adj_qty": 10.0, "adj_price": 1000.0, "amount": 10000.0, "fees": 0.0},
        {"account_id": 1, "date": date(2026, 1, 5), "symbol": "TCS", "side": "DIVIDEND", "adj_qty": 10.0, "adj_price": 10.0, "amount": 100.0, "fees": 0.0},
    ]
    res = _simulate_transactions_vs_benchmark(
        norm_txs=norm_txs,
        price_df=prices,
        bench_series=bench,
        owner_label="Abhishek",
        benchmark_key="NIFTY_50",
        benchmark_label="Nifty 50",
        start_iso="2026-01-02",
        end_iso="2026-01-06",
        included_symbols=["TCS"],
        excluded_list=[],
        warnings=[],
    )
    # No dividend double-count and DPS=10 did NOT crash Jan 05 valuation to ₹100
    assert res["summary"]["portfolio_twr_pct"] == pytest.approx(0.0, abs=0.01)
    assert res["timeseries"][1]["portfolio_value"] == pytest.approx(10000.0, abs=1.0)


def test_tax_sec87a_rebate_applies_when_slab_income_under_12l_with_ltcg() -> None:
    profile = {
        "gross_salary": 1_175_000.0,  # After 75k std deduction -> ₹11L normal slab income (<= ₹12L)
        "employer_nps": 0.0,
        "stcg_equity": 0.0,
        "ltcg_equity": 500_000.0,     # Total taxable income = ₹16L (> ₹12L)
        "fno_pnl": 0.0,
        "commodity_pnl": 0.0,
        "fno_comm_charges": 0.0,
        "dividend_income": 0.0,
        "bank_interest": 0.0,
        "epf_interest": 0.0,
        "other_income": 0.0,
    }
    out = compute_tax_summary(profile)
    # Normal slab tax on ₹11L is ₹50k -> fully rebated u/s 87A!
    # Only LTCG tax on (₹5L - ₹1.25L) * 12.5% = ₹46,875 + 4% cess = ₹48,750
    expected = (500_000.0 - 125_000.0) * 0.125 * 1.04
    assert out["total_tax_liability"] == pytest.approx(expected, abs=1.0)


def test_market_cache_key_consistency_and_sync_online_failure_propagation(monkeypatch: pytest.MonkeyPatch) -> None:
    market_data.clear_market_cache()
    market_data._CACHE.set(
        market_data._latest_price_key("TCS"),
        {"symbol": "TCS", "price": 4100.0, "prev_close": 4050.0, "yahoo_symbol": "TCS.NS"},
    )
    market_data._CACHE.set(
        market_data._mf_nav_key("120357", "Invesco"),
        {"amfi_code": "120357", "scheme_name": "Invesco", "nav": 146.5, "date": "23-12-2026"},
    )
    eq_out, mf_out, _, _ = market_data.get_cached_prices_only(["TCS"], [("120357", "Invesco")])
    assert eq_out["TCS"]["price"] == 4100.0
    assert mf_out[("120357", "Invesco")]["nav"] == 146.5

    # sync_online must return ok=False when Data Repo push fails even if code push succeeds
    monkeypatch.setattr(server_control, "sync_backup_to_cloud", lambda *a, **k: {"ok": True, "mode": "Drive", "message": "ok"})
    monkeypatch.setattr(server_control, "sync_code_to_github", lambda *a, **k: {"ok": True, "message": "pushed"})
    monkeypatch.setattr(server_control, "sync_data_to_github_private_repo", lambda *a, **k: {"ok": False, "message": "auth error"})
    res = server_control.sync_online(Path("/tmp/fake.db"))
    assert res["ok"] is False
