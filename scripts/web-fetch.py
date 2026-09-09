#!/usr/bin/env python3
"""web-fetch.py — 无 RSS 源的网页监测通道（检索抓取）。

定时抓取 config/web-feeds.yml 里的页面，提取新内容链接（可选 include
正则过滤），新条目写入 raw/web/（与 rss-fetch 相同的 frontmatter），
进入正常摄入流程。随每日 pipeline 低频触发（≤2 次/天），不对站点造成
压力。状态存 data/web-fetch-state.json，按源去重——导航链接首次运行
即入基线，之后只有新内容才告警。

设计（2026-09-09，Bruce）：无 feed 的站点用"页面链接监测"代替 RSS；
这是"引文式发掘"机制的配套能力。
"""
import argparse
import importlib
import json
import re
import sys
from pathlib import Path

import urllib.request
import urllib.parse

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from ingest.config import data_dir, raw_dir  # noqa: E402

_rss = importlib.import_module("rss-fetch")
url_hash = _rss.url_hash
slugify = _rss.slugify
strip_html = _rss.strip_html

_UA = "Mozilla/5.0 (CognitiveFlywheel web-watch)"


def _fetch(url: str, timeout: int = 20):
    """Fetch a URL. Returns (status, text). Non-2xx/exceptions → (0, reason)."""
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(500000).decode("utf-8", errors="ignore")
    except Exception as e:  # noqa: BLE001 — callers handle errors per watch
        return 0, f"{type(e).__name__}: {e}"


def extract_links(html: str, base_url: str, include: str = None) -> list:
    """Extract (absolute_url, anchor_text) pairs from a page.

    - relative hrefs resolved against base_url
    - mailto/#fragment/javascript skipped
    - include regex (on URL) filters when provided
    - anchor text stripped and collapsed; <4 chars skipped
    """
    out = []
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
        href, text = m.group(1), m.group(2)
        if href.startswith(("mailto:", "#", "javascript:")):
            continue
        url = urllib.parse.urljoin(base_url, href)
        if not url.startswith("http"):
            continue
        if include and not re.search(include, url):
            continue
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 4:
            continue
        out.append((url, text))
    return out


def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — missing/corrupt state rebuilds from scratch
        return {}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def _today() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")


def process_watch(watch: dict, raw_web: Path, state_path: Path, dry_run: bool = False) -> int:
    """Run one watch: detect new links, write raw entries. Returns new count.

    State holds known url_hashes per watch; nav links baseline on first run
    and never re-alert. dry_run prints candidates without writing anything.
    """
    name = watch["name"]
    first_run = not state_path.exists()
    state = _load_state(state_path)
    entry = state.setdefault(name, {"urls": {}})
    known = entry.setdefault("urls", {})

    new_items = []
    for page_url in watch.get("pages", []):
        st, html = _fetch(page_url)
        if st != 200:
            print(f"  ⚠ [{name}] page fetch {st}: {page_url}")
            continue
        for url, text in extract_links(html, page_url, watch.get("link_include")):
            h = url_hash(url)
            if h in known:
                continue
            known[h] = {"url": url, "title": text}
            new_items.append((url, text, h))

    if first_run and not dry_run:
        # 首次运行 = 建基线：现有链接全部登记为已知，不产生条目
        _save_state(state_path, state)
        print(f"[{name}] baseline: {len(known)} links registered")
        return 0

    if dry_run:
        for url, text, h in new_items:
            print(f"  [NEW] {text} | {url}")
        return len(new_items)

    written = 0
    today = _today()
    for url, text, h in new_items:
        slug = slugify(text)[:80] or h
        body = ""
        if watch.get("fetch_content", True):
            st2, page_html = _fetch(url)
            if st2 == 200:
                body = strip_html(page_html)[:2000]
        fp = raw_web / f"{today}-{slug}.md"
        counter = 1
        while fp.exists():
            fp = raw_web / f"{today}-{slug}-{counter}.md"
            counter += 1
        md = (
            f"---\nsource: {name}\nurl: {url}\nurl_hash: {h}\n"
            f"date: {today}\nfetched: {_now()}\n"
            f"category: {watch.get('category', 'general')}\n"
            f"priority: {watch.get('priority', 'medium')}\n"
            f"---\n\n# {text}\n\n{body or url}\n"
        )
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(md, encoding="utf-8")
        written += 1

    _save_state(state_path, state)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description="无 RSS 源网页监测抓取（检索抓取通道）")
    parser.add_argument("--dry-run", action="store_true", help="只打印候选，不写文件/不更新状态")
    parser.add_argument("--watch", default=None, help="只运行指定 name 的 watch")
    parser.add_argument("--config", default=str(SCRIPTS_DIR.parent / "config" / "web-feeds.yml"))
    parser.add_argument("--state", default=str(data_dir() / "web-fetch-state.json"))
    parser.add_argument("--raw-dir", default=None, help="覆盖 raw 输出目录（默认 <raw_dir>/web）")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"no web-feeds config: {cfg_path}")
        return
    cfg = yaml.safe_load(open(cfg_path, encoding="utf-8")) or {}
    watches = cfg.get("web_watches", [])
    if args.watch:
        watches = [w for w in watches if w.get("name") == args.watch]
    if not watches:
        print("no web watches configured")
        return

    raw_web = Path(args.raw_dir) if args.raw_dir else raw_dir() / "web"
    total = 0
    for watch in watches:
        try:
            n = process_watch(watch, raw_web, Path(args.state), dry_run=args.dry_run)
            print(f"[{watch.get('name')}] new: {n}")
            total += n
        except Exception as e:  # noqa: BLE001 — 单源失败不影响其他 watch
            print(f"  ⚠ [{watch.get('name')}] watch failed: {e}", file=sys.stderr)
    print(f"web-fetch done: {total} new")


if __name__ == "__main__":
    main()
