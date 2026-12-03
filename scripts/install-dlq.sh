#!/bin/bash
# install-dlq.sh — merge the DLQ-recovery cron line (tag: managed-loom-dlq) into the
# user crontab. Same merge/idempotent semantics as install-schedule-guard.sh
# (shared implementation: lib_cron_install.sh).
#
# Usage:
#   bash scripts/install-dlq.sh           # install / refresh (idempotent)
#   bash scripts/install-dlq.sh --check   # exit 0 iff exactly one line is installed
#
# Config (config/loom.yml, R1):
#   dlq.enabled   false → remove the line instead of installing it
#   dlq.cron      crontab schedule expression
#
# NOTE: crontab writes hang inside the OpenClaw exec sandbox (setuid stall, see
# docs/deployment-plan.md unit 1). This script is proven against a file-backed fake
# `crontab` in tests/test_dlq_install.py and is meant to be run from a plain
# terminal (or via scripts/deploy.sh).

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$SCRIPT_DIR/lib_config.sh"
[ -n "${LOOM_CONFIG_FILE:-}" ] && LOOM_CONFIG="$LOOM_CONFIG_FILE"

CRON_TAG="managed-loom-dlq"
CRON_NAME="dlq"
CHECK_ONLY=0
if [ "${1:-}" = "--check" ]; then CHECK_ONLY=1; fi

LOG_DIR="$(loom_cfg log_dir "/Users/th/GitHub/TechLoom/logs")"
_ENABLED="$(loom_cfg dlq.enabled true | tr '[:upper:]' '[:lower:]')"
case "$_ENABLED" in true|1|yes|on) CRON_ENABLED=true ;; *) CRON_ENABLED=false ;; esac
CRON_EXPR="$(loom_cfg dlq.cron "23 */6 * * *")"

CRON_LEGACY_RE="retry_dlq[.]py"
CRON_COMMAND="/usr/bin/lockf -s -t 0 -k $LOG_DIR/dlq.lock /bin/bash $SCRIPT_DIR/dlq-cron.sh >> $LOG_DIR/dlq.log 2>&1"
# dlq-cron.sh delegates to retry_dlq.py; it never needs --daemon.
CRON_FORBIDDEN="--daemon"

[ -x "$SCRIPT_DIR/dlq-cron.sh" ] || chmod +x "$SCRIPT_DIR/dlq-cron.sh"

. "$SCRIPT_DIR/lib_cron_install.sh"

if [ "$CHECK_ONLY" -eq 1 ]; then
    cron_install_check
fi
cron_install_merge
