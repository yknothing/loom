#!/usr/bin/env python3
"""
probe.py — CLI health probe for LLM providers.

Uses the same provider resolution as the rest of the pipeline
(providers.resolve_api_key), ensuring no duplicated auth logic.

Usage:
    python3 scripts/ingest/probe.py mimo     # Check Mimo connectivity
    python3 scripts/ingest/probe.py kimi      # Check Kimi connectivity
    python3 scripts/ingest/probe.py --all     # Check all configured providers

Exit codes: 0 = OK, 1 = FAIL
Output: "OK <status> <latency_ms>ms" or "FAIL <reason>"
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from ingest.providers import get_provider, resolve_api_key, provider_names

PROBE_URLS = {
    "mimo": "https://token-plan-sgp.xiaomimimo.com/v1/models",
    "kimi": "https://api.kimi.com/coding/v1/models",
    "deepseek": "https://api.deepseek.com/v1/models",
}


def probe(provider_name: str, timeout: int = 15) -> tuple[bool, str]:
    """Probe a provider. Returns (ok, message)."""
    prov = get_provider(provider_name)
    base_url = prov.get("base_url", "")
    url = PROBE_URLS.get(provider_name, f"{base_url}/models")

    try:
        api_key = resolve_api_key(prov.get("key_profile", provider_name))
    except KeyError:
        return False, f"FAIL no API key for {provider_name}"

    req = urllib.request.Request(url)
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {api_key}")

    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        elapsed = (time.time() - t0) * 1000
        return True, f"OK {resp.status} {elapsed:.0f}ms"
    except urllib.error.HTTPError as e:
        elapsed = (time.time() - t0) * 1000
        if e.code in (403, 429):
            return True, f"OK {e.code} {elapsed:.0f}ms (rate-limited = server reachable)"
        elif e.code == 401:
            return False, f"FAIL HTTP 401 (invalid API key)"
        else:
            return False, f"FAIL HTTP {e.code}"
    except Exception as e:
        return False, f"FAIL {type(e).__name__}: {str(e)[:80]}"


def main():
    parser = argparse.ArgumentParser(description="LLM provider health probe")
    parser.add_argument("provider", nargs="?", default="mimo",
                        help="Provider name (mimo, kimi, deepseek)")
    parser.add_argument("--all", action="store_true",
                        help="Probe all configured providers")
    parser.add_argument("--timeout", type=int, default=15,
                        help="Timeout in seconds")
    args = parser.parse_args()

    if args.all:
        all_ok = True
        for name in provider_names():
            ok, msg = probe(name, args.timeout)
            print(f"  {name}: {msg}")
            if not ok:
                all_ok = False
        sys.exit(0 if all_ok else 1)
    else:
        ok, msg = probe(args.provider, args.timeout)
        print(msg)
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
