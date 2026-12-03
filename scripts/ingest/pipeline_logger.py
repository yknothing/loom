#!/usr/bin/env python3
"""
pipeline_logger.py — Structured JSON-line logging for the Cognitive Flywheel.

Emits one JSON object per line to two sinks:
  1. Colourised human-readable console output (stderr).
  2. JSONL file at ``{log_dir}/pipeline-{date}.jsonl``.

Design goals (P0 incident 2026-07-06: 3 days of zero output, undiagnosable
because there were no structured logs):

  - Every log entry is valid JSON — greppable and machine-parseable.
  - Covers all audit points listed in the incident post-mortem.
  - Zero external dependencies (stdlib ``logging`` + ``json`` only).
  - Sensitive data (API keys, article content, error responses) is masked.
  - Works whether invoked as script, module, or subprocess.

Usage
-----

    from ingest.pipeline_logger import get_logger, log_event, log_context

    logger = get_logger(__name__)
    logger.info("traditional message")

    # Structured event (preferred)
    log_event("ingest_task_start", level="INFO",
              task_id=42, provider="zai", model="glm-5.2")

    # Context manager — auto-inject fields into every log_event inside
    with log_context(task_id=42, provider="zai"):
        log_event("ingest_task_complete", duration_ms=1234)
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

# ── Timezone singleton (dual import for script / module modes) ──

# Ensure scripts/ is on sys.path so `from timezone import TZ` works
# when this file is invoked directly (python3 scripts/ingest/pipeline_logger.py).
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

try:
    from timezone import TZ  # noqa: E402
except ImportError:
    # Fallback: minimal shim so the module can still be imported
    # in unusual environments (e.g. missing timezone.py).
    from datetime import datetime, timezone as _tz2, date as _date2

    class _TZShim:
        _tz = _tz2.utc
        _tz_name = "UTC"

        def now_display(self) -> datetime:
            return datetime.now(self._tz)

        def now_utc(self) -> datetime:
            return datetime.now(_tz2.utc)

        def today(self) -> _date2:
            return datetime.now(self._tz).date()

        def fmt_display(self, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
            return self.now_display().strftime(fmt)

    TZ = _TZShim()  # type: ignore[assignment]


# ── Constants ──────────────────────────────────────────────────

_MAX_CONSOLE_LINE = 500          # truncate individual console lines
_MAX_ROTATIONS = 3               # keep .1, .2, .3
_MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 MB
_RETENTION_DAYS = 30
_MAX_FIELD_LEN: dict[str, int] = {
    "article_content": 200,
    "error_response": 500,
    "response_body": 500,
    "content": 200,
    "raw_response": 500,
    "prompt": 200,
}

# ANSI colours per level
_COLOURS: dict[str, str] = {
    "DEBUG": "\033[36m",    # cyan
    "INFO": "\033[32m",     # green
    "WARNING": "\033[33m",  # yellow
    "ERROR": "\033[31m",    # red
    "CRITICAL": "\033[35m", # magenta
}
_RESET = "\033[0m"


# ── Config resolution ──────────────────────────────────────────

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent          # scripts/
_LOOM_ROOT = _SCRIPTS_DIR.parent                               # loom/

def _load_config() -> dict:
    """Load loom.yml — duplicated mini-loader to avoid circular imports."""
    import yaml as _yaml

    for name in ("loom.yml", "loom.example.yml"):
        p = _LOOM_ROOT / "config" / name
        if p.exists():
            with open(p) as f:
                return _yaml.safe_load(f) or {}
    return {}


def _resolve_log_dir() -> Path:
    """Return the log directory from config, falling back to ``log_dir``.

    LOOM_LOG_DIR overrides everything (same convention as LOOM_RUNNER_LOCK /
    LOOM_DB_OVERRIDE): tests set it so structured events never land in the
    production logs directory. Production ignores it.
    """
    env = os.environ.get("LOOM_LOG_DIR")
    if env:
        return Path(env)
    cfg = _load_config()
    # top-level log_dir (existing key in loom.yml)
    ld = cfg.get("log_dir")
    if not ld:
        ld = cfg.get("logging", {}).get("log_dir")
    if not ld:
        ld = str(_LOOM_ROOT / "logs")
    return Path(ld)


def _resolve_log_level() -> str:
    """Return configured log level string (default INFO)."""
    if _level_override:
        return _level_override.upper()
    cfg = _load_config()
    lvl = cfg.get("logging", {}).get("log_level", "INFO")
    if not lvl:
        lvl = "INFO"
    return str(lvl).upper()


# ── Sensitive-data masking ────────────────────────────────────

_API_KEY_PATTERN = re.compile(r"(sk-|Bearer\s+)?([A-Za-z0-9_\-]{20,})")


def _mask_api_key(value: str) -> str:
    """Mask an API key to first8…last4."""
    if len(value) <= 16:
        return value[:4] + "…" if len(value) > 4 else value
    return value[:8] + "…" + value[-4:]


def _mask_value(key: str, value: Any) -> Any:
    """Mask sensitive values based on key name and content."""
    if value is None:
        return None

    # Known long-text fields → truncate
    for pattern, max_len in _MAX_FIELD_LEN.items():
        if pattern in key.lower() and isinstance(value, str):
            if len(value) > max_len:
                return value[:max_len] + f"… ({len(value)} chars total)"
            return value

    # API-key-like fields
    if "api_key" in key.lower() or "apikey" in key.lower():
        if isinstance(value, str):
            return _mask_api_key(value)

    # Generic string: scrub embedded API keys
    if isinstance(value, str):
        def _replacer(m: re.Match) -> str:
            full = m.group(0)
            if len(full) <= 16:
                return full
            return full[:8] + "…" + full[-4:]

        return _API_KEY_PATTERN.sub(_replacer, value)

    return value


def _scrub_record(record: dict) -> dict:
    """Walk a dict and mask all sensitive values in-place."""
    out: dict[str, Any] = {}
    for k, v in record.items():
        if isinstance(v, dict):
            out[k] = _scrub_record(v)
        elif isinstance(v, list):
            out[k] = [_mask_value(k, item) if isinstance(item, str) else item
                      for item in v]
        else:
            out[k] = _mask_value(k, v)
    return out


# ── JSONL Formatters ──────────────────────────────────────────

class _JsonFormatter(logging.Formatter):
    """Format log records as JSON lines."""

    def format(self, record: logging.LogRecord) -> str:
        # Build the base JSON payload
        payload: dict[str, Any] = {
            "ts": TZ.now_display().isoformat(),
            "level": record.levelname,
            "logger": record.name,
        }

        # Use getMessage() so %-style args are resolved
        message = record.getMessage()

        # If the message is itself JSON (from log_event), merge it
        if message.startswith("{") and message.endswith("}"):
            try:
                embedded = json.loads(message)
                if isinstance(embedded, dict):
                    payload.update(embedded)
                else:
                    payload["message"] = message
            except json.JSONDecodeError:
                payload["message"] = message
        else:
            payload["message"] = message

        # Add any extra attributes attached to the record
        for attr in ("event", "task_id", "provider", "model", "duration_ms",
                      "error_type", "retry_count", "run_id"):
            val = getattr(record, attr, None)
            if val is not None:
                payload.setdefault(attr, val)

        # Exc info
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        # Mask sensitive data
        payload = _scrub_record(payload)

        return json.dumps(payload, ensure_ascii=False, default=str)


class _ConsoleFormatter(logging.Formatter):
    """Colourised, truncated single-line formatter for console output."""

    def format(self, record: logging.LogRecord) -> str:
        ts = TZ.now_display().strftime("%H:%M:%S")
        colour = _COLOURS.get(record.levelname, "")
        message = record.getMessage()

        # Extract event name if present
        event = getattr(record, "event", None)
        prefix = f"{colour}{ts} {record.levelname:<8}"
        if event:
            prefix += f" [{event}]"
        prefix += f"{_RESET} "

        line = prefix + message

        # Truncate
        if len(line) > _MAX_CONSOLE_LINE:
            line = line[:_MAX_CONSOLE_LINE - 20] + f"… ({len(line)} chars)"

        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)

        return line


# ── JSONL File Handler with rotation ──────────────────────────

class _JsonlHandler(logging.Handler):
    """
    Write JSON lines to ``{log_dir}/pipeline-{date}.jsonl``.

    - Daily file: one file per display-TZ date.
    - Size rotation: at 50 MB, rotate to ``.1``, ``.2``, ``.3``.
    - Retention: delete JSONL files older than 30 days on each emit.
    """

    def __init__(self, log_dir: Path, level: int = logging.INFO):
        super().__init__(level)
        self._log_dir = log_dir
        self._current_path: Optional[Path] = None
        self._current_date: Optional[str] = None
        self._lock = threading.Lock()

    def _date_str(self) -> str:
        return TZ.today().isoformat()

    def _resolve_path(self) -> Path:
        """Return today's JSONL path, rotating by date if needed."""
        today = self._date_str()
        if today != self._current_date or self._current_path is None:
            self._current_date = today
            self._current_path = self._log_dir / f"pipeline-{today}.jsonl"
        return self._current_path

    def _maybe_rotate(self, path: Path) -> None:
        """Rotate files if the current one exceeds max size."""
        try:
            if not path.exists() or path.stat().st_size < _MAX_FILE_SIZE:
                return
        except OSError:
            return

        # Shift .2 → .3, .1 → .2, current → .1
        for i in range(_MAX_ROTATIONS - 1, 0, -1):
            older = path.with_suffix(f".{i + 1}")
            newer = path.with_suffix(f".{i}")
            if older.exists():
                older.unlink()
            if newer.exists():
                newer.rename(older)
        # path → .1
        rotated = path.with_suffix(".1")
        if rotated.exists():
            rotated.unlink()
        path.rename(rotated)

    def _purge_old(self) -> None:
        """Delete JSONL files older than _RETENTION_DAYS."""
        cutoff = TZ.now_display() - timedelta(days=_RETENTION_DAYS)
        try:
            for f in self._log_dir.glob("pipeline-*.jsonl*"):
                try:
                    # Extract date from filename: pipeline-YYYY-MM-DD.jsonl[.N]
                    parts = f.name.replace("pipeline-", "").split(".")
                    date_str = parts[0]
                    file_date_parts = list(map(int, date_str.split("-")))
                    from datetime import date as _date
                    file_date = _date(*file_date_parts)
                    if file_date < cutoff.date():
                        f.unlink()
                except (ValueError, OSError):
                    continue
        except OSError:
            pass

    def emit(self, record: logging.LogRecord) -> None:
        with self._lock:
            path = self._resolve_path()
            self._maybe_rotate(path)
            try:
                self._log_dir.mkdir(parents=True, exist_ok=True)
                line = self.format(record)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                # Silently drop — logging must never crash the pipeline.
                pass

            # Purge old files occasionally (not every record)
            if os.getpid() % 7 == 0:  # cheap pseudo-check
                self._purge_old()


# ── Thread-local context ──────────────────────────────────────

_context = threading.local()


def _get_context() -> dict:
    if not hasattr(_context, "fields"):
        _context.fields = {}
    return _context.fields  # type: ignore[no-any-return]


@contextmanager
def log_context(**fields: Any):
    """
    Context manager that injects fields into every ``log_event`` call inside.

        with log_context(task_id=42, provider="zai"):
            log_event("ingest_task_start")       # auto-gets task_id, provider
            log_event("ingest_task_complete", duration_ms=1234)
    """
    saved = _get_context().copy()
    _get_context().update(fields)
    try:
        yield
    finally:
        _context.fields = saved  # type: ignore[attr-defined]


# ── Initialisation ────────────────────────────────────────────

_ROOT_LOGGER_NAME = "loom"
_initialised = False
_init_lock = threading.Lock()
_level_override: Optional[str] = None  # for self-test


def _init_logging() -> None:
    """Configure the root ``loom`` logger — runs once."""
    global _initialised
    with _init_lock:
        if _initialised:
            return
        _initialised = True

    log_dir = _resolve_log_dir()
    level_str = _resolve_log_level()
    level = getattr(logging, level_str, logging.INFO)

    root = logging.getLogger(_ROOT_LOGGER_NAME)
    root.setLevel(level)
    # Clear any previous handlers (e.g. on re-init in tests)
    root.handlers.clear()

    # JSONL file handler
    log_dir.mkdir(parents=True, exist_ok=True)
    json_formatter = _JsonFormatter()
    file_handler = _JsonlHandler(log_dir, level=level)
    file_handler.setFormatter(json_formatter)
    root.addHandler(file_handler)

    # Console handler (stderr — so stdout stays clean for pipeline output)
    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(level)
    console_handler.setFormatter(_ConsoleFormatter())
    root.addHandler(console_handler)

    # Prevent double-output via root logger
    root.propagate = False


def get_logger(name: str) -> logging.Logger:
    """
    Return a configured logger under the ``loom`` namespace.

    Ensures logging is initialised exactly once.
    """
    if not _initialised:
        _init_logging()
    if not name.startswith(_ROOT_LOGGER_NAME):
        name = f"{_ROOT_LOGGER_NAME}.{name}"
    return logging.getLogger(name)


# ── Public event helper ───────────────────────────────────────

def log_event(event_name: str, *, level: str = "INFO", **fields: Any) -> None:
    """
    Emit a structured log event.

    Parameters
    ----------
    event_name
        Canonical event identifier (e.g. ``"ingest_task_start"``).
    level
        Log level string: DEBUG, INFO, WARNING, ERROR, CRITICAL.
    **fields
        Arbitrary key-value metadata to include in the JSON record.
        Values containing sensitive data (API keys, full content) are
        automatically masked.

    Example
    -------
    >>> log_event("ingest_task_start", level="INFO",
    ...           task_id=42, provider="zai", model="glm-5.2",
    ...           article_size=3072)
    """
    logger = get_logger("pipeline")

    # Merge thread-local context
    ctx = _get_context()
    payload = {**ctx, **fields, "event": event_name}

    # Serialise as JSON so _JsonFormatter can parse and merge
    msg = json.dumps(payload, ensure_ascii=False, default=str)

    level_int = getattr(logging, level.upper(), logging.INFO)
    logger.log(level_int, msg)


# ── Self-test ─────────────────────────────────────────────────

def _run_selftest() -> int:
    """Run a quick self-test: emit 5 events, verify JSONL output."""
    print("Running pipeline_logger self-test…\n")

    # Reset so we can re-init with test settings
    global _initialised, _level_override
    _initialised = False
    _level_override = "DEBUG"  # force DEBUG so all 5 test events emit

    logger = get_logger("selftest")

    log_event("pipeline_start", level="INFO",
              run_id="selftest-001", pid=os.getpid(),
              config_snapshot={"provider": "zai", "model": "glm-5.2",
                               "pending": 42})
    log_event("ingest_task_start", level="DEBUG",
              task_id=1, filepath="/tmp/article.md",
              provider="zai", model="glm-5.2", article_size=3072)
    log_event("rate_limit_hit", level="WARNING",
              provider="zai", retry_attempt=2, backoff_seconds=30,
              http_status=429, error_code="rate_limit_exceeded")
    log_event("ingest_task_failed", level="ERROR",
              task_id=99, error_type="JSONParseError",
              error_message="Expected ',' or '}' at line 42 col 3",
              retry_count=3, duration_ms=12500)
    log_event("pipeline_shutdown", level="CRITICAL",
              reason="complete", stats={"processed": 38, "failed": 1})

    # Verify JSONL file
    log_dir = _resolve_log_dir()
    today = TZ.today().isoformat()
    jsonl_path = log_dir / f"pipeline-{today}.jsonl"

    print(f"\nExpected JSONL: {jsonl_path}")

    if not jsonl_path.exists():
        print("❌ FAIL: JSONL file not created")
        return 1

    # Read and validate — take last 5 lines that have our event names
    test_events = {"pipeline_start", "ingest_task_start", "rate_limit_hit",
                   "ingest_task_failed", "pipeline_shutdown"}
    all_lines = jsonl_path.read_text(encoding="utf-8").strip().split("\n")
    test_lines = [l for l in all_lines
                  if any(f'"{e}"' in l for e in test_events)]
    if len(test_lines) < 5:
        # Fallback: last 5 lines
        test_lines = all_lines[-5:]

    ok = 0
    for line in test_lines[-5:]:
        try:
            obj = json.loads(line)
            level = obj.get("level", "?")
            event = obj.get("event", "?")
            print(f"  ✅ [{level:>8}] {event} — valid JSON ({len(line)} bytes)")
            ok += 1
        except json.JSONDecodeError as e:
            print(f"  ❌ Invalid JSON: {e}")
            print(f"     Line: {line[:120]}")

    # Verify sensitive data masking
    masked_ok = True
    for line in test_lines[-5:]:
        obj = json.loads(line)
        # Check no full API keys leaked
        for key, val in obj.items():
            if isinstance(val, str) and len(val) > 50:
                if "sk-" in val or len(val) > 200:
                    print(f"  ⚠️  Potential unmasked data in '{key}': {val[:60]}…")
                    masked_ok = False

    print(f"\n{'✅' if ok >= 5 and masked_ok else '❌'} Self-test: "
          f"{ok}/5 events valid, masking {'OK' if masked_ok else 'FAILED'}")

    return 0 if ok >= 5 and masked_ok else 1


# ── CLI ───────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Pipeline structured logger — self-test mode")
    parser.add_argument("--selftest", action="store_true",
                        help="Run self-test and exit")
    args = parser.parse_args()

    if args.selftest:
        sys.exit(_run_selftest())
    else:
        parser.print_help()
