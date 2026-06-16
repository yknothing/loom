#!/usr/bin/env python3
"""
migrate_v2.py — DB migration: add 5 quality dimension columns to ingest_results

ADR-001: Replace single quality_score with five-dimensional source_quality.
Adds structured REAL columns for each dimension plus overall_score.

SQLite does NOT support ALTER TABLE ADD COLUMN ... GENERATED ALWAYS AS STORED,
so overall_score is added as a plain REAL column with triggers for auto-computation.

Idempotent — safe to run multiple times. Each ALTER TABLE is wrapped in
try/except to skip columns that already exist.

Usage:
    python scripts/ingest/migrate_v2.py [--db-path PATH]

    Default DB path: data/task-queue.db (relative to loom root)
"""

import argparse
import sqlite3
import sys
from pathlib import Path


# Columns to add: (name, type_spec)
DIMENSION_COLUMNS = [
    ("info_density", "REAL"),
    ("analytical_depth", "REAL"),
    ("uniqueness", "REAL"),
    ("novelty", "REAL"),
    ("timeliness", "REAL"),
]

# overall_score is added as plain REAL with triggers for auto-computation.
# SQLite does not support ALTER TABLE ADD COLUMN ... GENERATED ALWAYS AS STORED.
OVERALL_SCORE_COLUMN = ("overall_score", "REAL")

TRIGGER_SQL = """
DROP TRIGGER IF EXISTS trg_overall_score_insert;
CREATE TRIGGER trg_overall_score_insert
AFTER INSERT ON ingest_results
FOR EACH ROW
WHEN NEW.overall_score IS NULL
BEGIN
    UPDATE ingest_results SET overall_score = (
        COALESCE(NEW.info_density, 0) +
        COALESCE(NEW.analytical_depth, 0) +
        COALESCE(NEW.uniqueness, 0) +
        COALESCE(NEW.novelty, 0) +
        COALESCE(NEW.timeliness, 0)
    ) / 5.0 WHERE id = NEW.id;
END;

DROP TRIGGER IF EXISTS trg_overall_score_update;
CREATE TRIGGER trg_overall_score_update
AFTER UPDATE OF info_density, analytical_depth, uniqueness, novelty, timeliness
ON ingest_results
FOR EACH ROW
BEGIN
    UPDATE ingest_results SET overall_score = (
        COALESCE(NEW.info_density, 0) +
        COALESCE(NEW.analytical_depth, 0) +
        COALESCE(NEW.uniqueness, 0) +
        COALESCE(NEW.novelty, 0) +
        COALESCE(NEW.timeliness, 0)
    ) / 5.0 WHERE id = NEW.id;
END;
"""


def column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """Check if a column already exists in the table."""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row[1] == column for row in rows)


def migrate(db_path: Path) -> dict:
    """Run the v2 migration. Returns summary of actions taken."""
    conn = sqlite3.connect(str(db_path), timeout=30)
    result = {"added": [], "skipped": [], "triggers_created": False}

    try:
        # Step 1: Add dimension columns
        for col_name, col_type in DIMENSION_COLUMNS:
            if column_exists(conn, "ingest_results", col_name):
                result["skipped"].append(col_name)
            else:
                try:
                    conn.execute(
                        f"ALTER TABLE ingest_results ADD COLUMN {col_name} {col_type}"
                    )
                    result["added"].append(col_name)
                except sqlite3.OperationalError as e:
                    result["skipped"].append(f"{col_name} (error: {e})")

        # Step 2: Add overall_score column (plain REAL, triggers handle computation)
        col_name, col_type = OVERALL_SCORE_COLUMN
        if column_exists(conn, "ingest_results", col_name):
            result["skipped"].append(col_name)
        else:
            try:
                conn.execute(
                    f"ALTER TABLE ingest_results ADD COLUMN {col_name} {col_type}"
                )
                result["added"].append(col_name)
            except sqlite3.OperationalError as e:
                result["skipped"].append(f"{col_name} (error: {e})")

        # Step 3: Create/replace triggers for auto-computation
        conn.executescript(TRIGGER_SQL)
        result["triggers_created"] = True

        conn.commit()
    finally:
        conn.close()

    return result


def verify(db_path: Path) -> list[tuple]:
    """Verify migration by listing all columns in ingest_results."""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("PRAGMA table_info(ingest_results)").fetchall()
        return rows
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(
        description="Migrate ingest_results table for ADR-001 quality dimensions"
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Path to SQLite database (default: data/task-queue.db relative to loom root)",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Only verify current schema, don't migrate",
    )
    args = parser.parse_args()

    if args.db_path:
        db_path = Path(args.db_path)
    else:
        # Default: loom root / data / task-queue.db
        loom_root = Path(__file__).resolve().parent.parent.parent
        db_path = loom_root / "data" / "task-queue.db"

    if not db_path.exists():
        print(f"❌ Database not found: {db_path}", file=sys.stderr)
        sys.exit(1)

    if args.verify_only:
        print(f"📋 Schema for: {db_path}")
        for row in verify(db_path):
            print(f"  {row}")
        return

    print(f"🔄 Running migration on: {db_path}")
    result = migrate(db_path)

    if result["added"]:
        print(f"✅ Added columns: {', '.join(result['added'])}")
    if result["skipped"]:
        print(f"⏭️  Skipped (already exist): {', '.join(result['skipped'])}")
    if result["triggers_created"]:
        print("🔁 Triggers created: trg_overall_score_insert, trg_overall_score_update")

    print("\n📋 Verification — PRAGMA table_info(ingest_results):")
    for row in verify(db_path):
        print(f"  {row}")

    print("\n✅ Migration complete.")


if __name__ == "__main__":
    main()
