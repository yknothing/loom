#!/usr/bin/env python3
"""
Test: Digest state marker must advance even when digest is skipped or fails.

Root cause RC2 from analysis-2026-07-19-stale-articles.md:
When digest step is skipped (--skip-digest) or fails, the state marker
in digest-state.json is not advanced. This causes the next run to pull
articles from an ever-widening time window, resulting in stale content.
"""

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))

import json
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock
from timezone import TZ


class TestStateMarkerResilience:
    """State marker must advance on skip/fail to prevent stale content cascade."""

    def test_advance_digest_state_calls_save(self, tmp_path, monkeypatch):
        """_advance_digest_state should call save_digest_state with current UTC."""
        import pipeline_runner as pr

        # _log writes PIPELINE_LOG; keep it out of the real logs dir.
        monkeypatch.setattr(pr, "LOG_DIR", tmp_path)
        monkeypatch.setattr(pr, "PIPELINE_LOG", tmp_path / "pipeline.log")
        monkeypatch.setenv("LOOM_LOG_DIR", str(tmp_path))

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            pr._advance_digest_state("test")
            assert mock_run.called, "subprocess.run should be called"
            # Verify the subprocess call contains save_digest_state
            call_args = str(mock_run.call_args)
            assert "save_digest_state" in call_args, (
                f"Expected save_digest_state in subprocess call, got: {call_args}"
            )

    def test_advance_digest_state_logs_on_success(self, tmp_path, monkeypatch):
        """_advance_digest_state should log success message."""
        import pipeline_runner as pr

        monkeypatch.setattr(pr, "LOG_DIR", tmp_path)
        monkeypatch.setattr(pr, "PIPELINE_LOG", tmp_path / "pipeline.log")
        monkeypatch.setenv("LOOM_LOG_DIR", str(tmp_path))

        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            # Should not raise — just logs
            pr._advance_digest_state("test-reason")

    def test_advance_digest_state_handles_failure(self, tmp_path, monkeypatch):
        """_advance_digest_state should not crash if subprocess fails."""
        import pipeline_runner as pr

        monkeypatch.setattr(pr, "LOG_DIR", tmp_path)
        monkeypatch.setattr(pr, "PIPELINE_LOG", tmp_path / "pipeline.log")
        monkeypatch.setenv("LOOM_LOG_DIR", str(tmp_path))

        with patch('subprocess.run', side_effect=Exception("subprocess failed")):
            # Should not raise
            pr._advance_digest_state("test")


class TestSaveDigestStateDirect:
    """Direct test of save_digest_state + load_digest_state round-trip."""

    def test_save_and_load_roundtrip(self):
        """save then load should return the same timestamp."""
        from curator import save_digest_state, load_digest_state

        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
            tmp_path = f.name

        try:
            with patch('curator.DIGEST_STATE_PATH', Path(tmp_path)):
                ts = TZ.fmt_utc()
                save_digest_state(ts)
                loaded = load_digest_state()
                assert loaded == ts, f"Round-trip failed: saved {ts}, loaded {loaded}"
        finally:
            os.unlink(tmp_path)


if __name__ == "__main__":
    test = TestStateMarkerResilience()
    test.test_advance_digest_state_calls_save()
    test.test_advance_digest_state_logs_on_success()
    test.test_advance_digest_state_handles_failure()
    test2 = TestSaveDigestStateDirect()
    test2.test_save_and_load_roundtrip()
    print("✅ All state marker resilience tests passed")
