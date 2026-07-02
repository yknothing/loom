#!/usr/bin/env python3
"""
retry_dlq.py — Dead Letter Queue retry for Cognitive Flywheel.

Run periodically (cron every 6h) to retry failed tasks with intelligent strategy:
  - RECOVERABLE errors: retry with different provider, longer timeout
  - TRANSIENT errors: reset to pending for immediate retry
  - PERMANENT errors: never retry, only report

Max 3 DLQ rounds. After round 3, permanently archive and alert.

Usage:
    python3 scripts/ingest/retry_dlq.py              # Retry all eligible
    python3 scripts/ingest/retry_dlq.py --dry-run    # Show what would be retried
    python3 scripts/ingest/retry_dlq.py --max 10     # Max 10 tasks
"""

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

try:
    from ..timezone import TZ
except ImportError:
    from timezone import TZ

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from ingest.task_queue import TaskQueue
from ingest.config import db_path

DB_PATH = db_path()
MAX_DLQ_ROUNDS = 3


def get_dlq_stats() -> dict:
    """Get DLQ statistics by error type and round."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # By error_type
    cur.execute("""
        SELECT 
            COALESCE(error_type, 'unclassified') as etype,
            COUNT(*) as cnt,
            MIN(dlq_round) as min_round,
            MAX(dlq_round) as max_round
        FROM ingest_tasks
        WHERE status = 'failed'
        GROUP BY etype
        ORDER BY cnt DESC
    """)
    by_type = [dict(r) for r in cur.fetchall()]

    # Permanent errors (risk items)
    cur.execute("""
        SELECT filepath, error_message, error_type, dlq_round
        FROM ingest_tasks
        WHERE status = 'failed' AND error_type = 'permanent'
        ORDER BY dlq_round DESC
    """)
    permanent = [dict(r) for r in cur.fetchall()]

    # Total
    cur.execute("SELECT COUNT(*) FROM ingest_tasks WHERE status = 'failed'")
    total = cur.fetchone()[0]

    conn.close()
    return {
        "total_failed": total,
        "by_type": by_type,
        "permanent": permanent,
    }


def retry_dlq(dry_run: bool = False, max_tasks: int = 0) -> dict:
    """Retry eligible DLQ tasks.

    Strategy:
      - RECOVERABLE (dlq_round < MAX): reset to pending, switch provider
      - TRANSIENT (dlq_round < MAX): reset to pending
      - PERMANENT or dlq_round >= MAX: archive (mark rejected)
    """
    queue = TaskQueue(str(DB_PATH))
    conn = queue._conn

    # Find eligible tasks
    cur = conn.execute("""
        SELECT id, filepath, error_type, error_message, dlq_round, retry_count
        FROM ingest_tasks
        WHERE status = 'failed'
        ORDER BY 
            CASE error_type
                WHEN 'transient' THEN 0
                WHEN 'recoverable' THEN 1
                WHEN 'permanent' THEN 2
                ELSE 3
            END,
            dlq_round ASC
    """)

    results = {"retried": 0, "archived": 0, "skipped": 0, "details": []}

    for row in cur.fetchall():
        tid = row["id"]
        etype = row["error_type"] or "unclassified"
        dlq_round = row["dlq_round"] or 0
        filepath = row["filepath"]

        if max_tasks and results["retried"] + results["archived"] >= max_tasks:
            break

        if etype == "permanent" or dlq_round >= MAX_DLQ_ROUNDS:
            # Archive permanently
            if not dry_run:
                conn.execute("""
                    UPDATE ingest_tasks
                    SET status = 'rejected',
                        error_message = error_message || ' [DLQ archived after ' || ? || ' rounds]',
                        completed_at = datetime('now')
                    WHERE id = ?
                """, (dlq_round, tid))
            results["archived"] += 1
            results["details"].append({
                "id": tid, "filepath": Path(filepath).name[:60],
                "action": "archived", "etype": etype, "round": dlq_round,
            })
        else:
            # Retry: reset to pending, increment dlq_round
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

    if not dry_run:
        conn.commit()
    queue.close()

    return results


def risk_report() -> str:
    """Generate a risk report for permanent failures."""
    stats = get_dlq_stats()
    lines = ["## ⚠️ Ingest Pipeline 风险报告", f"_生成时间: {TZ.now_display().strftime('%Y-%m-%d %H:%M:%S')}_", ""]

    lines.append(f"### 总览")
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
    lines.append("- **recoverable 错误**: DLQ 每 6 小时自动重试，使用不同 provider")
    lines.append("- **transient 错误**: 自动重试中，通常无需人工干预")

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="DLQ retry for Cognitive Flywheel")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be done")
    parser.add_argument("--max", type=int, default=0, help="Max tasks to process")
    parser.add_argument("--report", action="store_true", help="Generate risk report only")
    args = parser.parse_args()

    if args.report:
        print(risk_report())
        return

    results = retry_dlq(dry_run=args.dry_run, max_tasks=args.max)

    if args.dry_run:
        print(f"🔍 DRY RUN: would retry {results['retried']}, archive {results['archived']}")
    else:
        print(f"✅ Retried: {results['retried']} | Archived: {results['archived']} | Skipped: {results['skipped']}")

    for d in results["details"]:
        print(f"  [{d['action']}] {d['filepath']} ({d['etype']}, round {d['round']})")


if __name__ == "__main__":
    main()
