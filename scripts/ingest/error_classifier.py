#!/usr/bin/env python3
"""
error_classifier.py — Error classification for ingest pipeline.

Maps raw error messages to typed categories for intelligent retry decisions.

Categories:
  TRANSIENT   — Retry immediately with backoff (429, 5xx, network glitch)
  RECOVERABLE — Retry later with different provider (timeout, connection reset)
  PERMANENT   — Never retry (400, 401, JSON parse, validation)
"""

from enum import Enum
from typing import Optional


class ErrorType(Enum):
    TRANSIENT = "transient"       # Will succeed with retry + backoff
    RECOVERABLE = "recoverable"   # Needs different provider or longer timeout
    PERMANENT = "permanent"       # Will never succeed — report as risk


# Keywords → ErrorType mapping (ordered by specificity)
CLASSIFICATION_RULES = [
    # ── Content filter → RECOVERABLE (provider-specific, retry with different provider) ──
    # Must come BEFORE the generic HTTP 400 PERMANENT rule.
    ("contentfilter", ErrorType.RECOVERABLE),
    ("content_filter", ErrorType.RECOVERABLE),
    ('"code":"1301"', ErrorType.RECOVERABLE),
    ("code 1301", ErrorType.RECOVERABLE),
    ("sensitivecontentdetected", ErrorType.RECOVERABLE),

    # ── PERMANENT ──
    ("HTTP 400", ErrorType.PERMANENT),
    ("HTTP 401", ErrorType.PERMANENT),
    ("HTTP 402", ErrorType.PERMANENT),
    ("HTTP 403", ErrorType.PERMANENT),
    ("HTTP 404", ErrorType.PERMANENT),
    ("json_parse", ErrorType.PERMANENT),
    ("JSONDecodeError", ErrorType.PERMANENT),
    ("validation:", ErrorType.PERMANENT),
    ("read error:", ErrorType.PERMANENT),
    ("FileNotFoundError", ErrorType.PERMANENT),
    ("certificate", ErrorType.PERMANENT),
    ("name resolution", ErrorType.PERMANENT),
    ("getaddrinfo", ErrorType.PERMANENT),
    ("usage limit", ErrorType.PERMANENT),
    ("billing", ErrorType.PERMANENT),
    ("invalid API key", ErrorType.PERMANENT),
    ("Invalid API Key", ErrorType.PERMANENT),
    ("permission_error", ErrorType.PERMANENT),

    # ── TRANSIENT ──
    ("HTTP 429", ErrorType.TRANSIENT),
    ("rate_limit", ErrorType.TRANSIENT),
    ("Too Many Requests", ErrorType.TRANSIENT),
    ("HTTP 500", ErrorType.TRANSIENT),
    ("HTTP 502", ErrorType.TRANSIENT),
    ("HTTP 503", ErrorType.TRANSIENT),
    ("HTTP 504", ErrorType.TRANSIENT),
    ("Server Error", ErrorType.TRANSIENT),

    # ── RECOVERABLE ──
    ("timeout", ErrorType.RECOVERABLE),
    ("Timeout", ErrorType.RECOVERABLE),
    ("timed out", ErrorType.RECOVERABLE),
    ("Connection reset", ErrorType.RECOVERABLE),
    ("Connection refused", ErrorType.RECOVERABLE),
    ("Connection aborted", ErrorType.RECOVERABLE),
    ("EOF", ErrorType.RECOVERABLE),
    ("SSL: WRONG_VERSION", ErrorType.RECOVERABLE),
    ("SSL", ErrorType.RECOVERABLE),
    ("URLError", ErrorType.RECOVERABLE),
    ("retries_exhausted", ErrorType.RECOVERABLE),
    ("unreachable", ErrorType.RECOVERABLE),
    ("no route", ErrorType.RECOVERABLE),
    ("Broken pipe", ErrorType.RECOVERABLE),
    ("RemoteDisconnected", ErrorType.RECOVERABLE),
    ("ProtocolError", ErrorType.RECOVERABLE),
    ("IncompleteRead", ErrorType.RECOVERABLE),
]


def classify(error_msg: Optional[str]) -> ErrorType:
    """Classify an error message into TRANSIENT, RECOVERABLE, or PERMANENT."""
    if not error_msg:
        return ErrorType.RECOVERABLE  # Unknown → assume recoverable

    msg = str(error_msg)
    for keyword, etype in CLASSIFICATION_RULES:
        if keyword.lower() in msg.lower():
            return etype

    return ErrorType.RECOVERABLE  # Default: assume recoverable


# Keywords → fine-grained error kind, used for counting failures by cause.
# `classify()` answers "retry or not"; `error_kind()` answers "what went wrong", so
# a content-policy rejection is not folded into the same number as a malformed
# reply (2026-12-05: 35 contentFilter failures were reported only as a blended
# "failure rate 0.55").
_ERROR_KIND_RULES = [
    ("contentfilter", "content_filter"),
    ("content_filter", "content_filter"),
    ('"code":"1301"', "content_filter"),
    ("code 1301", "content_filter"),
    ("sensitivecontentdetected", "content_filter"),
    ("json_parse", "json_parse"),
    ("jsondecodeerror", "json_parse"),
    ("validation:", "validation"),
    ("http 400", "http_4xx"),
    ("http 401", "http_4xx"),
    ("http 402", "http_4xx"),
    ("http 403", "http_4xx"),
    ("http 404", "http_4xx"),
    ("http 429", "rate_limit"),
    ("http 500", "http_5xx"),
    ("http 502", "http_5xx"),
    ("http 503", "http_5xx"),
    ("http 504", "http_5xx"),
    ("timeout", "timeout"),
    ("timed out", "timeout"),
    ("connection reset", "network"),
    ("connection refused", "network"),
    ("urLError", "network"),
    ("ssl", "network"),
]


def error_kind(error_msg: Optional[str]) -> str:
    """Fine-grained cause of a failure: content_filter | json_parse | ...

    Distinct from :func:`classify`, which only decides the retry policy.
    `content_filter` is reported on its own so it is never blended into the
    json_parse count.
    """
    msg = (str(error_msg) if error_msg else "").lower()
    for keyword, kind in _ERROR_KIND_RULES:
        if keyword in msg:
            return kind
    return "unclassified"


def is_content_filter(error_msg: Optional[str]) -> bool:
    """True when the provider rejected the request under its content policy."""
    return error_kind(error_msg) == "content_filter"


def should_retry_immediately(error_msg: Optional[str]) -> bool:
    """Should this error be retried right now (with backoff)?"""
    return classify(error_msg) == ErrorType.TRANSIENT


def should_retry_later(error_msg: Optional[str]) -> bool:
    """Should this error be retried later (different provider/timeout)?"""
    return classify(error_msg) == ErrorType.RECOVERABLE


def is_permanent(error_msg: Optional[str]) -> bool:
    """Is this error permanent (never retry)?"""
    return classify(error_msg) == ErrorType.PERMANENT


def retry_strategy(error_msg: Optional[str]) -> dict:
    """Return recommended retry strategy for an error."""
    etype = classify(error_msg)
    if etype == ErrorType.TRANSIENT:
        return {
            "action": "retry_immediately",
            "max_retries": 3,
            "backoff_base_s": 10,
            "switch_provider": False,
            "reason": "Transient error — will likely succeed with backoff",
        }
    elif etype == ErrorType.RECOVERABLE:
        return {
            "action": "retry_later",
            "max_retries": 2,
            "backoff_base_s": 3600,  # 1 hour
            "switch_provider": True,
            "double_timeout": True,
            "reason": "Recoverable error — needs different provider or longer timeout",
        }
    else:
        return {
            "action": "dead_letter",
            "max_retries": 0,
            "reason": "Permanent error — will never succeed, report as risk",
        }


# ── CLI for ad-hoc classification ──
if __name__ == "__main__":
    import sys
    msg = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else ""
    if not msg:
        print("Usage: python error_classifier.py <error message>")
        sys.exit(1)

    etype = classify(msg)
    strategy = retry_strategy(msg)
    print(f"Error: {msg[:120]}")
    print(f"Type: {etype.value}")
    print(f"Strategy: {strategy['action']}")
    print(f"Reason: {strategy['reason']}")
