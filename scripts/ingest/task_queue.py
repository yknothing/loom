#!/usr/bin/env python3
"""
queue.py — SQLite-based task queue for LLM ingest V2

Provides persistent task queue with:
- Atomic state transitions
- Dedup by filepath
- Priority ordering
- Retry tracking
- Progress stats
"""

import json
import sqlite3
import time
from pathlib import Path
from datetime import datetime
from typing import Optional


DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filepath TEXT UNIQUE NOT NULL,
    status TEXT DEFAULT 'pending',
    priority INTEGER DEFAULT 0,
    retry_count INTEGER DEFAULT 0,
    max_retries INTEGER DEFAULT 3,
    created_at TEXT DEFAULT (datetime('now')),
    started_at TEXT,
    completed_at TEXT,
    error_message TEXT,
    llm_model TEXT,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    result_hash TEXT,
    stage TEXT DEFAULT 'single',
    content_hash TEXT,
    error_type TEXT,
    dlq_round INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ingest_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER REFERENCES ingest_tasks(id),
    raw_filepath TEXT NOT NULL,
    title_zh TEXT,
    title_en TEXT,
    summary_zh TEXT,
    category TEXT,
    tags TEXT,
    people TEXT,
    orgs TEXT,
    key_insights TEXT,
    sentiment TEXT,
    quality_score REAL,
    related_topics TEXT,
    raw_llm_response TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    merge_action TEXT,
    segment_count INTEGER DEFAULT 1,
    segments_json TEXT,
    info_density REAL,
    analytical_depth REAL,
    uniqueness REAL,
    novelty REAL,
    timeliness REAL,
    overall_score REAL
);

-- ADR-001: Trigger to auto-compute overall_score from five dimension columns.
-- SQLite does not support ALTER TABLE ADD COLUMN ... GENERATED ALWAYS AS STORED,
-- so we use triggers instead. Works uniformly for new and existing databases.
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

CREATE INDEX IF NOT EXISTS idx_status ON ingest_tasks(status);
CREATE INDEX IF NOT EXISTS idx_filepath ON ingest_tasks(filepath);

-- Pipeline run metadata
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT DEFAULT (datetime('now')),
    finished_at TEXT,
    model TEXT,
    total_tasks INTEGER DEFAULT 0,
    completed INTEGER DEFAULT 0,
    failed INTEGER DEFAULT 0,
    total_input_tokens INTEGER DEFAULT 0,
    total_output_tokens INTEGER DEFAULT 0,
    status TEXT DEFAULT 'running'
);
"""


class TaskQueue:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(DB_SCHEMA)
        self._migrate()

    def _migrate(self):
        """Add new columns to existing databases (idempotent)."""
        # Ensure pipeline_runs table exists (may be missing in old DBs)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS pipeline_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT DEFAULT (datetime('now')),
                finished_at TEXT,
                model TEXT,
                total_tasks INTEGER DEFAULT 0,
                completed INTEGER DEFAULT 0,
                failed INTEGER DEFAULT 0,
                total_input_tokens INTEGER DEFAULT 0,
                total_output_tokens INTEGER DEFAULT 0,
                status TEXT DEFAULT 'running'
            )
        """)
        migrations = [
            ("ingest_tasks", "stage", "TEXT DEFAULT 'single'"),
            ("ingest_tasks", "content_hash", "TEXT"),
            # fail_task writes error_type (error classification) and retry_dlq
            # reads dlq_round. A DB created before these were added to
            # DB_SCHEMA could not record ANY failure: sqlite raised
            # "no such column: error_type" and the task stayed 'running'.
            ("ingest_tasks", "error_type", "TEXT"),
            ("ingest_tasks", "dlq_round", "INTEGER DEFAULT 0"),
            ("ingest_results", "merge_action", "TEXT"),
            ("ingest_results", "segment_count", "INTEGER DEFAULT 1"),
            ("ingest_results", "segments_json", "TEXT"),
            # ADR-001: five-dimensional source_quality
            ("ingest_results", "info_density", "REAL"),
            ("ingest_results", "analytical_depth", "REAL"),
            ("ingest_results", "uniqueness", "REAL"),
            ("ingest_results", "novelty", "REAL"),
            ("ingest_results", "timeliness", "REAL"),
        ]
        for table, column, col_type in migrations:
            try:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
            except sqlite3.OperationalError:
                pass  # Column already exists

        # ADR-001: overall_score column
        # SQLite does NOT support ALTER TABLE ADD COLUMN ... GENERATED ALWAYS AS STORED.
        # Generated columns only work at CREATE TABLE time. As a workaround, we:
        #   1. Add overall_score as a plain REAL column
        #   2. Create a trigger to auto-compute it on INSERT and UPDATE
        try:
            self._conn.execute(
                "ALTER TABLE ingest_results ADD COLUMN overall_score REAL"
            )
        except sqlite3.OperationalError:
            pass  # Column already exists

        # Trigger: auto-compute overall_score from the five dimension columns.
        # Equivalent to GENERATED ALWAYS AS ((d1+...+d5)/5.0) STORED.
        self._conn.executescript("""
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
        """)

        self._conn.commit()

    def init_queue(self, filepaths: list[str], priority_fn=None):
        """Populate queue with filepaths. Skip existing. Apply priority if fn given."""
        added = 0
        skipped = 0
        for fp in filepaths:
            prio = priority_fn(fp) if priority_fn else 0
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO ingest_tasks (filepath, priority) VALUES (?, ?)",
                (fp, prio),
            )
            if cur.rowcount > 0:
                added += 1
            else:
                skipped += 1
        self._conn.commit()
        return added, skipped

    def claim_next(self) -> Optional[dict]:
        """Atomically claim the next pending task (highest priority first)."""
        cur = self._conn.execute("""
            UPDATE ingest_tasks
            SET status = 'running', started_at = datetime('now')
            WHERE id = (
                SELECT id FROM ingest_tasks
                WHERE status = 'pending'
                ORDER BY priority DESC, id ASC
                LIMIT 1
            )
            RETURNING *
        """)
        row = cur.fetchone()
        self._conn.commit()
        return dict(row) if row else None

    def complete_task(self, task_id: int, result: dict, model: str,
                      input_tokens: int, output_tokens: int,
                      stage: str = 'single', content_hash: str = None,
                      merge_action: str = None,
                      segment_count: int = 1, segments_json: str = None):
        """Mark task done and store result."""
        self._conn.execute("""
            UPDATE ingest_tasks
            SET status = 'done',
                completed_at = datetime('now'),
                llm_model = ?,
                input_tokens = ?,
                output_tokens = ?,
                error_message = NULL,
                stage = ?,
                content_hash = ?
            WHERE id = ?
        """, (model, input_tokens, output_tokens, stage, content_hash, task_id))

        # Extract source_quality dimensions from LLM response
        # Two-stage: source_quality lives in Stage 1 analysis
        # Single-shot / long_form: source_quality is in the top-level result
        if stage == "two_stage":
            stage1 = result.get("_stage1_analysis", {})
            source_quality = stage1.get("source_quality", {})
        else:
            source_quality = result.get("source_quality", {})

        self._conn.execute("""
            INSERT INTO ingest_results (
                task_id, raw_filepath,
                title_zh, title_en, summary_zh, category,
                tags, people, orgs, key_insights,
                sentiment, quality_score, related_topics,
                raw_llm_response,
                merge_action, segment_count, segments_json,
                info_density, analytical_depth, uniqueness, novelty, timeliness
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            task_id, result.get("_filepath", ""),
            result.get("title_zh"), result.get("title_en"),
            result.get("summary_zh"), result.get("category"),
            json.dumps(result.get("tags", []), ensure_ascii=False),
            json.dumps(result.get("people", []), ensure_ascii=False),
            json.dumps(result.get("orgs", []), ensure_ascii=False),
            json.dumps(result.get("key_insights", []), ensure_ascii=False),
            result.get("sentiment"),
            result.get("quality_score", 0),
            json.dumps(result.get("related_topics", []), ensure_ascii=False),
            result.get("_raw_response", ""),
            merge_action,
            segment_count,
            segments_json,
            source_quality.get("information_density", 0),
            source_quality.get("analytical_depth", 0),
            source_quality.get("uniqueness", 0),
            source_quality.get("novelty", 0),
            source_quality.get("timeliness", 0),
        ))
        self._conn.commit()

    def fail_task(self, task_id: int, error: str):
        """Mark task failed with error classification.

        Uses error_classifier to determine retry strategy:
          TRANSIENT   → retry immediately (reset to pending, backoff)
          RECOVERABLE → retry later (mark failed, DLQ will retry)
          PERMANENT   → dead letter (mark failed, never retry, report as risk)
        """
        from .error_classifier import classify, ErrorType

        etype = classify(error)
        row = self._conn.execute(
            "SELECT retry_count, max_retries FROM ingest_tasks WHERE id = ?",
            (task_id,)
        ).fetchone()

        if etype == ErrorType.TRANSIENT and row and row["retry_count"] < row["max_retries"]:
            # Retry immediately with backoff
            self._conn.execute("""
                UPDATE ingest_tasks
                SET status = 'pending',
                    retry_count = retry_count + 1,
                    error_message = ?,
                    error_type = ?,
                    started_at = NULL
                WHERE id = ?
            """, (error, etype.value, task_id))
        elif etype == ErrorType.RECOVERABLE and row and row["retry_count"] < row["max_retries"]:
            # Retry later via DLQ (different provider, longer timeout)
            self._conn.execute("""
                UPDATE ingest_tasks
                SET status = 'failed',
                    retry_count = retry_count + 1,
                    error_message = ?,
                    error_type = ?,
                    completed_at = datetime('now')
                WHERE id = ?
            """, (error, etype.value, task_id))
        else:
            # PERMANENT or retries exhausted → dead letter
            self._conn.execute("""
                UPDATE ingest_tasks
                SET status = 'failed',
                    error_message = ?,
                    error_type = ?,
                    completed_at = datetime('now')
                WHERE id = ?
            """, (error, etype.value, task_id))
        self._conn.commit()

    def reject_task(self, task_id: int, reason: str):
        """Mark task as rejected (quality check failed, won't retry)."""
        self._conn.execute("""
            UPDATE ingest_tasks
            SET status = 'rejected',
                error_message = ?,
                completed_at = datetime('now')
            WHERE id = ?
        """, (reason, task_id))
        self._conn.commit()

    def get_result(self, task_id: int) -> Optional[dict]:
        row = self._conn.execute(
            "SELECT * FROM ingest_results WHERE task_id = ?", (task_id,)
        ).fetchone()
        return dict(row) if row else None

    def stats(self) -> dict:
        rows = self._conn.execute("""
            SELECT status, COUNT(*) as cnt FROM ingest_tasks GROUP BY status
        """).fetchall()
        counts = {r["status"]: r["cnt"] for r in rows}

        token_row = self._conn.execute("""
            SELECT COALESCE(SUM(input_tokens), 0) as inp,
                   COALESCE(SUM(output_tokens), 0) as out
            FROM ingest_tasks WHERE status = 'done'
        """).fetchone()

        total = sum(counts.values())
        return {
            "total": total,
            "pending": counts.get("pending", 0),
            "running": counts.get("running", 0),
            "done": counts.get("done", 0),
            "failed": counts.get("failed", 0),
            "rejected": counts.get("rejected", 0),
            "input_tokens": token_row["inp"],
            "output_tokens": token_row["out"],
        }

    def reset_stuck_tasks(self):
        """Reset any tasks stuck in 'running' state back to 'pending'."""
        self._conn.execute(
            "UPDATE ingest_tasks SET status='pending', started_at=NULL WHERE status='running'"
        )
        self._conn.commit()

    def bulk_update_priority(self, filepath_pattern: str, priority: int):
        """Update priority for tasks matching a filepath LIKE pattern."""
        self._conn.execute(
            "UPDATE ingest_tasks SET priority=? WHERE filepath LIKE ?",
            (priority, filepath_pattern),
        )
        self._conn.commit()

    def close(self):
        self._conn.close()
