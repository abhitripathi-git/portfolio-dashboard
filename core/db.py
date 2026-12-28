"""SQLite database layer with multi-user (Abhishek/Tanu) and flexible JSON extra_data support."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from config import DATA_DIR, DB_PATH, DEFAULT_OWNERS

_INITIALIZED_DB_KEYS: set[tuple[str, bool]] = set()
_INIT_LOCK = threading.Lock()
_ALLOWED_MIGRATION_TABLES = frozenset({"transactions", "holdings", "mf_holdings", "holding_baselines"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def get_connection(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """Yield a SQLite connection with WAL mode & FK enabled, committing and closing cleanly on exit."""
    path = Path(db_path) if db_path else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -16000;")
        yield conn
        if conn.in_transaction:
            conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str | None = None, seed_default_owners: bool = True) -> Path:
    """Initialize SQLite tables and indexes if they do not exist."""
    path = Path(db_path) if db_path else DB_PATH
    try:
        st_ino = path.stat().st_ino if path.exists() else None
    except OSError:
        st_ino = None
    cache_key = (str(path.resolve()), bool(seed_default_owners), st_ino)
    with _INIT_LOCK:
        if st_ino is not None and cache_key in _INITIALIZED_DB_KEYS:
            return path
    with get_connection(path) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner TEXT NOT NULL,
                broker TEXT NOT NULL DEFAULT '5paisa',
                account_name TEXT NOT NULL,
                account_code TEXT DEFAULT '',
                extra_data TEXT DEFAULT '{}',
                created_at TEXT NOT NULL,
                UNIQUE(owner, broker, account_name)
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                trade_date TEXT NOT NULL,
                symbol TEXT NOT NULL,
                isin TEXT DEFAULT '',
                exchange TEXT DEFAULT 'NSE',
                asset_type TEXT NOT NULL DEFAULT 'EQUITY',
                side TEXT NOT NULL CHECK(side IN ('BUY', 'SELL', 'DIVIDEND', 'BONUS', 'SPLIT')),
                quantity REAL NOT NULL,
                price REAL NOT NULL DEFAULT 0.0,
                amount REAL NOT NULL DEFAULT 0.0,
                fees REAL NOT NULL DEFAULT 0.0,
                source TEXT DEFAULT 'manual',
                region TEXT NOT NULL DEFAULT 'India',
                advisory_source TEXT NOT NULL DEFAULT 'Self',
                advisory_notes TEXT NOT NULL DEFAULT '',
                dedup_hash TEXT UNIQUE,
                extra_data TEXT DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tx_account_date
                ON transactions(account_id, trade_date);
            CREATE INDEX IF NOT EXISTS idx_tx_symbol
                ON transactions(symbol);

            CREATE TABLE IF NOT EXISTS holdings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                symbol TEXT NOT NULL,
                isin TEXT DEFAULT '',
                company_name TEXT DEFAULT '',
                exchange TEXT DEFAULT 'NSE',
                asset_type TEXT NOT NULL DEFAULT 'EQUITY',
                quantity REAL NOT NULL,
                avg_price REAL NOT NULL DEFAULT 0.0,
                invested_value REAL NOT NULL DEFAULT 0.0,
                as_of_date TEXT NOT NULL,
                source TEXT DEFAULT 'manual',
                region TEXT NOT NULL DEFAULT 'India',
                advisory_source TEXT NOT NULL DEFAULT 'Self',
                advisory_notes TEXT NOT NULL DEFAULT '',
                extra_data TEXT DEFAULT '{}',
                updated_at TEXT NOT NULL,
                UNIQUE(account_id, symbol, asset_type)
            );

            CREATE TABLE IF NOT EXISTS mf_holdings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                folio_number TEXT NOT NULL DEFAULT '',
                scheme_name TEXT NOT NULL,
                amfi_code TEXT DEFAULT '',
                isin TEXT DEFAULT '',
                units REAL NOT NULL,
                avg_nav REAL NOT NULL DEFAULT 0.0,
                invested_value REAL NOT NULL DEFAULT 0.0,
                as_of_date TEXT NOT NULL,
                source TEXT DEFAULT 'cams_cas',
                region TEXT NOT NULL DEFAULT 'India',
                advisory_source TEXT NOT NULL DEFAULT 'Self',
                advisory_notes TEXT NOT NULL DEFAULT '',
                extra_data TEXT DEFAULT '{}',
                updated_at TEXT NOT NULL,
                UNIQUE(account_id, folio_number, scheme_name)
            );

            CREATE TABLE IF NOT EXISTS symbol_aliases (
                raw_symbol TEXT PRIMARY KEY,
                yahoo_symbol TEXT NOT NULL,
                isin TEXT DEFAULT '',
                company_name TEXT DEFAULT '',
                sector TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS import_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
                source_type TEXT NOT NULL,
                filename TEXT DEFAULT '',
                rows_inserted INTEGER NOT NULL DEFAULT 0,
                rows_skipped INTEGER NOT NULL DEFAULT 0,
                notes TEXT DEFAULT '',
                imported_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS holding_baselines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                symbol TEXT NOT NULL,
                isin TEXT DEFAULT '',
                company_name TEXT DEFAULT '',
                exchange TEXT DEFAULT 'NSE',
                asset_type TEXT NOT NULL DEFAULT 'EQUITY',
                quantity REAL NOT NULL,
                avg_price REAL NOT NULL DEFAULT 0.0,
                invested_value REAL NOT NULL DEFAULT 0.0,
                as_of_date TEXT NOT NULL,
                source TEXT DEFAULT 'cdsl_dp',
                region TEXT NOT NULL DEFAULT 'India',
                advisory_source TEXT NOT NULL DEFAULT 'Self',
                advisory_notes TEXT NOT NULL DEFAULT '',
                extra_data TEXT DEFAULT '{}',
                updated_at TEXT NOT NULL,
                UNIQUE(account_id, symbol, asset_type)
            );

            CREATE TABLE IF NOT EXISTS other_assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner TEXT NOT NULL DEFAULT 'Abhishek',
                name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'Other',
                invested_value REAL NOT NULL DEFAULT 0.0,
                current_value REAL NOT NULL DEFAULT 0.0,
                as_of_date TEXT NOT NULL,
                notes TEXT DEFAULT '',
                extra_data TEXT DEFAULT '{}',
                updated_at TEXT NOT NULL,
                UNIQUE(owner, name)
            );

            CREATE TABLE IF NOT EXISTS cap_allocations (
                asset_key TEXT PRIMARY KEY,
                asset_class TEXT NOT NULL DEFAULT 'EQUITY',
                tax_category TEXT NOT NULL DEFAULT '',
                large_pct REAL NOT NULL DEFAULT 0.0,
                mid_pct REAL NOT NULL DEFAULT 0.0,
                small_pct REAL NOT NULL DEFAULT 0.0,
                other_pct REAL NOT NULL DEFAULT 0.0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tax_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner TEXT NOT NULL DEFAULT 'Abhishek',
                fy TEXT NOT NULL DEFAULT '2026-27',
                data_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                UNIQUE(owner, fy)
            );

            CREATE TABLE IF NOT EXISTS mf_stewardship_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_scope TEXT NOT NULL DEFAULT 'Combined',
                model_used TEXT NOT NULL DEFAULT '',
                headline TEXT NOT NULL DEFAULT '',
                snapshot_json TEXT NOT NULL DEFAULT '{}',
                brief_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mf_theses (
                scheme_key TEXT PRIMARY KEY,
                scheme_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT '',
                expected_alpha TEXT NOT NULL DEFAULT '',
                accepted_risks TEXT NOT NULL DEFAULT '',
                invalidation_triggers TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'proposed',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mf_source_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scheme_key TEXT NOT NULL,
                scheme_name TEXT NOT NULL,
                source_url TEXT NOT NULL DEFAULT '',
                doc_date TEXT NOT NULL DEFAULT '',
                portfolio_as_of_date TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL DEFAULT '',
                retrieved_at TEXT NOT NULL,
                metrics_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE INDEX IF NOT EXISTS idx_mf_src_snap_key
                ON mf_source_snapshots(scheme_key, id DESC);

            CREATE INDEX IF NOT EXISTS idx_holdings_acct
                ON holdings(account_id);
            CREATE INDEX IF NOT EXISTS idx_mf_holdings_acct
                ON mf_holdings(account_id);
            CREATE INDEX IF NOT EXISTS idx_baselines_acct
                ON holding_baselines(account_id);
            CREATE INDEX IF NOT EXISTS idx_other_assets_owner
                ON other_assets(owner);
            """
        )
        for tbl in ("transactions", "holdings", "mf_holdings", "holding_baselines"):
            if tbl not in _ALLOWED_MIGRATION_TABLES:
                raise ValueError(f"Disallowed migration table: {tbl}")
            existing_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            if "region" not in existing_cols:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN region TEXT NOT NULL DEFAULT 'India'")
            if "advisory_source" not in existing_cols:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN advisory_source TEXT NOT NULL DEFAULT 'Self'")
            if "advisory_notes" not in existing_cols:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN advisory_notes TEXT NOT NULL DEFAULT ''")
        tx_cols = {r["name"] for r in conn.execute("PRAGMA table_info(transactions)").fetchall()}
        if "import_log_id" not in tx_cols:
            conn.execute("ALTER TABLE transactions ADD COLUMN import_log_id INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_import_log_id ON transactions(import_log_id)")
        mf_cols = {r["name"] for r in conn.execute("PRAGMA table_info(mf_holdings)").fetchall()}
        if "tax_category" not in mf_cols:
            conn.execute("ALTER TABLE mf_holdings ADD COLUMN tax_category TEXT NOT NULL DEFAULT ''")
        cap_cols = {r["name"] for r in conn.execute("PRAGMA table_info(cap_allocations)").fetchall()}
        if "tax_category" not in cap_cols:
            conn.execute("ALTER TABLE cap_allocations ADD COLUMN tax_category TEXT NOT NULL DEFAULT ''")
        if seed_default_owners:
            now = _utc_now()
            for owner in DEFAULT_OWNERS:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO accounts (owner, broker, account_name, created_at)
                    VALUES (?, '5paisa', ?, ?)
                    """,
                    (owner, f"{owner} - 5paisa", now),
                )
        conn.commit()
    with _INIT_LOCK:
        try:
            _ino = path.stat().st_ino if path.exists() else None
        except OSError:
            _ino = None
        _INITIALIZED_DB_KEYS.add((str(path.resolve()), bool(seed_default_owners), _ino))
    return path


def _normalize_extra_data(extra_data: dict[str, Any] | str | None) -> str:
    if extra_data is None:
        return "{}"
    if isinstance(extra_data, str):
        raw = extra_data.strip()
        if not raw:
            return "{}"
        try:
            parsed = json.loads(raw)
            return json.dumps(parsed, ensure_ascii=False) if isinstance(parsed, dict) else "{}"
        except json.JSONDecodeError:
            return "{}"
    if not isinstance(extra_data, dict):
        return "{}"
    return json.dumps(extra_data, ensure_ascii=False, default=str)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    if "extra_data" in d and isinstance(d["extra_data"], str):
        try:
            d["extra_data"] = json.loads(d["extra_data"]) if d["extra_data"] else {}
        except json.JSONDecodeError:
            d["extra_data"] = {}
    return d


def get_or_create_account(
    owner: str,
    broker: str = "5paisa",
    account_name: str | None = None,
    account_code: str = "",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Fetch an account for an owner+broker, creating it if missing."""
    clean_owner = owner.strip().title()
    clean_broker = broker.strip() or "5paisa"
    clean_name = (account_name or f"{clean_owner} - {clean_broker}").strip()
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM accounts
            WHERE LOWER(owner) = LOWER(?) AND LOWER(broker) = LOWER(?) AND LOWER(account_name) = LOWER(?)
            """,
            (clean_owner, clean_broker, clean_name),
        ).fetchone()
        if row:
            return _row_to_dict(row)
        now = _utc_now()
        cur = conn.execute(
            """
            INSERT INTO accounts (owner, broker, account_name, account_code, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (clean_owner, clean_broker, clean_name, account_code, now),
        )
        conn.commit()
        created = conn.execute("SELECT * FROM accounts WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row_to_dict(created)


def list_accounts(
    owner: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """List accounts, optionally filtered by owner name (case-insensitive)."""
    with get_connection(db_path) as conn:
        if owner and owner.strip().lower() not in ("all", "combined", "both", "*"):
            rows = conn.execute(
                "SELECT * FROM accounts WHERE LOWER(owner) = LOWER(?) ORDER BY owner, id",
                (owner.strip(),),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM accounts ORDER BY owner, id").fetchall()
        return [_row_to_dict(r) for r in rows]


def _resolve_account_ids(
    conn: sqlite3.Connection,
    owner: str | None = None,
    account_id: int | None = None,
) -> list[int] | None:
    if account_id is not None:
        return [int(account_id)]
    if owner and owner.strip().lower() not in ("all", "combined", "both", "*"):
        rows = conn.execute(
            "SELECT id FROM accounts WHERE LOWER(owner) = LOWER(?)",
            (owner.strip(),),
        ).fetchall()
        return [int(r["id"]) for r in rows]
    return None


def compute_tx_dedup_hash(
    tx: dict[str, Any],
    account_id: int,
    occurrence_idx: int | None = None,
) -> str:
    """Create a deterministic hash so re-importing overlapping CSVs skips duplicates.

    Includes `trade_id` / `order_id` when available, and supports `occurrence_idx`
    so identical anonymous same-day partial fills within a single batch are preserved
    while still deduplicating exact re-imports of that batch.
    """
    extra = tx.get("extra_data") if isinstance(tx.get("extra_data"), dict) else {}
    trade_ref = str(
        tx.get("trade_id")
        or tx.get("order_id")
        or extra.get("trade_id")
        or extra.get("order_id")
        or ""
    ).strip()
    parts = [
        str(account_id),
        str(tx.get("trade_date", "")).strip(),
        str(tx.get("symbol", "")).strip().upper(),
        str(tx.get("side", "")).strip().upper(),
        f"{float(tx.get('quantity', 0.0)):.6f}",
        f"{float(tx.get('price', 0.0)):.4f}",
        str(tx.get("isin", "")).strip().upper(),
    ]
    if trade_ref:
        parts.append(f"ref={trade_ref}")
    elif occurrence_idx is not None and occurrence_idx > 0:
        parts.append(f"occ={occurrence_idx}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def insert_transactions(
    account_id: int,
    transactions: list[dict[str, Any]],
    source: str = "manual",
    filename: str = "",
    db_path: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, int]:
    """Insert transactions with automatic deduplication. Returns inserted/skipped counts.

    Pass an existing `conn` to run inside a caller-managed atomic SQLite transaction.
    """
    inserted = 0
    skipped = 0
    now = _utc_now()
    owns_conn = conn is None
    batch_occ: dict[str, int] = {}

    def _run(c: sqlite3.Connection) -> int | None:
        nonlocal inserted, skipped
        log_cur = c.execute(
            """
            INSERT INTO import_logs (account_id, source_type, filename, rows_inserted, rows_skipped, imported_at)
            VALUES (?, ?, ?, 0, 0, ?)
            """,
            (account_id, f"transactions:{source}", filename, now),
        )
        log_id = int(log_cur.lastrowid) if log_cur.lastrowid is not None else None
        for tx in transactions:
            qty = float(tx.get("quantity", 0.0))
            price = float(tx.get("price", 0.0))
            amount = float(tx.get("amount", round(qty * price, 4)))
            fees = float(tx.get("fees", 0.0))
            if tx.get("dedup_hash"):
                dedup_hash = str(tx["dedup_hash"])
            else:
                base_hash = compute_tx_dedup_hash(tx, account_id)
                occ = batch_occ.get(base_hash, 0)
                batch_occ[base_hash] = occ + 1
                extra = tx.get("extra_data") if isinstance(tx.get("extra_data"), dict) else {}
                has_ref = bool(tx.get("trade_id") or tx.get("order_id") or extra.get("trade_id") or extra.get("order_id"))
                dedup_hash = base_hash if (has_ref or occ == 0) else compute_tx_dedup_hash(tx, account_id, occurrence_idx=occ)
            try:
                cur = c.execute(
                    """
                    INSERT OR IGNORE INTO transactions (
                        account_id, trade_date, symbol, isin, exchange, asset_type,
                        side, quantity, price, amount, fees, source,
                        region, advisory_source, advisory_notes, dedup_hash,
                        extra_data, created_at, import_log_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        str(tx["trade_date"]).strip(),
                        str(tx["symbol"]).strip().upper(),
                        str(tx.get("isin", "")).strip().upper(),
                        str(tx.get("exchange", "NSE")).strip().upper(),
                        str(tx.get("asset_type", "EQUITY")).strip().upper(),
                        str(tx["side"]).strip().upper(),
                        qty,
                        price,
                        amount,
                        fees,
                        tx.get("source", source),
                        str(tx.get("region") or "India").strip(),
                        str(tx.get("advisory_source") or "Self").strip(),
                        str(tx.get("advisory_notes") or "").strip(),
                        dedup_hash,
                        _normalize_extra_data(tx.get("extra_data")),
                        now,
                        log_id,
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
                else:
                    skipped += 1
            except sqlite3.IntegrityError:
                skipped += 1

        if log_id is not None:
            c.execute(
                "UPDATE import_logs SET rows_inserted = ?, rows_skipped = ? WHERE id = ?",
                (inserted, skipped, log_id),
            )
        return log_id

    if owns_conn:
        with get_connection(db_path) as c:
            import_log_id = _run(c)
            c.commit()
    else:
        assert conn is not None
        import_log_id = _run(conn)
    return {"inserted": inserted, "skipped": skipped, "import_log_id": import_log_id}


def preview_transaction_dedup(
    account_id: int,
    transactions: list[dict[str, Any]],
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only diff preview showing which incoming transactions are new vs duplicates."""
    if not transactions:
        return {"total": 0, "new_count": 0, "duplicate_count": 0, "new_rows": [], "duplicate_rows": []}
    with get_connection(db_path) as conn:
        existing_hashes = {
            str(r["dedup_hash"])
            for r in conn.execute(
                "SELECT dedup_hash FROM transactions WHERE dedup_hash IS NOT NULL"
            ).fetchall()
        }
    seen: set[str] = set(existing_hashes)
    batch_occ: dict[str, int] = {}
    new_rows: list[dict[str, Any]] = []
    dup_rows: list[dict[str, Any]] = []
    for tx in transactions:
        if tx.get("dedup_hash"):
            h = str(tx["dedup_hash"])
        else:
            base_hash = compute_tx_dedup_hash(tx, account_id)
            occ = batch_occ.get(base_hash, 0)
            batch_occ[base_hash] = occ + 1
            extra = tx.get("extra_data") if isinstance(tx.get("extra_data"), dict) else {}
            has_ref = bool(tx.get("trade_id") or tx.get("order_id") or extra.get("trade_id") or extra.get("order_id"))
            h = base_hash if (has_ref or occ == 0) else compute_tx_dedup_hash(tx, account_id, occurrence_idx=occ)
        if h in seen:
            dup_rows.append(tx)
        else:
            seen.add(h)
            new_rows.append(tx)
    return {
        "total": len(transactions),
        "new_count": len(new_rows),
        "duplicate_count": len(dup_rows),
        "new_rows": new_rows,
        "duplicate_rows": dup_rows,
    }


def undo_import_log(
    import_log_id: int,
    rebuild_holdings: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Roll back transactions created under `import_log_id` and optionally rebuild holdings."""
    with get_connection(db_path) as conn:
        log_row = conn.execute(
            "SELECT * FROM import_logs WHERE id = ?",
            (int(import_log_id),),
        ).fetchone()
        if log_row is None:
            return {"ok": False, "deleted": 0, "message": f"Import log #{import_log_id} not found."}
        src_type = str(log_row["source_type"] or "")
        account_id = log_row["account_id"]
        notes = str(log_row["notes"] or "")
        if "[UNDONE]" in notes:
            return {"ok": False, "deleted": 0, "message": f"Import log #{import_log_id} was already undone."}
        if not src_type.startswith("transactions:"):
            return {
                "ok": False,
                "deleted": 0,
                "message": "Undo currently supports transaction imports (`transactions:*`) tagged with import_log_id.",
            }
        cur = conn.execute("DELETE FROM transactions WHERE import_log_id = ?", (int(import_log_id),))
        deleted = int(cur.rowcount or 0)
        if deleted == 0:
            return {
                "ok": False,
                "deleted": 0,
                "message": f"No undo-tagged rows found for import log #{import_log_id} (legacy or zero-insert import).",
            }
        new_notes = f"{notes} [UNDONE: deleted {deleted} row(s) at {_utc_now()}]".strip()
        conn.execute("UPDATE import_logs SET notes = ? WHERE id = ?", (new_notes, int(import_log_id)))

        result: dict[str, Any] = {
            "ok": True,
            "deleted": deleted,
            "account_id": account_id,
            "message": f"Undid import #{import_log_id}: deleted {deleted} transaction(s).",
        }
        if rebuild_holdings and account_id is not None:
            rebuilt = rebuild_holdings_from_transactions(
                int(account_id),
                db_path=db_path,
                create_backup=False,
                conn=conn,
            )
            result["rebuilt"] = rebuilt
        conn.commit()
    return result


def _upsert_equity_table(
    table: str,
    account_id: int,
    holdings: list[dict[str, Any]],
    replace_existing: bool,
    source: str,
    db_path: Path | str | None,
    log_import_filename: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, int]:
    """Shared upserter for `holdings` and `holding_baselines` preserving metadata."""
    now = _utc_now()
    upserted = 0

    def _run(c: sqlite3.Connection) -> None:
        nonlocal upserted
        preserved_meta: dict[tuple[str, str], tuple[str, str, str]] = {}
        if replace_existing:
            for prev_r in c.execute(
                f"SELECT symbol, asset_type, region, advisory_source, advisory_notes FROM {table} WHERE account_id = ?",
                (account_id,),
            ).fetchall():
                preserved_meta[(str(prev_r["symbol"]).upper(), str(prev_r["asset_type"]).upper())] = (
                    str(prev_r["region"] or "India"),
                    str(prev_r["advisory_source"] or "Self"),
                    str(prev_r["advisory_notes"] or ""),
                )
            c.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))

        for h in holdings:
            qty = float(h.get("quantity", 0.0))
            avg_price = float(h.get("avg_price", 0.0))
            invested = float(h.get("invested_value", round(qty * avg_price, 2)))
            as_of = str(h.get("as_of_date") or datetime.now().date().isoformat())
            sym_u = str(h["symbol"]).strip().upper()
            atype_u = str(h.get("asset_type", "EQUITY")).strip().upper()
            prev_reg, prev_adv, prev_notes = preserved_meta.get((sym_u, atype_u), ("India", "Self", ""))
            reg_val = str(h.get("region") or prev_reg or "India").strip()
            adv_src = str(h.get("advisory_source") or prev_adv or "Self").strip()
            adv_notes = str(h.get("advisory_notes") if h.get("advisory_notes") is not None else prev_notes).strip()
            c.execute(
                f"""
                INSERT INTO {table} (
                    account_id, symbol, isin, company_name, exchange, asset_type,
                    quantity, avg_price, invested_value, as_of_date, source,
                    region, advisory_source, advisory_notes, extra_data, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, symbol, asset_type) DO UPDATE SET
                    isin = CASE WHEN excluded.isin != '' THEN excluded.isin ELSE {table}.isin END,
                    company_name = CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE {table}.company_name END,
                    exchange = excluded.exchange,
                    quantity = excluded.quantity,
                    avg_price = excluded.avg_price,
                    invested_value = excluded.invested_value,
                    as_of_date = excluded.as_of_date,
                    source = excluded.source,
                    region = CASE WHEN excluded.region != '' THEN excluded.region ELSE {table}.region END,
                    advisory_source = CASE WHEN excluded.advisory_source != '' THEN excluded.advisory_source ELSE {table}.advisory_source END,
                    advisory_notes = CASE WHEN excluded.advisory_notes != '' THEN excluded.advisory_notes ELSE {table}.advisory_notes END,
                    extra_data = CASE WHEN excluded.extra_data != '{{}}' AND excluded.extra_data != '' THEN excluded.extra_data ELSE {table}.extra_data END,
                    updated_at = excluded.updated_at
                """,
                (
                    account_id,
                    sym_u,
                    str(h.get("isin", "")).strip().upper(),
                    str(h.get("company_name", "")).strip(),
                    str(h.get("exchange", "NSE")).strip().upper(),
                    atype_u,
                    qty,
                    avg_price,
                    invested,
                    as_of,
                    h.get("source", source),
                    reg_val,
                    adv_src,
                    adv_notes,
                    _normalize_extra_data(h.get("extra_data")),
                    now,
                ),
            )
            upserted += 1

        if log_import_filename is not None:
            c.execute(
                """
                INSERT INTO import_logs (account_id, source_type, filename, rows_inserted, rows_skipped, imported_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (account_id, f"holdings:{source}", log_import_filename, upserted, now),
            )

    if conn is None:
        with get_connection(db_path) as c:
            _run(c)
            c.commit()
    else:
        _run(conn)
    return {"upserted": upserted}


def upsert_holdings(
    account_id: int,
    holdings: list[dict[str, Any]],
    replace_account_holdings: bool = False,
    source: str = "manual",
    filename: str = "",
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Insert or update stock holdings for an account."""
    return _upsert_equity_table(
        table="holdings",
        account_id=account_id,
        holdings=holdings,
        replace_existing=replace_account_holdings,
        source=source,
        db_path=db_path,
        log_import_filename=filename,
    )


def upsert_mf_holdings(
    account_id: int,
    mf_holdings: list[dict[str, Any]],
    replace_account_mf: bool = False,
    source: str = "cams_cas",
    filename: str = "",
    db_path: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, int]:
    """Insert or update mutual fund holdings for an account (supports caller-managed `conn`)."""
    now = _utc_now()
    upserted = 0

    def _run(c: sqlite3.Connection) -> None:
        nonlocal upserted
        preserved_meta: dict[tuple[str, str], tuple[str, str, str, str]] = {}
        if replace_account_mf:
            for prev_row in c.execute(
                "SELECT folio_number, scheme_name, region, advisory_source, advisory_notes, tax_category FROM mf_holdings WHERE account_id = ?",
                (account_id,),
            ).fetchall():
                preserved_meta[(str(prev_row["folio_number"] or "").strip(), str(prev_row["scheme_name"] or "").strip().lower())] = (
                    str(prev_row["region"] or "India").strip(),
                    str(prev_row["advisory_source"] or "Self").strip(),
                    str(prev_row["advisory_notes"] or "").strip(),
                    str(prev_row["tax_category"] or "equity_oriented").strip(),
                )
            c.execute("DELETE FROM mf_holdings WHERE account_id = ?", (account_id,))
        for mf in mf_holdings:
            units = float(mf.get("units", 0.0))
            avg_nav = float(mf.get("avg_nav", 0.0))
            invested = float(mf.get("invested_value", round(units * avg_nav, 2)))
            as_of = str(mf.get("as_of_date") or datetime.now().date().isoformat())
            prev_m = preserved_meta.get((str(mf.get("folio_number", "")).strip(), str(mf["scheme_name"]).strip().lower()))
            reg_val = str(mf.get("region") or (prev_m[0] if prev_m else "India")).strip()
            adv_src = str(mf.get("advisory_source") or (prev_m[1] if prev_m else "Self")).strip()
            adv_notes = (
                str(mf["advisory_notes"]).strip()
                if mf.get("advisory_notes") is not None
                else (prev_m[2] if prev_m else "")
            )
            tax_cat = str(mf.get("tax_category") or (prev_m[3] if prev_m else "equity_oriented")).strip()
            c.execute(
                """
                INSERT INTO mf_holdings (
                    account_id, folio_number, scheme_name, amfi_code, isin,
                    units, avg_nav, invested_value, as_of_date, source,
                    region, advisory_source, advisory_notes, tax_category, extra_data, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, folio_number, scheme_name) DO UPDATE SET
                    amfi_code = CASE WHEN excluded.amfi_code != '' THEN excluded.amfi_code ELSE mf_holdings.amfi_code END,
                    isin = CASE WHEN excluded.isin != '' THEN excluded.isin ELSE mf_holdings.isin END,
                    units = excluded.units,
                    avg_nav = excluded.avg_nav,
                    invested_value = excluded.invested_value,
                    as_of_date = excluded.as_of_date,
                    source = excluded.source,
                    region = CASE WHEN excluded.region != '' THEN excluded.region ELSE mf_holdings.region END,
                    advisory_source = CASE WHEN excluded.advisory_source != '' THEN excluded.advisory_source ELSE mf_holdings.advisory_source END,
                    advisory_notes = CASE WHEN excluded.advisory_notes != '' THEN excluded.advisory_notes ELSE mf_holdings.advisory_notes END,
                    tax_category = CASE WHEN excluded.tax_category != '' THEN excluded.tax_category ELSE mf_holdings.tax_category END,
                    extra_data = CASE WHEN excluded.extra_data != '{}' THEN excluded.extra_data ELSE mf_holdings.extra_data END,
                    updated_at = excluded.updated_at
                """,
                (
                    account_id,
                    str(mf.get("folio_number", "")).strip(),
                    str(mf["scheme_name"]).strip(),
                    str(mf.get("amfi_code", "")).strip(),
                    str(mf.get("isin", "")).strip().upper(),
                    units,
                    avg_nav,
                    invested,
                    as_of,
                    mf.get("source", source),
                    reg_val,
                    adv_src,
                    adv_notes,
                    tax_cat,
                    _normalize_extra_data(mf.get("extra_data")),
                    now,
                ),
            )
            upserted += 1

        c.execute(
            """
            INSERT INTO import_logs (account_id, source_type, filename, rows_inserted, rows_skipped, imported_at)
            VALUES (?, ?, ?, ?, 0, ?)
            """,
            (account_id, f"mf_holdings:{source}", filename, upserted, now),
        )

    if conn is None:
        with get_connection(db_path) as c:
            _run(c)
            c.commit()
    else:
        _run(conn)
    return {"upserted": upserted}


def query_transactions(
    owner: str | None = None,
    account_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    symbol: str | None = None,
    asset_type: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Fetch transactions joined with account owner/broker metadata."""
    with get_connection(db_path) as conn:
        clauses = ["1=1"]
        params: list[Any] = []
        ids = _resolve_account_ids(conn, owner=owner, account_id=account_id)
        if ids is not None:
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            clauses.append(f"t.account_id IN ({placeholders})")
            params.extend(ids)
        if start_date:
            clauses.append("t.trade_date >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("t.trade_date <= ?")
            params.append(end_date)
        if symbol:
            clauses.append("UPPER(t.symbol) = UPPER(?)")
            params.append(symbol.strip())
        if asset_type:
            clauses.append("UPPER(COALESCE(t.asset_type, 'EQUITY')) = UPPER(?)")
            params.append(asset_type.strip())

        sql = f"""
            SELECT t.*, a.owner, a.broker, a.account_name
            FROM transactions t
            JOIN accounts a ON a.id = t.account_id
            WHERE {' AND '.join(clauses)}
            ORDER BY t.trade_date ASC, t.id ASC
        """
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def query_holdings(
    owner: str | None = None,
    account_id: int | None = None,
    exclude_symbols: list[str] | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Fetch equity holdings joined with account owner/broker metadata."""
    with get_connection(db_path) as conn:
        clauses = ["h.quantity > 0"]
        params: list[Any] = []
        ids = _resolve_account_ids(conn, owner=owner, account_id=account_id)
        if ids is not None:
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            clauses.append(f"h.account_id IN ({placeholders})")
            params.extend(ids)
        if exclude_symbols:
            clean_excl = [s.strip().upper() for s in exclude_symbols if s.strip()]
            if clean_excl:
                placeholders = ",".join("?" for _ in clean_excl)
                clauses.append(f"UPPER(h.symbol) NOT IN ({placeholders})")
                params.extend(clean_excl)

        sql = f"""
            SELECT h.*, a.owner, a.broker, a.account_name
            FROM holdings h
            JOIN accounts a ON a.id = h.account_id
            WHERE {' AND '.join(clauses)}
            ORDER BY a.owner, h.symbol
        """
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def query_mf_holdings(
    owner: str | None = None,
    account_id: int | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Fetch mutual fund holdings joined with account owner/broker metadata."""
    with get_connection(db_path) as conn:
        clauses = ["m.units > 0"]
        params: list[Any] = []
        ids = _resolve_account_ids(conn, owner=owner, account_id=account_id)
        if ids is not None:
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            clauses.append(f"m.account_id IN ({placeholders})")
            params.extend(ids)

        sql = f"""
            SELECT m.*, a.owner, a.broker, a.account_name
            FROM mf_holdings m
            JOIN accounts a ON a.id = m.account_id
            WHERE {' AND '.join(clauses)}
            ORDER BY a.owner, m.scheme_name
        """
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def upsert_holding_baselines(
    account_id: int,
    holdings: list[dict[str, Any]],
    replace_account_baselines: bool = True,
    source: str = "cdsl_dp",
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Persist reconciled depository/opening holding baselines for an account."""
    return _upsert_equity_table(
        table="holding_baselines",
        account_id=account_id,
        holdings=holdings,
        replace_existing=replace_account_baselines,
        source=source,
        db_path=db_path,
        log_import_filename=None,
    )


def query_holding_baselines(
    owner: str | None = None,
    account_id: int | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Fetch reconciled holding baselines joined with account metadata."""
    with get_connection(db_path) as conn:
        clauses = ["1=1"]
        params: list[Any] = []
        ids = _resolve_account_ids(conn, owner=owner, account_id=account_id)
        if ids is not None:
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            clauses.append(f"b.account_id IN ({placeholders})")
            params.extend(ids)
        sql = f"""
            SELECT b.*, a.owner, a.broker, a.account_name
            FROM holding_baselines b
            JOIN accounts a ON a.id = b.account_id
            WHERE {' AND '.join(clauses)}
            ORDER BY a.owner, b.symbol
        """
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def _update_holding_metadata(
    account_id: int,
    symbol_or_scheme: str,
    updates: dict[str, Any],
    asset_class: str = "EQUITY",
    include_transactions: bool = False,
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Shared updater for `region`, `advisory_source`, and `advisory_notes`."""
    target = symbol_or_scheme.strip()
    now = _utc_now()
    set_cols = ", ".join(f"{col} = ?" for col in updates)
    vals = list(updates.values())
    updated = 0
    with get_connection(db_path) as conn:
        if asset_class.upper() == "MF":
            cur = conn.execute(
                f"""
                UPDATE mf_holdings SET {set_cols}, updated_at = ?
                WHERE account_id = ? AND (UPPER(scheme_name) = UPPER(?) OR UPPER(isin) = UPPER(?) OR amfi_code = ?)
                """,
                (*vals, now, account_id, target, target, target),
            )
            updated += cur.rowcount
        else:
            for tbl in ("holdings", "holding_baselines"):
                cur = conn.execute(
                    f"""
                    UPDATE {tbl} SET {set_cols}, updated_at = ?
                    WHERE account_id = ? AND (UPPER(symbol) = UPPER(?) OR UPPER(isin) = UPPER(?))
                    """,
                    (*vals, now, account_id, target, target),
                )
                updated += cur.rowcount
            if include_transactions:
                cur_tx = conn.execute(
                    f"""
                    UPDATE transactions SET {set_cols}
                    WHERE account_id = ? AND (UPPER(symbol) = UPPER(?) OR UPPER(isin) = UPPER(?))
                    """,
                    (*vals, account_id, target, target),
                )
                updated += cur_tx.rowcount
        conn.commit()
    return {"updated": updated}


def update_asset_region(
    account_id: int,
    symbol_or_scheme: str,
    region: str = "Foreign",
    asset_class: str = "EQUITY",
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Update region ('India' or 'Foreign') across holdings, baselines, MFs, and transactions."""
    return _update_holding_metadata(
        account_id=account_id,
        symbol_or_scheme=symbol_or_scheme,
        updates={"region": region.strip().title() or "India"},
        asset_class=asset_class,
        include_transactions=True,
        db_path=db_path,
    )


def update_advisory_source(
    account_id: int,
    symbol_or_scheme: str,
    advisory_source: str,
    advisory_notes: str = "",
    asset_class: str = "EQUITY",
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Update advisory_source/advisory_notes across holdings, baselines, or MFs for a symbol."""
    return _update_holding_metadata(
        account_id=account_id,
        symbol_or_scheme=symbol_or_scheme,
        updates={
            "advisory_source": advisory_source.strip() or "Self",
            "advisory_notes": advisory_notes.strip(),
        },
        asset_class=asset_class,
        include_transactions=False,
        db_path=db_path,
    )


def rebuild_holdings_from_transactions(
    account_id: int,
    db_path: Path | str | None = None,
    conn: sqlite3.Connection | None = None,
    create_backup: bool = True,
) -> dict[str, int]:
    """Recompute net equity holdings (weighted avg) from per-symbol baselines + subsequent transactions.

    - Applies each symbol's own `holding_baselines.as_of_date` cutoff so updating one symbol's
      baseline never skips trades for other symbols.
    - Supports `side='SPLIT'` with `extra_data.split_ratio` multiplier (e.g., `5.0` for 1:5 split),
      preserving additive-share compatibility when `split_ratio` is absent.
    - Pass `conn` to run inside a caller-managed atomic SQLite transaction.
    """
    if conn is not None:
        baseline_rows = [
            _row_to_dict(r)
            for r in conn.execute(
                "SELECT * FROM holding_baselines WHERE account_id = ?",
                (account_id,),
            ).fetchall()
        ]
        txs = [
            _row_to_dict(r)
            for r in conn.execute(
                """
                SELECT t.*, a.owner, a.broker, a.account_name
                FROM transactions t
                JOIN accounts a ON t.account_id = a.id
                WHERE t.account_id = ?
                ORDER BY t.trade_date ASC, t.id ASC
                """,
                (account_id,),
            ).fetchall()
        ]
    else:
        with get_connection(db_path) as c:
            baseline_rows = [
                _row_to_dict(r)
                for r in c.execute(
                    "SELECT * FROM holding_baselines WHERE account_id = ?",
                    (account_id,),
                ).fetchall()
            ]
        txs = query_transactions(account_id=account_id, db_path=db_path)

    positions: dict[str, dict[str, Any]] = {}
    symbol_baseline_dates: dict[str, str] = {}
    for b in baseline_rows:
        sym = str(b["symbol"]).strip().upper()
        qty = float(b.get("quantity", 0.0))
        avg_price = float(b.get("avg_price", 0.0))
        invested = float(b.get("invested_value") or round(qty * avg_price, 2))
        as_of = str(b["as_of_date"])
        if sym not in symbol_baseline_dates or as_of > symbol_baseline_dates[sym]:
            symbol_baseline_dates[sym] = as_of
        positions[sym] = {
            "symbol": sym,
            "isin": b.get("isin", ""),
            "company_name": b.get("company_name", ""),
            "exchange": b.get("exchange", "NSE"),
            "asset_type": b.get("asset_type", "EQUITY"),
            "quantity": qty,
            "cost_basis": invested,
            "last_date": as_of,
            "source": b.get("source", "cdsl_dp"),
            "region": b.get("region") or "India",
            "advisory_source": b.get("advisory_source") or "Self",
            "advisory_notes": b.get("advisory_notes") or "",
            "extra_data": b.get("extra_data") or {},
        }

    for tx in txs:
        if str(tx.get("asset_type") or "EQUITY").strip().upper() == "MF":
            continue
        sym = str(tx["symbol"]).strip().upper()
        sym_bdate = symbol_baseline_dates.get(sym)
        if sym_bdate and str(tx["trade_date"]) <= sym_bdate:
            continue
        side = tx["side"]
        qty = float(tx["quantity"])
        price = float(tx["price"])
        tx_extra = tx.get("extra_data") if isinstance(tx.get("extra_data"), dict) else {}
        pos = positions.setdefault(
            sym,
            {
                "symbol": sym,
                "isin": tx.get("isin", ""),
                "company_name": "",
                "exchange": tx.get("exchange", "NSE"),
                "asset_type": tx.get("asset_type", "EQUITY"),
                "quantity": 0.0,
                "cost_basis": 0.0,
                "last_date": tx["trade_date"],
                "source": "rebuilt_from_transactions",
                "region": tx.get("region") or "India",
                "advisory_source": tx.get("advisory_source") or "Self",
                "advisory_notes": tx.get("advisory_notes") or "",
                "extra_data": {},
            },
        )
        pos["last_date"] = max(pos["last_date"], tx["trade_date"])
        if tx.get("isin"):
            pos["isin"] = tx["isin"]
        if tx.get("region") and str(tx["region"]).strip() not in ("", "India"):
            pos["region"] = str(tx["region"]).strip()
        if tx.get("advisory_source") and str(tx["advisory_source"]).strip() not in ("", "Self"):
            pos["advisory_source"] = str(tx["advisory_source"]).strip()
        if tx.get("advisory_notes"):
            pos["advisory_notes"] = str(tx["advisory_notes"]).strip()

        if side == "BUY":
            pos["quantity"] += qty
            pos["cost_basis"] += qty * price + float(tx.get("fees") or 0.0)
        elif side == "BONUS":
            # Bonus adds free shares, lowering average cost per share
            pos["quantity"] += qty
        elif side == "SPLIT":
            # Prefer explicit multiplier ratio in extra_data.split_ratio; fall back to additive delta shares
            raw_ratio = tx_extra.get("split_ratio")
            if raw_ratio is not None:
                try:
                    ratio = float(raw_ratio)
                except (TypeError, ValueError):
                    ratio = 0.0
                if ratio > 0:
                    pos["quantity"] *= ratio
                elif qty > 0:
                    pos["quantity"] += qty
            elif qty > 0:
                pos["quantity"] += qty
        elif side == "SELL":
            if pos["quantity"] > 0:
                avg = pos["cost_basis"] / pos["quantity"]
                sell_qty = min(qty, pos["quantity"])
                pos["quantity"] -= sell_qty
                pos["cost_basis"] -= sell_qty * avg

    computed = []
    for pos in positions.values():
        if pos["quantity"] > 1e-6:
            avg_price = pos["cost_basis"] / pos["quantity"]
            computed.append(
                {
                    "symbol": pos["symbol"],
                    "isin": pos["isin"],
                    "company_name": pos.get("company_name", ""),
                    "exchange": pos["exchange"],
                    "asset_type": pos["asset_type"],
                    "quantity": round(pos["quantity"], 6),
                    "avg_price": round(avg_price, 4),
                    "invested_value": round(pos["cost_basis"], 2),
                    "as_of_date": pos["last_date"],
                    "source": pos.get("source", "rebuilt_from_transactions"),
                    "region": pos.get("region", "India"),
                    "advisory_source": pos.get("advisory_source", "Self"),
                    "advisory_notes": pos.get("advisory_notes", ""),
                    "extra_data": pos.get("extra_data", {}),
                }
            )
    target_path = Path(db_path) if db_path else DB_PATH
    if create_backup and conn is None and target_path.exists() and target_path.resolve() == DB_PATH.resolve():
        import os as _os
        import tempfile as _tempfile

        bak3 = DATA_DIR / "portfolio.pre_rebuild.3.bak"
        bak2 = DATA_DIR / "portfolio.pre_rebuild.2.bak"
        bak1 = DATA_DIR / "portfolio.pre_rebuild.1.bak"
        fd, tmp_bak_name = _tempfile.mkstemp(dir=str(DATA_DIR), prefix="portfolio.pre_rebuild.", suffix=".tmp")
        _os.close(fd)
        bak_tmp = Path(tmp_bak_name)
        try:
            _os.chmod(bak_tmp, 0o600)
            src_conn = sqlite3.connect(str(target_path), timeout=15.0)
            dst_conn = sqlite3.connect(str(bak_tmp), timeout=15.0)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()
            if bak2.exists():
                bak2.replace(bak3)
            if bak1.exists():
                bak1.replace(bak2)
            bak_tmp.replace(bak1)
            _os.chmod(bak1, 0o600)
        except Exception:
            bak_tmp.unlink(missing_ok=True)
            raise
    return _upsert_equity_table(
        table="holdings",
        account_id=account_id,
        holdings=computed,
        replace_existing=True,
        source="rebuilt_from_transactions",
        db_path=db_path,
        conn=conn,
    )


def save_symbol_alias(
    raw_symbol: str,
    yahoo_symbol: str,
    isin: str = "",
    company_name: str = "",
    sector: str = "",
    db_path: Path | str | None = None,
) -> None:
    """Persist a symbol mapping so Yahoo/NSE lookups only need resolution once."""
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO symbol_aliases (raw_symbol, yahoo_symbol, isin, company_name, sector, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(raw_symbol) DO UPDATE SET
                yahoo_symbol = excluded.yahoo_symbol,
                isin = CASE WHEN excluded.isin != '' THEN excluded.isin ELSE symbol_aliases.isin END,
                company_name = CASE WHEN excluded.company_name != '' THEN excluded.company_name ELSE symbol_aliases.company_name END,
                sector = CASE WHEN excluded.sector != '' THEN excluded.sector ELSE symbol_aliases.sector END,
                updated_at = excluded.updated_at
            """,
            (raw_symbol.strip().upper(), yahoo_symbol.strip(), isin.strip().upper(), company_name, sector, _utc_now()),
        )
        conn.commit()


def get_symbol_aliases(db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Return all saved symbol aliases keyed by raw_symbol."""
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM symbol_aliases").fetchall()
        return {r["raw_symbol"]: dict(r) for r in rows}


def get_import_logs(limit: int = 20, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Fetch recent import logs."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT l.*, a.owner, a.account_name
            FROM import_logs l
            LEFT JOIN accounts a ON a.id = l.account_id
            ORDER BY l.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def query_other_assets(
    owner: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Fetch static/alternative assets (NPS, EPFO, PPF, Real Estate), optionally filtered by owner."""
    with get_connection(db_path) as conn:
        if owner and owner.strip().lower() not in ("all", "combined", "both", "*"):
            rows = conn.execute(
                "SELECT * FROM other_assets WHERE LOWER(owner) = LOWER(?) ORDER BY category, name",
                (owner.strip(),),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM other_assets ORDER BY owner, category, name").fetchall()
        return [_row_to_dict(r) for r in rows]


def save_other_assets(
    assets: list[dict[str, Any]],
    owner: str | None = None,
    replace_scope: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Save static/alternative assets for an owner (or combined), replacing scoped rows when requested."""
    now = _utc_now()
    today_iso = datetime.now().date().isoformat()
    clean_owner = (
        owner.strip().title()
        if owner and owner.strip().lower() not in ("all", "combined", "both", "*")
        else None
    )
    saved = 0
    with get_connection(db_path) as conn:
        if replace_scope:
            if clean_owner:
                conn.execute("DELETE FROM other_assets WHERE LOWER(owner) = LOWER(?)", (clean_owner,))
            else:
                conn.execute("DELETE FROM other_assets")

        for item in assets:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            row_owner = str(item.get("owner") or clean_owner or "Abhishek").strip().title()
            category = str(item.get("category") or "Other").strip() or "Other"
            inv = float(item.get("invested_value") or 0.0)
            curr = float(item.get("current_value") or 0.0)
            as_of = str(item.get("as_of_date") or today_iso).strip()
            notes = str(item.get("notes") or "").strip()
            conn.execute(
                """
                INSERT INTO other_assets (
                    owner, name, category, invested_value, current_value,
                    as_of_date, notes, extra_data, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner, name) DO UPDATE SET
                    category = excluded.category,
                    invested_value = excluded.invested_value,
                    current_value = excluded.current_value,
                    as_of_date = excluded.as_of_date,
                    notes = excluded.notes,
                    extra_data = excluded.extra_data,
                    updated_at = excluded.updated_at
                """,
                (
                    row_owner,
                    name,
                    category,
                    round(inv, 2),
                    round(curr, 2),
                    as_of,
                    notes,
                    _normalize_extra_data(item.get("extra_data")),
                    now,
                ),
            )
            saved += 1
        conn.commit()
    return {"saved": saved}


def query_cap_allocations(db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Return cached Large/Mid/Small/Other % allocations keyed by uppercase asset_key."""
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM cap_allocations").fetchall()
        return {str(r["asset_key"]).strip().upper(): dict(r) for r in rows}


def upsert_cap_allocations(rows: list[dict[str, Any]], db_path: Path | str | None = None) -> int:
    """Persist point-in-time market-cap percentage allocations into SQLite."""
    now = _utc_now()
    saved = 0
    with get_connection(db_path) as conn:
        for r in rows:
            key = str(r.get("asset_key") or "").strip().upper()
            if not key:
                continue
            tax_cat = str(r.get("tax_category") or "").strip()
            conn.execute(
                """
                INSERT INTO cap_allocations (
                    asset_key, asset_class, tax_category, large_pct, mid_pct, small_pct, other_pct, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(asset_key) DO UPDATE SET
                    asset_class = excluded.asset_class,
                    tax_category = CASE WHEN excluded.tax_category != '' THEN excluded.tax_category ELSE cap_allocations.tax_category END,
                    large_pct = excluded.large_pct,
                    mid_pct = excluded.mid_pct,
                    small_pct = excluded.small_pct,
                    other_pct = excluded.other_pct,
                    updated_at = excluded.updated_at
                """,
                (
                    key,
                    str(r.get("asset_class") or "EQUITY").strip().upper(),
                    tax_cat,
                    round(float(r.get("large_pct") or 0.0), 2),
                    round(float(r.get("mid_pct") or 0.0), 2),
                    round(float(r.get("small_pct") or 0.0), 2),
                    round(float(r.get("other_pct") or 0.0), 2),
                    now,
                ),
            )
            if tax_cat and str(r.get("asset_class") or "").strip().upper() == "MF":
                conn.execute(
                    "UPDATE mf_holdings SET tax_category = ? WHERE UPPER(scheme_name) = ?",
                    (tax_cat, key),
                )
            saved += 1
        conn.commit()
    return saved


def _readonly_sqlite_authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    db_name: str | None,
    trigger: str | None,
) -> int:
    _ = (db_name, trigger)
    if action in (
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        getattr(sqlite3, "SQLITE_RECURSIVE", 33),
    ):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        pname = (arg1 or "").strip().lower()
        if pname in {"table_info", "table_list", "index_list", "foreign_key_list"}:
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def run_readonly_query(
    sql: str,
    db_path: Path | str | None = None,
    max_rows: int = 500,
    timeout_seconds: float = 4.5,
) -> list[dict[str, Any]]:
    """Execute a read-only query enforced by URI mode=ro, authorizer, and VM progress timeout."""
    import time

    stripped = sql.strip().lstrip("(")
    upper = stripped.upper()
    if not (upper.startswith("SELECT") or upper.startswith("WITH") or upper.startswith("PRAGMA")):
        raise ValueError("Only read-only SELECT, WITH, or PRAGMA schema queries are allowed.")

    path = (Path(db_path) if db_path else DB_PATH).resolve()
    if not path.exists():
        return []

    deadline = time.monotonic() + max(0.2, float(timeout_seconds))
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.set_authorizer(_readonly_sqlite_authorizer)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
        cur = conn.execute(sql)
        rows = cur.fetchmany(max_rows)
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def get_tax_profile(
    owner: str,
    fy: str = "2026-27",
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Fetch stored tax profile JSON dict for an owner and financial year."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT data_json, updated_at FROM tax_profiles WHERE owner = ? AND fy = ?",
            (owner.strip().title(), fy.strip()),
        ).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row["data_json"] or "{}")
    except Exception:
        data = {}
    data["_updated_at"] = row["updated_at"]
    return data


def upsert_tax_profile(
    owner: str,
    fy: str,
    data: dict[str, Any],
    db_path: Path | str | None = None,
) -> str:
    """Persist tax profile JSON for an owner and financial year."""
    now = _utc_now()
    clean = {k: v for k, v in data.items() if not str(k).startswith("_")}
    payload = json.dumps(clean)
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO tax_profiles (owner, fy, data_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(owner, fy) DO UPDATE SET
                data_json = excluded.data_json,
                updated_at = excluded.updated_at
            """,
            (owner.strip().title(), fy.strip(), payload, now),
        )
    return now


def save_mf_stewardship_run(
    owner_scope: str,
    model_used: str,
    headline: str,
    snapshot_data: dict[str, Any],
    brief_data: dict[str, Any],
    db_path: Path | str | None = None,
) -> int:
    """Replace the latest MF stewardship brief for this owner scope (keeps only the latest brief)."""
    now = _utc_now()
    scope_clean = owner_scope.strip()
    snap_json = json.dumps(snapshot_data, ensure_ascii=False)
    brief_json = json.dumps(brief_data, ensure_ascii=False)
    with get_connection(db_path) as conn:
        conn.execute(
            "DELETE FROM mf_stewardship_runs WHERE LOWER(owner_scope) = LOWER(?)",
            (scope_clean,),
        )
        cur = conn.execute(
            """
            INSERT INTO mf_stewardship_runs (
                owner_scope, model_used, headline, snapshot_json, brief_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (scope_clean, model_used.strip(), headline.strip(), snap_json, brief_json, now),
        )
        return int(cur.lastrowid or 0)


def list_mf_stewardship_runs(
    owner_scope: str | None = None,
    limit: int = 12,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return saved MF stewardship runs ordered newest-first."""
    with get_connection(db_path) as conn:
        if owner_scope:
            rows = conn.execute(
                """
                SELECT * FROM mf_stewardship_runs
                WHERE LOWER(owner_scope) = LOWER(?)
                ORDER BY id DESC LIMIT ?
                """,
                (owner_scope.strip(), int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM mf_stewardship_runs ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        for key in ("snapshot_json", "brief_json"):
            try:
                d[key[:-5]] = json.loads(d.pop(key) or "{}")
            except Exception:
                d[key[:-5]] = {}
        out.append(d)
    return out


def get_latest_mf_stewardship_run(
    owner_scope: str,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return the most recent MF stewardship run for an owner scope, if any."""
    runs = list_mf_stewardship_runs(owner_scope=owner_scope, limit=1, db_path=db_path)
    return runs[0] if runs else None


def get_mf_theses(db_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Return all stored MF thesis baselines keyed by uppercase scheme_key."""
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM mf_theses ORDER BY scheme_name ASC").fetchall()
    return {str(r["scheme_key"]).upper(): dict(r) for r in rows}


def upsert_mf_thesis(
    scheme_name: str,
    role: str = "",
    expected_alpha: str = "",
    accepted_risks: str = "",
    invalidation_triggers: str = "",
    status: str = "proposed",
    only_if_unapproved: bool = False,
    db_path: Path | str | None = None,
) -> str:
    """Create or update an MF thesis baseline without overwriting approved theses unless forced."""
    skey = scheme_name.strip().upper()
    if not skey:
        raise ValueError("scheme_name is required")
    now = _utc_now()
    clean_status = "approved" if str(status).strip().lower() == "approved" else "proposed"
    with get_connection(db_path) as conn:
        existing = conn.execute(
            "SELECT status FROM mf_theses WHERE scheme_key = ?", (skey,)
        ).fetchone()
        if existing and only_if_unapproved and str(existing["status"]).lower() == "approved":
            return str(existing["status"])
        conn.execute(
            """
            INSERT INTO mf_theses (
                scheme_key, scheme_name, role, expected_alpha, accepted_risks,
                invalidation_triggers, status, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scheme_key) DO UPDATE SET
                scheme_name = excluded.scheme_name,
                role = excluded.role,
                expected_alpha = excluded.expected_alpha,
                accepted_risks = excluded.accepted_risks,
                invalidation_triggers = excluded.invalidation_triggers,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (
                skey,
                scheme_name.strip(),
                role.strip(),
                expected_alpha.strip(),
                accepted_risks.strip(),
                invalidation_triggers.strip(),
                clean_status,
                now,
            ),
        )
    return clean_status


def save_mf_source_snapshot(
    scheme_name: str,
    source_url: str,
    doc_date: str,
    portfolio_as_of_date: str,
    content_hash: str,
    metrics: dict[str, Any],
    db_path: Path | str | None = None,
) -> tuple[int, bool]:
    """Store a versioned source snapshot per scheme when content_hash is new; returns (id, is_new)."""
    skey = scheme_name.strip().upper()
    now = _utc_now()
    with get_connection(db_path) as conn:
        latest = conn.execute(
            """
            SELECT id, content_hash FROM mf_source_snapshots
            WHERE scheme_key = ? ORDER BY id DESC LIMIT 1
            """,
            (skey,),
        ).fetchone()
        if latest and str(latest["content_hash"]) == content_hash:
            return int(latest["id"]), False
        cur = conn.execute(
            """
            INSERT INTO mf_source_snapshots (
                scheme_key, scheme_name, source_url, doc_date,
                portfolio_as_of_date, content_hash, retrieved_at, metrics_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                skey,
                scheme_name.strip(),
                source_url.strip(),
                doc_date.strip(),
                portfolio_as_of_date.strip(),
                content_hash.strip(),
                now,
                json.dumps(metrics, ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid or 0), True


def save_mf_source_snapshots_batch(
    items: list[dict[str, Any]],
    db_path: Path | str | None = None,
) -> int:
    """Persist multiple MF source snapshots in a single SQLite transaction; returns count inserted."""
    if not items:
        return 0
    now = _utc_now()
    inserted = 0
    with get_connection(db_path) as conn:
        latest_rows = conn.execute(
            """
            SELECT s.scheme_key, s.content_hash FROM mf_source_snapshots s
            INNER JOIN (
                SELECT scheme_key, MAX(id) AS max_id FROM mf_source_snapshots GROUP BY scheme_key
            ) m ON s.id = m.max_id
            """
        ).fetchall()
        latest_hashes = {str(r["scheme_key"]).upper(): str(r["content_hash"]) for r in latest_rows}
        for item in items:
            sname = str(item.get("scheme_name") or "").strip()
            skey = sname.upper()
            chash = str(item.get("content_hash") or "").strip()
            if not skey or latest_hashes.get(skey) == chash:
                continue
            conn.execute(
                """
                INSERT INTO mf_source_snapshots (
                    scheme_key, scheme_name, source_url, doc_date,
                    portfolio_as_of_date, content_hash, retrieved_at, metrics_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    skey,
                    sname,
                    str(item.get("source_url") or "").strip(),
                    str(item.get("doc_date") or "").strip(),
                    str(item.get("portfolio_as_of_date") or "").strip(),
                    chash,
                    now,
                    json.dumps(item.get("metrics") or {}, ensure_ascii=False),
                ),
            )
            latest_hashes[skey] = chash
            inserted += 1
        conn.commit()
    return inserted


def get_latest_mf_source_snapshots(
    db_path: Path | str | None = None,
) -> dict[str, dict[str, Any]]:
    """Return latest stored source snapshot per scheme_key."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT s.* FROM mf_source_snapshots s
            INNER JOIN (
                SELECT scheme_key, MAX(id) AS max_id
                FROM mf_source_snapshots
                GROUP BY scheme_key
            ) m ON s.id = m.max_id
            """
        ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        d = dict(r)
        try:
            d["metrics"] = json.loads(d.pop("metrics_json") or "{}")
        except Exception:
            d["metrics"] = {}
        out[str(d["scheme_key"]).upper()] = d
    return out
