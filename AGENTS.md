# AI Agent Operating Manual (`AGENTS.md`)

> **Read this file first before touching code, running scripts, or updating `portfolio.db`.**
> This guide enables any AI assistant (Antigravity, Codex, Claude Code, Cursor, Gemini) on any machine or user account to immediately operate, audit, update, and extend **Personal Portfolio Dashboard (`portfolio-dashboard`)** without guessing or re-deducing conventions.

Also read [ARCHITECTURE.md](ARCHITECTURE.md) for full module internals, Mermaid diagrams, and mathematical formulas.

---

## 1. Golden Rules & Live Environment Safety

1. **Locate the Single Live Database First (Critical):**
   - Before reading or writing SQLite, verify which `portfolio.db` the running app and MCP server actually use:
     - Check `PORTFOLIO_DB_PATH` env var (if set) vs. `<REPO_ROOT>/data/portfolio.db` (`config.DB_PATH`).
     - Check running processes (`ps aux | grep -E "streamlit|mcp_server"`) to confirm the exact `<REPO_ROOT>` that owns port `8501`/`8502` and the `personal-portfolio` MCP server.
     - **Never** assume a second clone on Desktop/Documents is the live DB if Streamlit/MCP is running from another path.
     - **Never** run Streamlit or MCP directly against a `portfolio.db` inside a live Google Drive / iCloud sync folder — cloud sync locks can corrupt SQLite and overwrite updates. Keep the live DB on local disk (`<REPO_ROOT>/data/portfolio.db`) and use **Sync Online** / `./scripts/package_backup.sh` to snapshot to Google Drive.
2. **Always Back Up Before Bulk Mutations:**
   - Before running bulk DB updates or migrations, copy `<REPO_ROOT>/data/portfolio.db` to a timestamped `.bak` (excluded by `.gitignore`) or run `./scripts/package_backup.sh`.
3. **Never Overwrite Real Data With Demo Data:**
   - **Never** run `scripts/seed_demo.py --reset` against the live `data/portfolio.db`. Only pass `--db tmp.db` or test against pytest `tmp_path`.
4. **Always Verify Every DB Write via Read-Back:**
   - After modifying SQLite via Python helpers, immediately verify with `personal-portfolio` MCP `run_readonly_sql` (if connected) **and/or** a fresh Python `get_tax_profile` / `query_*` call so you confirm the live DB actually persisted the change.
5. **The `Sync Online` (`git add -u`) Trap:**
   - The UI **Sync Online** button (`core/server_control.py:sync_code_to_github`) runs `git add -u`, which **only stages already-tracked files**.
   - Whenever you create a new `.py`, `.md`, or `.sh` file, explicitly run `git add <file>` so it gets committed and pushed to GitHub; otherwise a fresh `git clone` will miss new modules.
6. **Secrets & Privacy:**
   - Never commit `data/portfolio.db`, `.env`, `GEMINI_API_KEY`, PANs, Aadhaar numbers, phone numbers, email addresses, home addresses, bank account numbers, or exact personal balances into Git-tracked files.
   - Keep personal numbers strictly in `data/portfolio.db` and secrets strictly in `.env`.
7. **Always Run Tests + Live Visual Check on UI Edits:**
   - `.venv/bin/pytest -q` (includes `test_all_seven_tabs_render_cleanly_apptest` + Pandas 3.x rolling/drawdown + XIRR/ingestion regression guards).
   - For any chart/CSS/layout edit, restart Streamlit and inspect the rendered UI visually — unit tests cannot catch title/legend/tick collisions or Streamlit DOM selector drift.
8. **Dropdown-Agnostic Tax Uploaders (`ui/tab_tax.py`):**
   - Every uploader on the Tax tab (5paisa Tax P&L, AIS/26AS, Employer Salary Tax Sheet PDF, Meru Capital Invoice PDF, HDFC Bank) auto-routes to the right owner & FY regardless of which owner is selected in the viewing dropdown.
   - Uploads never clobber saved `mf_ltcg` with `0.0` (5paisa) or saved `employer_nps` with `0.0` (salary PDF missing 80CCD(2)). Cleared cells in Meru `st.data_editor` are `pd.isna()`-guarded so `NaN` never persists.
9. **Thread-Safety, Timeouts & Pandas 3.x Standards:**
   - Never pass a parent thread's `requests.Session` into `ThreadPoolExecutor` workers; call `_get_http_session()` inside each worker thread.
   - Only set `timed_out = True` on `TimeoutError` (not broad `Exception`) so a single 404 doesn't cancel healthy futures.
   - Always normalize datetime indices to tz-naive midnight `datetime64[ns]` before `pd.merge_asof()` (Pandas 3.x mixes `s`/`us`/`ns`).
   - Keep `bench_units = v0 / b0` when multiplying by raw index level `bx`, and `v0 / 100.0` only when multiplying by 100-based `b_idx`. Invert baseline-window `SPLIT` transactions in reverse chronological order.
   - Use `[data-testid="stButtonGroup"]` / `button[data-variant="segmented_control"][data-selected]` (Streamlit 1.67+), keep `[theme] primaryColor = "#3B6FD8"` in `.streamlit/config.toml`, keep Plotly legends below plots (`style_plotly_fig`), and use `short_scheme_name()` for MF labels.

---

## 2. System Architecture at a Glance

```mermaid
flowchart LR
    subgraph Inputs["User & Document Inputs"]
        Screenshots["Screenshots (e-Pay Tax, AIS, Holdings, Trades)"]
        BrokerFiles["5paisa Tradebook / Tax P&L (.xlsx/.csv/.pdf)"]
        CAS["CAMS / KFintech CAS (.pdf/.xlsx)"]
        BankStmt["HDFC Bank Statement (.csv/.xlsx)"]
        Manual["Manual Trade Deltas / Invoices / Inline Edits"]
    end

    subgraph Storage["Local-First Persistence (data/portfolio.db)"]
        DB[("SQLite (13 Tables)\naccounts · holdings · holding_baselines\ntransactions · mf_holdings · other_assets\ncap_allocations · symbol_aliases\nimport_logs · tax_profiles\nmf_stewardship_runs · mf_theses · mf_source_snapshots")]
    end

    subgraph Core["Python Engines (core/)"]
        Market["market_data.py\n(yfinance + AMFI mftool\nin-memory + temp disk cache)"]
        Analytics["analytics.py\n(Snapshots, XIRR, Peers,\nBenchmark, Rolling/DD Lab, Fee Drag)"]
        Tax["tax.py\n(FY 26-27 New Regime, Meru,\nHarvesting, SGB, Tax Pack)"]
        Overlap["overlap.py\n(Stock & MF Overlap)"]
        Health["health.py\n(Data Health Diagnostics)"]
        Crypto["backup_crypto.py\n(Opt-in Fernet Encryption)"]
        Gemini["gemini_chat.py\n(.env Key Loader + Cap-Split Fallback)"]
    end

    subgraph Consumers["Interfaces"]
        UI["Streamlit App (app.py, 7 Tabs)\nOverview · Benchmarks · Holdings · MF Intelligence\nAlt Assets · Tax & Advance Tax · Upload & Data"]
        MCP["FastMCP Server (mcp_server.py)\n10 Tools for AI Assistants"]
    end

    Screenshots --> DB
    BrokerFiles --> DB
    CAS --> DB
    BankStmt --> DB
    Manual --> DB

    DB <--> Analytics
    Market --> Analytics
    DB <--> Tax
    DB <--> Overlap
    Analytics --> Gemini
    DB --> Gemini

    Analytics --> UI
    Tax --> UI
    Overlap --> UI

    Analytics --> MCP
    Overlap --> MCP
    DB <--> MCP
```

---

## 3. Canonical Database Tables & Helper APIs (`core/db.py`)

Always use `core/db.py` functions rather than raw ad-hoc `INSERT`/`UPDATE` SQL so `UNIQUE` constraints, `_utc_now()` timestamps, `extra_data` JSON normalization, and baseline invariants stay intact.

| Table | Purpose | Primary / Unique Key | Official Helper Functions (`core/db.py`) |
| :--- | :--- | :--- | :--- |
| `accounts` | Family owners & broker/investment accounts (`Abhishek`, `Tanu`) | `(owner, broker, account_name)` | `get_or_create_account()`, `list_accounts()` |
| `transactions` | Equity/ETF/SIF trade & corporate action cashflows (`BUY`, `SELL`, `DIVIDEND`, `BONUS`, `SPLIT`) | `dedup_hash` | `insert_transactions()`, `query_transactions()`, `compute_tx_dedup_hash()` |
| `holdings` | Current equity/ETF/SIF positions | `(account_id, symbol, asset_type)` | `upsert_holdings()`, `query_holdings()`, `rebuild_holdings_from_transactions()` |
| `holding_baselines` | Reconciled depository snapshots (e.g., CDSL Beneficiary + Pledge) | `(account_id, symbol, asset_type)` | `upsert_holding_baselines()`, `query_holding_baselines()` |
| `mf_holdings` | Mutual fund & GIFT City FoF positions | `(account_id, folio_number, scheme_name)` | `upsert_mf_holdings()`, `query_mf_holdings()` |
| `other_assets` | Static wealth (PPF, EPFO, NPS, Real Estate) included in Net Worth | `(owner, name)` | `query_other_assets()`, `save_other_assets()` |
| `cap_allocations` | Cached SEBI Large/Mid/Small/Other % weights | `asset_key` | `query_cap_allocations()`, `upsert_cap_allocations()` |
| `symbol_aliases` | Broker symbol → Yahoo ticker (`.NS`/`.BO`), ISIN, sector | `raw_symbol` | `save_symbol_alias()`, `get_symbol_aliases()` |
| `import_logs` | Audit trail for every import & holding rebuild (`undo_import_log()` rolls back tagged `transactions`) | `id` | `get_import_logs()`, `undo_import_log()`, `preview_transaction_dedup()` |
| `tax_profiles` | Individual annual tax JSON state (`data_json`) per owner & FY | `(owner, fy)` | `get_tax_profile()`, `upsert_tax_profile()` |
| `mf_stewardship_runs` | MF Intelligence review runs (`ui/tab_stewardship.py`) | `id` | `save_mf_stewardship_run()`, `list_mf_stewardship_runs()` |
| `mf_theses` | Written MF scheme theses & invalidation triggers | `scheme_key` | `get_mf_theses()`, `upsert_mf_thesis()` |
| `mf_source_snapshots` | Retrieved MF factsheet/source snapshots | `id` | `save_mf_source_snapshot()`, `get_latest_mf_source_snapshots()` |

### Additive Utilities & Two-Mac Sync Notes
- **`core/health.py` (`run_data_health_checks()`):** Read-only diagnostics shown in **Upload & Data → Data Health Diagnostics** (SQLite integrity, aliases, AMFI codes, cost basis, baseline reconciliation, tags, SGB maturity, backup freshness).
- **`core/backup_crypto.py`:** Opt-in PBKDF2-HMAC-SHA256 + Fernet encryption controlled by `BACKUP_PASSPHRASE` in `.env` (keep the passphrase in Apple Passwords / Bitwarden, never in Drive or email).
- **Two-Mac Sync Guard:** `core/server_control.py` writes `.sync_meta.json` and blocks `Sync Online` if Google Drive holds a newer snapshot than local disk — always click **`Pull Latest`** when switching MacBooks.
- **New Features to Preserve:** Privacy Mode blur toggle (`ui/sidebar.py`), Import Preview Diff & Undo (`import_log_id`), LTCG ₹1.25L Harvesting & Tax Pack export (`ui/tab_tax.py`), SGB tax-exemption flag, and MF Fee Drag (`ui/tab_holdings.py`).
- **Known Edge Cases:** See Section 8 of [ARCHITECTURE.md](ARCHITECTURE.md) before modifying `core/market_data.py` (`_YF_LOCK`, FX cache key), `core/db.py` (`SPLIT`, `max_baseline_date`, `dedup_hash`), `ui/data_service.py` (in-flight cache race, MCP staleness), or `core/tax.py` (baseline/corporate-action gaps in FIFO harvesting).

### Critical DB Invariants
1. **Depository Baselines (`holding_baselines`)**:
   - When an account has rows in `holding_baselines` (with `max_baseline_date`), `rebuild_holdings_from_transactions()` starts from `holding_baselines` and **only replays transactions with `trade_date > max_baseline_date`**.
   - **Never** wipe `holding_baselines` unless importing a newer full depository snapshot; otherwise pre-tradebook holdings (such as historical `MON100` lots) would disappear.
2. **Metadata Tagging (`region`, `advisory_source`, `advisory_notes`)**:
   - Always call `update_asset_region()` and `update_advisory_source()` in `core/db.py` so both `holdings` and `holding_baselines` stay synchronized.
   - Valid `region`: `'India'` (default) or `'Foreign'` (e.g., `MON100`, `PPFAS_GIFT`).
3. **SIF & Foreign USD Assets**:
   - Specialized Investment Funds (`asset_type = 'SIF'`, e.g., Altiva SIF) live in `holdings`/`transactions` and support `extra_data.manual_ltp` when no exchange quote exists.
   - Foreign USD-denominated funds (e.g., `PPFAS_GIFT` in `mf_holdings`) store `extra_data.cost_currency = 'USD'` / `'live_currency' = 'USD'` and convert dynamically via `fetch_usdinr_rate()` (`USDINR=X`).
4. **Market Data Never Stored in SQLite**:
   - Live quotes, OHLC history, splits, USD/INR FX, and AMFI NAVs live strictly in memory (`core/market_data._TTLCache`, 15 min TTL, plus Streamlit `@st.cache_data(ttl=300)`).

---

## 4. Operational Playbooks (What the User Usually Asks For)

Follow these exact procedures whenever the user drops a screenshot, statement, or chat request.

### Playbook A: e-Pay Tax Challan Screenshot → Update `advance_tax_paid`
When the user uploads a screenshot of the Income Tax **e-Filing → e-Pay Tax → Payment History** page:
1. **Identify Taxpayer & Tax Year:**
   - Top-right profile name maps to `owner` (`ABHISHEK ...` → `"Abhishek"`, `TANU SHUKLA` → `"Tanu"`).
   - Check the **Tax Year** column (e.g., `2026-27` → `fy="2026-27"`).
2. **Verify Pagination:**
   - Check `"1 of 1 pages"` at the bottom. If there are multiple pages, ask the user for the remaining pages before overwriting!
3. **Sum Challans Carefully:**
   - Sum all `Advance Tax(100)` rows for that `Tax Year` (and note any `Self Assessment Tax(300)` if present, clarifying with the user).
   - Compare against existing `profile["advance_tax_paid"]` in `tax_profiles`:
     - e-Pay Tax `Payment History` shows all challans remitted via e-Filing for that taxpayer/year. Note if any prior payment was made offline/outside e-Filing before overwriting.
4. **Persist via Python Helper (targeting the live `PORTFOLIO_DB_PATH`):**
   ```python
   from core.db import get_tax_profile, upsert_tax_profile
   from core.tax import default_tax_profile, compute_tax_summary

   profile = get_tax_profile(owner, fy) or default_tax_profile(owner, fy)
   profile["advance_tax_paid"] = float(total_advance_tax)
   upsert_tax_profile(owner, fy, profile)
   summary = compute_tax_summary(profile)
   ```
5. **Verify & Report:**
   - Read back via `personal-portfolio` MCP `run_readonly_sql`:
     `SELECT owner, fy, json_extract(data_json, '$.advance_tax_paid') AS advance_tax_paid, updated_at FROM tax_profiles WHERE owner = ? AND fy = ?;`
   - Report old value → new value, list each challan (Date, Bank Ref, Amount), and show updated `net_tax_payable` and Q3/Q4 `net_due_now`.

### Playbook B: Income Tax AIS (Form 168) / Form 26AS Screenshot or PDF → Update `tax_profiles`
When the user uploads an **AIS (Form 168)** or **Form 26AS** screenshot or PDF:
1. **Verify Assessee & Tax Year (T.Y.):** Confirm `TANU SHUKLA` → `"Tanu"` or `ABHISHEK` → `"Abhishek"`, and `T.Y. 2026-27` → `fy="2026-27"`.
2. **Only Count `STATUS = Active` Rows (AIS):** Ignore `Inactive` rows.
3. **Field Mapping Rules (Critical Anti-Mistake Guards):**
   - **Salary (`TDS-392` / `192`):** Check the date range (`COUNT` / months shown). If AIS/26AS only covers partial months and `profile["gross_salary"]` already contains the annualized Form 16 / compensation-letter figure with `assume_salary_tds_full = True`, **DO NOT overwrite full-year `gross_salary` with partial YTD salary** unless the user explicitly asks to switch to YTD-only salary. Mention what AIS/26AS showed vs. what was preserved.
   - *(Note on Abhishek's Salary Letter: Fixed Pay + annual May Cash/Share Bonus minus exempt ~4.2% Employer PF is already reflected in `gross_salary`; never double-add bonus on top of a Form 16 / total compensation figure.)*
   - **Interest (`TDS-393(1)` — Bank / FD / EPF Trust):**
     - **Important:** Taxable interest from an **Employees Provident Fund Trust** (e.g., `BITS EMPLOYEES PROVIDENT FUND TRUST`) goes into **`epf_interest`** (separate from HDFC `bank_interest`), and its TDS goes into `tds_interest`. `compute_tax_summary()` sums `bank_interest + epf_interest + other_income`.
     - In the UI (`tab_tax.py`), AIS PDF upload uses a **Scan & Preview** step with **safe-merge guards**: `0.0` from AIS never overwrites a non-zero DB field, and `advance_tax_paid` takes `max(current, ais)`.
   - **Dividends (`TDS-394` / `194` / `194K`):** Update `dividend_income` and `tds_dividend`.
   - **LRS TCS (`TCS-394` / `206C(1G)` — e.g., PPFAS GIFT City USD transfers):** Update `tds_lrs_tcs` with the **TCS collected/deposited** amount (not the remittance principal!).
   - **Advance Tax (`Part B3` & e-Pay Tax Challans):** Log individual e-Pay Tax challans in `profile["advance_tax_challans"]` (`{"date", "ref", "type", "amount", "notes"}`) and keep `advance_tax_paid = sum(challans)` so AIS Part B3 never overwrites newer e-Pay Tax payments.
4. **PDF Automation Option:** If given an AIS Form 168 or TRACES Form 26AS PDF (+ password `PAN + DOB` in `DDMMYYYY`), call `ingestion.tax_statements.parse_ais_or_26as_pdf(pdf_bytes, password, fy)`. The UI (`tab_tax.py`) provides a **Scan & Preview** safe-merge step so `0` never wipes non-zero DB fields and challans are deduplicated.

### Playbook C: 5paisa Tax P&L, HDFC Bank Statement & Meru Capital Invoices
- **5paisa Tax P&L (`.xlsx`/`.xls`/`.csv`):**
  - Parsed by `ingestion.tax_statements.parse_fivepaisa_tax_pnl()`, which also extracts `detected_fy` (warning in UI if it mismatches selected `tax_fy`) and avoids misclassifying `"Pre-Tax"` / `"Non-Speculative"` rows.
  - `stcg_equity` = `parsed["stcg_equity"] + non_5p["stcg"]` and `ltcg_equity` = `parsed["ltcg_equity"] + non_5p["ltcg"]`, where `non_5p = compute_non_5paisa_realized_cg(owner, fy)` computes FIFO realized CG from non-5paisa accounts (e.g., Altiva SIF) and explicitly excludes 5paisa to prevent double counting.
  - Updates `fno_pnl`, `commodity_pnl`, `intraday_pnl`, `fno_comm_charges`, `last_5paisa_file`.
- **Meru Capital 30% Fee (`meru_invoices`):**
  - F&O + Commodity accounts are managed by **Meru Capital** at `30%` profit share (`meru_fee_pct = 30.0`, `meru_include_gst = False` when 30% is treated as GST-inclusive, or check invoice notes).
  - **Anti-Double-Counting Invariant (`core/tax.py:compute_meru_deduction`):**
    - `net_trading_profit = (fno_pnl + commodity_pnl) - fno_comm_charges`.
    - Each dict in `profile["meru_invoices"]` has `{"date", "period", "profit_covered", "fee_amount", "notes"}`.
    - If `profit_covered == 0`, `compute_meru_deduction()` infers covered profit as `fee_amount / effective_rate` (`fee_amount / 0.30`). Meru's 30% fee is **GST-inclusive** (~25.42% base + 18% IGST = 30% total), so `meru_include_gst=False` and `fee_amount` equals the full 30% total invoice.
    - Tentative 30% deduction applies **only** to `max(0, net_trading_profit - covered_profit)`.
    - Always append real invoices to `profile["meru_invoices"]` rather than inflating `fno_comm_charges`.

### Playbook D: Trade, Holding, MF, Alt Asset & Ticker Updates
- **Quick Trade Delta:** Use MCP tool `add_trade_delta` or `ingestion.manual_delta.add_manual_trades(text, owner, broker, account_name, region, advisory_source, advisory_notes)`. Format: `YYYY-MM-DD BUY|SELL|DIVIDEND|BONUS|SPLIT SYMBOL QTY @ PRICE` (or `AMOUNT=`).
- **5paisa Tradebook / Holding Import:** `ingestion.fivepaisa.import_fivepaisa_file(...)`. Note: `replace_holdings=True` updates `holdings` while preserving existing `region`, `advisory_source`, `advisory_notes` on matching symbols.
- **CAMS / KFintech CAS MF Import:** `ingestion.cams_cas.import_cams_cas(...)`.
- **Static / Alternative Assets (`other_assets`):** Use `query_other_assets()` and `save_other_assets()` for PPF, EPFO, Protean NPS, and Real Estate. (Never delete untouched rows—`save_other_assets()` replaces all rows for the target owner scope or full table when `owner=None`, so always read existing rows first, update/append, and save back.)
- **Broken Ticker / Missing Live Price:** Use MCP tool `add_symbol_mapping(raw_symbol, yahoo_symbol, isin, company_name, sector)` or `core.db.save_symbol_alias()` + add permanent overrides in `config.SYMBOL_OVERRIDES`.
- **MF Constituent Overlap (`check_mf_stock_overlap`):** Reads optional `data/mf_constituents.json` (or `.csv`) if present; if absent, `overlap.py` reports `data_source="unavailable"` and falls back to category-level metadata warnings without fabricating stock-level overlap percentages.

---

## 5. How the Tax & Advance Tax Engine Works (`core/tax.py`)

When explaining numbers on the **Tax & Advance Tax** tab to the user, stick strictly to these implemented rules:
1. **Individual Computation Only:** Taxes are computed strictly per owner (`Abhishek` and `Tanu` separately—never combined).
2. **FY 2026-27 New Tax Regime Slabs (`115BAC`):**
   - `0–4L`: 0% | `4–8L`: 5% | `8–12L`: 10% | `12–16L`: 15% | `16–20L`: 20% | `20–24L`: 25% | `>24L`: 30%.
   - Standard Deduction on Salary: `₹75,000` (`STANDARD_DEDUCTION_NEW`). Employer NPS u/s `80CCD(2)` deducted from `gross_salary`.
   - Section 87A rebate: up to `₹60,000` on slab tax if `total_slab_income <= ₹12L` and `total_taxable_income <= ₹12L`.
3. **Special Rates & Surcharge Caps:**
   - Equity/MF **STCG (111A)**: `20%`.
   - Equity/MF **LTCG (112A)**: `12.5%` above `₹1,25,000` exemption (`LTCG_112A_EXEMPTION`).
   - **Surcharge (`50L–1Cr: 10%`, `1Cr–2Cr: 15%`, `>2Cr: 25%`)**: Capped at **`15%`** on **STCG, LTCG, and Dividend income** (with marginal relief check at 50L / 1Cr / 2Cr), plus **4% Health & Education Cess**.
4. **Loss Set-Off Waterfall:**
   - `STCL` offsets `STCG` first, then `LTCG` (excess carried forward). `LTCL` offsets `LTCG` only.
   - Non-speculative **F&O/Commodity business loss** offsets `other_cg_slab`, `bank_interest + other_income`, `net_stcg`, `dividend_income`, and `net_ltcg`—**never Salary**.
   - Speculative intraday loss offsets speculative intraday gains only.
5. **Quarterly Advance Tax Schedule (`Q1`–`Q4`) — CRITICAL EXPLANATION:**
   - `advance_tax_base = max(0, total_tax_liability - total_tds_tcs)` computed **strictly from YTD income entered/uploaded so far** (it does **NOT** forecast Jan–Mar F&O profits).
   - Statutory cumulative percentages: **Q1 (`15 Jun`) 15%**, **Q2 (`15 Sep`) 45%**, **Q3 (`15 Dec`) 75%**, **Q4 (`15 Mar`) 100%**.
   - Every row shows the **same** `advance_tax_paid` in `Paid Till Date (₹)`, and **`Net Due Now (₹)` is CUMULATIVE from today** (`max(0, Cum. Required - advance_tax_paid)`), **NOT incremental** on top of the prior row.
   - Example: If Q3 (`75%`) shows `₹15L` due now and Q4 (`100%`) shows `₹21.7L` due now, paying `₹15L` in December drops Q3 to `₹0` and drops Q4 from `₹21.7L` to `₹6.7L` (assuming zero new income in Jan–Mar).

---

## 6. Owner Preferences & Analytical Style (How to Advise the User)

Whenever the user asks for portfolio analysis, fund recommendations, or comparisons:
1. **Family & Account Context:**
   - Two primary owners: **Abhishek** and **Tanu** (plus minor PPF). Portfolio views support `Abhishek`, `Tanu`, and `Combined`.
   - Core holdings span Indian direct equities/SIFs, US Nasdaq exposure (`MON100` + `PPFAS GIFT`), Indian active boutique MFs, and static retirement/real estate (`other_assets`).
2. **Mutual Fund Preferences (Strong Convictions):**
   - **Direct Plan – Growth** only.
   - **PMS-pedigree / founder-led boutique AMCs** (e.g., WhiteOak, Helios, Capitalmind, Unifi, Old Bridge, Carnelian, TRUSTMF) over bloated legacy bank-owned AMCs.
   - **Nimble AUM** — avoid ₹50,000 Cr+ asset bloat where small/mid-cap agility dies.
   - **Zero AMC overlap** — the user strongly avoids buying a second active fund from an AMC already in the portfolio (recognizing house-wide research pools often create 30–40% stock overlap).
   - **High-conviction / active bets** over closet indexers.
3. **How to Analyze & Compare Funds (Do Not Give Textbook Fluff):**
   - **Never** rely on theoretical category stereotypes (e.g., do not claim "Flexi Caps stay in Large Caps while Multi Caps force 50% Mid+Small" when the user's actual boutique Flexi Caps hold ~37% to ~86% Mid+Small!).
   - Always fetch and compare **actual empirical metrics** (via web search / factsheets + `check_mf_stock_overlap`):
     - Actual **Large / Mid / Small % split**
     - **Number of stocks** & top-10 concentration
     - **Portfolio Turnover Ratio** (call out *"closet momentum"* when a "Buy Right, Sit Tight" house runs 175%+ turnover!)
     - **Fund manager tenure + team churn + PMS track record** (specifically in **choppy/bear/value-rotation regimes** like 2018, 2019, 2022, and 2024–2026 corrections)
     - **Max Drawdown, Volatility (Std Dev), Sharpe, Sortino, and Downside Capture**
     - **Direct-stock & style overlap** with the user's actual holdings in `portfolio.db`
     - **Where the alpha actually comes from** (e.g., earnings momentum vs valuation/OpcoFinco vs capital-cycle value vs GARP) and whether it adds a genuinely differentiated regime diversifier.
4. **Communication Style:**
   - The user is **not a software engineer**—keep technical explanations crisp, translate code/DB state into plain financial outcomes, cite real rupee figures from `portfolio.db` when explaining calculations, and avoid fluff or hedging.

---

## 7. Full Reinstall / New Mac / New AI Account Checklist

If reinstalling from scratch (new Mac, formatted OS, or a different AI account):
1. **Restore Folder from Backup:**
   - Copy the latest `portfolio-dashboard-backup-*.zip` from Google Drive (`My Drive/Portfolio-Dashboard-Backup/`) to local disk (e.g., `~/Projects/portfolio-dashboard`, **not** inside Google Drive). Unzip it.
   - Ensure `data/portfolio.db` is inside `<REPO_ROOT>/data/portfolio.db` and `.env` (with `GEMINI_API_KEY=...`) is in `<REPO_ROOT>/.env`.
2. **Rebuild Python Environment & Verify:**
   ```bash
   cd ~/Projects/portfolio-dashboard
   uv sync --extra dev
   .venv/bin/pytest -q
   ./start_dashboard.command
   ```
3. **Connect `personal-portfolio` MCP Server:**
   Register in your AI client's MCP config (`claude_desktop_config.json`, `~/.cursor/mcp.json`, or Antigravity `mcp_config.json`):
   ```json
   {
     "mcpServers": {
       "personal-portfolio": {
         "command": "/ABS/PATH/TO/portfolio-dashboard/.venv/bin/python",
         "args": ["/ABS/PATH/TO/portfolio-dashboard/mcp_server.py"]
       }
     }
   }
   ```
   *(Optional env override if DB is elsewhere: `"env": {"PORTFOLIO_DB_PATH": "/abs/path/to/portfolio.db"}`.)*
4. **User's 1-Line Starter Prompt for Any Brand-New AI:**
   > *"Read `AGENTS.md` and `ARCHITECTURE.md` first, verify the live `portfolio.db` and `personal-portfolio` MCP connection, and then help me with [paste screenshot or question]."*
