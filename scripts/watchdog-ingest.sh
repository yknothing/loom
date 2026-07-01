#!/bin/bash
# watchdog-ingest.sh — Monitor and auto-restart ingest if it dies
#
# ADR-003: Enhanced with heartbeat monitoring + restart limits.
# Usage: Run via cron every 5 minutes.
#
# Checks:
#   1. Heartbeat file freshness (primary signal — process is alive and working)
#   2. PID file + ps check (fallback signal)
#   3. Orphaned running tasks (state recovery)
#   4. Restart limit (prevents infinite restart loops)
set -euo pipefail
export TZ=Asia/Singapore   # display timezone; DB state uses UTC via timezone.py

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG_DIR="/Users/th/GitHub/TechLoom/logs"
DB="/Users/th/GitHub/TechLoom/data/task-queue.db"
PROXY="http://127.0.0.1:7897"
PID_FILE="$LOG_DIR/ingest.pid"
HEARTBEAT_FILE="$LOG_DIR/ingest-heartbeat.txt"
STATE_FILE="$LOG_DIR/watchdog-state.json"
MAX_RESTARTS=3
RESTART_WINDOW_SEC=3600  # 1 hour window for restart counting
HEARTBEAT_STALE_SEC=120  # 2 minutes without heartbeat = dead

# ── Recover stuck running tasks (always run this) ──
python3 -c "
import sqlite3
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute('UPDATE ingest_tasks SET status=\"pending\", started_at=NULL WHERE status=\"running\"')
if cur.rowcount > 0:
    print(f'RESET: {cur.rowcount} orphaned running tasks → pending')
conn.commit()
conn.close()
"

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
    rm -f "$PID_FILE" "$HEARTBEAT_FILE"
    exit 0
fi

# ── Check restart limit ──
NOW=$(date +%s)
RESTART_COUNT=0
if [ -f "$STATE_FILE" ]; then
    LAST_RESTART=$(python3 -c "
import json
with open('$STATE_FILE') as f:
    d = json.load(f)
print(d.get('last_restart_ts', 0))
" 2>/dev/null || echo "0")
    RESTART_COUNT=$(python3 -c "
import json
with open('$STATE_FILE') as f:
    d = json.load(f)
print(d.get('restart_count', 0))
" 2>/dev/null || echo "0")

    # Reset counter if outside window
    if [ "$((NOW - LAST_RESTART))" -gt "$RESTART_WINDOW_SEC" ]; then
        RESTART_COUNT=0
    fi
fi

# ── Check if ingest process is alive ──
ALIVE=false

# Primary check: heartbeat freshness
if [ -f "$HEARTBEAT_FILE" ]; then
    HB_AGE=$(python3 -c "
import time
try:
    with open('$HEARTBEAT_FILE') as f:
        first = f.readline().strip()
    hb_ts = float(first)
    print(int(time.time() - hb_ts))
except (ValueError, OSError):
    print(9999)
")
    if [ "$HB_AGE" -lt "$HEARTBEAT_STALE_SEC" ]; then
        echo "OK: heartbeat fresh (${HB_AGE}s ago)"
        ALIVE=true
    else
        echo "WARN: heartbeat stale (${HB_AGE}s ago, threshold=${HEARTBEAT_STALE_SEC}s)"
    fi
fi

# Fallback check: PID file + ps
if [ "$ALIVE" = false ] && [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE")
    if ps -p "$OLD_PID" > /dev/null 2>&1; then
        echo "OK: PID $OLD_PID still running (no heartbeat but process alive)"
        ALIVE=true
    else
        echo "WARN: PID $OLD_PID is dead"
    fi
fi

if [ "$ALIVE" = true ]; then
    exit 0
fi

# ── Process is dead — restart if within limits ──
if [ "$RESTART_COUNT" -ge "$MAX_RESTARTS" ]; then
    echo "ALERT: $MAX_RESTARTS restarts in ${RESTART_WINDOW_SEC}s window — refusing to restart"
    echo "  Pending tasks: $PENDING — manual intervention required"
    exit 1
fi

echo "RESTART: ingest process dead, $PENDING pending tasks (restart $((RESTART_COUNT + 1))/$MAX_RESTARTS)"

# ── Restart ingest ──
TIMESTAMP=$(date '+%Y%m%d-%H%M%S')
cd /Users/th/GitHub/loom
nohup env https_proxy=$PROXY python3 -u -m scripts.ingest.parallel_runner \
    --provider mimo --workers 1 --delay 5 --max-retries 5 \
    --pid-file "$PID_FILE" \
    --heartbeat-file "$HEARTBEAT_FILE" \
    > "$LOG_DIR/ingest-watchdog-${TIMESTAMP}.log" 2>&1 &
NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"
echo "RESTARTED: PID $NEW_PID"

# Update restart state
python3 -c "
import json, time
with open('$STATE_FILE', 'w') as f:
    json.dump({
        'last_restart_ts': int(time.time()),
        'restart_count': $((RESTART_COUNT + 1)),
        'last_pid': $NEW_PID
    }, f)
"
