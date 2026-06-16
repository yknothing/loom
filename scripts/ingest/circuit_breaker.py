#!/usr/bin/env python3
"""
circuit_breaker.py — Provider health monitor for ingest pipeline.

Tracks a sliding window of successes/failures per provider.
Trips the breaker when failure rate exceeds threshold, preventing
cascading failures (e.g., 162 tasks all sent to a broken provider).

State is persisted to data/circuit-breaker.json.

Usage:
    python3 scripts/ingest/circuit_breaker.py mimo record_success
    python3 scripts/ingest/circuit_breaker.py mimo record_failure timeout
    python3 scripts/ingest/circuit_breaker.py mimo status
"""

import argparse
import json
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from ingest.config import data_dir

STATE_FILE = data_dir() / "circuit-breaker.json"

# ── Configuration ──
WINDOW_SIZE = 20          # Sliding window of recent calls
FAILURE_THRESHOLD = 0.5   # Trip when >50% failure rate
COOLDOWN_SECONDS = 600    # 10 minutes before half-open probe
HALF_OPEN_PROBES = 3      # Max probes in half-open state


@dataclass
class ProviderState:
    name: str
    window: deque = field(default_factory=lambda: deque(maxlen=WINDOW_SIZE))
    state: str = "closed"       # closed | open | half_open
    tripped_at: float = 0.0
    half_open_count: int = 0

    def record_success(self):
        self.window.append(("success", time.time()))
        if self.state == "half_open":
            self.half_open_count += 1
            if self.half_open_count >= 2:
                self.state = "closed"
                self.half_open_count = 0

    def record_failure(self):
        self.window.append(("failure", time.time()))
        if self.state == "closed":
            failures = sum(1 for r, _ in self.window if r == "failure")
            total = len(self.window)
            if total >= 5 and failures / total > FAILURE_THRESHOLD:
                self.state = "open"
                self.tripped_at = time.time()

    def failure_rate(self) -> float:
        if not self.window:
            return 0.0
        failures = sum(1 for r, _ in self.window if r == "failure")
        return failures / len(self.window)

    def should_allow(self) -> bool:
        """Should we allow a request through?"""
        if self.state == "closed":
            return True
        if self.state == "open":
            elapsed = time.time() - self.tripped_at
            if elapsed > COOLDOWN_SECONDS:
                self.state = "half_open"
                self.half_open_count = 0
                return True  # Allow one probe
            return False
        if self.state == "half_open":
            return self.half_open_count < HALF_OPEN_PROBES
        return True


def load_state() -> dict[str, ProviderState]:
    """Load circuit breaker state from disk."""
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text())
            states = {}
            for name, sdata in data.items():
                ps = ProviderState(name=name)
                ps.window = deque(
                    [(r["result"], r["ts"]) for r in sdata.get("window", [])],
                    maxlen=WINDOW_SIZE,
                )
                ps.state = sdata.get("state", "closed")
                ps.tripped_at = sdata.get("tripped_at", 0.0)
                ps.half_open_count = sdata.get("half_open_count", 0)
                states[name] = ps
            return states
        except Exception:
            pass
    return {}


def save_state(states: dict[str, ProviderState]):
    """Persist circuit breaker state to disk."""
    data = {}
    for name, ps in states.items():
        data[name] = {
            "window": [{"result": r, "ts": t} for r, t in ps.window],
            "state": ps.state,
            "tripped_at": ps.tripped_at,
            "half_open_count": ps.half_open_count,
        }
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(data, indent=2))


def get_provider_state(name: str) -> ProviderState:
    states = load_state()
    if name not in states:
        states[name] = ProviderState(name=name)
    return states[name]


def record_success(provider: str):
    states = load_state()
    ps = states.get(provider, ProviderState(name=provider))
    ps.record_success()
    states[provider] = ps
    save_state(states)


def record_failure(provider: str):
    states = load_state()
    ps = states.get(provider, ProviderState(name=provider))
    ps.record_failure()
    states[provider] = ps
    save_state(states)


def check(provider: str) -> tuple[bool, str]:
    """Check if provider is healthy. Returns (allowed, reason)."""
    ps = get_provider_state(provider)
    allowed = ps.should_allow()
    reason = (
        f"state={ps.state}, failure_rate={ps.failure_rate():.0%}, "
        f"window={len(ps.window)}"
    )
    return allowed, reason


def status_all() -> dict:
    """Get status of all known providers."""
    states = load_state()
    result = {}
    for name, ps in states.items():
        result[name] = {
            "state": ps.state,
            "failure_rate": round(ps.failure_rate(), 3),
            "window_size": len(ps.window),
            "tripped_at": ps.tripped_at if ps.tripped_at else None,
        }
    return result


def main():
    parser = argparse.ArgumentParser(description="Circuit breaker for ingest providers")
    parser.add_argument("provider", help="Provider name (mimo, kimi, etc.)")
    parser.add_argument("action", choices=["record_success", "record_failure", "status", "reset"],
                        help="Action to perform")
    parser.add_argument("--reason", default="", help="Failure reason (for record_failure)")
    args = parser.parse_args()

    if args.action == "record_success":
        record_success(args.provider)
        allowed, reason = check(args.provider)
        print(f"✅ Recorded success | {reason}")
    elif args.action == "record_failure":
        record_failure(args.provider)
        allowed, reason = check(args.provider)
        if not allowed:
            print(f"🔴 CIRCUIT OPEN | {reason}")
        else:
            print(f"⚠️  Recorded failure | {reason}")
    elif args.action == "status":
        allowed, reason = check(args.provider)
        status_icon = "🟢" if allowed else "🔴"
        print(f"{status_icon} {args.provider}: {reason}")
    elif args.action == "reset":
        states = load_state()
        states[args.provider] = ProviderState(name=args.provider)
        save_state(states)
        print(f"🔄 Reset {args.provider} circuit breaker")


if __name__ == "__main__":
    main()
