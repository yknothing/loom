#!/usr/bin/env python3
"""
RSS Fetcher for Cognitive Flywheel
Fetches articles from configured RSS/Atom feeds and saves as markdown.
"""

import argparse
import hashlib
import os
import re
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

_write_lock = threading.Lock()
from pathlib import Path

import ssl

import feedparser
import urllib.request
import yaml
from http.client import IncompleteRead
from socket import timeout as SocketTimeout
from urllib.error import URLError, HTTPError

import netproxy


# Module-level timeout, set from CLI
_timeout = 30


def load_config(config_path: str) -> dict:
    """Load RSS feeds configuration from YAML file."""
    with open(config_path, "r") as f:
        return yaml.safe_load(f)


def slugify(text: str) -> str:
    """Convert text to a URL-friendly slug."""
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text[:80].strip("-")


def url_hash(url: str) -> str:
    """Generate a short hash from a URL for dedup."""
    return hashlib.sha256(url.encode()).hexdigest()[:12]


def get_existing_hashes(raw_dir: Path) -> set:
    """Scan raw/rss/ for existing files and collect URL hashes from frontmatter."""
    hashes = set()
    if not raw_dir.exists():
        return hashes
    for f in raw_dir.glob("*.md"):
        try:
            content = f.read_text(encoding="utf-8")
            # Extract url from frontmatter
            if content.startswith("---"):
                end = content.find("---", 3)
                if end != -1:
                    frontmatter = content[3:end]
                    for line in frontmatter.strip().split("\n"):
                        if line.startswith("url_hash:"):
                            hashes.add(line.split(":", 1)[1].strip())
        except Exception:
            continue
    return hashes


def extract_content(entry) -> str:
    """Extract the best available content from a feed entry."""
    # Try content fields in order of preference
    for field in ["content", "summary_detail", "summary"]:
        value = getattr(entry, field, None)
        if value:
            if isinstance(value, list) and value:
                return value[0].get("value", "")
            elif isinstance(value, dict):
                return value.get("value", "")
            elif isinstance(value, str):
                return value
    return ""


def strip_html(html: str) -> str:
    """Basic HTML to text conversion."""
    # Remove HTML tags
    text = re.sub(r"<[^>]+>", "", html)
    # Decode common entities
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " ")
    # Collapse whitespace
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r" {2,}", " ", text)
    return text.strip()


def _proxy_in_use() -> bool:
    """True if the proxy stage actually has a proxy behind it.

    2026-12-12: the proxy from config (netproxy) counts first. The environment
    counts only when it names a proxy: under the launcher's no_proxy='*',
    getproxies() is {'no': '*'} -- non-empty, but it names no proxy.
    """
    if netproxy.proxy_url():
        return True
    return any(key.lower() != "no" and value
               for key, value in urllib.request.getproxies().items())


def _direct_opener(ssl_ctx):
    """Opener that bypasses ALL proxies (env vars + macOS system config).

    2026-11-02 SSL storm: Clash wrote its 7897 into the macOS system proxy;
    urllib.getproxies() picks that up even with env vars unset, and mihomo's
    foreign-node routing died -> 116/117 feeds failed with SSL
    UNEXPECTED_EOF_WHILE_READING. An empty proxies dict removes every
    proxy_open handler, so nothing consults env vars or macOS system config.
    Config-gated (network.allow_direct_fallback), logged and counted in stats
    -- never a silent bypass (R2/R10).

    2026-11-03 regression fix (bf183be): None values are NOT "skip scheme" --
    ProxyHandler registers one proxy_open handler per dict key, and
    _parse_proxy(None) crashes with "expected string or bytes-like object",
    killing every rescue attempt before it reached the network (Direct
    rescue stayed 0). Empty dict via a named variable = true direct path.
    """
    no_proxies = {}
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(no_proxies),
        urllib.request.HTTPSHandler(context=ssl_ctx),
    )


def fetch_feed(feed_config: dict, existing_hashes: set, raw_dir: Path, dry_run: bool = False,
               allow_direct_fallback: bool = False, fetch_order: str = "proxy_first") -> dict:
    """Fetch and process a single feed."""
    name = feed_config["name"]
    url = feed_config["url"]
    category = feed_config.get("category", "general")
    priority = feed_config.get("priority", "medium")
    # 新源首接入只取近期内容：历史库存全量入库会爆摄入 LLM 预算（2026-09-09，78 新源启用）
    max_entry_age_days = int(feed_config.get("max_entry_age_days", 30))

    stats = {"name": name, "new": 0, "existing": 0, "skipped_stale": 0, "skipped_undated": 0, "errors": [], "direct_fallback": False, "direct_first": False}

    max_retries = 3
    retry_delay = 2  # seconds
    feed = None
    last_error = None  # connection-class error from the proxy attempts
    timeout_secs = _timeout  # module-level, set from CLI

    headers = {
        "User-Agent": "CognitiveFlywheel/1.0 (+https://github.com/cognitive-flywheel)",
        "Accept": "application/rss+xml, application/atom+xml, text/xml, application/xml, */*;q=0.1",
    }

    # Build SSL contexts: first try verified, then fallback to unverified
    ssl_contexts = [ssl.create_default_context()]
    # Only add unverified context as fallback
    try:
        ctx_unverified = ssl.create_default_context()
        ctx_unverified.check_hostname = False
        ctx_unverified.verify_mode = ssl.CERT_NONE
        ssl_contexts.append(ctx_unverified)
    except Exception:
        pass

    # Direct-first mode (network.fetch_order): try the direct opener BEFORE the
    # proxy retry loop. Since 10-31 the proxy's foreign routing has been dead
    # for most Western feeds (SSL EOF x3 attempts per feed per run); direct
    # works for essentially all of them from this network, so paying 3 proxy
    # attempts + retry sleeps per feed before touching direct is pure waste.
    if fetch_order == "direct_first":
        for ssl_ctx in ssl_contexts:
            try:
                request = urllib.request.Request(url, headers=headers)
                response = _direct_opener(ssl_ctx).open(request, timeout=timeout_secs)
                feed = feedparser.parse(response.read())
                stats["direct_first"] = True
                break
            except Exception:
                continue

    # The proxy stage. Since 2026-12-12 it goes through netproxy: the proxy is the
    # configured one. Before, a bare urlopen() read the environment -- and under
    # the launcher's no_proxy='*' that was a direct connection, so the feeds that
    # direct-first could not reach failed here too (44 resets on 2026-12-11).
    # Without a configured proxy this is still plain urlopen().
    #
    # Skip the proxy retry loop entirely when direct-first already succeeded.
    for attempt in range(1, (max_retries + 1) if feed is None else 1):
        ssl_ctx = ssl_contexts[min(attempt - 1, len(ssl_contexts) - 1)]
        try:
            request = urllib.request.Request(url, headers=headers)
            response = netproxy.open_url(request, timeout=timeout_secs, context=ssl_ctx)
            raw_data = response.read()
            feed = feedparser.parse(raw_data)
            break
        except HTTPError as e:
            # Don't retry 404s — feed is gone
            if e.code == 404:
                stats["errors"].append(f"Feed returned 404 (feed may be discontinued): {e}")
                return stats
            if attempt < max_retries:
                print(f"  ⚠ Attempt {attempt}/{max_retries} HTTP {e.code} for {name}. Retrying in {retry_delay}s...")
                time.sleep(retry_delay)
            else:
                stats["errors"].append(f"Failed after {max_retries} attempts: HTTP {e.code}")
                return stats
        except (IncompleteRead, ConnectionError, SocketTimeout, URLError, OSError) as e:
            if attempt < max_retries:
                print(f"  ⚠ Attempt {attempt}/{max_retries} failed for {name}: {e}. Retrying in {retry_delay}s...")
                time.sleep(retry_delay)
            else:
                last_error = e
                break  # fall through to the config-gated direct fallback below
        except netproxy.ProxyConfigError as e:
            # The configured proxy is unusable: a config defect, not a flaky
            # feed. No retry, and above all no silent direct attempt (R7).
            stats["errors"].append(f"Proxy config error: {e}")
            return stats
        except Exception as e:
            stats["errors"].append(f"Unexpected error: {e}")
            return stats

    # 2026-11-02 代理故障兜底：env/系统代理全断（116/117 SSL EOF）时按配置回退直连。
    # 仅对连接类错误生效；HTTP 4xx/5xx 说明服务端已应答，直连无益。
    if feed is None:
        if (allow_direct_fallback and last_error is not None
                and not isinstance(last_error, HTTPError) and _proxy_in_use()):
            for ssl_ctx in ssl_contexts:
                try:
                    request = urllib.request.Request(url, headers=headers)
                    response = _direct_opener(ssl_ctx).open(request, timeout=timeout_secs)
                    feed = feedparser.parse(response.read())
                    stats["direct_fallback"] = True
                    print(f"  ↯ [{name}] proxy path failed -> direct fallback OK")
                    break
                except Exception as fb_err:
                    last_error = fb_err
                    continue
        if feed is None:
            if last_error is not None:
                stats["errors"].append(
                    f"Failed after {max_retries} attempts: {last_error} "
                    f"(unbounded feedparser fallback removed 2026-09-10: "
                    f"no-timeout fetch can hang the whole pipeline)")
            else:
                stats["errors"].append("No feed data retrieved")
            return stats

    # Log bozo warnings but don't skip feeds that still have entries
    if feed.bozo:
        print(f"  ⚠ Parse warning for {name}: {feed.bozo_exception}")
        if not feed.entries:
            stats["errors"].append(f"Parse error (no entries): {feed.bozo_exception}")
            return stats

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for entry in feed.entries:
        entry_url = getattr(entry, "link", None)
        if not entry_url:
            continue

        h = url_hash(entry_url)

        with _write_lock:
            if h in existing_hashes:
                stats["existing"] += 1
                dup = True
            else:
                existing_hashes.add(h)  # 预约，防并发重复
                dup = False
        if dup:
            continue

        title = getattr(entry, "title", "Untitled")
        published = getattr(entry, "published", "")
        # Extract the entry's own date. Undated entries must NOT inherit the
        # fetch date — archive feeds (e.g. PG essays from 2005, aaronsw feed)
        # would pass every freshness gate and pollute the digest
        # (2026-09-10 incident: "The Venture Capital Squeeze" → Top 1).
        date_str = None
        published_parsed = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
        if published_parsed:
            try:
                date_str = time.strftime("%Y-%m-%d", published_parsed)
            except Exception:
                date_str = None
        if date_str is None and isinstance(published, str) and len(published) >= 10:
            candidate = published[:10]
            try:
                datetime.strptime(candidate, "%Y-%m-%d")
                date_str = candidate
            except ValueError:
                date_str = None
        if date_str is None:
            stats["skipped_undated"] += 1
            continue

        # Skip stale entries: newly enabled feeds carry years of backlog, and
        # ingesting all of it would blow the LLM budget (2026-09-09: 78 new
        # sources onboarding, approved budget 3-4x — not 50x).
        try:
            entry_date = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            entry_date = None
        if entry_date is not None:
            age_days = (datetime.now(timezone.utc) - entry_date.replace(tzinfo=timezone.utc)).days
            if age_days > max_entry_age_days:
                stats["skipped_stale"] += 1
                continue

        content = extract_content(entry)
        text_content = strip_html(content) if content else title

        slug = slugify(title)
        filename = f"{date_str}-{slug}.md"

        if dry_run:
            print(f"  [NEW] {title}")
            print(f"        {entry_url}")
            stats["new"] += 1
        else:
            with _write_lock:
                filepath = raw_dir / filename
                # Avoid overwriting
                counter = 1
                while filepath.exists():
                    filepath = raw_dir / f"{date_str}-{slug}-{counter}.md"
                    counter += 1

                md_content = f"""---
source: {name}
url: {entry_url}
url_hash: {h}
date: {date_str}
fetched: {today}
category: {category}
priority: {priority}
---

# {title}

{text_content}
"""
                filepath.write_text(md_content, encoding="utf-8")
                stats["new"] += 1

    return stats


def main():
    parser = argparse.ArgumentParser(description="Fetch RSS feeds for Cognitive Flywheel")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be fetched without saving")
    parser.add_argument("--feed", type=str, help="Only fetch a specific feed by name (case-insensitive substring match)")
    parser.add_argument("--config", type=str, default=None, help="Path to config file")
    parser.add_argument("--raw-dir", type=str, default=None, help="Path to raw/rss directory")
    parser.add_argument("--timeout", type=int, default=30, help="HTTP timeout per request in seconds (default: 30)")
    parser.add_argument("--workers", type=int, default=8, help="并发抓取线程数 (default: 8)")
    args = parser.parse_args()

    # Resolve paths relative to script location
    script_dir = Path(__file__).resolve().parent
    project_dir = script_dir.parent

    config_path = Path(args.config) if args.config else project_dir / "config" / "rss-feeds.yml"
    raw_dir = Path(args.raw_dir) if args.raw_dir else project_dir / "raw" / "rss"

    if not config_path.exists():
        print(f"Error: Config file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    config = load_config(str(config_path))
    feeds = config.get("feeds", [])

    # 2026-11-02: config-gated direct fallback when the proxy path is dead
    allow_direct = bool(config.get("network", {}).get("allow_direct_fallback", False))
    # 2026-11-19: direct-first fetch order (proxy foreign routing unreliable)
    fetch_order = str(config.get("network", {}).get("fetch_order", "proxy_first"))

    if not feeds:
        print("No feeds found in config.", file=sys.stderr)
        sys.exit(1)

    # Filter by name if --feed specified
    if args.feed:
        feeds = [f for f in feeds if args.feed.lower() in f["name"].lower()]
        if not feeds:
            print(f"No feeds matching '{args.feed}' found.", file=sys.stderr)
            sys.exit(1)

    global _timeout
    _timeout = args.timeout

    raw_dir.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        print("=== DRY RUN ===\n")

    existing_hashes = get_existing_hashes(raw_dir)
    print(f"Found {len(existing_hashes)} existing articles in {raw_dir}\n")

    total_feeds = len(feeds)
    total_new = 0
    total_existing = 0
    total_errors = 0
    total_rescued = 0
    results = []
    print_lock = threading.Lock()

    def _run_one(feed_config):
        return fetch_feed(feed_config, existing_hashes, raw_dir, dry_run=args.dry_run,
                          allow_direct_fallback=allow_direct, fetch_order=fetch_order)

    max_workers = max(1, min(args.workers, total_feeds))
    print(f"Fetching {total_feeds} feeds with {max_workers} workers...")

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_run_one, fc): fc for fc in feeds}
        for fut in as_completed(futures):
            fc = futures[fut]
            try:
                stats = fut.result()
            except Exception as e:
                with print_lock:
                    print(f"  💥 [{fc['name']}] {type(e).__name__}: {e}")
                    total_errors += 1
                continue
            results.append(stats)
            with print_lock:
                print(f"[{fc['name']}] → {stats['new']} new, {stats['existing']} existing, {stats['skipped_undated']} undated-skip")
                for err in stats.get("errors", []):
                    print(f"  ⚠ {err}")
                    total_errors += 1

    for stats in results:
        total_new += stats["new"]
        total_existing += stats["existing"]
        if stats.get("direct_fallback"):
            total_rescued += 1

    print(f"\n{'='*40}")
    print(f"Feeds checked: {total_feeds}")
    print(f"New articles:  {total_new}")
    print(f"Already known: {total_existing}")
    print(f"Errors:        {total_errors}")
    print(f"Direct rescue: {total_rescued}")

    if args.dry_run:
        print(f"\n(Dry run - no files written)")


if __name__ == "__main__":
    main()
