#!/usr/bin/env bash
set -euo pipefail

# Packages a clean, rebuildable, Google-Drive-ready backup of portfolio-dashboard
# (excludes .venv, caches, and logs; includes source code, docs, lockfile, and data/portfolio.db).

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
STAMP="$(date +%Y-%m-%d_%H%M)"
OUT_DIR="${1:-$(dirname "$PROJECT_ROOT")/portfolio-dashboard-backup-$STAMP}"
ZIP_PATH="${OUT_DIR}.zip"

rm -rf "$OUT_DIR" "$ZIP_PATH"
mkdir -p "$OUT_DIR"

rsync -a \
    --exclude '.venv/' \
    --exclude '.git/' \
    --exclude '.env' \
    --exclude '.env.local' \
    --exclude '.env.production' \
    --exclude '.agents/' \
    --exclude '__pycache__/' \
    --exclude '.pytest_cache/' \
    --exclude '*.pyc' \
    --exclude 'data/streamlit.log' \
    --exclude 'data/portfolio.db*' \
    --exclude 'data/.data_repo_sync/' \
    --exclude 'data/.sync.lock' \
    --exclude 'data/demo_portfolio.db*' \
    --exclude 'data/*.bak' \
    --exclude '.DS_Store' \
    "$PROJECT_ROOT/" "$OUT_DIR/"

PY_BIN="$PROJECT_ROOT/.venv/bin/python"
[ -x "$PY_BIN" ] || PY_BIN="python3"

# Snapshot SQLite cleanly via online backup API (never copy raw WAL/SHM files)
if [ -f "$PROJECT_ROOT/data/portfolio.db" ]; then
    mkdir -p "$OUT_DIR/data"
    "$PY_BIN" - "$PROJECT_ROOT/data/portfolio.db" "$OUT_DIR/data/portfolio.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=15.0)
dst = sqlite3.connect(sys.argv[2], timeout=15.0)
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY
fi

chmod +x "$OUT_DIR/start_dashboard.command" "$OUT_DIR/scripts/package_backup.sh"

(
    cd "$(dirname "$OUT_DIR")"
    zip -rq "$(basename "$ZIP_PATH")" "$(basename "$OUT_DIR")"
)

if [ "${KEEP_DIR:-0}" != "1" ]; then
    rm -rf "$OUT_DIR"
fi

if [ "${ENCRYPT:-0}" = "1" ] || [ -n "${BACKUP_PASSPHRASE:-}" ]; then
    ENC_PATH="${ZIP_PATH}.enc"
    if [ -n "${BACKUP_PASSPHRASE:-}" ]; then
        "$PY_BIN" - "$PROJECT_ROOT" "$ZIP_PATH" "$ENC_PATH" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from core.backup_crypto import encrypt_file, get_backup_passphrase
encrypt_file(Path(sys.argv[2]), Path(sys.argv[3]), get_backup_passphrase())
PY
        rm -f "$ZIP_PATH"
        echo "Created encrypted zip:   $ENC_PATH"
        du -sh "$ENC_PATH"
        exit 0
    else
        echo "Warning: ENCRYPT=1 requested but BACKUP_PASSPHRASE is empty — leaving unencrypted zip."
    fi
fi

echo "Created portable zip:    $ZIP_PATH"
du -sh "$ZIP_PATH"
