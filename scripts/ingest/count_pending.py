#!/usr/bin/env python3
"""Print the count of pending ingest tasks (one integer, one line).

Replaces the old inline `python -c` SQL inside smart_runner.sh whose
status="pending" literal broke on SQLite >= 3.39 (double-quoted string
misfeature removed -> treated as column name -> OperationalError -> empty
count -> smart_runner main loop spun forever, 2026-12-02 incident).

Contract (R5/R7 — never lie about the queue state):
  - An unusable database is a hard failure (exit 2 + stderr), never "0".
    Printing 0 would make the runner announce "✅ All tasks complete!"
    while the queue is still full.
  - The DB file is never created as a side effect: connecting to a
    non-existent path would silently produce an empty database.

Exit codes: 0 = count printed, 2 = database unusable.
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest.config import db_path

EXIT_BAD_DB = 2


def _fail(msg: str) -> int:
    print(f"count_pending: {msg}", file=sys.stderr)
    return EXIT_BAD_DB


def main() -> int:
    raw = sys.argv[1] if len(sys.argv) > 1 else str(db_path())
    if not raw:
        return _fail("empty database path")

    path = Path(raw)
    if not path.exists():
        return _fail(f"database not found: {path}")
    if not path.is_file():
        return _fail(f"database path is not a file: {path}")

    # Plain connection: a WAL database cannot always be opened read-only
    # (mode=ro needs to create the -shm file), and immutable=1 would ignore
    # WAL content and could report a stale count. Existence is checked above,
    # so this never creates the file. The query itself is read-only.
    conn = sqlite3.connect(str(path))
    try:
        cur = conn.cursor()
        try:
            cur.execute("SELECT COUNT(*) FROM ingest_tasks WHERE status = 'pending'")
        except sqlite3.OperationalError as exc:
            return _fail(f"cannot read ingest_tasks in {path}: {exc}")
        print(cur.fetchone()[0])
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
