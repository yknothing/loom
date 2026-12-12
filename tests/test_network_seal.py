"""The conftest network seal must cover every urllib entry point.

2026-12-11: the config-proxy fix routed notify through build_opener().open,
which the urlopen-only seal did not cover: a test with broken config isolation
reached the real network. These tests prove both entry points fail loudly
instead of reaching production.
"""
import urllib.request

import pytest

REAL_HOST_URL = "https://api.telegram.org/"


def test_urlopen_is_sealed():
    with pytest.raises(AssertionError, match="real network call"):
        urllib.request.urlopen(REAL_HOST_URL, timeout=1)


def test_opener_open_is_sealed():
    opener = urllib.request.build_opener()
    with pytest.raises(AssertionError, match="real network call"):
        opener.open(REAL_HOST_URL, timeout=1)


def test_notify_proxy_path_cannot_reach_network(monkeypatch):
    """The exact hole: notify with proxy_url configured and nothing stubbed."""
    import notify

    import netproxy

    monkeypatch.setattr(notify, "load_alerts_config", lambda: {
        "enabled": True,
        "telegram_bot_token": "1234:test",
        "chat_id": "42",
    })
    # 2026-12-12: the proxy is resolved by netproxy from config, and conftest
    # blanks that for every test -- configure it here to open the exact hole.
    monkeypatch.setattr(netproxy, "_load_network_config", lambda: {
        "proxy_url": "http://proxy.invalid:8080",   # validated: it must carry a port
    })
    with pytest.raises(AssertionError, match="real network call"):
        notify.send_message("probe")
