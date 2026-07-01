#!/usr/bin/env python3
"""
TimeZone — global singleton for timezone management.

One instance, one source of truth. All timezone operations flow through here.

Design:
  - Internal storage (DB, state files): always UTC
  - Display (logs, reports, digests): configured timezone (Asia/Singapore)
  - Configured via config/loom.yml → pipeline.timezone

Usage (the ONLY correct way):
    from timezone import TZ

    TZ.now_utc()        # datetime in UTC — for DB writes
    TZ.now_display()    # datetime in Singapore — for reports
    TZ.fmt_utc()        # "2026-07-01 16:00:00" (UTC string)
    TZ.fmt_display()    # "2026-07-02 00:00:00" (SGT string)
    TZ.today()          # date object in SGT
    TZ.name             # "Asia/Singapore"
    TZ.offset_hours     # 8
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
from typing import Optional

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]


class _TimeZone:
    """
    Singleton timezone manager.

    Do not instantiate directly — use the module-level `TZ` instance.
    """

    _instance: Optional["_TimeZone"] = None
    _lock = threading.Lock()

    def __new__(cls) -> "_TimeZone":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._bootstrap()
        return cls._instance

    # ── Bootstrap (runs once) ──────────────────────────────

    def _bootstrap(self) -> None:
        """Load timezone config from loom.yml — exactly once."""
        self._utc = timezone.utc
        self._tz_name = self._read_config()
        self._tz = self._resolve_tz(self._tz_name)

    def _read_config(self) -> str:
        """Read timezone name from config/loom.yml."""
        if yaml is None:
            return "Asia/Singapore"

        config_path = Path(__file__).resolve().parent.parent / "config" / "loom.yml"
        if not config_path.exists():
            return "Asia/Singapore"

        try:
            config = yaml.safe_load(config_path.read_text())
            return str(config.get("pipeline", {}).get("timezone", "Asia/Singapore"))
        except Exception:
            return "Asia/Singapore"

    @staticmethod
    def _resolve_tz(name: str) -> timezone:
        """Map IANA name to fixed-offset timezone (no external deps)."""
        _KNOWN = {
            "Asia/Singapore": timezone(timedelta(hours=8)),
            "Asia/Shanghai": timezone(timedelta(hours=8)),
            "Asia/Hong_Kong": timezone(timedelta(hours=8)),
            "Asia/Tokyo": timezone(timedelta(hours=9)),
            "America/Los_Angeles": timezone(timedelta(hours=-7)),
            "America/New_York": timezone(timedelta(hours=-5)),
            "UTC": timezone.utc,
        }
        return _KNOWN.get(name, timezone.utc)

    # ── Public API ─────────────────────────────────────────

    @property
    def name(self) -> str:
        """Configured timezone name, e.g. 'Asia/Singapore'."""
        return self._tz_name

    @property
    def offset_hours(self) -> int:
        """UTC offset in hours, e.g. 8 for SGT."""
        return int(self._tz.utcoffset(None).total_seconds() / 3600)  # type: ignore[union-attr]

    def now_utc(self) -> datetime:
        """Current UTC time — for DB writes and state files."""
        return datetime.now(self._utc)

    def now_display(self) -> datetime:
        """Current display-TZ time — for logs, reports, digests."""
        return datetime.now(self._tz)

    def today(self) -> date:
        """Today in display TZ — for date-based logic."""
        return datetime.now(self._tz).date()

    def fmt_utc(self, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
        """UTC timestamp string — for state files."""
        return self.now_utc().strftime(fmt)

    def fmt_display(self, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
        """Display-TZ timestamp string — for reports."""
        return self.now_display().strftime(fmt)


# ── The single global instance ───────────────────────────
TZ = _TimeZone()
