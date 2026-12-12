"""
test_notify.py — Behavioural tests for scripts/notify.py (Unit 3).

Contract under test (one class per observable outcome):
  enabled=false       → nothing sent, explicit log line, exit code DISABLED
  token/chat_id blank → explicit ⚠️ degradation banner, exit code DEGRADED, nothing sent
  ready               → sendMessage posted to the Telegram Bot API, exit code SENT
  --check             → missing | degraded | ready, never echoes the full token
Every network call is stubbed (urlopen monkeypatched). No test touches the network.
"""

import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import notify  # noqa: E402

FAKE_TOKEN = "123456789:FAKE-TOKEN-for-tests-only"
FAKE_CHAT = "-100987654321"


def _ok_resp(payload=None):
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload or {"ok": True, "result": {"message_id": 7}}).encode()
    resp.__enter__.return_value = resp
    return resp


@pytest.fixture
def alerts(monkeypatch):
    """Drive notify through its config boundary: the alerts dict it reads."""
    def _set(enabled=True, token=FAKE_TOKEN, chat_id=FAKE_CHAT, timeout_seconds=10):
        cfg = {"enabled": enabled, "telegram_bot_token": token,
               "chat_id": chat_id, "timeout_seconds": timeout_seconds}
        monkeypatch.setattr(notify, "load_alerts_config", lambda: cfg)
        return cfg
    return _set


@pytest.fixture
def net(monkeypatch):
    """Stub urlopen. Records every request; no real socket is ever opened."""
    calls = []

    def fake_urlopen(req, data=None, timeout=None, context=None):
        calls.append(req)
        return _ok_resp()
    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    return calls


def _run_cli(monkeypatch, argv):
    out = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["notify.py"] + argv)
    with redirect_stdout(out):
        rc = notify.main()
    return rc, out.getvalue()


# ── enabled=false ─────────────────────────────────────────────

class TestDisabled:
    def test_skips_sending_and_says_so(self, alerts, net, monkeypatch):
        alerts(enabled=False)
        rc, out = _run_cli(monkeypatch, ["--message", "hello"])
        assert net == [], "disabled alerts must never reach the network"
        assert rc == notify.EXIT_DISABLED
        assert "disabled" in out.lower(), "the skip must leave an explicit log line"

    def test_disabled_wins_over_a_full_token(self, alerts, net, monkeypatch):
        """A configured token does not override the off switch."""
        alerts(enabled=False)
        rc, _ = _run_cli(monkeypatch, ["--message", "hello"])
        assert rc == notify.EXIT_DISABLED
        assert net == []


# ── enabled but unconfigured → visible degradation (R7) ────────

class TestDegraded:
    @pytest.mark.parametrize("token,chat", [
        ("", ""), (FAKE_TOKEN, ""), ("", FAKE_CHAT), (None, None)])
    def test_blank_credentials_degrade_visibly(self, alerts, net, monkeypatch, token, chat):
        alerts(token=token, chat_id=chat)
        rc, out = _run_cli(monkeypatch, ["--message", "hello"])
        assert net == [], "no credentials → nothing may be sent"
        assert rc == notify.EXIT_DEGRADED
        assert "⚠️" in out, "degradation must show a visible ⚠️ banner (R7)"
        assert "telegram_bot_token" in out or "chat_id" in out, \
            "the banner must name what is missing"

    def test_three_outcomes_have_three_exit_codes(self, alerts, net, monkeypatch):
        alerts(token="", chat_id="")
        rc_deg, _ = _run_cli(monkeypatch, ["--message", "x"])
        alerts()
        rc_sent, _ = _run_cli(monkeypatch, ["--message", "x"])
        alerts(enabled=False)
        rc_off, _ = _run_cli(monkeypatch, ["--message", "x"])
        assert (rc_deg, rc_sent, rc_off) == (notify.EXIT_DEGRADED, notify.EXIT_OK, notify.EXIT_DISABLED)


# ── ready → real sendMessage shape, stubbed network ───────────

class TestSend:
    def test_posts_to_telegram_sendmessage(self, alerts, net, monkeypatch):
        alerts()
        rc, _ = _run_cli(monkeypatch, ["--message", "run 9abc digest failed"])
        assert rc == notify.EXIT_OK  # sent
        assert len(net) == 1
        req = net[0]
        assert req.full_url.startswith(notify.TELEGRAM_API + "/bot" + FAKE_TOKEN + "/sendMessage")
        body = json.loads(req.data.decode())
        assert body["chat_id"] == FAKE_CHAT
        assert body["text"] == "run 9abc digest failed"

    def test_returns_error_when_telegram_rejects(self, alerts, net, monkeypatch):
        alerts()
        err = notify.urllib.error.HTTPError(
            "https://api.telegram.org", 400, "Bad Request", {}, io.BytesIO(b"x"))
        monkeypatch.setattr(notify.urllib.request, "urlopen",
                            lambda req, timeout=None: (_ for _ in ()).throw(err))
        rc, out = _run_cli(monkeypatch, ["--message", "x"])
        assert rc == notify.EXIT_ERROR
        assert "400" in out

    def test_returns_error_when_network_raises(self, alerts, net, monkeypatch):
        alerts()
        err = notify.urllib.error.URLError("dns boom")
        monkeypatch.setattr(notify.urllib.request, "urlopen",
                            lambda req, timeout=None: (_ for _ in ()).throw(err))
        rc, out = _run_cli(monkeypatch, ["--message", "x"])
        assert rc == notify.EXIT_ERROR
        assert "dns boom" in out

    def test_timeout_comes_from_config(self, alerts, net, monkeypatch):
        alerts(timeout_seconds=7)
        seen = {}

        def fake(req, timeout=None):
            seen["timeout"] = timeout
            return _ok_resp()
        monkeypatch.setattr(notify.urllib.request, "urlopen", fake)
        _run_cli(monkeypatch, ["--message", "x"])
        assert seen["timeout"] == 7


# ── --check three states ──────────────────────────────────────

class TestCheck:
    def test_missing_when_nothing_configured(self, alerts, net, monkeypatch):
        alerts(token="", chat_id="")
        rc, out = _run_cli(monkeypatch, ["--check"])
        assert "missing" in out.lower()
        assert rc == notify.EXIT_MISSING

    def test_degraded_when_only_half_configured(self, alerts, net, monkeypatch):
        alerts(token=FAKE_TOKEN, chat_id="")
        rc, out = _run_cli(monkeypatch, ["--check"])
        assert "degraded" in out.lower()
        assert rc == notify.EXIT_DEGRADED

    def test_ready_when_fully_configured(self, alerts, net, monkeypatch):
        alerts()
        rc, out = _run_cli(monkeypatch, ["--check"])
        assert "ready" in out.lower()
        assert rc == notify.EXIT_OK

    def test_ready_never_echoes_full_token(self, alerts, net, monkeypatch):
        alerts()
        _, out = _run_cli(monkeypatch, ["--check"])
        assert FAKE_TOKEN not in out, "--check must never echo the full token"
        assert FAKE_TOKEN[:4] in out, "a short prefix is allowed so the token can be told apart"

    def test_check_never_touches_the_network(self, alerts, net, monkeypatch):
        alerts()
        _run_cli(monkeypatch, ["--check"])
        assert net == []
# ── 2026-12-12: the proxy comes from config and no_proxy='*' cannot veto it ──
import email.message   # noqa: E402
import urllib.request  # noqa: E402

# Captured at import time, BEFORE the conftest seal replaces OpenerDirector.open.
_REAL_OPEN = urllib.request.OpenerDirector.open


def _capture_transport(monkeypatch, body):
    """REAL urllib opener chain; only the transport boundary (do_open) is fake."""
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _REAL_OPEN)
    seen = {}

    def fake_do_open(self, http_class, req, **http_conn_args):
        seen["connect_to"] = req.host                            # TCP/TLS peer
        seen["tunnel_to"] = getattr(req, "_tunnel_host", None)  # CONNECT target
        seen["url"] = req.full_url
        resp = io.BytesIO(body)
        resp.status = resp.code = 200
        resp.reason = resp.msg = "OK"
        resp.info = lambda: email.message.Message()
        return resp

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", fake_do_open)
    return seen


class TestProxySupport:
    """The Telegram call must use the proxy from config, whatever the shell says.

    2026-12-11 root cause: launch-pipeline-detached.sh and loom_py export
    no_proxy='*' for uv and every child inherits it. urllib's own
    ProxyHandler.proxy_open() then drops a configured proxy (proxy_bypass() is
    True for a bare '*') -- verified in the cron-faithful env: getMe was
    "Connection reset by peer" although a proxy_url was configured. Correct
    behaviour: the request reaches the transport routed through the config
    proxy, no_proxy or not.
    """

    CFG = {"enabled": True, "telegram_bot_token": "1234:test", "chat_id": "42"}
    PROXY_HOST = "127.0.0.1:7897"
    BODY = b'{"ok": true, "result": {"message_id": 7}}'

    def _stub(self, monkeypatch, network):
        import notify
        monkeypatch.setattr(notify, "load_alerts_config", lambda: dict(self.CFG))
        monkeypatch.setattr(notify.netproxy, "_load_network_config", lambda: dict(network))

    def test_config_proxy_is_used_despite_no_proxy_star(self, monkeypatch):
        import notify
        monkeypatch.setenv("no_proxy", "*")
        monkeypatch.setenv("NO_PROXY", "*")
        self._stub(monkeypatch, {"proxy_url": "http://" + self.PROXY_HOST})
        seen = _capture_transport(monkeypatch, self.BODY)
        result = notify.send_message("probe")
        assert result.status == "sent" and result.message_id == 7, result
        assert seen["connect_to"] == self.PROXY_HOST        # connects to the proxy
        assert seen["tunnel_to"] == "api.telegram.org"      # tunnels to Telegram
        assert seen["url"].endswith("/sendMessage")

    def test_no_configured_proxy_keeps_the_default_urlopen_path(self, monkeypatch):
        import notify
        self._stub(monkeypatch, {})
        calls = []

        def fake_urlopen(req, data=None, timeout=None, context=None):
            calls.append(req)
            resp = io.BytesIO(self.BODY)
            resp.status = 200
            return resp

        monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
        result = notify.send_message("probe")
        assert result.status == "sent", result
        assert [r.host for r in calls] == ["api.telegram.org"]

    def test_malformed_proxy_is_a_reported_error_never_a_direct_send(self, monkeypatch):
        import notify
        self._stub(monkeypatch, {"proxy_url": "http://127.0.0.1"})   # no port
        touched = []
        monkeypatch.setattr(notify.urllib.request, "urlopen",
                            lambda *a, **k: touched.append("urlopen"))
        monkeypatch.setattr(notify.urllib.request.OpenerDirector, "open",
                            lambda *a, **k: touched.append("open"))
        result = notify.send_message("probe")
        assert result.status == "error", result
        assert "proxy" in result.error
        assert touched == []       # fail closed: no silent direct attempt
