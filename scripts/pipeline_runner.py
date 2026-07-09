#!/usr/bin/env python3
"""
pipeline_runner.py — Resilient Cognitive Flywheel pipeline orchestrator.

Replaces full-pipeline.sh with:
  - Checkpoint-based resumability
  - SIGTERM/SIGINT graceful shutdown
  - Step isolation: each step failure doesn't block subsequent steps
  - Output guarantee: digest ALWAYS runs, even if ingest failed
  - PID file for external monitoring

Architecture: ADR-003 (Pipeline Resilience Architecture)

Usage:
    python3 scripts/pipeline_runner.py              # Full pipeline
    python3 scripts/pipeline_runner.py --resume     # Resume from last checkpoint
    python3 scripts/pipeline_runner.py --step digest # Run single step
"""

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

# Global timezone singleton
try:
    from scripts.timezone import TZ
except ImportError:
    from timezone import TZ

SCRIPTS_DIR = Path(__file__).resolve().parent
LOOM_ROOT = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from ingest.config import db_path, data_dir, log_dir, raw_dir, wiki_dir
from ingest.task_queue import TaskQueue

DB_PATH = db_path()
LOG_DIR = log_dir()
RAW_DIR = raw_dir() / "rss"
WIKI_DIR = wiki_dir()
DATA_DIR = data_dir()
PID_FILE = Path("/tmp/loom-pipeline.pid")
VAULT_DIR = Path("/Volumes/t7_shield/ObsidianVault/llmwiki")

RUN_ID = TZ.now_display().strftime("%Y%m%d-%H%M%S")
PIPELINE_LOG = LOG_DIR / f"pipeline-{RUN_ID}.log"

# ── Signal handling ───────────────────────────────────────────
_shutdown_requested = False


def _handle_signal(signum, frame):
    global _shutdown_requested
    name = signal.Signals(signum).name
    _log(f"⚠️  Received {name} — graceful shutdown in progress...")
    _shutdown_requested = True
    try:
        from ingest.pipeline_logger import log_event
        log_event("pipeline_shutdown", level="CRITICAL",
                  reason=name, run_id=RUN_ID)
    except ImportError:
        pass


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


# ── Logging ───────────────────────────────────────────────────

def _log(msg: str):
    ts = TZ.now_display().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with open(PIPELINE_LOG, "a") as f:
        f.write(line + "\n")


def _log_header(msg: str):
    _log("")
    _log("=" * 56)
    _log(f"  {msg}")
    _log("=" * 56)


def _log_step(step_num: int, total: int, name: str):
    _log("")
    _log(f"── Step {step_num}/{total}: {name} ──")


# ── Checkpoint management ─────────────────────────────────────

def _ensure_pipeline_state_table():
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pipeline_state (
            run_id TEXT,
            step TEXT NOT NULL,
            status TEXT DEFAULT 'running',
            started_at TEXT DEFAULT (datetime('now')),
            completed_at TEXT,
            error TEXT,
            metadata TEXT,
            PRIMARY KEY (run_id, step)
        )
    """)
    conn.commit()
    conn.close()


def _checkpoint(step: str, status: str = "completed", error: str = None,
                metadata: dict = None):
    """Record a pipeline step checkpoint."""
    conn = sqlite3.connect(str(DB_PATH))
    meta_json = json.dumps(metadata) if metadata else None
    conn.execute("""
        INSERT OR REPLACE INTO pipeline_state
            (run_id, step, status, started_at, completed_at, error, metadata)
        VALUES (?, ?, ?, datetime('now'),
                CASE WHEN ? != 'running' THEN datetime('now') ELSE NULL END,
                ?, ?)
    """, (RUN_ID, step, status, status, error, meta_json))
    conn.commit()
    conn.close()


def _get_last_checkpoint() -> Optional[str]:
    """Get the last completed step from the most recent run (within 6 hours)."""
    conn = sqlite3.connect(str(DB_PATH))
    row = conn.execute("""
        SELECT step FROM pipeline_state
        WHERE status = 'completed'
          AND completed_at > datetime('now', '-6 hours')
        ORDER BY completed_at DESC LIMIT 1
    """).fetchone()
    conn.close()
    return row[0] if row else None


def _get_checkpoint(run_id: str, step: str) -> Optional[dict]:
    conn = sqlite3.connect(str(DB_PATH))
    row = conn.execute("""
        SELECT run_id, step, status, started_at, completed_at, error, metadata
        FROM pipeline_state WHERE run_id = ? AND step = ?
    """, (run_id, step)).fetchone()
    conn.close()
    if row:
        return {
            "run_id": row[0], "step": row[1], "status": row[2],
            "started_at": row[3], "completed_at": row[4],
            "error": row[5], "metadata": row[6],
        }
    return None


# ── Step implementations ──────────────────────────────────────

def step_fetch_rss() -> bool:
    """Step 1: Fetch RSS feeds. Returns True on success."""
    _log_step(1, 5, "Fetch RSS Feeds")
    _checkpoint("fetch", "running")

    before = len(list(RAW_DIR.glob("*.md"))) if RAW_DIR.exists() else 0

    result = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "rss-fetch.py"),
         "--timeout", "20", "--raw-dir", str(RAW_DIR)],
        capture_output=True, text=True, timeout=300,
    )

    for line in result.stdout.splitlines():
        _log(f"  {line}")
    if result.stderr:
        for line in result.stderr.splitlines()[:5]:
            _log(f"  [stderr] {line}")

    after = len(list(RAW_DIR.glob("*.md"))) if RAW_DIR.exists() else 0
    new_count = after - before

    if result.returncode != 0:
        _log(f"⚠️  RSS fetch had errors (rc={result.returncode}), continuing...")
        _checkpoint("fetch", "completed", error=f"rc={result.returncode}",
                     metadata={"before": before, "after": after, "new": new_count})
        return False

    _log(f"  ✅ Raw files: {before} → {after} (+{new_count} new)")
    _checkpoint("fetch", "completed",
                 metadata={"before": before, "after": after, "new": new_count})
    return True


def step_enqueue() -> dict:
    """Step 2: Enqueue new files. Returns stats dict."""
    _log_step(2, 5, "Enqueue New Files")
    _checkpoint("enqueue", "running")

    queue = TaskQueue(str(DB_PATH))
    raw_files = sorted(str(f.resolve()) for f in RAW_DIR.glob("*.md"))
    _log(f"  Found {len(raw_files)} raw files")

    added, skipped = queue.init_queue(raw_files)
    stats = queue.stats()
    queue.close()

    _log(f"  Enqueued: {added} new | Skipped: {skipped} existing")
    _log(f"  Queue: pending={stats['pending']}, done={stats['done']}, "
         f"failed={stats['failed']}, total={stats['total']}")

    if stats["pending"] == 0:
        _log("  ✅ No new articles to ingest")
    else:
        _log(f"  📥 {stats['pending']} articles ready for ingest")

    _checkpoint("enqueue", "completed", metadata=stats)
    return stats


def step_ingest(pending: int) -> dict:
    """Step 3: Run LLM ingest. Returns stats dict."""
    _log_step(3, 5, f"LLM Ingest ({pending} pending)")
    _checkpoint("ingest", "running")

    before_done = _count_status("done")
    before_failed = _count_status("failed")

    # Reset any orphaned running tasks before starting
    _reset_stuck_tasks()

    # Run smart_runner.sh as subprocess
    smart_runner = SCRIPTS_DIR / "ingest" / "smart_runner.sh"
    if not smart_runner.exists():
        _log("  ❌ smart_runner.sh not found")
        _checkpoint("ingest", "failed", error="smart_runner.sh not found")
        return {"done": 0, "failed": 0, "remaining": pending}

    ingest_rc = -1
    error_msg = None
    try:
        result = subprocess.run(
            ["bash", str(smart_runner)],
            cwd=str(LOOM_ROOT),
            capture_output=True, text=True, errors="replace",
            timeout=3600,  # 1 hour max
        )
        for line in result.stdout.splitlines():
            _log(f"  {line}")
        if result.stderr:
            for line in result.stderr.splitlines()[-10:]:
                _log(f"  [stderr] {line}")
        ingest_rc = result.returncode
    except subprocess.TimeoutExpired:
        _log("  ⚠️  Ingest timed out (1h limit) — killing subprocess")
        error_msg = "timeout"
    except Exception as e:
        _log(f"  ❌ Ingest subprocess error: {e}")
        error_msg = str(e)[:200]

    # Always compute stats from DB state (subprocess may have succeeded
    # even if stdout capture failed)
    after_done = _count_status("done")
    after_failed = _count_status("failed")
    new_done = after_done - before_done
    new_failed = after_failed - before_failed

    # Recover any orphaned running tasks after ingest
    _reset_stuck_tasks()
    remaining = _count_status("pending")

    _log(f"  Ingest: {before_done} → {after_done} done (+{new_done}) | "
         f"{remaining} remaining | {new_failed} failed")

    stats = {"done": new_done, "failed": new_failed, "remaining": remaining}

    if new_done > 0 and remaining == 0:
        _log("  ✅ Ingest complete")
        _checkpoint("ingest", "completed", metadata=stats)
    elif error_msg:
        _log(f"  ⚠️  Ingest had issues ({error_msg})")
        _checkpoint("ingest", "completed",
                     error=f"{error_msg}, partial={new_done}/{new_done+remaining}",
                     metadata=stats)
    elif ingest_rc != 0:
        _log(f"  ⚠️  Ingest had issues (rc={ingest_rc})")
        _checkpoint("ingest", "completed",
                     error=f"rc={ingest_rc}, partial={new_done}/{new_done+remaining}",
                     metadata=stats)
    else:
        _checkpoint("ingest", "completed", metadata=stats)

    return stats


def step_sync_vault() -> bool:
    """Step 4: Sync to Obsidian vault."""
    _log_step(4, 5, "Sync to Obsidian Vault")
    _checkpoint("sync", "running")

    if not VAULT_DIR.exists():
        _log(f"  ⚠️  Vault not mounted ({VAULT_DIR}), skipping sync")
        _checkpoint("sync", "completed", error="vault not mounted")
        return False

    try:
        # Sync raw/ — use bytes mode to survive non-UTF-8 filenames on exFAT
        result = subprocess.run(
            ["rsync", "-av", "--delete",
             str(RAW_DIR.parent) + "/", str(VAULT_DIR / "raw") + "/"],
            capture_output=True, timeout=120,
        )
        for line in result.stdout.decode("utf-8", errors="replace").splitlines()[-3:]:
            _log(f"  {line}")

        # Sync wiki/
        result = subprocess.run(
            ["rsync", "-av", "--delete",
             str(WIKI_DIR) + "/", str(VAULT_DIR / "wiki") + "/"],
            capture_output=True, timeout=120,
        )
        for line in result.stdout.decode("utf-8", errors="replace").splitlines()[-3:]:
            _log(f"  {line}")

        _log("  ✅ Vault sync complete")
        _checkpoint("sync", "completed")
        return True
    except Exception as e:
        _log(f"  ⚠️  Vault sync failed: {e}")
        _checkpoint("sync", "completed", error=str(e)[:200])
        return False


def step_digest(ingest_ok: bool, ingest_stats: dict) -> bool:
    """Step 5: Generate curated digest. ALWAYS runs (output guarantee)."""
    _log_step(5, 5, "Generate Curated Digest")
    _checkpoint("digest", "running")

    # Determine degradation mode
    degraded = not ingest_ok
    degrade_reason = ""
    if degraded:
        done = ingest_stats.get("done", 0)
        remaining = ingest_stats.get("remaining", 0)
        degrade_reason = (f"Ingest 部分完成 ({done} 成功, {remaining} 未处理). "
                          f"以下精选基于已入库文章。")

    daily_dir = WIKI_DIR / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)
    today_digest = daily_dir / f"{TZ.now_display().strftime('%Y-%m-%d')}.md"

    # Run curator inline via Python
    digest_script = (
        "import sys, os\n"
        f"sys.path.insert(0, '{SCRIPTS_DIR}')\n"
        "from curator import load_digest_state, save_digest_state\n"
        "from curator import get_curated_articles_since, get_curated_articles\n"
        "from curator import llm_curate, CuratorError, _format_digest\n"
        "from timezone import TZ\n"
        "from datetime import datetime\n"
        "\n"
        f"degraded = {degraded}\n"
        f"degrade_reason = {json.dumps(degrade_reason)}\n"
        "\n"
        "since_ts = load_digest_state()\n"
        "if since_ts:\n"
        "    articles = get_curated_articles_since(since_ts, top_n=50)\n"
        "else:\n"
        "    articles = get_curated_articles(days=1, top_n=50)\n"
        "\n"
        "if not articles:\n"
        "    if degraded:\n"
        "        msg = (\n"
        "            '📭 今日无新内容入库。'\n"
        "            + chr(10) + chr(10)\n"
        "            + '⚠️ 降级模式: ' + degrade_reason\n"
        "        )\n"
        "        print(msg)\n"
        "    else:\n"
        "        print('📭 暂无新文章入库。')\n"
        "    import sys as _sys; _sys.exit(0)\n"
        "\n"
        "curation_degraded = degraded\n"
        "curation_reason = degrade_reason\n"
        "if len(articles) > 10:\n"
        "    try:\n"
        "        articles = llm_curate(articles, top_n=10)\n"
        "    except CuratorError as e:\n"
        "        curation_degraded = True\n"
        "        curation_reason = str(e)\n"
        "        articles = articles[:10]\n"
        "else:\n"
        "    articles = articles[:10]\n"
        "\n"
        "subtitle = f'增量精选 (since {since_ts} UTC · ' + TZ.fmt_display() + ' SGT)' if since_ts else '最近 1 天'\n"
        "digest = _format_digest(articles, subtitle=subtitle,\n"
        "                       degraded=curation_degraded,\n"
        "                       degrade_reason=curation_reason)\n"
        "save_digest_state(TZ.fmt_utc())\n"
        "print(digest)\n"
    )

    try:
        result = subprocess.run(
            [sys.executable, "-c", digest_script],
            capture_output=True, text=True, timeout=300,
            cwd=str(LOOM_ROOT),
        )
        digest_text = result.stdout

        if result.stderr:
            for line in result.stderr.splitlines()[-5:]:
                _log(f"  [curator] {line}")

        if result.returncode != 0:
            _log(f"  ⚠️  Digest generation failed (rc={result.returncode})")
            _log(f"  {result.stderr[:500] if result.stderr else 'no stderr'}")
            _checkpoint("digest", "failed", error=f"rc={result.returncode}")
            return False

        # Write digest to file
        today_digest.write_text(digest_text)
        _log(f"  📄 Digest saved to {today_digest}")

        # Print digest summary
        lines = digest_text.strip().split("\n")
        _log(f"  Digest: {len(lines)} lines, {len(digest_text)} chars")
        for line in lines[:3]:
            _log(f"  {line}")
        if len(lines) > 3:
            _log(f"  ... ({len(lines) - 3} more lines)")

        _checkpoint("digest", "completed",
                     metadata={"size": len(digest_text), "lines": len(lines),
                               "degraded": degraded})
        return True

    except subprocess.TimeoutExpired:
        _log("  ⚠️  Digest generation timed out")
        _checkpoint("digest", "failed", error="timeout")
        return False
    except Exception as e:
        _log(f"  ❌ Digest error: {e}")
        _checkpoint("digest", "failed", error=str(e)[:200])
        return False


# ── Helpers ───────────────────────────────────────────────────

def _count_status(status: str) -> int:
    conn = sqlite3.connect(str(DB_PATH))
    row = conn.execute(
        "SELECT COUNT(*) FROM ingest_tasks WHERE status = ?", (status,)
    ).fetchone()
    conn.close()
    return row[0] if row else 0


def _reset_stuck_tasks():
    """Reset orphaned running tasks back to pending."""
    conn = sqlite3.connect(str(DB_PATH))
    cur = conn.execute(
        "UPDATE ingest_tasks SET status='pending', started_at=NULL "
        "WHERE status='running'"
    )
    if cur.rowcount > 0:
        _log(f"  🔄 Reset {cur.rowcount} orphaned running task(s) → pending")
    conn.commit()
    conn.close()


def _write_pid():
    """Write PID file, refusing to start if another pipeline is running."""
    if PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text().strip())
            if old_pid != os.getpid() and _pid_alive(old_pid):
                _log(f"⛔ Another pipeline is already running (PID {old_pid}). Refusing to start.")
                sys.exit(0)
        except (ValueError, ProcessLookupError):
            pass  # Stale or invalid PID file
    PID_FILE.write_text(str(os.getpid()))


def _pid_alive(pid: int) -> bool:
    """Check if a process is alive."""
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _remove_pid():
    if PID_FILE.exists():
        PID_FILE.unlink(missing_ok=True)


# ── Main ──────────────────────────────────────────────────────

def run_pipeline(resume: bool = False, single_step: str = None):
    """Execute the full pipeline with resilience guarantees."""
    global _shutdown_requested

    _ensure_pipeline_state_table()
    _write_pid()

    # Initialize structured logging
    try:
        from ingest.pipeline_logger import log_event as _ple
    except ImportError:
        _ple = lambda *a, **k: None

    try:
        _log_header(f"Cognitive Flywheel Pipeline — {RUN_ID}")
        _log(f"PID: {os.getpid()} | Log: {PIPELINE_LOG}")

        # Pre-flight
        if not DB_PATH.exists():
            _log(f"❌ Database not found: {DB_PATH}")
            return 1

        before_pending = _count_status("pending")
        before_done = _count_status("done")
        before_raw = len(list(RAW_DIR.glob("*.md"))) if RAW_DIR.exists() else 0

        _ple("pipeline_start", level="INFO",
             run_id=RUN_ID, pid=os.getpid(),
             pending=before_pending, done=before_done, raw_files=before_raw)
        _log(f"Pre-flight: raw={before_raw} | DB: done={before_done}, "
             f"pending={before_pending}")

        # Determine starting step
        steps = ["fetch", "enqueue", "ingest", "sync", "digest"]
        start_idx = 0

        if resume:
            last = _get_last_checkpoint()
            if last and last in steps:
                idx = steps.index(last)
                start_idx = idx + 1
                _log(f"Resuming from step: {steps[start_idx] if start_idx < len(steps) else 'done'}")
            else:
                _log("No checkpoint found, starting from beginning")

        if single_step:
            if single_step not in steps:
                _log(f"❌ Unknown step: {single_step}. Valid: {steps}")
                return 1
            start_idx = steps.index(single_step)
            # For single step, we still need context
            _log(f"Running single step: {single_step}")

        results = {}
        ingest_ok = True
        ingest_stats = {"done": 0, "failed": 0, "remaining": 0}

        # ── Step 1: Fetch ──
        if start_idx <= 0 and not single_step:
            if _shutdown_requested:
                _log("⚠️  Shutdown before fetch")
                return 2
            results["fetch"] = step_fetch_rss()
        else:
            _log("  ⏭️  Skipping fetch (resume/single-step)")

        # ── Step 2: Enqueue ──
        if start_idx <= 1 and not single_step:
            if _shutdown_requested:
                _log("⚠️  Shutdown before enqueue")
                return 2
            results["enqueue"] = step_enqueue()
        else:
            _log("  ⏭️  Skipping enqueue (resume/single-step)")

        # ── Step 3: Ingest ──
        if start_idx <= 2 and (not single_step or single_step == "ingest"):
            pending = _count_status("pending")
            if pending > 0:
                if _shutdown_requested:
                    _log("⚠️  Shutdown before ingest")
                    return 2
                ingest_stats = step_ingest(pending)
                ingest_ok = (ingest_stats.get("done", 0) > 0 and
                             ingest_stats.get("remaining", 0) == 0)
            else:
                _log("  ⚙️  No pending articles, skipping ingest")
                _checkpoint("ingest", "completed",
                             metadata={"done": 0, "failed": 0, "remaining": 0})
        else:
            _log("  ⏭️  Skipping ingest (resume)")

        # ── Step 4: Sync ──
        if start_idx <= 3 and not single_step:
            if _shutdown_requested:
                _log("⚠️  Shutdown before sync")
                return 2
            results["sync"] = step_sync_vault()
        else:
            _log("  ⏭️  Skipping sync (resume/single-step)")

        # ── Step 5: Digest (ALWAYS runs — output guarantee) ──
        # NOTE: Even if shutdown was requested during ingest, we still run digest.
        # Digest is fast (<5 min) and is the primary user-facing output.
        if start_idx <= 4 and (not single_step or single_step == "digest"):
            results["digest"] = step_digest(ingest_ok, ingest_stats)
        else:
            _log("  ⏭️  Skipping digest (resume)")

        # ── Summary ──
        _log_header("Pipeline Summary")
        after_done = _count_status("done")
        after_pending = _count_status("pending")
        after_failed = _count_status("failed")
        after_raw = len(list(RAW_DIR.glob("*.md"))) if RAW_DIR.exists() else 0

        _log(f"  Raw files: {before_raw} → {after_raw} "
             f"(+{after_raw - before_raw})")
        _log(f"  Ingested:  {before_done} → {after_done} "
             f"(+{after_done - before_done})")
        _log(f"  Pending:   {after_pending}")
        _log(f"  Failed:    {after_failed}")

        failures = sum(1 for v in results.values()
                       if isinstance(v, bool) and not v)
        if failures == 0:
            _log("✅ All steps completed successfully")
            return 0
        else:
            _log(f"⚠️  {failures} step(s) had issues — check log for details")
            return 0 if results.get("digest", False) else 1

    except Exception as e:
        _log(f"💥 Pipeline crashed: {e}")
        import traceback
        _log(traceback.format_exc())
        return 1
    finally:
        _remove_pid()
        _log(f"Done: {TZ.fmt_display()}")
        _log(f"Log: {PIPELINE_LOG}")


def main():
    parser = argparse.ArgumentParser(
        description="Resilient Cognitive Flywheel Pipeline Runner"
    )
    parser.add_argument("--resume", action="store_true",
                        help="Resume from last checkpoint")
    parser.add_argument("--step", type=str, default=None,
                        help="Run a single step (fetch|enqueue|ingest|sync|digest)")
    args = parser.parse_args()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    sys.exit(run_pipeline(resume=args.resume, single_step=args.step))


if __name__ == "__main__":
    main()
