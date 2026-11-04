"""Tests for proxy-resilience network config (2026-11-02 SSL storm fixes).

Spec: 10-09 frozen fix #1 (no_proxy for domestic LLM hosts) + 11-02
config-gated direct-fallback rescue for RSS fetch when the proxy path dies.
"""
import os
from importlib import import_module

import pytest

pipeline_runner = import_module("pipeline_runner")
rss_fetch = import_module("rss-fetch")


class TestApplyNoProxyHosts:
    def test_merges_into_env(self, monkeypatch):
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        added = pipeline_runner._apply_no_proxy_hosts(
            ["open.bigmodel.cn", "api.deepseek.com"])
        assert set(added) == {"open.bigmodel.cn", "api.deepseek.com"}
        assert "open.bigmodel.cn" in os.environ["no_proxy"]
        assert "api.deepseek.com" in os.environ["NO_PROXY"]
        assert os.environ["no_proxy"] == os.environ["NO_PROXY"]

    def test_preserves_existing_entries(self, monkeypatch):
        monkeypatch.setenv("no_proxy", "localhost,.internal")
        pipeline_runner._apply_no_proxy_hosts(["api.deepseek.com"])
        np = os.environ["no_proxy"]
        assert "localhost" in np and ".internal" in np and "api.deepseek.com" in np

    def test_idempotent(self, monkeypatch):
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        pipeline_runner._apply_no_proxy_hosts(["api.deepseek.com"])
        added = pipeline_runner._apply_no_proxy_hosts(["api.deepseek.com"])
        assert added == []
        assert os.environ["no_proxy"].count("api.deepseek.com") == 1

    def test_empty_hosts_is_noop(self, monkeypatch):
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        assert pipeline_runner._apply_no_proxy_hosts([]) == []
        assert "no_proxy" not in os.environ


class TestProxyInUse:
    def test_true_when_env_proxy(self, monkeypatch):
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")
        assert rss_fetch._proxy_in_use() is True

    def test_false_without_any_proxy(self, monkeypatch):
        for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                    "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(rss_fetch.urllib.request, "getproxies", lambda: {})
        assert rss_fetch._proxy_in_use() is False


class TestDirectOpener:
    """2026-11-03 regression (bf183be): ProxyHandler({"https": None}) registers a
    proxy_open handler per KEY; calling it runs _parse_proxy(None) which crashes
    with "expected string or bytes-like object, got 'NoneType'". True no-proxy =
    EMPTY dict (no per-scheme handlers registered). Real-construction test,
    no mocks -- the bug class the mocked tests missed."""

    def test_empty_dict_registers_no_handlers(self):
        import urllib.request
        ph = urllib.request.ProxyHandler({})
        assert not hasattr(ph, "http_open")
        assert not hasattr(ph, "https_open")

    def test_no_proxy_handler_in_opener(self):
        # 空 dict 的 ProxyHandler 无任何可注册方法，不会进入 opener.handlers：
        # opener 里不存在任何 ProxyHandler = 请求不经过任何代理逻辑。
        # 若有人改回 None 值或删掉显式 ProxyHandler（默认 getproxies() 接管），
        # 这里都会失败。
        import ssl
        import urllib.request
        opener = rss_fetch._direct_opener(ssl.create_default_context())
        proxy_handlers = [h for h in opener.handlers
                          if isinstance(h, urllib.request.ProxyHandler)]
        assert proxy_handlers == []

    def test_none_values_register_crashing_handlers(self):
        import urllib.request
        broken = urllib.request.ProxyHandler({"https": None})
        assert hasattr(broken, "https_open")
