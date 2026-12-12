#!/usr/bin/env python3
"""queue_stats.py — aging view of permanently failed ingest tasks.

'failed' tasks are PERMANENT failures: R5 keeps them and the DLQ never retries
them, so their all-time count can only grow. A fixed ceiling on that count
warned every single day once the table held 317 of them -- while the pipeline
had processed 18-56 tasks a day for a week without a single failure.

    failed_aging_summary(db, days=7, now=None) -> dict
        total       failed tasks, all time
        recent      failed inside the window, by the time the task finished
                    (created_at when completed_at is missing)
        aged        failed before the window -- reported, never hidden
        processed   everything that finished in the window: done + failed +
                    rejected (tasks still pending/running are outside of it)
        failed_pct  recent / processed, rounded; 0 for an empty window

    failed_aging_line(db, days=7, now=None) -> "recent aged processed pct"

CLI
    python3 scripts/ingest/queue_stats.py DB [--days N]

The DB is opened read-only. A missing or unreadable DB is an error (exit 2),
never an empty result: "no failures" must mean the table was read. Timestamps
are the pipeline's UTC "YYYY-MM-DD HH:MM:SS" (timezone.py), which sort as text.
"""

import argparse
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROCESSED_STATUSES = ("done", "failed", "rejected")

_SUMMARY_SQL = """
SELECT
    COALESCE(SUM(status = 'failed'), 0),
    COALESCE(SUM(status = 'failed' AND finished >= :since), 0),
    COALESCE(SUM(status IN ('done', 'failed', 'rejected') AND finished >= :since), 0)
FROM (SELECT status, COALESCE(completed_at, created_at) AS finished FROM ingest_tasks)
"""


def _connect_readonly(db) -> sqlite3.Connection:
    """Open an existing DB read-only; never create one."""
    uri = "file:" + urllib.request.pathname2url(str(Path(db))) + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def failed_aging_summary(db, days: int = 7, now=None) -> dict:
    """Counts described in the module docstring; "now" is UTC (naive) unless given."""
    days = int(days)
    if days < 1:
        raise ValueError("days must be >= 1")
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    since = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    conn = _connect_readonly(db)
    try:
        total, recent, processed = conn.execute(_SUMMARY_SQL, {"since": since}).fetchone()
    finally:
        conn.close()
    total, recent, processed = int(total), int(recent), int(processed)
    pct = int(recent * 100 / processed + 0.5) if processed else 0
    return {"total": total, "recent": recent, "aged": total - recent,
            "processed": processed, "failed_pct": pct}


def failed_aging_line(db, days: int = 7, now=None) -> str:
    """The summary as one line of four integers, for shell callers."""
    s = failed_aging_summary(db, days=days, now=now)
    return f"{s['recent']} {s['aged']} {s['processed']} {s['failed_pct']}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Aging view of failed ingest tasks")
    parser.add_argument("db", help="path to task-queue.db")
    parser.add_argument("--days", type=int, default=7,
                        help="window in days (default: 7)")
    args = parser.parse_args(argv)
    try:
        print(failed_aging_line(args.db, days=args.days))
    except (sqlite3.Error, OSError, ValueError) as e:
        print(f"queue_stats: cannot read {args.db}: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
