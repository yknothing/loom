"""
test_e2e_push.py — Unit 5: pipeline step 6 (push) and the e2e evidence artifact.

Observable contract:
  step_push   no real digest file → nothing sent, no digest-sent.json (red line)
              notify degraded     → digest-sent.json status=degraded, push.ok False
              notify sent         → digest-sent.json status=pushed, message = title + link + Top N
  e2e file    one record per step {ok, counts, duration_ms, error?} + run_id/started_at/finished_at
              a crash mid-run still writes the steps that completed (best-effort)
              --step <single> runs do not overwrite the day's evidence
"""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import notify  # noqa: E402
import pipeline_runner as pr  # noqa: E402

DIGEST = ("🧠 **Cognitive Flywheel 洞见精选** (2026-12-03)\n\n"
          "_最近 1 天 | Top 7_\n\n**1. A great title**\n🔗 https://example.com/a\nsummary\n" + "x" * 900)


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
    """Isolated pipeline: tmp DB/dirs, lock always granted, no network."""
    e = {"db": _mk_db(tmp_path), "tmp": tmp_path}
    e["wiki"] = tmp_path / "wiki"
    (e["wiki"] / "daily").mkdir(parents=True)
    e["raw"] = tmp_path / "raw" / "rss"
    e["raw"].mkdir(parents=True)
    monkeypatch.setattr(pr, "DB_PATH", e["db"])
    monkeypatch.setattr(pr, "RAW_DIR", e["raw"])
    monkeypatch.setattr(pr, "WIKI_DIR", e["wiki"])
    monkeypatch.setattr(pr, "PID_FILE", tmp_path / "pipeline.pid")
    monkeypatch.setattr(pr, "LOG_DIR", tmp_path)
    monkeypatch.setattr(pr, "PIPELINE_LOG", tmp_path / "pipeline.log")
    monkeypatch.setenv("LOOM_LOG_DIR", str(tmp_path))
    monkeypatch.setattr(pr, "_advance_digest_state", lambda reason="": None)
    monkeypatch.setattr(pr, "_reset_stale_pipeline_state", lambda: None)
    monkeypatch.setattr(pr, "_write_pid", lambda: None)
    monkeypatch.setattr(pr, "_remove_pid", lambda: None)
    monkeypatch.setattr(pr, "_acquire_runner_lock", lambda: True)
    monkeypatch.setattr(pr, "_release_runner_lock", lambda: None)
    monkeypatch.setattr(pr, "_apply_no_proxy_hosts", lambda hosts: None)
    monkeypatch.setattr(pr, "_load_network_config", lambda: {})
    monkeypatch.setattr(pr, "_shutdown_requested", False)
    monkeypatch.setattr(pr, "_active_children", [])
    pr._ensure_pipeline_state_table()
    e["digest"] = pr._today_digest_path()
    e["sent_file"] = tmp_path / "digest-sent.json"
    e["e2e_file"] = tmp_path / f"e2e-{pr.TZ.today().strftime('%Y%m%d')}.json"
    yield e


@pytest.fixture
def sent(monkeypatch):
    """Capture what step_push hands to Telegram; never sends."""
    calls = []

    def _install(result):
        def fake(text):
            calls.append(text)
            return result
        monkeypatch.setattr(pr.notify, "notify", fake)
    _install.calls = calls
    return _install


def _happy_steps(monkeypatch):
    monkeypatch.setattr(pr, "step_fetch_rss", lambda: True)
    monkeypatch.setattr(pr, "step_enqueue", lambda: {"pending": 0, "done": 0, "failed": 0, "total": 0})
    monkeypatch.setattr(pr, "step_sync_vault", lambda: True)
    monkeypatch.setattr(pr, "step_digest", lambda ok, st: True)


# ── step 6: push ──────────────────────────────────────────────

class TestPush:
    def test_no_digest_file_means_no_push_and_no_sent_file(self, env, sent, monkeypatch):
        def must_not_be_called(text):
            raise AssertionError("push must not send when the digest file is missing")
        monkeypatch.setattr(pr.notify, "notify", must_not_be_called)
        res = pr.step_push(env["digest"])
        assert res["ok"] is False
        assert not env["sent_file"].exists(), "red line: no sent record without a digest"
        assert not env["digest"].exists()

    def test_digest_vanishing_after_the_check_does_not_crash_the_run(self, env, sent, monkeypatch):
        """Failure-mode path: file exists at the check, gone at the read."""
        env["digest"].write_text(DIGEST)

        def vanish(self):
            self.unlink()
            raise FileNotFoundError(self.name)
        monkeypatch.setattr(pr, "_digest_push_message", lambda p: vanish(env["digest"]))
        monkeypatch.setattr(pr.notify, "notify",
                            lambda t: (_ for _ in ()).throw(AssertionError("must not send")))
        res = pr.step_push(env["digest"])
        assert res["ok"] is False and "digest_unreadable" in res["error"]
        assert not env["sent_file"].exists()

    def test_stub_digest_is_treated_as_missing(self, env, sent, monkeypatch):
        """A degradation stub on disk is not a digest: nothing is pushed."""
        env["digest"].write_text("📭 今日无新内容入库。")
        monkeypatch.setattr(pr.notify, "notify",
                            lambda t: (_ for _ in ()).throw(AssertionError("stub was pushed")))
        res = pr.step_push(env["digest"])
        assert res["ok"] is False
        assert not env["sent_file"].exists()

    def test_sent_records_pushed(self, env, sent):
        env["digest"].write_text(DIGEST)
        sent(notify.NotifyResult("sent", message_id=42))
        res = pr.step_push(env["digest"])
        assert res["ok"] is True
        doc = json.loads(env["sent_file"].read_text())
        assert doc["status"] == "pushed"
        assert doc["digest"] == str(env["digest"])
        assert doc["run_id"] == pr.RUN_ID and doc["time"]
        assert doc["message_id"] == 42

    def test_message_is_title_link_and_quality_line(self, env, sent):
        env["digest"].write_text(DIGEST)
        sent(notify.NotifyResult("sent", message_id=1))
        pr.step_push(env["digest"])
        (text,) = sent.calls
        assert "Cognitive Flywheel 洞见精选" in text
        assert "https://example.com/a" in text
        assert "Top 7" in text
        assert "summary" not in text, "push is a summary, not the digest body"

    def test_degraded_is_recorded_as_degraded_not_pushed(self, env, sent):
        env["digest"].write_text(DIGEST)
        sent(notify.NotifyResult("degraded", error="alerts.chat_id is empty"))
        res = pr.step_push(env["digest"])
        assert res["ok"] is False
        doc = json.loads(env["sent_file"].read_text())
        assert doc["status"] == "degraded"
        assert doc["error"] == "alerts.chat_id is empty"

    def test_disabled_switch_is_recorded_as_disabled(self, env, sent):
        env["digest"].write_text(DIGEST)
        sent(notify.NotifyResult("disabled"))
        res = pr.step_push(env["digest"])
        assert json.loads(env["sent_file"].read_text())["status"] == "disabled"


# ── e2e artifact ──────────────────────────────────────────────

class TestE2E:
    def test_full_run_records_every_step_with_the_required_shape(self, env, sent, monkeypatch):
        _happy_steps(monkeypatch)
        env["digest"].write_text(DIGEST)
        sent(notify.NotifyResult("sent", message_id=1))
        assert pr.run_pipeline() == 0
        doc = json.loads(env["e2e_file"].read_text())
        assert doc["run_id"] == pr.RUN_ID
        assert doc["started_at"] and doc["finished_at"]
        for step in ("fetch", "enqueue", "ingest", "sync", "digest", "push"):
            rec = doc[step]
            assert isinstance(rec["ok"], bool), step
            assert isinstance(rec["duration_ms"], int) and rec["duration_ms"] >= 0, step
            assert isinstance(rec["counts"], dict), step
        assert doc["push"]["ok"] is True and doc["digest"]["ok"] is True
        assert doc["enqueue"]["counts"]["total"] == 0

    def test_push_ok_is_false_when_alerts_are_degraded(self, env, sent, monkeypatch):
        _happy_steps(monkeypatch)
        env["digest"].write_text(DIGEST)
        sent(notify.NotifyResult("degraded", error="alerts.chat_id is empty"))
        pr.run_pipeline()
        doc = json.loads(env["e2e_file"].read_text())
        assert doc["push"]["ok"] is False
        assert "alerts.chat_id" in doc["push"]["error"]

    def test_crash_mid_run_still_writes_completed_steps(self, env, sent, monkeypatch):
        monkeypatch.setattr(pr, "step_fetch_rss", lambda: True)

        def boom():
            raise RuntimeError("db locked")
        monkeypatch.setattr(pr, "step_enqueue", boom)
        assert pr.run_pipeline() == 1
        doc = json.loads(env["e2e_file"].read_text())
        assert doc["fetch"]["ok"] is True
        assert doc["enqueue"]["ok"] is False
        assert "db locked" in doc["enqueue"]["error"]
        assert "digest" not in doc, "steps that never ran must not be reported"

    def test_failed_digest_is_reported_and_not_pushed(self, env, sent, monkeypatch):
        _happy_steps(monkeypatch)
        monkeypatch.setattr(pr, "step_digest", lambda ok, st: False)
        assert pr.run_pipeline() == 1
        doc = json.loads(env["e2e_file"].read_text())
        assert doc["digest"]["ok"] is False
        assert doc["push"]["ok"] is False
        assert not env["sent_file"].exists()

    def test_fetch_failure_records_false_for_fetch(self, env, sent, monkeypatch):
        monkeypatch.setattr(pr, "step_fetch_rss", lambda: False)
        assert pr.run_pipeline() == 1
        doc = json.loads(env["e2e_file"].read_text())
        assert doc["fetch"]["ok"] is False
        assert "enqueue" not in doc

    def test_e2e_file_does_not_depend_on_the_checkpoint_db(self, env, sent, monkeypatch):
        """An unusable checkpoint DB degrades _checkpoint to a WARNING; the e2e
        file is plain JSON and must still be written (R5: audit loss ≠ no delivery)."""
        """The e2e writer touches no DB: with every sqlite connection failing it
        still produces the file. (A wholly corrupt DB does kill the run's own
        summary queries — that is the runner's existing behaviour, not this unit's.)"""
        def no_sqlite(*a, **k):
            raise sqlite3.DatabaseError("file is not a database")
        monkeypatch.setattr(pr.sqlite3, "connect", no_sqlite)
        trace = pr._E2eTrace("run-x")
        trace.record("digest", True, duration_ms=3)
        assert trace.write() == env["e2e_file"]
        assert json.loads(env["e2e_file"].read_text())["digest"] == {
            "ok": True, "counts": {}, "duration_ms": 3}

    def test_blocked_e2e_path_does_not_change_the_runs_exit_code(self, env, sent, monkeypatch):
        """Failure-mode path: the e2e path cannot be written (a directory sits where
        the file should go). Evidence loss must not alter the run's result."""
        _happy_steps(monkeypatch)
        env["e2e_file"].mkdir()          # a directory: write_text on it raises IsADirectoryError
        assert pr.run_pipeline() == 0, "a failed evidence write must not change the run's exit"

    def test_single_step_run_leaves_the_days_evidence_untouched(self, env, sent, monkeypatch):
        env["e2e_file"].write_text('{"run_id": "earlier"}')
        monkeypatch.setattr(pr, "step_digest", lambda ok, st: True)
        pr.run_pipeline(single_step="digest")
        assert json.loads(env["e2e_file"].read_text()) == {"run_id": "earlier"}

    def test_resume_marks_steps_it_did_not_run_as_skipped(self, env, sent, monkeypatch):
        _happy_steps(monkeypatch)
        pr._checkpoint("fetch", "completed")
        monkeypatch.setattr(pr, "step_fetch_rss",
                            lambda: (_ for _ in ()).throw(AssertionError("fetch must not rerun")))
        pr.run_pipeline(resume=True)
        doc = json.loads(env["e2e_file"].read_text())
        assert doc["fetch"] == {"ok": True, "skipped": True, "counts": {}, "duration_ms": 0}
        assert doc["enqueue"]["ok"] is True and "skipped" not in doc["enqueue"]
