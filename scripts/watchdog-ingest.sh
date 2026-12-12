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
# Config helper: LOOM_PYTHON + loom_py + loom_cfg + loom_runner_alive (R1)
. "$SCRIPT_DIR/lib_config.sh"

LOG_DIR="$(loom_cfg logging.log_dir)"
DB="$(loom_cfg db_path)"
PROXY="${LOOM_INGEST_PROXY:-}"
PID_FILE="$LOG_DIR/ingest.pid"
HEARTBEAT_FILE="$LOG_DIR/ingest-heartbeat.txt"
STATE_FILE="$LOG_DIR/watchdog-state.json"
MAX_RESTARTS=3
RESTART_WINDOW_SEC=3600  # 1 hour window for restart counting
HEARTBEAT_STALE_SEC=120  # 2 minutes without heartbeat = dead

# ── Recover stuck running tasks — ONLY if no runner is alive (RC3 fix) ──
if loom_runner_alive; then
    echo "SKIP-RESET: a Smart Runner / parallel_runner is still alive — not touching running tasks"
else
    loom_py -c "
import sqlite3
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute('''UPDATE ingest_tasks SET status=?, started_at=NULL WHERE status=?''', ('pending', 'running'))
if cur.rowcount > 0:
    print(f'RESET: {cur.rowcount} orphaned running tasks → pending')
conn.commit()
conn.close()
"
fi

# ── Check if there's anything left to process ──
PENDING=$(loom_py -c "
import sqlite3
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute('''SELECT COUNT(*) FROM ingest_tasks WHERE status=?''', ('pending',))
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
    LAST_RESTART=$(loom_py -c "
import json
with open('$STATE_FILE') as f:
    d = json.load(f)
print(d.get('last_restart_ts', 0))
" 2>/dev/null || echo "0")
    RESTART_COUNT=$(loom_py -c "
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
    HB_AGE=$(loom_py -c "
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

# The provider to restart with is the configured default (R1). This command
# used to say "--provider mimo" long after zai became providers.default: a
# watchdog restart would have switched the pipeline to another provider -- and
# another API key -- than every scheduled run uses. No default, no restart.
PROVIDER="$(loom_cfg providers.default 2>/dev/null || true)"
if [ -z "$PROVIDER" ]; then
    echo "ALERT: providers.default is not set in config/loom.yml — not guessing a provider to restart with"
    echo "  Pending tasks: $PENDING — set providers.default, then re-run"
    exit 1
fi

echo "RESTART: ingest process dead, $PENDING pending tasks (restart $((RESTART_COUNT + 1))/$MAX_RESTARTS, provider $PROVIDER)"

# ── Restart ingest ──
TIMESTAMP=$(date '+%Y%m%d-%H%M%S')
cd "$LOOM_ROOT"
nohup env https_proxy=$PROXY $LOOM_PYTHON -u -m scripts.ingest.parallel_runner \
    --provider "$PROVIDER" --workers 1 --delay 5 --max-retries 5 \
    --pid-file "$PID_FILE" \
    --heartbeat-file "$HEARTBEAT_FILE" \
    > "$LOG_DIR/ingest-watchdog-${TIMESTAMP}.log" 2>&1 &
NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"
echo "RESTARTED: PID $NEW_PID"

# Update restart state
loom_py -c "
import json, time
with open('$STATE_FILE', 'w') as f:
    json.dump({
        'last_restart_ts': int(time.time()),
        'restart_count': $((RESTART_COUNT + 1)),
        'last_pid': $NEW_PID
    }, f)
"
