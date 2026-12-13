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
├── .env.example                  # Template for GEMINI_API_KEY and optional PORTFOLIO_DB_PATH
├── README.md                     # User setup, rebuild, MCP config, and backup guide
├── AGENTS.md                     # Universal AI Operating Manual (playbooks, preferences, recovery)
├── CLAUDE.md                     # Quick-start instructions & critical invariants for AI assistants
├── ARCHITECTURE.md               # This technical & audit reference
├── core/
│   ├── db.py                     # SQLite schema (10 tables), migrations, CRUD, baselines, rebuild engine, read-only SQL
│   ├── market_data.py            # On-demand yfinance & mftool (AMFI) fetchers + thread-safe in-memory TTL cache
│   ├── analytics.py              # XIRR, live snapshots, baseline-aware benchmark replay & TWR/what-if simulator
│   ├── tax.py                    # FY 2026-27 New Regime (115BAC) engine, Meru 30% anti-double-count, non-5paisa FIFO CG
│   ├── overlap.py                # MF-vs-direct-stock & MF-vs-MF holdings overlap analyzer
│   ├── gemini_chat.py            # Hybrid local digest + parallel Gemini Cloud streaming/tool-calling engine
│   └── server_control.py         # Detached macOS Streamlit restarter + atomic Google Drive & GitHub Sync Online
├── ingestion/
│   ├── _utils.py                 # Number/date/side normalization, header detection, CSV/XLSX/HTML-XLS loaders
│   ├── fivepaisa.py              # 5paisa & generic broker CSV/XLSX/PDF parser & SQLite importer
│   ├── cams_cas.py               # CAMS/KFintech CAS PDF/XLSX/CSV MF parser & importer (casparser + pdfplumber)
│   ├── manual_delta.py           # Shorthand text/CSV monthly delta parser (`YYYY-MM-DD BUY SYMBOL QTY @ PRICE`)
│   └── tax_statements.py         # Parsers for 5paisa Tax P&L (w/ FY check), AIS (Form 168), Form 26AS, and HDFC Bank
├── ui/
│   ├── __init__.py               # Exports sidebar + all 7 tab renderers
│   ├── data_service.py           # Streamlit `@st.cache_data` wrappers, single-flight warmup, `get_enriched_snapshot`
│   ├── formatters.py             # Material WealthTech CSS, Indian INR formatting, `extra_data` expansion, Plotly theme
│   ├── sidebar.py                # Owner/account filters, Refresh/Restart, Sync Online (Drive DB + GitHub), DB status
│   ├── tab_overview.py           # KPIs, Net Worth strip, cap/allocation charts, advisory & geography breakdowns
│   ├── tab_benchmark.py          # Overall + Segment + MF vs Nifty 50/500/Mid150/Small250 & 7-Peer Category Medians
│   ├── tab_holdings.py           # Equity/SIF tables + MF Grouped-by-Fund (Net Worth/India Equity/MF Book) & Movers
│   ├── tab_alt_assets.py         # Dedicated Alternative & Fixed Assets (NPS/EPFO/PPF/Real Estate) + Net Worth mix
│   ├── tab_tax.py                # Individual Tax & Advance Tax (5paisa/AIS+26AS preview/HDFC, Meru, Challan log, Next-Due banner)
│   ├── tab_upload.py             # 5paisa upload, CAMS CAS upload, Quick Monthly Delta, Accounts/Aliases/Logs
│   └── tab_gemini.py             # Ask Gemini chat UI (Settings & Configuration expander + streaming chat)
├── scripts/
│   ├── seed_demo.py              # Deterministic sample data generator (`--reset` supported; never run on live DB)
│   └── package_backup.sh         # Creates portable Google-Drive-ready folder + zip (excludes .venv, .git, .env, logs)
├── data/
│   └── portfolio.db              # Live SQLite database (gitignored single-file personal portfolio state)
└── tests/
    ├── test_ingestion.py         # Parsers, dedup, manual delta, baselines, advisory/region tags, server_control
    ├── test_analytics_and_market.py # XIRR, market resolution, split adjustments, benchmark replay, overlap
    ├── test_mcp_and_e2e.py       # Seed CLI, all 10 FastMCP tools, read-only SQL guards, Gemini tool loop
    └── test_tax.py               # New Regime tax, 15% CG/Div surcharge cap, Meru anti-double-count, bank scanner, FIFO CG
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
        Tabs["7 Tabs: Overview · Benchmarks · Holdings · Alt Assets · Tax · Upload · Gemini"]
        Cache["data_service.py (@st.cache_data + single-flight warmup)"]
    end

    subgraph Core["Core Logic (core/)"]
        DB["db.py (SQLite + WAL + RO Authorizer)"]
        MD["market_data.py (yfinance + AMFI + USDINR=X + _TTLCache)"]
        AN["analytics.py (Snapshot, XIRR, Benchmark Replay, Cap Dist)"]
        TX["tax.py (115BAC Tax, Meru 30%, Non-5paisa FIFO CG)"]
        OV["overlap.py (Direct vs MF & MF vs MF)"]
        GC["gemini_chat.py (Local Digest + Gemini Cloud)"]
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

`init_db()` creates all 10 tables idempotently and runs safe `PRAGMA table_info` migrations for `region`, `advisory_source`, and `advisory_notes` (guarded by `_ALLOWED_MIGRATION_TABLES`).

1. **`accounts`**: `(id, owner, broker, account_name, account_code, extra_data, created_at)` — `UNIQUE(owner, broker, account_name)`. Seeded by default with `Abhishek - 5paisa` and `Tanu - 5paisa` when `seed_default_owners=True`.
2. **`transactions`**: `(id, account_id, trade_date, symbol, isin, exchange, asset_type, side, quantity, price, amount, fees, source, region, advisory_source, advisory_notes, dedup_hash UNIQUE, extra_data, created_at)`
   - `side IN ('BUY', 'SELL', 'DIVIDEND', 'BONUS', 'SPLIT')`.
   - `compute_tx_dedup_hash()` prevents duplicate inserts when overlapping tradebook files are re-imported.
3. **`holdings`**: `(id, account_id, symbol, isin, company_name, exchange, asset_type, quantity, avg_price, invested_value, as_of_date, source, region, advisory_source, advisory_notes, extra_data, updated_at)` — `UNIQUE(account_id, symbol, asset_type)`.
4. **`holding_baselines`**: Same columns as `holdings`. Stores reconciled depository snapshots (e.g., CDSL Beneficiary + Pledge).
5. **`mf_holdings`**: `(id, account_id, folio_number, scheme_name, amfi_code, isin, units, avg_nav, invested_value, as_of_date, source, region, advisory_source, advisory_notes, extra_data, updated_at)` — `UNIQUE(account_id, folio_number, scheme_name)`.
6. **`other_assets`**: `(id, owner, name, category, invested_value, current_value, as_of_date, notes, extra_data, updated_at)` — `UNIQUE(owner, name)`. Stores static long-term wealth (Retirement/PPF/EPFO/NPS & Real Estate) editable inline on **Alt Assets** and summed into Total Net Worth without diluting daily equity/MF analytics.
7. **`cap_allocations`**: `(asset_key PRIMARY KEY, asset_class, large_pct, mid_pct, small_pct, other_pct, updated_at)`. Caches point-in-time SEBI market-cap weights for Indian equities & mutual funds.
8. **`symbol_aliases`**: `(raw_symbol PRIMARY KEY, yahoo_symbol, isin, company_name, sector, updated_at)`. Caches broker-name-to-Yahoo-ticker mappings.
9. **`import_logs`**: `(id, account_id, source_type, filename, rows_inserted, rows_skipped, notes, imported_at)`. Audit log of every CSV/XLSX/PDF/manual import and holding rebuild.
10. **`tax_profiles`**: `(id, owner, fy, data_json, updated_at)` — `UNIQUE(owner, fy)`. Stores full individual tax profile JSON (`default_tax_profile()` in `core/tax.py`) per owner and financial year (`get_tax_profile()`, `upsert_tax_profile()`).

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
1. **XIRR (`compute_xirr`)**: Uses multi-start Newton-Raphson with a 24-point grid bisection fallback (choosing the root closest to 10% CAGR if multiple roots exist).
   - *Known caveat when partial trade history is imported:* If an account holds pre-tradebook positions without their original `BUY` cashflows in `transactions`, portfolio-level transaction XIRR reflects only recorded cashflows vs. total ending value.
2. **Benchmark Comparison (`compare_portfolio_vs_benchmark`)**:
   - Supports filtering by `owner`, `exclude_symbols`, `region` (`'India'` / `'Foreign'`), and `advisory_source`.
   - Uses `ThreadPoolExecutor(max_workers=10)` for parallel `yfinance` split lookups.
   - **Baseline-aware replay:** When `holding_baselines` exist for the filtered account, `_simulate_transactions_vs_benchmark()` unwinds transactions in `[first_day, baseline_date]` backward from `baseline_qty_map` to determine exact opening quantities on `first_day`, then replays `[first_day, end_date]` forward. This ensures imported/pre-history positions (like `MON100`) are accurately included across `Overall Combined`, `India`, `Foreign`, and `Advisory` curves.
   - Outputs both **Time-Weighted Return (TWR, Base 100)** and **Cashflow-Matched Benchmark (₹ Value)** alongside **Benchmark XIRR** and **Alpha**.
3. **Market-Cap Distribution (`compute_cap_distribution`)**: Combines `cap_allocations` with live snapshot weights across equities and MFs.
4. **MF Peer & Category Median Comparison (`build_mf_peer_comparison`)**: Fetches 3Y+ AMFI NAV history for held MFs, curated 7-fund Direct-Growth peer baskets (`CATEGORY_PEER_BASKETS` for `Flexi Cap`, `Mid Cap`, `Small Cap`), and 4 Nifty indices (`NIFTY_50`, `NIFTY_500`, `NIFTY_MIDCAP_150`, `NIFTY_SMALLCAP_250`) in parallel (`6M`/`1Y`/`3Y` Base 100 + Category Medians).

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

## 6. Cloud-First Streaming Gemini Chat & MCP Server (`core/gemini_chat.py`, `mcp_server.py`)

### Gemini Chat (`core/gemini_chat.py`)
- `build_local_portfolio_context()` serializes raw holdings, MFs, alternative assets, and compact transactions straight from the pre-loaded UI `snapshot` + SQLite (`<10 ms`).
- `stream_portfolio_gemini()` runs single-shot streaming (`tools=None`) directly to Gemini Cloud; optional deep mode (`enable_tools=True`) exposes 7 read-only tools via `ThreadPoolExecutor`.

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
  1. Uses `sqlite3.Connection.backup()` for an atomic WAL-safe snapshot of `portfolio.db` into `My Drive/Portfolio-Dashboard-Backup/portfolio.db` + copies the latest `package_backup.sh` `.zip`.
  2. Runs `git add -u` + `git commit` + `git push -u origin HEAD:main` (pushes **only already-tracked files**; never touches `.env`, `data/*.db`, or untracked files—always `git add` new source/doc files explicitly).
