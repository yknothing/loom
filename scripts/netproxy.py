#!/usr/bin/env python3
"""netproxy.py — the one place that decides how loom's urllib calls reach the network.

Why this module exists (root cause of the 2026-12-11 push failure and of the
44 feeds that died with "Connection reset by peer" the same night; reproduced
in a cron-faithful environment):

  * launch-pipeline-detached.sh and lib_config.sh::loom_py export no_proxy='*'
    so uv never touches the host proxy -- and every pipeline child inherits it.
  * urllib then has no proxy at all: getproxies() returns the non-empty
    {'no': '*'}, so it never falls back to the macOS system proxy, and the
    "proxy stage" of rss-fetch (a bare urlopen) was in fact a direct connection.
  * Handing a proxy to the stock ProxyHandler does not help either: its
    proxy_open() asks urllib.request.proxy_bypass() first, which answers True
    for a bare '*', and the configured proxy is dropped without a word.

Contract
    proxy_url()      -> str      the proxy from config, "" when none is configured
    no_proxy_hosts() -> tuple    hosts that must be reached directly
    open_url(url_or_request, data=None, timeout=..., context=None) -> response
    ProxyConfigError            the configured proxy cannot be routed to; raised
                                before anything is sent. Its message names the
                                config key, never the value.

Sources -- config/loom.yml only; the shell has no vote:
    network.proxy_url       "http://host:port" (scheme optional, "user:pass@" allowed)
    network.no_proxy_hosts  hosts that stay direct ([10-09 frozen spec #1])
    alerts.proxy_url        where the proxy lived until 2026-12-12 (notify.py
                            read it); still honoured while network.proxy_url
                            is absent

With no proxy configured, open_url() is exactly urllib.request.urlopen(), so
interactive sessions keep urllib's own env / system-proxy behaviour.

With a proxy configured the request goes through a ProxyHandler whose only
bypass source is network.no_proxy_hosts: a listed host is reached directly
even when the shell exports a proxy, every other host goes through the
configured one, and redirects reuse the same opener (so they are proxied too).

A proxy urllib cannot route to (no port, a non-http scheme, a path, ...) fails
fast with ProxyConfigError. It never degrades into a silent direct call (R7).
"""

import base64
import functools
import re
import socket
import sys
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from scripts.ingest import config as _config
except ImportError:  # run as a script: scripts/ is on sys.path, the repo root is not
    _HERE = str(Path(__file__).resolve().parent)
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    from ingest import config as _config


class ProxyConfigError(Exception):
    """The configured proxy cannot be routed to (see open_url).

    The message names the config key. It never carries the value: a proxy URL
    may contain credentials.
    """


def _as_str(value) -> str:
    return "" if value is None else str(value).strip()


def _read_settings() -> dict:
    """Effective network settings from config/loom.yml.

    The network: block, plus alerts.proxy_url -- the legacy location of the same
    value -- as proxy_url while network.proxy_url is absent. proxy_source names
    the key the value came from, for error messages.
    """
    block = _config.get("network", {})
    settings = dict(block) if isinstance(block, dict) else {}
    settings.setdefault("proxy_source", "network.proxy_url")
    if not _as_str(settings.get("proxy_url")):
        legacy = _config.get("alerts", {})
        value = _as_str(legacy.get("proxy_url")) if isinstance(legacy, dict) else ""
        if value:
            settings["proxy_url"] = value
            settings["proxy_source"] = "alerts.proxy_url"
        else:
            settings.pop("proxy_url", None)
    return settings


# The seam every caller goes through. Tests replace this name (conftest: "no
# proxy configured"), so the machine's real proxy never routes a test request.
_load_network_config = _read_settings


def proxy_url() -> str:
    """The proxy configured for outbound calls; "" when there is none."""
    return _as_str(_load_network_config().get("proxy_url"))


def no_proxy_hosts() -> tuple:
    """Hosts that stay direct even with a configured proxy (network.no_proxy_hosts)."""
    raw = _load_network_config().get("no_proxy_hosts") or ()
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return ()
    return tuple(h.strip().lower().lstrip(".") for h in raw
                 if isinstance(h, str) and h.strip())


def _bypasses(bypass: tuple, host) -> bool:
    """True when the request host (maybe with a port) is an entry or a subdomain of one."""
    name = str(host or "").lower()
    if name.startswith("["):                        # IPv6 literal: [::1]:443
        name = name[:name.find("]") + 1]
    elif name.count(":") == 1:
        name = name.split(":", 1)[0]
    return any(name == entry or name.endswith("." + entry) for entry in bypass)


def _reject(key: str, reason: str) -> ProxyConfigError:
    # The rejected value may carry credentials: describe the defect only.
    return ProxyConfigError(
        f"{key} is not a usable HTTP proxy ({reason}); expected http://host:port")


_HAS_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")


def _parse_proxy(value: str, key: str) -> tuple:
    """(hostport, user, password) of a usable HTTP proxy; user/password may be "".

    urllib talks to a plain HTTP proxy at host:port. Anything else (no port, a
    socks or https scheme, a path) would surface as a confusing failure at
    request time, so it is refused here, before anything is sent.
    """
    text = value.strip()
    if _HAS_SCHEME.match(text):
        scheme, _, rest = text.partition("://")
        if scheme.lower() != "http":
            raise _reject(key, f"scheme {scheme.lower()} is not supported")
    else:
        rest = text
    try:
        parts = urllib.parse.urlsplit("http://" + rest)
        host, port = parts.hostname, parts.port
    except ValueError:          # non-numeric or out-of-range port, malformed host
        raise _reject(key, "the port is not a number between 1 and 65535") from None
    if not host:
        raise _reject(key, "no host")
    if port is None:
        raise _reject(key, "no port")
    if not 1 <= port <= 65535:
        raise _reject(key, "the port is not a number between 1 and 65535")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise _reject(key, "only host:port is meaningful, not a path or query")
    if ":" in host:                                  # IPv6 literal goes back in brackets
        host = f"[{host}]"
    return (f"{host}:{port}",
            urllib.parse.unquote(parts.username or ""),
            urllib.parse.unquote(parts.password or ""))


class _ConfigProxyHandler(urllib.request.ProxyHandler):
    """ProxyHandler whose only bypass source is network.no_proxy_hosts.

    The stock proxy_open() asks urllib.request.proxy_bypass(req.host) before
    anything else; that reads the shell's no_proxy, and the launcher's bare
    '*' makes it True for every host -- the configured proxy is then dropped
    without a word. This subclass never asks the shell.
    """

    def __init__(self, proxies: dict, bypass: tuple, hostport: str, user: str, password: str):
        super().__init__(proxies)
        self._bypass = bypass
        self._hostport = hostport
        self._user = user
        self._password = password

    def proxy_open(self, req, proxy, type):
        if _bypasses(self._bypass, req.host):
            return None       # direct: this opener carries no other proxy handler
        if self._user and self._password:
            creds = base64.b64encode(f"{self._user}:{self._password}".encode()).decode("ascii")
            req.add_header("Proxy-authorization", "Basic " + creds)
        # http: the request line carries the absolute URL. https: the connection
        # goes to the proxy and CONNECTs to the origin (Request.set_proxy).
        req.set_proxy(self._hostport, "http")
        return None


def _build_opener(proxy: str, source: str, bypass: tuple, context):
    hostport, user, password = _parse_proxy(proxy, source)
    handler = _ConfigProxyHandler(
        {"http": "http://" + hostport, "https": "http://" + hostport},
        bypass, hostport, user, password)
    if context is None:
        return urllib.request.build_opener(handler)
    # urlopen(context=...) builds a fresh opener with this HTTPSHandler; same here.
    return urllib.request.build_opener(handler, urllib.request.HTTPSHandler(context=context))


# Openers are immutable once built; one per (proxy, bypass list, TLS context).
_opener = functools.lru_cache(maxsize=8)(_build_opener)


def open_url(url, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, context=None):
    """urllib.request.urlopen() with the proxy from config.

    Same arguments and return value as urlopen(). Without a configured proxy
    this *is* urlopen(). Raises ProxyConfigError when the configured proxy
    cannot be routed to -- before anything is sent, and never as a fallback to
    a direct call.
    """
    settings = _load_network_config()
    proxy = _as_str(settings.get("proxy_url"))
    if not proxy:
        # urlopen, called as the caller would have called it: only the arguments
        # that were actually passed, so the urlopen doubles already in use keep
        # working (a "def fake(req, timeout)" does not take data=/context=).
        kwargs = {}
        if data is not None:
            kwargs["data"] = data
        if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
            kwargs["timeout"] = timeout
        if context is not None:
            kwargs["context"] = context
        return urllib.request.urlopen(url, **kwargs)
    opener = _opener(proxy, settings.get("proxy_source") or "network.proxy_url",
                     no_proxy_hosts(), context)
    return opener.open(url, data, timeout=timeout)
