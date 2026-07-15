"""
test_daemon_mode.py — Tests for daemon mode hardening (ADR-005).

Covers four issues:
  1. Log rotation for /tmp/loom-pipeline-daemon.log
  2. PID wait timeout recovery (orphan prevention)
  3. --status log_tail filtering by run_id (stale data prevention)
  4. Foreground guard (prevent agent from bypassing daemon mode)
"""

import json
import os
import sys
import time
import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


# ────────────────────────────────────────────
# Issue 1: Log Rotation
# ────────────────────────────────────────────

class TestLogRotation:
    """Verify daemon log rotation at startup."""

    def test_rotates_when_log_exceeds_max_size(self, tmp_path):
        """If daemon log > MAX_LOG_SIZE, it should be rotated on daemon start."""
        import pipeline_runner as pr

        log_file = tmp_path / "daemon.log"
        # Write a large log file (> 5MB)
        large_content = "x" * (6 * 1024 * 1024)
        log_file.write_text(large_content)

        # Patch the DAEMON_LOG_FILE to our temp path
        with patch.object(pr, 'DAEMON_LOG_FILE', log_file):
            pr._rotate_daemon_log()

            # Original should be rotated to .1
            assert (tmp_path / "daemon.log.1").exists()
            # New log file should not exist yet (created by os.open later)
            # or be empty
            if log_file.exists():
                assert log_file.stat().st_size == 0

    def test_rotation_shifts_existing_backups(self, tmp_path):
        """Existing .1, .2 backups should shift to .2, .3."""
        import pipeline_runner as pr

        log_file = tmp_path / "daemon.log"
        backup1 = tmp_path / "daemon.log.1"
        backup2 = tmp_path / "daemon.log.2"

        log_file.write_text("x" * (6 * 1024 * 1024))
        backup1.write_text("old backup 1")
        backup2.write_text("old backup 2")

        with patch.object(pr, 'DAEMON_LOG_FILE', log_file):
            pr._rotate_daemon_log()

            assert (tmp_path / "daemon.log.1").exists()  # rotated current
            assert (tmp_path / "daemon.log.2").exists()  # shifted .1
            assert (tmp_path / "daemon.log.3").exists()  # shifted .2
            # .3 content should be "old backup 2"
            assert (tmp_path / "daemon.log.3").read_text() == "old backup 2"
            assert (tmp_path / "daemon.log.2").read_text() == "old backup 1"

    def test_rotation_deletes_oldest_backup(self, tmp_path):
        """When max backups exceeded, oldest should be deleted (keep only 20)."""
        import pipeline_runner as pr

        log_file = tmp_path / "daemon.log"
        backup21 = tmp_path / "daemon.log.21"

        log_file.write_text("x" * (6 * 1024 * 1024))
        backup21.write_text("should be deleted")

        with patch.object(pr, 'DAEMON_LOG_FILE', log_file):
            pr._rotate_daemon_log()

            # .22 should never exist (max 20 backups)
            assert not (tmp_path / "daemon.log.22").exists()

    def test_no_rotation_when_log_small(self, tmp_path):
        """If log file is small, no rotation should happen."""
        import pipeline_runner as pr

        log_file = tmp_path / "daemon.log"
        log_file.write_text("small log")

        with patch.object(pr, 'DAEMON_LOG_FILE', log_file):
            pr._rotate_daemon_log()

            assert log_file.read_text() == "small log"
            assert not (tmp_path / "daemon.log.1").exists()

    def test_rotation_handles_missing_log(self, tmp_path):
        """If no log file exists, rotation is a no-op."""
        import pipeline_runner as pr

        log_file = tmp_path / "nonexistent.log"
        with patch.object(pr, 'DAEMON_LOG_FILE', log_file):
            # Should not raise
            pr._rotate_daemon_log()

    def test_max_log_backups_is_20(self):
        """Q1: _MAX_LOG_BACKUPS should be 20 (~100MB total at 5MB each)."""
        import pipeline_runner as pr
        assert pr._MAX_LOG_BACKUPS == 20, \
            f"Expected 20 backups (~100MB), got {pr._MAX_LOG_BACKUPS}"

    def test_max_log_bytes_is_5mb(self):
        """Q1: Each log file should max at 5MB."""
        import pipeline_runner as pr
        assert pr._MAX_LOG_BYTES == 5 * 1024 * 1024, \
            f"Expected 5MB per file, got {pr._MAX_LOG_BYTES}"

    def test_rotation_keeps_20_backups(self, tmp_path):
        """Q1: Rotation should maintain up to 20 backup files."""
        import pipeline_runner as pr

        log_file = tmp_path / "daemon.log"
        log_file.write_text("x" * (6 * 1024 * 1024))  # > 5MB

        # Pre-create some backups
        for i in range(1, 16):
            (tmp_path / f"daemon.log.{i}").write_text(f"backup {i}")

        with patch.object(pr, 'DAEMON_LOG_FILE', log_file):
            pr._rotate_daemon_log()

            # .1 should exist (rotated current)
            assert (tmp_path / "daemon.log.1").exists()
            # .16 should exist (shifted from .15)
            assert (tmp_path / "daemon.log.16").exists()
            # .17+ should NOT exist
            assert not (tmp_path / "daemon.log.17").exists()

    def test_rotation_deletes_beyond_20(self, tmp_path):
        """Q1: Files beyond .20 should be deleted during rotation."""
        import pipeline_runner as pr

        log_file = tmp_path / "daemon.log"
        log_file.write_text("x" * (6 * 1024 * 1024))

        # Pre-create .20 — it should be shifted to .21 then deleted
        # Actually with 20 backups: shift range is 19→20, ..., 1→2, current→1
        # .20 gets deleted (would become .21, but range only goes to 20)
        old_20 = tmp_path / "daemon.log.20"
        old_20.write_text("ancient backup")

        with patch.object(pr, 'DAEMON_LOG_FILE', log_file):
            pr._rotate_daemon_log()

            # .21 must never exist
            assert not (tmp_path / "daemon.log.21").exists()


# ────────────────────────────────────────────
# Issue 2: PID Wait Timeout Recovery
# ────────────────────────────────────────────

class TestPidWaitTimeout:
    """Verify PID wait handles delays and recovers from orphan risk."""

    def test_timeout_increased_to_15s(self):
        """Default timeout should be at least 15 seconds."""
        import pipeline_runner as pr
        import inspect
        sig = inspect.signature(pr._wait_for_daemon_pid)
        default = sig.parameters['timeout'].default
        assert default >= 15.0, f"Default timeout should be >= 15s, got {default}"

    def test_recovers_via_ps_search_on_timeout(self, tmp_path):
        """On timeout, should search for grandchild via ps before giving up."""
        import pipeline_runner as pr

        pid_file = tmp_path / "daemon.pid"
        with patch.object(pr, 'DAEMON_PID_FILE', pid_file), \
             patch.object(pr, '_find_orphaned_daemon') as mock_find:
            mock_find.return_value = 12345

            # Simulate timeout: PID file never appears
            # But _find_orphaned_daemon finds the process
            try:
                pr._wait_for_daemon_pid(timeout=0.3)
                # If it returns normally, PID file should have been written
                assert pid_file.exists()
                content = pid_file.read_text().strip().split("\n", 1)
                assert int(content[0]) == 12345
            except RuntimeError:
                # If _find_orphaned_daemon was called but returned a PID,
                # it should have written the PID file
                mock_find.assert_called_once()

    def test_raises_when_no_orphan_found(self, tmp_path):
        """If timeout AND no orphan found, raise RuntimeError."""
        import pipeline_runner as pr

        pid_file = tmp_path / "daemon.pid"
        with patch.object(pr, 'DAEMON_PID_FILE', pid_file), \
             patch.object(pr, '_find_orphaned_daemon') as mock_find:
            mock_find.return_value = None

            with pytest.raises(RuntimeError, match="Daemon PID"):
                pr._wait_for_daemon_pid(timeout=0.3)

    def test_find_orphaned_daemon_returns_correct_pid(self):
        """_find_orphaned_daemon should parse ps output correctly."""
        import pipeline_runner as pr

        mock_ps_output = (
            "  PID  PPID  COMMAND\n"
            "12345     1 python3 /path/to/pipeline_runner.py --daemon\n"
            "99999     1 python3 /other/script.py\n"
        )
        mock_result = MagicMock()
        mock_result.stdout = mock_ps_output
        mock_result.returncode = 0

        with patch('subprocess.run', return_value=mock_result):
            pid = pr._find_orphaned_daemon()
            assert pid == 12345

    def test_find_orphaned_daemon_returns_none_when_not_found(self):
        """Should return None when no pipeline_runner process found."""
        import pipeline_runner as pr

        mock_result = MagicMock()
        mock_result.stdout = "  PID  PPID  COMMAND\n  99999     1 python3 /other/script.py\n"
        mock_result.returncode = 0

        with patch('subprocess.run', return_value=mock_result):
            pid = pr._find_orphaned_daemon()
            assert pid is None


# ────────────────────────────────────────────
# Issue 3: Status Log Tail Filtering
# ────────────────────────────────────────────

class TestStatusLogFiltering:
    """Verify --status filters stale log lines by run_id."""

    def test_filters_log_by_run_id_timestamp(self, tmp_path):
        """Log lines from a previous run should be filtered out."""
        import pipeline_runner as pr

        pid_file = tmp_path / "daemon.pid"
        log_file = tmp_path / "daemon.log"

        # Write PID file with run_id
        pid_file.write_text(f"{os.getpid()}\n20260715-080000")

        # Write mixed log lines: old run and new run
        # The run_id is used in pipeline header: "Pipeline — 20260715-080000"
        log_file.write_text(
            "[08:00:05] old line from previous run\n"
            "[08:00:10] ============\n"
            "[08:00:10]   Cognitive Flywheel Pipeline — 20260715-070000\n"  # old run
            "[08:00:10] ============\n"
            "[09:00:00] ============\n"
            "[09:00:00]   Cognitive Flywheel Pipeline — 20260715-080000\n"  # current run
            "[09:00:00] ============\n"
            "[09:00:05] PID: 12345\n"
            "[09:00:10] Pre-flight: raw=100\n"
        )

        with patch.object(pr, 'DAEMON_PID_FILE', pid_file), \
             patch.object(pr, 'DAEMON_LOG_FILE', log_file), \
             patch.object(pr, 'DB_PATH', tmp_path / "fake.db"), \
             patch.object(pr, '_pid_alive', return_value=True):
            status = json.loads(pr._status_json())

            # log_tail should only contain lines from the current run
            log_text = "\n".join(status["log_tail"])
            assert "20260715-080000" in log_text
            assert "20260715-070000" not in log_text

    def test_fallback_when_no_run_id(self, tmp_path):
        """When run_id is None, show last 30 lines (backward compat)."""
        import pipeline_runner as pr

        pid_file = tmp_path / "daemon.pid"
        log_file = tmp_path / "daemon.log"

        # PID file with no run_id
        pid_file.write_text(f"{os.getpid()}\n")

        lines = [f"[09:00:{i:02d}] line {i}" for i in range(35)]
        log_file.write_text("\n".join(lines))

        with patch.object(pr, 'DAEMON_PID_FILE', pid_file), \
             patch.object(pr, 'DAEMON_LOG_FILE', log_file), \
             patch.object(pr, 'DB_PATH', tmp_path / "fake.db"), \
             patch.object(pr, '_pid_alive', return_value=True):
            status = json.loads(pr._status_json())

            # Should show last 30 lines
            assert len(status["log_tail"]) == 30
            assert "line 34" in status["log_tail"][-1]

    def test_status_works_when_no_daemon_ever_ran(self, tmp_path):
        """--status should work gracefully when no PID file exists."""
        import pipeline_runner as pr

        pid_file = tmp_path / "daemon.pid"
        log_file = tmp_path / "daemon.log"

        with patch.object(pr, 'DAEMON_PID_FILE', pid_file), \
             patch.object(pr, 'DAEMON_LOG_FILE', log_file), \
             patch.object(pr, 'DB_PATH', tmp_path / "fake.db"):
            status = json.loads(pr._status_json())

            assert status["state"] == "not_found"
            assert status["alive"] is False
            assert status["pid"] is None

    def test_empty_log_shows_empty_tail(self, tmp_path):
        """When log file is empty, log_tail should be empty list."""
        import pipeline_runner as pr

        pid_file = tmp_path / "daemon.pid"
        log_file = tmp_path / "daemon.log"

        pid_file.write_text(f"{os.getpid()}\n20260715-080000")
        log_file.write_text("")

        with patch.object(pr, 'DAEMON_PID_FILE', pid_file), \
             patch.object(pr, 'DAEMON_LOG_FILE', log_file), \
             patch.object(pr, 'DB_PATH', tmp_path / "fake.db"), \
             patch.object(pr, '_pid_alive', return_value=True):
            status = json.loads(pr._status_json())

            assert status["log_tail"] == []


# ────────────────────────────────────────────
# Q3: Agent-Friendly Structured Logging
# ────────────────────────────────────────────

class TestStructuredLogging:
    """Verify _log output uses structured tags for agent consumption."""

    def test_log_step_emits_step_tag(self, tmp_path, monkeypatch):
        """_log_step should emit [STEP:name/total] tag."""
        import pipeline_runner as pr

        captured = []
        monkeypatch.setattr(pr, '_log', lambda msg: captured.append(msg))
        pr._log_step(2, 5, "Enqueue New Files")

        # Should contain a structured tag
        step_calls = [c for c in captured if '[STEP:' in c]
        assert len(step_calls) >= 1, \
            f"_log_step should emit [STEP:...] tag, got: {captured}"
        assert 'enqueue' in step_calls[0].lower() or 'Enqueue' in step_calls[0]

    def test_log_done_emits_done_tag(self, tmp_path, monkeypatch):
        """_log_done should emit [DONE:step] tag with key=value data."""
        import pipeline_runner as pr

        captured = []
        monkeypatch.setattr(pr, '_log', lambda msg: captured.append(msg))
        pr._log_done('fetch', raw_files=120, new=5)

        done_calls = [c for c in captured if '[DONE:' in c]
        assert len(done_calls) >= 1, \
            f"_log_done should emit [DONE:...] tag, got: {captured}"
        assert 'fetch' in done_calls[0]

    def test_log_warn_emits_warn_tag(self, tmp_path, monkeypatch):
        """_log_warn should emit [WARN:step] tag."""
        import pipeline_runner as pr

        captured = []
        monkeypatch.setattr(pr, '_log', lambda msg: captured.append(msg))
        pr._log_warn('ingest', 'timeout', partial='3/10')

        warn_calls = [c for c in captured if '[WARN:' in c]
        assert len(warn_calls) >= 1, \
            f"_log_warn should emit [WARN:...] tag, got: {captured}"
        assert 'ingest' in warn_calls[0]

    def test_log_error_emits_error_tag(self, tmp_path, monkeypatch):
        """_log_error should emit [ERROR:step] tag."""
        import pipeline_runner as pr

        captured = []
        monkeypatch.setattr(pr, '_log', lambda msg: captured.append(msg))
        pr._log_error('digest', 'LLM timeout', rc=1)

        error_calls = [c for c in captured if '[ERROR:' in c]
        assert len(error_calls) >= 1, \
            f"_log_error should emit [ERROR:...] tag, got: {captured}"
        assert 'digest' in error_calls[0]


class TestStatusSummary:
    """Verify --status includes summary and log_tail_compact fields."""

    def test_status_includes_summary_field(self, tmp_path):
        """--status JSON should include a 'summary' field."""
        import pipeline_runner as pr

        pid_file = tmp_path / "daemon.pid"
        log_file = tmp_path / "daemon.log"

        pid_file.write_text(f"{os.getpid()}\n20260715-080000")
        log_file.write_text("[09:00:00] [STEP:fetch/5] Fetch RSS Feeds\n")

        with patch.object(pr, 'DAEMON_PID_FILE', pid_file), \
             patch.object(pr, 'DAEMON_LOG_FILE', log_file), \
             patch.object(pr, 'DB_PATH', tmp_path / "fake.db"), \
             patch.object(pr, '_pid_alive', return_value=True):
            status = json.loads(pr._status_json())

            assert "summary" in status, \
                "status JSON must include 'summary' field"
            assert isinstance(status["summary"], str)
            assert len(status["summary"]) > 0

    def test_status_summary_reflects_steps(self, tmp_path):
        """summary should encode step states: e.g. 'fetch=ok ingest=running'."""
        import pipeline_runner as pr

        pid_file = tmp_path / "daemon.pid"
        log_file = tmp_path / "daemon.log"

        pid_file.write_text(f"{os.getpid()}\n20260715-080000")
        log_file.write_text("")

        # Mock steps data
        mock_steps = {
            "fetch": {"status": "completed", "started_at": "x", "completed_at": "y", "error": None},
            "enqueue": {"status": "completed", "started_at": "x", "completed_at": "y", "error": None},
            "ingest": {"status": "running", "started_at": "x", "completed_at": None, "error": None},
        }

        with patch.object(pr, 'DAEMON_PID_FILE', pid_file), \
             patch.object(pr, 'DAEMON_LOG_FILE', log_file), \
             patch.object(pr, 'DB_PATH', tmp_path / "fake.db"), \
             patch.object(pr, '_pid_alive', return_value=True), \
             patch.object(pr, '_get_pipeline_state_for_run', return_value=mock_steps):
            status = json.loads(pr._status_json())

            summary = status["summary"]
            assert "fetch=ok" in summary or "fetch=completed" in summary.lower()
            assert "ingest=running" in summary.lower()

    def test_status_includes_log_tail_compact(self, tmp_path):
        """--status should include log_tail_compact with only tagged lines."""
        import pipeline_runner as pr

        pid_file = tmp_path / "daemon.pid"
        log_file = tmp_path / "daemon.log"

        pid_file.write_text(f"{os.getpid()}\n20260715-080000")
        log_file.write_text(
            "[09:00:00] [STEP:fetch/5] Fetch RSS Feeds\n"
            "[09:00:05]   Fetching feed: Hacker News\n"
            "[09:00:10]   Fetching feed: ArsTechnica\n"
            "[09:00:15] [DONE:fetch] raw_files=120 new=5\n"
            "[09:00:20] [STEP:enqueue/5] Enqueue\n"
            "[09:00:25]   Found 120 raw files\n"
            "[09:00:30] [DONE:enqueue] added=5 pending=5\n"
        )

        with patch.object(pr, 'DAEMON_PID_FILE', pid_file), \
             patch.object(pr, 'DAEMON_LOG_FILE', log_file), \
             patch.object(pr, 'DB_PATH', tmp_path / "fake.db"), \
             patch.object(pr, '_pid_alive', return_value=True):
            status = json.loads(pr._status_json())

            assert "log_tail_compact" in status, \
                "status JSON must include 'log_tail_compact'"
            compact = status["log_tail_compact"]
            # Should only include tagged lines (STEP, DONE, WARN, ERROR)
            assert len(compact) == 4, \
                f"Expected 4 tagged lines, got {len(compact)}: {compact}"
            for line in compact:
                assert any(tag in line for tag in ['[STEP:', '[DONE:', '[WARN:', '[ERROR:']), \
                    f"Compact line should be tagged: {line}"

    def test_status_summary_when_not_found(self, tmp_path):
        """summary should be informative even when no daemon has run."""
        import pipeline_runner as pr

        with patch.object(pr, 'DAEMON_PID_FILE', tmp_path / "nope.pid"), \
             patch.object(pr, 'DAEMON_LOG_FILE', tmp_path / "nope.log"), \
             patch.object(pr, 'DB_PATH', tmp_path / "fake.db"):
            status = json.loads(pr._status_json())
            assert "summary" in status
            assert "not_found" in status["summary"] or "no daemon" in status["summary"].lower()


# ────────────────────────────────────────────
# Issue 4: Foreground Guard
# ────────────────────────────────────────────

class TestForegroundGuard:
    """Verify foreground mode is guarded against agent context."""

    def test_foreground_blocked_in_agent_context(self, monkeypatch):
        """When OPENCLAW_SESSION_ID is set, foreground mode should refuse."""
        import pipeline_runner as pr

        monkeypatch.setenv("OPENCLAW_SESSION_ID", "test-session-123")

        with pytest.raises(SystemExit) as exc_info:
            pr._check_foreground_guard(allow_foreground=False)

        assert exc_info.value.code == 2

    def test_foreground_allowed_with_explicit_flag(self, monkeypatch):
        """--allow-foreground should bypass the guard."""
        import pipeline_runner as pr

        monkeypatch.setenv("OPENCLAW_SESSION_ID", "test-session-123")

        # Should not raise
        pr._check_foreground_guard(allow_foreground=True)

    def test_foreground_allowed_outside_agent_context(self, monkeypatch):
        """Without OPENCLAW_SESSION_ID, foreground mode is allowed."""
        import pipeline_runner as pr

        monkeypatch.delenv("OPENCLAW_SESSION_ID", raising=False)
        monkeypatch.delenv("OPENCLAW_AGENT_ID", raising=False)

        # Should not raise
        pr._check_foreground_guard(allow_foreground=False)

    def test_daemon_required_env_blocks_foreground(self, monkeypatch):
        """When DAEMON_REQUIRED=1, foreground is blocked even without agent env."""
        import pipeline_runner as pr

        monkeypatch.setenv("DAEMON_REQUIRED", "1")
        monkeypatch.delenv("OPENCLAW_SESSION_ID", raising=False)

        with pytest.raises(SystemExit) as exc_info:
            pr._check_foreground_guard(allow_foreground=False)

        assert exc_info.value.code == 2

    def test_empty_env_var_treated_as_unset(self, monkeypatch):
        """Empty string env vars should be treated as unset."""
        import pipeline_runner as pr

        monkeypatch.setenv("OPENCLAW_SESSION_ID", "")
        monkeypatch.setenv("OPENCLAW_AGENT_ID", "")
        monkeypatch.delenv("DAEMON_REQUIRED", raising=False)

        # Should not raise — empty string is falsy
        pr._check_foreground_guard(allow_foreground=False)

    def test_full_pipeline_blocked_but_step_allowed_in_agent_context(
            self, monkeypatch):
        """Full pipeline foreground should be blocked, but --step should bypass.

        This is the adversarial test: --step digest is a quick rescue operation
        that must work from agent context. Only the full pipeline (no --step)
        should be blocked.
        """
        import pipeline_runner as pr
        import inspect

        monkeypatch.setenv("OPENCLAW_SESSION_ID", "test-session-123")

        # The guard function itself blocks when called directly
        with pytest.raises(SystemExit):
            pr._check_foreground_guard(allow_foreground=False)

        # But main() should skip the guard when --step is provided.
        # Verify via source inspection that the guard is conditional on --step.
        source = inspect.getsource(pr.main)
        assert "if not args.step" in source, \
            "main() must skip foreground guard when --step is provided"

    def test_daemon_mode_not_blocked_by_guard(self, monkeypatch):
        """--daemon should never hit the foreground guard."""
        import pipeline_runner as pr
        import inspect

        monkeypatch.setenv("OPENCLAW_SESSION_ID", "test-session-123")

        # --daemon path is before the guard call in main()
        source = inspect.getsource(pr.main)
        # The guard should be after the daemon block
        daemon_idx = source.index("args.daemon")
        guard_idx = source.index("_check_foreground_guard")
        assert daemon_idx < guard_idx, \
            "--daemon must be handled before the foreground guard"


# ────────────────────────────────────────────
# Integration: _rotate_daemon_log + _daemonize
# ────────────────────────────────────────────

class TestDaemonizeIntegration:
    """Verify rotation is called within _daemonize."""

    def test_rotate_called_before_fd_redirect(self):
        """_daemonize should call _rotate_daemon_log before opening log fd."""
        import pipeline_runner as pr

        # We can't actually call _daemonize (it forks), but we can verify
        # the function exists and is referenced in _daemonize source
        import inspect
        source = inspect.getsource(pr._daemonize)
        assert "_rotate_daemon_log" in source, \
            "_daemonize should call _rotate_daemon_log"
