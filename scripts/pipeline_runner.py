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
    python3 scripts/pipeline_runner.py --daemon     # Fork daemon + return immediately
    python3 scripts/pipeline_runner.py --status     # Poll daemon state → JSON
    python3 scripts/pipeline_runner.py --kill       # SIGTERM the daemon

Daemon mode: double-fork → setsid → runs pipeline independently.
The daemon is immune to exec timeout in the agent session.
Use --status to poll and --kill to control.
"""

import argparse
import json
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
import yaml
from datetime import datetime
from pathlib import Path
from typing import Optional

# Global timezone singleton
try:
    from scripts.timezone import TZ
except ImportError:
    from timezone import TZ

import notify

SCRIPTS_DIR = Path(__file__).resolve().parent
LOOM_ROOT = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from ingest.config import db_path, data_dir, log_dir, raw_dir, wiki_dir
from ingest.task_queue import TaskQueue
import runner_lock

DB_PATH = db_path()
LOG_DIR = log_dir()
RAW_DIR = raw_dir() / "rss"
WIKI_DIR = wiki_dir()
DATA_DIR = data_dir()
PID_FILE = Path("/tmp/loom-pipeline.pid")
VAULT_DIR = Path("/Volumes/t7_shield/ObsidianVault/llmwiki")

RUN_ID = TZ.now_display().strftime("%Y%m%d-%H%M%S")
PIPELINE_LOG = LOG_DIR / f"pipeline-{RUN_ID}.log"

# Minimum article count to advance digest state marker.
# Below this, save_digest_state() is NOT called so articles remain available
# for the next run.
MIN_ARTICLES_FOR_STATE_SAVE = 3

# ── Step 6: push + e2e evidence artifact (Unit 5) ────────────
def _today_digest_path() -> Path:
    return WIKI_DIR / "daily" / f"{TZ.today().strftime('%Y-%m-%d')}.md"


def e2e_path() -> Path:
    """log_dir/e2e-YYYYMMDD.json (display TZ). One file per day, last full run wins."""
    return LOG_DIR / f"e2e-{TZ.today().strftime('%Y%m%d')}.json"


class _E2eTrace:
    """Per-step evidence collected during one run; written to disk at finish or crash.

    Plain JSON on disk by design: it does not depend on the pipeline_state DB
    table, so a lost checkpoint never costs the run its evidence.
    """

    def __init__(self, run_id: str):
        self.run_id = run_id
        self.started_at = TZ.fmt_display()
        self.steps: dict = {}

    def record(self, step: str, ok, counts=None, duration_ms: int = 0, error=None):
        rec = {"ok": bool(ok), "counts": counts if isinstance(counts, dict) else {},
               "duration_ms": int(duration_ms)}
        if error:
            rec["error"] = str(error)[:300]
        self.steps[step] = rec

    def skip(self, step: str):
        self.steps[step] = {"ok": True, "skipped": True, "counts": {}, "duration_ms": 0}

    def fail(self, step: str, error) -> None:
        self.record(step, False, error=error)

    def write(self) -> Optional[Path]:
        """Best-effort. Returns the path written, or None if log_dir is unwritable."""
        doc = {"run_id": self.run_id, "started_at": self.started_at,
               "finished_at": TZ.fmt_display()}
        doc.update(self.steps)
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            path = e2e_path()
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2))
            tmp.replace(path)
            return path
        except OSError as e:
            _log(f"  ⚠️  e2e artifact not written: {e}")
            return None


def _digest_push_message(digest_path: Path) -> str:
    """Title + first link + Top-N line from the digest. Pure."""
    lines = [l.strip() for l in digest_path.read_text().splitlines() if l.strip()]
    title = lines[0] if lines else digest_path.name
    link = next((l for l in lines if l.startswith("🔗")), "")
    top = next((l for l in lines if "Top " in l), "")
    return "\n".join(l for l in (title, top, link) if l)


def step_push(digest_path: Path) -> dict:
    """Step 6: push the digest summary. Red line: no digest file → no push, no sent file."""
    started = time.time()
    _log_step(6, 6, "Push Digest")
    try:
        real = _is_real_digest(digest_path)
    except OSError:
        real = False
    if not real:
        _log("  ⏭️  No digest to push (missing or stub) — sent file NOT written")
        return {"ok": False, "error": "no_digest", "counts": {}, "duration_ms": _ms(started)}

    try:
        text = _digest_push_message(digest_path)
    except OSError as e:
        # Vanished between the existence check and the read: same outcome as
        # "no digest". Push is the last step and must never crash the run.
        _log(f"  ⏭️  Digest unreadable, not pushed: {e}")
        return {"ok": False, "error": f"digest_unreadable: {e}"[:200], "counts": {},
                "duration_ms": _ms(started)}
    res = notify.notify(text)
    # sent-file status: pushed (delivered) | degraded (no token / transport
    # error) | disabled (switch off). The exact cause stays in `error`.
    status = "pushed" if res.status == "sent" else res.status
    doc = {"digest": str(digest_path), "time": TZ.fmt_display(), "run_id": RUN_ID,
           "status": status, "error": res.error or None}
    if res.status == "sent":
        doc["message_id"] = res.message_id
    _write_json_atomic(LOG_DIR / "digest-sent.json", doc)
    _log(f"  📤 Push {status}" + (f" ({doc['error']})" if doc["error"] else ""))
    return {"ok": res.status == "sent", "counts": {"status": status},
            "duration_ms": _ms(started),
            "error": doc["error"] or (None if res.status == "sent" else res.status)}


def _ms(started: float) -> int:
    return int((time.time() - started) * 1000)


def _write_json_atomic(path: Path, doc) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2))
        tmp.replace(path)
    except OSError as e:
        _log(f"  ⚠️  could not write {path.name}: {e}")


_TRACE: Optional[_E2eTrace] = None
_STEP: str = ""   # step currently executing; a crash is attributed to it

# Authoritative single-instance lock (Unit 4). Path from config (pipeline.lock_file)
# via runner_lock.lock_path(); SMART_RUNNER_LOCK mirrors it for callers that
# take an explicit path. PID_FILE / DAEMON_PID_FILE are monitoring files only:
# written after the lock is acquired, never a gate.
SMART_RUNNER_LOCK = runner_lock.lock_path()


# ── The lock gate ─────────────────────────────────────────────

def _acquire_runner_lock() -> bool:
    """Take the authoritative lock before fetch. False = another runner is alive."""
    return runner_lock.acquire(SMART_RUNNER_LOCK)


def _release_runner_lock() -> None:
    """Release the lock if we own it; never raises."""
    try:
        runner_lock.release(SMART_RUNNER_LOCK)
    except Exception:
        pass


def _load_yaml_config() -> dict:
    """Load config/loom.yml (cached). Single source of truth for tunables (R1)."""
    global _YAML_CFG
    if _YAML_CFG is None:
        try:
            _YAML_CFG = yaml.safe_load((LOOM_ROOT / "config" / "loom.yml").read_text()) or {}
        except (OSError, yaml.YAMLError):
            _YAML_CFG = {}
    return _YAML_CFG


_YAML_CFG: Optional[dict] = None


def cfg_get(key: str, default=None):
    """Dot-separated config getter with a default. Never raises."""
    d = _load_yaml_config()
    for part in key.split("."):
        d = d.get(part) if isinstance(d, dict) else None
    return default if d is None else d


# Grace period between SIGTERM and SIGKILL for the child process group (seconds)
_CHILD_TERM_GRACE_S = 5.0
# Active child processes (each leads its own session/process group)
_active_children: list = []


def _python_cmd() -> list:
    """Interpreter command for subprocesses (pipeline.python_bin), word-split."""
    return shlex.split(str(cfg_get("pipeline.python_bin", "python3")))


def _spawn(cmd: list, cwd=None, stdout=None, stderr=None, env=None):
    """Start a child in its own session so the whole tree can be killed as a group."""
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=stdout, stderr=stderr, text=True, env=env,
        start_new_session=True,
    )
    _active_children.append(proc)
    return proc


def _kill_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _terminate_children(grace=_CHILD_TERM_GRACE_S):
    """SIGTERM every child process group, escalate to SIGKILL after grace seconds.

    Returns True if any live child was signalled.
    """
    victims = [p for p in _active_children if p.poll() is None]
    if not victims:
        return False
    for p in victims:
        _kill_group(p, signal.SIGTERM)
    deadline = time.monotonic() + grace
    for p in victims:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            p.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            pass
    for p in victims:
        if p.poll() is None:
            _kill_group(p, signal.SIGKILL)
    for p in victims:
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    # Keep only processes that are still alive
    _active_children[:] = [p for p in _active_children if p.poll() is None]
    return True


def _run_child(cmd, timeout, cwd=None, env=None):
    """subprocess.run replacement that kills the entire process group on timeout.

    Returns a CompletedProcess with .returncode/.stdout/.stderr.
    Raises subprocess.TimeoutExpired after the group has been killed.
    """
    proc = _spawn(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=_CHILD_TERM_GRACE_S)
        except subprocess.TimeoutExpired:
            pass
        if proc.poll() is None:
            _kill_group(proc, signal.SIGKILL)
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        raise
    finally:
        _active_children[:] = [p for p in _active_children if p.poll() is None]
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _advance_digest_state(reason: str = "") -> None:
    """Advance digest state marker even when digest is skipped/failed.

    Without this, a failed/skipped digest leaves the state marker stale,
    so the next run pulls articles from an ever-widening window.
    See analysis-2026-07-19-stale-articles.md RC2.
    """
    try:
        import subprocess as _sp
        _sp.run(
            [sys.executable, "-c",
             f"import sys; sys.path.insert(0, '{SCRIPTS_DIR}'); "
             f"from curator import save_digest_state; "
             f"from timezone import TZ; "
             f"save_digest_state(TZ.fmt_utc())"],
            capture_output=True, text=True, timeout=10,
            cwd=str(LOOM_ROOT),
        )
        _log(f"  📌 Digest state marker advanced ({reason})")
    except Exception as e:
        _log(f"  ⚠️ Could not advance digest state marker: {e}")


# ── Signal handling ───────────────────────────────────────────
_shutdown_requested = False


def _handle_signal(signum, frame):
    global _shutdown_requested
    name = signal.Signals(signum).name
    _log(f"⚠️  Received {name} — graceful shutdown in progress...")
    _shutdown_requested = True
    # RC3 fix: kill the whole child process group NOW. The main thread may be
    # blocked in communicate() inside _run_child; children must not outlive us.
    killed = False
    try:
        killed = _terminate_children(grace=1.0)
        if killed:
            _log("  🔔 Terminated child process group(s)")
    except Exception as e:  # noqa: BLE001 - never let the handler crash
        _log(f"  ⚠️  Child termination failed: {e}")
    try:
        from ingest.pipeline_logger import log_event
        log_event("pipeline_shutdown", level="CRITICAL",
                  reason=name, run_id=RUN_ID, children_killed=int(killed))
    except Exception:
        pass


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


# ── Logging ───────────────────────────────────────────────────

# Structured tag patterns for agent-parseable logs:
#   [STEP:step_name/total] — step transition
#   [DONE:step_name] key=val … — step completion
#   [WARN:step_name] reason key=val … — warning
#   [ERROR:step_name] reason key=val … — error
import re as _re

_TAG_RE = _re.compile(r'\[(?:STEP|DONE|WARN|ERROR):')


def _log(msg: str):
    ts = TZ.now_display().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with open(PIPELINE_LOG, "a") as f:
        f.write(line + "\n")


def _fmt_kv(**kwargs) -> str:
    """Format key=value pairs for structured log tags."""
    return " ".join(f"{k}={v}" for k, v in kwargs.items() if v is not None)


def _log_header(msg: str):
    _log("")
    _log("=" * 56)
    _log(f"  {msg}")
    _log("=" * 56)


# Step name lookup for structured tags
_STEP_NAMES = {1: "fetch", 2: "enqueue", 3: "ingest", 4: "sync", 5: "digest"}


def _log_step(step_num: int, total: int, name: str):
    """Log a step transition with a structured [STEP:step_name/total] tag."""
    step_key = _STEP_NAMES.get(step_num, name.lower().split()[0])
    _log("")
    _log(f"── Step {step_num}/{total}: {name} ──")
    _log(f"[STEP:{step_key}/{total}] {name}")


def _log_done(step: str, **kwargs):
    """Log step completion with [DONE:step] tag and key=value data."""
    kv = _fmt_kv(**kwargs)
    _log(f"[DONE:{step}] {kv}")


def _log_warn(step: str, reason: str, **kwargs):
    """Log a warning with [WARN:step] tag and key=value data."""
    kv = _fmt_kv(**kwargs)
    parts = [f"[WARN:{step}]", reason]
    if kv:
        parts.append(kv)
    _log(" ".join(parts))


def _log_error(step: str, reason: str, **kwargs):
    """Log an error with [ERROR:step] tag and key=value data."""
    kv = _fmt_kv(**kwargs)
    parts = [f"[ERROR:{step}]", reason]
    if kv:
        parts.append(kv)
    _log(" ".join(parts))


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


def _reset_stale_pipeline_state():
    """Reset stale 'running' pipeline_state entries older than 1 hour.

    Crashed/killed pipelines leave status='running' forever.
    This marks them as 'failed' with error='stale_reset' so they don't
    block analysis or confuse --status queries.
    """
    try:
        conn = sqlite3.connect(str(DB_PATH))
        cur = conn.execute(
            "UPDATE pipeline_state SET status='failed', error='stale_reset', "
            "completed_at=datetime('now') "
            "WHERE status='running' AND started_at < datetime('now', '-1 hour')"
        )
        if cur.rowcount > 0:
            _log(f"  🧹 Reset {cur.rowcount} stale pipeline_state entry(ies) → failed")
        conn.commit()
        conn.close()
    except sqlite3.OperationalError:
        pass  # Table doesn't exist yet — harmless


_pipeline_state_ready = False


def _checkpoint(step: str, status: str = "completed", error: str = None,
                metadata: dict = None):
    """Record a pipeline step checkpoint.

    Telemetry must never kill a run (R5/R10): on a fresh DB the table is created
    on first use, and any failure is logged as a WARNING instead of propagating.
    A boss that loses its audit trail still delivers; a boss that dies because it
    could not write the audit trail delivers nothing.
    """
    global _pipeline_state_ready
    try:
        if not _pipeline_state_ready:
            _ensure_pipeline_state_table()
            _pipeline_state_ready = True
        conn = sqlite3.connect(str(DB_PATH))
        try:
            meta_json = json.dumps(metadata) if metadata else None
            conn.execute("""
                INSERT OR REPLACE INTO pipeline_state
                    (run_id, step, status, started_at, completed_at, error, metadata)
                VALUES (?, ?, ?, datetime('now'),
                        CASE WHEN ? != 'running' THEN datetime('now') ELSE NULL END,
                        ?, ?)
            """, (RUN_ID, step, status, status, error, meta_json))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        _log(f"  ⚠️  checkpoint({step}={status}) skipped: {exc}")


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

    result = _run_child(
        _python_cmd() + [str(SCRIPTS_DIR / "rss-fetch.py"),
                         "--timeout", "20", "--raw-dir", str(RAW_DIR)],
        timeout=int(cfg_get("pipeline.fetch_timeout_seconds", 1200)),
    )

    for line in result.stdout.splitlines():
        _log(f"  {line}")
    if result.stderr:
        for line in result.stderr.splitlines()[:5]:
            _log(f"  [stderr] {line}")

    # Step 1b: Web watches — 无 RSS 源检索抓取（非致命；2026-09-09 Bruce 提议）
    web_cfg = SCRIPTS_DIR.parent / "config" / "web-feeds.yml"
    if web_cfg.exists():
        try:
            result = _run_child(
                _python_cmd() + [str(SCRIPTS_DIR / "web-fetch.py")],
                timeout=600,
            )
            for line in result.stdout.splitlines()[:10]:
                _log(f"  {line}")
            if result.returncode != 0:
                _log(f"⚠️  Web fetch had errors (rc={result.returncode}), continuing...")
        except Exception as e:
            _log(f"⚠️  Web fetch skipped: {e}")

    after = len(list(RAW_DIR.glob("*.md"))) if RAW_DIR.exists() else 0
    new_count = after - before

    if result.returncode != 0:
        _log_error("fetch", "rss_fetch_failed", rc=result.returncode)
        _log("  ⛔ RSS fetch failed — pipeline stops here (no enqueue/ingest/digest)")
        _checkpoint("fetch", "failed", error=f"rc={result.returncode}",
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


def derive_ingest_ok(stats: dict) -> bool:
    """Ingest verdict for digest degradation.

    Lock refusal (external_runner=True) means another Smart Runner is actively
    draining the same queue — DB state stays current, NOT an ingest failure
    (evidence: pipeline-20260911-080008.log, +321 ingested overnight while
    this run was refused). Partial failure is when THIS invocation finished
    with articles left over.
    """
    if stats.get("external_runner"):
        return True
    return stats.get("done", 0) > 0 and stats.get("remaining", 0) == 0


def _is_real_digest(path) -> bool:
    """True only if the file exists with substantive content.

    A degradation stub (📭 今日无新内容入库, ~140 bytes) must not count as
    "today's digest exists" — otherwise a real digest never regenerates.
    """
    try:
        return path.exists() and path.stat().st_size >= 1000
    except OSError:
        return False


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
    external_runner = False
    try:
        # We hold the authoritative lock for this run; smart_runner.sh is our
        # subordinate and runs under that ownership (it must not re-acquire).
        child_env = dict(os.environ, LOOM_LOCK_OWNER_PID=str(os.getpid()))
        result = _run_child(
            ["bash", str(smart_runner)],
            cwd=str(LOOM_ROOT),
            timeout=3600,  # 1 hour max
            env=child_env,
        )
        for line in result.stdout.splitlines():
            _log(f"  {line}")
        if result.stderr:
            for line in result.stderr.splitlines()[-10:]:
                _log(f"  [stderr] {line}")
        ingest_rc = result.returncode
        # Lock refusal = another Smart Runner is actively draining the same
        # queue. NOT an ingest failure: DB state stays current, digest can
        # proceed normally.
        if "already running" in (result.stdout or ""):
            external_runner = True
            _log("  ℹ️  External Smart Runner is draining the queue — not an error")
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

    stats = {"done": new_done, "failed": new_failed, "remaining": remaining,
             "external_runner": external_runner}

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
        "from curator import llm_curate, CuratorError, _format_digest, curation_timeout\n"
        f"MIN_ARTICLES_FOR_STATE_SAVE = {MIN_ARTICLES_FOR_STATE_SAVE}\n"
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
        "state_saved = False\n"        "curation_reason = degrade_reason\n"
        "if articles:\n"
        "    try:\n"
        "        articles = llm_curate(articles, top_n=10, timeout=curation_timeout())\n"
        "    except CuratorError as e:\n"
        "        curation_degraded = True\n"
        "        curation_reason = str(e)\n"
        "        articles = articles[:10]\n"
        "\n"
        "subtitle = f'增量精选 (since {since_ts} UTC · ' + TZ.fmt_display() + ' SGT)' if since_ts else '最近 1 天'\n"
        "digest = _format_digest(articles, subtitle=subtitle,\n"
        "                       degraded=curation_degraded,\n"
        "                       degrade_reason=curation_reason)\n"
        "# degraded digests never advance the marker (2026-11-30): articles stay in\n"
        "# the window so the next healthy run can curate them.\n"
        "if curation_degraded and articles:\n"
        "    import sys as _sys2\n"
        "    print(f'[WARN:digest] degraded=1 state_marker_not_advanced reason={curation_reason[:80]!r}', file=_sys2.stderr)\n"
        "elif articles and len(articles) >= MIN_ARTICLES_FOR_STATE_SAVE:\n"
        "    save_digest_state(TZ.fmt_utc())\n"
        "    state_saved = True\n"
        "elif articles:\n"
        "    import sys as _sys2\n"
        "    print(f'[WARN:digest] insufficient_articles={len(articles)} threshold={MIN_ARTICLES_FOR_STATE_SAVE} state_marker_not_advanced', file=_sys2.stderr)\n"
        "    state_saved = False\n"
        "else:\n"
        "    state_saved = False\n"
        "import sys as _sys3\n"
        "print(f'state_saved={int(state_saved)}', file=_sys3.stderr)\n"
        "print(digest)\n"
    )

    try:
        result = _run_child(
            _python_cmd() + ["-c", digest_script],
            timeout=900,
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

        # RC2 fix: a tiny digest is a FAILURE - never write it, never count it as success.
        min_chars = int(cfg_get("pipeline.digest.min_chars", 500))
        if len(digest_text.strip()) < min_chars:
            _log_error("digest", "tiny_digest", size=len(digest_text), threshold=min_chars)
            _log("  ⛔ Digest too small — NOT written (state marker not advanced)")
            _checkpoint("digest", "failed", error=f"tiny_digest size={len(digest_text)}",
                        metadata={"size": len(digest_text), "degraded": degraded,
                                  "state_saved": False})
            return False
        today_digest.write_text(digest_text)
        _log(f"  📄 Digest saved to {today_digest}")

        # Print digest summary
        lines = digest_text.strip().split("\n")
        _log(f"  Digest: {len(lines)} lines, {len(digest_text)} chars")
        for line in lines[:3]:
            _log(f"  {line}")
        if len(lines) > 3:
            _log(f"  ... ({len(lines) - 3} more lines)")

        # state_saved comes from an explicit marker line printed by the child script,
        # not from guessing via stderr keywords.
        state_saved = bool(re.search(r"^state_saved=1$", result.stderr or "", re.M))

        _checkpoint("digest", "completed",
                     metadata={"size": len(digest_text), "lines": len(lines),
                               "degraded": degraded,
                               "state_saved": state_saved})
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


def _foreign_parallel_runner_alive() -> bool:
    """True if ANY parallel_runner process exists on this host.

    parallel_runner is invoked as ``python -m scripts.ingest.parallel_runner``
    and does not record its DB path on the command line, so this scan cannot
    tell which queue a matching process is working on. It exists only to catch
    runners started without the lock file; the lock PID stays authoritative.
    """
    try:
        r = subprocess.run(["pgrep", "-f", r"scripts[.]ingest[.]parallel_runner"],
                           capture_output=True, text=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def _smart_runner_alive() -> bool:
    """True if a Smart Runner / parallel_runner is alive.

    Decided by the authoritative lock (PID liveness via kill -0); the host-wide
    parallel_runner scan stays as a fallback for runners started without the
    lock (the lock PID stays authoritative).
    """
    if runner_lock.classify(SMART_RUNNER_LOCK) == runner_lock.ALIVE:
        return True
    return _foreign_parallel_runner_alive()


def _reset_stuck_tasks():
    """Reset orphaned running tasks back to pending - ONLY when no runner is alive.

    Resetting while a Smart Runner is still working would cause duplicate claims
    (two workers on the same task). Refuse loudly instead (R5: no silent failure).
    """
    if _smart_runner_alive():
        _log("  ⏭️  Reset skipped: a Smart Runner is still alive - not touching running tasks")
        return 0
    conn = sqlite3.connect(str(DB_PATH))
    cur = conn.execute(
        "UPDATE ingest_tasks SET status='pending', started_at=NULL "
        "WHERE status='running'"
    )
    conn.commit()
    conn.close()
    if cur.rowcount > 0:
        _log(f"  🔄 Reset {cur.rowcount} orphaned running task(s) → pending")
    return cur.rowcount


def _write_pid():
    """Write the monitoring PID file. Subordinate to the authoritative lock:
    the single-instance gate is the lock (checked in run_pipeline before this
    is called); this file is for external monitoring only and never gates.
    """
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
    if DAEMON_PID_FILE.exists():
        DAEMON_PID_FILE.unlink(missing_ok=True)


# ── Daemon infrastructure ────────────────────────────────────

DAEMON_PID_FILE = Path("/tmp/loom-pipeline-daemon.pid")
DAEMON_LOG_FILE = Path("/tmp/loom-pipeline-daemon.log")

# Max daemon log size: 5 MB per file, 20 backups → ~100 MB total ceiling
_MAX_LOG_BYTES = 5 * 1024 * 1024
_MAX_LOG_BACKUPS = 20


def _rotate_daemon_log():
    """Rotate daemon log if it exceeds _MAX_LOG_BYTES.

    Keeps up to _MAX_LOG_BACKUPS rotated copies (.1 … .20).
    Rotation: shift .19→.20, .18→.19, … .1→.2, rename current→.1.
    Total ceiling: ~100 MB (20 × 5 MB).
    Called at daemon startup, before redirecting file descriptors.
    """
    try:
        if not DAEMON_LOG_FILE.exists():
            return
        if DAEMON_LOG_FILE.stat().st_size < _MAX_LOG_BYTES:
            return
    except OSError:
        # Can't stat (permissions, broken symlink, etc.) — skip rotation
        return

    # Shift existing backups: .2→.3, .1→.2, then current→.1
    for i in range(_MAX_LOG_BACKUPS - 1, 0, -1):
        src = Path(str(DAEMON_LOG_FILE) + f".{i}")
        dst = Path(str(DAEMON_LOG_FILE) + f".{i + 1}")
        try:
            if src.exists():
                if dst.exists():
                    dst.unlink()
                src.rename(dst)
        except OSError:
            pass  # Best-effort rotation

    # Rename current log to .1
    backup1 = Path(str(DAEMON_LOG_FILE) + ".1")
    try:
        if backup1.exists():
            backup1.unlink()
        DAEMON_LOG_FILE.rename(backup1)
    except OSError:
        pass  # Best-effort


def _find_orphaned_daemon() -> Optional[int]:
    """Search for an orphaned pipeline_runner daemon process via ps.

    Called when the PID file isn't written within the timeout.
    Returns the PID if found, None otherwise.
    """
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid,ppid,command"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return None
    except (subprocess.TimeoutExpired, OSError):
        return None

    current_pid = os.getpid()
    for line in result.stdout.splitlines()[1:]:  # skip header
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        command = parts[2]
        # Match pipeline_runner.py with --daemon flag
        if pid != current_pid and "pipeline_runner.py" in command and "--daemon" in command:
            return pid
    return None


def _daemonize(run_id: str):
    """Double-fork daemonization. Returns immediately in the parent;
    the grandchild becomes a session leader and runs the pipeline."""
    # Fork 1: exit the original parent so the caller gets 0 return quickly.
    pid1 = os.fork()
    if pid1 > 0:
        # Original caller — write grandchild PID once it's ready, then return.
        # The child writes its PID after fork 2.
        _wait_for_daemon_pid()
        return False  # caller: daemon is now running

    # Child 1 (after fork 1)
    # Become session leader
    os.setsid()

    # Fork 2: the grandchild is the real daemon (not a session leader,
    # so it can never re-acquire a controlling terminal).
    pid2 = os.fork()
    if pid2 > 0:
        # Child 1 writes the grandchild PID and exits.
        DAEMON_PID_FILE.write_text(str(pid2) + "\n" + run_id)
        os._exit(0)

    # Grandchild (daemon)
    # Rotate log BEFORE redirecting file descriptors
    _rotate_daemon_log()

    # Redirect stdio to the daemon log file
    daemon_log_fd = os.open(
        str(DAEMON_LOG_FILE),
        os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644,
    )
    os.dup2(daemon_log_fd, sys.stdout.fileno())
    os.dup2(daemon_log_fd, sys.stderr.fileno())
    os.close(daemon_log_fd)

    # Close stdin
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, sys.stdin.fileno())
    os.close(devnull)

    # Set umask and working directory
    os.umask(0o022)
    os.chdir("/")

    return True  # daemon: go run the pipeline


def _wait_for_daemon_pid(timeout: float = 15.0):
    """Poll DAEMON_PID_FILE until it appears (written by fork-2 child).

    On timeout, attempts to recover via ps search for orphaned daemon.
    Only raises RuntimeError if no daemon process can be found.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if DAEMON_PID_FILE.exists():
            return
        time.sleep(0.1)
    # Timeout reached — try to find the orphaned daemon via ps
    orphan_pid = _find_orphaned_daemon()
    if orphan_pid is not None:
        # Write the PID file ourselves to recover
        DAEMON_PID_FILE.write_text(str(orphan_pid) + "\n")
        return
    raise RuntimeError(
        f"Daemon PID file not written within {timeout}s "
        f"and no orphaned daemon process found"
    )


def _filter_log_tail(lines: list, run_id: Optional[str],
                        max_lines: int = 20) -> list:
    """Filter daemon log lines to only show the current run.

    Strategy:
    1. If run_id is present, find the line containing the run_id
       (pipeline header: "Pipeline — {run_id}") and only show lines from there.
    2. If run_id is None or not found in log, fall back to last N lines.
    """
    if not lines:
        return []

    if run_id:
        # Find the start of the current run's output
        run_start_idx = None
        for i, line in enumerate(lines):
            if run_id in line:
                run_start_idx = i
                break

        if run_start_idx is not None:
            relevant = lines[run_start_idx:]
            return relevant[-max_lines:]

    # Fallback: last N lines (backward compatible)
    return lines[-max_lines:]


def _filter_compact(lines: list) -> list:
    """Extract only structured-tagged lines for agent consumption.

    Returns lines matching [STEP:], [DONE:], [WARN:], [ERROR:]
    in their original order.
    """
    return [l for l in lines if _TAG_RE.search(l)]


def _runner_summary(summary: str, runner: dict) -> str:
    """Append the authoritative-lock view to the status summary line."""
    r = runner or {}
    if r.get("alive"):
        tag = "runner=alive(pid=%s,age=%ss)" % (r.get("pid"), r.get("age_seconds"))
    else:
        tag = "runner=%s" % r.get("state", "free")
    return f"{summary} {tag}".strip()


def _build_summary(steps: dict, state: str) -> str:
    """Build a one-line machine-friendly status summary.

    Format: "step=status step=status …" or descriptive text for edge cases.
    Example: "fetch=ok enqueue=ok ingest=running(3/10) sync=pending digest=pending"
    """
    if state == "not_found" or not steps:
        if state == "not_found":
            return "not_found"
        return state

    parts = []
    step_order = ["fetch", "enqueue", "ingest", "sync", "digest"]
    for sname in step_order:
        if sname not in steps:
            continue
        s = steps[sname]
        status = s.get("status", "?")
        error = s.get("error", None)

        if status == "completed" and not error:
            parts.append(f"{sname}=ok")
        elif status == "completed" and error:
            parts.append(f"{sname}=warn({error[:20]})")
        elif status == "running":
            parts.append(f"{sname}=running")
        elif status == "failed":
            parts.append(f"{sname}=failed")
        else:
            parts.append(f"{sname}={status}")

    # Add steps not in standard order
    for sname, s in steps.items():
        if sname not in step_order:
            status = s.get("status", "?")
            parts.append(f"{sname}={status}")

    return " ".join(parts) if parts else state


def _status_json() -> str:
    """Return JSON status block for the daemon (--status).

    Keys:
      alive: bool
      pid: int|null
      run_id: str|null
      state: "starting"|"running"|"completed"|"dead"|"not_found"
      steps: dict (from pipeline_state table)
      summary: str — one-line machine-friendly digest (e.g. "fetch=ok ingest=running")
      log_tail: last 30 lines of daemon log (full)
      log_tail_compact: only [STEP:]/[DONE:]/[WARN:]/[ERROR:] tagged lines
      log_file: path to daemon log
      runner: dict — view of the authoritative lock (alive, state, pid, age_seconds)
    """
    result = {
        "alive": False,
        "pid": None,
        "run_id": None,
        "state": "not_found",
        "steps": {},
        "summary": "",
        "log_tail": [],
        "log_tail_compact": [],
        "log_file": str(DAEMON_LOG_FILE),
    }

    # Authoritative view first: the lock, not the daemon pid file, says whether
    # a runner is alive. A daemon whose pid file is gone but whose lock is live
    # is still reported as alive here.
    result["runner"] = runner_lock.status(SMART_RUNNER_LOCK)

    if not DAEMON_PID_FILE.exists():
        result["state"] = "not_found"
        # Check if there's a recently completed run in pipeline_state
        result["steps"] = _get_last_pipeline_state()
        result["summary"] = _runner_summary(_build_summary(result["steps"], "not_found"),
                                           result["runner"])
        return json.dumps(result, indent=2)

    content = DAEMON_PID_FILE.read_text().strip().split("\n", 1)
    pid = int(content[0])
    run_id = content[1] if len(content) > 1 else None
    result["pid"] = pid
    result["run_id"] = run_id

    if _pid_alive(pid):
        result["alive"] = True
        result["state"] = "running"
    else:
        result["state"] = "dead"
        # Check if daemon died before checkpointing (crash-on-start)
        if not _get_pipeline_state_for_run(run_id):
            result["state"] = "crashed"
            # Include crash tail for diagnostics
            if DAEMON_LOG_FILE.exists():
                crash_lines = DAEMON_LOG_FILE.read_text(errors="replace").splitlines()
                result["crash_tail"] = crash_lines[-30:]

    # Read pipeline_state for this run
    result["steps"] = _get_pipeline_state_for_run(run_id)

    # Determine overall completion
    steps = result["steps"]
    if steps:
        all_done = all(
            s.get("status") == "completed"
            for s in steps.values()
        )
        if all_done:
            result["state"] = "completed"

    # Build summary from step states
    result["summary"] = _runner_summary(_build_summary(steps, result["state"]),
                                       result["runner"])

    # Tail the log — filtered by run_id to avoid stale data from previous runs
    if DAEMON_LOG_FILE.exists():
        lines = DAEMON_LOG_FILE.read_text(errors="replace").splitlines()
        filtered = _filter_log_tail(lines, run_id, max_lines=30)
        result["log_tail"] = filtered
        result["log_tail_compact"] = _filter_compact(filtered)

    return json.dumps(result, indent=2)


def _kill_daemon() -> dict:
    """SIGTERM the daemon, return result dict."""
    if not DAEMON_PID_FILE.exists():
        return {"killed": False, "reason": "no pid file"}

    content = DAEMON_PID_FILE.read_text().strip().split("\n", 1)
    pid = int(content[0])

    if not _pid_alive(pid):
        DAEMON_PID_FILE.unlink(missing_ok=True)
        return {"killed": False, "reason": f"pid {pid} already dead"}

    os.kill(pid, signal.SIGTERM)
    # Wait up to 10s for graceful shutdown
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            DAEMON_PID_FILE.unlink(missing_ok=True)
            return {"killed": True, "pid": pid}
        time.sleep(0.2)

    # Force kill if still alive
    try:
        os.kill(pid, signal.SIGKILL)
        DAEMON_PID_FILE.unlink(missing_ok=True)
        return {"killed": True, "pid": pid, "forced": True}
    except ProcessLookupError:
        DAEMON_PID_FILE.unlink(missing_ok=True)
        return {"killed": True, "pid": pid}


def _get_pipeline_state_for_run(run_id: str) -> dict:
    """Get all pipeline_state rows for a given run_id."""
    if not run_id:
        return {}
    try:
        conn = sqlite3.connect(str(DB_PATH))
        rows = conn.execute("""
            SELECT step, status, started_at, completed_at, error
            FROM pipeline_state WHERE run_id = ?
            ORDER BY started_at
        """, (run_id,)).fetchall()
        conn.close()
    except sqlite3.OperationalError:
        return {}
    return {
        r[0]: {"status": r[1], "started_at": r[2], "completed_at": r[3], "error": r[4]}
        for r in rows
    }


def _get_last_pipeline_state() -> dict:
    """Get steps from the most recent completed run."""
    try:
        conn = sqlite3.connect(str(DB_PATH))
        row = conn.execute("""
            SELECT run_id FROM pipeline_state
            WHERE completed_at IS NOT NULL
            ORDER BY completed_at DESC LIMIT 1
        """).fetchone()
        conn.close()
    except sqlite3.OperationalError:
        return {}
    if row:
        return _get_pipeline_state_for_run(row[0])
    return {}


# ── Main ──────────────────────────────────────────────────────

def _apply_no_proxy_hosts(hosts) -> list:
    """[10-09 frozen spec #1] Merge domestic LLM endpoints into no_proxy.

    LLM traffic must not depend on proxy health: these are CN-direct endpoints,
    and proxy degradation must never starve ingest/curation again.
    (2026-11-02: Clash writes its 7897 into the macOS system proxy; urllib's
    getproxies() picks it up even with env vars unset. Explicit no_proxy keeps
    LLM hosts on the direct path for every child process.)
    Returns the hosts newly added (idempotent).
    """
    if not hosts:
        return []
    current = [h.strip() for h in
               (os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or "").split(",")
               if h.strip()]
    added = []
    for host in hosts:
        host = str(host).strip()
        if host and host not in current:
            current.append(host)
            added.append(host)
    if current:
        value = ",".join(current)
        os.environ["no_proxy"] = value
        os.environ["NO_PROXY"] = value
    return added


def _load_network_config() -> dict:
    """Load the network section from config/loom.yml (R1: values live in config)."""
    path = LOOM_ROOT / "config" / "loom.yml"
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cfg.get("network", {}) or {}
    except Exception as exc:  # recoverable: never block the pipeline on config read
        print(f"[network] WARN failed to read {path}: {exc}", flush=True)
        return {}


def run_pipeline(resume: bool = False, single_step: str = None,
                 skip_digest: bool = False):
    """Execute the full pipeline with resilience guarantees."""
    global _shutdown_requested

    # [10-09 spec #1] LLM hosts bypass the proxy before any step spawns children
    try:
        _apply_no_proxy_hosts(_load_network_config().get("no_proxy_hosts", []))
    except Exception as exc:
        print(f"[network] WARN no_proxy merge failed: {exc}", flush=True)

    # Single-instance gate (Unit 4): decided by the authoritative lock before
    # fetch. A stale lock (dead PID + older than watchdog) was already cleared
    # inside acquire(); what remains is a live owner or a too-recent dead one.
    if not _acquire_runner_lock():
        owner = runner_lock.read_lock(SMART_RUNNER_LOCK)
        holder = owner.pid if owner else None
        msg = (f"⛔ Pipeline already running (PID {holder}) — refusing to start. "
               f"Use --status to see the live runner.")
        print(msg, flush=True)
        _log(msg)
        try:
            from ingest.pipeline_logger import log_event
            log_event("pipeline_refused_lock", level="WARNING", run_id=RUN_ID, pid=holder)
        except Exception:
            pass
        return 3

    _ensure_pipeline_state_table()
    _reset_stale_pipeline_state()
    _write_pid()

    # Initialize structured logging
    try:
        from ingest.pipeline_logger import log_event as _ple
    except ImportError:
        _ple = lambda *a, **k: None

    # e2e evidence (Unit 5): full runs and --resume write the day's artifact.
    # A --step rescue run is not an end-to-end run and never rewrites it.
    global _TRACE, _STEP
    _TRACE = _E2eTrace(RUN_ID)
    _STEP = ""
    write_e2e = not single_step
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
        _t = time.time()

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
            _STEP = "fetch"
            results["fetch"] = step_fetch_rss()
            _TRACE.record("fetch", results["fetch"], duration_ms=_ms(_t))
            if not results["fetch"]:
                _log_error("fetch", "pipeline_aborted_downstream_skipped")
                _log("  ⛔ Pipeline aborted: fetch failed - enqueue/ingest/sync/digest skipped")
                _ple("pipeline_aborted", level="ERROR", reason="fetch_failed", run_id=RUN_ID)
                return 1
        else:
            _log("  ⏭️  Skipping fetch (resume/single-step)")
            if resume:
                _TRACE.skip("fetch")

        # ── Step 2: Enqueue ──
        if start_idx <= 1 and not single_step:
            if _shutdown_requested:
                _log("⚠️  Shutdown before enqueue")
                return 2
            _STEP = "enqueue"
            results["enqueue"] = step_enqueue()
            _TRACE.record("enqueue", True, counts=results["enqueue"], duration_ms=_ms(_t))
        else:
            _log("  ⏭️  Skipping enqueue (resume/single-step)")
            if resume:
                _TRACE.skip("enqueue")

        # ── Step 3: Ingest ──
        if start_idx <= 2 and (not single_step or single_step == "ingest"):
            pending = _count_status("pending")
            if pending > 0:
                if _shutdown_requested:
                    _log("⚠️  Shutdown before ingest")
                    return 2
                _STEP = "ingest"
                ingest_stats = step_ingest(pending)
                ingest_ok = derive_ingest_ok(ingest_stats)
            else:
                _log("  ⚙️  No pending articles, skipping ingest")
                _checkpoint("ingest", "completed",
                             metadata={"done": 0, "failed": 0, "remaining": 0})
            _TRACE.record("ingest", ingest_ok, counts=ingest_stats, duration_ms=_ms(_t))
        else:
            _log("  ⏭️  Skipping ingest (resume)")
            _TRACE.skip("ingest")

        # ── Step 4: Sync ──
        if start_idx <= 3 and not single_step:
            if _shutdown_requested:
                _log("⚠️  Shutdown before sync")
                return 2
            _STEP = "sync"
            results["sync"] = step_sync_vault()
            _TRACE.record("sync", results["sync"], duration_ms=_ms(_t))
        else:
            _log("  ⏭️  Skipping sync (resume/single-step)")
            if resume:
                _TRACE.skip("sync")

        # ── Step 5: Digest (ALWAYS runs — output guarantee) ──
        # NOTE: Even if shutdown was requested during ingest, we still run digest.
        # Digest is fast (<5 min) and is the primary user-facing output.
        _STEP = "digest"
        if skip_digest:
            # RC1 fix: Check if today's digest is missing — if so, morning run
            # likely failed. Generate digest instead of skipping.
            today_digest_path = WIKI_DIR / "daily" / f"{TZ.now_display().strftime('%Y-%m-%d')}.md"
            if not _is_real_digest(today_digest_path):
                _log("  [STEP:digest/5] Recovery: today's digest missing or stub → generating")
                digest_ok = step_digest(ingest_ok, ingest_stats)
                results["digest"] = digest_ok
                _TRACE.record("digest", digest_ok, duration_ms=_ms(_t))
                if not digest_ok:
                    # 2026-11-30 semantics: failed digest keeps the marker in
                    # place so the next healthy run re-curates the same window.
                    _log("  🚫 Digest failed — marker intentionally NOT advanced (retry next run)")
            else:
                _log("  [STEP:digest/5] Skipped (--skip-digest, today's digest exists)")
                _advance_digest_state("skip-digest mode")
                _checkpoint("digest", "completed", metadata={"skipped": True,
                               "state_advanced": True})
                _TRACE.skip("digest")
        elif start_idx <= 4 and (not single_step or single_step == "digest"):
            digest_ok = step_digest(ingest_ok, ingest_stats)
            results["digest"] = digest_ok
            _TRACE.record("digest", digest_ok, duration_ms=_ms(_t))
            if not digest_ok:
                # 2026-11-30 semantics (supersedes 2026-07-19 RC2 fix): a failed
                # digest must NOT advance the marker — the articles stay in the
                # window and the next healthy run curates them.
                _log("  🚫 Digest failed — marker intentionally NOT advanced (retry next run)")
        else:
            _log("  ⏭️  Skipping digest (resume)")
            _TRACE.skip("digest")

        # ── Step 6: Push (only a full run pushes; red line lives in step_push) ──
        _STEP = "push"
        _t = time.time()
        if write_e2e and results.get("digest") is not False:
            results["push"] = step_push(_today_digest_path())
            _TRACE.record("push", results["push"]["ok"], counts=results["push"]["counts"],
                          duration_ms=results["push"]["duration_ms"],
                          error=results["push"].get("error"))
        elif write_e2e:
            _TRACE.record("push", False, error="digest_failed_not_pushed", duration_ms=0)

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
        if _STEP and _STEP not in _TRACE.steps:
            _TRACE.fail(_STEP, e)
        return 1
    finally:
        if write_e2e:
            path = _TRACE.write()
            if path:
                _log(f"  🧾 e2e evidence: {path}")
        _TRACE = None
        _STEP = ""
        _remove_pid()
        _release_runner_lock()
        _log(f"Done: {TZ.fmt_display()}")
        _log(f"Log: {PIPELINE_LOG}")


def _check_foreground_guard(allow_foreground: bool = False):
    """Prevent accidental foreground pipeline runs in agent context.

    When OPENCLAW_SESSION_ID or OPENCLAW_AGENT_ID is set (or DAEMON_REQUIRED=1),
    foreground mode is blocked unless --allow-foreground is explicitly passed.
    This prevents the agent from bypassing daemon mode and getting SIGTERM'd.
    """
    if allow_foreground:
        return

    daemon_required = os.environ.get("DAEMON_REQUIRED", "").strip()
    in_agent_context = (
        os.environ.get("OPENCLAW_SESSION_ID", "").strip()
        or os.environ.get("OPENCLAW_AGENT_ID", "").strip()
    )

    if daemon_required or in_agent_context:
        print(
            "⛔ Foreground pipeline execution blocked in agent context.\n"
            "   Use --daemon to run in background (recommended).\n"
            "   Or pass --allow-foreground to override (for dev/testing).\n"
            "   Note: --status, --kill, --daemon, and --step bypass this guard.",
            file=sys.stderr,
        )
        sys.exit(2)


def main():
    parser = argparse.ArgumentParser(
        description="Resilient Cognitive Flywheel Pipeline Runner"
    )
    parser.add_argument("--daemon", action="store_true",
                        help="Double-fork daemon: start pipeline in background, return immediately")
    parser.add_argument("--status", action="store_true",
                        help="Poll daemon state and print JSON status")
    parser.add_argument("--kill", action="store_true",
                        help="SIGTERM the running daemon")
    parser.add_argument("--resume", action="store_true",
                        help="Resume from last checkpoint")
    parser.add_argument("--allow-foreground", action="store_true",
                        help="Override foreground guard (for dev/testing in agent context)")
    parser.add_argument("--step", type=str, default=None,
                        help="Run a single step (fetch|enqueue|ingest|sync|digest)")
    parser.add_argument("--skip-digest", action="store_true",
                        help="Skip digest step (for evening pre-fetch runs)")
    args = parser.parse_args()

    # ── Daemon control commands (fast, no pipeline execution) ──
    if args.status:
        print(_status_json())
        return

    if args.kill:
        result = _kill_daemon()
        print(json.dumps(result))
        return

    # ── Daemon mode: fork and return immediately ──
    if args.daemon:
        # The authoritative lock is the gate (acquired inside run_pipeline in
        # the grandchild). DAEMON_PID_FILE is subordinate: it is only consulted
        # to give an early, cheap "already running" answer before forking, and
        # only when its PID is actually alive (a dead PID file is cleaned up).
        if DAEMON_PID_FILE.exists():
            try:
                old_pid = int(DAEMON_PID_FILE.read_text().strip().split("\n", 1)[0])
                if old_pid != os.getpid() and _pid_alive(old_pid):
                    print(json.dumps({"error": f"Daemon already running (PID {old_pid}). Use --kill to stop it."}))
                    sys.exit(1)
            except (ValueError, IndexError):
                DAEMON_PID_FILE.unlink(missing_ok=True)

        if _daemonize(RUN_ID):
            # We are the daemon (grandchild). Run the pipeline normally.
            # But first, update the PID_FILE to point to the daemon's PID
            # so _remove_pid() cleans up correctly.
            PID_FILE.write_text(str(os.getpid()))
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            exit_code = run_pipeline(resume=args.resume, single_step=args.step,
                                     skip_digest=args.skip_digest)
            # Clean up daemon PID file
            DAEMON_PID_FILE.unlink(missing_ok=True)
            os._exit(exit_code)
        else:
            # We are the original caller — daemon is running, print the PID info
            content = DAEMON_PID_FILE.read_text().strip().split("\n", 1)
            print(json.dumps({"daemon_pid": int(content[0]), "run_id": content[1] if len(content) > 1 else None}))
            return

    # ── Normal foreground execution ──
    # --step is a quick single-step operation (e.g. digest rescue), not the
    # full pipeline. It's safe in agent context and should bypass the guard.
    if not args.step:
        _check_foreground_guard(allow_foreground=args.allow_foreground)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    sys.exit(run_pipeline(resume=args.resume, single_step=args.step,
                          skip_digest=args.skip_digest))


if __name__ == "__main__":
    main()
