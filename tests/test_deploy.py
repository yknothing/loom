"""Behavioural tests for scripts/deploy.sh (docs/deployment-plan.md unit 6).

What "correct" means here:
  - Steps run in ORDER: guard → pytest → cron:schedule-guard → cron:dlq → smoke → --check.
  - A failing step stops the deploy; later steps never run; the exit code is the step's.
  - Re-running is idempotent: the second run's cron installers report "no change".
  - DEPLOY_SKIP_CRONTAB=1 skips both installers, says so with the banner at start and end,
    and still exits 0 when everything else passes. Any other value = production mode.
  - The --check aggregate runs EVERY check and exits non-zero if any non-advisory one fails.

No test touches the real crontab, /tmp locks or the production DB: the installers run
against a file-backed fake crontab and a temp config (same fixtures as unit 1/2).
"""

import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
LOOM_ROOT = SCRIPTS_DIR.parent
DEPLOY = SCRIPTS_DIR / "deploy.sh"
BANNER_TEXT = "crontab 未安装，生产须在真实终端重跑"
CHECK_LABELS = (
    "install-schedule-guard --check",
    "install-dlq --check",
    "schedule-guard --check",
    "runner_lock status",
    "notify --check",
)


def _fake_cmd(bindir, name, body="", rc=0):
    """A fake command that logs its invocation to $DEPLOY_LOG and exits rc."""
    p = bindir / name
    # Log "<name>" once per invocation (args omitted), then run body and exit rc.
    p.write_text(
        '#!/bin/bash\n'
        'echo "' + name + '" >> "$DEPLOY_LOG"\n'
        + body + '\n'
        + 'exit ' + str(rc) + '\n'
    )
    p.chmod(p.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def sandbox(tmp_path):
    """Temp config + log dir + fake crontab + a DEPLOY_LOG that records every step."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    conf = tmp_path / "loom.yml"
    base = yaml.safe_load((LOOM_ROOT / "config" / "loom.example.yml").read_text())
    base["log_dir"] = str(logs)
    base["pipeline"]["lock_file"] = str(tmp_path / "runner.lock")
    base["schedule_guard"] = {"enabled": True, "cron": "17 * * * *"}
    base["dlq"] = {"enabled": True, "cron": "23 */6 * * *"}
    conf.write_text(yaml.safe_dump(base))

    store = tmp_path / "crontab.store"
    store.write_text("")
    fake = bindir / "crontab"
    fake.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "-l" ]; then cat "$CRON_STORE"; exit 0; fi\n'
        'if [ "$#" -eq 0 ] || [ "$1" = "-" ]; then cat > "$CRON_STORE"; exit 0; fi\n'
        'cp "$1" "$CRON_STORE"\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

    deploy_log = tmp_path / "steps.log"
    # Cheap stand-ins for the long steps. They record their name so order is observable.
    for name in ("fake-guard", "fake-pytest", "fake-smoke"):
        _fake_cmd(bindir, name, f"echo '{name} ok'")

    env = dict(
        os.environ,
        LOOM_CONFIG_FILE=str(conf),
        CRON_STORE=str(store),
        DEPLOY_LOG=str(deploy_log),
        LOOM_RUNNER_LOCK=str(tmp_path / "runner.lock"),
        PATH=f"{bindir}:{os.environ['PATH']}",
        DEPLOY_GUARD_CMD="fake-guard",
        DEPLOY_PYTEST_CMD="fake-pytest",
        DEPLOY_SMOKE_CMD="fake-smoke",
        DEPLOY_CHECK_SCHEDULE_CMD=f"bash {SCRIPTS_DIR}/schedule-guard.sh --check",
        DEPLOY_CHECK_LOCK_CMD="uv run --with pyyaml --with feedparser python3 scripts/runner_lock.py status",
        DEPLOY_CHECK_NOTIFY_CMD="uv run --with pyyaml --with feedparser python3 scripts/notify.py --check",
    )
    env.pop("DEPLOY_SKIP_CRONTAB", None)
    return {"env": env, "store": store, "bindir": bindir, "logs": logs, "deploy_log": deploy_log}


def _run(sb, **extra_env):
    env = dict(sb["env"], **extra_env)
    return subprocess.run(
        ["bash", str(DEPLOY)], capture_output=True, text=True, timeout=300,
        stdin=subprocess.DEVNULL, env=env, cwd=str(LOOM_ROOT),
    )


def _logged_steps(sb):
    return sb["deploy_log"].read_text().split()


# ── order ─────────────────────────────────────────────────────────────────────

def test_step_order_and_all_pass(sandbox):
    cp = _run(sandbox)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    out = cp.stdout
    idx = [out.index(f"▶ [{n}]") for n in (1, 2, 3, 4, 5, 6)]
    assert idx == sorted(idx)
    assert "▶ [1] guard" in out and "▶ [2] pytest" in out
    assert "▶ [3] cron:schedule-guard" in out and "▶ [4] cron:dlq" in out
    assert "▶ [5] smoke-test" in out and "▶ [6] --check" in out
    assert _logged_steps(sandbox) == ["fake-guard", "fake-pytest", "fake-smoke"]
    assert "DEPLOY OK" in out
    assert BANNER_TEXT not in out
    text = sandbox["store"].read_text()
    assert text.count("managed-loom-schedule-guard") == 1
    assert text.count("managed-loom-dlq") == 1


def test_rerun_is_idempotent(sandbox):
    first = _run(sandbox)
    assert first.returncode == 0, first.stdout
    second = _run(sandbox)
    assert second.returncode == 0, second.stdout
    assert "schedule-guard: installed" in first.stdout
    assert "dlq: installed" in first.stdout
    assert "schedule-guard: no change (already installed)" in second.stdout
    assert "dlq: no change (already installed)" in second.stdout
    store = sandbox["store"].read_text()
    assert store.count("managed-loom-schedule-guard") == 1
    assert store.count("managed-loom-dlq") == 1


def test_deploy_merges_into_existing_crontab(sandbox):
    keep = "0 9 * * 1 /usr/local/bin/keep-me # managed-other\n"
    sandbox["store"].write_text(keep)
    cp = _run(sandbox)
    assert cp.returncode == 0, cp.stdout
    store = sandbox["store"].read_text()
    assert store.startswith(keep)  # unrelated line survives verbatim, in place
    assert store.count("managed-loom-") == 2
    assert store.count("/usr/bin/lockf -s -t 0") == 2  # both lines are locked


# ── fail-fast ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("failing,never_run", [
    ("fake-guard", ["fake-pytest", "fake-smoke"]),
    ("fake-pytest", ["fake-smoke"]),
    ("fake-smoke", []),
])
def test_failing_step_stops_deploy_and_skips_later_steps(sandbox, failing, never_run):
    _fake_cmd(sandbox["bindir"], failing, f"echo '{failing} boom'", rc=7)
    cp = _run(sandbox)
    assert cp.returncode == 7
    step_name = {"fake-guard": "guard", "fake-pytest": "pytest", "fake-smoke": "smoke-test"}[failing]
    assert f"DEPLOY FAILED at step" in cp.stdout and f"({step_name})" in cp.stdout
    logged = _logged_steps(sandbox)
    for name in never_run:
        assert name not in logged, f"{name} ran after {failing} failed"
    if failing in ("fake-guard", "fake-pytest"):
        # crontab untouched when the pre-flight fails
        assert "managed-loom" not in sandbox["store"].read_text()
    assert "▶ [6] --check" not in cp.stdout


def test_failing_cron_installer_stops_before_smoke(sandbox):
    cp = _run(sandbox, DEPLOY_INSTALL_DLQ_CMD="bash -c 'exit 4'")
    assert cp.returncode == 4
    assert "DEPLOY FAILED at step 4 (cron:dlq)" in cp.stdout
    assert "fake-smoke" not in _logged_steps(sandbox)
    assert "▶ [6]" not in cp.stdout


def test_pre_flight_failure_leaves_crontab_untouched(sandbox):
    _fake_cmd(sandbox["bindir"], "fake-guard", "echo boom", rc=1)
    cp = _run(sandbox)
    assert cp.returncode == 1
    assert sandbox["store"].read_text() == ""
    assert "DEPLOY FAILED at step 1 (guard)" in cp.stdout


# ── DEPLOY_SKIP_CRONTAB ────────────────────────────────────────────────────────

def test_skip_crontab_prints_banner_and_installs_nothing(sandbox):
    cp = _run(sandbox, DEPLOY_SKIP_CRONTAB="1")
    assert cp.returncode == 0, cp.stdout
    assert cp.stdout.count(BANNER_TEXT) >= 2  # start and end
    assert cp.stdout.index(BANNER_TEXT) < cp.stdout.index("▶ [1]")  # banner first
    assert cp.stdout.count("SKIPPED (DEPLOY_SKIP_CRONTAB=1)") == 2
    assert "NOT evaluated" in cp.stdout
    assert sandbox["store"].read_text() == ""
    assert "DEPLOY OK EXCEPT CRONTAB" in cp.stdout


def test_skip_crontab_banner_on_failure_too(sandbox):
    _fake_cmd(sandbox["bindir"], "fake-pytest", "echo boom", rc=3)
    cp = _run(sandbox, DEPLOY_SKIP_CRONTAB="1")
    assert cp.returncode == 3
    assert cp.stdout.count(BANNER_TEXT) >= 2  # start + failure


@pytest.mark.parametrize("value", ["true", "yes", "0", ""])
def test_skip_crontab_other_values_mean_production_mode(sandbox, value):
    cp = _run(sandbox, DEPLOY_SKIP_CRONTAB=value)
    assert cp.returncode == 0, cp.stdout
    assert "crontab: WILL be installed" in cp.stdout
    assert BANNER_TEXT not in cp.stdout
    assert "managed-loom-dlq" in sandbox["store"].read_text()


def test_default_is_production_mode(sandbox):
    cp = _run(sandbox)
    assert cp.returncode == 0, cp.stdout
    assert "crontab: WILL be installed" in cp.stdout
    assert "managed-loom-schedule-guard" in sandbox["store"].read_text()


# ── --check aggregate ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("env_name,label", [
    ("DEPLOY_CHECK_GUARD_CMD", "install-schedule-guard --check"),
    ("DEPLOY_CHECK_DLQ_CMD", "install-dlq --check"),
    ("DEPLOY_CHECK_SCHEDULE_CMD", "schedule-guard --check"),
    ("DEPLOY_CHECK_LOCK_CMD", "runner_lock status"),
])
def test_check_aggregate_fails_when_one_check_fails(sandbox, env_name, label):
    _fake_cmd(sandbox["bindir"], "fail-check", "echo 'not installed'", rc=1)
    cp = _run(sandbox, **{env_name: "fail-check"})
    assert cp.returncode == 1
    assert "DEPLOY INCOMPLETE — 1 --check(s) failed" in cp.stdout
    assert f"✗ {label} (exit 1)" in cp.stdout
    # Every other check still ran and is reported (aggregate, not fail-fast).
    for other in CHECK_LABELS:
        assert other in cp.stdout, f"{other} did not run after {label} failed"
    assert cp.stdout.count("✗ ") == 1


def test_check_aggregate_counts_every_failure(sandbox):
    _fake_cmd(sandbox["bindir"], "fail-check", "", rc=1)
    cp = _run(
        sandbox,
        DEPLOY_CHECK_GUARD_CMD="fail-check",
        DEPLOY_CHECK_DLQ_CMD="fail-check",
    )
    assert cp.returncode == 1
    assert "DEPLOY INCOMPLETE — 2 --check(s) failed" in cp.stdout


def test_check_aggregate_notify_is_advisory(sandbox):
    """notify --check failing (any code: 5 = no token yet, 3 = disabled) never blocks."""
    _fake_cmd(sandbox["bindir"], "notify-check", "echo 'ALERTS status=missing'", rc=5)
    cp = _run(sandbox, DEPLOY_CHECK_NOTIFY_CMD="notify-check")
    assert cp.returncode == 0, cp.stdout
    assert "notify --check (exit 5) — ADVISORY" in cp.stdout
    assert "DEPLOY OK WITH WARNINGS" in cp.stdout
    assert "✗" not in cp.stdout


def test_check_aggregate_all_pass_has_no_warning(sandbox):
    _fake_cmd(sandbox["bindir"], "notify-check", "echo 'ALERTS status=ready'", rc=0)
    cp = _run(sandbox, DEPLOY_CHECK_NOTIFY_CMD="notify-check")
    assert cp.returncode == 0, cp.stdout
    assert "✅ DEPLOY OK — all steps and --check(s) passed." in cp.stdout
    assert "WITH WARNINGS" not in cp.stdout
