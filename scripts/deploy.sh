#!/bin/bash
# deploy.sh — one-shot deploy for the Cognitive Flywheel (docs/deployment-plan.md unit 6).
#
# Steps, in order, fail-fast (set -euo pipefail; a failing step stops the run):
#   1 guard            bash scripts/guard.sh                  → 0 violations
#   2 pytest           full test suite                        → all green
#   3 cron:schedule-guard   scripts/install-schedule-guard.sh (merge, idempotent)
#   4 cron:dlq             scripts/install-dlq.sh             (merge, idempotent)
#   5 smoke            bash scripts/smoke-test.sh             → exit 0
#   6 --check (all run, exit codes aggregated)
#        install-schedule-guard.sh --check   exactly one managed-loom-schedule-guard line
#        install-dlq.sh --check              exactly one managed-loom-dlq line
#        schedule-guard.sh --check           GUARD_CHECK=ok
#        runner_lock.py status               prints FREE / ALIVE / STALE (informational)
#        notify.py --check                   ADVISORY: 5 = token not configured yet (unit 3)
#
# Idempotent: steps 3 and 4 reuse the installers' "no change (already installed)" path, so
# re-running deploy.sh on an up-to-date host changes nothing.
#
# DEPLOY_SKIP_CRONTAB=1 — sandbox/testing ONLY. Skips steps 3 and 4, prints a banner at
# start, on failure, and at the end. Production default: unset/0 (crontab IS installed).
# Why it exists: the setuid crontab write hangs forever inside the OpenClaw agent sandbox
# (deployment-plan.md unit 1); that environment must not pretend to have deployed.
#
# DEPLOY_<STEP>_CMD overrides exist for the behaviour tests (tests/test_deploy.py); each is run
# with "bash -c" from the repo root. Unset = the production command below.

set -euo pipefail
# Keep the caller's PATH first so a DEPLOY_*_CMD override naming a command on PATH
# resolves to it; only add the standard bins when missing (cron starts minimal).
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOOM_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$LOOM_ROOT"

SKIP_CRONTAB="${DEPLOY_SKIP_CRONTAB:-0}"

GUARD_CMD="${DEPLOY_GUARD_CMD:-bash scripts/guard.sh}"
PYTEST_CMD="${DEPLOY_PYTEST_CMD:-uv run --with pyyaml --with feedparser --with pytest --with pytest-timeout python3 -m pytest tests -q --timeout=90}"
INSTALL_GUARD_CMD="${DEPLOY_INSTALL_GUARD_CMD:-bash scripts/install-schedule-guard.sh}"
INSTALL_DLQ_CMD="${DEPLOY_INSTALL_DLQ_CMD:-bash scripts/install-dlq.sh}"
SMOKE_CMD="${DEPLOY_SMOKE_CMD:-bash scripts/smoke-test.sh}"
CHECK_GUARD_CMD="${DEPLOY_CHECK_GUARD_CMD:-bash scripts/install-schedule-guard.sh --check}"
CHECK_DLQ_CMD="${DEPLOY_CHECK_DLQ_CMD:-bash scripts/install-dlq.sh --check}"
CHECK_SCHEDULE_CMD="${DEPLOY_CHECK_SCHEDULE_CMD:-bash scripts/schedule-guard.sh --check}"
CHECK_LOCK_CMD="${DEPLOY_CHECK_LOCK_CMD:-uv run --with pyyaml --with feedparser python3 scripts/runner_lock.py status}"
CHECK_NOTIFY_CMD="${DEPLOY_CHECK_NOTIFY_CMD:-uv run --with pyyaml --with feedparser python3 scripts/notify.py --check}"

banner() {
    cat <<'BANNER'
************************************************************************************
*  ⚠️  DEPLOY_SKIP_CRONTAB=1 — crontab 未安装，生产须在真实终端重跑                      *
*     The schedule-guard and DLQ cron lines were NOT installed. In production, run       *
*     "bash scripts/deploy.sh" once from a real terminal (without DEPLOY_SKIP_CRONTAB).    *
************************************************************************************
BANNER
}

title() { echo; echo "▶ [$1] $2"; echo "  cmd: $3"; }

# run_step NO NAME CMD SHOW — run CMD via bash -c; stop the deploy on non-zero exit.
#   SHOW=all  → print the whole captured output   SHOW=tail → last 3 lines + count line
run_step() {
    local no="$1" name="$2" cmd="$3" show="$4" out rc
    title "$no" "$name" "$cmd"
    set +e
    out="$(bash -c "$cmd" 2>&1 </dev/null)"
    rc=$?
    set -e
    if [ "$show" = "all" ]; then
        printf '%s\n' "$out"
    else
        printf '%s\n' "$out" | tail -n 3
    fi
    if [ "$rc" -ne 0 ]; then
        echo "  ✗ STEP FAILED: $name (exit $rc) — last 40 lines:"
        printf '%s\n' "$out" | tail -n 40
        echo
        echo "❌ DEPLOY FAILED at step $no ($name). Later steps were not run."
        [ "$SKIP_CRONTAB" = "1" ] && banner || true
        exit "$rc"
    fi
    echo "  ✓ ok (exit 0)"
}

echo "🚀 loom deploy — $(date '+%Y-%m-%d %H:%M:%S %Z') — $LOOM_ROOT"
if [ "$SKIP_CRONTAB" = "1" ]; then banner; else echo "crontab: WILL be installed/refreshed (production mode)"; fi

run_step 1 "guard" "$GUARD_CMD" tail
run_step 2 "pytest" "$PYTEST_CMD" tail
if [ "$SKIP_CRONTAB" = "1" ]; then
    title 3 "cron:schedule-guard" "SKIPPED (DEPLOY_SKIP_CRONTAB=1)"
    title 4 "cron:dlq" "SKIPPED (DEPLOY_SKIP_CRONTAB=1)"
else
    run_step 3 "cron:schedule-guard" "$INSTALL_GUARD_CMD" all
    run_step 4 "cron:dlq" "$INSTALL_DLQ_CMD" all
fi
run_step 5 "smoke-test" "$SMOKE_CMD" all

# Step 6: --check aggregate. EVERY check runs; the exit code is the aggregate.
echo
echo "▶ [6] --check (all run, aggregated)"
CHECK_FAILED=0
CHECK_WARN=0

check_one() {  # check_one LABEL CMD
    local label="$1" out rc
    set +e
    out="$(bash -c "$2" 2>&1 </dev/null)"
    rc=$?
    set -e
    printf '%s\n' "$out" | sed 's/^/      /'
    if [ "$rc" -eq 0 ]; then
        echo "  ✓ $label"
    elif [ "$label" = "notify --check" ]; then
        # Exit 5 (token not configured) / 3 (alerts disabled) are owner decisions, not
        # deploy defects. 1 (transport) and 4 (degraded) also stay advisory: alerts never gate.
        echo "  ⚠️  $label (exit $rc) — ADVISORY: alerts are not live; deploy continues"
        CHECK_WARN=$((CHECK_WARN + 1))
    else
        echo "  ✗ $label (exit $rc)"
        CHECK_FAILED=$((CHECK_FAILED + 1))
    fi
}

if [ "$SKIP_CRONTAB" = "1" ]; then
    echo "  ⤼ install-schedule-guard --check / install-dlq --check: NOT evaluated (crontab step skipped)"
    CHECK_WARN=$((CHECK_WARN + 1))
else
    check_one "install-schedule-guard --check" "$CHECK_GUARD_CMD"
    check_one "install-dlq --check" "$CHECK_DLQ_CMD"
fi
check_one "schedule-guard --check" "$CHECK_SCHEDULE_CMD"
check_one "runner_lock status" "$CHECK_LOCK_CMD"
check_one "notify --check" "$CHECK_NOTIFY_CMD"

echo
echo "════════════════════════════════════════"
if [ "$CHECK_FAILED" -gt 0 ]; then
    echo "❌ DEPLOY INCOMPLETE — $CHECK_FAILED --check(s) failed, $CHECK_WARN warning(s)."
    [ "$SKIP_CRONTAB" = "1" ] && banner || true
    exit 1
fi
if [ "$SKIP_CRONTAB" = "1" ]; then
    echo "⚠️  DEPLOY OK EXCEPT CRONTAB — steps 1/2/5 passed, $CHECK_WARN warning(s)."
    banner
    exit 0
fi
if [ "$CHECK_WARN" -gt 0 ]; then
    echo "⚠️  DEPLOY OK WITH WARNINGS — $CHECK_WARN warning(s) (see --check section)."
else
    echo "✅ DEPLOY OK — all steps and --check(s) passed."
fi
exit 0
