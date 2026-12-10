"""worker: a content-policy rejection (zai code 1301) must not dead-letter an article.

2026-12-05 (U5a forensics, docs/analysis/u5a-forensics.md §5b): the 12-04
evening batch lost 12 of 22 articles to HTTP 400 contentFilter and 0 to
json_parse. A content filter is the *provider's* policy, not a property of
the article — deepseek ingests the same articles — so the task is retried
once on the configured fallback provider instead of being failed.
"""

import json
from unittest.mock import patch

import pytest

from ingest import parallel_runner as pr
from ingest import worker

ARTICLE = """---
title: Test Article
url: https://example.com/a
source: example
date: 2026-12-05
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

# Verbatim shape of the zai rejection seen in production logs.
CONTENT_FILTER_ERROR = (
    'HTTP 400: {"contentFilter":[{"level":2,"role":"assistant"}],'
    '"error":{"code":"1301","message":"系统检测到输入或生成内容可能包含不安全内容"}}'
)


def _fail(error):
    return {"success": False, "error": error, "error_log": [
        {"attempt": 1, "phase": "http", "error_type": "HTTP_400", "message": error[:200],
         "latency_ms": 1}],
        "input_tokens": 0, "output_tokens": 0, "latency_ms": 1}


def _ok(**kw):
    return {"success": True, "result": dict(GOOD_RESULT), "input_tokens": 10,
            "output_tokens": 20, "latency_ms": 5}


@pytest.fixture
def one_task(tmp_path, monkeypatch):
    """A scratch queue holding exactly one pending task; returns (db, id)."""
    from ingest.task_queue import TaskQueue
    db = tmp_path / "queue.db"
    q = TaskQueue(str(db))
    article = tmp_path / "art.md"
    article.write_text(ARTICLE)
    q.init_queue([str(article)])
    row = q._conn.execute("SELECT id FROM ingest_tasks WHERE status = 'pending'").fetchone()
    q.close()
    monkeypatch.setattr(pr, "DB_PATH", db)
    monkeypatch.setattr("ingest.wiki_writer.write_ingest_result", lambda r: [])
    monkeypatch.setattr("ingest.wiki_writer.append_log", lambda **kw: None)
    return db, row[0]


def _status(db, task_id):
    import sqlite3
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(
            "SELECT status, llm_model FROM ingest_tasks WHERE id = ?", (task_id,)).fetchone()
    finally:
        conn.close()


class TestContentFilterFallback:
    def test_first_provider_rejects_second_ingests(self, one_task, monkeypatch):
        """1301 on zai → one retry on the fallback provider → task done."""
        db, task_id = one_task
        monkeypatch.setattr("ingest.providers.fallback_provider", lambda: "deepseek")
        calls = []

        def fake_call_llm(**kw):
            calls.append(kw["provider"])
            return _fail(CONTENT_FILTER_ERROR) if len(calls) == 1 else _ok()

        monkeypatch.setattr(worker, "call_llm", fake_call_llm)
        out = pr.work_one_task("", "", 10, 1, provider="zai")

        assert out["success"] is True, out
        assert calls == ["zai", "deepseek"], f"expected one fallback call, got {calls}"
        status, _ = _status(db, task_id)
        assert status == "done", f"task must be done, got {status!r}"

    def test_fallback_is_recorded_as_a_structured_event(self, one_task, monkeypatch):
        """The provider switch is observable (R10) with both provider names."""
        _, _ = one_task
        monkeypatch.setattr("ingest.providers.fallback_provider", lambda: "deepseek")
        replies = iter([_fail(CONTENT_FILTER_ERROR), _ok()])
        monkeypatch.setattr(worker, "call_llm", lambda **kw: next(replies))
        events = []
        monkeypatch.setattr(pr, "_log_event",
                            lambda name, **fields: events.append((name, fields)), raising=False)

        pr.work_one_task("", "", 10, 1, provider="zai")

        switches = [f for n, f in events if n == "ingest_provider_fallback"]
        assert len(switches) == 1, f"exactly one provider_fallback event, got {events}"
        assert switches[0]["from_provider"] == "zai"
        assert switches[0]["to_provider"] == "deepseek"
        assert switches[0]["reason"] == "content_filter"

    def test_no_fallback_on_ordinary_failure(self, one_task, monkeypatch):
        """A non-content-filter failure keeps the single-call path (no retry)."""
        db, task_id = one_task
        monkeypatch.setattr("ingest.providers.fallback_provider", lambda: "deepseek")
        calls = []
        monkeypatch.setattr(worker, "call_llm",
                            lambda **kw: calls.append(kw["provider"]) or _fail("HTTP 500: boom"))
        monkeypatch.setattr("ingest.error_logger.log_failure", lambda **kw: None)

        out = pr.work_one_task("", "", 10, 1, provider="zai")

        assert out["success"] is False
        assert calls == ["zai"], f"ordinary failures must not trigger fallback, got {calls}"

    def test_no_fallback_when_fallback_not_configured(self, one_task, monkeypatch):
        """Without providers.fallback the task fails as before (fail-closed)."""
        db, task_id = one_task
        monkeypatch.setattr("ingest.providers.fallback_provider", lambda: None)
        calls = []
        monkeypatch.setattr(worker, "call_llm",
                            lambda **kw: calls.append(kw["provider"]) or _fail(CONTENT_FILTER_ERROR))
        monkeypatch.setattr("ingest.error_logger.log_failure", lambda **kw: None)

        out = pr.work_one_task("", "", 10, 1, provider="zai")

        assert out["success"] is False
        assert calls == ["zai"]

    def test_fallback_rejecting_too_fails_the_task(self, one_task, monkeypatch):
        """One fallback only: a second 1301 is terminal and bounded."""
        db, task_id = one_task
        monkeypatch.setattr("ingest.providers.fallback_provider", lambda: "deepseek")
        calls = []
        monkeypatch.setattr(worker, "call_llm",
                            lambda **kw: calls.append(kw["provider"]) or _fail(CONTENT_FILTER_ERROR))
        monkeypatch.setattr("ingest.error_logger.log_failure", lambda **kw: None)

        out = pr.work_one_task("", "", 10, 1, provider="zai")

        assert out["success"] is False
        assert calls == ["zai", "deepseek"], f"fallback must not loop, got {calls}"


class TestContentFilterClassification:
    def test_content_filter_is_its_own_error_type(self):
        """contentFilter is counted on its own, not folded into json_parse."""
        from ingest.error_classifier import error_kind
        assert error_kind(CONTENT_FILTER_ERROR) == "content_filter"
        assert error_kind("json_parse: content[:200]={") == "json_parse"
        assert error_kind("HTTP 500: x") == "http_5xx"
        assert error_kind("HTTP 401: nope") == "http_4xx"
