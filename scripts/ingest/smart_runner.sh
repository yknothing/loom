#!/bin/bash
# smart_runner.sh — Ingest runner
# Strategy: Mimo V2.5 Pro primary (Bruce's rule)
# Probe: advisory only (non-blocking) — logs health signal, never gates ingest
# Circuit breaker: based on actual batch success rate, not synthetic probe
#
# Design history (ADR-002):
#   - Before: probe FAIL → sleep 600s → pipeline blocked (27% false negative)
#   - After: probe FAIL → warn + proceed → worker retry handles transient errors
#   - Post-batch circuit breaker: >50% failure rate → switch provider or cooldown

set -uo pipefail
export TZ=Asia/Singapore   # display timezone; DB state uses UTC via timezone.py
# Note: intentionally NOT using set -e. We need to capture parallel_runner exit
# codes and handle failures gracefully, not abort the entire runner.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOOM_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Config helper: LOOM_PYTHON (pipeline.python_bin) + loom_py + loom_cfg (R1)
. "$LOOM_ROOT/scripts/lib_config.sh"
cd "$LOOM_ROOT"

# ── Concurrency guard — the authoritative lock (Unit 4) ────────
# One lock file gates every ingest entrypoint (pipeline_runner, this script,
# dlq-cron.sh). Path: config pipeline.lock_file via loom_runner_lock_path (R1).
# Format: PID + start time. Stale policy (dead PID + older than
# pipeline.watchdog_minutes → cleared, WARNING event) lives in runner_lock.py so
# shell and Python cannot drift apart.
LOCK_FILE="$(loom_runner_lock_path)"
# LOOM_LOCK_OWNER_PID: set by pipeline_runner, which already holds the lock for
# the whole run. The child is then *subordinate* — it runs under the parent's
# ownership and must neither re-acquire nor release it (doing so would either be
# refused by its own parent or steal the lock out from under it).
if [ -n "${LOOM_LOCK_OWNER_PID:-}" ]; then
    echo "🔒 Running under pipeline_runner's lock (owner PID $LOOM_LOCK_OWNER_PID)"
else
if ! loom_runner_lock acquire; then
    OLD_PID="$(head -n1 "$LOCK_FILE" 2>/dev/null || true)"
    echo "⛔ Smart Runner already running (PID ${OLD_PID:-?}). Exiting."
    exit 0
fi
CHILD=""
# Forward SIGTERM/SIGINT to the python child so it never outlives this runner (RC3).
# The EXIT trap still removes the lock file.
trap 'loom_runner_lock release >/dev/null 2>&1 || rm -f "$LOCK_FILE"' EXIT
fi
trap '[ -n "$CHILD" ] && kill -TERM "$CHILD" 2>/dev/null; wait "$CHILD" 2>/dev/null; exit 143' TERM

# ── Config from loom.yml ─────────────────────────────────────
# LOOM_DB_OVERRIDE lets tests point the runner at a scratch queue (prod ignores
# it). Same name as every other script: one override, not one per entrypoint.
DB="${LOOM_DB_OVERRIDE:-$(loom_cfg db_path "$LOOM_ROOT/data/task-queue.db")}"
LOG="/tmp/ingest-smart.log"
MAX_BATCH=200
DELAY=5
MAX_RETRIES=5

# Resolve log_dir from config for PID/heartbeat files (ADR-003)
LOG_DIR="$(loom_cfg log_dir "$LOOM_ROOT/logs")"
PID_FILE="$LOG_DIR/ingest.pid"
HEARTBEAT_FILE="$LOG_DIR/ingest-heartbeat.txt"

DEFAULT_PROV="$(loom_cfg providers.default mimo)"

# Read per-provider RPM from config (critical for avoiding rate limits)
get_provider_rpm() {
    loom_cfg "providers.$1.rpm" 10
}

# ── Circuit breaker parameters ───────────────────────────────
# Switch provider when batch failure rate exceeds threshold
FAIL_THRESHOLD=0.5    # >50% failure rate triggers evaluation
MIN_FAILURES=3        # need at least 3 failures for statistical significance
COOLDOWN_SEC=300      # cooldown when both providers are failing
MAX_COOLDOWNS=3       # max consecutive cooldowns before giving up

echo "🧠 Smart Ingest Runner started at $(date)" | tee -a "$LOG"

# NOTE: SCRIPT_DIR is already scripts/ingest — do NOT re-append "ingest/".
# The doubled path made python3 exit 2 => empty count => infinite "⏳ pending"
# spin (2026-12-02 incident; covered by tests/test_pipeline_hardening.py).
check_pending() {
    loom_py "$SCRIPT_DIR/count_pending.py" "$DB"
}

probe_provider() {
    local prov="${1:-mimo}"
    loom_py -c "
import sys, os
sys.path.insert(0, os.path.join('$LOOM_ROOT', 'scripts'))
from ingest.providers import get_provider, resolve_api_key

prov_name = '$prov'
prov = get_provider(prov_name)
key_profile = prov.get('key_profile', prov_name)
key = resolve_api_key(key_profile) or ''
if not key:
    print('FAIL no API key')
    exit(1)

import urllib.request, time
base_url = prov.get('base_url', 'https://token-plan-sgp.xiaomimimo.com/v1')
url = base_url.rstrip('/') + '/models'
req = urllib.request.Request(url)
req.add_header('Content-Type', 'application/json')
req.add_header('Authorization', f'Bearer {key}')
t0 = time.time()
try:
    resp = urllib.request.urlopen(req, timeout=15)
    elapsed = (time.time() - t0) * 1000
    print(f'OK {resp.status} {elapsed:.0f}ms')
except urllib.error.HTTPError as e:
    elapsed = (time.time() - t0) * 1000
    if e.code in (403, 429):
        print(f'OK {e.code} {elapsed:.0f}ms (rate-limited = server reachable)')
    elif e.code == 401:
        print(f'FAIL HTTP 401 (invalid API key)')
    else:
        print(f'FAIL HTTP {e.code}')
except Exception as e:
    print(f'FAIL {type(e).__name__}: {str(e)[:80]}')
" 2>&1
}

# run_batch: execute one ingest batch and return "done failed" counts
run_batch() {
    local prov="$1"
    local count
    count=$(check_pending)
    case "$count" in
        ''|*[!0-9]*)
            echo "❌ run_batch: non-numeric pending count [${count}]" >&2
            return 1
            ;;
    esac
    local batch=$((count < MAX_BATCH ? count : MAX_BATCH))

    if [ "$batch" -le 0 ]; then
        echo "0 0"
        return 0
    fi

    echo "📦 Running $batch articles with $prov ($(date +%H:%M:%S))" | tee -a "$LOG" >&2

    # Capture output to a temp file (avoids pipefail issues with command substitution)
    # parallel_runner may exit non-zero on partial failures — we still need counts
    local tmp_out
    tmp_out=$(mktemp)
    local prov_rpm
    prov_rpm=$(get_provider_rpm "$prov")
    echo "  📐 Rate limit: ${prov_rpm} RPM (from config)" | tee -a "$LOG" >&2

    # Run in background so $CHILD is available to the TERM trap (RC3).
    loom_py -u -m scripts.ingest.parallel_runner \
        --provider "$prov" \
        --rpm "$prov_rpm" \
        --delay "$DELAY" \
        --max-retries "$MAX_RETRIES" \
        --max "$batch" \
        --pid-file "$PID_FILE" \
        --heartbeat-file "$HEARTBEAT_FILE" \
        > "$tmp_out" 2>&1 &
    CHILD=$!
    wait "$CHILD" || true
    CHILD=""
    # Mirror batch output to the smart-runner log (portable: no GNU tail --pid)
    cat "$tmp_out" >> "$LOG"
    output=$(cat "$tmp_out")
    rm -f "$tmp_out"

    # Parse "🏁 Done: X | Failed: Y | ..." from parallel_runner output
    # NOTE: Anchored to '🏁 Done:' to avoid matching article content containing
    # the word 'Done' (ADR-002: probe false negative fix review)
    local done_count failed_count
    done_count=$(echo "$output" | grep -oE '🏁 Done: [0-9]+' | grep -oE '[0-9]+' || echo "0")
    failed_count=$(echo "$output" | grep -oE 'Failed: [0-9]+' | tail -1 | grep -oE '[0-9]+' || echo "0")

    echo "$done_count $failed_count"
}

# ── Main loop ────────────────────────────────────────────────
provider="$DEFAULT_PROV"
provider_switched=false
cooldown_count=0

while true; do
    pending=$(check_pending)
    # Fail loudly on a non-numeric count: an empty value silently turned the
    # "queue drained" check into an arithmetic error and spun forever.
    case "$pending" in
        ''|*[!0-9]*)
            echo "❌ check_pending returned non-numeric [${pending}] — aborting (see $LOG)" | tee -a "$LOG"
            exit 1
            ;;
    esac
    if [ "$pending" -le 0 ]; then
        echo "✅ All tasks complete!" | tee -a "$LOG"
        break
    fi

    echo "" | tee -a "$LOG"
    echo "⏳ $pending pending | Provider: $provider ($(date +%H:%M:%S))" | tee -a "$LOG"

    # Advisory probe (non-blocking) — logs health signal only
    result=$(probe_provider "$provider")
    echo "  Health probe: $result" | tee -a "$LOG"
    if echo "$result" | grep -q "^FAIL"; then
        echo "  ⚠️  Probe failed (advisory) — proceeding with ingest, worker retries will handle transient errors" | tee -a "$LOG"
    fi

    # Run batch regardless of probe result
    if ! batch_out=$(run_batch "$provider"); then
        echo "❌ Batch aborted — pending count unreadable" | tee -a "$LOG"
        exit 1
    fi
    read done_count failed_count <<< "$batch_out"

    local_total=$((done_count + failed_count))
    echo "  📊 Batch result: $done_count done, $failed_count failed (total: $local_total)" | tee -a "$LOG"

    # Post-batch circuit breaker: evaluate actual failure rate
    if [ "$local_total" -gt 0 ] && [ "$failed_count" -ge "$MIN_FAILURES" ]; then
        fail_rate=$(loom_py -c "print(f'{$failed_count / $local_total:.2f}')")
        over_threshold=$(loom_py -c "print(1 if $failed_count / $local_total > $FAIL_THRESHOLD else 0)")

        if [ "$over_threshold" -eq 1 ]; then
            echo "  🔴 Failure rate ${fail_rate} (>${FAIL_THRESHOLD}, ${failed_count}/${local_total}) — circuit breaker evaluating" | tee -a "$LOG"

            if [ "$provider" = "$DEFAULT_PROV" ] && [ "$provider_switched" = false ]; then
                echo "  → Switching to fallback provider for next batch" | tee -a "$LOG"
                # Read fallback from config (supports config-driven fallback chain)
                FALLBACK_PROV="$(loom_cfg providers.fallback deepseek)"
                provider="$FALLBACK_PROV"
                provider_switched=true
            else
                cooldown_count=$((cooldown_count + 1))
                if [ "$cooldown_count" -ge "$MAX_COOLDOWNS" ]; then
                    echo "  🚫 Both providers failed ${MAX_COOLDOWNS}× cooldowns — giving up. Remaining tasks in DLQ." | tee -a "$LOG"
                    exit 1
                fi
                echo "  → Both providers failing — cooldown ${COOLDOWN_SEC}s (${cooldown_count}/${MAX_COOLDOWNS})" | tee -a "$LOG"
                sleep "$COOLDOWN_SEC"
                # Reset to default provider after cooldown
                provider="$DEFAULT_PROV"
                provider_switched=false
            fi
        else
            # Acceptable failure rate, reset to default provider
            provider="$DEFAULT_PROV"
            provider_switched=false
            cooldown_count=0
        fi
    else
        # Low failures or small batch, reset to default provider
        provider="$DEFAULT_PROV"
        provider_switched=false
        cooldown_count=0
    fi

    # Brief pause between batches (rate limiting courtesy)
    if [ "$pending" -gt 0 ]; then
        sleep 2
    fi
done

echo "🏁 Smart Runner finished at $(date)" | tee -a "$LOG"
