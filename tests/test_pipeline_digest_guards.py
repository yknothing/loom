"""Regression tests for the 2026-09-11 morning digest false-degradation.

Root causes (systematic-debugging, evidence in logs/pipeline-20260911-080008.log):
- RC1: Smart Runner lock refusal ("already running") was counted as ingest
  failure -> digest falsely degraded -> push suppressed, even though an
  external runner was actively draining the same queue (+321 overnight).
- RC2: the --skip-digest recovery check used bare file existence, so a
  140-byte degradation stub ("📭 今日无新内容入库") blocked regeneration of a
  real digest.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import pipeline_runner as pr


def test_lock_refusal_is_not_ingest_failure():
    """外部 runner 持锁清队列时，晨报的 0 成功不是摄入失败。"""
    stats = {"done": 0, "failed": 0, "remaining": 142, "external_runner": True}
    assert pr.derive_ingest_ok(stats) is True


def test_partial_invocation_still_degrades():
    """本次调用真跑了但没清完 → 仍是 partial，必须降级。"""
    assert pr.derive_ingest_ok({"done": 37, "remaining": 521}) is False


def test_full_drain_ok():
    assert pr.derive_ingest_ok({"done": 321, "remaining": 0}) is True


def test_nothing_done_no_external_runner_degrades():
    assert pr.derive_ingest_ok({"done": 0, "remaining": 142}) is False


def test_stub_digest_does_not_count_as_existing(tmp_path):
    stub = tmp_path / "2026-09-11.md"
    stub.write_text("📭 今日无新内容入库。")
    assert pr._is_real_digest(stub) is False
    assert pr._is_real_digest(tmp_path / "missing.md") is False


def test_real_digest_counts(tmp_path):
    real = tmp_path / "2026-09-11.md"
    real.write_text("🧠 精选\n" + "x" * 2000)
    assert pr._is_real_digest(real) is True


def test_editorial_review_resolves_default_provider(monkeypatch):
    """2026-09-11 晚：_editorial_review_call(provider=None) 直接 NameError
    （default_provider 未导入）→ 评审门在未显式传 provider 时永远 ERROR。
    修复后评审函数必须自行解析默认 provider 档位。"""

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({
                "choices": [{"message": {"content": json.dumps({
                    "verdict": "PASS", "violations": [],
                    "revision_instructions": "",
                })}}],
            }).encode()

    def fake_urlopen(req, data=None, timeout=None):
        return FakeResp()

    monkeypatch.setattr("ingest.providers.default_provider", lambda: "zai")
    monkeypatch.setattr("curator._resolve_curation_api_key", lambda p: "test-key")
    monkeypatch.setattr("curator.urllib.request.urlopen", fake_urlopen)

    import curator

    articles = [{"filepath": "a.md", "title": "Test Title", "url": "https://ex.com/a",
                 "quality_score": 0.9, "_curation_reason": "core insight"}]
    _, review = curator._editorial_review(articles, list(articles), top_n=8)
    assert review["verdict"] == "PASS", review


def test_curation_prompt_has_topical_anchor_and_tradeoff():
    """2026-09-10/11 三次主题漂移（Doctorow 商业文两次入选）：选稿 prompt
    必须包含硬性主题锚与取舍说明要求。"""
    import curator
    prompt = curator._build_curation_prompt([{"title": "T"}], top_n=8)
    assert "主题锚" in prompt
    assert "AI/科技直接相关" in prompt
    assert "取舍：" in prompt


def test_editorial_checklist_has_topical_item():
    import curator
    checklist = curator._load_editorial_checklist()
    assert "主题锚" in checklist


def test_review_input_carries_summary_and_url(monkeypatch):
    """完整性审计需要评审员亲眼看到四要素（标题/摘要/链接/来源），
    否则评审永远无法通过完整性检查（2026-09-11 round2 FAIL 教训）。"""

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({
                "choices": [{"message": {"content": json.dumps({
                    "verdict": "PASS", "violations": [],
                    "revision_instructions": "",
                })}}],
            }).encode()

    captured = {}

    def fake_urlopen(req, data=None, timeout=None):
        captured["payload"] = json.loads(data.decode("utf-8"))
        return FakeResp()

    monkeypatch.setattr("curator._resolve_curation_api_key", lambda p: "test-key")
    monkeypatch.setattr("curator.urllib.request.urlopen", fake_urlopen)

    import curator

    articles = [{"filepath": "a.md", "title": "Test Title", "url": "https://ex.com/a",
                 "quality_score": 0.9, "_curation_reason": "core insight",
                 "summary": "test summary body", "pub_date": "2026-09-11"}]
    _, review = curator._editorial_review(articles, list(articles), top_n=8,
                                          provider="deepseek")
    assert review["verdict"] == "PASS", review
    user_prompt = captured["payload"]["messages"][-1]["content"]
    assert "摘要: test summary body" in user_prompt
    assert "链接: https://ex.com/a" in user_prompt
    assert "发布: 2026-09-11" in user_prompt
