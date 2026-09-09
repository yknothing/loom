"""Tests for web-fetch.py — 无 RSS 源的网页监测通道（检索抓取）。

覆盖（2026-09-09，Bruce 提议的"引文式发掘"配套）：
- 链接提取：相对路径解析、include 正则过滤、mailto/#fragment 跳过
- 监测流：新链接写 raw 条目（与 rss-fetch 同 frontmatter）、状态去重、
  二次运行不重复、dry-run 不写任何东西
"""
from unittest.mock import MagicMock
from importlib import import_module
import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

web_fetch = import_module("web-fetch")

PAGE_HTML = """
<html><body>
<a href="https://arxiv.org/abs/2510.01171">Verbalized Sampling</a>
<a href="/research.html">Publications</a>
<a href="mailto:we.shi@northeastern.edu">email</a>
<a href="#top">top</a>
<a href="https://shepherd-agents.ai/">Shepherd</a>
</body></html>
"""
ITEM_HTML = "<html><body><p>Verbalized Sampling: a text-generation method.</p></body></html>"

WATCH = {
    "name": "Weiyan Shi",
    "pages": ["https://wyshi.github.io/"],
    "link_include": "arxiv\\.org",
    "category": "ai",
    "priority": "high",
    "fetch_content": True,
}


def _resp(body):
    r = MagicMock()
    r.status = 200
    r.read.return_value = body.encode("utf-8")
    r.__enter__.return_value = r  # web-fetch._fetch 用 with 打开响应
    return r


def _patch_urls(monkeypatch, mapping):
    def fake_urlopen(req, timeout=20):
        url = req.full_url
        return _resp(mapping.get(url, "<html></html>"))
    monkeypatch.setattr(web_fetch.urllib.request, "urlopen", fake_urlopen)


def test_extract_links_filters_and_resolves():
    links = web_fetch.extract_links(PAGE_HTML, "https://wyshi.github.io/", include="arxiv\\.org")
    assert links == [("https://arxiv.org/abs/2510.01171", "Verbalized Sampling")]


def test_mailto_and_fragment_skipped():
    links = web_fetch.extract_links(PAGE_HTML, "https://wyshi.github.io/", include=None)
    urls = [u for u, _ in links]
    assert "https://arxiv.org/abs/2510.01171" in urls
    assert all(not u.startswith("mailto:") for u in urls)
    assert all("#" not in u for u in urls)


def test_new_link_writes_raw_entry(tmp_path, monkeypatch):
    _patch_urls(monkeypatch, {
        "https://wyshi.github.io/": PAGE_HTML,
        "https://arxiv.org/abs/2510.01171": ITEM_HTML,
    })
    state_file = tmp_path / "state.json"
    state_file.write_text("{}", encoding="utf-8")
    raw_web = tmp_path / "web"
    new = web_fetch.process_watch(WATCH, raw_web, state_file, dry_run=False)
    assert new == 1
    files = list(raw_web.glob("*.md"))
    assert len(files) == 1
    content = files[0].read_text(encoding="utf-8")
    assert "source: Weiyan Shi" in content
    assert "url: https://arxiv.org/abs/2510.01171" in content
    assert "url_hash:" in content
    assert "priority: high" in content
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(state["Weiyan Shi"]["urls"]) == 1


def test_second_run_no_duplicates(tmp_path, monkeypatch):
    _patch_urls(monkeypatch, {
        "https://wyshi.github.io/": PAGE_HTML,
        "https://arxiv.org/abs/2510.01171": ITEM_HTML,
    })
    state_file = tmp_path / "state.json"
    state_file.write_text("{}", encoding="utf-8")
    raw_web = tmp_path / "web"
    web_fetch.process_watch(WATCH, raw_web, state_file)
    new = web_fetch.process_watch(WATCH, raw_web, state_file)
    assert new == 0
    assert len(list(raw_web.glob("*.md"))) == 1


def test_dry_run_writes_nothing(tmp_path, monkeypatch):
    _patch_urls(monkeypatch, {
        "https://wyshi.github.io/": PAGE_HTML,
        "https://arxiv.org/abs/2510.01171": ITEM_HTML,
    })
    state_file = tmp_path / "state.json"
    state_file.write_text("{}", encoding="utf-8")
    raw_web = tmp_path / "web"
    new = web_fetch.process_watch(WATCH, raw_web, state_file, dry_run=True)
    assert new == 1
    assert not raw_web.exists()


def test_first_run_registers_baseline(tmp_path, monkeypatch):
    """首次运行 = 建基线：登记现有链接，不产生条目（监测的是'变化'）。"""
    _patch_urls(monkeypatch, {
        "https://wyshi.github.io/": PAGE_HTML,
        "https://arxiv.org/abs/2510.01171": ITEM_HTML,
    })
    state_file = tmp_path / "state.json"
    raw_web = tmp_path / "web"
    new = web_fetch.process_watch(WATCH, raw_web, state_file, dry_run=False)
    assert new == 0 and not list(raw_web.glob("*.md")), "首跑只建基线"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(state["Weiyan Shi"]["urls"]) == 1, "基线登记 arxiv 链接"
