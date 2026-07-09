#!/bin/bash
# log-rotate.sh — Rotate and clean up pipeline logs
# 
# Runs daily (cron or manual) to:
#   1. Delete logs older than retention_days (default 30)
#   2. Compress logs older than 7 days
#   3. Rotate any single file > max_size_mb
#
# Usage: bash scripts/log-rotate.sh [--dry-run]

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOOM_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Read config
LOG_DIR=$(python3 -c "
import yaml
from pathlib import Path
p = Path('$LOOM_ROOT/config/loom.yml')
d = yaml.safe_load(open(p)) if p.exists() else {}
print(d.get('log_dir', '/Users/th/GitHub/TechLoom/logs'))
" 2>/dev/null || echo "/Users/th/GitHub/TechLoom/logs")

RETENTION_DAYS=$(python3 -c "
import yaml
from pathlib import Path
p = Path('$LOOM_ROOT/config/loom.yml')
d = yaml.safe_load(open(p)) if p.exists() else {}
print(d.get('logging', {}).get('retention_days', 30))
" 2>/dev/null || echo "30")

MAX_SIZE_MB=$(python3 -c "
import yaml
from pathlib import Path
p = Path('$LOOM_ROOT/config/loom.yml')
d = yaml.safe_load(open(p)) if p.exists() else {}
print(d.get('logging', {}).get('max_file_size_mb', 50))
" 2>/dev/null || echo "50")

DRY_RUN=false
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=true

echo "📁 Log dir: $LOG_DIR"
echo "⚙️  Retention: ${RETENTION_DAYS}d | Max size: ${MAX_SIZE_MB}MB"
echo ""

# 1. Delete old logs (> retention_days)
DELETED=0
while IFS= read -r f; do
    if [ "$DRY_RUN" = false ]; then
        rm -f "$f"
    fi
    DELETED=$((DELETED + 1))
    echo "  🗑️  Delete (> ${RETENTION_DAYS}d): $(basename "$f")"
done < <(find "$LOG_DIR" -maxdepth 1 -name '*.log' -mtime +${RETENTION_DAYS} 2>/dev/null)

# 2. Compress logs older than 7 days
COMPRESSED=0
while IFS= read -r f; do
    if [ "$DRY_RUN" = false ]; then
        gzip -f "$f"
    fi
    COMPRESSED=$((COMPRESSED + 1))
    echo "  📦 Compress (> 7d): $(basename "$f")"
done < <(find "$LOG_DIR" -maxdepth 1 -name '*.log' -mtime +7 ! -name '*.gz' 2>/dev/null)

# 3. Count total files and total size
TOTAL_FILES=$(find "$LOG_DIR" -maxdepth 1 -type f | wc -l | tr -d ' ')
TOTAL_SIZE=$(du -sh "$LOG_DIR" 2>/dev/null | cut -f1)

echo ""
echo "📊 Summary: $DELETED deleted, $COMPRESSED compressed"
echo "   Total: $TOTAL_FILES files, ${TOTAL_SIZE}"
