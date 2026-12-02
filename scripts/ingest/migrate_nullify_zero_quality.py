#!/usr/bin/env python3
"""migrate_nullify_zero_quality.py — repair overall_score=0 rows.

Why this exists
---------------
Before the source_quality mapping fix (2026-12-02), every long-form article and
every result whose prompt vocabulary differed was written with five dimensions
of 0.0, which the trigger averaged into overall_score = 0.0.

curator ranks with `COALESCE(overall_score, quality_score)`, so a stored 0.0 is
NOT treated as unknown — it overrides the quality_score fallback and pins an
otherwise good article to the bottom of the candidate list.

This migration nulls the dimensions and overall_score for rows that look like
that failure mode (overall_score = 0 while quality_score > 0), restoring the
fallback. It is idempotent and defaults to a dry run.

Usage:
    python3 scripts/ingest/migrate_nullify_zero_quality.py            # dry run
    python3 scripts/ingest/migrate_nullify_zero_quality.py --apply
"""

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingest.config import db_path  # noqa: E402

SELECT_SUSPECTS = """
    SELECT COUNT(*) FROM ingest_results
    WHERE overall_score = 0
      AND COALESCE(quality_score, 0) > 0
      AND COALESCE(info_density, 0) = 0
      AND COALESCE(analytical_depth, 0) = 0
      AND COALESCE(uniqueness, 0) = 0
      AND COALESCE(novelty, 0) = 0
      AND COALESCE(timeliness, 0) = 0
"""

NULLIFY = """
    UPDATE ingest_results
    SET info_density = NULL, analytical_depth = NULL, uniqueness = NULL,
        novelty = NULL, timeliness = NULL, overall_score = NULL
    WHERE overall_score = 0
      AND COALESCE(quality_score, 0) > 0
      AND COALESCE(info_density, 0) = 0
      AND COALESCE(analytical_depth, 0) = 0
      AND COALESCE(uniqueness, 0) = 0
      AND COALESCE(novelty, 0) = 0
      AND COALESCE(timeliness, 0) = 0
"""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="write the changes")
    ap.add_argument("--db", default=None, help="override DB path")
    args = ap.parse_args()

    path = Path(args.db) if args.db else Path(db_path())
    if not path.is_file():
        print(f"❌ DB not found: {path}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(str(path))
    before = conn.execute(SELECT_SUSPECTS).fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM ingest_results").fetchone()[0]
    print(f"DB: {path}")
    print(f"rows: {total} | zero-quality suspects: {before}")
    if not args.apply:
        print("dry run — pass --apply to write")
        conn.close()
        return 0

    conn.execute(NULLIFY)
    conn.commit()
    after = conn.execute(SELECT_SUSPECTS).fetchone()[0]
    genuinely_low = conn.execute(
        "SELECT COUNT(*) FROM ingest_results WHERE overall_score = 0"
    ).fetchone()[0]
    unknown = conn.execute(
        "SELECT COUNT(*) FROM ingest_results WHERE overall_score IS NULL"
    ).fetchone()[0]
    print(f"✅ repaired {before - after} row(s); remaining zero-score suspects: {after}")
    print(f"   overall_score IS NULL (unknown, falls back to quality_score): {unknown}")
    print(f"   overall_score = 0 (genuine low quality): {genuinely_low}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
