#!/bin/bash
# smart_runner.sh — Ingest runner
# Strategy: Mimo V2.5 Pro only (Bruce's rule)
# Uses system HTTPS_PROXY for Mimo SGP connectivity

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOOM_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$LOOM_ROOT"

# Resolve DB path from config/loom.yml (same as full-pipeline.sh)
DB=$(python3 -c "
import yaml, sys
p = '$LOOM_ROOT/config/loom.yml'
if __import__('pathlib').Path(p).exists():
    d = yaml.safe_load(open(p))
    print(d.get('db_path', '$LOOM_ROOT/data/task-queue.db'))
else:
    print('$LOOM_ROOT/data/task-queue.db')
")
LOG="/tmp/ingest-smart.log"
MAX_BATCH=200
DELAY=5
MAX_RETRIES=5

# Resolve default provider from config/loom.yml (strategy pattern — not hardcoded)
DEFAULT_PROV=$(python3 -c "
import yaml
p = '$LOOM_ROOT/config/loom.yml'
d = yaml.safe_load(open(p)) if __import__('pathlib').Path(p).exists() else {}
print(d.get('providers', {}).get('default', 'mimo'))
" 2>/dev/null || echo "mimo")
consecutive_failures=0
MAX_CONSECUTIVE=3

echo "🧠 Smart Ingest Runner started at $(date)" | tee -a "$LOG"

check_pending() {
    python3 -c "
import sqlite3
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute('SELECT COUNT(*) FROM ingest_tasks WHERE status=\"pending\"')
print(cur.fetchone()[0])
conn.close()
"
}

probe_mimo() {
    python3 -c "
import sys, os
sys.path.insert(0, os.path.join('$LOOM_ROOT', 'scripts'))
from ingest.providers import resolve_api_key
key = resolve_api_key('xiaomimimo:default') or ''
if not key:
    print('FAIL no API key')
    exit(1)

import urllib.request, time
url = 'https://token-plan-sgp.xiaomimimo.com/v1/models'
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

run_batch() {
    local prov="$1"
    local count
    count=$(check_pending)
    local batch=$((count < MAX_BATCH ? count : MAX_BATCH))

    if [ "$batch" -le 0 ]; then
        echo "✅ No pending tasks!" | tee -a "$LOG"
        exit 0
    fi

    echo "📦 Running $batch articles with $prov ($(date +%H:%M:%S))" | tee -a "$LOG"

    python3 -u -m scripts.ingest.parallel_runner \
        --provider "$prov" \
        --delay "$DELAY" \
        --max-retries "$MAX_RETRIES" \
        --max "$batch" \
        2>&1 | tee -a "$LOG"

    return $?
}

# Main loop
while true; do
    pending=$(check_pending)
    if [ "$pending" -le 0 ]; then
        echo "✅ All tasks complete!" | tee -a "$LOG"
        break
    fi

    echo "" | tee -a "$LOG"
    echo "⏳ $pending pending | Probing Mimo... ($(date +%H:%M:%S))" | tee -a "$LOG"

    result=$(probe_mimo)
    echo "  Mimo probe: $result" | tee -a "$LOG"

    if echo "$result" | grep -q "^OK"; then
        echo "  → Using Mimo" | tee -a "$LOG"
        run_batch "$DEFAULT_PROV"
        consecutive_failures=0
        continue
    fi

    # Mimo unavailable — exponential backoff retry, then fallback
    consecutive_failures=$((consecutive_failures + 1))
    if [ "$consecutive_failures" -ge 3 ]; then
        echo "🔴 Mimo probe failed $consecutive_failures times — trying fallback provider" | tee -a "$LOG"
        # Fallback: try Kimi (escape hatch per Bruce's rule)
        echo "  → Fallback to kimi ($(date +%H:%M:%S))" | tee -a "$LOG"
        python3 -c "
import sys, os
sys.path.insert(0, os.path.join('$LOOM_ROOT', 'scripts'))
from ingest.providers import resolve_api_key
k = resolve_api_key('kimi:default') or resolve_api_key('kimi') or ''
print('FOUND' if k else 'MISSING')
" 2>&1 | grep -q "FOUND"
        if [ $? -eq 0 ]; then
            run_batch "kimi"
            consecutive_failures=0
            continue
        else
            echo "  ⚠️ Fallback provider (kimi) not available — will retry Mimo" | tee -a "$LOG"
        fi
        # After fallback also fails, reset counter and try Mimo again with longer wait
        consecutive_failures=0
    fi
    # Exponential backoff: 30s, 60s, 120s
    wait_time=$((30 * (2 ** (consecutive_failures - 1))))
    echo "🔴 Mimo probe failed ($consecutive_failures consecutive) — waiting ${wait_time}s" | tee -a "$LOG"
    sleep "$wait_time"
done

echo "🏁 Smart Runner finished at $(date)" | tee -a "$LOG"
