#!/bin/bash
# guard.sh — Defensive scanner for known failure modes
# Run before every commit and as pipeline Step 0 pre-flight QA.
# Exit 0 = clean, exit 1 = violations found.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOOM_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$LOOM_ROOT"

VIOLATIONS=0
RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

check() {
    local desc="$1"
    local pattern="$2"
    local files="${3:-scripts/}"
    local result
    # Exclude comments, guard.sh itself, and .githooks/
    result=$(grep -rn "$pattern" $files 2>/dev/null \
        | grep -v '.git/' \
        | grep -v '__pycache__' \
        | grep -v '.githooks/' \
        | grep -v 'scripts/guard.sh' \
        | grep -v '^[^:]*:[0-9]*:[[:space:]]*#' \
        | grep -v '^[^:]*:[0-9]*:[[:space:]]*//' \
        || true)
    if [ -n "$result" ]; then
        echo -e "${RED}❌ $desc${NC}"
        echo "$result"
        echo ""
        VIOLATIONS=$((VIOLATIONS + 1))
    else
        echo -e "${GREEN}✅ $desc${NC}"
    fi
}

echo "🛡️  Guard — Scanning for known failure modes..."
echo ""

# ── Rule 1: No ProxyHandler({}) — Mimo MUST use system proxy ──
check "R1: No ProxyHandler({}) (Mimo requires system proxy)" \
      'ProxyHandler\(\s*\{\s*\}' \
      'scripts/'

# ── Rule 2: Mimo max_tokens ≤ 16384 ──
check "R2: Mimo max_tokens ≤ 16384" \
      'max_tokens.*1[3-9][0-9]{3}|max_tokens.*[2-9][0-9]{4}' \
      'scripts/ingest/'

# ── Rule 3: No hardcoded proxy port ──
check "R3: No hardcoded proxy port (use config or env)" \
      '127\.0\.0\.1:(10792|7897|1080|8080|3128)' \
      'scripts/'

# ── Rule 4: No hardcoded auth paths (except providers.py — single source of truth) ──
# Only check for actual path usage (not comments/docs)
check "R4: No hardcoded auth paths outside providers.py" \
      'Path.*auth-profiles|auth-profiles.*Path|pathlib.*auth-profiles|open.*auth-profiles' \
      'scripts/ingest/reflector.py scripts/ingest/worker.py scripts/ingest/smart_runner.sh'

# ── Rule 5: No NO_PROXY=* in production code ──
check "R5: No NO_PROXY bypass in production scripts" \
      'NO_PROXY[[:space:]]*=[[:space:]]*\*' \
      'scripts/'

# ── Rule 6: No mock/debug flags in production ──
check "R6: No mock/debug bypass in production code" \
      'if.*DEBUG|if.*MOCK|if.*TEST_MODE|if.*DRY_RUN.*return' \
      'scripts/ingest/'

# ── Rule 7: Core Python modules importable (from loom root) ──
echo -n "🔍 R7: Core Python modules importable... "
FAILED_IMPORTS=""
cd "$LOOM_ROOT"
# Only check modules that are actually imported by the pipeline.
# R7/P4: use the configured interpreter (pipeline.python_bin) — bare python3 may be
# 3.9 and unable to run `str | Path` annotations. Also assert yaml + feedparser import.
. "$LOOM_ROOT/scripts/lib_config.sh"
for dep in yaml feedparser; do
    if ! loom_py -c "import $dep" 2>/dev/null; then
        FAILED_IMPORTS="$FAILED_IMPORTS $dep"
    fi
done
for mod in scripts.ingest.worker scripts.ingest.reflector scripts.ingest.providers scripts.ingest.prompts scripts.ingest.validator scripts.ingest.probe scripts.curator; do
    if ! loom_py -c "import $mod" 2>/dev/null; then
        FAILED_IMPORTS="$FAILED_IMPORTS $mod"
    fi
done
if [ -z "$FAILED_IMPORTS" ]; then
    echo -e "${GREEN}✅${NC}"
else
    echo -e "${RED}❌ Failed: $FAILED_IMPORTS${NC}"
    VIOLATIONS=$((VIOLATIONS + 1))
fi

# ── Rule 8: No uncommitted changes (when run as pre-commit) ──
if [ "${PRE_COMMIT:-0}" = "1" ]; then
    echo -n "🔍 R8: No unstaged changes... "
    if git diff --cached --quiet 2>/dev/null; then
        echo -e "${GREEN}✅${NC}"
    else
        echo -e "${RED}❌ Uncommitted changes detected${NC}"
        git diff --cached --stat
        VIOLATIONS=$((VIOLATIONS + 1))
    fi
fi

# ── Rule 9: Shell script syntax check ──
echo -n "🔍 R9: Shell script syntax... "
SHELL_ERRORS=""
for shfile in scripts/*.sh scripts/ingest/*.sh; do
    if [ -f "$shfile" ]; then
        if ! bash -n "$shfile" 2>/dev/null; then
            SHELL_ERRORS="$SHELL_ERRORS $shfile"
        fi
    fi
done
if [ -z "$SHELL_ERRORS" ]; then
    echo -e "${GREEN}✅${NC}"
else
    echo -e "${RED}❌ Failed: $SHELL_ERRORS${NC}"
    VIOLATIONS=$((VIOLATIONS + 1))
fi

# ── Rule 10: Prevent prompt rationalization anti-patterns ──
# These phrases turn deterministic output specs into "optional" suggestions,
# giving LLMs permission to return fewer results than required.
# See ADR-004: docs/adr/004-rationalization-anti-pattern.md
# Note: inline (not using check()) because the pattern needs grep -E for alternation.
prompt_files="scripts/curator.py scripts/ingest/prompts.py"
prompt_bad=$(grep -rnE '(宁缺毋滥|可以少选|可以省略|可以跳过|if.possible|if.available|preferably|ideally|视情况|酌情)' $prompt_files 2>/dev/null \
    | grep -v '.git/' \
    | grep -v '^[^:]*:[0-9]*:[[:space:]]*#' \
    || true)
if [ -n "$prompt_bad" ]; then
    echo -e "${RED}❌ R10: Prompt anti-pattern: rationalization language found${NC}"
    echo "$prompt_bad"
    echo "   Replace with '必须选满 N 篇' or equivalent hard constraint."
    echo "   See: docs/adr/004-rationalization-anti-pattern.md"
    echo ""
    VIOLATIONS=$((VIOLATIONS + 1))
else
    echo -e "${GREEN}✅ R10: No prompt rationalization patterns${NC}"
fi

echo ""
if [ "$VIOLATIONS" -eq 0 ]; then
    echo -e "${GREEN}🛡️  All guards passed ($VIOLATIONS violations)${NC}"
    exit 0
else
    echo -e "${RED}🛡️  Guard failed: $VIOLATIONS violation(s) found${NC}"
    echo "   Fix violations before committing or running pipeline."
    exit 1
fi
