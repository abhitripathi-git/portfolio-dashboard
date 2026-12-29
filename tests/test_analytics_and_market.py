"""Tests for core.market_data, core.analytics, and core.overlap."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from core.analytics import compare_portfolio_vs_benchmark, compute_xirr, get_portfolio_snapshot
from core.db import (
    get_or_create_account,
    init_db,
    insert_transactions,
    save_symbol_alias,
    upsert_holdings,
    upsert_mf_holdings,
)
from core.market_data import (
    clear_market_cache,
    fetch_benchmark_series,
    fetch_historical_prices,
    fetch_latest_prices,
    fetch_mf_nav,
    fetch_stock_splits,
    resolve_yahoo_symbol,
)
from core.overlap import analyze_mf_stock_overlap


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_market_cache()
    yield
    clear_market_cache()


def test_compute_xirr_known_annual_and_irregular():
    # Invest 1000 on 2024-01-01, value 1150 on 2025-01-01 (366 days in 2024 leap year)
    rate = compute_xirr([(date(2024, 1, 1), -1000.0), (date(2025, 1, 1), 1150.0)])
    assert rate is not None
    assert abs(rate - 0.14956) < 1e-3

    # Multi-SIP positive return
    sip_rate = compute_xirr(
        [
            (date(2023, 1, 1), -10000.0),
            (date(2023, 7, 1), -10000.0),
            (date(2024, 1, 1), 22000.0),
        ]
    )
    assert sip_rate is not None
    assert 0.10 < sip_rate < 0.20

    # Negative return
    loss_rate = compute_xirr([(date(2024, 1, 1), -1000.0), (date(2025, 1, 1), 700.0)])
    assert loss_rate is not None
    assert abs(loss_rate - (-0.2993)) < 1e-3


def test_compute_xirr_invalid_cases():
    assert compute_xirr([]) is None
    assert compute_xirr([(date(2024, 1, 1), -1000.0)]) is None
    assert compute_xirr([(date(2024, 1, 1), -1000.0), (date(2024, 1, 1), 1200.0)]) is None
    assert compute_xirr([(date(2024, 1, 1), -1000.0), (date(2024, 6, 1), -500.0)]) is None


def test_resolve_yahoo_symbol_aliases_overrides_and_probe(tmp_path: Path):
    db_path = tmp_path / "test.db"
    init_db(db_path, seed_default_owners=False)
    save_symbol_alias("CUSTOMSCRIP", "CUSTOMSCRIP.BO", isin="INE001A01001", db_path=db_path)

    assert resolve_yahoo_symbol("CUSTOMSCRIP", db_path=db_path) == "CUSTOMSCRIP.BO"
    assert resolve_yahoo_symbol("RELIANCE", db_path=db_path) == "RELIANCE.NS"

    # Probe .NS failing then .BO succeeding
    def fake_ticker(sym):
        mock_t = MagicMock()
        if sym == "BSETEST.NS":
            mock_t.history.return_value = pd.DataFrame()
        elif sym == "BSETEST.BO":
            mock_t.history.return_value = pd.DataFrame(
                {"Close": [123.45]},
                index=pd.to_datetime(["2025-01-02"]),
            )
        return mock_t

    with patch("core.market_data.yf.Ticker", side_effect=fake_ticker):
        resolved = resolve_yahoo_symbol("BSETEST", db_path=db_path)
    assert resolved == "BSETEST.BO"


def test_fetch_latest_prices_and_missing_ticker(tmp_path: Path):
    db_path = tmp_path / "test.db"
    init_db(db_path, seed_default_owners=False)

    idx = pd.to_datetime(["2025-01-01", "2025-01-02"])
    cols = pd.MultiIndex.from_tuples([("Close", "RELIANCE.NS"), ("Close", "DELISTED.NS")])
    mock_df = pd.DataFrame([[1200.0, float("nan")], [1260.0, float("nan")]], index=idx, columns=cols)

    mock_ticker = MagicMock()
    mock_ticker.history.return_value = pd.DataFrame()

    with (
        patch("core.market_data.resolve_yahoo_symbol", side_effect=lambda s, **kw: f"{s}.NS"),
        patch("core.market_data.yf.download", return_value=mock_df),
        patch("core.market_data.yf.Ticker", return_value=mock_ticker),
    ):
        res = fetch_latest_prices(["RELIANCE", "DELISTED"], db_path=db_path)

    assert res["RELIANCE"]["price"] == 1260.0
    assert res["RELIANCE"]["prev_close"] == 1200.0
    assert res["RELIANCE"]["change_pct"] == 5.0
    assert res["RELIANCE"]["currency"] == "INR"
    assert res["DELISTED"]["price"] is None


def test_fetch_historical_prices_and_benchmark_fallback(tmp_path: Path):
    db_path = tmp_path / "test.db"
    init_db(db_path, seed_default_owners=False)

    idx = pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03"])
    cols = pd.MultiIndex.from_tuples([("Close", "TCS.NS"), ("Close", "INFY.NS")])
    mock_df = pd.DataFrame(
        [[4000.0, 1800.0], [4050.0, 1820.0], [4100.0, 1850.0]],
        index=idx,
        columns=cols,
    )

    with (
        patch("core.market_data.resolve_yahoo_symbol", side_effect=lambda s, **kw: f"{s}.NS"),
        patch("core.market_data.yf.download", return_value=mock_df) as dl_mock,
    ):
        hist = fetch_historical_prices(["TCS", "INFY"], "2025-01-01", "2025-01-03", db_path=db_path)

    assert list(hist.columns) == ["TCS", "INFY"]
    assert len(hist) == 3
    assert hist.loc[pd.Timestamp("2025-01-03"), "TCS"] == 4100.0
    assert dl_mock.call_args.kwargs["auto_adjust"] is True

    # Benchmark fallback: first ticker empty, second succeeds
    b_idx = pd.to_datetime(["2025-01-01", "2025-01-02"])
    b_df = pd.DataFrame(
        [[200.0], [210.0]],
        index=b_idx,
        columns=pd.MultiIndex.from_tuples([("Close", "MIDCAPETF.NS")]),
    )

    def bench_dl(tickers, **kwargs):
        if tickers == "NIFTYMIDCAP150.NS":
            return pd.DataFrame()
        return b_df

    mock_empty_ticker = MagicMock()
    mock_empty_ticker.history.return_value = pd.DataFrame()

    with (
        patch("core.market_data.yf.download", side_effect=bench_dl),
        patch("core.market_data.yf.Ticker", return_value=mock_empty_ticker),
    ):
        bench = fetch_benchmark_series("NIFTY_MIDCAP_150", "2025-01-01", "2025-01-02")

    assert len(bench) == 2
    assert bench.iloc[-1] == 210.0


def test_fetch_mf_nav_and_stock_splits(tmp_path: Path):
    fake_mf = MagicMock()
    fake_mf.get_scheme_codes.return_value = {
        "122639": "Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
        "122640": "Parag Parikh Flexi Cap Fund - Regular Plan - Growth",
    }
    fake_mf.get_scheme_quote.return_value = {
        "scheme_code": "122639",
        "scheme_name": "Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
        "plan": "Direct",
        "option": "Growth",
        "nav": "85.42",
        "last_updated": "24-Nov-2026",
    }

    with patch("core.market_data._get_mftool", return_value=fake_mf):
        nav = fetch_mf_nav(scheme_name="Parag Parikh Flexi Cap Fund Direct Growth")
    assert nav is not None
    assert nav["scheme_code"] == "122639"
    assert nav["nav"] == 85.42

    # Non-digit synthetic placeholders (SIF / GIFT) or unrelated boilerplate names must never fuzzy-match
    unrelated_schemes = {
        "138376": "PGIM India Equity Savings Fund - Direct Plan - Direct Growth",
        "135601": "PGIM India ELSS Tax Saver Fund - Direct Plan - Direct Growth",
    }
    fake_mf.get_scheme_codes.return_value = unrelated_schemes
    fake_mf.get_scheme_quote.return_value = None
    with patch("core.market_data._get_mftool", return_value=fake_mf):
        assert fetch_mf_nav(
            amfi_code="ALTIVA_SIF",
            scheme_name="Altiva Equity Ex-Top 100 Long-Short Fund - Direct Plan Growth (SIF)",
        ) is None
        assert fetch_mf_nav(
            scheme_name="Altiva Equity Ex-Top 100 Long-Short Fund - Direct Plan Growth (SIF)",
        ) is None

    # Stock splits with tz-aware index
    splits_series = pd.Series(
        [5.0, 2.0],
        index=pd.to_datetime(["2022-06-01", "2024-03-15"]).tz_localize("Asia/Kolkata"),
    )
    mock_t = MagicMock()
    mock_t.splits = splits_series
    with (
        patch("core.market_data.resolve_yahoo_symbol", return_value="TEST.NS"),
        patch("core.market_data.yf.Ticker", return_value=mock_t),
    ):
        s = fetch_stock_splits("TEST", start_date="2023-01-01", db_path=tmp_path / "x.db")
    assert len(s) == 1
    assert s.iloc[0] == 2.0


def test_portfolio_snapshot_owner_filter_and_exclusions(tmp_path: Path):
    db_path = tmp_path / "port.db"
    init_db(db_path, seed_default_owners=False)
    abhi = get_or_create_account("Abhishek", "5paisa", db_path=db_path)
    tanu = get_or_create_account("Tanu", "5paisa", db_path=db_path)

    upsert_holdings(
        abhi["id"],
        [
            {"symbol": "RELIANCE", "quantity": 10, "avg_price": 1000.0, "invested_value": 10000.0},
            {"symbol": "TCS", "quantity": 5, "avg_price": 3000.0, "invested_value": 15000.0},
        ],
        db_path=db_path,
    )
    upsert_holdings(
        tanu["id"],
        [{"symbol": "INFY", "quantity": 10, "avg_price": 1500.0, "invested_value": 15000.0}],
        db_path=db_path,
    )
    upsert_mf_holdings(
        abhi["id"],
        [
            {
                "folio_number": "F1",
                "scheme_name": "Parag Parikh Flexi Cap Fund Direct Growth",
                "amfi_code": "122639",
                "units": 100.0,
                "avg_nav": 50.0,
                "invested_value": 5000.0,
            }
        ],
        db_path=db_path,
    )

    mock_prices = {
        "RELIANCE": {"price": 1200.0, "prev_close": 1150.0, "change_pct": 4.3478, "yahoo_symbol": "RELIANCE.NS", "currency": "INR"},
        "TCS": {"price": 3400.0, "prev_close": 3350.0, "change_pct": 1.4925, "yahoo_symbol": "TCS.NS", "currency": "INR"},
        "INFY": {"price": 1600.0, "prev_close": 1600.0, "change_pct": 0.0, "yahoo_symbol": "INFY.NS", "currency": "INR"},
    }
    mock_nav = {
        "scheme_code": "122639",
        "scheme_name": "Parag Parikh Flexi Cap Fund Direct Growth",
        "nav": 80.0,
        "last_updated": "24-Nov-2026",
        "plan": "Direct",
        "option": "Growth",
    }

    with (
        patch("core.analytics.fetch_latest_prices", side_effect=lambda syms, **kw: {s: mock_prices[s] for s in syms}),
        patch("core.analytics.fetch_mf_nav", return_value=mock_nav),
    ):
        abhi_snap = get_portfolio_snapshot(owner="Abhishek", exclude_symbols=["TCS"], include_mf=True, db_path=db_path)
        combined_snap = get_portfolio_snapshot(owner=None, include_mf=False, db_path=db_path)

    # Abhishek excluding TCS: RELIANCE (12,000 on 10,000) + MF (8,000 on 5,000)
    assert abhi_snap["totals"]["invested"] == 15000.0
    assert abhi_snap["totals"]["current_value"] == 20000.0
    assert abhi_snap["totals"]["pnl"] == 5000.0
    assert abhi_snap["totals"]["holdings_count"] == 1
    assert abhi_snap["totals"]["mf_count"] == 1
    assert sum(h["weight_pct"] for h in abhi_snap["holdings"]) == pytest.approx(100.0, abs=0.05)

    # Combined equity only: RELIANCE (12,000) + TCS (17,000) + INFY (16,000) = 45,000
    assert combined_snap["totals"]["current_value"] == 45000.0
    assert combined_snap["totals"]["holdings_count"] == 3


def test_compare_portfolio_vs_benchmark_splits_and_fallback(tmp_path: Path):
    db_path = tmp_path / "bench.db"
    init_db(db_path, seed_default_owners=False)
    abhi = get_or_create_account("Abhishek", "5paisa", db_path=db_path)

    # Bought 10 shares @ 1000 on 2024-01-02; stock had a 1:5 split on 2024-02-01.
    # Yahoo auto_adjust=True price is 200 on 2024-01-02 and 240 on 2024-03-01 (+20%).
    insert_transactions(
        abhi["id"],
        [
            {
                "trade_date": "2024-01-02",
                "symbol": "SPLITCO",
                "side": "BUY",
                "quantity": 10.0,
                "price": 1000.0,
                "amount": 10000.0,
            }
        ],
        db_path=db_path,
    )

    dates = pd.to_datetime(["2024-01-02", "2024-02-01", "2024-03-01"])
    hist_df = pd.DataFrame({"SPLITCO": [200.0, 220.0, 240.0]}, index=dates)
    bench_s = pd.Series([100.0, 105.0, 110.0], index=dates, name="NIFTY_MIDCAP_150")
    splits_s = pd.Series([5.0], index=pd.to_datetime(["2024-02-01"]))

    with (
        patch("core.analytics.fetch_stock_splits", return_value=splits_s),
        patch("core.analytics.fetch_historical_prices", return_value=hist_df),
        patch("core.analytics.fetch_benchmark_series", return_value=bench_s),
    ):
        res = compare_portfolio_vs_benchmark(
            owner="Abhishek",
            benchmark_key="NIFTY_MIDCAP_150",
            start_date="2024-01-02",
            end_date="2024-03-01",
            adjust_for_splits=True,
            db_path=db_path,
        )

    summary = res["summary"]
    assert summary["mode"] == "transactions"
    assert summary["portfolio_end_value"] == 12000.0  # 10 * 5 * 240 = 12,000 (+20% on 10,000)
    assert summary["benchmark_matched_value"] == 11000.0  # +10% on 10,000
    assert summary["portfolio_twr_pct"] == 20.0
    assert summary["benchmark_twr_pct"] == 10.0
    assert summary["alpha_twr_pct"] == 10.0

    # Holdings fallback mode when no transactions exist for Tanu
    tanu = get_or_create_account("Tanu", "5paisa", db_path=db_path)
    upsert_holdings(
        tanu["id"],
        [{"symbol": "SPLITCO", "quantity": 50.0, "avg_price": 200.0, "invested_value": 10000.0}],
        db_path=db_path,
    )
    with (
        patch("core.analytics.fetch_historical_prices", return_value=hist_df),
        patch("core.analytics.fetch_benchmark_series", return_value=bench_s),
    ):
        fb = compare_portfolio_vs_benchmark(
            owner="Tanu",
            benchmark_key="NIFTY_MIDCAP_150",
            start_date="2024-01-02",
            end_date="2024-03-01",
            db_path=db_path,
        )
    assert fb["summary"]["mode"] == "holdings_fallback"
    assert fb["summary"]["portfolio_start_value"] == 10000.0
    assert fb["summary"]["portfolio_end_value"] == 12000.0


def test_analyze_mf_stock_overlap(tmp_path: Path):
    db_path = tmp_path / "overlap.db"
    init_db(db_path, seed_default_owners=False)
    abhi = get_or_create_account("Abhishek", "5paisa", db_path=db_path)

    upsert_holdings(
        abhi["id"],
        [
            {"symbol": "HDFCBANK", "quantity": 10, "avg_price": 1500.0, "invested_value": 15000.0},
            {"symbol": "INFY", "quantity": 10, "avg_price": 1500.0, "invested_value": 15000.0},
        ],
        db_path=db_path,
    )
    upsert_mf_holdings(
        abhi["id"],
        [
            {
                "folio_number": "1",
                "scheme_name": "UTI Nifty 50 Index Fund - Direct Growth",
                "amfi_code": "120716",
                "units": 100.0,
                "avg_nav": 100.0,
                "invested_value": 10000.0,
            },
            {
                "folio_number": "2",
                "scheme_name": "Custom Active Flexi Cap Fund",
                "amfi_code": "999001",
                "units": 100.0,
                "avg_nav": 100.0,
                "invested_value": 10000.0,
                "extra_data": {"constituents": {"HDFCBANK": 8.0, "ICICIBANK": 7.0}},
            },
            {
                "folio_number": "3",
                "scheme_name": "Unmapped Mid Cap Fund - Direct Growth",
                "amfi_code": "999002",
                "units": 100.0,
                "avg_nav": 100.0,
                "invested_value": 10000.0,
            },
        ],
        db_path=db_path,
    )

    mock_prices = {
        "HDFCBANK": {"price": 1600.0, "prev_close": 1600.0, "change_pct": 0.0, "yahoo_symbol": "HDFCBANK.NS", "currency": "INR"},
        "INFY": {"price": 1600.0, "prev_close": 1600.0, "change_pct": 0.0, "yahoo_symbol": "INFY.NS", "currency": "INR"},
    }

    with (
        patch("core.analytics.fetch_latest_prices", return_value=mock_prices),
        patch("core.analytics.fetch_mf_nav", return_value=None),  # value MFs at 10,000 cost
        patch("core.overlap._fetch_scheme_metadata", return_value={"scheme_category": "Mid Cap Fund"}),
        patch(
            "core.overlap._fetch_nse_index_constituents",
            return_value={"HDFCBANK": 12.0, "RELIANCE": 10.0, "INFY": 6.0},
        ),
    ):
        ov = analyze_mf_stock_overlap(owner="Abhishek", db_path=db_path)

    assert ov["summary"]["overlapping_direct_stocks_count"] == 2
    assert ov["summary"]["funds_with_constituents"] == 2
    assert ov["summary"]["funds_without_constituents"] == 1

    # HDFCBANK direct = 16,000; MF implied = 12% of 10,000 (1,200) + 8% of 10,000 (800) = 2,000
    hdfc_row = next(r for r in ov["direct_vs_mf"] if r["symbol"] == "HDFCBANK")
    assert hdfc_row["direct_value"] == 16000.0
    assert hdfc_row["mf_implied_value"] == 2000.0
    assert hdfc_row["total_effective_value"] == 18000.0

    # Matrix: UTI Nifty 50 vs Custom Active shares HDFCBANK min(12.0, 8.0) = 8.0%
    mat = ov["mf_overlap_matrix"]["matrix"]
    assert mat["UTI Nifty 50 Index Fund - Direct Growth"]["Custom Active Flexi Cap Fund"] == 8.0
    # Unmapped fund must be None (not fabricated!)
    assert mat["UTI Nifty 50 Index Fund - Direct Growth"]["Unmapped Mid Cap Fund - Direct Growth"] is None


def test_compare_mf_vs_benchmark(tmp_path: Path):
    from core.analytics import compare_mf_vs_benchmark

    db_path = tmp_path / "mf_bench.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acc = get_or_create_account("Abhishek", broker="CDSL", db_path=db_path)
    upsert_mf_holdings(
        account_id=acc["id"],
        mf_holdings=[
            {
                "folio_number": "F1",
                "scheme_name": "Capitalmind Flexi Cap Fund",
                "amfi_code": "153738",
                "units": 1000.0,
                "avg_nav": 10.0,
                "invested_value": 10000.0,
                "as_of_date": "2026-11-25",
            },
            {
                "folio_number": "F2",
                "scheme_name": "ICICI Prudential NASDAQ 100 Index Fund",
                "amfi_code": "149219",
                "units": 100.0,
                "avg_nav": 20.0,
                "invested_value": 2000.0,
                "as_of_date": "2026-11-25",
            },
        ],
        db_path=db_path,
    )

    dates = pd.to_datetime(["2026-11-10", "2026-11-17", "2026-11-24"])
    nav_153738 = pd.Series([10.0, 10.5, 11.0], index=dates)
    nav_149219 = pd.Series([20.0, 21.0, 22.0], index=dates)
    bench_s = pd.Series([1000.0, 1020.0, 1050.0], index=dates)

    def _fake_mf_hist(amfi_code="", scheme_name="", start_date=None, end_date=None):
        return nav_153738 if amfi_code == "153738" else nav_149219

    with (
        patch("core.analytics.fetch_mf_historical_nav", side_effect=_fake_mf_hist),
        patch("core.analytics._fetch_rolling_benchmark_tri", return_value=(bench_s, "TRI (AMFI Index Fund)")),
    ):
        all_res = compare_mf_vs_benchmark(
            owner="Abhishek",
            benchmark_key="NIFTY_50",
            start_date="2026-11-10",
            end_date="2026-11-24",
            scheme_filter="ALL",
            db_path=db_path,
        )
        single_res = compare_mf_vs_benchmark(
            owner="Abhishek",
            benchmark_key="NIFTY_50",
            start_date="2026-11-10",
            end_date="2026-11-24",
            scheme_filter="153738",
            db_path=db_path,
        )

    assert all_res["summary"]["portfolio_start_value"] == pytest.approx(12000.0)
    assert all_res["summary"]["portfolio_end_value"] == pytest.approx(13200.0)
    assert all_res["summary"]["portfolio_twr_pct"] == pytest.approx(10.0)
    assert all_res["summary"]["benchmark_twr_pct"] == pytest.approx(5.0)
    assert all_res["summary"]["alpha_twr_pct"] == pytest.approx(5.0)
    assert all_res["summary"]["benchmark_source"] == "TRI (AMFI Index Fund)"
    assert any("AMFI Direct-Growth Index Fund NAV" in w for w in all_res["warnings"])
    assert not any("Price Return Index (PRI)" in w for w in all_res["warnings"])
    assert single_res["summary"]["portfolio_end_value"] == pytest.approx(11000.0)
    assert len(single_res["included_symbols"]) == 1


def test_cap_distribution_and_gemini_refresh(tmp_path: Path):
    """Verify cap_allocations DB cache, value-weighted cap math across segments, and Gemini JSON import."""
    import json
    from types import SimpleNamespace
    from core.analytics import compute_cap_distribution
    from core.db import init_db, query_cap_allocations
    from core.gemini_chat import fetch_cap_allocations_via_gemini

    db_path = tmp_path / "cap.db"
    init_db(db_path, seed_default_owners=False)

    holdings = [
        {"asset_class": "EQUITY", "symbol": "RELIANCE", "company_name": "Reliance Industries", "region": "India", "advisory_source": "RC Capital", "current_value": 60000.0},
        {"asset_class": "EQUITY", "symbol": "SMALLCO", "company_name": "Small Cap Co", "region": "India", "advisory_source": "Fintrekk Capital", "current_value": 40000.0},
        {"asset_class": "MF", "scheme_name": "Flexi Cap Fund", "region": "India", "advisory_source": "Self", "current_value": 100000.0},
        {"asset_class": "EQUITY", "symbol": "LIQUIDETF", "company_name": "Liquid ETF", "region": "India", "advisory_source": "Self", "current_value": 100000.0},
        {"asset_class": "EQUITY", "symbol": "MON100", "company_name": "MOMF NASDAQ 100 ETF", "region": "Foreign", "advisory_source": "Self", "current_value": 500000.0},
        {"asset_class": "MF", "scheme_name": "Parag Parikh IFSC NASDAQ 100 FoF", "region": "Foreign", "advisory_source": "Self", "current_value": 200000.0},
    ]

    fake_payload = {
        "RELIANCE": {"large": 100, "mid": 0, "small": 0, "other": 0},
        "SMALLCO": {"large": 0, "mid": 0, "small": 100, "other": 0},
        "FLEXI CAP FUND": {"large": 60, "mid": 30, "small": 10, "other": 0},
        "LIQUIDETF": {"large": 0, "mid": 0, "small": 0, "other": 100},
    }

    class FakeModels:
        def generate_content(self, model, contents, config):
            return SimpleNamespace(text=json.dumps(fake_payload))

    class FakeClient:
        def __init__(self, api_key: str):
            self.models = FakeModels()

    with patch("google.genai.Client", FakeClient):
        res = fetch_cap_allocations_via_gemini(
            holdings=holdings,
            api_key="fake-key",
            db_path=db_path,
        )

    assert res["saved"] == 4
    cap_map = query_cap_allocations(db_path=db_path)
    assert len(cap_map) == 4

    all_dist = compute_cap_distribution(holdings, cap_map, segment="All Combined")
    # Total = 1,000,000: Large = 120k (12%), Mid = 30k (3%), Small = 50k (5%), Cash = 100k (10%), Foreign = 700k (70%)
    assert all_dist["large_pct"] == pytest.approx(12.0)
    assert all_dist["mid_pct"] == pytest.approx(3.0)
    assert all_dist["small_pct"] == pytest.approx(5.0)
    assert all_dist["cash_pct"] == pytest.approx(10.0)
    assert all_dist["foreign_pct"] == pytest.approx(70.0)
    assert all_dist["coverage_pct"] == pytest.approx(100.0)
    assert all_dist["mapped_count"] == 6

    eq_dist = compute_cap_distribution(holdings, cap_map, segment="Equities Only")
    # Equity Total = 700,000: RELIANCE 60k Large, SMALLCO 40k Small, LIQUIDETF 100k Cash, MON100 500k Foreign
    assert eq_dist["large_pct"] == pytest.approx(60000 / 700000 * 100, abs=0.05)
    assert eq_dist["small_pct"] == pytest.approx(40000 / 700000 * 100, abs=0.05)
    assert eq_dist["cash_pct"] == pytest.approx(100000 / 700000 * 100, abs=0.05)
    assert eq_dist["foreign_pct"] == pytest.approx(500000 / 700000 * 100, abs=0.05)

    mf_dist = compute_cap_distribution(holdings, cap_map, segment="Mutual Funds Only")
    # MF Total = 300,000: Flexi (60k L, 30k M, 10k S), PPFAS GIFT 200k Foreign
    assert mf_dist["large_pct"] == pytest.approx(20.0)
    assert mf_dist["mid_pct"] == pytest.approx(10.0)
    assert mf_dist["small_pct"] == pytest.approx(3.33, abs=0.05)
    assert mf_dist["foreign_pct"] == pytest.approx(66.67, abs=0.05)

    rc_dist = compute_cap_distribution(holdings, cap_map, segment="RC Capital")
    assert rc_dist["large_pct"] == pytest.approx(100.0)
    assert rc_dist["total_count"] == 1


def test_mf_usd_conversion_and_usd_xirr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify USD-denominated MF holdings & transactions convert cleanly to INR in snapshot and XIRR."""
    import core.analytics as analytics
    from core.db import get_or_create_account, init_db, insert_transactions, upsert_mf_holdings

    db_path = tmp_path / "mf_usd.db"
    init_db(db_path, seed_default_owners=False)
    acc = get_or_create_account("Abhishek", broker="PPFAS IFSC", account_name="PPFAS GIFT", db_path=db_path)

    upsert_mf_holdings(
        acc["id"],
        [
            {
                "folio_number": "10004193",
                "scheme_name": "Parag Parikh IFSC NASDAQ 100 FoF",
                "amfi_code": "PPFAS_GIFT",
                "units": 100.0,
                "avg_nav": 100.0,
                "invested_value": 10000.0,
                "as_of_date": "2026-11-26",
                "region": "Foreign",
                "extra_data": {"cost_currency": "USD", "live_currency": "USD", "manual_ltp": 110.0},
            }
        ],
        db_path=db_path,
    )
    insert_transactions(
        acc["id"],
        [
            {
                "trade_date": "2025-11-26",
                "symbol": "PPFAS_GIFT",
                "exchange": "IFSC",
                "asset_type": "MF",
                "side": "BUY",
                "quantity": 100.0,
                "price": 100.0,
                "amount": 10000.0,
                "extra_data": {"currency": "USD"},
            }
        ],
        db_path=db_path,
    )

    monkeypatch.setattr(analytics, "fetch_usdinr_rate", lambda: 90.0)
    snap = analytics.get_portfolio_snapshot(owner="Abhishek", db_path=db_path)
    mf = snap["mf_holdings"][0]
    assert mf["invested_value"] == pytest.approx(900000.0)
    assert mf["current_value"] == pytest.approx(990000.0)
    assert mf["unrealized_pnl_pct"] == pytest.approx(10.0)
    # 1 year hold from 2025-11-26 to 2026-11-26 (+10% gain in both USD & INR) -> XIRR ~ 10%
    assert snap["totals"]["xirr"] == pytest.approx(0.10, abs=0.01)


def test_single_flight_warmup_ttl_failure_and_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify warmup single-flight sharing, TTL expiration, failure cleanup, and MF key alignment."""
    import threading
    import time
    import ui.data_service as ds

    db_path = tmp_path / "warm.db"
    db_path.write_bytes(b"")  # exists check

    with ds._BG_LOCK:
        ds._BG_BENCH_RESULTS.clear()
        ds._BG_INFLIGHT_FUTURES.clear()

    # 1. Verify Equity & MF warmup share NIFTY_MIDCAP_150 (matching tab_benchmark defaults)
    specs = ds.default_warmup_specs(owner="Abhishek", db_path=db_path, version=1)
    assert [s[0][0] for s in specs] == ["eq", "eq", "mf"]
    assert all(s[0][2] == "NIFTY_MIDCAP_150" for s in specs)

    # 2. Verify concurrent callers join the single in-flight Future instead of duplicating work
    call_count = 0
    started = threading.Event()
    proceed = threading.Event()

    def slow_compute():
        nonlocal call_count
        call_count += 1
        started.set()
        proceed.wait(timeout=2.0)
        return {"summary": {"ok": True}, "calls": call_count}

    key = ("eq", "Abhishek", "NIFTY_MIDCAP_150", "2025-11-26", "2026-11-26", (), True, str(db_path), 1, None, None)
    ds._run_or_join_single_flight(key, slow_compute, wait=False)
    assert started.wait(timeout=1.0)
    proceed.set()
    res = ds._run_or_join_single_flight(key, slow_compute, wait=True)
    assert call_count == 1
    assert res == {"summary": {"ok": True}, "calls": 1}

    # 3. Verify TTL expiration clears stale entries cleanly
    with ds._BG_LOCK:
        ds._BG_BENCH_RESULTS[key] = (time.monotonic() - (ds._BG_TTL_SECONDS + 5), {"stale": True})
    res_fresh = ds._run_or_join_single_flight(key, lambda: {"stale": False}, wait=True)
    assert res_fresh == {"stale": False}

    # 4. Verify failures remove key from _BG_INFLIGHT_FUTURES so retries succeed
    fail_key = ("mf", "Abhishek", "NIFTY_MIDCAP_150", "2025-11-26", "2026-11-26", "ALL", str(db_path), 1)
    with pytest.raises(RuntimeError):
        ds._run_or_join_single_flight(fail_key, lambda: (_ for _ in ()).throw(RuntimeError("boom")), wait=True)
    with ds._BG_LOCK:
        assert fail_key not in ds._BG_INFLIGHT_FUTURES
    assert ds._run_or_join_single_flight(fail_key, lambda: {"recovered": True}, wait=True) == {"recovered": True}


def test_per_account_baseline_replay_and_cas_tx_persistence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify per-account baseline replay isolates accounts and import_cams_cas persists MF transactions with dedup."""
    import pandas as pd
    import core.analytics as analytics
    from core.db import get_or_create_account, init_db, insert_transactions, query_transactions, upsert_holding_baselines
    from ingestion.cams_cas import import_cams_cas

    db_path = tmp_path / "per_acct.db"
    init_db(db_path, seed_default_owners=False)

    acc1 = get_or_create_account("Abhishek", broker="5paisa", account_name="A1", db_path=db_path)
    acc2 = get_or_create_account("Tanu", broker="5paisa", account_name="A2", db_path=db_path)

    # Account 1 has a baseline on 2026-01-05 (10 shares of ALPHA, including pre-existing 10 before window)
    upsert_holding_baselines(
        acc1["id"],
        [{"symbol": "ALPHA", "quantity": 10.0, "avg_price": 100.0, "as_of_date": "2026-01-05"}],
        db_path=db_path,
    )
    # Account 2 has NO baseline, and bought 5 shares of ALPHA on 2026-01-02 + 5 shares on 2026-01-04
    insert_transactions(
        acc2["id"],
        [
            {"trade_date": "2026-01-02", "symbol": "ALPHA", "side": "BUY", "quantity": 5.0, "price": 100.0, "amount": 500.0},
            {"trade_date": "2026-01-04", "symbol": "ALPHA", "side": "BUY", "quantity": 5.0, "price": 100.0, "amount": 500.0},
        ],
        db_path=db_path,
    )

    dates = pd.date_range("2026-01-01", "2026-01-06", freq="D")
    monkeypatch.setattr(analytics, "fetch_historical_prices", lambda *_a, **_kw: pd.DataFrame({"ALPHA": [100.0] * len(dates)}, index=dates))
    monkeypatch.setattr(analytics, "fetch_benchmark_series", lambda *_a, **_kw: pd.Series([100.0] * len(dates), index=dates))
    monkeypatch.setattr(analytics, "_build_split_multiplier_fn", lambda *_a, **_kw: {})

    res = analytics.compare_portfolio_vs_benchmark(
        owner=None,
        start_date="2026-01-03",
        end_date="2026-01-06",
        adjust_for_splits=False,
        db_path=db_path,
    )
    # On 2026-01-03: Acc1 has 10 shares (from baseline), Acc2 has 5 shares (from 2026-01-02 BUY) => 1500
    # On 2026-01-04..06: Acc2 adds 5 shares => 2000 ending value
    assert res["summary"]["portfolio_start_value"] == pytest.approx(1500.0)
    assert res["summary"]["portfolio_end_value"] == pytest.approx(2000.0)

    # Verify import_cams_cas persists parsed mf_transactions with dedup on repeat import
    import ingestion.cams_cas as cas_mod
    monkeypatch.setattr(
        cas_mod,
        "parse_cams_cas",
        lambda *_a, **_kw: {
            "mf_holdings": [{"scheme_name": "Test MF", "folio_number": "F1", "amfi_code": "123456", "units": 10.0, "avg_nav": 100.0, "invested_value": 1000.0}],
            "mf_transactions": [{"trade_date": "2026-01-10", "symbol": "123456", "isin": "INF0001", "asset_type": "MF", "side": "BUY", "quantity": 10.0, "price": 100.0, "amount": 1000.0}],
            "investor_info": {},
            "statement_period": {},
            "warnings": [],
        },
    )
    r1 = import_cams_cas(b"dummy", "cas.csv", owner="Abhishek", db_path=db_path)
    assert r1["transactions_inserted"] == 1
    assert r1["transactions_skipped"] == 0
    r2 = import_cams_cas(b"dummy", "cas.csv", owner="Abhishek", db_path=db_path)
    assert r2["transactions_inserted"] == 0
    assert r2["transactions_skipped"] == 1
    assert len(query_transactions(owner="Abhishek", db_path=db_path)) == 1


def test_rolling_and_drawdown_lab_vectorized(monkeypatch: pytest.MonkeyPatch):
    """Verify vectorized rolling returns, drawdown recovery, short-history handling, and parallel lab wrapper."""
    import pandas as pd
    import core.analytics as analytics

    # 2+ years of daily points: rises 100 -> 150, drops to 120 (-20% DD), recovers to 150, ends at 165
    dates = pd.date_range("2024-01-01", "2026-06-30", freq="D")
    vals = []
    for d in dates:
        if d <= pd.Timestamp("2024-12-31"):
            frac = (d - pd.Timestamp("2024-01-01")).days / 365.0
            vals.append(100.0 + 50.0 * frac)
        elif d <= pd.Timestamp("2025-03-31"):
            frac = (d - pd.Timestamp("2024-12-31")).days / 90.0
            vals.append(150.0 - 30.0 * frac)  # trough 120 on 2025-03-31 (-20.0%)
        else:
            frac = (d - pd.Timestamp("2025-03-31")).days / 456.0
            vals.append(120.0 + 45.0 * frac)
    ser = pd.Series(vals, index=dates)

    res_1y = analytics.compute_rolling_and_drawdown(ser, window_years=1)
    assert res_1y["has_data"] is True
    assert res_1y["drawdown"]["max_dd_pct"] == pytest.approx(-20.0, abs=0.2)
    assert res_1y["drawdown"]["trough_date"] == "2025-03-31"
    assert res_1y["drawdown"]["recovery_days"] is not None and res_1y["drawdown"]["recovery_days"] > 0
    assert res_1y["rolling"]["obs_count"] > 400
    assert res_1y["rolling"]["min_pct"] < 0.0
    assert res_1y["rolling"]["max_pct"] > 30.0

    # Short (<1Y) series returns drawdown cleanly and rolling=None
    short_res = analytics.compute_rolling_and_drawdown(ser.iloc[:120], window_years=1)
    assert short_res["has_data"] is True
    assert short_res["rolling"] is None
    assert short_res["drawdown"] is not None

    # End-to-end wrapper reusing cached fetchers
    monkeypatch.setattr(analytics, "fetch_mf_historical_nav", lambda *_a, **_kw: ser)
    monkeypatch.setattr(analytics, "fetch_benchmark_series", lambda *_a, **_kw: ser * 0.9)
    lab = analytics.build_rolling_drawdown_lab("151753", scheme_name="Samco Active", benchmark_key="NIFTY_500", window_years=1)
    assert lab["amfi_code"] == "151753"
    assert lab["fund"]["rolling"]["obs_count"] > 400
    assert lab["benchmark"]["rolling"]["obs_count"] > 400

    # Test all datetime resolutions ([s], [ms], [us], [ns]) + 6M window (catches Pandas 3.x merge_asof bug)
    for unit in ("s", "ms", "us", "ns"):
        ser_u = pd.Series(vals, index=dates.astype(f"datetime64[{unit}]"))
        r_6m = analytics.compute_rolling_and_drawdown(ser_u, window_days=182, window_label="6M")
        assert r_6m["has_data"] is True
        assert r_6m["window_label"] == "6M"
        assert r_6m["rolling"]["obs_count"] > 600

    with pytest.raises(ValueError, match="numeric AMFI"):
        analytics.build_rolling_drawdown_lab("INVALID")


def test_mf_hist_nav_vectorized_parse_and_singleflight(tmp_path: Path, monkeypatch):
    """Verify vectorized AMFI parsing, cache slicing, and singleflight deduplication across threads."""
    from concurrent.futures import ThreadPoolExecutor
    import time
    from core import market_data

    market_data._CACHE.clear()
    monkeypatch.setattr(market_data, "_MF_HIST_DISK_DIR", tmp_path / "mf_cache")
    calls = {"n": 0}

    class _FakeResp:
        status_code = 200

        def json(self):
            return {
                "data": [
                    {"date": "29-12-2026", "nav": "1,234.50"},
                    {"date": "28-12-2026", "nav": "1200.00"},
                    {"date": "bad-date", "nav": "999"},
                    {"date": "27-12-2026", "nav": "0"},
                    {"date": "01-12-2026", "nav": "1100.00"},
                ]
            }

    class _FakeSession:
        def get(self, url, timeout=12):
            calls["n"] += 1
            time.sleep(0.05)
            return _FakeResp()

    monkeypatch.setattr(market_data, "_get_http_session", lambda: _FakeSession())

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(
                lambda _: market_data.fetch_mf_historical_nav("999001", start_date="2026-12-20", end_date="2026-12-29"),
                range(6),
            )
        )

    assert calls["n"] == 1
    for s in results:
        assert len(s) == 2
        assert float(s.iloc[0]) == pytest.approx(1200.0)
        assert float(s.iloc[-1]) == pytest.approx(1234.5)
    # Full cached history still available for wider window slice with zero extra HTTP call
    full = market_data.fetch_mf_historical_nav("999001")
    assert calls["n"] == 1
    assert len(full) == 3
    # Mutating returned slice must not mutate cached Series
    full.iloc[0] = 1.0
    assert float(market_data.fetch_mf_historical_nav("999001").iloc[0]) == pytest.approx(1100.0)
    market_data._CACHE.clear()


def test_mf_peer_comparison_1m_and_tri_fallback(tmp_path: Path, monkeypatch):
    """Verify Section 3 1M window, 1M/6M category medians, and AMFI TRI coverage fallback."""
    from core import analytics

    db_path = tmp_path / "mf_peer_1m.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acc = get_or_create_account("Abhishek", broker="CDSL", db_path=db_path)
    upsert_mf_holdings(
        account_id=acc["id"],
        mf_holdings=[
            {
                "folio_number": "F1",
                "scheme_name": "Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
                "amfi_code": "122639",
                "units": 100.0,
                "avg_nav": 80.0,
                "invested_value": 8000.0,
                "as_of_date": "2026-12-29",
            }
        ],
        db_path=db_path,
    )

    dates = pd.bdate_range("2023-12-01", "2026-12-29")
    vals = 100.0 * (1.0005 ** pd.Series(range(len(dates))))
    ser = pd.Series(vals.to_numpy(dtype=float), index=dates)

    yahoo_calls = {"n": 0}

    def _fake_yahoo(bkey, start_date=None, end_date=None):
        yahoo_calls["n"] += 1
        old_dates = pd.bdate_range("2016-01-01", "2026-12-29")
        return pd.Series(100.0, index=old_dates)

    monkeypatch.setattr(analytics, "fetch_mf_historical_nav", lambda *_a, **_kw: ser)
    monkeypatch.setattr(analytics, "fetch_benchmark_series", _fake_yahoo)

    # Recent 1M window uses AMFI TRI directly without touching Yahoo
    res = analytics.build_mf_peer_comparison(owner="Abhishek", window="1M", db_path=db_path, end_date="2026-12-29")
    assert res["window"] == "1M"
    assert yahoo_calls["n"] == 0
    assert all(v == "TRI (AMFI Index Fund)" for v in res["benchmark_sources"].values())
    mf_rows = [r for r in res["scoreboard"] if r["type"] != "Index"]
    assert mf_rows
    assert mf_rows[0]["ret_1m_pct"] is not None
    assert mf_rows[0]["ret_6m_pct"] is not None
    assert mf_rows[0]["cat_median_1m_pct"] is not None
    assert mf_rows[0]["cat_median_6m_pct"] is not None

    # Pre-launch start falls back to Yahoo PRI when Yahoo has earlier history
    tri_ser, tri_src = analytics._fetch_rolling_benchmark_tri("NIFTY_MIDCAP_150", "2016-01-01", "2026-12-29")
    assert tri_src == "PRI (Yahoo fallback)"
    assert yahoo_calls["n"] == 1
    assert pd.Timestamp(tri_ser.index.min()) < pd.Timestamp("2019-09-11")


def test_amfi_market_clock_ttl_edge_cases():
    """Verify dynamic IST AMFI publish TTL across weekday, 11 PM window, Friday night, weekend, and stale data."""
    from datetime import date, datetime
    from core.market_data import _IST, _is_amfi_nav_fresh, seconds_until_next_amfi_publish

    # Tuesday 10:00 AM IST with Monday's NAV -> sleep ~13h until Tue 23:00 IST
    tue_10am = datetime(2026, 12, 29, 10, 0, tzinfo=_IST)
    assert _is_amfi_nav_fresh(date(2026, 12, 28), now_ist=tue_10am) is True
    assert seconds_until_next_amfi_publish(date(2026, 12, 28), now_ist=tue_10am) == 13 * 3600

    # Tuesday 23:15 IST before Tuesday's NAV lands -> retry in 15 min (900s)
    tue_2315 = datetime(2026, 12, 29, 23, 15, tzinfo=_IST)
    assert _is_amfi_nav_fresh(date(2026, 12, 28), now_ist=tue_2315) is False
    assert seconds_until_next_amfi_publish(date(2026, 12, 28), now_ist=tue_2315) == 900

    # Tuesday 23:15 IST after Tuesday's NAV lands -> sleep 23h45m until Wed 23:00 IST
    assert _is_amfi_nav_fresh(date(2026, 12, 29), now_ist=tue_2315) is True
    assert seconds_until_next_amfi_publish(date(2026, 12, 29), now_ist=tue_2315) == (23 * 3600 + 45 * 60)

    # Friday 23:15 IST with Friday's NAV -> sleep ~71h45m until Monday 23:00 IST
    fri_2315 = datetime(2026, 12, 25, 23, 15, tzinfo=_IST)
    assert _is_amfi_nav_fresh(date(2026, 12, 25), now_ist=fri_2315) is True
    assert seconds_until_next_amfi_publish(date(2026, 12, 25), now_ist=fri_2315) == (71 * 3600 + 45 * 60)

    # Saturday 14:00 IST with Friday's NAV -> sleep 57h until Monday 23:00 IST
    sat_1400 = datetime(2026, 12, 26, 14, 0, tzinfo=_IST)
    assert _is_amfi_nav_fresh(date(2026, 12, 25), now_ist=sat_1400) is True
    assert seconds_until_next_amfi_publish(date(2026, 12, 25), now_ist=sat_1400) == 57 * 3600

    # Genuinely stale (>4d gap on weekday morning) -> retry in 1h (3600s)
    assert seconds_until_next_amfi_publish(date(2026, 12, 20), now_ist=tue_10am) == 3600


def test_mf_hist_disk_cache_swr_and_cross_warm(tmp_path: Path, monkeypatch):
    """Verify atomic JSON.gz disk cache, cross-warming fetch_mf_nav, corrupt recovery, SWR, and 429 guard."""
    from datetime import date, timedelta
    import time
    from core import market_data

    cache_dir = tmp_path / "mf_disk"
    monkeypatch.setattr(market_data, "_MF_HIST_DISK_DIR", cache_dir)
    market_data._CACHE.clear()

    today_str = date.today().strftime("%d-%m-%Y")
    prev_str = (date.today() - timedelta(days=1)).strftime("%d-%m-%Y")
    http_calls = {"hist": 0, "latest": 0}
    mftool_calls = {"n": 0}
    mode = {"status": 200, "stale": False}

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeSession:
        def get(self, url, timeout=12):
            if url.endswith("/latest"):
                http_calls["latest"] += 1
                return _FakeResp(mode["status"], {})
            http_calls["hist"] += 1
            if mode["status"] != 200:
                return _FakeResp(mode["status"], {})
            d_latest = (date.today() - timedelta(days=10)).strftime("%d-%m-%Y") if mode["stale"] else today_str
            return _FakeResp(
                200,
                {
                    "meta": {"scheme_code": 999002, "scheme_name": "Test Direct Plan Growth"},
                    "data": [
                        {"date": d_latest, "nav": "125.50"},
                        {"date": prev_str if not mode["stale"] else (date.today() - timedelta(days=11)).strftime("%d-%m-%Y"), "nav": "120.00"},
                    ],
                },
            )

    class _FakeMftool:
        def get_scheme_historical_nav(self, code, as_json=False):
            mftool_calls["n"] += 1
            return {}

    monkeypatch.setattr(market_data, "_get_http_session", lambda: _FakeSession())
    monkeypatch.setattr(market_data, "_get_mftool", lambda: _FakeMftool())

    # 1. Cold fetch writes disk cache AND cross-warms fetch_mf_nav (0 /latest calls!)
    s1 = market_data.fetch_mf_historical_nav("999002", scheme_name="Test Direct Plan Growth")
    assert len(s1) == 2
    assert http_calls["hist"] == 1
    assert (cache_dir / "999002.json.gz").exists()
    spot = market_data.fetch_mf_nav("999002", scheme_name="Test Direct Plan Growth")
    assert spot is not None and spot["nav"] == pytest.approx(125.5)
    assert http_calls["latest"] == 0

    # 2. Simulate full app restart (_CACHE cleared) -> loads from disk with 0 HTTP calls!
    market_data._CACHE.clear()
    s2 = market_data.fetch_mf_historical_nav("999002")
    assert len(s2) == 2
    assert http_calls["hist"] == 1
    spot2 = market_data.fetch_mf_nav("999002")
    assert spot2 is not None and spot2["nav"] == pytest.approx(125.5)
    assert http_calls["latest"] == 0

    # 3. Corrupt disk file is silently removed and recovered cleanly from HTTP
    market_data._CACHE.clear()
    (cache_dir / "999002.json.gz").write_bytes(b"not-valid-gzip")
    s3 = market_data.fetch_mf_historical_nav("999002")
    assert len(s3) == 2
    assert http_calls["hist"] == 2

    # 4. Stale disk cache serves immediately and refreshes asynchronously (SWR)
    market_data._CACHE.clear()
    stale_ser = pd.Series([110.0], index=pd.to_datetime([date.today() - timedelta(days=10)]).astype("datetime64[ns]"))
    market_data._save_mf_hist_to_disk("999002", stale_ser, {"scheme_name": "Test Direct Plan Growth"})
    swr_res = market_data.fetch_mf_historical_nav("999002")
    assert float(swr_res.iloc[-1]) == pytest.approx(110.0)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and http_calls["hist"] < 3:
        time.sleep(0.02)
    assert http_calls["hist"] >= 3

    # 5. Upstream 429 must NOT cascade into mftool fallback
    market_data._CACHE.clear()
    mode["status"] = 429
    empty = market_data.fetch_mf_historical_nav("999003")
    assert empty.empty
    assert mftool_calls["n"] == 0
    market_data._CACHE.clear()


def test_mf_peer_bundle_single_pass(tmp_path: Path, monkeypatch):
    """Verify build_mf_peer_bundle builds all 4 windows in one DB query + one fetch pass."""
    from core import analytics

    db_path = tmp_path / "mf_bundle.db"
    init_db(db_path=db_path, seed_default_owners=False)
    acc = get_or_create_account("Abhishek", broker="CDSL", db_path=db_path)
    upsert_mf_holdings(
        account_id=acc["id"],
        mf_holdings=[
            {
                "folio_number": "F1",
                "scheme_name": "Parag Parikh Flexi Cap Fund - Direct Plan - Growth",
                "amfi_code": "122639",
                "units": 100.0,
                "avg_nav": 80.0,
                "invested_value": 8000.0,
                "as_of_date": "2026-12-29",
            }
        ],
        db_path=db_path,
    )
    dates = pd.bdate_range("2023-12-01", "2026-12-29")
    ser = pd.Series((100.0 * (1.0004 ** pd.Series(range(len(dates))))).to_numpy(dtype=float), index=dates)
    db_calls = {"n": 0}
    orig_q = analytics.query_mf_holdings

    def _counting_q(*args, **kwargs):
        db_calls["n"] += 1
        return orig_q(*args, **kwargs)

    monkeypatch.setattr(analytics, "query_mf_holdings", _counting_q)
    monkeypatch.setattr(analytics, "fetch_mf_historical_nav", lambda *_a, **_kw: ser)

    bundle = analytics.build_mf_peer_bundle(owner="Abhishek", db_path=db_path, end_date="2026-12-29")
    assert set(bundle.keys()) == {"1M", "6M", "1Y", "3Y"}
    assert db_calls["n"] == 1
    for wk in ("1M", "6M", "1Y", "3Y"):
        assert bundle[wk]["window"] == wk
        assert bundle[wk]["traces"]


