#!/bin/bash
# schedule-guard.sh — system-cron safety net for the Cognitive Flywheel schedule.
#
# Purpose: OpenClaw cron sessions are the primary trigger (08:00/20:00 SGT), but
# they have failed at the session layer (model-binding loss, isolated-agent
# setup timeout) without any pipeline running. This guard runs hourly from
# system crontab and launches the pipeline directly when a scheduled run is
# missing — no LLM session required.
#
# Semantics (all idempotent):
#   SGT 21:00-23:59, no evening pipeline log today  -> launch daemon --skip-digest
#   SGT 09:00-11:59, today's digest missing/stub    -> launch full daemon
#   A live Smart Runner (lock) always suppresses launch.
#
# R1: all values come from config/loom.yml via lib_config.sh.

set -u
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$SCRIPT_DIR/lib_config.sh"

LOG_DIR="$(loom_cfg log_dir "/Users/th/GitHub/TechLoom/logs")"
WIKI_DIR="$(loom_cfg data.wiki_dir "/Users/th/GitHub/TechLoom/wiki")"
SGT_DATE="$(TZ=Asia/Singapore date +%Y-%m-%d)"
SGT_HOUR=$((10#$(TZ=Asia/Singapore date +%H)))
STAMP="$(TZ=Asia/Singapore date '+%Y-%m-%d %H:%M:%S')"

log() { echo "[$STAMP] $*"; }

if loom_runner_alive; then
    log "runner alive — nothing to do"
    exit 0
fi

RUN_LOG_PREFIX="$LOG_DIR/pipeline-${SGT_DATE//-/}"

launch() {  # launch EXTRA_ARGS... — start daemon, let it self-daemonize
    log "launching daemon: $*"
    loom_py "$SCRIPT_DIR/pipeline_runner.py" --daemon "$@" >>"$LOG_DIR/schedule-guard-launch.log" 2>&1
    sleep 5
    if loom_runner_alive; then
        log "daemon confirmed alive"
    else
        log "WARNING: daemon did not report alive within 5s"
    fi
}

# Evening recovery (prefetch): SGT 21-23, no 20xx-23xx run today
if [ "$SGT_HOUR" -ge 21 ] && [ "$SGT_HOUR" -le 23 ]; then
    if ls "$RUN_LOG_PREFIX"-2*.log >/dev/null 2>&1; then
        log "evening run already logged today — nothing to do"
    else
        log "evening window (SGT $SGT_HOUR:00) with no evening run — recovering"
        launch --skip-digest
    fi
    exit 0
fi

# Morning recovery (digest): SGT 9-11, today's digest missing/stub
if [ "$SGT_HOUR" -ge 9 ] && [ "$SGT_HOUR" -le 11 ]; then
    DIGEST="$WIKI_DIR/daily/$SGT_DATE.md"
    needs=0
    reason=""
    if [ ! -s "$DIGEST" ]; then
        needs=1; reason="digest missing/empty"
    elif [ "$(wc -c < "$DIGEST" | tr -d ' ')" -lt 500 ]; then
        needs=1; reason="digest too small"
    elif grep -qE '📭|降级模式' "$DIGEST"; then
        needs=1; reason="digest is stub/degraded"
    fi
    if [ "$needs" -eq 1 ]; then
        log "morning window (SGT $SGT_HOUR:00): $reason — recovering with full run"
        launch
    else
        log "today's digest healthy — nothing to do"
    fi
    exit 0
fi

exit 0

