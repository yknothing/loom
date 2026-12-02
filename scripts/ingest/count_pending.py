#!/usr/bin/env python3
"""Print the count of pending ingest tasks (one integer, one line).

Replaces the old inline `python -c` SQL inside smart_runner.sh whose
status=\"pending\" literal broke on SQLite >= 3.39 (double-quoted string
misfeature removed -> treated as column name -> OperationalError -> empty
count -> smart_runner main loop spun forever, 2026-12-02 incident).
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest.config import db_path


def main() -> int:
    path = sys.argv[1] if len(sys.argv) > 1 else str(db_path())
    conn = sqlite3.connect(path)
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM ingest_tasks WHERE status = 'pending'")
        print(cur.fetchone()[0])
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
