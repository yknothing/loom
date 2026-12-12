#!/usr/bin/env python3
"""
probe.py — CLI health probe for LLM providers.

Uses the same provider resolution as the rest of the pipeline
(providers.get_provider / resolve_api_key), so no auth logic is duplicated,
and reaches the network through scripts/netproxy.py (the configured proxy).

Usage:
    python3 scripts/ingest/probe.py              # Probe providers.default
    python3 scripts/ingest/probe.py kimi         # Probe a named provider
    python3 scripts/ingest/probe.py --all        # Probe all configured providers
    python3 scripts/ingest/probe.py --key        # Only check the default provider's API key

Until 2026-12-12 the default target was a hardcoded provider although the
pipeline runs on providers.default: callers must not pass a provider name for
"the provider we run on" -- this script resolves it (R1: one source of truth).

Exit codes: 0 = OK, 1 = FAIL
Output: "OK <provider> <status> <latency_ms>ms" or "FAIL <provider> <reason>"
"""

import argparse
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import netproxy
from ingest.providers import default_provider, get_provider, provider_names, resolve_api_key

# Endpoints of the three original providers, exactly as probed before this table
# became legacy. Every other provider answers on its own base_url + /models.
PROBE_URLS = {
    "mimo": "https://token-plan-sgp.xiaomimimo.com/v1/models",
    "kimi": "https://api.kimi.com/coding/v1/models",
    "deepseek": "https://api.deepseek.com/v1/models",
}


def _reason(exc: BaseException) -> str:
    text = exc.args[0] if exc.args else ""
    return str(text) if text else type(exc).__name__


def target(explicit=None) -> tuple:
    """(provider, "") to work on, or ("", reason) when no provider can be named.

    An explicit argument wins; otherwise providers.default -- never a built-in
    name, and never a guess when the config has none.
    """
    if explicit:
        return explicit, ""
    try:
        name = str(default_provider() or "").strip()
    except Exception as e:
        return "", f"no default provider configured (providers.default: {_reason(e)})"
    if not name:
        return "", "no default provider configured (set providers.default in config/loom.yml)"
    return name, ""


def _provider(name: str) -> tuple:
    """The provider's merged config, or ({}, reason) when the name is unknown."""
    try:
        return dict(get_provider(name)), ""
    except Exception as e:
        return {}, f"unknown provider ({_reason(e)})"


def probe(provider_name: str, timeout: int = 15) -> tuple:
    """Probe a provider. Returns (ok, message); the message carries no provider name."""
    prov, problem = _provider(provider_name)
    if problem:
        return False, f"FAIL {problem}"
    base_url = str(prov.get("base_url") or "").rstrip("/")
    url = PROBE_URLS.get(provider_name, f"{base_url}/models")
    if provider_name not in PROBE_URLS and not base_url:
        return False, "FAIL no base_url configured"

    profile = prov.get("key_profile", provider_name)
    try:
        api_key = resolve_api_key(profile)
    except Exception as e:
        return False, f"FAIL no API key for profile {profile} ({_reason(e)})"

    req = urllib.request.Request(url)
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {api_key}")

    t0 = time.time()
    try:
        resp = netproxy.open_url(req, timeout=timeout)
        elapsed = (time.time() - t0) * 1000
        return True, f"OK {resp.status} {elapsed:.0f}ms"
    except urllib.error.HTTPError as e:
        elapsed = (time.time() - t0) * 1000
        if e.code in (403, 429):
            return True, f"OK {e.code} {elapsed:.0f}ms (rate-limited = server reachable)"
        elif e.code == 401:
            return False, "FAIL HTTP 401 (invalid API key)"
        else:
            return False, f"FAIL HTTP {e.code}"
    except netproxy.ProxyConfigError as e:
        # The proxy config names its key and never its value (it may hold credentials).
        return False, f"FAIL {e}"
    except Exception as e:
        return False, f"FAIL {type(e).__name__}: {str(e)[:80]}"


def key_check(explicit=None) -> tuple:
    """Does the target provider's API key resolve? Config only: no network."""
    name, reason = target(explicit)
    if reason:
        return False, f"FAIL {reason}"
    prov, problem = _provider(name)
    if problem:
        return False, f"FAIL {name}: {problem}"
    profile = prov.get("key_profile", name)
    try:
        resolve_api_key(profile)
    except Exception as e:
        return False, f"FAIL {name}: no API key for profile {profile} ({_reason(e)})"
    return True, f"OK {name}:{profile}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="LLM provider health probe")
    parser.add_argument("provider", nargs="?", default=None,
                        help="Provider name (default: providers.default from config)")
    parser.add_argument("--all", action="store_true",
                        help="Probe all configured providers")
    parser.add_argument("--key", action="store_true",
                        help="Only check that the target provider's API key resolves (no network)")
    parser.add_argument("--timeout", type=int, default=15,
                        help="Timeout in seconds")
    args = parser.parse_args(argv)

    if args.all:
        all_ok = True
        for name in provider_names():
            ok, msg = probe(name, args.timeout)
            print(f"  {name}: {msg}")
            if not ok:
                all_ok = False
        return 0 if all_ok else 1

    if args.key:
        ok, msg = key_check(args.provider)
    else:
        name, reason = target(args.provider)
        if reason:
            ok, msg = False, f"FAIL {reason}"
        else:
            ok, msg = probe(name, args.timeout)
            verdict, _, rest = msg.partition(" ")
            msg = f"{verdict} {name} {rest}"
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
