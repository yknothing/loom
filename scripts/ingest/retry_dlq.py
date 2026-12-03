#!/usr/bin/env python3
"""
retry_dlq.py — Dead Letter Queue retry for Cognitive Flywheel.

Run periodically (cron every 6h) to retry failed tasks with intelligent strategy:
  - RECOVERABLE errors: reset to pending for a later run (dlq_round + 1)
  - TRANSIENT errors: reset to pending for immediate retry
  - PERMANENT errors: never retried and never archived — only reported (--report)

Max 3 DLQ rounds for transient/recoverable. After round 3, archive (status
rejected) and alert. error_type is matched case-insensitively.

Usage:
    python3 scripts/ingest/retry_dlq.py              # Retry all eligible
    python3 scripts/ingest/retry_dlq.py --dry-run    # Stats only; DB opened read-only
    python3 scripts/ingest/retry_dlq.py --report     # Risk report (markdown) for PERMANENT items
    python3 scripts/ingest/retry_dlq.py --max 10     # Max 10 tasks

Scheduled by scripts/dlq-cron.sh (crontab tag: managed-loom-dlq, config: dlq.*).
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
# Run as a script (python3 scripts/ingest/retry_dlq.py) there is no package
# context: put scripts/ and scripts/ingest/ on sys.path before the imports.
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR / "ingest"))

from timezone import TZ

from ingest.task_queue import TaskQueue
from ingest.config import db_path

# LOOM_DB_OVERRIDE points the script at a different DB (tests / smoke-test probe copy).
# Production ignores it; the path still comes from config (R1).
DB_PATH = Path(os.environ["LOOM_DB_OVERRIDE"]) if os.environ.get("LOOM_DB_OVERRIDE") else db_path()
MAX_DLQ_ROUNDS = 3
DETAIL_LIMIT = 20  # per-task lines printed before truncating


def _open_readonly():
    """Read-only connection: no schema exec, no migration, no write (used by --dry-run)."""
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _norm_type(expr: str) -> str:
    """error_type is classified case-insensitively (prod rows hold 'PERMANENT')."""
    return f"LOWER(COALESCE({expr}, 'unclassified'))"


def get_dlq_stats() -> dict:
    """Get DLQ statistics by error type and round (read-only)."""
    conn = _open_readonly()
    try:
        cur = conn.cursor()
        cur.execute(f"""
            SELECT
                {_norm_type('error_type')} as etype,
                COUNT(*) as cnt,
                MIN(dlq_round) as min_round,
                MAX(dlq_round) as max_round
            FROM ingest_tasks
            WHERE status = 'failed'
            GROUP BY etype
            ORDER BY cnt DESC
        """)
        by_type = [dict(r) for r in cur.fetchall()]
        cur.execute(f"""
            SELECT filepath, error_message, error_type, dlq_round
            FROM ingest_tasks
            WHERE status = 'failed' AND {_norm_type('error_type')} = 'permanent'
            ORDER BY dlq_round DESC
        """)
        permanent = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*) FROM ingest_tasks WHERE status = 'failed'")
        total = cur.fetchone()[0]
    finally:
        conn.close()
    return {
        "total_failed": total,
        "by_type": by_type,
        "permanent": permanent,
    }


def _plan_and_apply(conn, dry_run: bool, max_tasks: int) -> dict:
    """Classify every failed task and apply the policy (dry-run only counts)."""
    cur = conn.execute(f"""
        SELECT id, filepath, error_type, error_message, dlq_round, retry_count
        FROM ingest_tasks
        WHERE status = 'failed'
        ORDER BY
            CASE {_norm_type('error_type')}
                WHEN 'transient' THEN 0
                WHEN 'recoverable' THEN 1
                WHEN 'permanent' THEN 2
                ELSE 3
            END,
            dlq_round ASC
    """)

    results = {"retried": 0, "archived": 0, "permanent": 0, "skipped": 0, "details": []}

    for row in cur.fetchall():
        tid = row["id"]
        etype = (row["error_type"] or "unclassified").lower()
        dlq_round = row["dlq_round"] or 0
        filepath = row["filepath"]

        if etype == "permanent":
            results["permanent"] += 1
            continue

        if max_tasks and results["retried"] + results["archived"] >= max_tasks:
            results["skipped"] += 1
            continue

        if dlq_round >= MAX_DLQ_ROUNDS:
            if not dry_run:
                conn.execute("""
                    UPDATE ingest_tasks
                    SET status = 'rejected',
                        error_message = COALESCE(error_message, '')
                            || ' [DLQ archived after ' || ? || ' rounds]',
                        completed_at = datetime('now')
                    WHERE id = ?
                """, (dlq_round, tid))
            results["archived"] += 1
            results["details"].append({
                "id": tid, "filepath": Path(filepath).name[:60],
                "action": "archived", "etype": etype, "round": dlq_round,
            })
        else:
            if not dry_run:
                conn.execute("""
                    UPDATE ingest_tasks
                    SET status = 'pending',
                        retry_count = 0,
                        dlq_round = dlq_round + 1,
                        error_message = NULL,
                        started_at = NULL
                    WHERE id = ?
                """, (tid,))
            results["retried"] += 1
            results["details"].append({
                "id": tid, "filepath": Path(filepath).name[:60],
                "action": "retried", "etype": etype, "round": dlq_round + 1,
            })

    return results


def retry_dlq(dry_run: bool = False, max_tasks: int = 0) -> dict:
    """Retry eligible DLQ tasks. dry_run=True opens the DB read-only and writes nothing."""
    if dry_run:
        conn = _open_readonly()
        try:
            return _plan_and_apply(conn, dry_run=True, max_tasks=max_tasks)
        finally:
            conn.close()

    queue = TaskQueue(str(DB_PATH))
    conn = queue._conn
    try:
        results = _plan_and_apply(conn, dry_run=False, max_tasks=max_tasks)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        queue.close()
    return results


def risk_report() -> str:
    """Generate a risk report for permanent failures (read-only)."""
    stats = get_dlq_stats()
    lines = ["## ⚠️ Ingest Pipeline 风险报告",
             f"_生成时间: {TZ.now_display().strftime('%Y-%m-%d %H:%M:%S')}_", ""]
    lines.append("### 总览")
    lines.append(f"- 失败任务总数: {stats['total_failed']}")
    lines.append("")
    if stats["by_type"]:
        lines.append("### 按错误类型分布")
        lines.append("| 类型 | 数量 | DLQ 轮次 |")
        lines.append("|------|------|----------|")
        for row in stats["by_type"]:
            lines.append(f"| {row['etype']} | {row['cnt']} | {row['min_round']}-{row['max_round']} |")
        lines.append("")
    if stats["permanent"]:
        lines.append("### 🔴 永久失败（需人工关注）")
        for item in stats["permanent"][:10]:
            name = Path(item["filepath"]).name[:70]
            err = (item["error_message"] or "")[:100]
            lines.append(f"- **{name}**")
            lines.append(f"  - 错误: {err}")
            lines.append(f"  - DLQ 轮次: {item['dlq_round']}")
        if len(stats["permanent"]) > 10:
            lines.append(f"  ... 及其他 {len(stats['permanent']) - 10} 项")
        lines.append("")
    lines.append("### 📋 建议行动")
    lines.append("- **permanent 错误**: 检查原始文章是否损坏、API key 是否有效")
    lines.append("- **recoverable 错误**: DLQ 每 6 小时自动重试")
    lines.append("- **transient 错误**: 自动重试中，通常无需人工干预")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="DLQ retry for Cognitive Flywheel")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print what would be done; opens the DB read-only, writes nothing")
    parser.add_argument("--max", type=int, default=0, help="Max tasks to process")
    parser.add_argument("--report", action="store_true", help="Generate risk report only")
    args = parser.parse_args()

    if args.report:
        print(risk_report())
        return

    results = retry_dlq(dry_run=args.dry_run, max_tasks=args.max)
    stats = get_dlq_stats() if args.dry_run else None
    summary = (f"total_failed={stats['total_failed']} " if stats else "") + \
        f"retried={results['retried']} archived={results['archived']} " + \
        f"permanent={results['permanent']} skipped={results['skipped']}"

    if args.dry_run:
        print(f"🔍 DRY RUN: would retry {results['retried']}, archive {results['archived']}")
        print(f"DLQ_DRY_RUN {summary}")
    else:
        print(f"✅ Retried: {results['retried']} | Archived: {results['archived']} | "
              f"Permanent (report only): {results['permanent']} | Skipped: {results['skipped']}")
        print(f"DLQ_RUN {summary}")

    for d in results["details"][:DETAIL_LIMIT]:
        print(f"  [{d['action']}] {d['filepath']} ({d['etype']}, round {d['round']})")
    hidden = len(results["details"]) - DETAIL_LIMIT
    if hidden > 0:
        print(f"  ... and {hidden} more (use --max to narrow)")


if __name__ == "__main__":
    main()
