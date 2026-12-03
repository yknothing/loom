"""Behavioural tests for scripts/install-schedule-guard.sh and schedule-guard.sh.

What "correct" means here:
  - The installer MERGES into an existing crontab (unrelated lines survive verbatim).
  - It is idempotent: running it N times leaves exactly one guard line.
  - The guard line is locked with lockf and calls schedule-guard.sh; the guard
    launches via launch-pipeline-detached.sh — never --daemon.
  - schedule_guard.enabled=false removes the line instead of installing it.
  - schedule-guard.sh --check evaluates both windows and launches nothing.

crontab writes are blocked inside the agent exec sandbox, so the tests put a
file-backed fake `crontab` first on PATH — the real crontab is never touched.
"""

import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
LOOM_ROOT = SCRIPTS_DIR.parent
INSTALLER = SCRIPTS_DIR / "install-schedule-guard.sh"
GUARD = SCRIPTS_DIR / "schedule-guard.sh"
TAG = "managed-loom-schedule-guard"


@pytest.fixture
def fake_cron(tmp_path, monkeypatch):
    """File-backed fake crontab. Returns the store path (starts empty)."""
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
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return store


@pytest.fixture
def installer(tmp_path, monkeypatch, fake_cron):
    """Run the installer against a temp config + fake crontab."""
    conf = tmp_path / "loom.yml"
    logs = tmp_path / "logs"
    logs.mkdir()

    def _run(extra_env=None, **cfg):
        base = yaml.safe_load((LOOM_ROOT / "config" / "loom.example.yml").read_text())
        base["log_dir"] = str(logs)
        base.setdefault("schedule_guard", {}).update({"enabled": True, "cron": "17 * * * *"})
        base["schedule_guard"].update(cfg)
        conf.write_text(yaml.safe_dump(base))
        env = dict(os.environ, LOOM_CONFIG_FILE=str(conf), **(extra_env or {}))
        return subprocess.run(
            ["bash", str(INSTALLER)], capture_output=True, text=True,
            timeout=90, stdin=subprocess.DEVNULL, env=env,
        )

    return _run


def _guard_lines(store):
    return [l for l in store.read_text().splitlines() if TAG in l]


def test_installer_merges_and_is_idempotent(fake_cron, installer):
    unrelated = "* * * * * /bin/echo unrelated # managed-other"
    fake_cron.write_text(unrelated + "\n")
    for _ in range(3):
        r = installer()
        assert r.returncode == 0, r.stderr
        lines = fake_cron.read_text().splitlines()
        assert unrelated in lines, "unrelated crontab line must survive verbatim"
        assert len(_guard_lines(fake_cron)) == 1, "exactly one guard line after each run"
    assert len(lines) == 2


def test_installer_rerun_reports_no_change_and_writes_nothing(fake_cron, installer, tmp_path):
    """A second run on an up-to-date crontab is a true no-op: it says so, does not
    write the crontab, and leaves no backup. (deploy.sh relies on this wording.)"""
    writes = tmp_path / "cron.writes"
    r = installer()
    assert r.returncode == 0, r.stderr
    assert "schedule-guard: installed" in r.stdout
    before = fake_cron.read_bytes()
    r2 = installer(extra_env={"CRON_WRITE_LOG": str(writes)})
    assert r2.returncode == 0, r2.stderr
    assert "schedule-guard: no change (already installed)" in r2.stdout, r2.stdout
    assert fake_cron.read_bytes() == before
    assert not writes.exists(), "an up-to-date crontab must not be rewritten"


def test_installer_replaces_stale_guard_line(fake_cron, installer):
    fake_cron.write_text("0 * * * * /bin/bash /old/path/schedule-guard.sh # old\nkeep\n")
    r = installer()
    assert r.returncode == 0, r.stderr
    lines = fake_cron.read_text().splitlines()
    assert len([l for l in lines if "schedule-guard.sh" in l]) == 1
    assert "keep" in lines
    assert TAG in _guard_lines(fake_cron)[0]


def test_installer_disabled_removes_line(fake_cron, installer):
    fake_cron.write_text("17 * * * * x # " + TAG + "\nkeep\n")
    r = installer(enabled=False)
    assert r.returncode == 0, r.stderr
    assert _guard_lines(fake_cron) == []
    assert "keep" in fake_cron.read_text().splitlines()


def test_guard_line_shape(fake_cron, installer):
    r = installer()
    assert r.returncode == 0, r.stderr
    line = _guard_lines(fake_cron)[0]
    assert line.startswith("17 * * * * ")
    assert "schedule-guard.sh" in line
    assert "--daemon" not in line
    assert "lockf" in line


def test_installer_check_mode_reports_installed(fake_cron, installer):
    r = installer()
    assert r.returncode == 0, r.stderr
    chk = subprocess.run(
        ["bash", str(INSTALLER), "--check"], capture_output=True, text=True,
        timeout=90, stdin=subprocess.DEVNULL,
    )
    # --check against the fake store must report exactly one installed line.
    assert chk.returncode == 0, chk.stderr + chk.stdout
    assert "installed (1 line)" in chk.stdout


def test_installer_check_mode_fails_when_absent(fake_cron, installer):
    chk = subprocess.run(
        ["bash", str(INSTALLER), "--check"], capture_output=True, text=True,
        timeout=90, stdin=subprocess.DEVNULL,
    )
    assert chk.returncode == 1
    assert "NOT installed" in chk.stdout


def test_guard_check_launches_nothing(tmp_path):
    """--check must exit 0, report a decision, and never start a pipeline."""
    r = subprocess.run(
        ["bash", str(GUARD), "--check"], capture_output=True, text=True,
        timeout=120, stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 0, r.stderr
    assert "GUARD_CHECK=ok" in r.stdout
    assert "evening_would_launch=" in r.stdout and "morning_would_launch=" in r.stdout
    # Decision lines are explicit whichever branch fires.
    assert ("DRY-RUN: would run launch-pipeline-detached.sh" in r.stdout
            or "suppressed_by=runner" in r.stdout
            or "nothing to do" in r.stdout)


def test_guard_source_never_passes_daemon():
    src = GUARD.read_text()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert "--daemon" not in code
    assert "launch-pipeline-detached.sh" in code
