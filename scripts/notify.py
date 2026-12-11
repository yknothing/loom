#!/usr/bin/env python3
"""
notify.py — Telegram alert / push sender (Unit 3). The one network boundary
between the flywheel and Telegram.

Pre-conditions are explicit (R7): reads the `alerts:` block of config/loom.yml.
Nothing here is ever sent silently-fallback: every outcome prints one explicit
line and has its own exit code so callers can branch on what actually happened.

    EXIT_OK        0   sent, or --check reports ready
    EXIT_DISABLED  3   alerts.enabled=false → skipped (a deliberate choice, not a failure)
    EXIT_DEGRADED  4   enabled but token / chat_id blank → ⚠️ banner, nothing sent
    EXIT_MISSING   5   --check: nothing configured at all
    EXIT_ERROR     1   Telegram / network failure on a real send attempt

CLI
    python3 scripts/notify.py --check
        prints "ALERTS <missing|degraded|ready> ..." ; never echoes the full token
    python3 scripts/notify.py --message '...'
        sends the text to alerts.chat_id via the Bot API sendMessage

Library
    load_alerts_config() -> dict   the raw alerts block (empty dict when absent)
    resolve_status(cfg)   -> (status, reason)   status in MISSING|DEGRADED|READY
    send_message(text)    -> NotifyResult        the one function that opens a socket
    notify(text)          -> NotifyResult        the entry point pipeline_runner uses

Tests stub urlopen; this module never sends for real outside a ready config.
"""

import json
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

try:
    from scripts.ingest import config as _config
except ImportError:  # run as a script: scripts/ is on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from ingest import config as _config

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DISABLED = 3
EXIT_DEGRADED = 4
EXIT_MISSING = 5

# Statuses of the alerts channel, ordered from "nothing there" to "usable".
MISSING = "missing"
DEGRADED = "degraded"
READY = "ready"
DISABLED = "disabled"

DEFAULT_TIMEOUT_SECONDS = 10
TELEGRAM_API = "https://api.telegram.org"  # overridden by alerts.api_base in config


@dataclass
class NotifyResult:
    """What happened on one notify attempt. `status` is the contract callers branch on."""
    status: str          # sent | disabled | degraded | error
    message_id: int = None
    error: str = ""


def load_alerts_config() -> dict:
    """The alerts block of config/loom.yml. Empty block when the key is absent."""
    cfg = _config.get("alerts", None)
    return dict(cfg) if isinstance(cfg, dict) else {}


def api_base() -> str:
    base = str(load_alerts_config().get("api_base") or TELEGRAM_API).rstrip("/")
    return base


def _as_str(v) -> str:
    return "" if v is None else str(v).strip()


def resolve_status(cfg: dict):
    """(status, reason) for an alerts block. Pure: no I/O."""
    token = _as_str(cfg.get("telegram_bot_token"))
    chat = _as_str(cfg.get("chat_id"))
    if not token and not chat:
        return MISSING, "alerts.telegram_bot_token and alerts.chat_id are both empty"
    if not token:
        return DEGRADED, "alerts.telegram_bot_token is empty"
    if not chat:
        return DEGRADED, "alerts.chat_id is empty"
    return READY, ""


def _timeout(cfg: dict) -> float:
    try:
        return float(cfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        return float(DEFAULT_TIMEOUT_SECONDS)


def _mask(token: str) -> str:
    """First 4 chars only — enough to tell tokens apart, not enough to use."""
    return (token[:4] + "…" + "*" * 8) if token else "(empty)"


def _opener(cfg: dict):
    """Opener for the Telegram API call, or None for urllib default behavior.

    `proxy_url` is config-driven (R1) because the cron environment has no shell
    proxy variables: a direct connection to api.telegram.org gets reset by the
    network, which is exactly the `connection reset` the pipeline push reported.
    When unset, fall back to urllib's own env-proxy handling so interactive
    sessions with HTTPS_PROXY keep working.
    """
    proxy = (cfg.get("proxy_url") or "").strip()
    if not proxy:
        return None
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    return urllib.request.build_opener(handler)


def send_message(text: str) -> NotifyResult:
    """The only function that opens a socket. Checks config first; never raises."""
    cfg = load_alerts_config()
    status, reason = resolve_status(cfg)
    if status != READY:
        return NotifyResult(status="degraded", error=reason)

    token = _as_str(cfg.get("telegram_bot_token"))
    payload = json.dumps({"chat_id": _as_str(cfg.get("chat_id")),
                          "text": text,
                          "disable_web_page_preview": True}).encode("utf-8")
    url = f"{api_base()}/bot{token}/sendMessage"
    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"})
    opener = _opener(cfg)
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    try:
        with open_fn(req, timeout=_timeout(cfg)) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        return NotifyResult("error", error=f"telegram http {e.code}")
    except urllib.error.URLError as e:
        return NotifyResult("error", error=f"telegram network error: {e.reason}")
    except (TimeoutError, OSError, ValueError) as e:
        return (NotifyResult("error", error=f"telegram error: {e}"))
    if not body.get("ok"):
        return NotifyResult("error", error=f"telegram rejected: {body.get('description', 'unknown')}")
    return NotifyResult("sent", message_id=int(body.get("result", {}).get("message_id") or 0))


def notify(text: str) -> NotifyResult:
    """Entry point for pipeline_runner. Applies the on/off switch, then sends."""
    cfg = load_alerts_config()
    if cfg.get("enabled") is not True:
        return NotifyResult("disabled")
    return send_message(text)


def _print_status_line(prefix: str, status: str, reason: str = "") -> None:
    line = f"{prefix} status={status}"
    if reason:
        line += f" reason={reason}"
    print(line, flush=True)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--check" in argv:
        cfg = load_alerts_config()
        status, reason = resolve_status(cfg)
        prefix = "ALERTS"
        if cfg.get("enabled") is not True:
            status, reason = DISABLED, "alerts.enabled=false"
        elif status == READY:
            prefix = "ALERTS"
        print(f"{prefix} status={status} reason={reason or '-'} "
              f"token={_mask(_as_str(cfg.get('telegram_bot_token')))} "
              f"chat_id={_as_str(cfg.get('chat_id')) or '-'}", flush=True)
        return {MISSING: EXIT_MISSING, DEGRADED: EXIT_DEGRADED,
                READY: EXIT_OK, DISABLED: EXIT_DISABLED}[status]

    if "--message" in argv:
        idx = argv.index("--message")
        if idx + 1 >= len(argv):
            print("NOTIFY status=error reason=--message requires a value", flush=True)
            return EXIT_ERROR
        text = argv[idx + 1]
        res = notify(text)
        if res.status == "disabled":
            print("NOTIFY status=disabled reason=alerts.enabled=false (skipped)", flush=True)
            return EXIT_DISABLED
        if res.status == "degraded":
            print(f"⚠️  NOTIFY status=degraded reason={res.error} — message NOT sent "
                  f"(set alerts.telegram_bot_token + alerts.chat_id in config/loom.yml)",
                  flush=True)
            return EXIT_DEGRADED
        if res.status == "error":
            print(f"NOTIFY status=error reason={res.error}", flush=True)
            return EXIT_ERROR
        print(f"NOTIFY status=sent message_id={res.message_id}", flush=True)
        return EXIT_OK

    print("usage: notify.py --check | --message TEXT", file=sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
