#!/bin/bash
# watchdog-ingest.sh — Monitor and auto-restart ingest if it dies
# Usage: Run via cron every 5 minutes
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG_DIR="/Users/th/GitHub/TechLoom/logs"
DB="/Users/th/GitHub/TechLoom/data/task-queue.db"
PROXY="http://127.0.0.1:7897"
PID_FILE="$LOG_DIR/ingest.pid"

# ── Recover stuck running tasks (older than 10 min) ──
python3 -c "
import sqlite3, time
conn = sqlite3.connect('$DB')
cur = conn.cursor()
# Reset any running tasks to pending (they're orphaned if process died)
cur.execute('UPDATE ingest_tasks SET status=\"pending\" WHERE status=\"running\"')
if cur.rowcount > 0:
    print(f'RESET: {cur.rowcount} orphaned running tasks → pending')
conn.commit()
conn.close()
"

# ── Check if ingest process is alive ──
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE")
    if ps -p "$OLD_PID" > /dev/null 2>&1; then
        echo "OK: ingest PID $OLD_PID still running"
        exit 0
    fi
    echo "WARN: PID $OLD_PID is dead, restarting..."
fi

# ── Check if there's anything left to process ──
PENDING=$(python3 -c "
import sqlite3
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute('SELECT COUNT(*) FROM ingest_tasks WHERE status=\"pending\"')
print(cur.fetchone()[0])
conn.close()
")

if [ "$PENDING" -eq 0 ]; then
    echo "DONE: no pending tasks"
    rm -f "$PID_FILE"
    exit 0
fi

# ── Restart ingest ──
TIMESTAMP=$(date '+%Y%m%d-%H%M%S')
cd /Users/th/GitHub/loom
nohup env https_proxy=$PROXY python3 -u scripts/ingest/parallel_runner.py \
    --provider mimo --workers 5 --rpm 30 \
    > "$LOG_DIR/ingest-parallel-${TIMESTAMP}.log" 2>&1 &
NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"
echo "RESTARTED: PID $NEW_PID, $PENDING pending tasks"
