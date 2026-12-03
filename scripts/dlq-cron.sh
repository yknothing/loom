#!/bin/bash
# dlq-cron.sh — cron entrypoint for DLQ recovery (tag: managed-loom-dlq).
#
# Runs scripts/ingest/retry_dlq.py when no Smart Runner is alive. A live runner
# owns ingest_tasks (it may be mid-batch); resetting its rows underneath it would
# race, so this step yields — that is a normal skip, not a failure (exit 0).
#
# Usage:  bash scripts/dlq-cron.sh            # run retry (or skip if runner alive)
#         bash scripts/dlq-cron.sh --dry-run  # stats only, never skips on runner
#
# R1: every value comes from config/loom.yml via lib_config.sh:
#   dlq.enabled   false → installer removes the cron line
#   dlq.cron      crontab schedule expression
#   dlq.max_tasks cap per run (0 = no cap); a cap bounds the work each run re-queues
#   log_dir       where dlq.log is written

set -u
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
DRY_RUN=0
if [ "${1:-}" = "--dry-run" ]; then DRY_RUN=1; fi
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$SCRIPT_DIR/lib_config.sh"

MAX_TASKS="$(loom_cfg dlq.max_tasks 0)"
STAMP="$(date '+%Y-%m-%d %H:%M:%S')"

if [ "$DRY_RUN" -eq 0 ] && loom_runner_alive; then
    echo "[$STAMP] DLQ_SKIP: runner alive — leaving ingest_tasks alone"
    exit 0
fi

# loom_py is a shell function (lib_config.sh), so it cannot be exec'd.
if [ "$DRY_RUN" -eq 1 ]; then
    loom_py "$SCRIPT_DIR/ingest/retry_dlq.py" --dry-run
elif [ "$MAX_TASKS" -gt 0 ] 2>/dev/null; then
    loom_py "$SCRIPT_DIR/ingest/retry_dlq.py" --max "$MAX_TASKS"
else
    loom_py "$SCRIPT_DIR/ingest/retry_dlq.py"
fi
