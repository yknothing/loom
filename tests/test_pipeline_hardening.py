"""
test_pipeline_hardening.py — Behavioural tests for the 2026-11-30 pipeline fixes.

RC1  fetch failure must stop the pipeline before enqueue/ingest/digest
RC2  tiny digest (< pipeline.digest.min_chars) is a failure, not written
RC3  SIGTERM must kill the whole child process group (no orphaned ingest)
RC3b _reset_stuck_tasks must not reset tasks while a runner is alive
RC4  watchdog budget comes from config (pipeline.watchdog_minutes)
P4   python interpreter comes from config (pipeline.python_bin)
"""

import contextlib
import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
LOOM_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pipeline_runner as pr  # noqa: E402


# ── helpers ──────────────────────────────────────────────────

def _mk_db(tmp_path) -> Path:
    db = tmp_path / "task-queue.db"
    conn = sqlite3.connect(str(db))
    conn.execute("""CREATE TABLE IF NOT EXISTS ingest_tasks (
        id INTEGER PRIMARY KEY, filepath TEXT, status TEXT,
        started_at TEXT, completed_at TEXT)""")
    conn.commit()
    conn.close()
    return db


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated pipeline environment: no real DB, no real dirs, no pid files."""
    e = {"db": _mk_db(tmp_path), "tmp": tmp_path}
    e["raw"] = tmp_path / "raw" / "rss"
    e["raw"].mkdir(parents=True)
    e["wiki"] = tmp_path / "wiki"
    e["wiki"].mkdir()
    monkeypatch.setattr(pr, "DB_PATH", e["db"])
    monkeypatch.setattr(pr, "RAW_DIR", e["raw"])
    monkeypatch.setattr(pr, "WIKI_DIR", e["wiki"])
    monkeypatch.setattr(pr, "PID_FILE", tmp_path / "pipeline.pid")
    monkeypatch.setattr(pr, "DAEMON_PID_FILE", tmp_path / "daemon.pid")
    monkeypatch.setattr(pr, "LOG_DIR", tmp_path)
    monkeypatch.setattr(pr, "PIPELINE_LOG", tmp_path / "pipeline.log")
    monkeypatch.setenv("LOOM_LOG_DIR", str(tmp_path))
    monkeypatch.setattr(pr, "_advance_digest_state", lambda reason="": None)
    monkeypatch.setattr(pr, "_reset_stale_pipeline_state", lambda: None)
    monkeypatch.setattr(pr, "_write_pid", lambda: None)
    monkeypatch.setattr(pr, "_remove_pid", lambda: None)
    monkeypatch.setattr(pr, "_apply_no_proxy_hosts", lambda hosts: None)
    monkeypatch.setattr(pr, "_load_network_config", lambda: {})
    monkeypatch.setattr(pr, "_shutdown_requested", False)
    monkeypatch.setattr(pr, "_active_children", [])
    pr._ensure_pipeline_state_table()
    yield e


def _state(e, step):
    pr._ensure_pipeline_state_table()
    conn = sqlite3.connect(str(e["db"]))
    row = conn.execute(
        "SELECT status, error FROM pipeline_state WHERE run_id=? AND step=?",
        (pr.RUN_ID, step)).fetchone()
    conn.close()
    return row


def _insert_task(e, status="pending"):
    conn = sqlite3.connect(str(e["db"]))
    cur = conn.execute(
        "INSERT INTO ingest_tasks (filepath, status, started_at) VALUES (?, ?, NULL)",
        ("/raw/x.md", status))
    conn.commit()
    conn.close()
    return cur.lastrowid


# ── RC1: fetch failure blocks downstream ─────────────────────

class TestFetchFailureBlocks:
    def test_fetch_rc_nonzero_records_failed_checkpoint(self, env):
        with patch.object(pr, "_run_child") as run:
            run.return_value = MagicMock(returncode=1, stdout="", stderr="boom")
            ok = pr.step_fetch_rss()
        assert ok is False
        status, _ = _state(env, "fetch")
        assert status == "failed", "fetch rc!=0 must checkpoint 'failed', not 'completed'"

    def test_fetch_rc_zero_completes(self, env):
        with patch.object(pr, "_run_child") as run:
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            ok = pr.step_fetch_rss()
        assert ok is True
        assert _state(env, "fetch")[0] == "completed"

    def test_pipeline_stops_after_fetch_failure(self, env, monkeypatch):
        _insert_task(env)
        called = {"enqueue": 0, "ingest": 0, "digest": 0}
        monkeypatch.setattr(pr, "step_fetch_rss", lambda: False)
        monkeypatch.setattr(pr, "step_enqueue",
                            lambda: called.__setitem__("enqueue", 1) or {})
        monkeypatch.setattr(pr, "step_ingest",
                            lambda p: called.__setitem__("ingest", 1)
                            or {"done": 0, "failed": 0, "remaining": 0})
        monkeypatch.setattr(pr, "step_sync_vault", lambda: True)
        monkeypatch.setattr(pr, "step_digest",
                            lambda ok, st: called.__setitem__("digest", 1) or True)
        rc = pr.run_pipeline()
        assert rc == 1, "fetch failure must yield non-zero exit"
        assert called == {"enqueue": 0, "ingest": 0, "digest": 0}, \
            "no downstream step may run after fetch failure"

    def test_single_step_digest_still_runs_without_fetch(self, env, monkeypatch):
        """--step digest (regeneration path) must not depend on fetch."""
        monkeypatch.setattr(pr, "step_digest", lambda ok, st: True)
        rc = pr.run_pipeline(single_step="digest")
        assert rc == 0


# ── RC2: tiny digest is a failure ────────────────────────────

class TestTinyDigestIsFailure:
    def _run_digest(self, env, stdout, stderr="", rc=0):
        cfg = {"pipeline": {"digest": {"min_chars": 500}}}
        with patch.object(pr, "_load_yaml_config", lambda: cfg), \
             patch.object(pr, "_run_child") as run:
            run.return_value = MagicMock(returncode=rc, stdout=stdout, stderr=stderr)
            ok = pr.step_digest(True, {"done": 5, "failed": 0, "remaining": 0})
        return ok

    def test_tiny_digest_returns_false_and_is_not_written(self, env):
        ok = self._run_digest(env, "📭 暂无新文章入库。\n")
        assert ok is False
        written = list((env["wiki"] / "daily").glob("*.md")) if (env["wiki"] / "daily").exists() else []
        assert written == [], "tiny digest must not be written to wiki/daily"

    def test_tiny_digest_checkpoints_failed(self, env):
        self._run_digest(env, "x" * 11)
        status, _ = _state(env, "digest")
        assert status == "failed"

    def test_real_digest_returns_true_and_is_written(self, env):
        body = "# 洞见精选\n" + ("- 文章标题，很好的一篇\n" * 60)
        ok = self._run_digest(env, body, stderr="state_saved=1\n")
        assert ok is True
        files = list((env["wiki"] / "daily").glob("*.md"))
        assert len(files) == 1 and "洞见精选" in files[0].read_text()

    def test_state_saved_flag_from_explicit_marker(self, env):
        """state_saved comes from an explicit 'state_saved=1' line, not from
        grepping stderr for keywords."""
        cfg = {"pipeline": {"digest": {"min_chars": 500}}}
        body = "y" * 800
        with patch.object(pr, "_load_yaml_config", lambda: cfg), \
             patch.object(pr, "_run_child") as run:
            run.return_value = MagicMock(returncode=0, stdout=body, stderr="state_saved=0\n")
            pr.step_digest(True, {})
        conn = sqlite3.connect(str(env["db"]))
        meta = conn.execute(
            "SELECT metadata FROM pipeline_state WHERE step='digest'").fetchone()[0]
        conn.close()
        assert json.loads(meta)["state_saved"] is False

    def test_existing_digest_not_overwritten_by_tiny(self, env):
        daily = env["wiki"] / "daily"
        daily.mkdir()
        target = daily / f"{pr.TZ.now_display().strftime('%Y-%m-%d')}.md"
        target.write_text("OLD REAL DIGEST " * 100)
        self._run_digest(env, "x" * 20)
        assert target.read_text() == "OLD REAL DIGEST " * 100


# ── RC3: process-group shutdown ──────────────────────────────

class TestChildProcessGroupShutdown:
    def test_sigterm_kills_process_group(self, env):
        """Reproduces RC3: a bash child that itself spawns a python sleeper.
        SIGTERM to the pipeline must leave no survivor in the group."""
        marker = env["tmp"] / "survivor.txt"
        script = env["tmp"] / "child.sh"
        script.write_text(
            "python3 -c 'import time; time.sleep(120)' &\n"
            f"echo $! > {marker.with_suffix('.pid')}\n"
            "wait\n")
        proc = pr._spawn(["bash", str(script)])
        deadline = time.time() + 10
        while not marker.with_suffix(".pid").exists() and time.time() < deadline:
            time.sleep(0.05)
        grandchild = int(marker.with_suffix(".pid").read_text())
        assert grandchild > 0

        pr._handle_signal(signal.SIGTERM, None)
        pr._terminate_children(grace=0.5)

        assert pr._shutdown_requested is True
        time.sleep(0.3)
        with pytest.raises(ProcessLookupError):
            os.kill(grandchild, 0)
        assert proc.poll() is not None
        assert pr._active_children == []

    def test_sigterm_escalates_to_sigkill(self, env):
        """Child that ignores SIGTERM must die via SIGKILL."""
        script = env["tmp"] / "stubborn.sh"
        script.write_text("trap '' TERM\nsleep 120\n")
        proc = pr._spawn(["bash", str(script)])
        time.sleep(0.5)
        pr._handle_signal(signal.SIGTERM, None)
        pr._terminate_children(grace=0.3)
        assert proc.poll() is not None
        assert pr._active_children == []

    def test_spawn_puts_child_in_own_session(self, env):
        proc = pr._spawn(["sleep", "30"])
        try:
            assert os.getpgid(proc.pid) == proc.pid, "child must lead its own session"
        finally:
            pr._terminate_children(grace=0.1)

    def test_timeout_kills_group(self, env):
        """subprocess timeout must kill the whole group, not just the leader."""
        marker = env["tmp"] / "s2.pid"
        script = env["tmp"] / "c2.sh"
        script.write_text(f"python3 -c 'import time; time.sleep(120)' & echo $! > {marker}\nwait\n")
        with pytest.raises(subprocess.TimeoutExpired):
            pr._run_child(["bash", str(script)], timeout=1)
        gc = int(marker.read_text())
        time.sleep(0.2)
        with pytest.raises(ProcessLookupError):
            os.kill(gc, 0)


# ── RC3b: reset guard ────────────────────────────────────────

class TestResetStuckTasksGuard:
    """Reset is a recovery action; it must be driven ONLY by runner evidence.

    The host-wide pgrep fallback is stubbed here so the result does not depend
    on whether a real ingest runner happens to be alive on the test machine
    (2026-12-02: a live pipeline made these two tests fail spuriously).
    """

    @pytest.fixture(autouse=True)
    def _no_host_runner(self, monkeypatch):
        monkeypatch.setattr(pr, "_foreign_parallel_runner_alive", lambda: False)

    def _status(self, env, tid):
        conn = sqlite3.connect(str(env["db"]))
        st = conn.execute("SELECT status FROM ingest_tasks WHERE id=?", (tid,)).fetchone()[0]
        conn.close()
        return st

    def test_no_reset_while_runner_alive(self, env, monkeypatch):
        tid = _insert_task(env, "running")
        # A live process standing in for the ingest runner
        live = subprocess.Popen(["sleep", "30"])
        try:
            lock = env["tmp"] / "smart.lock"
            lock.write_text(str(live.pid))
            monkeypatch.setattr(pr, "SMART_RUNNER_LOCK", lock)
            pr._reset_stuck_tasks()
            assert self._status(env, tid) == "running", "tasks must not be reset while runner is alive"
        finally:
            live.kill()
            live.wait()

    def test_no_reset_when_only_host_scan_finds_runner(self, env, monkeypatch):
        """A runner started without the lock still protects running tasks."""
        tid = _insert_task(env, "running")
        monkeypatch.setattr(pr, "SMART_RUNNER_LOCK", env["tmp"] / "absent.lock")
        monkeypatch.setattr(pr, "_foreign_parallel_runner_alive", lambda: True)
        pr._reset_stuck_tasks()
        assert self._status(env, tid) == "running"

    def test_resets_when_no_runner(self, env, monkeypatch):
        tid = _insert_task(env, "running")
        monkeypatch.setattr(pr, "SMART_RUNNER_LOCK", env["tmp"] / "absent.lock")
        pr._reset_stuck_tasks()
        assert self._status(env, tid) == "pending"

    def test_resets_when_stale_lock(self, env, monkeypatch):
        tid = _insert_task(env, "running")
        lock = env["tmp"] / "smart.lock"
        dead = subprocess.Popen(["true"]); dead.wait()
        lock.write_text(str(dead.pid))
        monkeypatch.setattr(pr, "SMART_RUNNER_LOCK", lock)
        pr._reset_stuck_tasks()
        assert self._status(env, tid) == "pending"


# ── RC4/P4: config-driven budget & interpreter ───────────────

class TestConfigValues:
    def test_watchdog_minutes_in_config_with_default(self):
        v = pr.cfg_get("pipeline.watchdog_minutes", 150)
        assert isinstance(v, int) and v >= 30, "pipeline.watchdog_minutes must be an int >= 30"

    def test_python_bin_in_config(self):
        v = pr.cfg_get("pipeline.python_bin", "")
        assert "python3" in v, "pipeline.python_bin must name a python3 command"

    def test_shell_helper_reads_python_bin(self):
        out = subprocess.run(
            ["bash", "-c", f'source {SCRIPTS_DIR}/lib_config.sh; loom_python_bin'],
            capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        assert "python3" in out.stdout

    def test_shell_helper_reads_watchdog_minutes(self):
        out = subprocess.run(
            ["bash", "-c", f'source {SCRIPTS_DIR}/lib_config.sh; loom_cfg pipeline.watchdog_minutes'],
            capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        assert int(out.stdout.strip()) >= 30

    @pytest.mark.parametrize("sh", ["ingest/smart_runner.sh", "daily-pipeline.sh",
                                    "watchdog-ingest.sh", "smoke-test.sh"])
    def test_scripts_do_not_hardcode_bare_python3_invocations(self, sh):
        """Bare 'python3 script.py' must be replaced by the configured interpreter.
        (Reading the config itself needs a bootstrap python — allowed exactly once,
        via lib_config.sh.)"""
        text = (SCRIPTS_DIR / sh).read_text()
        lines = [l for l in text.splitlines()
                 if not l.strip().startswith("#")]
        offenders = [l for l in lines
                     if re.search(r"(^|[|&;(\s])python3(-[0-9.]+)?\s", l)
                     and "lib_config" not in l and "loom_python" not in l]
        assert offenders == [], f"{sh} still hardcodes python3: {offenders[:3]}"

    def test_shell_python_is_3_10_compatible(self):
        """The configured interpreter must actually run the pipeline modules."""
        out = subprocess.run(
            ["bash", "-c",
             f'source {SCRIPTS_DIR}/lib_config.sh; cd {LOOM_ROOT} && '
             '$LOOM_PYTHON -c "import yaml, feedparser, sys; assert sys.version_info >= (3, 10); import scripts.curator"'],
            capture_output=True, text=True)
        assert out.returncode == 0, out.stderr[-400:]


# ── P5: JSON quote repair ────────────────────────────────────

class TestJsonQuoteRepair:
    def test_unescaped_inner_quotes_in_title_are_repaired(self):
        from ingest.worker import _parse_json_content, repair_json_quotes
        raw = '{"title_zh": "OpenAI 发布 "GPT-5" 模型", "summary_zh": "很好"}'
        parsed, err = _parse_json_content(raw)
        assert err is None, f"expected repair, got {err}"
        assert parsed["title_zh"] == 'OpenAI 发布 "GPT-5" 模型'

    def test_repair_only_touches_string_values(self):
        from ingest.worker import repair_json_quotes
        raw = '{"a": "x "y" z", "n": 12}'
        out = repair_json_quotes(raw)
        assert json.loads(out) == {"a": 'x "y" z', "n": 12}

    def test_valid_json_untouched(self):
        from ingest.worker import _parse_json_content
        src = {"title": 'already "escaped"', "n": 1}
        parsed, err = _parse_json_content(json.dumps(src, ensure_ascii=False))
        assert err is None and parsed == src

    def test_garbage_still_fails(self):
        from ingest.worker import _parse_json_content
        parsed, err = _parse_json_content("this is not json at all")
        assert parsed is None and err.startswith("json_parse")

    def test_unrepairable_braces_still_fail(self):
        from ingest.worker import _parse_json_content
        parsed, err = _parse_json_content('{"a": "b",}')
        assert parsed is None and err.startswith("json_parse")

    # ── Real glm-5.3-flash replies (U5a forensics, docs/analysis/u5a-forensics.md) ──
    # Fixtures are verbatim `message.content` of real responses captured on
    # 2026-12-05. a1 replies parsed cleanly; the four a2 replies carry
    # unescaped ASCII quotes inside Chinese values.

    FIXTURES = LOOM_ROOT / "tests" / "fixtures" / "glm53"

    @pytest.mark.parametrize("name", [
        "connecting-energy-use-to-scientific-output-with-s.a2",
        "am-i-a-design-engineer.a2",
        "india-is-on-the-move.a2",
        "the-economy-is-a-hostage-situation.a2",
    ])
    def test_real_broken_reply_is_repaired(self, name):
        """Every real broken reply must parse after repair, values intact."""
        from ingest.worker import _parse_json_content
        raw = (self.FIXTURES / name).read_text(encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            json.loads(raw)  # guard: fixture really is broken JSON
        parsed, err = _parse_json_content(raw)
        assert err is None, f"{name}: expected repair, got {err}"
        assert parsed["title_en"] and parsed["summary_zh"], "top-level keys must survive"

    @pytest.mark.parametrize("name", [
        "connecting-energy-use-to-scientific-output-with-s.a1",
        "the-us-utterly-predictably-has-lost-measles-elimi.a1",
        "i-dont-enjoy-being-pampered.a1", "i-dont-enjoy-being-pampered.a2",
        "am-i-a-design-engineer.a1", "the-economy-is-a-hostage-situation.a1",
        "india-is-on-the-move.a1",
    ])
    def test_real_clean_reply_is_untouched(self, name):
        """Clean replies keep parsing and keep every value byte-identical."""
        from ingest.worker import _parse_json_content
        raw = (self.FIXTURES / name).read_text(encoding="utf-8")
        parsed, err = _parse_json_content(raw)
        assert err is None and parsed == json.loads(raw)

    def test_real_hostage_title_keeps_quote_then_colon(self):
        """hostage a2: `"人质困局":` inside title_zh must not be read as the terminator."""
        from ingest.worker import _parse_json_content
        raw = (self.FIXTURES / "the-economy-is-a-hostage-situation.a2").read_text(encoding="utf-8")
        parsed, err = _parse_json_content(raw)
        assert err is None, f"hostage a2 must be repaired, got {err}"
        assert parsed["title_zh"] == (
            'AI经济沦为"人质困局":黄仁勋丑闻复职暴露硅谷道德底线崩塌'
        )
        assert parsed["summary_zh"].startswith("《大西洋月刊》专栏作家Charlie Warzel")
        assert parsed["title_en"].startswith("'The Economy Is a Hostage Situation'")
        assert len(parsed["key_insights"]) == 5 and parsed["quality_score"] == 0.72

    def test_inner_quote_before_colon_synthetic(self):
        """`"X":Y` is the one pattern the old heuristic mis-read as a terminator."""
        from ingest.worker import repair_json_quotes
        raw = '{"a": "他说"人质经济":就是这样", "b": "好"}'
        assert json.loads(repair_json_quotes(raw)) == {"a": '他说"人质经济":就是这样', "b": "好"}

# ── A: curation timeout is config-driven ──────────────────────

class TestCurationTimeoutConfig:
    def test_timeout_in_config(self):
        v = pr.cfg_get("curation.timeout_seconds", 600)
        assert isinstance(v, int) and v >= 300, "curation.timeout_seconds must be an int >= 300"

    def test_llm_curate_uses_configured_timeout_by_default(self, monkeypatch):
        """llm_curate() with no explicit timeout must pass curation.timeout_seconds to _llm_curate_once."""
        import curator
        seen = {}

        def fake_once(candidates, top_n, entry, timeout, revision_notes=""):
            seen["timeout"] = timeout
            return [{"title_en": "x"}]

        monkeypatch.setattr(curator, "_llm_curate_once", fake_once)
        monkeypatch.setattr(curator, "_resolve_tier", lambda p: [{"name": "fake"}])
        curator.llm_curate([{"title_en": "x"}], top_n=1)
        assert seen["timeout"] == int(pr.cfg_get("curation.timeout_seconds", 600))
        assert seen["timeout"] >= 300

    def test_explicit_timeout_overrides_config(self, monkeypatch):
        import curator
        seen = {}

        def fake_once(candidates, top_n, entry, timeout, revision_notes=""):
            seen["timeout"] = timeout
            return []

        monkeypatch.setattr(curator, "_llm_curate_once", fake_once)
        monkeypatch.setattr(curator, "_resolve_tier", lambda p: [{"name": "fake"}])
        curator.llm_curate([{"title_en": "x"}], top_n=1, timeout=42)
        assert seen["timeout"] == 42

    def test_inline_digest_script_passes_configured_timeout(self):
        import inspect
        src = inspect.getsource(pr.step_digest)
        assert "curation_timeout()" in src, "inline digest script must pass the config-driven timeout"


# ── B: degraded digest must NOT advance state ─────────────────

def _run_curator_main(argv, monkeypatch, n_articles=5, llm_raises=True):
    """Run curator.main() with argv; return (save_called, stderr_text)."""
    import curator
    calls = {"save": 0}

    def fake_save(ts):
        calls["save"] += 1

    arts = [{"title_en": f"a{i}", "summary_zh": "s" * 50, "quality_score": 0.9}
            for i in range(n_articles)]
    monkeypatch.setattr(curator, "save_digest_state", fake_save)
    monkeypatch.setattr(curator, "get_curated_articles", lambda **k: list(arts))
    monkeypatch.setattr(curator, "load_digest_state", lambda: None)
    monkeypatch.setattr(curator, "_strip_internal_fields", lambda a: a)

    def fake_curate(cands, top_n=10, provider=None, timeout=120, revision_notes=""):
        if llm_raises:
            raise curator.CuratorError("LLM curation returned no valid selections")
        return list(cands)[:top_n]

    monkeypatch.setattr(curator, "llm_curate", fake_curate)
    monkeypatch.setattr(curator, "_editorial_review",
                        lambda a, c, top_n=10: (a, {"verdict": "PASS", "violations": []}))
    monkeypatch.setattr(sys, "argv", ["curator.py"] + argv)
    buf = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(buf):
        curator.main()
    return calls["save"], buf.getvalue()


class TestDegradedDoesNotAdvanceState:
    def test_degraded_digest_does_not_save_state(self, monkeypatch):
        saved, err = _run_curator_main(["--since-last"], monkeypatch, llm_raises=True)
        assert saved == 0, "degraded (CuratorError fallback) digest must NOT advance digest-state"
        assert "不推进" in err, "degraded path must print a visible warning"

    def test_healthy_digest_saves_state(self, monkeypatch):
        saved, _ = _run_curator_main(["--since-last"], monkeypatch, llm_raises=False)
        assert saved == 1, "non-degraded digest with >=3 articles must advance digest-state"

    def test_healthy_but_too_few_articles_does_not_save(self, monkeypatch):
        saved, _ = _run_curator_main(["--since-last"], monkeypatch, n_articles=2, llm_raises=False)
        assert saved == 0

    def test_inline_digest_script_degraded_does_not_save(self, env, monkeypatch):
        """End-to-end: the inline script run with a curator that raises CuratorError
        must not call save_digest_state (the script is exec'd in-process)."""
        import curator
        cfg = {"pipeline": {"digest": {"min_chars": 500}, }, "curation": {"timeout_seconds": 600}}
        arts = [{"title_en": f"a{i}", "summary_zh": "s" * 200, "quality_score": 0.9,
                 "source": f"s{i}", "url": f"https://x/{i}", "title_zh": "t",
                 "date": "2026-11-30", "category": "eng", "tags": [], "key_insights": ["k"]}
                for i in range(8)]
        calls = {"save": 0}
        monkeypatch.setattr(pr, "_load_yaml_config", lambda: cfg)
        monkeypatch.setattr(curator, "get_curated_articles_since", lambda ts, top_n=50: list(arts))
        monkeypatch.setattr(curator, "load_digest_state", lambda: "2026-11-20 00:00:00")
        monkeypatch.setattr(curator, "llm_curate",
                            lambda *a, **k: (_ for _ in ()).throw(
                                curator.CuratorError("LLM curation returned no valid selections")))
        monkeypatch.setattr(curator, "save_digest_state", lambda ts: calls.__setitem__("save", 1))
        monkeypatch.setattr(pr, "_run_child", lambda cmd, timeout=None, cwd=None: _exec_inline(cmd))
        ok = pr.step_digest(True, {})
        assert ok is True
        assert calls["save"] == 0, "degraded inline digest must NOT call save_digest_state"

    def test_inline_digest_script_healthy_saves(self, env, monkeypatch):
        import curator
        # Fixture digest renders ~450 chars (8 mocked summaries); min_chars is a
        # config value (R1), set below that so the healthy path under test is the
        # save+write path, not the tiny-digest refusal path.
        cfg = {"pipeline": {"digest": {"min_chars": 300}}, "curation": {"timeout_seconds": 600}}
        arts = [{"title_en": f"a{i}", "summary_zh": "s" * 200, "quality_score": 0.9,
                 "source": f"s{i}", "url": f"https://x/{i}", "title_zh": "t",
                 "date": "2026-11-30", "category": "eng", "tags": [], "key_insights": ["k"]}
                for i in range(8)]
        calls = {"save": 0}
        monkeypatch.setattr(pr, "_load_yaml_config", lambda: cfg)
        monkeypatch.setattr(curator, "get_curated_articles_since", lambda ts, top_n=50: list(arts))
        monkeypatch.setattr(curator, "load_digest_state", lambda: "2026-11-20 00:00:00")
        monkeypatch.setattr(curator, "llm_curate", lambda cands, top_n=10, timeout=120, **k: list(cands)[:top_n])
        monkeypatch.setattr(curator, "save_digest_state", lambda ts: calls.__setitem__("save", 1))
        monkeypatch.setattr(pr, "_run_child", lambda cmd, timeout=None, cwd=None: _exec_inline(cmd))
        ok = pr.step_digest(True, {})
        assert ok is True
        assert calls["save"] == 1, "healthy inline digest with >=3 articles must save state"


def _exec_inline(cmd):
    """Execute the inline '-c' digest script in-process so monkeypatches are visible."""
    code = cmd[cmd.index("-c") + 1]
    out, err = io.StringIO(), io.StringIO()
    old_argv = sys.argv
    sys.argv = ["-c"]
    rc = 0
    try:
        g = {"__name__": "__main__"}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            exec(compile(code, "<digest_script>", "exec"), g)
    except SystemExit as e:
        rc = e.code or 0
    finally:
        sys.argv = old_argv
    return subprocess.CompletedProcess(cmd, rc, out.getvalue(), err.getvalue())


# ── RC5: smart_runner helper path resolution (2026-12-02 incident) ──
# smart_runner.sh lives in scripts/ingest/, so SCRIPT_DIR == scripts/ingest.
# check_pending() referenced "$SCRIPT_DIR/ingest/count_pending.py" — a doubled
# path that never existed. python3 exited 2 with "No such file or directory"
# (stderr swallowed into the parent's PIPE), check_pending returned "", the
# numeric guard `[ "$pending" -le 0 ]` errored instead of breaking, and the
# runner spun on "⏳  pending" forever while the queue stayed at 68 tasks.

class TestSmartRunnerHelperPaths:
    def _check_pending_expr(self) -> str:
        text = (SCRIPTS_DIR / "ingest" / "smart_runner.sh").read_text()
        m = re.search(r"check_pending\(\)\s*\{\s*\n\s*(.+?)\n\s*\}", text)
        assert m, "check_pending() not found in smart_runner.sh"
        return m.group(1).strip()

    def test_check_pending_returns_a_count(self, tmp_path):
        """Executing the real check_pending body must print the pending count.

        Uses a temp DB with exactly 2 pending rows so the assertion is about
        behaviour (a number comes out) not about the text of the command.
        """
        db = tmp_path / "queue.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE ingest_tasks (id INTEGER PRIMARY KEY, status TEXT)")
        conn.executemany("INSERT INTO ingest_tasks (status) VALUES (?)",
                         [("pending",), ("pending",), ("done",)])
        conn.commit()
        conn.close()

        expr = self._check_pending_expr()
        # Substitute the uv-based interpreter with the local python3: this test
        # is about path resolution, not about interpreter bootstrap.
        harness = (
            f'source {SCRIPTS_DIR}/lib_config.sh\n'
            f'SCRIPT_DIR={SCRIPTS_DIR / "ingest"}\n'
            f'DB={db}\n'
            'loom_py() { python3 "$@"; }\n'
            f'{expr}\n'
        )
        out = subprocess.run(["bash", "-c", harness], capture_output=True, text=True)
        assert out.returncode == 0, (
            f"check_pending failed (rc={out.returncode}); stderr={out.stderr[-300:]}")
        assert out.stdout.strip() == "2", (
            f"check_pending printed {out.stdout!r} (stderr={out.stderr[-300:]!r}); "
            "expected the pending count 2")

    def test_every_script_dir_reference_exists(self):
        """No '$SCRIPT_DIR/...' reference may point at a missing file."""
        text = (SCRIPTS_DIR / "ingest" / "smart_runner.sh").read_text()
        refs = re.findall(r'"\$SCRIPT_DIR/([^"$\s]+)"', text)
        assert refs, "no $SCRIPT_DIR file references found — test would be vacuous"
        missing = [r for r in refs if not (SCRIPTS_DIR / "ingest" / r).exists()]
        assert missing == [], f"smart_runner.sh references missing files: {missing}"


class TestCountPendingFailsLoudly:
    """count_pending.py must never answer '0' for an unusable database:
    a silent 0 makes the runner print '✅ All tasks complete!' (R5/R7)."""

    def test_missing_db_exits_nonzero(self, tmp_path):
        from ingest import count_pending
        missing = tmp_path / "nope.db"
        with patch.object(sys, "argv", ["count_pending.py", str(missing)]):
            rc = count_pending.main()
        assert rc != 0, "missing database must be a hard failure, not a count of 0"
        assert not missing.exists(), "must not create an empty DB as a side effect"

    def test_missing_table_exits_nonzero(self, tmp_path):
        from ingest import count_pending
        db = tmp_path / "empty.db"
        sqlite3.connect(str(db)).close()
        with patch.object(sys, "argv", ["count_pending.py", str(db)]):
            rc = count_pending.main()
        assert rc != 0, "DB without ingest_tasks table must fail loudly"


class TestIngestTaskIdObservability:
    """Every ingest outcome must be loggable against its DB row (R10).

    2026-12-02: parallel_runner logged task_id=null for every completed task,
    so a failure could not be correlated with the ingest_tasks row it came
    from. The result dict simply never carried the id.
    """

    def _queue_with_one_pending_task(self, tmp_path):
        """Create a DB with exactly one pending task; return (db, id)."""
        from ingest.task_queue import TaskQueue
        db = tmp_path / "queue.db"
        q = TaskQueue(str(db))
        article = tmp_path / "art.md"
        article.write_text("# Title\n\nbody")
        q.init_queue([str(article)])
        row = q._conn.execute(
            "SELECT id FROM ingest_tasks WHERE status = 'pending'").fetchone()
        q.close()
        assert row is not None, "no pending task was created"
        return db, row[0]

    def _success_result(self, **kw):
        return {"success": True, "result": {"title_en": "Title"},
                "input_tokens": 1, "output_tokens": 2, "latency_ms": 5}

    def _failure_result(self, **kw):
        return {"success": False, "error": "boom", "error_log": [],
                "input_tokens": 0, "output_tokens": 0, "latency_ms": 1}

    def test_completed_task_reports_its_id(self, tmp_path, monkeypatch):
        from ingest import parallel_runner as pr
        from ingest import worker

        db, task_id = self._queue_with_one_pending_task(tmp_path)
        monkeypatch.setattr(pr, "DB_PATH", db)
        monkeypatch.setattr(worker, "call_llm", self._success_result)
        monkeypatch.setattr("ingest.wiki_writer.write_ingest_result", lambda r: [])
        monkeypatch.setattr("ingest.wiki_writer.append_log", lambda **kw: None)

        out = pr.work_one_task("http://x", "m", 10, 1, provider="deepseek")
        assert out.get("success") is True, out
        assert out.get("task_id") == task_id, (
            f"work_one_task must report the claimed task id, got {out.get('task_id')!r}"
        )

    def test_failed_task_reports_its_id(self, tmp_path, monkeypatch):
        from ingest import parallel_runner as pr
        from ingest import worker

        db, task_id = self._queue_with_one_pending_task(tmp_path)
        monkeypatch.setattr(pr, "DB_PATH", db)
        monkeypatch.setattr(worker, "call_llm", self._failure_result)
        monkeypatch.setattr("ingest.error_logger.log_failure", lambda **kw: None)

        out = pr.work_one_task("http://x", "m", 10, 1, provider="deepseek")
        assert out.get("success") is False, out
        assert out.get("task_id") == task_id, (
            f"failed task must report its id, got {out.get('task_id')!r}"
        )
