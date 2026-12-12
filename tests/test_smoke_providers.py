"""test_smoke_providers.py — the smoke test must check the DEFAULT provider.

smoke-test.sh ran 'probe.py mimo' and checked the xiaomimimo key long after zai
became providers.default: a daily warning about a provider nobody used, and a
hard FAIL of the whole smoke test when a key the pipeline never needs was
missing.

What "correct" means (the real blocks from smoke-test.sh with a recording
loom_py stub; the Python side is tested in test_probe_default.py):
  - the probe is started with NO provider argument (probe.py resolves
    providers.default itself -- single source of truth);
  - the key check asks probe.py --key;
  - probe not OK -> WARN (advisory per ADR-002), key missing -> FAIL
    (without that key the pipeline could not run at all).
"""

import subprocess
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SMOKE_SRC = (SCRIPTS_DIR / "smoke-test.sh").read_text()


def _block(start, end):
    return SMOKE_SRC[SMOKE_SRC.index(start):SMOKE_SRC.index(end)]


PROBE_BLOCK = _block("# 4. Provider probe", "# 4b. Probe advisory mode")
AUTH_BLOCK = _block("# 5. API key availability", "# 6. Pipeline resilience")
PROBE_SCRIPT = str(SCRIPTS_DIR / "ingest" / "probe.py")


def _run(tmp_path, block, loom_py_prints):
    """Run one real block with counting stubs and a loom_py that records its arguments."""
    recorded = tmp_path / "loom_py.args"
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\nFAILURES=0; WARNINGS=0\n"
        'pass() { echo "PASS $1"; }\n'
        'warn() { echo "WARN $1"; WARNINGS=$((WARNINGS + 1)); }\n'
        'fail() { echo "FAIL $1"; FAILURES=$((FAILURES + 1)); }\n'
        + 'SCRIPT_DIR="' + str(SCRIPTS_DIR) + '"\n'
        + 'loom_py() { printf "%s\\n" "$*" >> "' + str(recorded) + '"; printf "%s\\n" "'
        + loom_py_prints + '"; }\n'
        + block
        + '\necho "RESULT failures=$FAILURES warnings=$WARNINGS"\n'
    )
    out = subprocess.run(["bash", str(harness)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, "block aborted under set -e:\n" + out.stderr + out.stdout
    args = recorded.read_text().splitlines() if recorded.exists() else []
    return out.stdout, args


class TestProbeBlock:
    def test_probe_is_started_without_a_provider_argument(self, tmp_path):
        out, args = _run(tmp_path, PROBE_BLOCK, "OK zai 200 12ms")
        assert args == [PROBE_SCRIPT]
        assert "PASS Default provider: OK zai 200 12ms" in out
        assert "mimo" not in out.lower()

    def test_probe_failure_is_a_warning_not_a_blocker(self, tmp_path):
        out, _ = _run(tmp_path, PROBE_BLOCK, "FAIL zai URLError: connection reset")
        assert "RESULT failures=0 warnings=1" in out
        assert "Default provider probe: FAIL zai" in out and "advisory" in out


class TestAuthBlock:
    def test_key_check_asks_probe_for_the_default_provider(self, tmp_path):
        out, args = _run(tmp_path, AUTH_BLOCK, "OK zai:zai")
        assert args == [PROBE_SCRIPT + " --key"]
        assert "PASS API key: zai:zai available" in out
        assert "RESULT failures=0 warnings=0" in out

    def test_missing_key_fails_the_smoke_test(self, tmp_path):
        out, _ = _run(tmp_path, AUTH_BLOCK, "FAIL zai:no API key for profile zai")
        assert "FAIL zai:no API key for profile zai" in out
        assert "RESULT failures=1 warnings=0" in out
