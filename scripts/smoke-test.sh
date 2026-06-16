#!/bin/bash
# smoke-test.sh — Pipeline health check
# Run daily via cron or manually. Exit 0 = healthy, 1 = unhealthy.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOOM_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Resolve paths from config
DB=$(python3 -c "
import yaml
p = '$LOOM_ROOT/config/loom.yml'
if __import__('pathlib').Path(p).exists():
    d = yaml.safe_load(open(p))
    print(d.get('db_path', ''))
" 2>/dev/null)

WIKI_DIR=$(python3 -c "
import yaml
p = '$LOOM_ROOT/config/loom.yml'
if __import__('pathlib').Path(p).exists():
    d = yaml.safe_load(open(p))
    print(d.get('data', {}).get('wiki_dir', ''))
" 2>/dev/null)

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
NC='\033[0m'

FAILURES=0
WARNINGS=0

fail() { echo -e "${RED}❌ $1${NC}"; FAILURES=$((FAILURES + 1)); }
warn() { echo -e "${YELLOW}⚠️  $1${NC}"; WARNINGS=$((WARNINGS + 1)); }
pass() { echo -e "${GREEN}✅ $1${NC}"; }

echo "🧪 Smoke Test — $(date '+%Y-%m-%d %H:%M:%S')"
echo ""

# 1. Guard checks
echo "── Guards ──"
if bash "$SCRIPT_DIR/guard.sh" 2>&1 | tail -1 | grep -q "All guards passed"; then
    pass "Guard checks passed"
else
    fail "Guard violations found"
fi
echo ""

# 2. Database health
echo "── Database ──"
if [ -n "$DB" ] && [ -f "$DB" ]; then
    pass "DB exists: $DB"

    # Check for stuck running tasks
    STUCK=$(python3 -c "
import sqlite3, time
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute(\"SELECT COUNT(*) FROM ingest_tasks WHERE status='running'\")
print(cur.fetchone()[0])
conn.close()
" 2>/dev/null || echo "ERROR")
    if [ "$STUCK" = "0" ]; then
        pass "No stuck running tasks"
    elif [ "$STUCK" != "ERROR" ]; then
        warn "$STUCK stuck running tasks (may need reset)"
    fi

    # Check for failed tasks growth
    FAILED_COUNT=$(python3 -c "
import sqlite3
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute(\"SELECT COUNT(*) FROM ingest_tasks WHERE status='failed'\")
print(cur.fetchone()[0])
conn.close()
" 2>/dev/null || echo "ERROR")
    if [ "$FAILED_COUNT" != "ERROR" ]; then
        if [ "$FAILED_COUNT" -le 200 ]; then
            pass "Failed tasks: $FAILED_COUNT (acceptable)"
        else
            warn "Failed tasks: $FAILED_COUNT (growing, needs attention)"
        fi
    fi
else
    fail "DB not found: $DB"
fi
echo ""

# 3. Digest freshness
echo "── Digest ──"
TODAY=$(date +%Y-%m-%d)
DIGEST_FILE="$WIKI_DIR/daily/$TODAY.md"
if [ -f "$DIGEST_FILE" ]; then
    SIZE=$(wc -c < "$DIGEST_FILE" | tr -d ' ')
    if [ "$SIZE" -gt 500 ]; then
        pass "Today's digest exists ($SIZE bytes)"
    else
        warn "Today's digest too small ($SIZE bytes)"
    fi
else
    fail "Today's digest missing: $DIGEST_FILE"
fi

# Check digest-state freshness
STATE_FILE="$LOOM_ROOT/../TechLoom/data/digest-state.json"
if [ -f "$STATE_FILE" ]; then
    STATE_AGE=$(python3 -c "
import json, time
with open('$STATE_FILE') as f:
    d = json.load(f)
ts = d.get('last_digest_ts', '')
if ts:
    from datetime import datetime
    dt = datetime.strptime(ts, '%Y-%m-%d %H:%M:%S')
    age_h = (datetime.now() - dt).total_seconds() / 3600
    print(f'{age_h:.1f}')
else:
    print('unknown')
" 2>/dev/null || echo "ERROR")
    if [ "$STATE_AGE" != "ERROR" ] && [ "$STATE_AGE" != "unknown" ]; then
        AGE_NUM=$(echo "$STATE_AGE" | cut -d. -f1)
        if [ "$AGE_NUM" -lt 24 ]; then
            pass "Digest state fresh (${STATE_AGE}h ago)"
        else
            warn "Digest state stale (${STATE_AGE}h ago)"
        fi
    fi
else
    warn "Digest state file missing"
fi
echo ""

# 4. Provider probe
echo "── Providers ──"
PROBE_RESULT=$(python3 "$SCRIPT_DIR/ingest/probe.py" mimo 2>&1)
if echo "$PROBE_RESULT" | grep -q "^OK"; then
    pass "Mimo: $PROBE_RESULT"
else
    fail "Mimo: $PROBE_RESULT"
fi
echo ""

# Summary
echo "──────────────────────────────"
if [ "$FAILURES" -eq 0 ] && [ "$WARNINGS" -eq 0 ]; then
    echo -e "${GREEN}✅ All checks passed — pipeline healthy${NC}"
    exit 0
elif [ "$FAILURES" -eq 0 ]; then
    echo -e "${YELLOW}⚠️  $WARNINGS warning(s) — pipeline degraded${NC}"
    exit 0
else
    echo -e "${RED}❌ $FAILURES failure(s), $WARNINGS warning(s) — pipeline unhealthy${NC}"
    exit 1
fi
