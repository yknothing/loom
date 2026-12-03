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
#   SGT 21:00-23:59, no evening pipeline log today  -> launch --skip-digest
#   SGT 09:00-11:59, today's digest missing/stub    -> launch full run
#   A live Smart Runner (lock) always suppresses launch.
#
# Launch always goes through launch-pipeline-detached.sh — never --daemon: the
# launcher is the daemonization, so the cron-spawned shell can exit immediately.
#
# Install the hourly crontab line:   bash scripts/install-schedule-guard.sh
# Self-check (no launch, prints decision): bash scripts/schedule-guard.sh --check
#
# R1: all values come from config/loom.yml via lib_config.sh.

set -u
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
# --check → --dry-run: evaluate every branch and print the decision, launch nothing.
if [ "${1:-}" = "--check" ]; then set -- --dry-run; fi
DRY_RUN=0
if [ "${1:-}" = "--dry-run" ]; then DRY_RUN=1; fi
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$SCRIPT_DIR/lib_config.sh"

LOG_DIR="$(loom_cfg log_dir "/Users/th/GitHub/TechLoom/logs")"
WIKI_DIR="$(loom_cfg data.wiki_dir "/Users/th/GitHub/TechLoom/wiki")"
SGT_DATE="$(TZ=Asia/Singapore date +%Y-%m-%d)"
SGT_HOUR=$((10#$(TZ=Asia/Singapore date +%H)))
STAMP="$(TZ=Asia/Singapore date '+%Y-%m-%d %H:%M:%S')"

log() { echo "[$STAMP] $*"; }

if loom_runner_alive; then
    log "runner alive — nothing to do (dry_run=$DRY_RUN)"
    exit 0
fi

RUN_LOG_PREFIX="$LOG_DIR/pipeline-${SGT_DATE//-/}"

launch() {  # launch EXTRA_ARGS... — start the pipeline via the detached launcher
    log "launch: args=[$*] dry_run=$DRY_RUN"
    if [ "$DRY_RUN" -eq 1 ]; then
        log "DRY-RUN: would run launch-pipeline-detached.sh $*"
        return 0
    fi
    "$SCRIPT_DIR/launch-pipeline-detached.sh" "$@" >>"$LOG_DIR/schedule-guard-launch.log" 2>&1
    sleep 5
    if pgrep -f 'pipeline_runner[.]py' >/dev/null 2>&1; then
        log "pipeline confirmed alive"
    else
        log "WARNING: pipeline not detected within 5s (see $LOG_DIR/schedule-guard-launch.log)"
    fi
}

evening_window() {  # SGT 21-23, no 20xx-23xx run today → prefetch run
    if ls "$RUN_LOG_PREFIX"-2*.log >/dev/null 2>&1; then
        log "evening: run already logged today — nothing to do"
        return 1
    fi
    log "evening: no evening run today — recovering"
    launch --skip-digest
}

morning_window() {  # SGT 9-11, today's digest missing/stub → full run
    local digest="$WIKI_DIR/daily/$SGT_DATE.md" needs=0 reason=""
    if [ ! -s "$digest" ]; then
        needs=1; reason="digest missing/empty"
    elif [ "$(wc -c < "$digest" | tr -d ' ')" -lt 500 ]; then
        needs=1; reason="digest too small"
    elif grep -qE '📭|降级模式' "$digest"; then
        needs=1; reason="digest is stub/degraded"
    fi
    if [ "$needs" -eq 1 ]; then
        log "morning: $reason — recovering with full run"
        launch
        return 0
    fi
    log "morning: today's digest healthy — nothing to do"
    return 1
}

# --check: self-check. Evaluate BOTH windows now, launch nothing, and report
# whether the guard would have fired. Exit 0 = guard logic and config are sound
# (always, whether or not a launch is currently needed).
if [ "$DRY_RUN" -eq 1 ]; then
    if loom_runner_alive; then
        log "runner alive — both windows suppressed (dry_run=1)"
        echo "GUARD_CHECK=ok suppressed_by=runner"
        exit 0
    fi
    log "SGT now: $SGT_HOUR:00 (outside-window launches below are hypothetical)"
    evening_window; E=$?
    morning_window; M=$?
    echo "GUARD_CHECK=ok evening_would_launch=$E morning_would_launch=$M"
    exit 0
fi

if loom_runner_alive; then
    log "runner alive — nothing to do"
    exit 0
fi

# Evening recovery (prefetch): SGT 21-23
if [ "$SGT_HOUR" -ge 21 ] && [ "$SGT_HOUR" -le 23 ]; then
    evening_window
    exit 0
fi

# Morning recovery (digest): SGT 9-11
if [ "$SGT_HOUR" -ge 9 ] && [ "$SGT_HOUR" -le 11 ]; then
    morning_window
    exit 0
fi

exit 0
