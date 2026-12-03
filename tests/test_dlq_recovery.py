"""Behavioural tests for DLQ recovery: retry_dlq.py policy and the cron line.

What "correct" means here:
  - --dry-run opens the DB read-only: byte-identical file, exit 0, prints a
    DLQ_DRY_RUN stats line whose counts equal the DB classification.
  - PERMANENT (any case) is never retried and never archived by a retry run;
    it only appears in the --report risk report.
  - transient/recoverable are reset to pending with dlq_round+1; once
    dlq_round >= 3 they are archived (status rejected).
  - The cron line (managed-loom-dlq) merges, is idempotent, is removed when
    dlq.enabled=false, and yields (exit 0) when a runner is alive.

crontab writes hang inside the agent exec sandbox, so the tests put a
file-backed fake crontab first on PATH — the real crontab is never touched.
"""

import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
LOOM_ROOT = SCRIPTS_DIR.parent
RETRY = SCRIPTS_DIR / "ingest" / "retry_dlq.py"
INSTALLER = SCRIPTS_DIR / "install-dlq.sh"
GUARD_INSTALLER = SCRIPTS_DIR / "install-schedule-guard.sh"
DLQ_CRON = SCRIPTS_DIR / "dlq-cron.sh"
TAG = "managed-loom-dlq"
GUARD_TAG = "managed-loom-schedule-guard"


# ── retry_dlq.py policy ─────────────────────────────────────────

def _mkdb(path: Path):
    from ingest.task_queue import TaskQueue
    TaskQueue(path).close()


def _seed(path: Path, rows):
    """rows: list of (filepath, error_type, dlq_round). All are inserted as failed."""
    conn = sqlite3.connect(path)
    for fp, etype, rnd in rows:
        conn.execute(
            "INSERT INTO ingest_tasks (filepath, status, error_type, error_message, dlq_round) "
            "VALUES (?, 'failed', ?, ?, ?)", (fp, etype, "err-" + etype, rnd))
    conn.commit()
    conn.close()


def _run(args, db: Path):
    env = dict(os.environ, LOOM_DB_OVERRIDE=str(db))
    return subprocess.run([sys.executable, str(RETRY), *args], capture_output=True,
                          text=True, timeout=90, env=env)


def _status(path: Path):
    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT filepath, status, dlq_round, error_type FROM ingest_tasks ORDER BY id").fetchall()
    conn.close()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


@pytest.fixture
def dlq_db(tmp_path):
    db = tmp_path / "task-queue.db"
    _mkdb(db)
    return db


SEED = [
    ("a.md", "permanent", 0),
    ("b.md", "PERMANENT", 0),
    ("c.md", "transient", 0),
    ("d.md", "recoverable", 2),
    ("e.md", "transient", 3),
    ("f.md", "recoverable", 5),
    ("g.md", "unclassified", 0),
]


def test_dry_run_writes_nothing_and_prints_stats(dlq_db):
    _seed(dlq_db, SEED)
    before = dlq_db.read_bytes()
    r = _run(["--dry-run"], dlq_db)
    assert r.returncode == 0, r.stderr
    assert dlq_db.read_bytes() == before, "--dry-run must leave the DB byte-identical"
    line = [l for l in r.stdout.splitlines() if l.startswith("DLQ_DRY_RUN ")]
    assert len(line) == 1, r.stdout
    assert "total_failed=7" in line[0]
    assert "retried=3" in line[0], "transient r0, recoverable r2, unclassified r0"
    assert "archived=2" in line[0], "transient r3 and recoverable r5 exhausted"
    assert "permanent=2" in line[0], "PERMANENT must be counted case-insensitively"
    assert _status(dlq_db)["a.md"][0] == "failed"


def test_real_run_respects_permanent_and_archives_exhausted(dlq_db):
    _seed(dlq_db, SEED)
    r = _run([], dlq_db)
    assert r.returncode == 0, r.stderr
    st = _status(dlq_db)
    assert st["a.md"] == ("failed", 0, "permanent"), "permanent must stay failed, untouched"
    assert st["b.md"] == ("failed", 0, "PERMANENT"), "PERMANENT (upper) must not be retried"
    assert st["c.md"][:2] == ("pending", 1)
    assert st["d.md"][:2] == ("pending", 3)
    assert st["e.md"][0] == "rejected" and st["e.md"][1] == 3
    assert st["f.md"][0] == "rejected"
    assert st["g.md"][:2] == ("pending", 1), "unclassified is treated as retryable"
    assert "DLQ_RUN " in r.stdout


def test_report_lists_permanent_and_reads_only(dlq_db):
    _seed(dlq_db, [("perm-x.md", "PERMANENT", 0), ("tr.md", "transient", 0)])
    before = dlq_db.read_bytes()
    r = _run(["--report"], dlq_db)
    assert r.returncode == 0, r.stderr
    assert dlq_db.read_bytes() == before
    assert "perm-x.md" in r.stdout and "tr.md" not in r.stdout
    assert "永久失败" in r.stdout


def test_max_caps_work(dlq_db):
    _seed(dlq_db, [("t%d.md" % i, "transient", 0) for i in range(5)])
    r = _run(["--max", "2"], dlq_db)
    assert r.returncode == 0, r.stderr
    pending = [s for s in _status(dlq_db).values() if s[0] == "pending"]
    assert len(pending) == 2


def test_missing_db_dry_run_fails_loudly(tmp_path):
    r = _run(["--dry-run"], tmp_path / "nope.db")
    assert r.returncode != 0
    assert "unable to open database file" in (r.stderr + r.stdout)


# ── cron line: merge / idempotent / remove / shape ──────────────

@pytest.fixture
def fake_cron(tmp_path, monkeypatch):
    store = tmp_path / "crontab.store"
    store.write_text("")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "crontab"
    fake.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "-l" ]; then cat "$CRON_STORE"; exit 0; fi\n'
        'if [ "$#" -eq 0 ] || [ "$1" = "-" ]; then cat > "$CRON_STORE"; exit 0; fi\n'
        'cp "$1" "$CRON_STORE"\n'
        # Record every write so a test can prove a rerun did NOT rewrite the crontab.
        '[ -n "${CRON_WRITE_LOG:-}" ] && echo write >> "$CRON_WRITE_LOG"\n'
        'exit 0\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("CRON_STORE", str(store))
    monkeypatch.setenv("PATH", "%s:%s" % (bindir, os.environ["PATH"]))
    return store


@pytest.fixture
def installer(tmp_path, monkeypatch, fake_cron):
    conf = tmp_path / "loom.yml"
    logs = tmp_path / "logs"
    logs.mkdir()

    def _write(**cfg):
        base = yaml.safe_load((LOOM_ROOT / "config" / "loom.example.yml").read_text())
        base["log_dir"] = str(logs)
        base["schedule_guard"] = {"enabled": True, "cron": "17 * * * *"}
        base["dlq"] = {"enabled": True, "cron": "23 */6 * * *", "max_tasks": 0}
        base["dlq"].update(cfg)
        conf.write_text(yaml.safe_dump(base))
        return dict(os.environ, LOOM_CONFIG_FILE=str(conf))

    def _run(script=INSTALLER, *args, **cfg):
        env = _write(**cfg)
        return subprocess.run(["bash", str(script), *args], capture_output=True, text=True,
                              timeout=90, stdin=subprocess.DEVNULL, env=env)

    _run.env = _write
    return _run


def _lines(store, tag):
    return [l for l in store.read_text().splitlines() if tag in l]


def test_dlq_installer_merges_and_is_idempotent(fake_cron, installer):
    unrelated = "* * * * * /bin/echo unrelated # managed-other"
    fake_cron.write_text(unrelated + "\n")
    for _ in range(3):
        r = installer()
        assert r.returncode == 0, r.stderr
        lines = fake_cron.read_text().splitlines()
        assert unrelated in lines, "unrelated line must survive verbatim"
        assert len(_lines(fake_cron, TAG)) == 1
    assert len(lines) == 2


def test_dlq_installer_replaces_stale_line(fake_cron, installer):
    fake_cron.write_text("0 * * * * python3 /old/retry_dlq.py # old\nkeep\n")
    r = installer()
    assert r.returncode == 0, r.stderr
    lines = fake_cron.read_text().splitlines()
    assert len([l for l in lines if "retry_dlq.py" in l or TAG in l]) == 1
    assert "keep" in lines


def test_dlq_installer_disabled_removes_line(fake_cron, installer):
    fake_cron.write_text("23 */6 * * * x # " + TAG + "\nkeep\n")
    r = installer(enabled=False)
    assert r.returncode == 0, r.stderr
    assert _lines(fake_cron, TAG) == []
    assert "keep" in fake_cron.read_text().splitlines()


def test_dlq_line_shape(fake_cron, installer):
    r = installer()
    assert r.returncode == 0, r.stderr
    line = _lines(fake_cron, TAG)[0]
    assert line.startswith("23 */6 * * * "), "schedule must come from config"
    assert "dlq-cron.sh" in line and "lockf" in line
    assert "--daemon" not in line


def test_dlq_schedule_comes_from_config(fake_cron, installer):
    r = installer(cron="41 1 * * *")
    assert r.returncode == 0, r.stderr
    assert _lines(fake_cron, TAG)[0].startswith("41 1 * * * ")


def test_dlq_check_reports_installed_or_absent(fake_cron, installer):
    chk = installer(INSTALLER, "--check")
    assert chk.returncode == 1 and "NOT installed" in chk.stdout
    assert installer().returncode == 0
    chk = installer(INSTALLER, "--check")
    assert chk.returncode == 0 and "dlq: installed (1 line)" in chk.stdout
    assert TAG in chk.stdout


def test_dlq_and_guard_lines_coexist(fake_cron, installer):
    """Both managed lines live side by side; each installer touches only its own."""
    assert installer().returncode == 0
    r = installer(GUARD_INSTALLER)
    assert r.returncode == 0, r.stderr
    assert len(_lines(fake_cron, TAG)) == 1
    assert len(_lines(fake_cron, GUARD_TAG)) == 1
    assert installer().returncode == 0
    assert len(_lines(fake_cron, GUARD_TAG)) == 1, "re-running dlq installer must not drop the guard line"


def test_second_deploy_run_is_a_true_no_op(fake_cron, installer, tmp_path, monkeypatch):
    """With both managed lines installed, re-running EITHER installer must report
    "no change" and must not write the crontab. Regression: each installer appends its
    own line at the end, so a byte comparison swapped the two lines on every run and
    rewrote the whole crontab (+ backup) on every deploy."""
    writes = tmp_path / "cron.writes"
    assert installer().returncode == 0
    assert installer(GUARD_INSTALLER).returncode == 0
    assert len(_lines(fake_cron, TAG)) == 1 and len(_lines(fake_cron, GUARD_TAG)) == 1
    before = fake_cron.read_bytes()
    monkeypatch.setenv("CRON_WRITE_LOG", str(writes))
    r_dlq = installer()
    r_guard = installer(GUARD_INSTALLER)
    assert r_dlq.returncode == 0 and r_guard.returncode == 0, r_dlq.stderr + r_guard.stderr
    assert "dlq: no change (already installed)" in r_dlq.stdout, r_dlq.stdout
    assert "schedule-guard: no change (already installed)" in r_guard.stdout, r_guard.stdout
    assert not writes.exists(), "an up-to-date crontab must not be rewritten"
    assert fake_cron.read_bytes() == before


# ── dlq-cron.sh runner guard ────────────────────────────────────

def test_dlq_cron_yields_when_runner_alive(tmp_path, monkeypatch):
    # A live runner = lock file whose PID answers kill -0. Use our own PID.
    lock = tmp_path / "runner.lock"
    lock.write_text("%d\n" % os.getpid())
    monkeypatch.setenv("LOOM_RUNNER_LOCK", str(lock))
    # Fail-safe: if the guard ever failed to yield, the retry must hit a missing
    # file instead of the production DB.
    monkeypatch.setenv("LOOM_DB_OVERRIDE", "____missing____")
    out = subprocess.run(["bash", str(DLQ_CRON)], capture_output=True, text=True,
                         timeout=90, stdin=subprocess.DEVNULL)
    assert out.returncode == 0, "yielding to a live runner is not a failure"
    assert "DLQ_SKIP" in out.stdout
    assert "DLQ_DRY_RUN" not in out.stdout and "Retried" not in out.stdout


def test_dlq_cron_dry_run_ignores_runner(tmp_path, monkeypatch):
    lock = tmp_path / "runner.lock"
    lock.write_text("%d\n" % os.getpid())
    monkeypatch.setenv("LOOM_RUNNER_LOCK", str(lock))
    db = tmp_path / "task-queue.db"
    _mkdb(db)
    _seed(db, [("y.md", "transient", 0)])
    before = db.read_bytes()
    monkeypatch.setenv("LOOM_DB_OVERRIDE", str(db))
    out = subprocess.run(["bash", str(DLQ_CRON), "--dry-run"], capture_output=True,
                         text=True, timeout=90, stdin=subprocess.DEVNULL)
    assert out.returncode == 0, out.stderr
    assert "DLQ_DRY_RUN" in out.stdout and "DLQ_SKIP" not in out.stdout
    assert db.read_bytes() == before


def test_dlq_cron_runs_retry_when_no_runner(tmp_path, monkeypatch):
    # Skip when a real runner is alive on this host: the script would rightly yield.
    if subprocess.run(["pgrep", "-f", "scripts[.]ingest[.]parallel_runner"],
                      capture_output=True).returncode == 0:
        pytest.skip("a real parallel_runner is running")
    db = tmp_path / "task-queue.db"
    _mkdb(db)
    _seed(db, [("x.md", "transient", 0)])
    env = dict(os.environ, LOOM_DB_OVERRIDE=str(db), LOOM_RUNNER_LOCK=str(tmp_path / "absent.lock"))
    out = subprocess.run(["bash", str(DLQ_CRON)], capture_output=True, text=True,
                         timeout=90, stdin=subprocess.DEVNULL, env=env)
    assert out.returncode == 0, out.stderr
    assert "DLQ_RUN " in out.stdout
    assert _status(db)["x.md"][0] == "pending"

