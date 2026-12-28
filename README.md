# Personal Portfolio Dashboard & MCP Server

A portable, local-first Indian equities, ETFs, and mutual funds portfolio tracker built for multi-owner **Individual** and **Combined** family views.

- **100% Local SQLite Storage (`data/portfolio.db`)** — holdings, CDSL depository baselines, transactions, mutual fund folios, symbol aliases, and advisory/region tags stay on your Mac.
- **On-Demand Live Market Data** — stock/ETF prices and index benchmarks come from Yahoo Finance (`yfinance`), and mutual fund NAVs come from AMFI (`mftool`), cached only in memory (never written into SQLite).
- **Three Ways to Use & Audit:**
  1. **Visual Streamlit Dashboard (`app.py`, 7 Tabs)** — Overview KPIs, Advisory & Region breakdowns, Benchmark & Segment Simulator (`Overall Combined` + `India`/`Foreign`/`Advisory` overlay, 7-Peer Category Medians, and **Rolling Returns & Drawdown Lab** with `6M | 1Y | 3Y`, annualized-equivalent hurdle, current drawdown & Ulcer Index), Holdings & Movers (incl. SIF/SGB & Est. Annual MF Fee Drag), MF Intelligence, Alt Assets (NPS/EPFO/PPF/Real Estate), Tax & Advance Tax (FY 2026-27 New Regime, dropdown-agnostic 5paisa/AIS/26AS/Salary Sheet/Meru Invoice PDF/HDFC uploaders, ₹1.25L LTCG Harvesting & Tax Pack export), and Upload & Data (5paisa suite, preview diff, undo import, Data Health Diagnostics) — plus a sidebar **Privacy Mode** blur toggle.
  2. **Local FastMCP Server (`mcp_server.py`)** — ask questions or add monthly trade deltas in plain English inside **Claude Desktop**, **Claude Code**, **Cursor**, or **Antigravity**.
  3. **AI-Ready Documentation** — see [AGENTS.md](AGENTS.md) for the universal AI operating manual & screenshot-to-DB playbooks, [ARCHITECTURE.md](ARCHITECTURE.md) for a full module-by-module audit guide & diagrams, and [CLAUDE.md](CLAUDE.md) for quick invariants.

---

## 1. Fresh Mac / Post-Format Rebuild Instructions

After copying this folder back from Google Drive (recommended location: `~/Projects/portfolio-dashboard`, **not** inside a live cloud-sync folder while running SQLite):

### Prerequisites
- **Python 3.11+**
- **`uv`** package manager (`curl -LsSf https://astral.sh/uv/install.sh | sh` or `brew install uv`)

### Rebuild & Launch in One Step
Double-click **`start_dashboard.command`** (or run it from Terminal):

```bash
cd /path/to/portfolio-dashboard
chmod +x start_dashboard.command scripts/package_backup.sh
./start_dashboard.command
```

`start_dashboard.command` automatically detects its own directory, rebuilds `.venv` from `pyproject.toml` + `uv.lock` if `.venv` is missing, and launches Streamlit at `http://localhost:8501`.

Or manually with `uv`:

```bash
cd /path/to/portfolio-dashboard
uv sync --extra dev
.venv/bin/pytest -q
.venv/bin/streamlit run app.py
```

### API Keys (`.env`)
Copy `.env.example` to `.env`:
- `GEMINI_API_KEY` *(optional)*: used as a fallback inside **Overview → Refresh Cap Split** if public disclosures leave any asset unresolved.
- `PORTFOLIO_DB_PATH` *(optional)*: overrides the default `data/portfolio.db` location.
- `BACKUP_PASSPHRASE` *(optional)*: enables PBKDF2-HMAC-SHA256 + Fernet encryption (`portfolio.db.enc` / `.zip.enc`) for Google Drive backups. Store a copy safely in Apple Passwords / Bitwarden — never inside Google Drive or email.

---

## 2. Configure the Local MCP Server (Claude Desktop / Cursor / Antigravity)

Replace `/ABS/PATH/TO/portfolio-dashboard` with the actual folder path on your Mac:

```json
{
  "mcpServers": {
    "personal-portfolio": {
      "command": "/ABS/PATH/TO/portfolio-dashboard/.venv/bin/python",
      "args": [
        "/ABS/PATH/TO/portfolio-dashboard/mcp_server.py"
      ]
    }
  }
}
```

Where to paste on Mac:
- **Claude Desktop**: `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Cursor**: `~/.cursor/mcp.json` (or `.cursor/mcp.json` in your workspace)
- **Antigravity**: MCP Servers configuration (`mcp_config.json`)

Exposed MCP tools (`mcp_server.py`):
- `list_portfolio_accounts`
- `get_portfolio_summary`
- `get_holdings_detail`
- `get_mf_holdings_detail`
- `get_transactions_history`
- `compare_against_benchmark` (supports `benchmark`, `start_date`, `end_date`, `exclude_symbols`, `region`, `advisory_source`)
- `check_mf_stock_overlap`
- `add_trade_delta`
- `add_symbol_mapping`
- `run_readonly_sql`

Available benchmark keys: `NIFTY_50`, `NIFTY_MIDCAP_150`, `NIFTY_MIDCAP_50`, `NIFTY_SMALLCAP_250`, `NIFTY_NEXT_50`, `SENSEX`.

---

## 3. Key Features & Workflows

### CDSL Source-of-Truth Baselines (`holding_baselines`)
- Depository statements (like CDSL Beneficiary + Pledge) can be stored in `holding_baselines` as of `as_of_date`.
- `rebuild_holdings_from_transactions()` starts from those baselines and only applies transactions with `trade_date > max(baseline.as_of_date)`, ensuring imported/pre-tradebook holdings (e.g., `MON100`) are never wiped out when new monthly trades are added.
- `compare_portfolio_vs_benchmark()` unwinds transactions backward from `holding_baselines` so historical benchmark replays include all baseline positions accurately.

### Region (`India` / `Foreign`) & Advisory Tracking
- Every holding, baseline, MF holding, and transaction carries `region`, `advisory_source`, and `advisory_notes`.
- **Benchmarks** always plots the primary **Overall Combined** line + Benchmark, and offers a **Compare Segment** dropdown (`Region: India`, `Region: Foreign`, `Advisory: Self`, etc.) plus a Mutual Fund dropdown to overlay individual funds or segments.

### One-Click Server Restart & Two-Mac Sync
- The sidebar includes **Refresh** (clears in-memory cache), **Restart** (`core/server_control.py`), **Sync Online** (snapshots `portfolio.db` to Google Drive + private data repo and pushes tracked code updates to GitHub, with a `.sync_meta.json` guard that blocks overwriting a newer remote DB), **Pull Latest** (fast-forwards code and restores latest DB, decrypting `.enc` automatically when `BACKUP_PASSPHRASE` is set), and **Privacy Mode (Hide ₹)**.
- Always click **Pull Latest** before editing on a different MacBook, and explicitly `git add` any newly created files before pushing (since `Sync Online` runs `git add -u`).

---

## 4. Backing Up Locally & to Google Drive

Run the packager script to generate a clean, `.venv`-free folder and `.zip` archive (contains source code, docs, `pyproject.toml`, `uv.lock`, and `data/portfolio.db`—explicitly excluding `.env` secrets and `.git/`):

```bash
./scripts/package_backup.sh
```

> **Important:** Do **not** run SQLite (`data/portfolio.db`) directly inside a live Google Drive / iCloud sync folder while Streamlit or MCP is running, as concurrent sync locks can corrupt SQLite. Keep the working copy on local disk (e.g., `~/Projects/portfolio-dashboard`) and copy the generated backup `.zip` (or `data/portfolio.db`) to Google Drive.
