#!/usr/bin/env python3
"""
e2e_check.py — semantic check of the day's e2e evidence (smoke-test.sh, Unit 5).

    python3 scripts/e2e_check.py <path-to-e2e-YYYYMMDD.json>

Exit codes (the smoke script maps them to pass / fail / warn):
    0  present and valid: fetch / ingest / digest keys exist and ok is bool
    1  present but INVALID (a real run happened and its evidence is malformed)
    2  file absent — today's run has not happened yet (WARNING, never a failure)

A valid file whose steps report ok=false is still *valid evidence* (rc 0); the
failed steps are named in the detail line so the smoke output shows them. This
check validates the artifact's shape — it does not re-judge the run's outcome,
which the pipeline's own exit code already reports.

Pure file read; no DB, no network.
"""

import json
import sys
from pathlib import Path

REQUIRED_BOOL = ("fetch", "ingest", "digest")


def check(path: Path) -> tuple:
    """(rc, detail) for one e2e file."""
    if not path.exists():
        return 2, "absent"
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        return 1, f"unparseable: {e}"
    if not isinstance(doc, dict):
        return 1, "not a JSON object"
    missing = [k for k in REQUIRED_BOOL if k not in doc]
    if missing:
        return 1, f"missing keys: {','.join(missing)}"
    bad = [k for k in REQUIRED_BOOL if not isinstance(doc[k].get("ok"), bool)]
    if bad:
        return 1, f"ok is not bool for: {','.join(bad)}"
    failed = [k for k in REQUIRED_BOOL if doc[k]["ok"] is False]
    if failed:
        return 0, f"ok (step(s) reported not ok: {','.join(failed)})"
    return 0, "ok"


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print("usage: e2e_check.py <e2e-YYYYMMDD.json>", file=sys.stderr)
        return 3
    rc, detail = check(Path(argv[0]))
    print(f"E2E rc={rc} {detail}", flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
