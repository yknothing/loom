"""Tests for model fallback chain (Bruce 2026-09-09).

默认 zai/glm-5.3-flash → fallback deepseek/deepseek-v4-flash；
Max 梯队（glm-5.3 → deepseek-v4-pro）支援复杂任务（精选/评审）。
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from ingest import providers
import curator
from ingest import worker


def _cfg_get(fake):
    def getter(key, default=None):
        node = fake
        for part in key.split("."):
            if isinstance(node, dict):
                node = node.get(part)
            else:
                return default
        return node if node is not None else default
    return getter


def test_fallback_provider_reads_config(monkeypatch):
    fake = {"providers": {"fallback": "deepseek"}}
    monkeypatch.setattr(providers.loom_config, "get", _cfg_get(fake))
    assert providers.fallback_provider() == "deepseek"


def test_max_providers_parses_order(monkeypatch):
    fake = {"providers": {"max": [
        {"provider": "zai", "model": "glm-5.3", "reasoning_effort": "max"},
        {"provider": "deepseek", "model": "deepseek-v4-pro"},
    ]}}
    monkeypatch.setattr(providers.loom_config, "get", _cfg_get(fake))
    tier = providers.max_providers()
    assert [e["provider"] for e in tier] == ["zai", "deepseek"]
    assert tier[0]["model"] == "glm-5.3" and tier[0]["reasoning_effort"] == "max"


def test_max_providers_empty_without_config(monkeypatch):
    monkeypatch.setattr(providers.loom_config, "get", _cfg_get({}))
    assert providers.max_providers() == []


def test_resolve_tier_explicit(monkeypatch):
    monkeypatch.setattr(providers, "max_providers", lambda: [])
    assert curator._resolve_tier("deepseek") == [{"name": "deepseek"}]


def test_resolve_tier_uses_max_config(monkeypatch):
    monkeypatch.setattr(providers, "max_providers",
                        lambda: [{"provider": "zai", "model": "glm-5.3"}])
    assert curator._resolve_tier() == [
        {"name": "zai", "model": "glm-5.3", "reasoning_effort": None}]


def test_build_openai_payload_passthrough():
    prov = {"reasoning_effort": "max", "thinking": "enabled"}
    p = curator._build_openai_payload(prov, "glm-5.3", "s", "u", 100)
    assert p["reasoning_effort"] == "max"
    assert p["thinking"] == {"type": "enabled"}
    p2 = curator._build_openai_payload({}, "glm-5.3", "s", "u", 100)
    assert "reasoning_effort" not in p2 and "thinking" not in p2


def test_llm_curate_tier_fallback(monkeypatch):
    monkeypatch.setattr(providers, "max_providers", lambda: [
        {"provider": "zai", "model": "glm-5.3"},
        {"provider": "deepseek", "model": "deepseek-v4-pro"},
    ])
    calls = []

    def fake_once(candidates, top_n, entry, timeout, revision_notes):
        calls.append(entry["name"])
        if entry["name"] == "zai":
            raise curator.CuratorError("zai down")
        return [{"title": "ok"}]

    monkeypatch.setattr(curator, "_llm_curate_once", fake_once)
    result = curator.llm_curate([{"title": "T"}], top_n=5)
    assert result == [{"title": "ok"}]
    assert calls == ["zai", "deepseek"], "第一顺位失败后必须尝试第二顺位"


def test_worker_single_call_passes_reasoning():
    captured = {}

    def fake_open(*args, **kwargs):
        for a in args:
            if isinstance(a, (bytes, bytearray)):
                captured["data"] = a
                break
        resp = MagicMock()
        resp.status = 200
        resp.read.return_value = json.dumps({
            "choices": [{"message": {"content": "hi"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode()
        return resp

    worker._single_llm_call(
        "u", "s", "https://x/v1", "m", 100, "openai", "Bearer", "k",
        opener=SimpleNamespace(open=fake_open),
        reasoning_effort="max", thinking="enabled")
    payload = json.loads(captured["data"])
    assert payload["reasoning_effort"] == "max"
    assert payload["thinking"] == {"type": "enabled"}
