"""Tests for rss-fetch.py"""

import hashlib
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from importlib import import_module
rss_fetch = import_module("rss-fetch")


class TestSlugify:
    def test_basic(self):
        assert rss_fetch.slugify("Hello World") == "hello-world"

    def test_special_chars(self):
        assert rss_fetch.slugify("AI & Machine Learning!") == "ai-machine-learning"

    def test_multiple_spaces(self):
        assert rss_fetch.slugify("foo   bar   baz") == "foo-bar-baz"

    def test_underscores(self):
        assert rss_fetch.slugify("foo_bar_baz") == "foo-bar-baz"

    def test_leading_trailing_hyphens(self):
        assert rss_fetch.slugify("--hello--") == "hello"

    def test_long_title_truncated(self):
        long_title = "a" * 200
        result = rss_fetch.slugify(long_title)
        assert len(result) <= 80

    def test_empty(self):
        assert rss_fetch.slugify("") == ""

    def test_unicode(self):
        result = rss_fetch.slugify("café résumé")
        assert "caf" in result


class TestUrlHash:
    def test_deterministic(self):
        url = "https://example.com/article"
        assert rss_fetch.url_hash(url) == rss_fetch.url_hash(url)

    def test_different_urls(self):
        assert rss_fetch.url_hash("https://a.com") != rss_fetch.url_hash("https://b.com")

    def test_length(self):
        result = rss_fetch.url_hash("https://example.com")
        assert len(result) == 12

    def test_matches_sha256(self):
        url = "https://example.com"
        expected = hashlib.sha256(url.encode()).hexdigest()[:12]
        assert rss_fetch.url_hash(url) == expected


class TestGetExistingHashes:
    def test_empty_dir(self, tmp_path):
        result = rss_fetch.get_existing_hashes(tmp_path / "nonexistent")
        assert result == set()

    def test_reads_hashes(self, tmp_path):
        raw = tmp_path / "raw"
        raw.mkdir()
        content = "---\nurl_hash: abc123\n---\n\n# Test\n"
        (raw / "test.md").write_text(content)
        result = rss_fetch.get_existing_hashes(raw)
        assert "abc123" in result

    def test_no_frontmatter(self, tmp_path):
        raw = tmp_path
        (raw / "plain.md").write_text("Just plain text")
        result = rss_fetch.get_existing_hashes(raw)
        assert result == set()


class TestStripHtml:
    def test_basic_tags(self):
        assert rss_fetch.strip_html("<p>Hello</p>") == "Hello"

    def test_nested_tags(self):
        result = rss_fetch.strip_html("<div><p>Hello <b>World</b></p></div>")
        assert result == "Hello World"

    def test_entities(self):
        assert rss_fetch.strip_html("a &amp; b &lt; c") == "a & b < c"

    def test_quotes(self):
        assert rss_fetch.strip_html("&quot;hello&quot; &#39;world&#39;") == '"hello" \'world\''

    def test_nbsp(self):
        assert rss_fetch.strip_html("hello&nbsp;world") == "hello world"

    def test_collapses_whitespace(self):
        result = rss_fetch.strip_html("hello    world")
        assert result == "hello world"

    def test_collapses_newlines(self):
        result = rss_fetch.strip_html("hello\n\n\n\nworld")
        assert "\n\n\n" not in result


class TestFetchFeed:
    def _make_entry(self, title, url, published=None, content=""):
        from datetime import datetime, timezone, timedelta
        entry = MagicMock()
        entry.title = title
        entry.link = url
        entry.published = published or (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        entry.published_parsed = None
        entry.updated_parsed = None
        entry.content = [{"value": content}] if content else None
        entry.summary_detail = None
        entry.summary = content if not content else None
        return entry

    def _mock_feed_data(self, entries):
        """Build a serialized feed string that feedparser can parse."""
        feed = MagicMock()
        feed.entries = entries
        feed.bozo = False
        return feed

    def _mock_urlopen(self, feed_obj):
        """Mock urllib.request.urlopen to return dummy bytes that feedparser.parse() will process."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<rss/>"  # dummy bytes
        mock_urlopen = MagicMock(return_value=mock_resp)
        return mock_urlopen, feed_obj

    def test_new_article(self, tmp_path):
        raw = tmp_path / "raw"
        raw.mkdir()
        entry = self._make_entry("Test Article", "https://example.com/test", content="<p>Content here</p>")
        feed_obj = self._mock_feed_data([entry])

        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<dummy/>"
        with patch.object(rss_fetch.urllib.request, "urlopen", return_value=mock_resp), \
             patch.object(rss_fetch.feedparser, "parse", return_value=feed_obj):
            config = {"name": "TestFeed", "url": "https://feed.example.com/rss", "category": "tech"}
            stats = rss_fetch.fetch_feed(config, set(), raw)

        assert stats["new"] == 1
        assert stats["existing"] == 0
        files = list(raw.glob("*.md"))
        assert len(files) == 1

    def test_existing_article_skipped(self, tmp_path):
        raw = tmp_path / "raw"
        raw.mkdir()
        url = "https://example.com/test"
        h = rss_fetch.url_hash(url)
        entry = self._make_entry("Test Article", url)
        feed_obj = self._mock_feed_data([entry])

        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<dummy/>"
        with patch.object(rss_fetch.urllib.request, "urlopen", return_value=mock_resp), \
             patch.object(rss_fetch.feedparser, "parse", return_value=feed_obj):
            config = {"name": "TestFeed", "url": "https://feed.example.com/rss"}
            stats = rss_fetch.fetch_feed(config, {h}, raw)

        assert stats["new"] == 0
        assert stats["existing"] == 1

    def test_dry_run_no_files(self, tmp_path):
        raw = tmp_path / "raw"
        raw.mkdir()
        entry = self._make_entry("Test Article", "https://example.com/test")
        feed_obj = self._mock_feed_data([entry])

        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<dummy/>"
        with patch.object(rss_fetch.urllib.request, "urlopen", return_value=mock_resp), \
             patch.object(rss_fetch.feedparser, "parse", return_value=feed_obj):
            config = {"name": "TestFeed", "url": "https://feed.example.com/rss"}
            stats = rss_fetch.fetch_feed(config, set(), raw, dry_run=True)

        assert stats["new"] == 1
        assert list(raw.glob("*.md")) == []

    def test_filename_collision(self, tmp_path):
        from datetime import datetime, timezone, timedelta
        raw = tmp_path / "raw"
        raw.mkdir()
        recent = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        (raw / f"{recent}-test-article.md").write_text("---\n---\nExisting")

        entry = self._make_entry("Test Article", "https://example.com/test")
        import time
        entry.published_parsed = time.strptime(recent, "%Y-%m-%d")
        feed_obj = self._mock_feed_data([entry])

        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<dummy/>"
        with patch.object(rss_fetch.urllib.request, "urlopen", return_value=mock_resp), \
             patch.object(rss_fetch.feedparser, "parse", return_value=feed_obj):
            config = {"name": "TestFeed", "url": "https://feed.example.com/rss"}
            stats = rss_fetch.fetch_feed(config, set(), raw)

        assert stats["new"] == 1
        files = sorted(raw.glob("*.md"))
        assert len(files) == 2
        assert any("-1.md" in f.name for f in files)

    def test_feed_error(self, tmp_path):
        raw = tmp_path / "raw"
        raw.mkdir()
        feed_obj = MagicMock()
        feed_obj.bozo = True
        feed_obj.entries = []
        feed_obj.bozo_exception = "bad xml"

        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<dummy/>"
        with patch.object(rss_fetch.urllib.request, "urlopen", return_value=mock_resp), \
             patch.object(rss_fetch.feedparser, "parse", return_value=feed_obj):
            config = {"name": "TestFeed", "url": "https://feed.example.com/rss"}
            stats = rss_fetch.fetch_feed(config, set(), raw)

        assert len(stats["errors"]) > 0

    def test_retry_on_network_error(self, tmp_path):
        raw = tmp_path / "raw"
        raw.mkdir()
        # urlopen always raises
        with patch.object(rss_fetch.urllib.request, "urlopen", side_effect=ConnectionError("refused")):
            config = {"name": "TestFeed", "url": "https://feed.example.com/rss"}
            stats = rss_fetch.fetch_feed(config, set(), raw)

        assert len(stats["errors"]) > 0
        assert "3 attempts" in stats["errors"][0]


class TestSkipStaleEntries:
    """2026-09-09: 新源首接入只取近期内容——历史库存会爆摄入 LLM 预算。

    78 个新源启用后，OpenAI(486)/HF(860)/PG(219) 等源的历史库存若全部
    写入 raw/，摄入成本将远超批准的 3-4 倍。30 天新鲜度下限约束首接入。
    """

    def _feed(self, entries):
        feed = MagicMock()
        feed.entries = entries
        feed.bozo = False
        return feed

    def _entry(self, title, url, days_old=None):
        from datetime import datetime, timezone
        entry = MagicMock()
        entry.link = url
        entry.title = title
        entry.published = ""
        entry.summary = f"{title} body"
        entry.get = lambda k, d=None: {"title": title, "link": url, "summary": f"{title} body"}.get(k, d)
        if days_old is None:
            entry.published_parsed = None
        else:
            from datetime import datetime as dt, timedelta
            entry.published_parsed = (dt.now(timezone.utc) - timedelta(days=days_old)).timetuple()
        return entry

    def test_stale_skipped_fresh_kept(self, tmp_path):
        from datetime import timedelta
        raw = tmp_path / "raw"
        raw.mkdir()
        feed_obj = self._feed([
            self._entry("Fresh", "https://ex.com/fresh", days_old=2),
            self._entry("Stale", "https://ex.com/stale", days_old=90),
        ])
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<dummy/>"
        with patch.object(rss_fetch.urllib.request, "urlopen", return_value=mock_resp), \
             patch.object(rss_fetch.feedparser, "parse", return_value=feed_obj):
            config = {"name": "TestFeed", "url": "https://feed.example.com/rss"}
            stats = rss_fetch.fetch_feed(config, set(), raw)

        assert stats["new"] == 1
        assert stats["skipped_stale"] == 1
        files = list(raw.glob("*.md"))
        assert len(files) == 1
        assert "Fresh" in files[0].read_text(encoding="utf-8")

    def test_undated_entry_skipped(self, tmp_path):
        """无日期条目必须跳过——2026-09-10 PG 存档 feed 事故：抓取日回退让
        2005 老文盖上今天的章，直通 digest（vcsqueeze 冲到 Top 1）。"""
        raw = tmp_path / "raw"
        raw.mkdir()
        feed_obj = self._feed([self._entry("NoDate", "https://ex.com/x", days_old=None)])
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<dummy/>"
        with patch.object(rss_fetch.urllib.request, "urlopen", return_value=mock_resp), \
             patch.object(rss_fetch.feedparser, "parse", return_value=feed_obj):
            stats = rss_fetch.fetch_feed({"name": "T", "url": "https://feed.example.com/rss"}, set(), raw)

        assert stats["new"] == 0 and stats["skipped_undated"] == 1
        assert list(raw.glob("*.md")) == []

    def test_unparseable_date_string_skipped(self, tmp_path):
        """日期字符串不可解析（如 'November 2005'）同样按无日期跳过。"""
        raw = tmp_path / "raw"
        raw.mkdir()
        entry = self._entry("WeirdDate", "https://ex.com/w")
        entry.published = "November 2005"
        feed_obj = self._feed([entry])
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<dummy/>"
        with patch.object(rss_fetch.urllib.request, "urlopen", return_value=mock_resp), \
             patch.object(rss_fetch.feedparser, "parse", return_value=feed_obj):
            stats = rss_fetch.fetch_feed({"name": "T", "url": "https://feed.example.com/rss"}, set(), raw)

        assert stats["skipped_undated"] == 1 and stats["new"] == 0

    def test_per_feed_override_allows_backfill(self, tmp_path):
        from datetime import timedelta
        raw = tmp_path / "raw"
        raw.mkdir()
        feed_obj = self._feed([self._entry("Old", "https://ex.com/old", days_old=90)])
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<dummy/>"
        with patch.object(rss_fetch.urllib.request, "urlopen", return_value=mock_resp), \
             patch.object(rss_fetch.feedparser, "parse", return_value=feed_obj):
            config = {"name": "T", "url": "https://feed.example.com/rss", "max_entry_age_days": 365}
            stats = rss_fetch.fetch_feed(config, set(), raw)

        assert stats["new"] == 1, "max_entry_age_days 覆盖允许按源回填"


class TestConcurrentFetch:
    """2026-09-10: 118 源扩容后串行抓取超 300s 被杀——并发架构回归。"""

    def _mock_feed_data(self, entries):
        feed = MagicMock()
        feed.entries = entries
        feed.bozo = False
        return feed

    def test_pool_processes_all_feeds(self, tmp_path):
        from concurrent.futures import ThreadPoolExecutor
        raw = tmp_path / "raw"
        raw.mkdir()
        feeds = [{"name": f"F{i}", "url": f"https://ex{i}.com/rss",
                  "category": "tech", "priority": "medium"} for i in range(6)]
        from datetime import datetime, timezone
        recent = datetime.now(timezone.utc).timetuple()
        entries = [MagicMock(link=f"https://ex.com/p{i}", title=f"T{i}",
                             published="", published_parsed=recent,
                             summary=f"body {i}") for i in range(6)]
        feed_objs = [self._mock_feed_data(entries[i*2:i*2+2]) for i in range(3)]

        def fake_urlopen(req, timeout=None, context=None):
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = b"<rss/>"
            return resp
        with patch.object(rss_fetch.urllib.request, "urlopen", side_effect=fake_urlopen), \
             patch.object(rss_fetch.feedparser, "parse", side_effect=feed_objs):
            stats_list = []
            with ThreadPoolExecutor(max_workers=6) as ex:
                futs = [ex.submit(rss_fetch.fetch_feed, fc, set(), raw) for fc in feeds]
                for fut in futs:
                    stats_list.append(fut.result())
        assert sum(s["new"] for s in stats_list) == 6
        assert len(list(raw.glob("*.md"))) == 6


class TestDirectFallback:
    """2026-11-02 SSL storm: config-gated direct rescue when the proxy path dies.

    Semantics: fallback ONLY for connection-class errors, ONLY when enabled,
    ONLY when a proxy was actually in play; never for HTTP 4xx (server
    answered - direct will not help).
    """

    def _ssl_eof(self):
        import ssl
        import urllib.error
        return urllib.error.URLError(
            OSError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred"))

    def test_rescues_when_proxy_dead(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rss_fetch, "_proxy_in_use", lambda: True)
        monkeypatch.setattr(rss_fetch.time, "sleep", lambda s: None)
        monkeypatch.setattr(rss_fetch.urllib.request, "urlopen",
                            MagicMock(side_effect=self._ssl_eof()))
        resp = MagicMock(); resp.read.return_value = b"<rss><channel/></rss>"
        opener = MagicMock(); opener.open.return_value = resp
        direct = MagicMock(return_value=opener)
        monkeypatch.setattr(rss_fetch, "_direct_opener", direct)
        stats = rss_fetch.fetch_feed(
            {"name": "T", "url": "https://example.com/feed"}, set(),
            tmp_path, dry_run=True, allow_direct_fallback=True)
        assert stats["direct_fallback"] is True
        assert stats["errors"] == []
        assert direct.call_count == 1

    def test_no_rescue_when_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rss_fetch, "_proxy_in_use", lambda: True)
        monkeypatch.setattr(rss_fetch.time, "sleep", lambda s: None)
        monkeypatch.setattr(rss_fetch.urllib.request, "urlopen",
                            MagicMock(side_effect=self._ssl_eof()))
        direct = MagicMock()
        monkeypatch.setattr(rss_fetch, "_direct_opener", direct)
        stats = rss_fetch.fetch_feed(
            {"name": "T", "url": "https://example.com/feed"}, set(),
            tmp_path, dry_run=True, allow_direct_fallback=False)
        assert stats["direct_fallback"] is False
        assert direct.call_count == 0
        assert any("Failed after" in e for e in stats["errors"])

    def test_no_rescue_without_proxy(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rss_fetch, "_proxy_in_use", lambda: False)
        monkeypatch.setattr(rss_fetch.time, "sleep", lambda s: None)
        monkeypatch.setattr(rss_fetch.urllib.request, "urlopen",
                            MagicMock(side_effect=self._ssl_eof()))
        direct = MagicMock()
        monkeypatch.setattr(rss_fetch, "_direct_opener", direct)
        stats = rss_fetch.fetch_feed(
            {"name": "T", "url": "https://example.com/feed"}, set(),
            tmp_path, dry_run=True, allow_direct_fallback=True)
        assert stats["direct_fallback"] is False
        assert direct.call_count == 0

    def test_http_403_no_rescue(self, tmp_path, monkeypatch):
        import urllib.error
        monkeypatch.setattr(rss_fetch, "_proxy_in_use", lambda: True)
        monkeypatch.setattr(rss_fetch.time, "sleep", lambda s: None)
        monkeypatch.setattr(
            rss_fetch.urllib.request, "urlopen",
            MagicMock(side_effect=urllib.error.HTTPError(
                "https://example.com/feed", 403, "Forbidden", None, None)))
        direct = MagicMock()
        monkeypatch.setattr(rss_fetch, "_direct_opener", direct)
        stats = rss_fetch.fetch_feed(
            {"name": "T", "url": "https://example.com/feed"}, set(),
            tmp_path, dry_run=True, allow_direct_fallback=True)
        assert stats["direct_fallback"] is False
        assert direct.call_count == 0
