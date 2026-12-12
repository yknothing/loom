"""test_smoke_failed_window.py — judge failed tasks on RECENT failures only.

'failed' tasks are PERMANENT failures: R5 keeps them forever and the DLQ never
retries them. Until 2026-12-12 smoke-test.sh compared the ALL-TIME count with a
fixed ceiling (200), so it warned every single day once the table held 317 --
without saying anything about the health of the pipeline (0 failures in the
last 7 days).

What "correct" means (the real block from smoke-test.sh, the real
queue_stats.py, a temp DB and counting pass/warn/fail stubs):
  aged failures only (many old, 0 recent)      -> PASS   (the regression)
  recent failures above smoke.failed_recent_max -> WARN
  failure rate above smoke.failed_pct_max        -> WARN
  the window comes from smoke.failed_window_days
  queue stats unavailable                        -> WARN, never a silent PASS
  non-numeric threshold                          -> FAIL (fail closed)
"""

import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SMOKE_SRC = (SCRIPTS_DIR / "smoke-test.sh").read_text()

_START = SMOKE_SRC.index("# Check for failed tasks growth")
_END = SMOKE_SRC.index("# DLQ recovery must be dry-runnable")
BLOCK = SMOKE_SRC[_START:_END]
assert "failed_recent_max" in BLOCK and "queue_stats.py" in BLOCK, "failed-tasks block moved"


def _make_db(path, failure_ages, done):
    """failed tasks at the given ages (days) + done successful tasks, UTC like the pipeline."""
    stamp = lambda days: (datetime.now(timezone.utc).replace(tzinfo=None)
                          - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE ingest_tasks ("
                 "id INTEGER PRIMARY KEY, status TEXT, created_at TEXT, completed_at TEXT)")
    conn.executemany(
        "INSERT INTO ingest_tasks (status, created_at, completed_at) VALUES (?, ?, ?)",
        [("failed", stamp(d), stamp(d)) for d in failure_ages] + [("done", stamp(0), stamp(0))] * done)
    conn.commit()
    conn.close()


def _run(tmp_path, failure_ages, *, done=20, cfg=None, db_exists=True):
    """Run the real block under the real flags (set -euo pipefail)."""
    cfg = cfg or {}
    db = tmp_path / "queue.db"
    if db_exists:
        _make_db(db, failure_ages, done)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\nFAILURES=0; WARNINGS=0\n"
        'pass() { echo "PASS $1"; }\n'
        'warn() { echo "WARN $1"; WARNINGS=$((WARNINGS + 1)); }\n'
        'fail() { echo "FAIL $1"; FAILURES=$((FAILURES + 1)); }\n'
        # loom_cfg KEY DEFAULT: the configured value when the test sets one, else the default ($2).
        'loom_cfg() {\n'
        '    case "$1" in\n'
        '        smoke.failed_window_days) v="$CFG_WINDOW" ;;\n'
        '        smoke.failed_recent_max)  v="$CFG_RECENT" ;;\n'
        '        smoke.failed_pct_max)     v="$CFG_PCT" ;;\n'
        '        *)                        v="" ;;\n'
        '    esac\n'
        '    if [ -n "$v" ]; then echo "$v"; else echo "$2"; fi\n'
        '}\n'
        # the real queue_stats.py runs; only the interpreter indirection is removed
        'loom_py() { "' + sys.executable + '" "$@"; }\n'
        + 'SCRIPT_DIR="' + str(SCRIPTS_DIR) + '"\n'
        + 'DB="' + str(db) + '"\n'
        + BLOCK
        + '\necho "RESULT failures=$FAILURES warnings=$WARNINGS"\n'
    )
    env = {"PATH": "/usr/bin:/bin", "CFG_WINDOW": cfg.get("window", ""),
           "CFG_RECENT": cfg.get("recent", ""), "CFG_PCT": cfg.get("pct", "")}
    out = subprocess.run(["bash", str(harness)], capture_output=True, text=True, timeout=60, env=env)
    assert out.returncode == 0, "block aborted under set -e:\n" + out.stderr + out.stdout
    return out.stdout


class TestFailedTasksBlock:
    def test_aged_failures_alone_pass(self, tmp_path):
        # The regression: 317 old failures used to warn every day.
        out = _run(tmp_path, [400] * 317 + [8])
        assert "RESULT failures=0 warnings=0" in out
        assert any(l.startswith("PASS") and "0 in 7d" in out for l in out.splitlines())

    def test_recent_failures_above_the_max_warn(self, tmp_path):
        out = _run(tmp_path, [1] * 11)
        assert "RESULT failures=0 warnings=1" in out
        assert "11 in 7d" in out and "failed_recent_max=10" in out

    def test_failure_rate_above_the_max_warns(self, tmp_path):
        # 3 of 8 processed = 38 %: few failures, but a broken rate.
        out = _run(tmp_path, [1] * 3, done=5, cfg={"recent": "100", "pct": "10"})
        assert "RESULT failures=0 warnings=1" in out
        assert "38% of 8 processed" in out and "failed_pct_max=10" in out

    def test_low_recent_count_with_a_normal_rate_passes(self, tmp_path):
        out = _run(tmp_path, [1, 2], done=30)
        assert "RESULT failures=0 warnings=0" in out
        assert "2 in 7d" in out and "6% of 32 processed" in out

    @pytest.mark.parametrize("window, expected", [("7", "PASS"), ("30", "WARN")])
    def test_window_comes_from_config(self, tmp_path, window, expected):
        # one failure 3 days ago, one 20 days ago; recent_max=1
        out = _run(tmp_path, [3, 20], cfg={"window": window, "recent": "1"})
        if expected == "PASS":
            assert "RESULT failures=0 warnings=0" in out and "1 in " + window + "d" in out
        else:
            assert "RESULT failures=0 warnings=1" in out and "2 in " + window + "d" in out

    def test_unavailable_stats_warn_instead_of_passing(self, tmp_path):
        out = _run(tmp_path, [], db_exists=False)
        assert "RESULT failures=0 warnings=1" in out
        assert "queue stats unavailable" in out

    @pytest.mark.parametrize("bad_cfg", [{"recent": "abc"}, {"pct": "abc"}, {"window": "7d"},
                                         {"recent": "-1"}])
    def test_non_numeric_threshold_fails_closed(self, tmp_path, bad_cfg):
        out = _run(tmp_path, [], cfg=bad_cfg)
        assert "RESULT failures=1 warnings=0" in out
        assert "smoke.failed_" in out
