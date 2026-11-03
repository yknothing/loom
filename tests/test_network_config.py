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
