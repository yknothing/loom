"""Aging policy for permanent failures (scripts/ingest/queue_stats.py).

'failed' tasks are PERMANENT failures: R5 keeps them forever and the DLQ never
retries them. The all-time count can therefore only go up, so smoke-test.sh's
fixed threshold (200) warned every single day once the table held 317 of them
-- without saying anything about the health of the pipeline.

What "correct" means:
  - "growing" is judged on RECENT failures only (default window: 7 days, by
    the time the task finished; created_at when completed_at is missing);
  - aged failures are reported, not hidden (they stay in the DB and in risk
    reports);
  - the rate is over everything processed in the window
    (done + failed + rejected), so it does not depend on pipeline volume;
    tasks that have not finished (pending, running) are outside of it;
  - an empty window is 0, not a division error;
  - the DB is opened read-only: a missing DB is an error, never a new empty file.
"""

import importlib
import sqlite3
import tempfile
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

queue_stats = importlib.import_module("ingest.queue_stats")

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
NOW = datetime(2026, 12, 12, 0, 0, 0)


def _ago(days, now=NOW):
    return (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def _db(tmp_path, rows):
    db = tmp_path / "queue.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE ingest_tasks ("
                 "id INTEGER PRIMARY KEY, status TEXT, created_at TEXT, completed_at TEXT)")
    conn.executemany(
        "INSERT INTO ingest_tasks (status, created_at, completed_at) VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return db


ROWS = [
    ("failed", _ago(60), _ago(60)),   # aged
    ("failed", _ago(40), None),       # aged: no completed_at, created_at decides
    ("failed", _ago(5), _ago(5)),     # recent
    ("failed", _ago(2), None),        # recent: no completed_at, created_at decides
    ("failed", _ago(10), _ago(1)),    # recent: FAILED recently though created earlier
    ("done", _ago(3), _ago(3)),
    ("rejected", _ago(1), _ago(1)),
    ("pending", _ago(1), None),       # not processed yet: outside the rate
]


class TestFailedAgingSummary:
    def test_counts_recent_and_aged_failures(self, tmp_path):
        s = queue_stats.failed_aging_summary(_db(tmp_path, ROWS), now=NOW)
        assert (s["total"], s["recent"], s["aged"]) == (5, 3, 2)

    def test_rate_is_over_everything_processed_in_the_window(self, tmp_path):
        s = queue_stats.failed_aging_summary(_db(tmp_path, ROWS), now=NOW)
        # processed = 3 failed + 1 done + 1 rejected; pending is not processed
        assert s["processed"] == 5
        assert s["failed_pct"] == 60

    def test_default_window_is_seven_days(self, tmp_path):
        db = _db(tmp_path, [("failed", _ago(10), _ago(10))])
        s = queue_stats.failed_aging_summary(db, now=NOW)
        assert (s["recent"], s["aged"]) == (0, 1)
        s = queue_stats.failed_aging_summary(db, days=30, now=NOW)
        assert (s["recent"], s["aged"]) == (1, 0)

    def test_window_is_configurable(self, tmp_path):
        s = queue_stats.failed_aging_summary(_db(tmp_path, ROWS), days=3, now=NOW)
        assert (s["recent"], s["aged"]) == (2, 3)

    def test_empty_window_is_zero_not_an_error(self, tmp_path):
        s = queue_stats.failed_aging_summary(_db(tmp_path, []), now=NOW)
        assert (s["total"], s["recent"], s["aged"], s["processed"], s["failed_pct"]) == (
            0, 0, 0, 0, 0)

    def test_line_is_recent_aged_processed_pct(self, tmp_path):
        assert queue_stats.failed_aging_line(_db(tmp_path, ROWS), now=NOW) == "3 2 5 60"


class TestReadOnly:
    def test_missing_db_is_an_error_and_stays_missing(self, tmp_path):
        db = tmp_path / "missing.db"
        with pytest.raises(sqlite3.Error):
            queue_stats.failed_aging_summary(db, now=NOW)
        assert not db.exists()

    @pytest.mark.parametrize("broken", ["not-a-database", "no-such-table"])
    def test_unreadable_db_is_an_error_not_zero_failures(self, broken):
        # "no failures" must mean the table was read (R7): garbage or a missing
        # table is an error, so smoke-test.sh warns instead of passing.
        db = Path(tempfile.mkdtemp()) / "broken.db"
        if broken == "not-a-database":
            db.write_bytes(b"SQLite format 3\x00 but nothing like it" * 50)
        else:
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE something_else (id INTEGER)")
            conn.commit()
            conn.close()
        with pytest.raises(sqlite3.Error):
            queue_stats.failed_aging_summary(db, now=NOW)
        out = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "ingest" / "queue_stats.py"), str(db)],
            capture_output=True, text=True, timeout=60)
        assert out.returncode == 2, out.stderr
        assert "queue_stats: cannot read" in out.stderr and out.stdout == ""


class TestCli:
    def test_prints_one_line_of_four_integers_against_the_real_clock(self, tmp_path):
        real_now = datetime.now(timezone.utc).replace(tzinfo=None)
        rows = [("failed", _ago(400, real_now), _ago(400, real_now)),
                ("failed", _ago(1, real_now), _ago(1, real_now)),
                ("done", _ago(2, real_now), _ago(2, real_now)),
                ("done", _ago(2, real_now), _ago(2, real_now))]
        out = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "ingest" / "queue_stats.py"), str(_db(tmp_path, rows))],
            capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        assert out.stdout.split() == ["1", "1", "3", "33"]   # 1/3 = 33 %

    def test_missing_db_exits_non_zero_with_a_reason(self, tmp_path):
        missing = tmp_path / "missing.db"
        out = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "ingest" / "queue_stats.py"), str(missing)],
            capture_output=True, text=True, timeout=60)
        assert out.returncode != 0
        assert "missing.db" in out.stderr
        assert not missing.exists()
