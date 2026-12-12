"""Config-driven outbound proxy (scripts/netproxy.py).

What "correct" means (2026-12-12 root cause, verified in the cron-faithful env):

  launch-pipeline-detached.sh and lib_config.sh::loom_py export no_proxy='*'
  so uv never touches the host proxy -- and every pipeline child inherits it.
  urllib then (a) never falls back to the macOS system proxy, because
  getproxies() returns the non-empty {'no': '*'}, and (b) drops a configured
  proxy in ProxyHandler.proxy_open(), which asks proxy_bypass() first and gets
  True for a bare '*'. On 2026-12-11 the d44bd07 notify opener got
  "Connection reset by peer" under no_proxy='*' alone although a proxy_url
  was configured.

  - The proxy comes from config, never from the environment.
  - A configured proxy is applied by a dedicated handler that does not consult
    the environment, so no_proxy='*' cannot veto it. Redirects follow the same
    opener, so they are proxied too.
  - Hosts listed in network.no_proxy_hosts (CN LLM endpoints, spec 10-09 #1)
    stay direct even when the shell exports a proxy.
  - With no proxy configured, urlopen is called exactly as before.
  - A malformed proxy fails fast with a typed error and never degrades into a
    silent direct call (R7).

Every test runs the REAL urllib opener chain; only the transport boundary
(AbstractHTTPHandler.do_open, where urllib hands urllib the connection peer, the
CONNECT target and the request line to http.client) is fake.
"""

import email.message
import io
import socket
import urllib.request

import pytest

import netproxy

PROXY = "http://127.0.0.1:7897"
PROXY_HOST = "127.0.0.1:7897"
PROXY_VARS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
              "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY")
# Captured at import time, BEFORE the conftest seal replaces OpenerDirector.open.
REAL_OPEN = urllib.request.OpenerDirector.open


def _use_config(monkeypatch, **network):
    monkeypatch.setattr(netproxy, "_load_network_config", lambda: dict(network))


def _no_env_proxies(monkeypatch):
    for var in PROXY_VARS:
        monkeypatch.delenv(var, raising=False)


class _FakeResponse(io.BytesIO):
    def __init__(self, body=b"{}", code=200, location=None):
        super().__init__(body)
        self.code = self.status = code
        self.reason = self.msg = "OK" if code == 200 else "Moved"
        self._headers = email.message.Message()
        if location:
            self._headers["Location"] = location
        self.url = "https://example.invalid/"

    @property
    def headers(self):
        return self._headers

    def info(self):
        return self._headers


def _capture_transport(monkeypatch, responses=None):
    queue = list(responses) if responses else None
    seen = {"calls": []}

    def fake_do_open(self, http_class, req, **http_conn_args):
        headers = dict(req.unredirected_hdrs)
        headers.update({k: v for k, v in req.headers.items() if k not in headers})
        seen["calls"].append({
            "connect_to": req.host,                            # TCP/TLS peer
            "tunnel_to": getattr(req, "_tunnel_host", None),  # CONNECT target
            "selector": req.selector,
            "timeout": req.timeout,
            "context": http_conn_args.get("context"),
            "data": req.data,
            "content_type": headers.get("Content-type"),
            "origin_auth": headers.get("Authorization"),
            "proxy_auth": headers.get("Proxy-authorization"),
        })
        if queue:
            return queue.pop(0)
        return _FakeResponse(b'{"ok": true}')

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", REAL_OPEN)
    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", fake_do_open)
    return seen


def _route(seen):
    return [(c["connect_to"], c["tunnel_to"]) for c in seen["calls"]]


class TestProxySource:
    def test_proxy_comes_from_config(self, monkeypatch):
        _no_env_proxies(monkeypatch)
        _use_config(monkeypatch, proxy_url=PROXY)
        assert netproxy.proxy_url() == PROXY

    def test_environment_is_not_a_source(self, monkeypatch):
        _no_env_proxies(monkeypatch)
        monkeypatch.setenv("HTTPS_PROXY", PROXY)
        monkeypatch.setenv("https_proxy", PROXY)
        _use_config(monkeypatch)
        assert netproxy.proxy_url() == ""

    def test_blank_value_means_no_proxy(self, monkeypatch):
        _use_config(monkeypatch, proxy_url="   ")
        assert netproxy.proxy_url() == ""

    def _real_config(self, monkeypatch, yaml):
        monkeypatch.setattr(netproxy._config, "get", lambda key, default=None: yaml.get(key, default))
        # undo conftest's "nothing configured": these two read the real config loader
        monkeypatch.setattr(netproxy, "_load_network_config", netproxy._read_settings)

    def test_legacy_alerts_key_is_used_when_network_has_no_proxy_url(self, monkeypatch):
        # alerts.proxy_url is where the proxy lived until 2026-12-12 (notify.py
        # read it): same machine, same proxy, so it stays honoured.
        self._real_config(monkeypatch, {"alerts": {"proxy_url": PROXY, "chat_id": "1"}})
        assert netproxy.proxy_url() == PROXY

    def test_network_key_wins_over_the_legacy_alerts_key(self, monkeypatch):
        self._real_config(monkeypatch, {"network": {"proxy_url": "http://10.0.0.1:1"},
                                        "alerts": {"proxy_url": PROXY}})
        assert netproxy.proxy_url() == "http://10.0.0.1:1"

    def test_absent_blocks_mean_no_proxy_and_no_exceptions(self, monkeypatch):
        self._real_config(monkeypatch, {})
        assert netproxy.proxy_url() == "" and netproxy.no_proxy_hosts() == ()


class TestConfiguredProxyIsApplied:
    def test_https_request_is_proxied_despite_no_proxy_star(self, monkeypatch):
        monkeypatch.setenv("no_proxy", "*")
        monkeypatch.setenv("NO_PROXY", "*")
        _use_config(monkeypatch, proxy_url=PROXY)
        seen = _capture_transport(monkeypatch)
        resp = netproxy.open_url("https://api.telegram.org/bot1/getMe", timeout=5)
        assert resp.read() == b'{"ok": true}'
        assert _route(seen) == [(PROXY_HOST, "api.telegram.org")]
        assert seen["calls"][0]["selector"] == "/bot1/getMe"  # origin path, not the proxy's
        assert seen["calls"][0]["timeout"] == 5

    def test_http_request_goes_to_the_proxy_as_an_absolute_url(self, monkeypatch):
        monkeypatch.setenv("no_proxy", "*")
        _use_config(monkeypatch, proxy_url=PROXY)
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("http://example.com/a/b", timeout=5)
        assert _route(seen) == [(PROXY_HOST, None)]
        assert seen["calls"][0]["selector"] == "http://example.com/a/b"

    def test_request_object_data_and_headers_survive(self, monkeypatch):
        _use_config(monkeypatch, proxy_url=PROXY)
        seen = _capture_transport(monkeypatch)
        req = urllib.request.Request("https://api.telegram.org/x", data=b"{}",
                                     headers={"Content-Type": "application/json"})
        netproxy.open_url(req, timeout=7)
        assert len(seen["calls"]) == 1
        assert seen["calls"][0]["selector"] == "/x"
        assert seen["calls"][0]["data"] == b"{}"
        assert seen["calls"][0]["content_type"] == "application/json"

    def test_ssl_context_reaches_the_transport(self, monkeypatch):
        # rss-fetch retries with an unverified context: that decision must not
        # be lost on the proxied path.
        _use_config(monkeypatch, proxy_url=PROXY)
        seen = _capture_transport(monkeypatch)
        ctx = object()
        netproxy.open_url("https://example.com/feed", timeout=5, context=ctx)
        assert seen["calls"][0]["context"] is ctx

    def test_no_timeout_keeps_the_global_default(self, monkeypatch):
        _use_config(monkeypatch, proxy_url=PROXY)
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://example.com/feed")
        assert seen["calls"][0]["timeout"] is socket._GLOBAL_DEFAULT_TIMEOUT

    def test_redirect_target_is_proxied_too(self, monkeypatch):
        monkeypatch.setenv("no_proxy", "*")
        _use_config(monkeypatch, proxy_url=PROXY)
        responses = [_FakeResponse(code=301, location="https://cdn.example.com/feed.xml"),
                     _FakeResponse(b"<rss/>")]
        seen = _capture_transport(monkeypatch, responses)
        resp = netproxy.open_url("https://example.com/feed", timeout=5)
        assert resp.read() == b"<rss/>"
        assert _route(seen) == [(PROXY_HOST, "example.com"),
                                (PROXY_HOST, "cdn.example.com")]

    def test_scheme_less_proxy_is_accepted(self, monkeypatch):
        _use_config(monkeypatch, proxy_url=PROXY_HOST)
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://api.telegram.org/", timeout=5)
        assert _route(seen) == [(PROXY_HOST, "api.telegram.org")]

    def test_config_beats_a_different_proxy_in_the_shell_env(self, monkeypatch):
        _no_env_proxies(monkeypatch)
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
        _use_config(monkeypatch, proxy_url=PROXY)
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://api.telegram.org/", timeout=5)
        assert _route(seen) == [(PROXY_HOST, "api.telegram.org")]

    def test_shell_no_proxy_list_does_not_extend_the_config_list(self, monkeypatch):
        # Only network.no_proxy_hosts decides what stays direct. The shell's
        # no_proxy is not a config source -- in the pipeline it reads
        # '*,open.bigmodel.cn,...' and the '*' is exactly what must not count.
        monkeypatch.setenv("no_proxy", "*,example.com")
        _use_config(monkeypatch, proxy_url=PROXY, no_proxy_hosts=["open.bigmodel.cn"])
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://example.com/feed", timeout=5)
        assert _route(seen) == [(PROXY_HOST, "example.com")]

    def test_origin_credentials_are_not_sent_as_proxy_credentials(self, monkeypatch):
        # The API key travels inside the TLS tunnel (end to end). A proxy must
        # never be offered it as a proxy credential.
        _use_config(monkeypatch, proxy_url=PROXY)
        seen = _capture_transport(monkeypatch)
        req = urllib.request.Request("https://api.acme.example/v1/models",
                                     headers={"Authorization": "Bearer sk-test"})
        netproxy.open_url(req, timeout=5)
        assert seen["calls"][0]["origin_auth"] == "Bearer sk-test"
        assert seen["calls"][0]["proxy_auth"] is None

    @pytest.mark.parametrize("value, user_pass", [
        ("http://azure:s3cret-pw@" + PROXY_HOST, b"azure:s3cret-pw"),
        ("http://az%40ure:p%3Ass@" + PROXY_HOST, b"az@ure:p:ss"),   # percent-encoded
    ])
    def test_proxy_credentials_go_to_the_proxy_as_basic_auth(self, monkeypatch, value, user_pass):
        # A proxy that needs a login was usable before netproxy existed (the
        # stock ProxyHandler accepted it), so it stays usable: the credentials
        # travel as Proxy-Authorization to the proxy and in no other header.
        import base64
        monkeypatch.setenv("no_proxy", "*")
        _use_config(monkeypatch, proxy_url=value)
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://api.telegram.org/", timeout=5)
        expected = "Basic " + base64.b64encode(user_pass).decode("ascii")
        assert seen["calls"][0]["proxy_auth"] == expected
        assert seen["calls"][0]["origin_auth"] is None
        assert _route(seen) == [(PROXY_HOST, "api.telegram.org")]

    def test_configured_proxy_with_a_user_but_no_password_sends_no_auth(self, monkeypatch):
        _use_config(monkeypatch, proxy_url="http://azure@" + PROXY_HOST)
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://api.telegram.org/", timeout=5)
        assert seen["calls"][0]["proxy_auth"] is None
        assert _route(seen) == [(PROXY_HOST, "api.telegram.org")]


class TestNoProxyHosts:
    def test_listed_host_stays_direct_even_with_a_configured_proxy(self, monkeypatch):
        monkeypatch.setenv("HTTPS_PROXY", PROXY)   # a shell proxy must not change this
        _use_config(monkeypatch, proxy_url=PROXY, no_proxy_hosts=["open.bigmodel.cn"])
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://open.bigmodel.cn/api/paas/v4/models", timeout=5)
        assert _route(seen) == [("open.bigmodel.cn", None)]

    def test_subdomain_of_a_listed_host_stays_direct(self, monkeypatch):
        _no_env_proxies(monkeypatch)
        _use_config(monkeypatch, proxy_url=PROXY, no_proxy_hosts=["sensenova.cn"])
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://api.sensenova.cn/v1/models", timeout=5)
        assert _route(seen) == [("api.sensenova.cn", None)]

    def test_suffix_lookalike_is_still_proxied(self, monkeypatch):
        _no_env_proxies(monkeypatch)
        _use_config(monkeypatch, proxy_url=PROXY, no_proxy_hosts=["example.com"])
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://notexample.com/x", timeout=5)
        assert _route(seen) == [(PROXY_HOST, "notexample.com")]

    def test_malformed_no_proxy_entry_does_not_crash(self, monkeypatch):
        _no_env_proxies(monkeypatch)
        _use_config(monkeypatch, proxy_url=PROXY, no_proxy_hosts=[None, "", 42])
        seen = _capture_transport(monkeypatch)
        netproxy.open_url("https://api.telegram.org/", timeout=5)
        assert _route(seen) == [(PROXY_HOST, "api.telegram.org")]

    def test_comma_separated_string_is_accepted(self, monkeypatch):
        _no_env_proxies(monkeypatch)
        _use_config(monkeypatch, proxy_url=PROXY, no_proxy_hosts="a.example, .b.example")
        assert netproxy.no_proxy_hosts() == ("a.example", "b.example")


class TestNoConfiguredProxy:
    def test_urlopen_is_called_with_the_arguments_untouched(self, monkeypatch):
        _use_config(monkeypatch)
        calls = []

        def fake_urlopen(url, data=None, timeout=None, context=None):
            calls.append((url, data, timeout, context))
            return _FakeResponse()

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        ctx = object()
        req = urllib.request.Request("https://example.com/feed")
        netproxy.open_url(req, timeout=3, context=ctx)
        netproxy.open_url("https://example.com/post", data=b"a", timeout=1)
        assert calls == [(req, None, 3, ctx), ("https://example.com/post", b"a", 1, None)]

    def test_request_is_not_modified(self, monkeypatch):
        _use_config(monkeypatch)
        req = urllib.request.Request("https://example.com/feed")
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResponse())
        netproxy.open_url(req, timeout=1)
        # a fresh Request, untouched: no proxy host, no tunnel, the selector is the path
        assert (req.type, req.host, req.selector) == ("https", "example.com", "/feed")
        assert req._tunnel_host is None


class TestMalformedProxy:
    @pytest.mark.parametrize("bad", [
        "http://127.0.0.1",                      # no port
        "socks5://127.0.0.1:7897",               # urllib cannot speak to it
        "https://127.0.0.1:7897",                # TLS to the proxy: not supported
        "http://",                               # no host
        "http://127.0.0.1:notaport",             # non-numeric port
        "http://127.0.0.1:7897/path",            # only host:port is meaningful
    ])
    def test_fails_fast_and_never_falls_back_to_direct(self, monkeypatch, bad):
        _use_config(monkeypatch, proxy_url=bad)
        touched = []
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: touched.append("urlopen"))
        monkeypatch.setattr(urllib.request.OpenerDirector, "open",
                            lambda *a, **k: touched.append("open"))
        with pytest.raises(netproxy.ProxyConfigError):
            netproxy.open_url("https://api.telegram.org/", timeout=5)
        assert touched == []

    def test_error_names_the_config_key(self, monkeypatch):
        _use_config(monkeypatch, proxy_url="http://127.0.0.1")
        with pytest.raises(netproxy.ProxyConfigError, match="network.proxy_url"):
            netproxy.open_url("https://api.telegram.org/")

    def test_error_never_echoes_the_value(self, monkeypatch):
        # A rejected value may carry credentials: it must not reach a log line.
        _use_config(monkeypatch, proxy_url="http://azure:s3cret-pw@127.0.0.1:notaport")
        with pytest.raises(netproxy.ProxyConfigError) as e:
            netproxy.open_url("https://api.telegram.org/")
        assert "s3cret-pw" not in str(e.value) and "azure" not in str(e.value)
