#!/bin/bash
# smoke-test.sh — Pipeline health check
# Run daily via cron or manually. Exit 0 = healthy, 1 = unhealthy.
#
# Updated 2026-06-16: Added semantic checks for LLM curation, source diversity,
# and digest content quality. The old "file exists" check was insufficient.
set -euo pipefail
export TZ=Asia/Singapore   # display timezone; DB state uses UTC via timezone.py

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOOM_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Config helper: LOOM_PYTHON (pipeline.python_bin) + loom_py + loom_cfg (R1)
. "$SCRIPT_DIR/lib_config.sh"

# Resolve paths from config
DB=$(loom_py -c "
import yaml
p = '$LOOM_ROOT/config/loom.yml'
if __import__('pathlib').Path(p).exists():
    d = yaml.safe_load(open(p))
    print(d.get('db_path', ''))
" 2>/dev/null)

WIKI_DIR=$(loom_py -c "
import yaml
p = '$LOOM_ROOT/config/loom.yml'
if __import__('pathlib').Path(p).exists():
    d = yaml.safe_load(open(p))
    print(d.get('data', {}).get('wiki_dir', ''))
" 2>/dev/null)

# log_dir, used by both the E2E evidence check (#3b) and the log audit (#7).
# Defined once, up front: #3b runs before #7 and used to crash here with
# "JSONL_DIR: unbound variable" under set -u.
JSONL_DIR=$(loom_cfg log_dir "/Users/th/GitHub/TechLoom/logs")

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
    STUCK=$(loom_py -c "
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

    # Check for failed tasks growth -- RECENT failures only.
    # 'failed' tasks are PERMANENT failures: R5 keeps them and the DLQ never
    # retries them, so the all-time count only grows. A fixed ceiling (200) on it
    # warned every single day once the table held 317 -- while the pipeline had
    # processed 18-56 tasks a day for a week without a single failure.
    # scripts/ingest/queue_stats.py counts the failures inside a time window,
    # the aged rest (reported, not hidden) and the failure rate.
    FAILED_WINDOW_DAYS="$(loom_cfg smoke.failed_window_days 7)"
    FAILED_RECENT_MAX="$(loom_cfg smoke.failed_recent_max 10)"
    FAILED_PCT_MAX="$(loom_cfg smoke.failed_pct_max 25)"
    _failed_is_int() { case "$1" in ''|*[!0-9]*) return 1 ;; esac; return 0; }
    _failed_threshold() {
        # _failed_threshold KEY VALUE MIN -- a threshold must be a whole number >= MIN
        if ! _failed_is_int "$2" || [ "$2" -lt "$3" ]; then
            fail "$1 must be a whole number >= $3, got '$2'"
            return 1
        fi
        return 0
    }
    if _failed_threshold smoke.failed_window_days "$FAILED_WINDOW_DAYS" 1 &&
        _failed_threshold smoke.failed_recent_max "$FAILED_RECENT_MAX" 0 &&
        _failed_threshold smoke.failed_pct_max "$FAILED_PCT_MAX" 0; then
        # Four integers: recent aged processed pct; anything else means "not read".
        FAILED_STATS="$(loom_py "$SCRIPT_DIR/ingest/queue_stats.py" "$DB" --days "$FAILED_WINDOW_DAYS" 2>/dev/null)" || FAILED_STATS=""
        read -r FAILED_RECENT FAILED_AGED FAILED_PROCESSED FAILED_PCT _ <<< "$FAILED_STATS" || true
        if _failed_is_int "$FAILED_RECENT" && _failed_is_int "$FAILED_AGED" &&
            _failed_is_int "$FAILED_PROCESSED" && _failed_is_int "$FAILED_PCT"; then
            FAILED_NOTE=" ($FAILED_PCT% of $FAILED_PROCESSED processed, $FAILED_AGED aged, kept per R5)"
            if [ "$FAILED_RECENT" -gt "$FAILED_RECENT_MAX" ]; then
                warn "Failed tasks: $FAILED_RECENT in "$FAILED_WINDOW_DAYS"d, failed_recent_max=$FAILED_RECENT_MAX$FAILED_NOTE"
            elif [ "$FAILED_PCT" -gt "$FAILED_PCT_MAX" ]; then
                warn "Failed tasks: $FAILED_RECENT in "$FAILED_WINDOW_DAYS"d$FAILED_NOTE, failed_pct_max=$FAILED_PCT_MAX"
            else
                pass "Failed tasks: $FAILED_RECENT in "$FAILED_WINDOW_DAYS"d$FAILED_NOTE"
            fi
        else
            warn "Failed tasks: queue stats unavailable (task-queue.db could not be read)"
        fi
    fi

    # DLQ recovery must be dry-runnable without touching the live DB (R8: semantic).
    DLQ_PROBE_DIR=$(mktemp -d -t loom-smoke-dlq)
    DLQ_PROBE="$DLQ_PROBE_DIR/task-queue.db"
    cp "$DB" "$DLQ_PROBE"
    DLQ_SUM_BEFORE=$(loom_py -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$DLQ_PROBE")
    DLQ_OUT=$(LOOM_DB_OVERRIDE="$DLQ_PROBE" loom_py "$SCRIPT_DIR/ingest/retry_dlq.py" --dry-run 2>&1) && DLQ_RC=0 || DLQ_RC=$?
    DLQ_SUM_AFTER=$(loom_py -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$DLQ_PROBE")
    DLQ_LINE=$(printf '%s\n' "$DLQ_OUT" | grep '^DLQ_DRY_RUN ' || true)
    rm -rf "$DLQ_PROBE_DIR"
    if [ "$DLQ_RC" -eq 0 ] && [ -n "$DLQ_LINE" ] && [ "$DLQ_SUM_BEFORE" = "$DLQ_SUM_AFTER" ]; then
        pass "DLQ dry-run: $DLQ_LINE (exit 0, DB copy unchanged)"
    else
        fail "DLQ dry-run: rc=$DLQ_RC changed=$([ "$DLQ_SUM_BEFORE" = "$DLQ_SUM_AFTER" ] && echo no || echo yes) line=[$DLQ_LINE]"
    fi
else
    fail "DB not found: $DB"
fi
echo ""

# 3. Digest freshness + semantic quality
echo "── Digest ──"
TODAY=$(date +%Y-%m-%d)
DIGEST_FILE="$WIKI_DIR/daily/$TODAY.md"
# The morning digest is produced in the SGT 09-11 window (schedule-guard.sh). Before it is
# due, "today's digest" legitimately does not exist yet, so its absence is a warning, not a
# failure — otherwise every smoke/deploy run between SGT 00:00 and the morning run exited 1.
# Threshold from config (R1): smoke.digest_due_hour_sgt. Empty/invalid → 0 (fail closed).
DIGEST_DUE_HOUR=$(loom_cfg smoke.digest_due_hour_sgt 12)
case "$DIGEST_DUE_HOUR" in ''|*[!0-9]*) DIGEST_DUE_HOUR=0 ;; esac
SGT_HOUR_NOW=$((10#$(TZ=Asia/Singapore date +%H)))
if [ -f "$DIGEST_FILE" ]; then
    SIZE=$(wc -c < "$DIGEST_FILE" | tr -d ' ')
    if [ "$SIZE" -gt 500 ]; then
        pass "Today's digest exists ($SIZE bytes)"
    else
        warn "Today's digest too small ($SIZE bytes)"
    fi

    # ── Semantic check 1: Top-10 count ──
    # 2026-06-25 incident: LLM returned only 7 articles despite 50 candidates
    ENTRY_COUNT=$(grep -cE '^\*\*[0-9]+\.' "$DIGEST_FILE" 2>/dev/null || echo "0")
    ENTRY_COUNT=$(echo "$ENTRY_COUNT" | tr -d ' \n')
    if [ "$ENTRY_COUNT" -ge 5 ] 2>/dev/null; then
        pass "Article count: $ENTRY_COUNT (target 5-8 met)"
    elif [ "$ENTRY_COUNT" -ge 3 ] 2>/dev/null; then
        warn "Article count: $ENTRY_COUNT (below 5-8 target — supply-constrained day)"
    else
        fail "Article count: $ENTRY_COUNT (below floor 3 — check feed supply)"
    fi

    # ── Semantic check 1b: LLM curation executed? ──
    if grep -qE '🎯 .+' "$DIGEST_FILE"; then
        pass "LLM curation: 入选理由 present"
    elif grep -q "⚠️.*降级模式" "$DIGEST_FILE"; then
        warn "LLM curation: degraded (check stderr log)"
    else
        fail "LLM curation: no 入选理由 and no degradation banner — silent failure"
    fi

    # ── Semantic check 1c: Chinese titles present ──
    YUANWEN_COUNT=$(grep -c '原文：' "$DIGEST_FILE" 2>/dev/null || echo "0")
    if [ "$YUANWEN_COUNT" -ge 3 ] 2>/dev/null; then
        pass "Chinese titles: $YUANWEN_COUNT entries with 原文 subline"
    else
        warn "Chinese titles: only $YUANWEN_COUNT entries with 原文 subline (expected $ENTRY_COUNT)"
    fi

    # ── Semantic check 2: Source diversity ──
    # Sources are in format "— Source Name" after title
    SOURCE_COUNT=$(grep -cE '^\*\*[0-9]+\.' "$DIGEST_FILE" 2>/dev/null || echo "0")
    SOURCE_COUNT=$(echo "$SOURCE_COUNT" | tr -d ' \n')
    if [ "$SOURCE_COUNT" -ge 3 ] 2>/dev/null; then
        # Count unique sources from "— Source Name" pattern
        UNIQUE_SOURCES=$(grep -oE '— [A-Za-z][^,]+' "$DIGEST_FILE" 2>/dev/null | sed 's/^— //' | sed 's/ *$//' | sort -u | wc -l | tr -d ' ')
        if [ "$UNIQUE_SOURCES" -ge 3 ] 2>/dev/null; then
            pass "Source diversity: $UNIQUE_SOURCES unique sources / $SOURCE_COUNT articles"
        else
            warn "Source diversity: only $UNIQUE_SOURCES unique sources in $SOURCE_COUNT articles (may indicate single-source dominance)"
        fi
    else
        warn "Source diversity: too few articles to assess ($SOURCE_COUNT)"
    fi
else
    if [ "$SGT_HOUR_NOW" -lt "$DIGEST_DUE_HOUR" ] && [ "$DIGEST_DUE_HOUR" -gt 0 ]; then
        warn "Today's digest not due yet (SGT ${SGT_HOUR_NOW}:00 < $DIGEST_DUE_HOUR:00): $DIGEST_FILE"
    else
        fail "Today's digest missing: $DIGEST_FILE"
    fi
fi

# ── Semantic check 3: Freshness — no articles older than 14 days ──
# (2026-06-18 incident: old articles surfaced because pub_date wasn't filtered)
if [ -f "$DIGEST_FILE" ]; then
    OLD_ARTICLE_COUNT=$(loom_py -c "
import re
from datetime import date, timedelta
with open('$DIGEST_FILE') as f:
    text = f.read()
# Extract dates from meta lines like '日期: 2026-06-13'
dates = re.findall(r'日期:\s*(\d{4}-\d{2}-\d{2})', text)
cutoff = date.today() - timedelta(days=14)
old = sum(1 for d in dates if date.fromisoformat(d) < cutoff)
print(old)
" 2>/dev/null || echo "ERROR")
    if [ "$OLD_ARTICLE_COUNT" != "ERROR" ]; then
        if [ "$OLD_ARTICLE_COUNT" -eq 0 ]; then
            pass "Freshness: all articles within 14-day window"
        else
            fail "Freshness: $OLD_ARTICLE_COUNT article(s) older than 14 days in digest"
        fi
    fi
fi

# ── Semantic check 4: Format — blank lines between entries ──
# (2026-06-18 incident: blank lines stripped by cron agent reformatting)
if [ -f "$DIGEST_FILE" ]; then
    ENTRY_COUNT=$(grep -cE '^\*\*[0-9]+\.' "$DIGEST_FILE" 2>/dev/null || echo "0")
    if [ "$ENTRY_COUNT" -gt 0 ]; then
        # Check if the line before each **N. entry is blank
        BLANK_BEFORE=$(loom_py -c "
with open('$DIGEST_FILE') as f:
    lines = f.readlines()
entries = [i for i, l in enumerate(lines) if l.strip().startswith('**') and any(c.isdigit() for c in l[:5])]
blanks = sum(1 for i in entries if i > 0 and lines[i-1].strip() == '')
print(f'{blanks}/{len(entries)}')
" 2>/dev/null || echo "ERROR")
        if [ "$BLANK_BEFORE" != "ERROR" ]; then
            EXPECTED=$(echo "$BLANK_BEFORE" | cut -d/ -f2)
            ACTUAL=$(echo "$BLANK_BEFORE" | cut -d/ -f1)
            if [ "$ACTUAL" -eq "$EXPECTED" ]; then
                pass "Format: blank line before all $EXPECTED entries"
            else
                fail "Format: only $ACTUAL/$EXPECTED entries have blank line before"
            fi
        fi
    fi
fi

# ── Semantic check 5: Source diversity — domain identity + per-source cap ──
# (2026-09-08 incident: Simon Willison 5/9; Daring Fireball link-blog items mislabeled)
if loom_py -c "
import pathlib, sys, tempfile
sys.path.insert(0, '$SCRIPT_DIR')
import curator
d = pathlib.Path(tempfile.mkdtemp())
def make(name, feed, url):
    f = d / name
    f.write_text('---\nsource: ' + feed + '\nurl: ' + url + '\ndate: 2026-09-08\n---\n\n# t\n')
    return {'title': name, 'summary': 's', 'category': 'ai', 'filepath': str(f)}
arts = [make('a' + str(i) + '.md', 'Daring Fireball', 'https://' + dom + '/p' + str(i))
        for i, dom in enumerate(['birchtree.me', 'trackables.app', 'mckinleysymbols.com'], 1)]
assert curator._source_diversity(arts)['unique_sources'] == 3, 'domain identity broken'
simon = [make('s' + str(i) + '.md', 'Simon Willison', 'https://simonwillison.net/' + str(i)) for i in range(5)]
other = make('o.md', 'Dan Luu', 'https://danluu.com/x')
result = curator._enforce_source_diversity(simon, simon + [other], top_n=5, max_per_source=2)
doms = [curator._source_identity(a) for a in result]
assert doms.count('simonwillison.net') <= 2, 'per-source cap broken: ' + repr(doms)
" 2>/dev/null; then
    pass "Source diversity: domain identity + per-source cap"
else
    fail "Source diversity cap broken"
fi

# ── Semantic check 6: Feed health — zero-output sources in last 14 days ──
# (2026-09-08: Rachel by the Bay broken since 2023-10, unnoticed for 2 years)
ZERO_FEEDS=$(loom_py - "$LOOM_ROOT" <<'PYEOF'
import pathlib, re, datetime, sys, yaml
root = pathlib.Path(sys.argv[1])
cfg = yaml.safe_load(open(root / "config" / "rss-feeds.yml"))
names = [f["name"] for f in cfg.get("feeds", [])]
data_cfg = yaml.safe_load(open(root / "config" / "loom.yml")) or {}
raw = pathlib.Path(data_cfg.get("data", {}).get("raw_dir", str(root / ".." / "TechLoom" / "raw"))) / "rss"
today = datetime.date.today()
recent = set()
for f in raw.glob("*.md"):
    m = re.match(r"(\d{4}-\d{2}-\d{2})", f.name)
    if not m:
        continue
    try:
        d = datetime.date.fromisoformat(m.group(1))
    except ValueError:
        continue
    if (today - d).days <= 14:
        head = f.open(encoding="utf-8", errors="ignore").read(400)
        mm = re.search(r"^source:\s*(.+)$", head, re.M)
        if mm:
            recent.add(mm.group(1).strip())
dead = [n for n in names if n not in recent]
print(",".join(dead) if dead else "OK")
PYEOF
) || ZERO_FEEDS="ERROR"
if [ "$ZERO_FEEDS" = "OK" ]; then
    pass "Feed health: all sources produced in last 14d"
elif [ "$ZERO_FEEDS" = "ERROR" ]; then
    warn "Feed health check failed to run"
else
    warn "Feed health: 14d zero-output sources: $ZERO_FEEDS"
fi

# Check digest-state freshness
STATE_FILE="$LOOM_ROOT/../TechLoom/data/digest-state.json"
if [ -f "$STATE_FILE" ]; then
    STATE_AGE=$(loom_py -c "
import json, time
with open('$STATE_FILE') as f:
    d = json.load(f)
ts = d.get('last_digest_ts', '')
if ts:
    from datetime import datetime
    dt = datetime.strptime(ts, '%Y-%m-%d %H:%M:%S')
    age_h = (datetime.utcnow() - dt).total_seconds() / 3600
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

# 3b. e2e evidence artifact (Unit 5, R8 semantic): the day's e2e-YYYYMMDD.json
# is validated when present (shape: fetch/ingest/digest keys with bool ok) and only
# warned about when absent — today's run may simply not have happened yet. A
# step reporting ok=false is shown in the pass line; it is evidence, not a
# malformed artifact. Paths from config (log_dir) via JSONL_DIR (R1).
echo "── E2E Evidence ──"
E2E_FILE="$JSONL_DIR/e2e-$(date '+%Y%m%d').json"
E2E_OUT=$(loom_py "$SCRIPT_DIR/e2e_check.py" "$E2E_FILE" 2>&1) && E2E_RC=0 || E2E_RC=$?
case "$E2E_RC" in
    0) pass "e2e today: $E2E_OUT" ;;
    1) fail "e2e today INVALID: $E2E_OUT" ;;
    *) warn "e2e today: $E2E_OUT (today's run has not produced evidence yet)" ;;
esac
echo ""

# 4. Provider probe
echo "── Providers ──"
# The probe talks to a live provider. It is advisory (ADR-002), so a non-zero
# exit must become a WARNING — not an abort. Under `set -e` a bare assignment
# from a failing command substitution kills the script right here, which used to
# hide every check after this line (including the summary).
# 2026-12-12: no provider argument. probe.py resolves providers.default itself
# (R1: one source of truth) -- a hardcoded provider probed one the pipeline had
# not used since zai became the default, and warned about it every day.
PROBE_RESULT=$(loom_py "$SCRIPT_DIR/ingest/probe.py" 2>&1) || true
if echo "$PROBE_RESULT" | grep -q "^OK"; then
    pass "Default provider: $PROBE_RESULT"
else
    # Probe is advisory (ADR-002) — failure is a warning, not a blocker
    warn "Default provider probe: $PROBE_RESULT (advisory per ADR-002)"
fi
echo ""

# 4b. Probe advisory mode (ADR-002) — semantic check
if [ -x "$SCRIPT_DIR/test_probe_advisory.sh" ]; then
    echo "── ADR-002: Probe Advisory Tests ──"
    if bash "$SCRIPT_DIR/test_probe_advisory.sh" >/dev/null 2>&1; then
        pass "ADR-002 probe advisory tests passed"
    else
        fail "ADR-002 probe advisory tests FAILED"
    fi
    echo ""
fi

# 5. API key availability (new — verifies auth path for all modules)
echo "── Auth ──"
# 2026-12-12: ask probe.py --key for the DEFAULT provider's key profile (R1:
# one source of truth). The old check hard-coded xiaomimimo -- a key the
# pipeline has not needed since zai became providers.default -- and failed the
# whole smoke test without it.
KEY_RESULT=$(loom_py "$SCRIPT_DIR/ingest/probe.py" --key 2>&1) || true
if echo "$KEY_RESULT" | grep -q "^OK"; then
    pass "API key: $(printf '%s' "$KEY_RESULT" | sed 's/^OK //') available"
else
    fail "Default provider API key unavailable ($KEY_RESULT)"
fi
echo ""

# 6. Pipeline resilience (ADR-003)
echo "── Resilience (ADR-003) ──"

# 6a. Check for orphaned running tasks
STUCK_NOW=$(loom_py -c "
import sqlite3
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute(\"SELECT COUNT(*) FROM ingest_tasks WHERE status='running'\")
print(cur.fetchone()[0])
conn.close()
" 2>/dev/null || echo "ERROR")
if [ "$STUCK_NOW" = "0" ]; then
    pass "No orphaned running tasks"
elif [ "$STUCK_NOW" != "ERROR" ]; then
    fail "$STUCK_NOW orphaned running tasks (pipeline may have died mid-ingest)"
fi

# 6b. Check ingest heartbeat freshness
HB_FILE="$LOOM_ROOT/../TechLoom/logs/ingest-heartbeat.txt"
PENDING_COUNT=$(loom_py -c "
import sqlite3
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute(\"SELECT COUNT(*) FROM ingest_tasks WHERE status='pending'\")
print(cur.fetchone()[0])
conn.close()
" 2>/dev/null || echo "0")

if [ -f "$HB_FILE" ]; then
    HB_AGE=$(loom_py -c "
import time
try:
    with open('$HB_FILE') as f:
        first = f.readline().strip()
    print(int(time.time() - float(first)))
except (ValueError, OSError):
    print(9999)
" 2>/dev/null || echo "ERROR")
    if [ "$HB_AGE" != "ERROR" ]; then
        if [ "$PENDING_COUNT" -eq 0 ]; then
            # No pending tasks = ingest done, stale heartbeat expected
            pass "Ingest heartbeat stale (${HB_AGE}s ago) — no pending tasks, done"
        elif [ "$HB_AGE" -lt 300 ]; then
            pass "Ingest heartbeat fresh (${HB_AGE}s ago)"
        elif [ "$HB_AGE" -lt 600 ]; then
            warn "Ingest heartbeat stale (${HB_AGE}s ago — may be dead)"
        else
            fail "Ingest heartbeat very stale (${HB_AGE}s ago — process likely dead)"
        fi
    fi
else
    # No heartbeat file is OK if no ingest is running
    PID_FILE="$LOOM_ROOT/../TechLoom/logs/ingest.pid"
    if [ -f "$PID_FILE" ]; then
        PID=$(cat "$PID_FILE")
        if ps -p "$PID" > /dev/null 2>&1; then
            warn "Ingest running (PID $PID) but no heartbeat file"
        else
            warn "Stale PID file (PID $PID dead) — watchdog should clean up"
        fi
    fi
fi

# 6c. Check pipeline checkpoint freshness
PIPELINE_AGE=$(loom_py -c "
import sqlite3
conn = sqlite3.connect('$DB')
cur = conn.cursor()
cur.execute(\"SELECT completed_at FROM pipeline_state WHERE status='completed' ORDER BY completed_at DESC LIMIT 1\")
row = cur.fetchone()
if row and row[0]:
    from datetime import datetime
    dt = datetime.strptime(row[0], '%Y-%m-%d %H:%M:%S')
    age_h = (datetime.utcnow() - dt).total_seconds() / 3600
    print(f'{age_h:.1f}')
else:
    print('never')
conn.close()
" 2>/dev/null || echo "ERROR")
if [ "$PIPELINE_AGE" != "ERROR" ] && [ "$PIPELINE_AGE" != "never" ]; then
    AGE_NUM=$(echo "$PIPELINE_AGE" | cut -d. -f1)
    if [ "$AGE_NUM" -lt 24 ]; then
        pass "Pipeline checkpoint fresh (${PIPELINE_AGE}h ago)"
    else
        warn "Pipeline checkpoint stale (${PIPELINE_AGE}h ago)"
    fi
else
    warn "No pipeline checkpoint yet (first run?)"
fi
echo ""

# 7. Structured log health (JSONL audit trail)
echo "── Log Audit ──"
TODAY_JSONL="$JSONL_DIR/pipeline-$(date '+%Y%m%d').jsonl"
if [ -f "$TODAY_JSONL" ]; then
    LINE_COUNT=$(wc -l < "$TODAY_JSONL" | tr -d ' ')
    pass "Today's JSONL log exists ($LINE_COUNT entries)"
    # Verify last 10 lines are valid JSON
    BAD_JSON=$(tail -10 "$TODAY_JSONL" | loom_py -c "
import sys, json
bad = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        json.loads(line)
    except:
        bad += 1
print(bad)
" 2>/dev/null || echo "10")
    if [ "$BAD_JSON" = "0" ]; then
        pass "JSONL entries valid (last 10 lines)"
    else
        fail "JSONL has $BAD_JSON malformed entries in last 10 lines"
    fi
else
    warn "No JSONL log for today (pipeline_logger not integrated yet?)"
fi
# Check log rotation: warn if any log file > 50MB
LARGEST_LOG=$(find "$JSONL_DIR" \( -name '*.log' -o -name '*.jsonl' \) -size +${MAX_SIZE_MB:-50}000k 2>/dev/null | head -1)
if [ -n "$LARGEST_LOG" ]; then
    warn "Log file exceeds 50MB: $LARGEST_LOG (rotation needed)"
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
