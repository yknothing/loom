#!/usr/bin/env python3
"""
parallel_runner.py — Multi-worker ingest runner (optional).

⚠️  DEFAULT: workers=1 (serial). Increase only when rate limits allow.
Each worker claims one task at a time from the shared SQLite queue.

ADR-003: PID file + heartbeat for watchdog monitoring.
"""

import argparse
import json
import os
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock

# ── PID file & heartbeat ─────────────────────────────────────
PID_FILE = None
HEARTBEAT_FILE = None
_shutdown_requested = False


def _handle_signal(signum, frame):
    global _shutdown_requested
    name = signal.Signals(signum).name
    print(f"\n⚠️  Received {name} — finishing current task then exiting...", flush=True)
    _shutdown_requested = True


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


def _write_heartbeat():
    """Update heartbeat timestamp for watchdog."""
    if HEARTBEAT_FILE:
        HEARTBEAT_FILE.write_text(
            f"{time.time()}\npid={os.getpid()}\n"
        )

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from ingest.task_queue import TaskQueue
from ingest.error_logger import log_failure
from ingest.config import db_path

try:
    from ingest.pipeline_logger import log_event as _log_event
except ImportError:  # pragma: no cover - pipeline_logger is always present in prod
    def _log_event(event_name, **fields):
        pass

DB_PATH = db_path()

_print_lock = Lock()
_claim_lock = Lock()


def work_one_task(
    base_url: str,
    model: str,
    timeout: int,
    max_retries: int,
    provider: str = "mimo",
) -> dict:
    """Process a single task. Called from worker threads."""
    from ingest.worker import call_llm
    from ingest.wiki_writer import write_ingest_result, append_log
    from ingest.providers import fallback_provider, get_provider
    from ingest.error_classifier import is_content_filter

    queue = TaskQueue(str(DB_PATH))

    try:
        with _claim_lock:
            task = queue.claim_next()
        if not task:
            queue.close()
            return {"claimed": False}

        filepath = task["filepath"]
        used_provider = provider
        result = call_llm(
            filepath=filepath,
            base_url=base_url,
            model=model,
            timeout=timeout,
            max_retries=max_retries,
            provider=provider,
        )

        if not result["success"] and is_content_filter(result.get("error")):
            # The provider refused the article under its own content policy.
            # That is a property of the provider, not of the article, so the
            # task is retried ONCE on the configured fallback provider instead
            # of being failed (2026-12-05: 12 of 22 articles in one batch).
            fb = fallback_provider()
            if fb and fb != provider:
                _log_event("ingest_provider_fallback", level="WARNING",
                           task_id=task["id"], from_provider=provider,
                           to_provider=fb, reason="content_filter")
                # The fallback always speaks its own model: the primary model name
                # (e.g. glm-5.3-flash) is meaningless on another provider.
                model = get_provider(fb)["model"]
                used_provider = fb
                result = call_llm(
                    filepath=filepath,
                    base_url="",
                    model=model,
                    timeout=timeout,
                    max_retries=max_retries,
                    provider=fb,
                )
                result["error_log"] = (result.get("error_log") or []) + [
                    {"attempt": 1, "phase": "http", "error_type": "content_filter",
                     "message": "primary provider rejected the request (content policy)"}]

        if result["success"]:
            queue.complete_task(
                task_id=task["id"],
                result=result["result"],
                model=model,
                input_tokens=result["input_tokens"],
                output_tokens=result["output_tokens"],
            )
            updated_pages = write_ingest_result(result["result"])
            append_log(
                source=filepath,
                title=result["result"].get("title_en", ""),
                updated_pages=updated_pages,
                tokens_in=result["input_tokens"],
                tokens_out=result["output_tokens"],
                model=model,
            )
            title = result["result"].get("title_en", Path(filepath).stem)[:60]
            return {
                "claimed": True, "success": True,
                "task_id": task["id"],
                "title": title,
                "latency": result["latency_ms"],
                "tokens": f"{result['input_tokens']}+{result['output_tokens']}",
                "provider": used_provider,
                "model": model,
            }
        else:
            queue.fail_task(task_id=task["id"], error=result["error"])
            log_failure(
                filepath=filepath,
                error=result["error"],
                error_log=result.get("error_log", []),
                title=Path(filepath).name[:60],
            )
            return {
                "claimed": True, "success": False,
                "task_id": task["id"],
                "title": Path(filepath).name[:60],
                "error": result["error"][:120],
                "error_log": result.get("error_log", []),
                "provider": used_provider,
                "model": model,
            }
    finally:
        queue.close()


def main():
    parser = argparse.ArgumentParser(description="Parallel LLM Ingest Runner")
    parser.add_argument("--workers", type=int, default=1,
                        help="Parallel workers (default: 1 = serial)")
    parser.add_argument("--model", default="mimo-v2.5-pro")
    parser.add_argument("--base-url",
                        default="https://token-plan-sgp.xiaomimimo.com/v1")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--max", type=int, default=0)
    parser.add_argument("--rpm", type=int, default=15)
    parser.add_argument("--delay", type=float, default=3.0,
                        help="Delay between requests in seconds (serial mode)")
    parser.add_argument("--provider", default="mimo",
                        choices=["mimo", "kimi", "deepseek", "volcengine-plan", "zai", "sensenova", "sensenova-glm"],
                        help="LLM provider (default: mimo)")
    parser.add_argument("--pid-file", default=None,
                        help="PID file path for watchdog monitoring")
    parser.add_argument("--heartbeat-file", default=None,
                        help="Heartbeat file path for watchdog monitoring")
    args = parser.parse_args()

    # ── PID file & heartbeat setup (ADR-003) ──
    global PID_FILE, HEARTBEAT_FILE
    if args.pid_file:
        PID_FILE = Path(args.pid_file)
        PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        PID_FILE.write_text(str(os.getpid()))
        print(f"📝 PID file: {PID_FILE}")
    if args.heartbeat_file:
        HEARTBEAT_FILE = Path(args.heartbeat_file)
        HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        _write_heartbeat()

    # Set defaults per provider from config (single source of truth)
    from ingest.providers import get_provider
    prov = get_provider(args.provider)
    if args.model == "mimo-v2.5-pro":
        args.model = prov["model"]
    if args.base_url == "https://token-plan-sgp.xiaomimimo.com/v1":
        args.base_url = prov["base_url"]

    queue = TaskQueue(str(DB_PATH))
    queue.reset_stuck_tasks()
    stats = queue.stats()
    pending = stats["pending"]

    if pending == 0:
        print("✅ No pending tasks.")
        queue.close()
        return

    print(f"🧠 Ingest Runner (workers={args.workers})")
    print(f"   Provider: {args.provider} | Model: {args.model} | Pending: {pending} | RPM limit: {args.rpm}")
    print()

    start_time = time.time()
    initial_done = stats["done"]
    initial_failed = stats["failed"]
    done_count = 0
    fail_count = 0
    max_articles = args.max if args.max > 0 else pending

    # Structured logging integration
    try:
        from ingest.pipeline_logger import log_event, log_context
    except ImportError:
        log_event = lambda *a, **k: None
        log_context = lambda **k: __import__("contextlib").nullcontext()

    log_event("ingest_batch_start", level="INFO",
              provider=args.provider, model=args.model,
              batch_size=max_articles, pending_total=pending,
              rpm_limit=args.rpm)

    if args.workers == 1:
        # --- Serial mode with delay ---
        from ingest.rate_limiter import RateLimiter
        rate_limiter = RateLimiter(rpm=args.rpm, tpm=10_000_000)

        last_heartbeat = time.time()
        for i in range(max_articles):
            if _shutdown_requested:
                print("\n⚠️  Shutdown requested — stopping after current batch", flush=True)
                break

            rate_limiter.acquire_sync(estimated_tokens=2000)
            result = work_one_task(
                args.base_url, args.model, args.timeout, args.max_retries,
                args.provider,
            )

            if not result.get("claimed"):
                break

            if result["success"]:
                done_count += 1
                print(f"  ✅ [{initial_done + done_count}] {result['title']} "
                      f"({result['latency']:.0f}ms, {result['tokens']}tok)")
                log_event("ingest_task_complete", level="INFO",
                          task_id=result.get('task_id'),
                          title=result.get('title','')[:80],
                          duration_ms=result.get('latency',0),
                          tokens=result.get('tokens',''),
                          provider=args.provider, model=args.model)
            else:
                fail_count += 1
                print(f"  ❌ [{initial_done + done_count + fail_count}] "
                      f"{result['title']}")
                print(f"      → {result.get('error', '?')[:120]}")
                log_event("ingest_task_failed", level="ERROR",
                          task_id=result.get('task_id'),
                          title=result.get('title','')[:80],
                          error=result.get('error','')[:200],
                          provider=args.provider, model=args.model)

            if done_count + fail_count >= max_articles:
                break

            if args.delay > 0:
                time.sleep(args.delay)

            # Heartbeat every 30s
            now = time.time()
            if now - last_heartbeat > 30:
                _write_heartbeat()
                last_heartbeat = now
    else:
        # --- Parallel mode ---
        from ingest.rate_limiter import RateLimiter
        rate_limiter = RateLimiter(rpm=args.rpm, tpm=10_000_000)

        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {}
            submitted = 0

            # Initial submit
            batch = min(args.workers * 2, max_articles)
            while submitted < batch:
                rate_limiter.acquire_sync(estimated_tokens=2000)
                fut = executor.submit(
                    work_one_task,
                    args.base_url, args.model, args.timeout, args.max_retries,
                    args.provider,
                )
                futures[fut] = submitted
                submitted += 1

            last_heartbeat = time.time()
            while futures:
                if _shutdown_requested:
                    print("\n⚠️  Shutdown requested — stopping after current batch", flush=True)
                    break

                for fut in as_completed(futures):
                    try:
                        result = fut.result()
                    except Exception as e:
                        fail_count += 1
                        print(f"  💥 Worker crashed: {e}")
                        del futures[fut]
                        continue

                    del futures[fut]

                    if not result.get("claimed"):
                        continue

                    if result["success"]:
                        done_count += 1
                        with _print_lock:
                            print(f"  ✅ [{initial_done + done_count}] "
                                  f"{result['title']} ({result['latency']:.0f}ms)")
                    else:
                        fail_count += 1
                        with _print_lock:
                            print(f"  ❌ {result['title']}: "
                                  f"{result.get('error', '?')[:100]}")

                    if done_count + fail_count >= max_articles:
                        break

                    # Submit next
                    rate_limiter.acquire_sync(estimated_tokens=2000)
                    new_fut = executor.submit(
                        work_one_task,
                        args.base_url, args.model, args.timeout, args.max_retries,
                        args.provider,
                    )
                    futures[new_fut] = submitted
                    submitted += 1

                if done_count + fail_count >= max_articles:
                    break

                # Heartbeat every 30s
                now = time.time()
                if now - last_heartbeat > 30:
                    _write_heartbeat()
                    last_heartbeat = now

    elapsed = time.time() - start_time
    rate = (done_count + fail_count) / (elapsed / 60) if elapsed > 60 else 0
    print(f"\n🏁 Done: {done_count} | Failed: {fail_count} | "
          f"Elapsed: {elapsed/60:.1f}min | Rate: {rate:.1f}/min")

    log_event("ingest_batch_complete", level="INFO",
              processed=done_count + fail_count, succeeded=done_count,
              failed=fail_count, elapsed_min=round(elapsed/60, 1),
              rate_per_min=round(rate, 1),
              provider=args.provider, model=args.model,
              shutdown_reason="sigterm" if _shutdown_requested else "complete")

    if fail_count > 0:
        print(f"⚠️  {fail_count} failures logged. Run --errors for details.")

    from ingest.wiki_writer import rebuild_index
    rebuild_index()
    queue.close()

    # Cleanup PID file
    if PID_FILE and PID_FILE.exists():
        PID_FILE.unlink(missing_ok=True)

    print("✅ Complete.")


if __name__ == "__main__":
    main()
