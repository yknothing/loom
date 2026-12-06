"""Unit 4 - single-instance lock unification + stale-lock policy.

Every test runs on a tmp_path lock with the host process scan stubbed, so no
test reads, writes or kills anything on the real host.
"""

import json
import sqlite3
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
LOOM_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pipeline_runner as pr  # noqa: E402
import runner_lock as rl  # noqa: E402


def _dead_pid():
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


@pytest.fixture
def runner_lock(tmp_path, monkeypatch):
    path = tmp_path / "runner.lock"
    monkeypatch.setattr(pr, "SMART_RUNNER_LOCK", path)
    monkeypatch.setattr(pr, "_foreign_parallel_runner_alive", lambda: False)
    return path


def _lock_cli(lock, *args, timeout=30):
    env = dict(os.environ)
    env["LOOM_RUNNER_LOCK"] = str(lock)
    env["LOOM_LOG_DIR"] = str(lock.parent / "logs")
    for k in ("OPENCLAW_SESSION_ID", "OPENCLAW_AGENT_ID", "DAEMON_REQUIRED"):
        env.pop(k, None)
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "pipeline_runner.py"), *args],
        capture_output=True, text=True, timeout=timeout, cwd=str(LOOM_ROOT), env=env)

class TestLockPolicy:
    """Policy primitives of runner_lock: file logic only, no host probing."""

    def test_absent_is_free(self, runner_lock):
        assert rl.read_lock(runner_lock) is None
        assert rl.classify(runner_lock) == rl.FREE

    def test_lock_records_pid_and_start_time(self, runner_lock):
        t0 = time.time()
        assert rl.acquire(runner_lock) is True
        info = rl.read_lock(runner_lock)
        assert info.pid == os.getpid()
        assert t0 - 1 <= info.started_at <= time.time() + 1

    def test_live_owner_refused_and_untouched(self, runner_lock):
        runner_lock.write_text("%d\n%f\n" % (os.getpid(), time.time()))
        before = runner_lock.read_text()
        assert rl.acquire(runner_lock) is False
        assert runner_lock.read_text() == before

    def test_stale_dead_and_old_is_cleared_with_warning_event(self, runner_lock, monkeypatch):
        dead, started = _dead_pid(), time.time() - 3 * 3600
        runner_lock.write_text("%d\n%f\n" % (dead, started))
        events = []
        monkeypatch.setattr(rl, "_emit", lambda name, **f: events.append((name, f)))
        assert rl.acquire(runner_lock) is True
        cleared = [f for n, f in events if n == "runner_lock_stale_cleared"]
        assert len(cleared) == 1
        assert cleared[0]["level"] == "WARNING"
        assert cleared[0]["pid"] == dead and cleared[0]["lock"] == str(runner_lock)
        assert cleared[0]["age_minutes"] > 100
        assert rl.read_lock(runner_lock).pid == os.getpid()

    def test_dead_but_recent_is_held_not_cleared(self, runner_lock):
        runner_lock.write_text("%d\n%f\n" % (_dead_pid(), time.time() - 60))
        assert rl.acquire(runner_lock) is False
        assert runner_lock.exists()

    def test_dead_bare_pid_is_stale(self, runner_lock):
        runner_lock.write_text(str(_dead_pid()))
        assert rl.classify(runner_lock) == rl.STALE

    def test_garbage_is_stale(self, runner_lock):
        runner_lock.write_text("garbage")
        assert rl.classify(runner_lock) == rl.STALE

    def test_threshold_comes_from_config(self, runner_lock, monkeypatch):
        runner_lock.write_text("%d\n%f\n" % (_dead_pid(), time.time() - 600))
        monkeypatch.setattr(rl, "stale_after_seconds", lambda: 300)
        assert rl.classify(runner_lock) == rl.STALE
        monkeypatch.setattr(rl, "stale_after_seconds", lambda: 3600)
        assert rl.classify(runner_lock) == rl.HELD_RECENT

    def test_release_removes_only_own_lock(self, runner_lock):
        rl.acquire(runner_lock)
        assert rl.release(runner_lock) is True
        assert not runner_lock.exists()
        runner_lock.write_text("%d\n%f\n" % (os.getpid(), time.time()))
        assert rl.release(runner_lock, owner=-1) is False
        assert runner_lock.exists()

def _pipeline_env(lock, monkeypatch):
    d = lock.parent
    db = d / "task-queue.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE IF NOT EXISTS ingest_tasks (id INTEGER PRIMARY KEY, "
                 "filepath TEXT, status TEXT, started_at TEXT, completed_at TEXT)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(pr, "DB_PATH", db)
    monkeypatch.setattr(pr, "PID_FILE", d / "pipeline.pid")
    monkeypatch.setattr(pr, "DAEMON_PID_FILE", d / "daemon.pid")
    monkeypatch.setattr(pr, "LOG_DIR", d)
    monkeypatch.setattr(pr, "PIPELINE_LOG", d / "pipeline.log")
    monkeypatch.setenv("LOOM_LOG_DIR", str(d))
    # step_push (unit 5) reads the real wiki dir if we do not isolate it: on a day
    # with a real daily digest it would try to notify. WIKI_DIR → scratch, and
    # step_push stubbed like every other step (defense in depth).
    (d / "wiki" / "daily").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pr, "WIKI_DIR", d / "wiki")
    monkeypatch.setattr(pr, "step_push", lambda *a, **k: {"ok": True, "skipped": True, "counts": {}, "duration_ms": 0, "error": None})
    monkeypatch.setattr(pr, "_advance_digest_state", lambda reason="": None)
    monkeypatch.setattr(pr, "_apply_no_proxy_hosts", lambda h: None)
    monkeypatch.setattr(pr, "_load_network_config", lambda: {})
    monkeypatch.setattr(pr, "_shutdown_requested", False)
    monkeypatch.setattr(pr, "_active_children", [])
    monkeypatch.setattr(pr, "step_enqueue", lambda: {"pending": 0, "done": 0, "failed": 0, "total": 0})
    monkeypatch.setattr(pr, "step_ingest", lambda p: {"done": 0, "failed": 0, "remaining": 0})
    monkeypatch.setattr(pr, "step_sync_vault", lambda: True)
    monkeypatch.setattr(pr, "step_digest", lambda *a, **k: True)
    monkeypatch.setattr(pr, "_count_status", lambda s: 0)
    monkeypatch.setattr(pr, "_ensure_pipeline_state_table", lambda: None)
    monkeypatch.setattr(pr, "_reset_stale_pipeline_state", lambda: None)


class TestPipelineRunnerLock:
    """pipeline_runner checks the authoritative lock before fetch."""

    def test_second_instance_exits_nonzero_with_already_running(self, runner_lock):
        live = subprocess.Popen(["sleep", "30"])
        try:
            runner_lock.write_text("%d\n%f\n" % (live.pid, time.time()))
            t0 = time.monotonic()
            out = _lock_cli(runner_lock, "--allow-foreground")
            elapsed = time.monotonic() - t0
            assert elapsed < 5, "second instance took %.1fs" % elapsed
            assert out.returncode != 0
            assert "already running" in out.stdout + out.stderr
            assert "Step 1/5" not in out.stdout + out.stderr
        finally:
            live.kill()
            live.wait()

    def test_stale_lock_cleared_and_run_continues(self, runner_lock, monkeypatch):
        runner_lock.write_text("%d\n%f\n" % (_dead_pid(), time.time() - 3 * 3600))
        _pipeline_env(runner_lock, monkeypatch)
        ran = []
        monkeypatch.setattr(pr, "step_fetch_rss", lambda: ran.append("fetch") or True)
        rc = pr.run_pipeline()
        assert ran == ["fetch"], "a stale lock must not stop the run"
        assert rc == 0
        assert not runner_lock.exists()

    def test_live_lock_stops_pipeline_before_fetch(self, runner_lock, monkeypatch):
        live = subprocess.Popen(["sleep", "30"])
        try:
            runner_lock.write_text("%d\n%f\n" % (live.pid, time.time()))
            _pipeline_env(runner_lock, monkeypatch)
            ran = []
            monkeypatch.setattr(pr, "step_fetch_rss", lambda: ran.append("fetch") or True)
            rc = pr.run_pipeline()
            assert ran == [], "fetch must not run while another runner holds the lock"
            assert rc != 0
            assert rl.read_lock(runner_lock).pid == live.pid
        finally:
            live.kill()
            live.wait()

    def test_smart_runner_probe_follows_the_lock(self, runner_lock):
        live = subprocess.Popen(["sleep", "30"])
        try:
            runner_lock.write_text("%d\n%f\n" % (live.pid, time.time()))
            assert pr._smart_runner_alive() is True
        finally:
            live.kill()
            live.wait()
        runner_lock.write_text("%d\n%f\n" % (_dead_pid(), time.time() - 3 * 3600))
        assert pr._smart_runner_alive() is False

class TestLockStatus:
    """--status shows the runner that holds the authoritative lock."""

    def _status(self, runner_lock, monkeypatch):
        monkeypatch.setattr(pr, "DAEMON_PID_FILE", runner_lock.parent / "nope.pid")
        monkeypatch.setattr(pr, "DAEMON_LOG_FILE", runner_lock.parent / "nope.log")
        monkeypatch.setattr(pr, "DB_PATH", runner_lock.parent / "fake.db")
        return json.loads(pr._status_json())

    def test_live_runner_is_shown(self, runner_lock, monkeypatch):
        live = subprocess.Popen(["sleep", "30"])
        try:
            runner_lock.write_text("%d\n%f\n" % (live.pid, time.time()))
            st = self._status(runner_lock, monkeypatch)
            assert st["runner"]["alive"] is True
            assert st["runner"]["pid"] == live.pid
            assert st["runner"]["age_seconds"] < 30
            assert "runner" in st["summary"] and "alive" in st["summary"]
        finally:
            live.kill()
            live.wait()

    def test_no_runner_is_explicit(self, runner_lock, monkeypatch):
        st = self._status(runner_lock, monkeypatch)
        assert st["runner"] == {"alive": False, "state": "free"}
        assert "runner=free" in st["summary"]
        out = _lock_cli(runner_lock, "--status")
        assert out.returncode == 0
        assert json.loads(out.stdout)["runner"]["state"] == "free"


class TestShellLock:
    """smart_runner.sh / lib_config.sh use the same lock path and format."""

    def test_shell_lock_path_matches_python(self):
        from ingest.config import runner_lock_path
        r = subprocess.run(
            ["bash", "-c", "source " + str(SCRIPTS_DIR / "lib_config.sh") + "; loom_runner_lock_path"],
            capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == str(runner_lock_path())

    def test_smart_runner_refuses_live_lock(self, runner_lock):
        live = subprocess.Popen(["sleep", "30"])
        try:
            runner_lock.write_text("%d\n%f\n" % (live.pid, time.time()))
            env = dict(os.environ, LOOM_RUNNER_LOCK=str(runner_lock))
            out = subprocess.run(["bash", str(SCRIPTS_DIR / "ingest" / "smart_runner.sh")],
                                 capture_output=True, text=True, timeout=60,
                                 stdin=subprocess.DEVNULL, env=env)
            assert out.returncode == 0, out.stderr
            assert "already running" in out.stdout + out.stderr
            assert runner_lock.read_text().startswith(str(live.pid))
        finally:
            live.kill()
            live.wait()

    def test_subordinate_runner_inherits_lock_without_touching_it(self, runner_lock):
        """smart_runner.sh started by the lock owner runs under that ownership."""
        runner_lock.write_text("%d\n%f\n" % (os.getppid(), time.time()))
        env = dict(os.environ, LOOM_RUNNER_LOCK=str(runner_lock),
                   LOOM_LOCK_OWNER_PID=str(os.getppid()), LOOM_DB_OVERRIDE="____missing____")
        before = runner_lock.read_text()
        out = subprocess.run(["bash", str(SCRIPTS_DIR / "ingest" / "smart_runner.sh")],
                             capture_output=True, text=True, timeout=120,
                             stdin=subprocess.DEVNULL, env=env)
        assert "already running" not in out.stdout + out.stderr, \
            "a child of the lock owner must not be refused by its own parent"
        assert runner_lock.read_text() == before, "the child must not rewrite or release the lock"

    def test_smart_runner_records_start_time_and_releases(self, runner_lock):
        db = runner_lock.parent / "empty.db"
        env = dict(os.environ, LOOM_RUNNER_LOCK=str(runner_lock), LOOM_DB_OVERRIDE=str(db))
        mk = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('CREATE TABLE IF NOT EXISTS "
               "ingest_tasks(id INTEGER PRIMARY KEY, filepath TEXT, status TEXT, started_at TEXT, completed_at TEXT)'); "
               "c.commit()")
        subprocess.run([sys.executable, "-c", mk, str(db)], check=True, timeout=60)
        out = subprocess.run(["bash", str(SCRIPTS_DIR / "ingest" / "smart_runner.sh")],
                             capture_output=True, text=True, timeout=120,
                             stdin=subprocess.DEVNULL, env=env)
        assert out.returncode == 0, out.stderr
        assert "All tasks complete" in out.stdout + out.stderr
        assert not runner_lock.exists()

