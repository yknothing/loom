#!/bin/bash
# install-schedule-guard.sh — merge the schedule-guard cron line into the user crontab.
#
# Idempotent: any line tagged # managed-loom-schedule-guard (or invoking
# schedule-guard.sh) is removed first, then exactly one line is written.
# Existing unrelated crontab lines are preserved verbatim (merge, never overwrite).
#
# Usage:
#   bash scripts/install-schedule-guard.sh           # install / refresh (idempotent)
#   bash scripts/install-schedule-guard.sh --check   # exit 0 iff exactly one line is installed
#
# The schedule and paths come from config/loom.yml (R1):
#   schedule_guard.cron      crontab schedule expression
#   schedule_guard.enabled   false → remove the line instead of installing it
# The cron command calls schedule-guard.sh, which launches through
# launch-pipeline-detached.sh. --daemon is never passed (asserted below).
#
# Multi-line crontab content is built in a temp file and loaded with
# "crontab <file>" — never interpolated into a command line.

set -euo pipefail
# Prepend the standard bins but keep anything already earlier on PATH (tests put
# a fake `crontab` first; cron itself starts with a minimal PATH).
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$SCRIPT_DIR/lib_config.sh"
# LOOM_CONFIG_FILE (test/ops override) wins over the config-derived path.
[ -n "${LOOM_CONFIG_FILE:-}" ] && LOOM_CONFIG="$LOOM_CONFIG_FILE"

TAG="managed-loom-schedule-guard"
CHECK_ONLY=0
if [ "${1:-}" = "--check" ]; then CHECK_ONLY=1; fi

LOG_DIR="$(loom_cfg log_dir "/Users/th/GitHub/TechLoom/logs")"
# lib_read_config_key stringifies YAML booleans ("True"); normalise.
ENABLED="$(loom_cfg schedule_guard.enabled true | tr '[:upper:]' '[:lower:]')"
case "$ENABLED" in true|1|yes|on) ENABLED=true ;; *) ENABLED=false ;; esac
CRON_EXPR="$(loom_cfg schedule_guard.cron "17 * * * *")"
GUARD="$SCRIPT_DIR/schedule-guard.sh"
LOCK="$LOG_DIR/schedule-guard.lock"
LOG="$LOG_DIR/schedule-guard.log"

[ -x "$GUARD" ] || chmod +x "$GUARD"

CURRENT="$(crontab -l 2>/dev/null || true)"
COUNT="$(printf '%s\n' "$CURRENT" | grep -c -E "$TAG|schedule-guard\.sh" || true)"

if [ "$CHECK_ONLY" -eq 1 ]; then
    if [ "$COUNT" -eq 1 ] && printf '%s\n' "$CURRENT" | grep -E "$TAG" | grep -q -v -- '--daemon'; then
        echo "schedule-guard: installed (1 line)"
        printf '%s\n' "$CURRENT" | grep -E "$TAG"
        exit 0
    fi
    echo "schedule-guard: NOT installed correctly (matching lines: $COUNT)"
    exit 1
fi

# Build the merged crontab in a file (existing lines minus ours, then ours).
TMP="$(mktemp -t loom-cron)"
trap 'rm -f "$TMP"' EXIT
printf '%s\n' "$CURRENT" | grep -v -E "$TAG|schedule-guard\.sh" > "$TMP" || true

if [ "$ENABLED" = "true" ]; then
    cat >> "$TMP" <<EOF
$CRON_EXPR /usr/bin/lockf -s -t 0 -k $LOCK /bin/bash $GUARD >> $LOG 2>&1 # $TAG
EOF
    ACTION="installed"
else
    ACTION="removed (schedule_guard.enabled=false)"
fi

# Safety: the file we are about to load must never carry --daemon.
if grep -q -- '--daemon' "$TMP"; then
    echo "refusing to install: crontab contains --daemon" >&2
    exit 1
fi

if [ "$CURRENT" = "$(cat "$TMP")" ] || { [ -z "$CURRENT" ] && [ ! -s "$TMP" ]; }; then
    echo "schedule-guard: no change (already $ACTION)"
else
    printf '%s\n' "$CURRENT" > "$LOG_DIR/crontab.backup.$(date +%Y%m%d-%H%M%S)" 2>/dev/null || true
    crontab "$TMP"
    echo "schedule-guard: $ACTION"
fi
echo "count=$(crontab -l | grep -c -E "$TAG" || true)"
