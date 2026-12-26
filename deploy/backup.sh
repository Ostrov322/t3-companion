#!/usr/bin/env bash
set -euo pipefail

CONFIG_PATH="${1:-/etc/t3-companion/config.toml}"
BACKUP_DIR="${2:-/var/backups/t3-companion}"
REPO_SRC="${T3_COMPANION_SRC:-$(cd "$(dirname "$0")/.." && pwd)/src}"

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_DB="$BACKUP_DIR/t3_companion_${STAMP}.db"

PYTHONPATH="$REPO_SRC" python3 -m t3_companion backup --config "$CONFIG_PATH" --output "$OUT_DB"
chmod 600 "$OUT_DB"

# Retain the latest 14 backups
ls -1t "$BACKUP_DIR"/t3_companion_*.db 2>/dev/null | tail -n +15 | xargs -r rm -f

echo "Backup complete: $OUT_DB"
