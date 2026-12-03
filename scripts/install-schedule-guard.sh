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
# Merge logic lives in lib_cron_install.sh (shared with install-dlq.sh).

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$SCRIPT_DIR/lib_config.sh"
# LOOM_CONFIG_FILE (test/ops override) wins over the config-derived path.
[ -n "${LOOM_CONFIG_FILE:-}" ] && LOOM_CONFIG="$LOOM_CONFIG_FILE"

CRON_TAG="managed-loom-schedule-guard"
CRON_NAME="schedule-guard"
CHECK_ONLY=0
if [ "${1:-}" = "--check" ]; then CHECK_ONLY=1; fi

LOG_DIR="$(loom_cfg log_dir "/Users/th/GitHub/TechLoom/logs")"
# lib_read_config_key stringifies YAML booleans ("True"); normalise.
_ENABLED="$(loom_cfg schedule_guard.enabled true | tr '[:upper:]' '[:lower:]')"
case "$_ENABLED" in true|1|yes|on) CRON_ENABLED=true ;; *) CRON_ENABLED=false ;; esac
CRON_EXPR="$(loom_cfg schedule_guard.cron "17 * * * *")"
GUARD="$SCRIPT_DIR/schedule-guard.sh"
LOCK="$LOG_DIR/schedule-guard.lock"
LOG="$LOG_DIR/schedule-guard.log"

CRON_LEGACY_RE="schedule-guard\.sh"
CRON_COMMAND="/usr/bin/lockf -s -t 0 -k $LOCK /bin/bash $GUARD >> $LOG 2>&1"
CRON_FORBIDDEN="--daemon"

[ -x "$GUARD" ] || chmod +x "$GUARD"

. "$SCRIPT_DIR/lib_cron_install.sh"

if [ "$CHECK_ONLY" -eq 1 ]; then
    cron_install_check
fi
cron_install_merge
