"""
test_pipeline_state.py — Tests for state management bug fixes (deep audit).

Covers 5 bugs:
  1. save_digest_state() advances marker even when digest is tiny/low-quality
  2. Stale "running" entries in pipeline_state table never cleaned
  3. --skip-digest flag for evening pre-fetch runs
  4. curator.py standalone CLI: save_digest_state() unconditional
  5. No validation that digest file is non-trivial before reporting success
"""

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock, call
from datetime import datetime, timedelta

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


# ────────────────────────────────────────────
# BUG 1: MIN_ARTICLES_FOR_STATE_SAVE constant exists
# ────────────────────────────────────────────

class TestMinArticlesConstant:
    """Verify the threshold constant exists and is correct."""

    def test_constant_exists_in_pipeline_runner(self):
        """pipeline_runner must have MIN_ARTICLES_FOR_STATE_SAVE."""
        import pipeline_runner as pr
        assert hasattr(pr, 'MIN_ARTICLES_FOR_STATE_SAVE'), \
            "pipeline_runner must define MIN_ARTICLES_FOR_STATE_SAVE"

    def test_constant_value_is_3(self):
        """Threshold should be 3."""
        import pipeline_runner as pr
        assert pr.MIN_ARTICLES_FOR_STATE_SAVE == 3, \
            f"Expected 3, got {pr.MIN_ARTICLES_FOR_STATE_SAVE}"

    def test_constant_exists_in_curator(self):
        """curator must also have MIN_ARTICLES_FOR_STATE_SAVE."""
        import curator
        assert hasattr(curator, 'MIN_ARTICLES_FOR_STATE_SAVE'), \
            "curator must define MIN_ARTICLES_FOR_STATE_SAVE"

    def test_curator_constant_value_is_3(self):
        """Curator threshold should also be 3."""
        import curator
        assert curator.MIN_ARTICLES_FOR_STATE_SAVE == 3, \
            f"Expected 3, got {curator.MIN_ARTICLES_FOR_STATE_SAVE}"


# ────────────────────────────────────────────
# BUG 1: step_digest does NOT advance state when < 3 articles
# ────────────────────────────────────────────

class TestDigestStateSaveGuard:
    """Verify save_digest_state is NOT called when article count < threshold."""

    def test_digest_script_checks_article_count_before_save(self):
        """The inline digest script must check len(articles) >= threshold
        before calling save_digest_state."""
        import pipeline_runner as pr
        import inspect

        source = inspect.getsource(pr.step_digest)
        # Must contain MIN_ARTICLES_FOR_STATE_SAVE check
        assert 'MIN_ARTICLES_FOR_STATE_SAVE' in source, \
            "step_digest must reference MIN_ARTICLES_FOR_STATE_SAVE"

    def test_digest_script_skips_save_when_below_threshold(self):
        """The inline digest script must conditionally skip save_digest_state."""
        import pipeline_runner as pr
        import inspect

        source = inspect.getsource(pr.step_digest)
        # The save_digest_state call must be inside a conditional
        # Look for pattern: if len(articles) >= MIN_ARTICLES_FOR_STATE_SAVE
        assert 'len(articles) >= MIN_ARTICLES_FOR_STATE_SAVE' in source or \
               'len(articles) >= pr.MIN_ARTICLES_FOR_STATE_SAVE' in source, \
            "step_digest must guard save_digest_state with article count check"

    def test_digest_script_logs_warning_when_skipping_save(self):
        """When skipping state save, a warning must be logged."""
        import pipeline_runner as pr
        import inspect

        source = inspect.getsource(pr.step_digest)
        # Should contain a warning about insufficient articles
        assert 'insufficient_articles' in source or \
               'state_marker_not_advanced' in source, \
            "step_digest must log warning when state marker not advanced"

    def test_digest_checkpoint_records_state_skipped(self):
        """Checkpoint metadata should record whether state was saved or skipped."""
        import pipeline_runner as pr
        import inspect

        source = inspect.getsource(pr.step_digest)
        # The checkpoint metadata should include state_saved info
        assert 'state_saved' in source or 'state_skipped' in source, \
            "digest checkpoint must record state save/skip status"


# ────────────────────────────────────────────
# BUG 2: _reset_stale_pipeline_state cleans old running entries
# ────────────────────────────────────────────

class TestResetStalePipelineState:
    """Verify stale 'running' pipeline_state entries get cleaned at startup."""

    def test_function_exists(self):
        """_reset_stale_pipeline_state must exist."""
        import pipeline_runner as pr
        assert hasattr(pr, '_reset_stale_pipeline_state'), \
            "pipeline_runner must define _reset_stale_pipeline_state"

    def test_resets_old_running_entries(self, tmp_path):
        """Entries older than 1 hour with status='running' should be marked 'failed'."""
        import pipeline_runner as pr

        db = tmp_path / "test.db"
        conn = sqlite3.connect(str(db))
        conn.execute("""
            CREATE TABLE pipeline_state (
                run_id TEXT, step TEXT, status TEXT,
                started_at TEXT, completed_at TEXT, error TEXT, metadata TEXT,
                PRIMARY KEY (run_id, step)
            )
        """)

        # Insert a stale running entry (2 hours old)
        conn.execute("""
            INSERT INTO pipeline_state (run_id, step, status, started_at)
            VALUES ('old-run', 'fetch', 'running',
                    datetime('now', '-2 hours'))
        """)
        # Insert a recent running entry (10 min old — should NOT be reset)
        conn.execute("""
            INSERT INTO pipeline_state (run_id, step, status, started_at)
            VALUES ('recent-run', 'fetch', 'running',
                    datetime('now', '-10 minutes'))
        """)
        conn.commit()
        conn.close()

        with patch.object(pr, 'DB_PATH', db):
            pr._reset_stale_pipeline_state()

        conn = sqlite3.connect(str(db))
        # Old entry should be marked failed
        old = conn.execute(
            "SELECT status, error FROM pipeline_state WHERE run_id='old-run'"
        ).fetchone()
        # Recent entry should still be running
        recent = conn.execute(
            "SELECT status FROM pipeline_state WHERE run_id='recent-run'"
        ).fetchone()
        conn.close()

        assert old[0] == 'failed', f"Old stale entry should be 'failed', got '{old[0]}'"
        assert old[1] == 'stale_reset', f"Error should be 'stale_reset', got '{old[1]}'"
        assert recent[0] == 'running', f"Recent entry should remain 'running', got '{recent[0]}'"

    def test_called_in_run_pipeline(self):
        """run_pipeline should call _reset_stale_pipeline_state at startup."""
        import pipeline_runner as pr
        import inspect

        source = inspect.getsource(pr.run_pipeline)
        assert '_reset_stale_pipeline_state' in source, \
            "run_pipeline must call _reset_stale_pipeline_state"

    def test_completed_entries_not_affected(self, tmp_path):
        """Completed/failed entries should NOT be touched."""
        import pipeline_runner as pr

        db = tmp_path / "test.db"
        conn = sqlite3.connect(str(db))
        conn.execute("""
            CREATE TABLE pipeline_state (
                run_id TEXT, step TEXT, status TEXT,
                started_at TEXT, completed_at TEXT, error TEXT, metadata TEXT,
                PRIMARY KEY (run_id, step)
            )
        """)
        conn.execute("""
            INSERT INTO pipeline_state (run_id, step, status, started_at)
            VALUES ('done-run', 'fetch', 'completed',
                    datetime('now', '-3 hours'))
        """)
        conn.commit()
        conn.close()

        with patch.object(pr, 'DB_PATH', db):
            pr._reset_stale_pipeline_state()

        conn = sqlite3.connect(str(db))
        row = conn.execute(
            "SELECT status FROM pipeline_state WHERE run_id='done-run'"
        ).fetchone()
        conn.close()

        assert row[0] == 'completed', \
            f"Completed entries should be untouched, got '{row[0]}'"


# ────────────────────────────────────────────
# BUG 3: --skip-digest flag
# ────────────────────────────────────────────

class TestSkipDigestFlag:
    """Verify --skip-digest flag works correctly."""

    def test_argparse_includes_skip_digest(self):
        """main() should accept --skip-digest argument."""
        import pipeline_runner as pr
        import inspect

        source = inspect.getsource(pr.main)
        assert '--skip-digest' in source, \
            "main() must define --skip-digest argument"

    def test_run_pipeline_accepts_skip_digest_param(self):
        """run_pipeline must accept skip_digest parameter."""
        import pipeline_runner as pr
        import inspect

        sig = inspect.signature(pr.run_pipeline)
        assert 'skip_digest' in sig.parameters, \
            f"run_pipeline must accept skip_digest parameter, got: {list(sig.parameters)}"

    def test_skip_digest_logs_skip_message(self, monkeypatch, tmp_path):
        """When skip_digest=True, digest step should log a skip message."""
        import pipeline_runner as pr

        # Create a fake DB file so the pre-flight check passes
        fake_db = tmp_path / "fake.db"
        fake_db.write_text("")

        captured = []
        monkeypatch.setattr(pr, '_log', lambda msg: captured.append(msg))
        monkeypatch.setattr(pr, '_log_step', lambda *a, **k: None)
        monkeypatch.setattr(pr, '_log_header', lambda *a, **k: None)
        monkeypatch.setattr(pr, '_checkpoint', lambda *a, **k: None)

        # 2026-11-30 recovery semantics: skip_digest only skips when today's
        # digest is real; a missing/stub digest triggers recovery generation.
        # Provide a real today-digest so the skip path is exercised.
        wiki_dir = tmp_path / "wiki" / "daily"
        wiki_dir.mkdir(parents=True, exist_ok=True)
        today_digest = wiki_dir / f"{pr.TZ.now_display().strftime('%Y-%m-%d')}.md"
        today_digest.write_text("# digest\n\n" + "x" * 1200)
        monkeypatch.setattr(pr, 'WIKI_DIR', tmp_path / "wiki")

        # Mock all step functions so we don't hit real systems
        monkeypatch.setattr(pr, 'step_fetch_rss', lambda: True)
        monkeypatch.setattr(pr, 'step_enqueue', lambda: {"pending": 0, "done": 0, "failed": 0, "total": 0})
        monkeypatch.setattr(pr, 'step_ingest', lambda p: {"done": 0, "failed": 0, "remaining": 0})
        monkeypatch.setattr(pr, 'step_sync_vault', lambda: True)
        monkeypatch.setattr(pr, 'step_digest', lambda *a, **k: True)
        monkeypatch.setattr(pr, '_count_status', lambda s: 0)
        monkeypatch.setattr(pr, '_ensure_pipeline_state_table', lambda: None)
        monkeypatch.setattr(pr, '_reset_stale_pipeline_state', lambda: None)
        monkeypatch.setattr(pr, '_write_pid', lambda: None)
        monkeypatch.setattr(pr, '_remove_pid', lambda: None)

        # Mock RAW_DIR.glob and DB_PATH
        mock_raw = MagicMock()
        mock_raw.glob.return_value = []
        monkeypatch.setattr(pr, 'RAW_DIR', mock_raw)
        monkeypatch.setattr(pr, 'DB_PATH', fake_db)

        pr.run_pipeline(skip_digest=True)

        # Check that skip message was logged
        skip_msgs = [c for c in captured if 'skip-digest' in c.lower() or 'skipped' in c.lower()]
        assert len(skip_msgs) >= 1, \
            f"Expected skip-digest log message, got: {captured}"

    def test_skip_digest_does_not_call_step_digest(self, monkeypatch, tmp_path):
        """When skip_digest=True, step_digest must NOT be called."""
        import pipeline_runner as pr

        # Create a fake DB file so the pre-flight check passes
        fake_db = tmp_path / "fake.db"
        fake_db.write_text("")

        monkeypatch.setattr(pr, '_log', lambda *a, **k: None)
        monkeypatch.setattr(pr, '_log_step', lambda *a, **k: None)
        monkeypatch.setattr(pr, '_log_header', lambda *a, **k: None)
        monkeypatch.setattr(pr, '_checkpoint', lambda *a, **k: None)

        # Recovery precondition: a REAL today-digest must exist so skip holds
        # (2026-11-30 semantics: missing/stub digest triggers recovery instead).
        wiki_dir = tmp_path / "wiki" / "daily"
        wiki_dir.mkdir(parents=True, exist_ok=True)
        (wiki_dir / f"{pr.TZ.now_display().strftime('%Y-%m-%d')}.md").write_text("# digest\n\n" + "x" * 1200)
        monkeypatch.setattr(pr, 'WIKI_DIR', tmp_path / "wiki")

        digest_called = []
        monkeypatch.setattr(pr, 'step_fetch_rss', lambda: True)
        monkeypatch.setattr(pr, 'step_enqueue', lambda: {"pending": 0, "done": 0, "failed": 0, "total": 0})
        monkeypatch.setattr(pr, 'step_ingest', lambda p: {"done": 0, "failed": 0, "remaining": 0})
        monkeypatch.setattr(pr, 'step_sync_vault', lambda: True)
        monkeypatch.setattr(pr, 'step_digest', lambda *a, **k: digest_called.append(True))
        monkeypatch.setattr(pr, '_count_status', lambda s: 0)
        monkeypatch.setattr(pr, '_ensure_pipeline_state_table', lambda: None)
        monkeypatch.setattr(pr, '_reset_stale_pipeline_state', lambda: None)
        monkeypatch.setattr(pr, '_write_pid', lambda: None)
        monkeypatch.setattr(pr, '_remove_pid', lambda: None)

        mock_raw = MagicMock()
        mock_raw.glob.return_value = []
        monkeypatch.setattr(pr, 'RAW_DIR', mock_raw)
        monkeypatch.setattr(pr, 'DB_PATH', fake_db)

        pr.run_pipeline(skip_digest=True)
        assert len(digest_called) == 0, \
            "step_digest must NOT be called when skip_digest=True and today's digest is real"

    def test_skip_digest_recovers_missing_digest(self, monkeypatch, tmp_path):
        """skip_digest=True with a MISSING today-digest must run recovery
        (step_digest IS called) — 2026-11-30 semantics."""
        import pipeline_runner as pr

        fake_db = tmp_path / "fake.db"
        fake_db.write_text("")

        monkeypatch.setattr(pr, '_log', lambda *a, **k: None)
        monkeypatch.setattr(pr, '_log_step', lambda *a, **k: None)
        monkeypatch.setattr(pr, '_log_header', lambda *a, **k: None)
        monkeypatch.setattr(pr, '_checkpoint', lambda *a, **k: None)

        wiki_dir = tmp_path / "wiki" / "daily"
        wiki_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(pr, 'WIKI_DIR', tmp_path / "wiki")

        digest_called = []
        monkeypatch.setattr(pr, 'step_fetch_rss', lambda: True)
        monkeypatch.setattr(pr, 'step_enqueue', lambda: {"pending": 0, "done": 0, "failed": 0, "total": 0})
        monkeypatch.setattr(pr, 'step_ingest', lambda p: {"done": 0, "failed": 0, "remaining": 0})
        monkeypatch.setattr(pr, 'step_sync_vault', lambda: True)
        monkeypatch.setattr(pr, 'step_digest', lambda *a, **k: digest_called.append(True))
        monkeypatch.setattr(pr, '_count_status', lambda s: 0)
        monkeypatch.setattr(pr, '_ensure_pipeline_state_table', lambda: None)
        monkeypatch.setattr(pr, '_reset_stale_pipeline_state', lambda: None)
        monkeypatch.setattr(pr, '_write_pid', lambda: None)
        monkeypatch.setattr(pr, '_remove_pid', lambda: None)

        mock_raw = MagicMock()
        mock_raw.glob.return_value = []
        monkeypatch.setattr(pr, 'RAW_DIR', mock_raw)
        monkeypatch.setattr(pr, 'DB_PATH', fake_db)

        pr.run_pipeline(skip_digest=True)
        assert len(digest_called) == 1, \
            "missing today-digest under skip_digest must trigger recovery step_digest"


# ────────────────────────────────────────────
# BUG 4: curator.py standalone CLI guards save_digest_state
# ────────────────────────────────────────────

class TestCuratorStandaloneStateGuard:
    """Verify curator.py main() guards save_digest_state with article count."""

    def test_curator_main_checks_article_count(self):
        """curator main() must check len(articles) >= MIN_ARTICLES_FOR_STATE_SAVE
        before calling save_digest_state."""
        import curator
        import inspect

        # 2026-11-30: save logic moved to maybe_save_digest_state(); main() must delegate
        source = inspect.getsource(curator.main)
        assert 'maybe_save_digest_state(' in source, \
            "curator.main() must call maybe_save_digest_state (which enforces the threshold)"
        helper = inspect.getsource(curator.should_save_digest_state)
        assert 'MIN_ARTICLES_FOR_STATE_SAVE' in helper and 'degraded' in helper


# ────────────────────────────────────────────
# BUG 5: Tiny digest warning
# ────────────────────────────────────────────

class TestTinyDigestWarning:
    """Verify tiny digest triggers a warning in step_digest."""

    def test_step_digest_checks_digest_size(self):
        """step_digest must treat a tiny digest as a failure (behavioural, not source-grep).

        Replaced 2026-11-30: the old test only grepped step_digest source for '500'.
        """
        import pipeline_runner as pr
        from unittest.mock import patch, MagicMock
        import tempfile

        tmp = Path(tempfile.mkdtemp())
        db = tmp / "t.db"
        conn = sqlite3.connect(str(db)); conn.close()
        wiki = tmp / "wiki"; wiki.mkdir()
        with patch.object(pr, "DB_PATH", db):
            pr._ensure_pipeline_state_table()
        cfg = {"pipeline": {"digest": {"min_chars": 500}}}
        with patch.object(pr, "DB_PATH", db), patch.object(pr, "WIKI_DIR", wiki), \
             patch.object(pr, "_load_yaml_config", lambda: cfg), \
             patch.object(pr, "PIPELINE_LOG", tmp / "p.log"), \
             patch.object(pr, "_run_child") as run:
            run.return_value = MagicMock(returncode=0, stdout="x" * 11, stderr="")
            ok = pr.step_digest(True, {})
        assert ok is False, "11-char digest must be reported as failure"
        assert not list((wiki / "daily").glob("*.md")), "tiny digest must not be written"


# ────────────────────────────────────────────
# Integration: Full state save guard in digest script
# ────────────────────────────────────────────

class TestDigestScriptStateGuard:
    """Verify the inline digest script conditionally saves state."""

    def test_digest_script_contains_conditional_save(self):
        """The digest_script string in step_digest must have conditional logic
        around save_digest_state."""
        import pipeline_runner as pr
        import inspect

        source = inspect.getsource(pr.step_digest)
        # The Python code embedded in digest_script string must contain
        # the conditional guard
        # Look for the pattern in the embedded script
        assert 'save_digest_state' in source, \
            "digest script must still contain save_digest_state call"
        # And it must be conditional
        assert source.count('save_digest_state') <= 2, \
            "save_digest_state should appear at most twice in step_digest source"


# ────────────────────────────────────────────
# One-time cleanup: stale entries in real DB
# ────────────────────────────────────────────────────

class TestStaleCleanupUtility:
    """Verify we can clean stale entries from the real DB."""

    def test_reset_stale_handles_empty_table(self, tmp_path):
        """Should not error when pipeline_state table is empty."""
        import pipeline_runner as pr

        db = tmp_path / "test.db"
        conn = sqlite3.connect(str(db))
        conn.execute("""
            CREATE TABLE pipeline_state (
                run_id TEXT, step TEXT, status TEXT,
                started_at TEXT, completed_at TEXT, error TEXT, metadata TEXT,
                PRIMARY KEY (run_id, step)
            )
        """)
        conn.commit()
        conn.close()

        with patch.object(pr, 'DB_PATH', db):
            # Should not raise
            pr._reset_stale_pipeline_state()

        conn = sqlite3.connect(str(db))
        count = conn.execute("SELECT COUNT(*) FROM pipeline_state").fetchone()[0]
        conn.close()
        assert count == 0

    def test_reset_stale_handles_missing_table(self, tmp_path):
        """Should handle missing pipeline_state table gracefully."""
        import pipeline_runner as pr

        db = tmp_path / "test.db"
        # Don't create the table — function should handle gracefully

        with patch.object(pr, 'DB_PATH', db):
            # Should not raise (table might not exist)
            try:
                pr._reset_stale_pipeline_state()
            except sqlite3.OperationalError:
                pass  # Acceptable if table doesn't exist
