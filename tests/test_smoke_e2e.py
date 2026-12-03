"""
test_smoke_e2e.py — Unit 5: the smoke-test e2e check maps each outcome correctly.

  file present + valid         → pass
  file present + invalid/failed→ fail
  file absent                  → warn (not fail: today's run may not have happened)
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import e2e_check  # noqa: E402

# The exact block from smoke-test.sh, run under the same functions it defines.
SMOKE_SRC = (SCRIPTS_DIR / "smoke-test.sh").read_text()
BLOCK_START = SMOKE_SRC.index('echo "── E2E Evidence ──"')
BLOCK_END = SMOKE_SRC.index('# 4. Provider probe')
E2E_BLOCK = SMOKE_SRC[BLOCK_START:BLOCK_END]


def _valid():
    return {"run_id": "r", "started_at": "s", "finished_at": "f",
            "fetch": {"ok": True, "counts": {}, "duration_ms": 1},
            "ingest": {"ok": True, "counts": {}, "duration_ms": 1},
            "digest": {"ok": True, "counts": {}, "duration_ms": 1},
            "push": {"ok": False, "counts": {}, "duration_ms": 1, "error": "degraded"}}


def _run_smoke_block(tmp_path, doc, python_bin):
    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)
    f = log_dir / f"e2e-{__import__('datetime').date.today().strftime('%Y%m%d')}.json"
    if doc is not None:
        f.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -uo pipefail\nFAILURES=0; WARNINGS=0\n"
        "pass() { echo \"PASS $1\"; }\nfail() { echo \"FAIL $1\"; }\nwarn() { echo \"WARN $1\"; }\n"
        f"loom_py() {{ {python_bin} \"$@\"; }}\n"
        f"SCRIPT_DIR='{SCRIPTS_DIR}'\nJSONL_DIR='{log_dir}'\n"
        + E2E_BLOCK
        + "\necho \"RESULT failures=$FAILURES warnings=$WARNINGS\"\n")
    out = subprocess.run(["bash", str(harness)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout


@pytest.fixture
def python_bin():
    return sys.executable


class TestChecker:
    def test_valid_file_is_ok(self, tmp_path):
        f = tmp_path / "e2e.json"
        f.write_text(json.dumps(_valid()))
        assert e2e_check.check(f) == (0, "ok")

    def test_absent_file_is_a_distinct_code_from_invalid(self, tmp_path):
        assert e2e_check.check(tmp_path / "nope.json")[0] == 2

    @pytest.mark.parametrize("doc,detail", [
        ("{not json", "unparseable"),
        (json.dumps({"fetch": {"ok": True}}), "missing keys: ingest,digest"),
        (json.dumps({**_valid(), "ingest": {"ok": "yes"}}), "ok is not bool for: ingest"),
    ])
    def test_malformed_evidence_is_invalid(self, tmp_path, doc, detail):
        f = tmp_path / "e2e.json"
        f.write_text(doc)
        rc, why = e2e_check.check(f)
        assert rc == 1 and detail in why

    def test_a_failed_step_is_valid_evidence_and_is_named(self, tmp_path):
        """ok=false is information the artifact carries, not a malformed artifact.
        The smoke check validates shape; it must not re-judge the run's outcome."""
        doc = _valid()
        doc["digest"]["ok"] = False
        f = tmp_path / "e2e.json"
        f.write_text(json.dumps(doc))
        rc, why = e2e_check.check(f)
        assert rc == 0 and "digest" in why

class TestSmokeMapping:
    def test_present_and_valid_passes(self, tmp_path, python_bin):
        out = _run_smoke_block(tmp_path, _valid(), python_bin)
        assert "PASS e2e today" in out and "FAIL" not in out and "WARN" not in out

    def test_absent_warns_and_does_not_fail(self, tmp_path, python_bin):
        out = _run_smoke_block(tmp_path, None, python_bin)
        assert "WARN e2e today" in out and "FAIL" not in out

    def test_malformed_fails(self, tmp_path, python_bin):
        out = _run_smoke_block(tmp_path, "{broken", python_bin)
        assert "FAIL e2e today INVALID" in out and "WARN" not in out

    def test_block_is_wired_into_the_real_smoke_script(self):
        assert "e2e_check.py" in SMOKE_SRC and SMOKE_SRC.index("E2E Evidence") < SMOKE_SRC.index("Provider probe")
