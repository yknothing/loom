"""validator: soft-limit over-emission must not destroy a good article.

2026-12-02 incident: the 66KB long-form article 1033288 finished the full
outline→segments→synthesis pipeline, then `validate_result` rejected it with
"too many tags: 24 (max 20)". worker classified that as PERMANENT, so a
complete, high-quality article was dead-lettered forever purely because the
model emitted four extra keywords.

Tags/key_insights counts are soft presentation limits: trimming the surplus
loses no article content. Normalization is therefore applied before
validation, and it is logged (never silent).
"""

import logging

import pytest

from ingest.validator import normalize_result, validate_result


def _good_result(**over):
    r = {
        "title_zh": "标题",
        "summary_zh": "这是一段足够长的中文摘要，用来满足四十个字符的最小长度要求，并且说明文章的核心论点与结论。",
        "category": "ai",
        "tags": ["ai", "推理"],
        "key_insights": ["要点一"],
        "sentiment": "neutral",
        "quality_score": 0.8,
    }
    r.update(over)
    return r


class TestSoftLimitNormalization:
    def test_over_long_tag_list_is_trimmed_not_rejected(self):
        r = _good_result(tags=[f"tag{i}" for i in range(24)])
        ok, msg = validate_result(r)
        assert ok is True, f"24 tags must not reject the article: {msg}"
        assert len(r["tags"]) == 20, f"tags must be trimmed to 20, got {len(r['tags'])}"
        assert r["tags"][0] == "tag0", "trimming must keep the leading tags in order"

    def test_over_long_insight_list_is_trimmed(self):
        r = _good_result(key_insights=[f"insight{i}" for i in range(12)])
        ok, msg = validate_result(r)
        assert ok is True, f"12 insights must not reject the article: {msg}"
        assert len(r["key_insights"]) == 10

    def test_trimming_is_logged_as_warning(self, caplog):
        r = _good_result(tags=[f"tag{i}" for i in range(24)])
        with caplog.at_level(logging.WARNING):
            validate_result(r)
        assert any("tags" in rec.message for rec in caplog.records), (
            "normalization must be logged, not silent (R10)"
        )

    def test_within_limits_is_untouched(self):
        r = _good_result(tags=["a", "b", "c"])
        notes = normalize_result(r)
        assert r["tags"] == ["a", "b", "c"]
        assert notes == [], f"no normalization expected, got {notes}"

    def test_normalization_does_not_mask_real_errors(self):
        r = _good_result(tags=[f"tag{i}" for i in range(24)], summary_zh="太短")
        ok, msg = validate_result(r)
        assert ok is False, "a genuinely short summary must still fail validation"
        assert "summary_zh too short" in msg

    def test_too_few_tags_still_fails(self):
        r = _good_result(tags=["only-one"])
        ok, msg = validate_result(r)
        assert ok is False, "under-emission must be a real error (prompt/model problem)"
        assert "too few tags" in msg

    def test_empty_tag_list_still_fails(self):
        r = _good_result(tags=[])
        ok, msg = validate_result(r)
        assert ok is False
        assert "too few tags" in msg
