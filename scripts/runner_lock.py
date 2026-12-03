#!/usr/bin/env python3
"""
runner_lock.py - the authoritative single-instance lock (Unit 4).

One lock file decides whether a pipeline / Smart Runner may start:

    /tmp/loom-smart-runner.lock   (path: config key pipeline.lock_file, R1)
        line 1: PID of the owner
        line 2: start time (epoch seconds); absent in legacy bare-PID locks

Stale-lock policy: a lock whose PID is dead AND whose recorded start is older
than ``pipeline.watchdog_minutes`` is cleared automatically and reported as a
structured WARNING event ``runner_lock_stale_cleared`` (R10). A lock with a
live PID is never touched. A dead PID younger than the watchdog budget is
kept (``HELD_RECENT``): its owner may be mid-crash and the caller decides.

Relationship to the other PID files (explicit, not parallel):
    PID_FILE / DAEMON_PID_FILE / log_dir/ingest.pid are *monitoring* files.
    They are written only AFTER this lock is acquired, carry no gating power
    and are removed by the lock owner. The lock is the single gate.

CLI (used by shell):
    python3 runner_lock.py check   -> exit 0 free/stale (cleared), 1 held, 2 recent-dead
    python3 runner_lock.py acquire [PID] -> same codes; writes PID + start time on 0
    python3 runner_lock.py release [PID]
    python3 runner_lock.py status  -> one-line JSON

PID defaults to this process. The shell wrappers pass ``$$`` because the CLI is a
short-lived helper: the lock owner is the *shell that called it*, so a later
``release`` from a different helper process is recognised as the same owner.
"""

import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    from scripts.ingest.config import get as _cfg_get
except ImportError:  # run as a script: scripts/ is on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from ingest.config import get as _cfg_get

# Test/smoke override of the lock location. Production ignores it (R1: the
# production path comes from config).
DEFAULT_LOCK = "/tmp/loom-smart-runner.lock"
ENV_OVERRIDE = "LOOM_RUNNER_LOCK"

FREE = "free"
ALIVE = "alive"
STALE = "stale"
HELD_RECENT = "held_recent"


@dataclass
class LockInfo:
    pid: Optional[int]
    started_at: Optional[float]
    raw: str = ""


def lock_path() -> Path:
    """Authoritative lock path: env override (tests) > config > default."""
    env = os.environ.get(ENV_OVERRIDE)
    if env:
        return Path(env)
    return Path(str(_cfg_get("pipeline.lock_file", DEFAULT_LOCK)))


def stale_after_seconds() -> float:
    """Age threshold from config (pipeline.watchdog_minutes)."""
    minutes = _cfg_get("pipeline.watchdog_minutes", 150)
    try:
        return float(minutes) * 60.0
    except (TypeError, ValueError):
        return 150 * 60.0


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _emit(name: str, **fields) -> None:
    """Structured event; never lets logging break the gate."""
    try:
        from ingest.pipeline_logger import log_event
        log_event(name, **fields)
    except Exception:
        pass


def _now() -> float:
    return time.time()


def read_lock(path: Path) -> Optional[LockInfo]:
    """Parse the lock. None when absent; pid=None when the content is garbage."""
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return None
    except OSError:
        return LockInfo(None, None, "")
    lines = raw.splitlines()
    pid = None
    if lines:
        try:
            pid = int(lines[0].strip())
        except ValueError:
            pid = None
    started = None
    if len(lines) > 1:
        try:
            started = float(lines[1].strip())
        except ValueError:
            started = None
    return LockInfo(pid, started, raw)


def classify(path: Path, now: Optional[float] = None) -> str:
    """FREE | ALIVE | STALE | HELD_RECENT (see module docstring)."""
    info = read_lock(path)
    if info is None:
        return FREE
    if info.pid is not None and pid_alive(info.pid):
        return ALIVE
    if info.started_at is None or info.pid is None:
        return STALE
    if now is None:
        now = _now()
    age = now - info.started_at
    if age >= stale_after_seconds():
        return STALE
    return HELD_RECENT


def status(path: Optional[Path] = None) -> dict:
    """View of the lock for --status."""
    path = path or lock_path()
    state = classify(path)
    if state == FREE:
        return {"alive": False, "state": FREE}
    info = read_lock(path)
    now = _now()
    if state == ALIVE:
        started = info.started_at or now
        return {"alive": True, "state": ALIVE, "pid": info.pid,
                "started_at": started, "age_seconds": int(now - started),
                "lock": str(path)}
    return {"alive": False, "state": state, "pid": info.pid, "lock": str(path)}


def _write(path: Path, pid: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-%d" % pid)
    tmp.write_text("%d\n%d\n" % (pid, int(_now())))
    os.replace(tmp, path)


def acquire(path: Optional[Path] = None, owner: Optional[int] = None) -> bool:
    """Take the lock. False when a live owner holds it (or a dead one too
    recently to be stale); True when free or after clearing a stale lock."""
    path = path or lock_path()
    owner = os.getpid() if owner is None else owner
    state = classify(path)
    if state == ALIVE:
        return False
    if state == HELD_RECENT:
        _emit("runner_lock_held_recent", level="WARNING", lock=str(path),
              pid=read_lock(path).pid)
        return False
    if state == STALE:
        info = read_lock(path)
        _emit("runner_lock_stale_cleared", level="WARNING", lock=str(path),
              pid=info.pid, started_at=info.started_at,
              age_minutes=(int((_now() - info.started_at) / 60) if info.started_at else None))
    _write(path, owner)
    return True


def release(path: Optional[Path] = None, owner: Optional[int] = None) -> bool:
    """Remove the lock if this process (or the given owner) owns it.

    Returns True when the file was removed. A lock owned by somebody else is
    left alone (False): the owner's EXIT trap / finally block owns cleanup.
    """
    path = path or lock_path()
    owner = os.getpid() if owner is None else owner
    info = read_lock(path)
    if info is None:
        return True
    if info.pid is not None and info.pid != owner:
        return False
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def main(argv=None) -> int:
    rc = 0
    args = argv if argv is not None else sys.argv[1:]
    cmd = (args or ["status"])[0]
    owner = None
    if len(args) > 1:
        try:
            owner = int(args[1])
        except ValueError:
            print("runner_lock: owner PID must be an integer, got %r" % args[1],
                  file=sys.stderr)
            return 3
    if cmd == "check":
        state = classify(lock_path())
        rc = {FREE: 0, STALE: 0, ALIVE: 1, HELD_RECENT: 2}[state]
    if cmd == "acquire":
        rc = 0 if acquire(owner=owner) else 1
    if cmd == "release":
        release(owner=owner)
    if cmd == "status":
        print(json.dumps(status()))
    return rc


if __name__ == "__main__":
    sys.exit(main())
