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

    def fake_urlopen(req, timeout=None):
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


class TestProxySupport:
    """proxy_url (config) must route the Telegram call through a proxy opener.

    2026-12-10: the cron environment has no shell proxy variables, so a direct
    connection to api.telegram.org is reset (`connection reset`). The proxy is
    therefore config-driven (R1), not env-dependent.
    """

    CFG_PROXY = {
        "enabled": True,
        "telegram_bot_token": "1234:test",
        "chat_id": "42",
        "proxy_url": "http://127.0.0.1:7897",
    }
    CFG_PLAIN = {
        "enabled": True,
        "telegram_bot_token": "1234:test",
        "chat_id": "42",
    }

    def test_proxy_url_builds_proxy_opener(self, monkeypatch):
        import notify

        monkeypatch.setattr(notify, "load_alerts_config", lambda: dict(self.CFG_PROXY))
        captured = {}

        class FakeHandler:
            def __init__(self, mapping):
                captured["handler"] = mapping

        class FakeOpener:
            def open(self, req, timeout=None):
                captured["opened"] = req.full_url

                class R:
                    def read(self):
                        return b'{"ok": true, "result": {"message_id": 7}}'

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False

                return R()

        monkeypatch.setattr(notify.urllib.request, "ProxyHandler", FakeHandler)
        monkeypatch.setattr(notify.urllib.request, "build_opener", lambda handler: FakeOpener())

        result = notify.send_message("probe")
        assert result.status == "sent", result
        assert captured["handler"].get("https") == "http://127.0.0.1:7897"
        assert captured["opened"].endswith("/sendMessage")

    def test_no_proxy_url_keeps_default_urlopen_path(self, monkeypatch):
        import notify

        monkeypatch.setattr(notify, "load_alerts_config", lambda: dict(self.CFG_PLAIN))
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.full_url)

            class R:
                def read(self):
                    return b'{"ok": true, "result": {"message_id": 8}}'

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return R()

        monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)

        result = notify.send_message("probe")
        assert result.status == "sent", result
        assert calls and calls[0].endswith("/sendMessage")
