"""worker: one malformed model reply must not dead-letter an article.

2026-12-02: task 1044141 (Netflix GlowNet) failed with `json_parse:` on its
very first attempt. `_single_llm_call` retries transport errors (429/5xx/
network) but a *successful* HTTP reply whose body is not parseable JSON ended
the run immediately, and `json_parse` is classified PERMANENT — so a single
stochastic formatting slip permanently discarded a good article.

Fix: re-issue the request a bounded number of times when an HTTP-successful
reply fails parsing or validation. Transport failures keep their existing
retry path inside `_single_llm_call` (no double retry).
"""

import json
from unittest.mock import patch

import pytest

from ingest import worker

ARTICLE = """---
title: Test Article
url: https://example.com/a
source: example
date: 2026-12-02
---

This is a short article body well under the long-form threshold.
"""

GOOD_RESULT = {
    "title_zh": "测试文章",
    "title_en": "Test Article",
    "summary_zh": "这是一段足够长的中文摘要，用来满足四十个字符的最小长度要求，并说明核心论点与结论。",
    "category": "ai",
    "tags": ["ai", "测试"],
    "key_insights": ["要点"],
    "sentiment": "neutral",
    "quality_score": 0.8,
}


def _reply(content, inp=10, out=20):
    return {
        "success": True,
        "content": content,
        "input_tokens": inp,
        "output_tokens": out,
        "cache_creation_input_tokens": 0,
        "cached_input_tokens": 0,
        "latency_ms": 100,
        "error_log": [],
    }


@pytest.fixture
def article(tmp_path):
    p = tmp_path / "art.md"
    p.write_text(ARTICLE)
    return str(p)


class TestParseRetry:
    def test_bad_json_then_good_json_succeeds(self, article):
        replies = [_reply("这不是 JSON"), _reply(json.dumps(GOOD_RESULT))]
        with patch.object(worker, "_single_llm_call", side_effect=replies) as m:
            out = worker.call_llm(article, provider="deepseek", max_retries=1)
        assert m.call_count == 2, f"malformed reply must be re-requested, calls={m.call_count}"
        assert out["success"] is True, out.get("error")
        assert out["result"]["title_zh"] == "测试文章"

    def test_tokens_are_summed_across_attempts(self, article):
        replies = [_reply("坏 JSON", inp=10, out=20),
                   _reply(json.dumps(GOOD_RESULT), inp=100, out=200)]
        with patch.object(worker, "_single_llm_call", side_effect=replies):
            out = worker.call_llm(article, provider="deepseek", max_retries=1)
        assert out["success"] is True
        assert out["input_tokens"] == 110, f"attempt tokens must be summed, got {out['input_tokens']}"
        assert out["output_tokens"] == 220

    def test_validation_failure_then_good_result_succeeds(self, article):
        bad = dict(GOOD_RESULT, tags=["only-one"])
        replies = [_reply(json.dumps(bad)), _reply(json.dumps(GOOD_RESULT))]
        with patch.object(worker, "_single_llm_call", side_effect=replies) as m:
            out = worker.call_llm(article, provider="deepseek", max_retries=1)
        assert m.call_count == 2, f"validation failure must be re-requested, calls={m.call_count}"
        assert out["success"] is True, out.get("error")

    def test_persistent_bad_json_fails_after_bounded_attempts(self, article):
        with patch.object(worker, "_single_llm_call",
                          side_effect=lambda **kw: _reply("依然不是 JSON")) as m:
            out = worker.call_llm(article, provider="deepseek", max_retries=1)
        assert out["success"] is False
        assert "json_parse" in out["error"]
        assert m.call_count == worker.PARSE_ATTEMPTS, (
            f"must be bounded to {worker.PARSE_ATTEMPTS} attempts, got {m.call_count}"
        )

    def test_transport_failure_is_not_retried_here(self, article):
        failure = {"success": False, "error": "HTTP 500", "input_tokens": 0,
                   "output_tokens": 0, "cache_creation_input_tokens": 0,
                   "cached_input_tokens": 0, "raw_response": "",
                   "latency_ms": 1, "error_log": []}
        with patch.object(worker, "_single_llm_call", return_value=failure) as m:
            out = worker.call_llm(article, provider="deepseek", max_retries=1)
        assert out["success"] is False
        assert m.call_count == 1, "transport retries belong to _single_llm_call"
