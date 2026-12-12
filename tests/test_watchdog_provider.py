"""watchdog-ingest.sh must restart ingest on the provider the config names.

Until 2026-12-12 the restart command passed a hardcoded "--provider mimo" long
after zai became providers.default: a watchdog restart would have switched the
pipeline to another provider (and another key) without anyone asking.

What "correct" means (the real script, end to end, in a temp LOOM_ROOT whose
pipeline.python_bin is a fake interpreter that records what it is asked to run):
  - providers.default set      -> the restart command carries --provider <that name>
  - providers.default missing  -> exit 1, says why, and nothing is restarted
"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
WATCHDOG = SCRIPTS_DIR / "watchdog-ingest.sh"

# Fake pipeline interpreter: records every invocation, runs config/DB snippets
# for real, and only pretends to start parallel_runner.
FAKE_PYTHON = """#!/bin/bash
printf '%s\\n' "$*" >> "$LOOM_TEST_CAPTURE"
case "$1" in
    -u) exit 0 ;;
    *) exec "$LOOM_TEST_PYTHON" "$@" ;;
esac
"""


def _world(tmp_path, default_provider):
    root = tmp_path / "root"
    (root / "config").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "scripts" / "lib_read_config_key.py").write_bytes(
        (SCRIPTS_DIR / "lib_read_config_key.py").read_bytes())
    logs = tmp_path / "logs"
    logs.mkdir()
    db = tmp_path / "queue.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE ingest_tasks (id INTEGER PRIMARY KEY, status TEXT, started_at TEXT)")
    conn.execute("INSERT INTO ingest_tasks (status) VALUES ('pending')")   # work waiting
    conn.commit()
    conn.close()
    wrapper = tmp_path / "fake-python"
    wrapper.write_text(FAKE_PYTHON)
    wrapper.chmod(0o755)
    lines = ["db_path: " + str(db), "logging:", "  log_dir: " + str(logs),
             "pipeline:", "  python_bin: " + str(wrapper),
             "  lock_file: " + str(tmp_path / "no-such.lock")]
    if default_provider is not None:
        lines += ["providers:", "  default: " + default_provider]
    (root / "config" / "loom.yml").write_text("\n".join(lines) + "\n")
    return root, tmp_path / "capture"


def _run(tmp_path, root, capture):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "LOOM_ROOT": str(root),
           "LOOM_TEST_CAPTURE": str(capture), "LOOM_TEST_PYTHON": sys.executable}
    return subprocess.run(["bash", str(WATCHDOG)], capture_output=True, text=True,
                          timeout=60, env=env)


def _restart_commands(capture):
    if not capture.exists():
        return []
    return [line for line in capture.read_text().splitlines() if "parallel_runner" in line]


def test_restart_uses_the_configured_default_provider(tmp_path):
    root, capture = _world(tmp_path, "sensenova")
    out = _run(tmp_path, root, capture)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "RESTARTED" in out.stdout, out.stdout
    restarts = _restart_commands(capture)
    assert len(restarts) == 1, capture.read_text()
    assert " --provider sensenova " in restarts[0] + " "
    assert "mimo" not in capture.read_text()


def test_missing_default_provider_refuses_to_guess(tmp_path):
    root, capture = _world(tmp_path, None)
    out = _run(tmp_path, root, capture)
    assert out.returncode == 1
    assert "providers.default" in out.stdout + out.stderr
    assert _restart_commands(capture) == []


def test_orphaned_running_tasks_are_reset_before_the_restart(tmp_path):
    """State recovery must actually run: it is what makes stuck work processable.

    Commit 98da618 put double-quoted Python strings inside the bash "-c" blocks;
    bash strips those quotes, so both DB snippets died with a NameError and under
    set -e the watchdog exited right here -- before it could ever restart.
    """
    root, capture = _world(tmp_path, "zai")
    db = tmp_path / "queue.db"
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO ingest_tasks (status, started_at) "
                 "VALUES ('running', '2026-12-10 00:00:00')")
    conn.commit()
    conn.close()
    out = _run(tmp_path, root, capture)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "RESET: 1 orphaned running task" in out.stdout, out.stdout
    conn = sqlite3.connect(db)
    statuses = [row[0] for row in conn.execute("SELECT status FROM ingest_tasks ORDER BY id")]
    conn.close()
    assert statuses == ["pending", "pending"]
