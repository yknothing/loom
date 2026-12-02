#!/usr/bin/env python3
"""
validator.py — Quality validation for LLM ingest results
"""

import json
import logging
from typing import Tuple

logger = logging.getLogger(__name__)

# Soft presentation limits. Exceeding them is an over-emission by the model,
# not a content failure: trimming the surplus keeps the article intact, so we
# normalize instead of dead-lettering a finished article (2026-12-02 incident).
MAX_TAGS = 20
MIN_TAGS = 2
MAX_KEY_INSIGHTS = 10


VALID_CATEGORIES = {"ai", "engineering", "business", "science", "culture",
                    "opinion", "security", "hardware", "tech", "other"}
VALID_SENTIMENTS = {"positive", "neutral", "negative", "critical"}


def normalize_result(result: dict) -> list:
    """Trim soft-limit over-emissions in place; return a list of human notes.

    Only soft list-length caps are trimmed, and only downward from the cap:
    under-emission (too few tags) stays a hard error because it signals a
    broken prompt or model, not a cosmetic surplus.
    """
    notes = []
    tags = result.get("tags")
    if isinstance(tags, list) and len(tags) > MAX_TAGS:
        notes.append(f"tags {len(tags)}->{MAX_TAGS}")
        result["tags"] = tags[:MAX_TAGS]

    insights = result.get("key_insights")
    if isinstance(insights, list) and len(insights) > MAX_KEY_INSIGHTS:
        notes.append(f"key_insights {len(insights)}->{MAX_KEY_INSIGHTS}")
        result["key_insights"] = insights[:MAX_KEY_INSIGHTS]

    if notes:
        logger.warning(
            "validation_normalized: %s (title=%r)",
            "; ".join(notes), (result.get("title_zh") or result.get("title_en") or "")[:60],
        )
    return notes


def validate_result(result: dict) -> Tuple[bool, str]:
    """
    Validate an LLM result. Returns (is_valid, error_message).

    Soft-limit surpluses are normalized first (see normalize_result); every
    other defect is still a hard failure.
    """
    errors = []
    normalize_result(result)

    # Required fields
    required = {
        "title_zh": str,
        "summary_zh": str,
        "category": str,
        "tags": list,
        "key_insights": list,
        "sentiment": str,
        "quality_score": (int, float),
    }

    for field, expected_type in required.items():
        val = result.get(field)
        if val is None:
            errors.append(f"missing required field: {field}")
        elif not isinstance(val, expected_type):
            errors.append(f"field '{field}' has wrong type: {type(val).__name__}, expected {expected_type}")

    # Summary quality
    summary = result.get("summary_zh", "")
    if isinstance(summary, str) and len(summary) < 40:
        errors.append(f"summary_zh too short ({len(summary)} chars, min 40)")

    # Category valid
    cat = result.get("category", "")
    if cat and cat not in VALID_CATEGORIES:
        errors.append(f"invalid category: {cat}")

    # Sentiment valid
    sent = result.get("sentiment", "")
    if sent and sent not in VALID_SENTIMENTS:
        errors.append(f"invalid sentiment: {sent}")

    # Tags count
    tags = result.get("tags", [])
    if isinstance(tags, list):
        if len(tags) < MIN_TAGS:
            errors.append(f"too few tags: {len(tags)} (min {MIN_TAGS})")
        elif len(tags) > MAX_TAGS:
            errors.append(f"too many tags: {len(tags)} (max {MAX_TAGS})")

    # Key insights count
    insights = result.get("key_insights", [])
    if isinstance(insights, list):
        if len(insights) < 1:
            errors.append("at least 1 key_insight required")
        elif len(insights) > MAX_KEY_INSIGHTS:
            errors.append(f"too many key_insights: {len(insights)} (max {MAX_KEY_INSIGHTS})")

    # Quality score range
    score = result.get("quality_score", 0)
    if isinstance(score, (int, float)):
        if not (0 <= score <= 1):
            errors.append(f"quality_score out of range: {score}")
    else:
        errors.append(f"quality_score wrong type: {type(score)}")

    # People validation
    people = result.get("people", [])
    if isinstance(people, list):
        for i, p in enumerate(people):
            if isinstance(p, dict):
                if not p.get("name"):
                    errors.append(f"people[{i}] missing name")
            else:
                errors.append(f"people[{i}] should be a dict, got {type(p).__name__}")

    # Orgs should be strings
    orgs = result.get("orgs", [])
    if isinstance(orgs, list):
        for i, o in enumerate(orgs):
            if not isinstance(o, str):
                errors.append(f"orgs[{i}] should be string")

    return len(errors) == 0, "; ".join(errors) if errors else "OK"
