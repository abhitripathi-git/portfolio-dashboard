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
    --exclude '.env.*' \
    --exclude '.agents/' \
    --exclude '__pycache__/' \
    --exclude '.pytest_cache/' \
    --exclude '*.pyc' \
    --exclude 'data/streamlit.log' \
    --exclude 'data/demo_portfolio.db*' \
    --exclude 'data/*.bak' \
    --exclude '.DS_Store' \
    "$PROJECT_ROOT/" "$OUT_DIR/"

chmod +x "$OUT_DIR/start_dashboard.command" "$OUT_DIR/scripts/package_backup.sh"

(
    cd "$(dirname "$OUT_DIR")"
    zip -rq "$(basename "$ZIP_PATH")" "$(basename "$OUT_DIR")"
)

if [ "${ENCRYPT:-0}" = "1" ] || [ -n "${BACKUP_PASSPHRASE:-}" ]; then
    PY_BIN="$PROJECT_ROOT/.venv/bin/python"
    [ -x "$PY_BIN" ] || PY_BIN="python3"
    ENC_PATH="${ZIP_PATH}.enc"
    if [ -n "${BACKUP_PASSPHRASE:-}" ]; then
        "$PY_BIN" -c "import sys; from pathlib import Path; sys.path.insert(0, '$PROJECT_ROOT'); from core.backup_crypto import encrypt_file, get_backup_passphrase; encrypt_file(Path('$ZIP_PATH'), Path('$ENC_PATH'), get_backup_passphrase())"
        rm -f "$ZIP_PATH"
        echo "Created portable folder: $OUT_DIR"
        echo "Created encrypted zip:   $ENC_PATH"
        du -sh "$OUT_DIR" "$ENC_PATH"
        exit 0
    else
        echo "Warning: ENCRYPT=1 requested but BACKUP_PASSPHRASE is empty — leaving unencrypted zip."
    fi
fi

echo "Created portable folder: $OUT_DIR"
echo "Created portable zip:    $ZIP_PATH"
du -sh "$OUT_DIR" "$ZIP_PATH"
