"""Tests for proxy-resilience network config (2026-11-02 SSL storm fixes).

Spec: 10-09 frozen fix #1 (no_proxy for domestic LLM hosts) + 11-02
config-gated direct-fallback rescue for RSS fetch when the proxy path dies.
"""
import os
from importlib import import_module
from unittest.mock import MagicMock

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


class TestFetchOrderDirectFirst:
    """2026-11-19: direct-first fetch order. The proxy foreign routing has been
    unreliable since 10-31 (54+ feeds SSL EOF per night, every night); direct
    works for essentially all feeds from this network. direct_first tries the
    direct opener first; the proxy retry loop stays as fallback."""

    def _feed(self):
        return {"name": "T", "url": "https://example.com/feed"}

    def test_direct_first_success_skips_proxy(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rss_fetch.time, "sleep", lambda s: None)
        urlopen = MagicMock()
        monkeypatch.setattr(rss_fetch.urllib.request, "urlopen", urlopen)
        resp = MagicMock(); resp.read.return_value = b"<rss><channel/></rss>"
        opener = MagicMock(); opener.open.return_value = resp
        direct = MagicMock(return_value=opener)
        monkeypatch.setattr(rss_fetch, "_direct_opener", direct)
        stats = rss_fetch.fetch_feed(
            self._feed(), set(), tmp_path, dry_run=True,
            allow_direct_fallback=True, fetch_order="direct_first")
        assert stats["direct_first"] is True
        assert urlopen.call_count == 0  # proxy path never touched
        assert direct.call_count == 1

    def test_direct_first_failure_falls_back_to_proxy_then_rescue(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rss_fetch.time, "sleep", lambda s: None)
        monkeypatch.setattr(rss_fetch, "_proxy_in_use", lambda: True)
        urlopen = MagicMock(side_effect=OSError("[SSL: EOF] proxy dead"))
        monkeypatch.setattr(rss_fetch.urllib.request, "urlopen", urlopen)
        good_resp = MagicMock(); good_resp.read.return_value = b"<rss><channel/></rss>"
        bad = MagicMock(); bad.open.side_effect = OSError("[SSL: EOF] dead")
        good = MagicMock(); good.open.return_value = good_resp
        direct = MagicMock(side_effect=[bad, bad, good])
        monkeypatch.setattr(rss_fetch, "_direct_opener", direct)
        stats = rss_fetch.fetch_feed(
            self._feed(), set(), tmp_path, dry_run=True,
            allow_direct_fallback=True, fetch_order="direct_first")
        assert stats["direct_first"] is False
        assert stats["direct_fallback"] is True
        assert stats["errors"] == []
        assert urlopen.call_count == 3  # 3 proxy attempts attempted after direct-first failed
