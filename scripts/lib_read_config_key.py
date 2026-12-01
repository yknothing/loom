#!/usr/bin/env python3
"""
lib_read_config_key.py — read one dotted key from config/loom.yml for shell scripts.

Usage: python3 lib_read_config_key.py CONFIG_YML KEY [DEFAULT]

Kept dependency-light (yaml only) so it runs on the bootstrap interpreter.
Part of the R1 single-source-of-truth contract with scripts/lib_config.sh.
"""

import sys

import yaml


def read_key(cfg_path: str, key: str, default: str = "") -> str:
    with open(cfg_path, encoding="utf-8") as f:
        d = yaml.safe_load(f) or {}
    for part in key.split("."):
        d = d.get(part) if isinstance(d, dict) else None
    if d is None or d == "":
        return default
    return str(d)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("usage: lib_read_config_key.py CONFIG_YML KEY [DEFAULT]", file=sys.stderr)
        sys.exit(2)
    print(read_key(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else ""))
