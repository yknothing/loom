"""test_smoke_digest_window.py — the smoke digest check must not fail before the digest is due.

The morning digest is produced in the SGT 09-11 window (schedule-guard.sh). Before that,
"today's digest" legitimately does not exist yet. Until 2026-12-04 the check did
`fail "Today's digest missing"` from SGT 00:00, so any smoke/deploy run between midnight
and the morning run exited 1 — a false alarm that broke `deploy.sh`.

What "correct" means here (the real block from smoke-test.sh, run with a fake clock):
  digest missing, SGT hour <  smoke.digest_due_hour_sgt  → WARN (not due yet)
  digest missing, SGT hour >= smoke.digest_due_hour_sgt  → FAIL
  digest missing, threshold non-numeric                   → FAIL (fail closed)
"""
import subprocess
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SMOKE_SRC = (SCRIPTS_DIR / "smoke-test.sh").read_text()

_BLOCK_START = SMOKE_SRC.index("TODAY=$(date +%Y-%m-%d)")
_BLOCK_END = SMOKE_SRC.index("# ── Semantic check 3: Freshness")
BLOCK = SMOKE_SRC[_BLOCK_START:_BLOCK_END]
assert "Today's digest missing" in BLOCK and "DIGEST_DUE_HOUR" in BLOCK, "digest block moved"


def _run(tmp_path, sgt_hour, due_hour, digest_exists=False):
    """Run the real digest block with a fake clock, a temp wiki and counting stubs."""
    wiki = tmp_path / "wiki"
    (wiki / "daily").mkdir(parents=True)
    if digest_exists:
        (wiki / "daily" / "2099-01-01.md").write_text("# digest\n" + "x" * 600 + "\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    # Fake date: fixed SGT wall-clock so the test never depends on the real time.
    date_shim = bindir / "date"
    date_shim.write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        '  "+%Y-%m-%d") echo 2099-01-01 ;;\n'
        '  "+%H") printf "%02d" "$FAKE_SGT_HOUR" ;;\n'
        '  *) /bin/date "$@" ;;\n'
        "esac\n"
    )
    date_shim.chmod(0o755)
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -uo pipefail\nFAILURES=0; WARNINGS=0\n"
        'pass() { echo "PASS $1"; }\n'
        'fail() { echo "FAIL $1"; FAILURES=$((FAILURES + 1)); }\n'
        'warn() { echo "WARN $1"; WARNINGS=$((WARNINGS + 1)); }\n'
        # loom_cfg KEY DEFAULT: the configured value when set, else the default ($2).
        'loom_cfg() { if [ -n "$DIGEST_DUE_HOUR_CFG" ]; then printf \'%s\\n\' "$DIGEST_DUE_HOUR_CFG"; '
        'else printf \'%s\\n\' "$2"; fi; }\n'
        'loom_py() { echo "$2"; }\n'
        f"PATH='{bindir}':$PATH\n"
        f"WIKI_DIR='{wiki}'\n"
        f"DIGEST_DUE_HOUR_CFG='{due_hour}'\n"
        + BLOCK
        + '\necho "RESULT failures=$FAILURES warnings=$WARNINGS"\n'
    )
    out = subprocess.run(
        ["bash", str(harness)], capture_output=True, text=True, timeout=60,
        env={"PATH": f"{bindir}:/usr/bin:/bin", "FAKE_SGT_HOUR": str(sgt_hour)},
    )
    assert out.returncode == 0, out.stderr + out.stdout
    return out.stdout


@pytest.mark.parametrize("hour", [0, 3, 8, 11])
def test_missing_digest_before_due_hour_is_a_warning(tmp_path, hour):
    out = _run(tmp_path, sgt_hour=hour, due_hour="12")
    assert "FAIL" not in out, out
    assert "digest not due yet" in out
    assert "RESULT failures=0 warnings=1" in out


@pytest.mark.parametrize("hour", [12, 15, 23])
def test_missing_digest_at_or_after_due_hour_fails(tmp_path, hour):
    out = _run(tmp_path, sgt_hour=hour, due_hour="12")
    assert "FAIL Today's digest missing" in out, out
    assert "RESULT failures=1" in out


def test_invalid_threshold_fails_closed(tmp_path):
    """A non-numeric threshold is never trusted: a missing digest is a failure again."""
    out = _run(tmp_path, sgt_hour=1, due_hour="noon")
    assert "FAIL Today's digest missing" in out, out
    assert "RESULT failures=1" in out


def test_present_digest_is_never_reported_missing(tmp_path):
    out = _run(tmp_path, sgt_hour=5, due_hour="12", digest_exists=True)
    assert "PASS Today's digest exists" in out, out
    assert "missing" not in out and "not due yet" not in out
