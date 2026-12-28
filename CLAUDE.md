# AI Assistant Guide (`CLAUDE.md`)

You are working inside **Personal Portfolio Dashboard (`portfolio-dashboard`)**, a local-first Indian equities, ETFs, mutual funds, alternative assets, and Income Tax analytics app + FastMCP server for multi-owner family portfolios (`Abhishek`, `Tanu`, `Combined`).

**Read these two documents before acting:**
1. [AGENTS.md](AGENTS.md) — **Full Operating Manual**: live DB verification, screenshot-to-DB update playbooks (e-Pay Tax, AIS Form 168, 5paisa Tax P&L, HDFC Bank, Meru invoices, trades/holdings), advance tax math rules, owner investment preferences, and reinstall checklist.
2. [ARCHITECTURE.md](ARCHITECTURE.md) — **System & Audit Reference**: Mermaid architecture & ER diagrams, full 13-table SQLite schema, financial & tax math, market data cache, security guardrails, and **Section 8: Known Architectural Edge Cases & SRE Audit Notes**.

---

## Quick Commands

```bash
# 1. Run full test suite (always run after edits)
.venv/bin/pytest -q

# 2. Launch Streamlit dashboard
./start_dashboard.command
# or: .venv/bin/streamlit run app.py

# 3. Rebuild environment from scratch on a new Mac
uv sync --extra dev

# 4. Create a clean portable backup zip (excludes .venv, .git, .env; keeps data/portfolio.db)
./scripts/package_backup.sh
```

---

## Critical Invariants (Do Not Break)

1. **Verify the Single Active Database First:**
   - Before reading or editing SQLite, confirm whether `PORTFOLIO_DB_PATH` is set and which repo directory runs Streamlit (`8501`/`8502`) and `mcp_server.py`. Never edit a stale clone or run SQLite directly inside a live Google Drive / iCloud sync folder.
   - Always verify DB mutations afterward via `personal-portfolio` MCP (`run_readonly_sql`) or a fresh `core.db` read.
2. **Depository Baseline Integrity (`holding_baselines`):**
   - Accounts with imported depository snapshots store a reconciled baseline (`as_of_date`) in `holding_baselines` when transaction CSVs only cover recent periods.
   - Never wipe `holding_baselines` unless re-importing a newer depository statement. `rebuild_holdings_from_transactions()` relies on it to preserve pre-baseline holdings when new monthly trades are added.
3. **Metadata Columns (`region`, `advisory_source`, `advisory_notes`):**
   - Always use `update_asset_region()` or `update_advisory_source()` in `core/db.py` when updating tags so both `holdings` and `holding_baselines` stay in sync.
   - Valid `region` values: `'India'` (default) or `'Foreign'`.
4. **Tax Profiles & Meru Capital Invoices (`tax_profiles`, `core/tax.py`):**
   - Tax computation is strictly **Individual** (`Abhishek` and `Tanu` separately, FY 2026-27 New Regime `115BAC`).
   - Never overwrite full-year `gross_salary` with partial H1 AIS salary when `assume_salary_tds_full=True` unless requested.
   - EPF taxable interest from AIS/26AS (`TDS-393(1)`/`194A`) belongs in `epf_interest` + `tds_interest` (separate from HDFC `bank_interest`).
   - Log e-Pay Tax challans in `advance_tax_challans` (`advance_tax_paid = sum(challans)`); AIS/26AS safe-merge never clobbers higher `advance_tax_paid` or non-zero fields with `0`.
   - Meru Capital's 30% fee is **GST-inclusive** (`fee_amount` = full 30% total); store actual invoices in `profile["meru_invoices"]` so `compute_meru_deduction()` applies the tentative 30% estimate only to remaining uninvoiced positive profit.
   - Quarterly advance tax `net_due_now` is **cumulative from today** (`Cum. Required - advance_tax_paid`), computed on YTD income only.
5. **Public Market Data Is Never Stored in SQLite:**
   - All live prices, historical series, splits, USD/INR FX (`USDINR=X`), and AMFI NAVs stay in memory (`core/market_data.py`).
6. **Git Tracking (`Sync Online` uses `git add -u`):**
   - Explicitly `git add` any newly created `.py`, `.md`, or `.sh` files before committing/syncing; `core/server_control.py:sync_code_to_github()` only stages already-tracked files.
7. **Live DB Safety, Encryption & Secrets:**
   - Never run `scripts/seed_demo.py --reset` against `data/portfolio.db`. Only test against `tmp_path` or a temp DB.
   - Copy a backup before bulk DB edits.
   - `GEMINI_API_KEY` and optional `BACKUP_PASSPHRASE` live in `.env` (gitignored). Never print or commit secrets, PANs, Aadhaar, phone numbers, emails, addresses, or personal rupee balances into tracked files.
8. **New Modules, Invariants & Known Edge Cases:**
   - Key features: `core/health.py` (Data Health), `core/backup_crypto.py` (opt-in Fernet encryption), `ingestion/fivepaisa_suite.py` (multi-sheet 5paisa suite), **Rolling Returns & Drawdown Lab** (`6M`/`1Y`/`3Y` actual-day CAGR, annualized 12% hurdle, Ulcer/current DD, PRI caveat), **Meru Invoice PDF & Employer Salary Tax Sheet PDF** uploaders (dropdown-agnostic), `import_log_id` + `preview_transaction_dedup()` + `undo_import_log()`, `compute_tax_harvesting_plan()` + `build_tax_pack_export()` (SGB flagged), `compute_fee_drag()`, Privacy Mode toggle, and `.sync_meta.json` remote-newer guard.
   - **Must-preserve technical rules:** Normalize datetime keys to midnight `datetime64[ns]` before `pd.merge_asof()`; never share `requests.Session` across worker threads; use Streamlit 1.67 `stButtonGroup`/`[data-selected]` CSS + `[theme] primaryColor = "#3B6FD8"`; place Plotly legends below plots (`style_plotly_fig()`) + truncate MF labels with `short_scheme_name()`; suppress incomplete-ledger XIRR (`>300%` or uncovered pre-window sells); keep `bench_units = v0 / b0` when multiplying by raw `bx`; invert baseline `SPLIT`s in reverse chronological order.
   - Review Section 8 of [ARCHITECTURE.md](ARCHITECTURE.md) before changing `dedup_hash`, `SPLIT` handling, `max_baseline_date`, `_YF_LOCK`, multi-process caching, or `sync_online` / `pull_online`.
