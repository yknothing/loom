"""probe.py must probe the provider the pipeline actually uses.

Until 2026-12-12 probe.py defaulted to a hardcoded provider (mimo), and
smoke-test.sh ran it with "mimo" and checked the xiaomimimo key long after zai
became providers.default. Under cron the probe could not even reach Mimo, so
the smoke test warned every day about a provider nobody used.

What "correct" means:
  - no argument -> providers.default from config (never a hardcoded name);
  - an explicit provider argument still wins;
  - the verdict names the provider that was probed, on success and failure;
  - no configured default -> a FAIL verdict, not a guess;
  - the endpoint is the provider's own base_url (+ /models); the legacy
    PROBE_URLS entries for mimo / kimi / deepseek stay as they were;
  - the request is routed by the config-driven proxy (scripts/netproxy.py);
  - --key checks only the API key of that provider and never touches the network.
"""

import email.message
import importlib
import io
import urllib.request

import pytest

probe = importlib.import_module("ingest.probe")

PROXY = "http://127.0.0.1:7897"
REAL_OPEN = urllib.request.OpenerDirector.open  # captured before the conftest seal
PROVIDERS = {
    "zai": {"base_url": "https://open.bigmodel.cn/api/paas/v4", "key_profile": "zai"},
    "acme": {"base_url": "https://api.acme.example/v1", "key_profile": "acme-labs"},
}


class _Response(io.BytesIO):
    """What the urllib chain hands back: code / msg / info() plus the body."""
    code = status = 200
    msg = reason = "OK"

    def info(self):
        return email.message.Message()


@pytest.fixture
def world(monkeypatch):
    """Config says the default provider is zai; no proxy; urlopen is fake."""
    seen = {"urlopen": []}
    monkeypatch.setattr(probe, "default_provider", lambda: "zai")
    monkeypatch.setattr(probe, "get_provider", lambda name: dict(PROVIDERS[name]))
    monkeypatch.setattr(probe, "resolve_api_key", lambda profile: "key-for-" + profile)
    monkeypatch.setattr(probe.netproxy, "_load_network_config", lambda: {})

    def fake_urlopen(req, *args, **kwargs):
        seen["urlopen"].append(req.full_url)
        return _Response(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return seen


def _verdict(line):
    """'OK zai 200 12ms' -> 'OK zai 200': the latency is real time, it may round to 1ms."""
    parts = line.split()
    assert parts[-1].endswith("ms"), line
    return " ".join(parts[:-1])


def _capture_transport(monkeypatch):
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", REAL_OPEN)
    seen = {}

    def fake_do_open(self, http_class, req, **http_conn_args):
        seen["connect_to"] = req.host
        seen["tunnel_to"] = getattr(req, "_tunnel_host", None)
        return _Response(b"{}")

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", fake_do_open)
    return seen


class TestDefaultTarget:
    def test_no_argument_probes_the_configured_default(self, world, capsys):
        assert probe.main([]) == 0
        assert _verdict(capsys.readouterr().out) == "OK zai 200"
        # the default provider's own models endpoint, not Mimo's
        assert world["urlopen"] == ["https://open.bigmodel.cn/api/paas/v4/models"]

    def test_explicit_provider_argument_still_wins(self, world, capsys):
        assert probe.main(["acme"]) == 0
        assert _verdict(capsys.readouterr().out) == "OK acme 200"
        assert world["urlopen"] == ["https://api.acme.example/v1/models"]

    def test_failure_verdict_names_the_provider(self, world, monkeypatch, capsys):
        def no_key(profile):
            raise KeyError(profile)

        monkeypatch.setattr(probe, "resolve_api_key", no_key)
        assert probe.main([]) == 1
        assert capsys.readouterr().out.startswith("FAIL zai")

    @pytest.mark.parametrize("behaviour", ["raises", "blank"])
    def test_missing_default_is_a_fail_verdict_not_a_guess(self, world, monkeypatch, capsys,
                                                            behaviour):
        def unset():
            raise RuntimeError("providers.default is not configured")

        monkeypatch.setattr(probe, "default_provider", unset if behaviour == "raises" else (lambda: ""))
        assert probe.main([]) == 1
        assert capsys.readouterr().out.startswith("FAIL no default provider")
        assert world["urlopen"] == []   # nothing was probed on a guess

    def test_all_names_every_provider_it_probed(self, world, monkeypatch, capsys):
        monkeypatch.setattr(probe, "provider_names", lambda: ["zai", "acme"])
        assert probe.main(["--all"]) == 0
        lines = capsys.readouterr().out.splitlines()
        # each line already names its provider: "  <name>: <verdict>"
        assert [_verdict(l.strip()) for l in lines] == ["zai: OK 200", "acme: OK 200"]


class TestTransport:
    def test_foreign_provider_host_goes_through_the_config_proxy(self, world, monkeypatch):
        monkeypatch.setattr(probe.netproxy, "_load_network_config", lambda: {
            "proxy_url": PROXY, "no_proxy_hosts": ["open.bigmodel.cn"]})
        seen = _capture_transport(monkeypatch)
        ok, msg = probe.probe("acme")
        assert ok, msg
        assert msg.startswith("OK ")
        assert (seen["connect_to"], seen["tunnel_to"]) == ("127.0.0.1:7897", "api.acme.example")

    def test_host_listed_in_no_proxy_hosts_stays_direct(self, world, monkeypatch):
        monkeypatch.setattr(probe.netproxy, "_load_network_config", lambda: {
            "proxy_url": PROXY, "no_proxy_hosts": ["open.bigmodel.cn"]})
        seen = _capture_transport(monkeypatch)
        ok, msg = probe.probe("zai")
        assert ok, msg
        assert (seen["connect_to"], seen["tunnel_to"]) == ("open.bigmodel.cn", None)

    def test_malformed_proxy_is_a_fail_verdict_that_names_the_key(self, world, monkeypatch):
        # A config defect is a FAIL that names the key; the value may hold credentials.
        monkeypatch.setattr(probe.netproxy, "_load_network_config", lambda: {
            "proxy_url": "socks5://user:secret@127.0.0.1:1080", "proxy_source": "network.proxy_url"})
        ok, msg = probe.probe("acme")
        assert ok is False
        assert msg.startswith("FAIL ") and "network.proxy_url" in msg and "secret" not in msg
        assert world["urlopen"] == [], "nothing may be sent"


class TestKeyCheck:
    def test_prints_provider_and_profile_never_the_key(self, world, capsys):
        assert probe.main(["--key"]) == 0
        assert capsys.readouterr().out == "OK zai:zai\n"
        assert world["urlopen"] == []   # a key check does not touch the network

    def test_key_profile_differs_from_the_provider_name(self, world, monkeypatch, capsys):
        monkeypatch.setattr(probe, "default_provider", lambda: "acme")
        assert probe.main(["--key"]) == 0
        assert capsys.readouterr().out == "OK acme:acme-labs\n"

    def test_explicit_provider_argument_wins(self, world, capsys):
        assert probe.main(["--key", "acme"]) == 0
        assert capsys.readouterr().out == "OK acme:acme-labs\n"

    def test_missing_key_fails_and_names_the_provider(self, world, monkeypatch, capsys):
        def no_key(profile):
            raise KeyError("no credentials for profile " + profile)

        monkeypatch.setattr(probe, "resolve_api_key", no_key)
        assert probe.main(["--key"]) == 1
        assert capsys.readouterr().out.startswith("FAIL zai:")

    def test_unknown_default_provider_fails_instead_of_raising(self, world, monkeypatch, capsys):
        def unknown(name):
            raise KeyError(name)

        monkeypatch.setattr(probe, "get_provider", unknown)
        assert probe.main(["--key"]) == 1
        assert capsys.readouterr().out.startswith("FAIL zai:")

    def test_missing_default_is_not_guessed(self, world, monkeypatch, capsys):
        monkeypatch.setattr(probe, "default_provider", lambda: "")
        assert probe.main(["--key"]) == 1
        assert capsys.readouterr().out.startswith("FAIL no default provider")
