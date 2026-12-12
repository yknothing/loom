"""Shared fixtures for Cognitive Flywheel tests."""

import os
import sys
import pytest
from pathlib import Path

# Add scripts dir to path so we can import modules
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


@pytest.fixture(autouse=True)
def _isolate_review_queue(tmp_path, monkeypatch):
    """Prevent tests from writing to the real data/review-queue.json."""
    from ingest import review_queue
    monkeypatch.setattr(review_queue, "REVIEW_QUEUE_PATH",
                        tmp_path / "review-queue.json")


@pytest.fixture
def tmp_wiki(tmp_path):
    """Create a temporary wiki directory structure."""
    wiki = tmp_path / "wiki"
    for subdir in ("ideas", "people", "mental-models", "projects", "daily", "code"):
        (wiki / subdir).mkdir(parents=True, exist_ok=True)
    (wiki / "index.md").write_text("# Index\n")
    (wiki / "log.md").write_text("# Log\n")
    return wiki


@pytest.fixture
def tmp_raw(tmp_path):
    """Create a temporary raw directory."""
    raw = tmp_path / "raw"
    for subdir in ("rss", "papers", "web", "code", "journal"):
        (raw / subdir).mkdir(parents=True, exist_ok=True)
    return raw


@pytest.fixture
def sample_rss_page(tmp_raw):
    """Create a sample raw RSS file."""
    content = """---
source: Test Feed
url: https://example.com/article-1
url_hash: abc123def456
date: 2026-05-30
fetched: 2026-05-30
category: general
priority: medium
---

# Test Article Title

This is the first paragraph about interesting things.
It mentions machine learning and neural networks.

Some more content about AI safety and alignment.
"""
    f = tmp_raw / "rss" / "2026-05-30-test-article.md"
    f.write_text(content)
    return f


@pytest.fixture
def sample_wiki_pages(tmp_wiki):
    """Create a few sample wiki pages."""
    pages = {
        "ideas/test-idea": {
            "meta": {"title": "Test Idea", "created": "2026-05-01", "updated": "2026-05-30"},
            "body": "# Test Idea\n\nA test idea page.\n\nSee also [[ideas/another-idea]]."
        },
        "ideas/another-idea": {
            "meta": {"title": "Another Idea", "created": "2026-05-15", "updated": "2026-05-30"},
            "body": "# Another Idea\n\nAnother page.\n\nRelated: [[ideas/test-idea]]."
        },
        "people/john-doe": {
            "meta": {"name": "John Doe", "updated": "2026-05-20"},
            "body": "## Profile\n\nA researcher.\n\n- [[ideas/test-idea]]"
        },
    }
    for rel, data in pages.items():
        path = tmp_wiki / f"{rel}.md"
        lines = ["---"]
        for k, v in data["meta"].items():
            lines.append(f"{k}: {v}")
        lines.append("---")
        lines.append("")
        lines.append(data["body"])
        path.write_text("\n".join(lines))
    return pages


# ── Production-path isolation (autouse, applies to every test) ──────────
# Incident class 2026-12-03: notify went ready (real bot token in config) and a
# test exercising run_pipeline sent a REAL Telegram message to the owner's chat;
# test runs also polluted the production logs dir (stub e2e artifacts, pipeline
# logs) and rewrote digest-state.json via the inline-digest subprocess, which
# reads real config no matter what the test monkeypatches.
#
# Therefore every test gets:
#   1. env LOOM_LOG_DIR / LOOM_DATA_DIR → scratch dirs. Subprocess children
#      (inline digest script, notify, CLI) inherit them, so config-driven paths
#      resolve inside tmp even there. Production never sets these env vars.
#   2. pipeline_runner LOG_DIR / PIPELINE_LOG → scratch (in-process writers;
#      per-test fixtures may override further).
#   3. urllib.request.urlopen and OpenerDirector.open (the build_opener path)
#      forbidden. Tests that need HTTP stub it inside
#      their own context (inner patch wins); anything else fails loudly here
#      instead of reaching production.

@pytest.fixture(autouse=True)
def _isolate_production_paths(tmp_path, monkeypatch):
    scratch = tmp_path / "prod-scratch"
    (scratch / "logs").mkdir(parents=True)
    (scratch / "data").mkdir()
    monkeypatch.setenv("LOOM_LOG_DIR", str(scratch / "logs"))
    monkeypatch.setenv("LOOM_DATA_DIR", str(scratch / "data"))
    try:
        import pipeline_runner as pr
    except Exception:
        pr = None
    if pr is not None:
        monkeypatch.setattr(pr, "LOG_DIR", scratch / "logs", raising=False)
        monkeypatch.setattr(pr, "PIPELINE_LOG", scratch / "logs" / "pipeline.log", raising=False)
    import urllib.request as _ur

    def _forbidden(req, *args, **kwargs):
        raise AssertionError("test attempted a real network call (urlopen); stub it inside the test")

    monkeypatch.setattr(_ur, "urlopen", _forbidden)

    # 2026-12-11: build_opener(...).open is a second urllib entry point and was
    # not covered by the urlopen seal (notify proxy path, rss-fetch). Seal it the
    # same way so a config-isolation slip fails loudly instead of reaching the
    # network. Same rule: a test that needs HTTP stubs it in its own context.
    def _forbidden_open(self, fullurl, data=None, timeout=None):
        raise AssertionError(
            "test attempted a real network call (opener.open); stub it inside the test")

    monkeypatch.setattr(_ur.OpenerDirector, "open", _forbidden_open)

    # 2026-12-12: the outbound proxy is machine config (network.proxy_url, read
    # through netproxy). Tests start with NO configured proxy; a test that needs
    # one sets it itself (the inner patch wins), so a developer's real proxy can
    # never route a test's requests.
    try:
        import netproxy as _np
    except ImportError:
        _np = None
    if _np is not None:
        monkeypatch.setattr(_np, "_load_network_config", lambda: {}, raising=False)
