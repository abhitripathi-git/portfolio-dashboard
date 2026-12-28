# Architecture & Audit Guide (`portfolio-dashboard`)

This document explains every module, database table, financial and tax calculation, MCP tool, backup/sync workflow, and design invariant in `portfolio-dashboard` so any engineer or AI assistant (Antigravity, Codex, Claude, Cursor) can audit, extend, or rebuild the system confidently.

For operational playbooks (updating DB from screenshots, owner investment preferences, reinstall checklist), see [AGENTS.md](AGENTS.md) and [CLAUDE.md](CLAUDE.md).

---

## 1. Directory & File Inventory

```text
portfolio-dashboard/
├── app.py                        # Streamlit entry point: init_db, CSS, sidebar, hero header, 7 tabs
├── config.py                     # Paths (DB_PATH), DEFAULT_OWNERS, BENCHMARKS, column aliases, SYMBOL_OVERRIDES
├── mcp_server.py                 # FastMCP stdio server exposing 10 portfolio/analytics/SQL tools
├── pyproject.toml                # Python >=3.11 dependencies & pytest config
├── uv.lock                       # Exact pinned dependency lockfile for reproducible rebuilds
├── start_dashboard.command       # Portable macOS launcher (self-locating + auto-bootstraps .venv)
├── .env.example                  # Template for GEMINI_API_KEY, PORTFOLIO_DB_PATH, and optional BACKUP_PASSPHRASE
├── README.md                     # User setup, rebuild, MCP config, two-Mac sync, and backup guide
├── AGENTS.md                     # Universal AI Operating Manual (playbooks, preferences, recovery)
├── CLAUDE.md                     # Quick-start instructions & critical invariants for AI assistants
├── ARCHITECTURE.md               # This technical & audit reference
├── core/
│   ├── db.py                     # SQLite schema (13 app tables), migrations (`import_log_id`), CRUD, baselines, undo, RO SQL
│   ├── market_data.py            # On-demand yfinance & mftool (AMFI) fetchers + in-memory TTL + temp disk warm cache
│   ├── analytics.py              # XIRR (w/ incomplete-ledger guard), snapshots, benchmark replay, Rolling/Drawdown Lab, peers, fee drag
│   ├── tax.py                    # FY 2026-27 New Regime (115BAC), Meru 30%, FIFO CG, ₹1.25L harvesting, SGB flag, Tax Pack
│   ├── overlap.py                # MF-vs-direct-stock & MF-vs-MF holdings overlap analyzer
│   ├── health.py                 # Read-only Data Health diagnostic scanner (integrity, aliases, AMFI, baselines, SGB, backup)
│   ├── backup_crypto.py          # Opt-in PBKDF2-HMAC-SHA256 + Fernet encryption for cloud backups (`BACKUP_PASSPHRASE`)
│   ├── gemini_chat.py            # .env GEMINI_API_KEY loader & cap-allocation JSON fallback
│   └── server_control.py         # Detached restart, Drive backup w/ `.sync_meta.json` guard & encryption, GitHub code/data sync
├── ingestion/
│   ├── _utils.py                 # Number/date/side normalization, header detection, CSV/XLSX/HTML-XLS loaders
│   ├── fivepaisa.py              # 5paisa & generic broker CSV/XLSX/PDF parser & SQLite importer
│   ├── fivepaisa_suite.py        # Multi-sheet 5paisa suite parser (TaxReport, Booked P&L, Charges, Ledger, Dividend, MF/Eq tx)
│   ├── cams_cas.py               # CAMS/KFintech CAS PDF/XLSX/CSV MF parser & importer (casparser + pdfplumber)
│   ├── manual_delta.py           # Shorthand text/CSV monthly delta parser (`YYYY-MM-DD BUY SYMBOL QTY @ PRICE`)
│   └── tax_statements.py         # Parsers for 5paisa Tax P&L, AIS (Form 168), Form 26AS, Salary Tax Sheet PDF, Meru Invoice PDF & Bank
├── ui/
│   ├── __init__.py               # Exports sidebar + tab renderers
│   ├── data_service.py           # Streamlit `@st.cache_data` wrappers, single-flight warmup, `get_enriched_snapshot_progressive`
│   ├── formatters.py             # Material WealthTech CSS, Privacy Mode blur CSS, Indian INR formatting, Plotly theme
│   ├── sidebar.py                # Owner/account filters, Refresh/Restart, Sync Online, Pull Latest, Privacy Mode toggle
│   ├── tab_overview.py           # KPIs, Net Worth strip, cap/allocation charts, advisory & geography breakdowns
│   ├── tab_benchmark.py          # Overall + Segment + MF vs Nifty benchmarks, 7-Peer Medians, & Rolling Returns/Drawdown Lab (6M/1Y/3Y)
│   ├── tab_holdings.py           # Equity/SIF/SGB tables + MF Grouped-by-Fund, Est. Annual Fee Drag & Movers
│   ├── tab_stewardship.py        # MF Intelligence (AI stewardship runs, theses, source snapshots)
│   ├── tab_alt_assets.py         # Dedicated Alternative & Fixed Assets (NPS/EPFO/PPF/Real Estate) + Net Worth mix
│   ├── tab_tax.py                # Individual Tax & Advance Tax, Meru, Challan log, Harvesting & Tax Pack export
│   └── tab_upload.py             # 5paisa/CAMS/Manual upload w/ preview diff & undo, Accounts/Aliases/Logs, Data Health
├── scripts/
│   ├── seed_demo.py              # Deterministic sample data generator (`--reset` supported; never run on live DB)
│   └── package_backup.sh         # Creates portable Google-Drive-ready folder + zip (supports optional `BACKUP_PASSPHRASE`)
├── data/
│   └── portfolio.db              # Live SQLite database (gitignored single-file personal portfolio state)
└── tests/
    ├── test_ingestion.py         # Parsers, dedup, manual delta, baselines, advisory/region tags, server_control
    ├── test_analytics_and_market.py # XIRR, market resolution, split adjustments, benchmark replay, overlap
    ├── test_mcp_and_e2e.py       # Seed CLI, all 10 FastMCP tools, read-only SQL guards, Gemini tool loop
    ├── test_tax.py               # New Regime tax, 15% CG/Div surcharge cap, Meru anti-double-count, bank scanner, FIFO CG
    ├── test_mf_stewardship.py    # MF stewardship persistence, private GitHub data repo sync
    └── test_chavanni_upgrades.py # Backup crypto, overwrite guard, preview diff/undo, health, harvesting/Tax Pack, fee drag
    └── test_audit_v2_regressions.py # Permanent 7-tab AppTest smoke test, Pandas 3.x rolling tests, XIRR/CSS/ingestion regression guards
```

---

## 2. System & Data-Flow Diagrams

### High-Level Architecture

```mermaid
flowchart TD
    User(["User / Browser / AI Client"])

    subgraph Entrypoints["Entry Points"]
        App["app.py (Streamlit :8501)"]
        MCP["mcp_server.py (FastMCP stdio)"]
    end

    subgraph UI["UI Layer (ui/)"]
        Sidebar["sidebar.py (Owner/Account Scope, Refresh, Restart, Sync Online)"]
        Tabs["7 Tabs: Overview · Benchmarks · Holdings · MF Intel · Alt Assets · Tax · Data"]
        Cache["data_service.py (@st.cache_data + single-flight warmup)"]
    end

    subgraph Core["Core Logic (core/)"]
        DB["db.py (SQLite + WAL + RO Authorizer)"]
        MD["market_data.py (yfinance + AMFI + USDINR=X + _TTLCache)"]
        AN["analytics.py (Snapshot, XIRR, Benchmark Replay, Cap Dist)"]
        TX["tax.py (115BAC Tax, Meru 30%, Non-5paisa FIFO CG)"]
        OV["overlap.py (Direct vs MF & MF vs MF)"]
        GC["gemini_chat.py (Cap-Split Fallback)"]
        SC["server_control.py (Detached Restart, Drive sqlite3.backup, GitHub push)"]
    end

    subgraph Ingest["Ingestion (ingestion/)"]
        FP["fivepaisa.py"]
        CM["cams_cas.py"]
        MAN["manual_delta.py"]
        TS["tax_statements.py"]
    end

    SQLite[("data/portfolio.db")]
    ExtMarket(("Yahoo Finance & AMFI"))
    ExtCloud(("Google Drive & GitHub"))
    ExtGemini(("Gemini API"))

    User --> App
    User --> MCP
    App --> Sidebar --> Cache --> AN
    App --> Tabs
    Tabs --> AN
    Tabs --> TX
    Tabs --> OV
    Tabs --> GC
    Tabs --> Ingest
    Sidebar --> SC

    Ingest --> DB
    AN --> DB
    TX --> DB
    OV --> DB
    GC --> DB
    MCP --> AN
    MCP --> OV
    MCP --> Ingest
    MCP --> DB

    DB <--> SQLite
    MD <--> ExtMarket
    MD --> AN
    SC --> ExtCloud
    GC <--> ExtGemini
```

### Database Entity-Relationship Diagram

```mermaid
erDiagram
    accounts ||--o{ transactions : "has"
    accounts ||--o{ holdings : "holds"
    accounts ||--o{ holding_baselines : "snapshots"
    accounts ||--o{ mf_holdings : "holds"
    accounts ||--o{ import_logs : "audits"

    accounts {
        int id PK
        text owner
        text broker
        text account_name
        text account_code
        text extra_data
        text created_at
    }
    transactions {
        int id PK
        int account_id FK
        text trade_date
        text symbol
        text side
        real quantity
        real price
        real amount
        real fees
        text region
        text advisory_source
        text dedup_hash UK
    }
    holdings {
        int id PK
        int account_id FK
        text symbol
        text asset_type
        real quantity
        real avg_price
        real invested_value
        text as_of_date
        text region
        text advisory_source
    }
    holding_baselines {
        int id PK
        int account_id FK
        text symbol
        text asset_type
        real quantity
        real avg_price
        real invested_value
        text as_of_date
        text region
        text advisory_source
    }
    mf_holdings {
        int id PK
        int account_id FK
        text folio_number
        text scheme_name
        text amfi_code
        real units
        real avg_nav
        real invested_value
        text region
        text advisory_source
    }
    other_assets {
        int id PK
        text owner
        text name
        text category
        real invested_value
        real current_value
        text as_of_date
        text notes
    }
    cap_allocations {
        text asset_key PK
        text asset_class
        real large_pct
        real mid_pct
        real small_pct
        real other_pct
    }
    symbol_aliases {
        text raw_symbol PK
        text yahoo_symbol
        text isin
        text company_name
        text sector
    }
    tax_profiles {
        int id PK
        text owner
        text fy
        text data_json
        text updated_at
    }
```

---

## 3. SQLite Database Schema (`core/db.py`)

`init_db()` creates all 13 application tables (plus SQLite's internal `sqlite_sequence`, 14 total) idempotently and runs safe `PRAGMA table_info` migrations for `region`, `advisory_source`, `advisory_notes` (guarded by `_ALLOWED_MIGRATION_TABLES`), and `transactions.import_log_id`.

1. **`accounts`**: `(id, owner, broker, account_name, account_code, extra_data, created_at)` — `UNIQUE(owner, broker, account_name)`. Seeded by default with `Abhishek - 5paisa` and `Tanu - 5paisa` when `seed_default_owners=True`.
2. **`transactions`**: `(id, account_id, trade_date, symbol, isin, exchange, asset_type, side, quantity, price, amount, fees, source, region, advisory_source, advisory_notes, dedup_hash UNIQUE, extra_data, created_at, import_log_id)`
   - `side IN ('BUY', 'SELL', 'DIVIDEND', 'BONUS', 'SPLIT')`.
   - `asset_type` is free-form `TEXT` (commonly `EQUITY`, `ETF`, `SIF`, `SGB`, `MF`).
   - `compute_tx_dedup_hash()` prevents duplicate inserts when overlapping tradebook files are re-imported. `preview_transaction_dedup()` previews new vs. duplicate rows read-only; `undo_import_log()` deletes rows tagged with `import_log_id` and optionally rebuilds holdings.
3. **`holdings`**: `(id, account_id, symbol, isin, company_name, exchange, asset_type, quantity, avg_price, invested_value, as_of_date, source, region, advisory_source, advisory_notes, extra_data, updated_at)` — `UNIQUE(account_id, symbol, asset_type)`.
4. **`holding_baselines`**: Same columns as `holdings`. Stores reconciled depository snapshots (e.g., CDSL Beneficiary + Pledge).
5. **`mf_holdings`**: `(id, account_id, folio_number, scheme_name, amfi_code, isin, units, avg_nav, invested_value, as_of_date, source, region, advisory_source, advisory_notes, extra_data, updated_at)` — `UNIQUE(account_id, folio_number, scheme_name)`.
6. **`other_assets`**: `(id, owner, name, category, invested_value, current_value, as_of_date, notes, extra_data, updated_at)` — `UNIQUE(owner, name)`. Stores static long-term wealth (Retirement/PPF/EPFO/NPS & Real Estate) editable inline on **Alt Assets** and summed into Total Net Worth without diluting daily equity/MF analytics.
7. **`cap_allocations`**: `(asset_key PRIMARY KEY, asset_class, large_pct, mid_pct, small_pct, other_pct, updated_at)`. Caches point-in-time SEBI market-cap weights for Indian equities & mutual funds.
8. **`symbol_aliases`**: `(raw_symbol PRIMARY KEY, yahoo_symbol, isin, company_name, sector, updated_at)`. Caches broker-name-to-Yahoo-ticker mappings.
9. **`import_logs`**: `(id, account_id, source_type, filename, rows_inserted, rows_skipped, notes, imported_at)`. Audit log of every CSV/XLSX/PDF/manual import and holding rebuild.
10. **`tax_profiles`**: `(id, owner, fy, data_json, updated_at)` — `UNIQUE(owner, fy)`. Stores full individual tax profile JSON (`default_tax_profile()` in `core/tax.py`) per owner and financial year (`get_tax_profile()`, `upsert_tax_profile()`).
11. **`mf_stewardship_runs`**: `(id, owner_scope, model_used, headline, snapshot_json, brief_json, created_at)`. Stores MF Intelligence review runs (`ui/tab_stewardship.py`).
12. **`mf_theses`**: `(scheme_key PRIMARY KEY, scheme_name, role, expected_alpha, accepted_risks, invalidation_triggers, status, updated_at)`. Tracks written investment theses per mutual fund scheme.
13. **`mf_source_snapshots`**: `(id, scheme_key, scheme_name, source_url, doc_date, portfolio_as_of_date, content_hash, retrieved_at, metrics_json)`. Stores retrieved source snapshots for MF Intelligence audits.

### Baseline & Rebuild Invariant (`rebuild_holdings_from_transactions`)
- If `holding_baselines` has rows for `account_id` (with `max_baseline_date`), `rebuild_holdings_from_transactions()` initializes positions from `holding_baselines` and **only replays transactions with `trade_date > max_baseline_date`**.
- `upsert_holdings(..., replace_account_holdings=True)` preserves existing `region`, `advisory_source`, and `advisory_notes` if omitted in incoming rows.
- Accounts with no `holding_baselines` (e.g., new accounts or tests) replay all transactions from `0`.

---

## 4. Market Data & Quantitative Analytics (`core/market_data.py`, `core/analytics.py`)

### Market Data & Caching (`core/market_data.py`)
- **Strict separation of private vs. public data:** Live prices, historical OHLC, splits, USD/INR FX (`USDINR=X` via `fetch_usdinr_rate`), and AMFI NAVs (`mfapi.in` via pooled `requests.Session` + `mftool` fallback) are **never** written to SQLite. They live only in an in-memory thread-safe `_TTLCache` (`DEFAULT_CACHE_TTL_SECONDS = 900`, plus Streamlit `@st.cache_data(ttl=300)`).
- **Specialized Funds (`SIF`) & Foreign USD→INR Unification (`core/analytics.py`):** `asset_type = 'SIF'` (e.g., Altiva SIF) counts under `equity_holdings` and supports `extra_data.manual_ltp` when no live exchange feed exists. Foreign funds priced in USD (`extra_data.cost_currency = 'USD'` / `'live_currency' = 'USD'`, e.g., PPFAS GIFT City) convert into unified INR (`₹`) via `fetch_usdinr_rate()`.
- **Ticker Resolution (`resolve_yahoo_symbol`)**: Checks `SYMBOL_OVERRIDES` (`config.py`) → `symbol_aliases` (SQLite) → NSE `EQUITY_L.csv` (ISIN or company-name match) → Yahoo Finance search/probe (`.NS` then `.BO`), persisting verified mappings into `symbol_aliases`.

### Quantitative Analytics (`core/analytics.py`)
1. **XIRR (`compute_xirr` & `_compute_portfolio_xirr_from_transactions`)**: Uses multi-start Newton-Raphson with a 24-point grid bisection fallback (choosing the root closest to 10% CAGR if multiple roots exist).
   - **Incomplete-ledger guard:** If transaction history starts after pre-window buys (e.g., `SELL` proceeds exceed prior `BUY`s so pre-terminal net cashflow is positive) or `|rate| > 300%`, XIRR is suppressed (`None` / `N/A`) with a clear warning pointing to TWR in Benchmarks — preventing bogus numbers like `+1,256%`.
   - **`include_equity=False` & baselines:** `tx_net_qty_before` counts only transactions on/before each baseline's `as_of_date` (including `BONUS`/`SPLIT`), and USD baselines/transactions convert via `cost_currency or currency`.
2. **Benchmark Comparison (`compare_portfolio_vs_benchmark`, `compare_mf_vs_benchmark`, `compare_combined_portfolio_vs_benchmark`)**:
   - Supports filtering by `owner`, `exclude_symbols`, `region` (`'India'` / `'Foreign'` / `'All'`), and `advisory_source`.
   - Uses `ThreadPoolExecutor` for parallel `yfinance` split lookups; only `TimeoutError` marks `timed_out = True` so a single bad ticker never cancels healthy futures.
   - **Baseline-aware replay:** When `holding_baselines` exist for the filtered account, `_simulate_transactions_vs_benchmark()` unwinds transactions in `[first_day, baseline_date]` in **reverse chronological order** (so `SPLIT` division undoes multiplication cleanly) to get exact opening quantities on `first_day`, then replays forward.
   - **`bench_units` scale invariant:** Initialize `bench_units = v0 / b0` whenever multiplying by raw index level `bx` (holdings fallback loops). Use `v0 / 100.0` **only** when multiplying by 100-based `b_idx` (`compare_combined_portfolio_vs_benchmark`).
   - Outputs both **Time-Weighted Return (TWR, Base 100)** and **Cashflow-Matched Benchmark (₹ Value)** alongside **Benchmark XIRR** and **Alpha**.
3. **Rolling Returns & Drawdown Lab (`compute_rolling_and_drawdown`, `build_rolling_drawdown_lab`)**:
   - Non-blocking parallel fetch of AMFI NAV (`mfapi.in`) + Yahoo index benchmark (`2013-01-01` → today, reusing TTL caches, `timeout=20`).
   - **Vectorized `pd.merge_asof` contract:** Drops non-finite (`NaN`/`Inf`) and `<= 0` prices, normalizes index to tz-naive **midnight `datetime64[ns]`** on both keys (prevents Pandas 3.x `[s]` vs `[us]` merge errors), uses `direction="backward", tolerance=7D` for holiday weekends without stale matches.
   - **Windows & annualization:** `6M` (`182d` simple %), `1Y` (`365d` simple %), `3Y` (`1095d` **actual-elapsed-day CAGR** using `(dt - base_dt).days / 365.25`).
   - **Annualized-equivalent hurdle:** `>12% hit rate` compares against `12.0%` on `1Y`/`3Y` and `(1.12 ** eff_years - 1) * 100 ≈ 5.83%` on `6M` (returned in `hurdle_pct`).
   - **Distribution & drawdown stats:** Returns `p10_pct`, `median_pct`, `mean_pct`, `p90_pct`, `std_pct`, `neg_pct`, `gt_12_pct`, full drawdown cycle (`peak_date`, `trough_date`, `fall_days`, `recovery_date`, `recovery_days` — `None` when flat/all-time-high), plus `current_dd_pct`, `days_underwater_now`, and `ulcer_index`.
   - **PRI vs TRI caveat:** Yahoo Finance indices are **Price Return (ex-dividends)** while AMFI Growth NAVs include reinvested dividends (~1.2–1.5% p.a. dividend bias in apparent alpha). Disclosed inline in the UI caption.
4. **Market-Cap Distribution (`compute_cap_distribution`)**: Combines `cap_allocations` with live snapshot weights across equities and MFs.
5. **MF Peer & Category Median Comparison (`build_mf_peer_comparison`)**: Fetches 3Y+ AMFI NAV history for held MFs, curated 7-fund Direct-Growth peer baskets (`CATEGORY_PEER_BASKETS` for `Flexi Cap`, `Mid Cap`, `Small Cap`), and 4 Nifty indices (`NIFTY_50`, `NIFTY_500`, `NIFTY_MIDCAP_150`, `NIFTY_SMALLCAP_250`) in parallel (`6M`/`1Y`/`3Y` Base 100 + Category Medians).

---

## 5. Indian Income Tax & Advance Tax Engine (`core/tax.py`, `ingestion/tax_statements.py`, `ui/tab_tax.py`)

```mermaid
flowchart LR
    FP["5paisa Tax P&L"] --> ParseFP["parse_fivepaisa_tax_pnl()"]
    Non5P["Non-5paisa Trades (SQLite)"] --> FIFO["compute_non_5paisa_realized_cg()"]
    AIS["AIS PDF / Screenshots"] --> ParseAIS["parse_ais_pdf()"]
    Bank["HDFC Statement"] --> ParseBK["parse_bank_statement_income()"]
    Inv["Meru Invoices (JSON)"] --> Meru["compute_meru_deduction()\n(Zero Double-Counting)"]

    ParseFP --> Profile[("tax_profiles.data_json")]
    FIFO --> Profile
    ParseAIS --> Profile
    ParseBK --> Profile
    Meru --> Summary["compute_tax_summary()"]
    Profile --> Summary

    Summary --> Schedule["Q1 (15%) · Q2 (45%) · Q3 (75%) · Q4 (100%)\nCumulative Net Due Now = max(0, CumReq - Paid)"]
```

- **Tax Regime:** Individual computation only (no combined family tax) under FY 2026-27 New Tax Regime (`115BAC`): `0–4L: 0%`, `4–8L: 5%`, `8–12L: 10%`, `12–16L: 15%`, `16–20L: 20%`, `20–24L: 25%`, `>24L: 30%`, `₹75,000` standard deduction, Sec 87A rebate up to `₹60,000` (`<=₹12L`).
- **Capital Gains & Surcharge:** Equity/MF STCG at `20%`; LTCG above `₹1,25,000` at `12.5%`. Surcharge (`10% >50L`, `15% >1Cr`, `25% >2Cr`) is capped at **`15%`** for STCG (111A), LTCG (112A), and Dividend income, with marginal relief checks and `4%` cess.
- **Loss Set-Off Waterfall:** `STCL` offsets `STCG` then `LTCG`; `LTCL` offsets `LTCG` only; non-speculative F&O/Commodity business losses offset `other_cg_slab`, `bank_interest + other_income`, `net_stcg`, `dividend_income`, and `net_ltcg` (never Salary); intraday speculative loss offsets speculative gain only.
- **Meru Capital 30% Fee (`compute_meru_deduction`):** Computes `net_trading_profit = (fno_pnl + commodity_pnl) - fno_comm_charges`, totals `actual_invoiced_fee` and `covered_profit` from `meru_invoices` (inferring `fee / effective_rate` if `profit_covered == 0`), and applies the tentative `30%` estimate **only** to remaining positive uninvoiced profit.
- **Non-5paisa FIFO CG (`compute_non_5paisa_realized_cg`):** Replays `BUY`/`SELL` rows in non-5paisa accounts (e.g., Altiva SIF) chronologically via FIFO (`>365` days = LTCG), excluding 5paisa accounts so 5paisa Tax P&L uploads are never double-counted.
- **Quarterly Advance Tax Schedule:** `ADVANCE_TAX_QUARTERS` = `Q1 15 Jun (15%)`, `Q2 15 Sep (45%)`, `Q3 15 Dec (75%)`, `Q4 15 Mar (100%)`. Computed on `advance_tax_base = max(0, total_tax_liability - total_tds_tcs)` from YTD inputs only; `net_due_now` is **cumulative from today** (`max(0, cum_req - advance_paid)`).

---

## 6. Gemini Fallback Utility & MCP Server (`core/gemini_chat.py`, `mcp_server.py`)

### Gemini Cap-Allocation Fallback (`core/gemini_chat.py`)
- `load_env_api_key()` reads `GEMINI_API_KEY` / `GOOGLE_API_KEY` from `.env`.
- `fetch_cap_allocations_via_gemini()` acts as an optional JSON fallback inside **Overview → Refresh Cap Split** when public AMFI/Groww+Yahoo disclosures leave assets unresolved.

### FastMCP Server (`mcp_server.py`)
Exposes 10 tools over stdio for Claude Desktop, Cursor, and Antigravity:
1. `list_portfolio_accounts`
2. `get_portfolio_summary`
3. `get_holdings_detail`
4. `get_mf_holdings_detail`
5. `get_transactions_history`
6. `compare_against_benchmark`
7. `check_mf_stock_overlap`
8. `add_trade_delta`
9. `add_symbol_mapping`
10. `run_readonly_sql`

---

## 7. Security, Backup & Sync Guardrails

- `.streamlit/config.toml` binds Streamlit to `127.0.0.1` only (`headless = true`).
- `run_readonly_query()` (`core/db.py`) opens SQLite with `?mode=ro`, enforces a strict `set_authorizer()` whitelist (`SELECT`/`READ`/`FUNCTION`/schema `PRAGMA table_info` only), and caps rows.
- `.env`, `data/*.db*`, and `data/*.bak` are excluded by `.gitignore` and `scripts/package_backup.sh`.
- `scripts/package_backup.sh` creates portable offline folder + `.zip` backups (`rsync` excludes `.venv`, `.git`, `.env`, `.agents`, caches, logs, `*.bak`).
- **Sync Online (`core/server_control.py:sync_online`):**
  1. Checks `.sync_meta.json` (`check_remote_backup_freshness()`) and blocks overwrite if Google Drive holds a newer snapshot from another Mac (directs user to click `Pull Latest` first).
  2. Uses `sqlite3.Connection.backup()` for an atomic WAL-safe snapshot into `My Drive/Portfolio-Dashboard-Backup/portfolio.db` (or `portfolio.db.enc` via `core/backup_crypto.py` PBKDF2-HMAC-SHA256 + Fernet when `BACKUP_PASSPHRASE` is set) + copies latest `package_backup.sh` `.zip` / `.zip.enc`.
  3. Runs `git add -u` + `git commit` + `git push -u origin HEAD:main` (pushes **only already-tracked files**; never touches `.env`, `data/*.db`, or untracked files—always `git add` new source/doc files explicitly).
  4. Pushes an orphan single-commit DB snapshot to the private GitHub data repo (`portfolio-data`) when configured.
- **Pull Latest (`core/server_control.py:pull_online`):**
  - Fast-forwards code (`git pull --ff-only origin main`) and restores `portfolio.db` from private GitHub data repo or Google Drive (automatically decrypting `portfolio.db.enc` if `BACKUP_PASSPHRASE` is set, after writing a local `.pre_pull_bak`).

---

## 8. Architectural Hardening & Remaining Design Boundaries

All major SRE/correctness edge cases identified in the architecture review have been resolved:

- **Fixed — FX cache key mismatch (`core/market_data.py`):** Unified on `_FX_CACHE_KEY = ("fx", "USDINR=X")` across `get_cached_prices_only()` and `fetch_usdinr_rate()`.
- **Fixed — Global `_YF_LOCK` head-of-line blocking (`core/market_data.py`):** Replaced with per-symbol locks (`_get_yf_key_lock()`); `_YF_LOCK` now guards only `yf.download()`.
- **Fixed — Per-symbol baseline cutoff & `SPLIT` ratio (`core/db.py`):** `rebuild_holdings_from_transactions()` tracks `symbol_baseline_dates[sym]` per symbol and supports `extra_data.split_ratio` multiplier on `side='SPLIT'` (keeping additive-share compatibility when absent).
- **Fixed — Intra-day identical partial fills (`core/db.py`):** `compute_tx_dedup_hash()` includes `trade_id`/`order_id` when present, and `insert_transactions()` assigns deterministic intra-batch occurrence indices for anonymous identical fills while still deduplicating re-imports.
- **Fixed — Atomic multi-step imports (`ingestion/fivepaisa.py`, `ingestion/cams_cas.py`, `core/db.py`):** Shared caller-managed `conn` wraps tx insert + rebuild (5paisa) and MF upsert + MF tx insert (CAMS CAS) in one SQLite transaction, skipping redundant mid-batch backup copies.
- **Fixed — Stale-write race & MCP cache visibility (`ui/data_service.py`):** Added `_CACHE_EPOCH` guard on async worker writes and combined manual `data_version` with `(db_mtime_ns, db_size, wal_mtime_ns, wal_size)` so external MCP writes bust Streamlit caches automatically.
- **Fixed — Two-Mac sync lock, revision & SHA-256 (`core/server_control.py`):** Added non-blocking `fcntl.flock` advisory lock, monotonic `sync_revision` + `db_sha256` inside `.sync_meta.json`, and remote HEAD SHA check before force-pushing the private GitHub data repo.
- **Fixed — Tax harvesting precision & baseline seeding (`core/tax.py`):** `compute_tax_harvesting_plan()` now seeds `holding_baselines`, handles `BONUS` + `SPLIT` ratios, and uses `Decimal` rounding.

### Remaining Intentional Boundaries & UI/Runtime Standards
- **Pandas 3.x datetime resolution:** Always call `.normalize().astype("datetime64[ns]")` on datetime indices before `pd.merge_asof()` (`pd.date_range` emits `us`, `mfapi.in`/`yfinance` can emit `s`/`ns`).
- **Streamlit 1.67 DOM & Plotly layout standards (`ui/formatters.py`, `.streamlit/config.toml`):**
  - `.streamlit/config.toml` sets `[theme] primaryColor = "#3B6FD8"` (without it, Streamlit 1.67 defaults active `st.segmented_control` pills to coral-red `#FF4B4B`).
  - Use `[data-testid="stButtonGroup"]` / `button[data-variant="segmented_control"][data-selected]`, `[data-testid="stTabs"]` / `[data-testid="stTab"]`, and `[data-testid="stPopoverButton"]` — do **not** reintroduce dead `data-baseweb` or `stSegmentedControl` selectors.
  - `style_plotly_fig()` puts legends **below** charts (`y=-0.26, b=82`) with horizontal ticks (`tickangle=0`, `automargin=True`) and `hovermode="closest"` on horizontal bars so titles, date ticks, and legends never overlap. Always shorten MF names via `short_scheme_name()`.
- **Offline multi-Mac editing:** The sync layer prevents silent overwrites (and hashes logical table rows including `accounts`, `holdings`, `holding_baselines`, `mf_holdings`), not CRDT merging — always click `Pull Latest` before switching MacBooks.
- **Tax estimates:** Pre-31 Jan 2018 Sec 112A grandfathering and corporate demerger cost splits are not yet modeled; verify Tax Pack exports against AIS/26AS/broker Tax P&L. All Tax tab uploaders are dropdown-agnostic and auto-route owner & FY from document content (`parse_salary_tax_sheet_pdf`, `parse_meru_invoice_pdf`, `parse_fivepaisa_tax_pnl`, `parse_ais_or_26as_pdf`).
- **Undo scope:** `undo_import_log()` rolls back `import_log_id`-tagged `transactions` rows only (not legacy untagged imports or direct `holdings`/`mf_holdings` upserts).
- **Testing & visual QA gate:** Always run `.venv/bin/pytest -q` (includes permanent 7-tab headless Streamlit `AppTest` smoke test in `tests/test_audit_v2_regressions.py`). For UI/chart changes, also restart Streamlit and inspect live screenshots — static tests cannot catch CSS/Plotly overlap.
