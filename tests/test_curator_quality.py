"""
test_curator_quality.py — Semantic tests for curator quality & freshness.

These tests verify CORRECTNESS, not just existence. Every test encodes a
specific invariant that, if violated, would produce a visible quality
regression for the end user (stale content, missing formatting, etc.).

Scope:
  1. Recency decay — exact weight values for 30-day half-life
  2. pub_date filter — old articles excluded from SQL coarse filter
  3. Freshness invariant — old article newly ingested ≠ in digest
  4. No silent fallback — since-last with 0 new articles does NOT
     surface old content
  5. Format preservation — blank lines between entries, source attribution
  6. Degradation visibility — ⚠️ banner when LLM unavailable
  7. End-to-end freshness — the actual 2026-06-18 incident scenario

Author: CEO Agent (in response to 2026-06-18 stale-content incident)
"""

import json
import sys
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from ingest.task_queue import TaskQueue
import curator


@pytest.fixture(autouse=True)
def _editorial_review_autopass(monkeypatch):
    """Default: editorial review auto-PASSes so each test isolates its own concern.

    TestEditorialReview overrides this with its own patches.
    """
    monkeypatch.setattr(curator, "_editorial_review_call", lambda *a, **k: {
        "verdict": "PASS", "violations": [], "revision_instructions": ""})


# ═══════════════════════════════════════════════════════════
# FIXTURES
# ═══════════════════════════════════════════════════════════

@pytest.fixture
def tmp_env(tmp_path, monkeypatch):
    """Isolated DB + state file for curator tests."""
    db_path = tmp_path / "data" / "task-queue.db"
    state_path = tmp_path / "data" / "digest-state.json"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Initialize DB schema
    queue = TaskQueue(str(db_path))
    queue.close()

    monkeypatch.setattr(curator, "DB_PATH", db_path)
    monkeypatch.setattr(curator, "DIGEST_STATE_PATH", state_path)
    return {"db": db_path, "state": state_path, "root": tmp_path}


def _insert_article(
    db_path, filepath, completed_at, *,
    title_en="Test Article",
    title_zh=None,
    summary_zh="A sufficiently detailed summary of the article for testing purposes.",
    category="ai",
    quality_score=0.7,
    overall_score=None,
    tags=None,
    key_insights=None,
    info_density=None,
    analytical_depth=None,
    uniqueness=None,
    novelty=None,
    timeliness=None,
):
    """Insert a completed task with result into the test DB."""
    queue = TaskQueue(str(db_path))
    conn = queue._conn

    conn.execute(
        "INSERT INTO ingest_tasks (filepath, status, completed_at) VALUES (?, 'done', ?)",
        (filepath, completed_at),
    )
    task_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    conn.execute(
        """INSERT INTO ingest_results
           (task_id, raw_filepath, title_en, title_zh, summary_zh,
            category, tags, key_insights, sentiment, quality_score,
            overall_score, info_density, analytical_depth, uniqueness,
            novelty, timeliness,
            related_topics, people, orgs, raw_llm_response)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            task_id, filepath, title_en, title_zh or f"中文:{title_en}",
            summary_zh, category,
            json.dumps(tags or ["tech"]),
            json.dumps(key_insights or ["A key insight about the topic"]),
            "neutral",
            quality_score,
            overall_score,
            info_density, analytical_depth, uniqueness, novelty, timeliness,
            json.dumps([]), json.dumps([]), json.dumps([]), "",
        ),
    )
    conn.commit()
    queue.close()
    return task_id


# ═══════════════════════════════════════════════════════════
# 1. RECENCY DECAY — EXACT VALUES
# ═══════════════════════════════════════════════════════════

class TestRecencyDecay:
    """Verify _recency_weight produces mathematically correct values.

    The half-life MUST be 7 days (changed from 30 on 2026-06-19).
    Daily digests need aggressive recency; 30-day half-life lets week-old
    articles dominate. 7 days = 0.5 at a week, ~0.25 at two weeks.
    """

    def test_half_life_is_7_days(self):
        """The default half-life parameter must be exactly 7."""
        import inspect
        sig = inspect.signature(curator._recency_weight)
        assert sig.parameters["half_life_days"].default == 7, (
            "half_life_days default must be 7 for daily digests. "
            "Longer values surface stale articles."
        )

    def test_today_weight_is_1(self):
        """Article published today has full weight."""
        # Decay date basis is the pipeline TZ (Asia/Singapore), same as
        # _pub_date_from_filepath — not host-local date.today().
        w = curator._recency_weight(curator.TZ.today())
        assert w == pytest.approx(1.0, abs=0.001)

    def test_7_days_half(self):
        """Article 7 days old has weight ≈ 0.5 (half-life definition)."""
        old = curator.TZ.today() - timedelta(days=7)
        w = curator._recency_weight(old)
        assert w == pytest.approx(0.5, abs=0.02)

    def test_14_days_quarter(self):
        """Article 14 days old has weight ≈ 0.25."""
        old = date.today() - timedelta(days=14)
        w = curator._recency_weight(old)
        assert w == pytest.approx(0.25, abs=0.03)

    def test_30_days_near_zero(self):
        """Article 30 days old has weight < 0.06 (effectively excluded)."""
        old = date.today() - timedelta(days=30)
        w = curator._recency_weight(old)
        assert w < 0.06, (
            f"30-day-old article has weight {w:.3f}, expected < 0.06. "
            "If half-life reverted to 30, this would be 0.5 — a regression."
        )

    def test_none_date_returns_1(self):
        """Unknown pub_date defaults to full weight (defensive)."""
        assert curator._recency_weight(None) == 1.0

    def test_future_date_returns_1(self):
        """Future-dated article gets full weight."""
        future = date.today() + timedelta(days=5)
        assert curator._recency_weight(future) == 1.0


# ═══════════════════════════════════════════════════════════
# 2. PUB_DATE FILTER — SQL CORRECTNESS
# ═══════════════════════════════════════════════════════════

class TestPubDateFilter:
    """Verify _pub_date_filter generates correct SQL that excludes old articles."""

    def test_generates_valid_sql_fragment(self):
        """The filter must produce a SQL string with date() comparison."""
        sql = curator._pub_date_filter(14)
        assert "date(" in sql
        # Uses padded window (days + 4) for ingest lag tolerance
        assert "-18 days" in sql
        assert "filepath" in sql

    def test_sql_executes_without_error(self, tmp_env):
        """The generated SQL must be valid SQLite syntax."""
        db = tmp_env["db"]
        queue = TaskQueue(str(db))
        conn = queue._conn

        # Insert a recent article
        today = date.today()
        _insert_article(db, f"raw/rss/{today.isoformat()}-fresh.md",
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

        # Execute the filter SQL directly
        sql = curator._pub_date_filter(14)
        result = conn.execute(
            f"SELECT COUNT(*) FROM ingest_tasks t WHERE {sql}"
        ).fetchone()[0]
        queue.close()
        assert result >= 1, "Fresh article should pass pub_date filter"


# ═══════════════════════════════════════════════════════════
# 3. FRESHNESS INVARIANT — OLD ARTICLE NEWLY INGESTED ≠ IN DIGEST
# ═══════════════════════════════════════════════════════════

class TestFreshnessInvariant:
    """The core invariant: an old article that was recently ingested
    must NOT appear in a digest that claims to cover recent content.

    This is the exact scenario that caused the 2026-06-18 incident:
    an article published 2025-12-09 was ingested 2026-06-05 and
    appeared in the daily digest because completed_at (ingest time)
    was used instead of pub_date.
    """

    def test_old_article_ingested_today_excluded_from_since_last(self, tmp_env):
        """Article published 6 months ago, ingested today → NOT in since-last digest."""
        db = tmp_env["db"]
        state = tmp_env["state"]

        # Set state to yesterday
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"last_digest_ts": yesterday}))

        # Insert article: old pub_date, recent completed_at
        old_date = (date.today() - timedelta(days=180)).isoformat()
        _insert_article(
            db,
            filepath=f"raw/rss/{old_date}-ancient-article.md",
            completed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            title_en="Ancient Article From Six Months Ago",
            quality_score=0.95,  # High quality to ensure it would pass coarse filter
        )

        articles = curator.get_curated_articles_since(yesterday, top_n=50)
        titles = [a["title"] for a in articles]

        assert "Ancient Article From Six Months Ago" not in titles, (
            "An article published 180 days ago appeared in the digest despite "
            "being ingested today. The pub_date filter is not working."
        )

    def test_old_article_ingested_today_excluded_from_days_window(self, tmp_env):
        """Article published 6 months ago, ingested today → NOT in days=7 digest."""
        db = tmp_env["db"]

        old_date = (date.today() - timedelta(days=180)).isoformat()
        _insert_article(
            db,
            filepath=f"raw/rss/{old_date}-ancient-article.md",
            completed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            title_en="Six-Month-Old Article Ingested Today",
            quality_score=0.95,
        )

        articles = curator.get_curated_articles(days=7, top_n=50)
        titles = [a["title"] for a in articles]

        assert "Six-Month-Old Article Ingested Today" not in titles, (
            "Old article surfaced in days=7 window. pub_date filter missing."
        )

    def test_fresh_article_included(self, tmp_env):
        """Article published today, ingested today → IN digest."""
        db = tmp_env["db"]
        today_str = date.today().isoformat()

        _insert_article(
            db,
            filepath=f"raw/rss/{today_str}-fresh-article.md",
            completed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            title_en="Brand New Fresh Article",
            quality_score=0.8,
        )

        articles = curator.get_curated_articles(days=7, top_n=50)
        titles = [a["title"] for a in articles]

        assert "Brand New Fresh Article" in titles, (
            "Today's article should be in the digest."
        )

    def test_5_day_old_article_included_in_since_last(self, tmp_env):
        """Article published 5 days ago should pass 7-day pub_date filter."""
        db = tmp_env["db"]
        state = tmp_env["state"]

        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"last_digest_ts": yesterday}))

        five_days_ago = (date.today() - timedelta(days=5)).isoformat()
        _insert_article(
            db,
            filepath=f"raw/rss/{five_days_ago}-recent-enough.md",
            completed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            title_en="Article From Five Days Ago",
            quality_score=0.75,
        )

        articles = curator.get_curated_articles_since(yesterday, top_n=50)
        titles = [a["title"] for a in articles]
        assert "Article From Five Days Ago" in titles


# ═══════════════════════════════════════════════════════════
# 4. NO SILENT FALLBACK — THE KEY BEHAVIORAL TEST
# ═══════════════════════════════════════════════════════════

class TestNoSilentFallback:
    """Verify that when --since-last finds 0 new articles, the system
    does NOT silently fall back to a wider window and surface old content.

    This was the primary behavioral bug on 2026-06-18: prefetch was killed,
    since-last returned empty, and the pipeline fell back to days=7 which
    pulled in articles from June 4-11.
    """

    def test_since_last_empty_returns_empty_list(self, tmp_env):
        """get_curated_articles_since with future timestamp returns []."""
        db = tmp_env["db"]

        # Insert some articles with recent pub_dates
        today = date.today()
        _insert_article(
            db,
            filepath=f"raw/rss/{today.isoformat()}-article.md",
            completed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            title_en="Recent Article",
            quality_score=0.8,
        )

        # Query with a future timestamp → should return nothing
        future = "2099-01-01 00:00:00"
        articles = curator.get_curated_articles_since(future, top_n=50)
        assert articles == [], (
            "Since-last with future timestamp should return empty list, "
            f"got {len(articles)} articles."
        )

    def test_since_last_does_not_silently_use_days_window(self, tmp_env):
        """The full-pipeline.sh logic must NOT fall back to generate_digest(days=7)
        when since-last returns empty.

        We verify this at the Python level: get_curated_articles_since
        must return [] (not a fallback). The shell script is responsible
        for handling the empty case.
        """
        db = tmp_env["db"]

        # No articles at all
        result = curator.get_curated_articles_since("2099-01-01", top_n=50)
        assert result == []
        assert isinstance(result, list)


# ═══════════════════════════════════════════════════════════
# 5. FORMAT PRESERVATION — BLANK LINES & SOURCE ATTRIBUTION
# ═══════════════════════════════════════════════════════════

class TestDigestFormat:
    """Verify _format_digest produces the exact format Bruce expects:

    - Blank line before EACH numbered entry
    - Source attribution on the title line
    - Insights, summary, and meta lines present
    - No format regression (2026-06-18: blank lines were stripped by cron agent)
    """

    @pytest.fixture
    def sample_articles(self, tmp_path):
        """3 sample articles for format testing.

        Creates real RSS files so _resolve_source can read frontmatter.
        """
        rss_dir = tmp_path / "raw" / "rss"
        rss_dir.mkdir(parents=True, exist_ok=True)

        sources = ["Test Blog Alpha", "Test Blog Beta", "Test Blog Gamma"]
        articles = []
        for i, (title, title_zh, cat, tags, source) in enumerate([
            ("First Article About AI", "第一篇AI文章", "ai", ["ai", "ml"], "Test Blog Alpha"),
            ("Second Article About Security", "第二篇安全文章", "security", ["security", "crypto"], "Test Blog Beta"),
            ("Third Article About Hardware", None, "hardware", ["gpu", "chipset"], "Test Blog Gamma"),
        ], start=1):
            # Create real RSS file with frontmatter
            filepath = rss_dir / f"2026-06-18-article-{i}.md"
            filepath.write_text(
                f"---\nsource: {source}\nurl: https://example.com/{i}\n"
                f"date: 2026-06-18\n---\n\n# {title}\n"
            )
            articles.append({
                "title": title,
                "title_zh": title_zh,
                "summary": f"This is a detailed summary of {title} that exceeds twenty chars.",
                "category": cat,
                "pub_date": date.today().isoformat(),
                "tags": tags,
                "key_insights": [f"Important insight about {cat}"],
                "filepath": str(filepath),
                "_curation_reason": f"Selected for {cat} value",
                "quality_score": 0.85 - i * 0.05,
            })
        return articles

    def test_blank_line_before_each_entry(self, sample_articles):
        """Each numbered entry MUST be preceded by a blank line."""
        digest = curator._format_digest(sample_articles, subtitle="测试")
        lines = digest.split("\n")

        # Find all numbered entry lines (e.g., "**1. Title**")
        entry_indices = [
            i for i, line in enumerate(lines)
            if re.match(r"\*\*\d+\.", line)
        ]

        assert len(entry_indices) == 3, "Should have 3 numbered entries"

        for idx in entry_indices:
            # The line BEFORE the entry must be blank
            assert idx > 0, "First entry must not be at line 0"
            prev = lines[idx - 1].strip()
            assert prev == "", (
                f"Line before entry at line {idx} is not blank: '{prev[:50]}...'. "
                "Bruce explicitly requested blank lines before each title."
            )

    def test_source_attribution_present(self, sample_articles):
        """Each entry must have source attribution on the title line."""
        digest = curator._format_digest(sample_articles, subtitle="测试")
        lines = digest.split("\n")

        entry_lines = [l for l in lines if re.match(r"\*\*\d+\.", l)]
        assert len(entry_lines) == 3

        for line in entry_lines:
            assert "—" in line, (
                f"Missing source attribution (—) in: {line[:60]}..."
            )

    def test_title_is_bold(self, sample_articles):
        """Titles must be in **bold** for Telegram Markdown."""
        digest = curator._format_digest(sample_articles, subtitle="测试")
        lines = digest.split("\n")

        entry_lines = [l for l in lines if re.match(r"\*\*\d+\.", l)]
        for line in entry_lines:
            assert line.startswith("**"), f"Entry should start with **: {line[:40]}"
            assert "**" in line[2:], f"Entry should have closing **: {line[:40]}"

    def test_curation_reason_present(self, sample_articles):
        """Each entry with a real reason must have 🎯."""
        digest = curator._format_digest(sample_articles, subtitle="测试")
        # sample_articles have _curation_reason set, so 🎯 should appear
        reasons = digest.count("🎯")
        assert reasons == 3, f"Expected 3 🎯 lines, got {reasons}"

    def test_no_redundant_emojis(self, sample_articles):
        """New format must NOT have 💡/📝/🏷️ emoji soup."""
        digest = curator._format_digest(sample_articles, subtitle="测试")
        assert "💡" not in digest, "Remove 💡 from digest format"
        assert "📝" not in digest, "Remove 📝 from digest format"
        assert "🏷️" not in digest, "Remove 🏷️ from digest format"

    def test_summary_present(self, sample_articles):
        """Each entry must have summary text (inline, no emoji prefix)."""
        digest = curator._format_digest(sample_articles, subtitle="测试")
        # Check that summary content appears
        for art in sample_articles:
            assert art["summary"][:50] in digest, (
                f"Summary missing for {art['title'][:30]}"
            )

    def test_no_meta_line(self, sample_articles):
        """New format must NOT have '分类:/日期:' metadata lines."""
        digest = curator._format_digest(sample_articles, subtitle="测试")
        assert "分类:" not in digest, "Remove 分类: metadata"
        assert "日期:" not in digest, "Remove 日期: metadata"

    def test_empty_articles_message(self):
        """Empty article list produces friendly message."""
        digest = curator._format_digest([], subtitle="测试")
        assert "暂无" in digest or "📭" in digest

    def test_degradation_banner_visible(self, sample_articles):
        """When degraded=True, a visible ⚠️ banner must appear."""
        digest = curator._format_digest(
            sample_articles, subtitle="测试",
            degraded=True, degrade_reason="API key unavailable"
        )
        assert "⚠️" in digest, "Degradation banner must contain ⚠️"
        assert "API key unavailable" in digest, (
            "Degradation reason must be visible in output"
        )
        assert "降级" in digest, "Must mention '降级' (degradation)"


# ═══════════════════════════════════════════════════════════
# 6. END-TO-END: THE 2026-06-18 INCIDENT SCENARIO
# ═══════════════════════════════════════════════════════════

class TestIncidentReplay20260618:
    """Replay the exact scenario that caused the 2026-06-18 incident:

    - Prefetch killed (no new articles since yesterday)
    - Old articles in DB with recent completed_at but old pub_date
    - since-last query should return [] and NOT surface old content

    If this test passes, the incident cannot recur.
    """

    def test_no_stale_content_when_no_new_ingest(self, tmp_env):
        """Simulate: prefetch failed, since-last finds nothing new.

        Setup:
          - State file says last digest was yesterday
          - DB has articles, but all were completed BEFORE last digest
          - Some articles have old pub_dates but were completed recently
            (before the last digest timestamp)

        Expected: since-last returns [], no stale content surfaces.
        """
        db = tmp_env["db"]
        state = tmp_env["state"]

        # Last digest was at this time
        last_digest = (datetime.now() - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"last_digest_ts": last_digest}))

        # Article 1: old pub_date, completed before last digest
        old_pub = (date.today() - timedelta(days=120)).isoformat()
        old_completed = (datetime.now() - timedelta(hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        _insert_article(
            db,
            filepath=f"raw/rss/{old_pub}-stale-article.md",
            completed_at=old_completed,
            title_en="Stale Article Ingested Before Last Digest",
            quality_score=0.9,
        )

        # Article 2: also old, also before last digest
        _insert_article(
            db,
            filepath=f"raw/rss/{(date.today() - timedelta(days=60)).isoformat()}-another-old.md",
            completed_at=old_completed,
            title_en="Another Old Article",
            quality_score=0.85,
        )

        # Query since last digest
        articles = curator.get_curated_articles_since(last_digest, top_n=50)

        assert articles == [], (
            f"since-last returned {len(articles)} articles when it should return 0. "
            "This means the 2026-06-18 incident can recur: when prefetch fails, "
            "old content will surface in the digest."
        )

    def test_only_genuinely_new_articles_surface(self, tmp_env):
        """Positive test: when new articles ARE available, they surface correctly."""
        db = tmp_env["db"]
        state = tmp_env["state"]

        last_digest = (datetime.now() - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"last_digest_ts": last_digest}))

        today = date.today()
        recent_completed = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # New article: recent pub_date, completed after last digest
        _insert_article(
            db,
            filepath=f"raw/rss/{today.isoformat()}-genuinely-new.md",
            completed_at=recent_completed,
            title_en="Genuinely New Article Published Today",
            quality_score=0.8,
        )

        # Old article: completed after last digest but pub_date is old
        old_pub = (date.today() - timedelta(days=90)).isoformat()
        _insert_article(
            db,
            filepath=f"raw/rss/{old_pub}-old-but-recently-completed.md",
            completed_at=recent_completed,
            title_en="Old Article Completed After Last Digest",
            quality_score=0.95,  # High quality to try to game the system
        )

        articles = curator.get_curated_articles_since(last_digest, top_n=50)
        titles = [a["title"] for a in articles]

        assert "Genuinely New Article Published Today" in titles
        assert "Old Article Completed After Last Digest" not in titles, (
            "Old article (90-day-old pub_date) surfaced in since-last despite "
            "being completed after last digest. pub_date filter is broken."
        )


# ═══════════════════════════════════════════════════════════
# 7. EFFECTIVE SCORE — QUALITY × RECENCY INTEGRATION
# ═══════════════════════════════════════════════════════════

class TestEffectiveScore:
    """Verify _effective_score correctly applies recency decay to quality."""

    def test_today_article_full_score(self):
        """Article from today: effective = quality × 1.0."""
        art = {
            "overall_score": 0.8,
            # Pipeline TZ (Asia/Singapore) is the decay date basis — same as
            # _pub_date_from_filepath; host-local date.today() skews 1 day
            # during the PST-morning/SGT-evening overlap.
            "_pub_date": curator.TZ.today(),
        }
        score = curator._effective_score(art)
        assert score == pytest.approx(0.8, abs=0.01)

    def test_old_article_decayed_score(self):
        """Article 60 days old: effective = quality × 0.25."""
        art = {
            "overall_score": 0.9,
            "_pub_date": date.today() - timedelta(days=60),
        }
        score = curator._effective_score(art)
        assert score < 0.3, (
            f"60-day-old article effective score is {score:.3f}, expected < 0.3. "
            "Recency decay is not applying correctly."
        )

    def test_old_high_quality_loses_to_new_medium_quality(self):
        """A 90-day-old article with quality 0.95 should score LOWER than
        a today article with quality 0.6.

        This is the exact scenario that caused stale content to dominate:
        old article (0.95 quality) at 180-day half-life → 0.95 × 0.5 ≈ 0.475
        new article (0.6 quality) at 180-day half-life → 0.6 × 1.0 = 0.6

        With 30-day half-life:
        old: 0.95 × 0.125 = 0.119
        new: 0.6 × 1.0 = 0.6 ✓
        """
        old_art = {
            "overall_score": 0.95,
            "_pub_date": date.today() - timedelta(days=90),
        }
        new_art = {
            "overall_score": 0.6,
            "_pub_date": date.today(),
        }

        old_score = curator._effective_score(old_art)
        new_score = curator._effective_score(new_art)

        assert new_score > old_score, (
            f"New medium-quality ({new_score:.3f}) should beat "
            f"old high-quality ({old_score:.3f}). "
            "If this fails, recency decay is too weak."
        )


# ═══════════════════════════════════════════════════════════
# 8. TOP-10 ENFORCEMENT — NO FEWER THAN REQUESTED
# ═══════════════════════════════════════════════════════════

class TestCurationPromptSpec:
    """Verify the curation prompt encodes editorial selection, not quota.

    History: 2026-06-25 incident forced '必须选满 N 篇' wording after the LLM
    under-selected; that quota spec institutionalized select-all and caused
    the 2026-09-08 concentration bug (Simon 5/9). Superseded 2026-09-08
    (Bruce): selection is editorial judgment — target 5-8, quality governs,
    and a mandatory editorial review gate audits the draft before shipping.
    """

    def test_prompt_editorial_selection_spec(self):
        candidates = [{"title": f"Article {i}", "summary": "x", "category": "ai"} for i in range(20)]
        prompt = curator._build_curation_prompt(candidates, top_n=10)
        assert "必须选满" not in prompt, "配额措辞已废除（2026-09-08）"
        assert "全部入选" not in prompt, "select-all 规则已废除（2026-09-08）"
        assert "5-8" in prompt, "必须声明编辑目标数量区间"
        assert "可以少选" not in prompt and "宁缺毋滥" not in prompt, "禁用词不得回归"

    def test_prompt_carries_revision_notes(self):
        """复审重选时，prompt 必须携带评审修订指令。"""
        candidates = [{"title": "Test", "summary": "x", "category": "ai"}]
        prompt = curator._build_curation_prompt(candidates, top_n=10,
                                                revision_notes="删掉第3篇，补一篇深度分析")
        assert "删掉第3篇" in prompt, "重选时 prompt 必须携带评审修订指令"

    def test_prompt_requests_chinese_title(self):
        """The prompt must ask for chinese_title field."""
        candidates = [{"title": "Test", "summary": "x", "category": "ai"}]
        prompt = curator._build_curation_prompt(candidates, top_n=10)
        assert "chinese_title" in prompt, (
            "Prompt must request chinese_title for each selection. "
            "Bruce wants Chinese titles as headlines, not raw English."
        )

    def test_prompt_requests_short_summary(self):
        """The prompt must ask for short_summary field."""
        candidates = [{"title": "Test", "summary": "x", "category": "ai"}]
        prompt = curator._build_curation_prompt(candidates, top_n=10)
        assert "short_summary" in prompt, (
            "Prompt must request short_summary for each selection. "
            "Bruce wants one-line summaries, not long paragraphs."
        )

    def test_prompt_json_schema_includes_all_fields(self):
        """The JSON schema in the prompt must include chinese_title and short_summary."""
        candidates = [{"title": "Test", "summary": "x", "category": "ai"}]
        prompt = curator._build_curation_prompt(candidates, top_n=10)

        # Check JSON schema example in prompt
        assert '"chinese_title"' in prompt, "JSON schema missing chinese_title"
        assert '"short_summary"' in prompt, "JSON schema missing short_summary"
        assert '"reason"' in prompt, "JSON schema missing reason"


class TestDigestChineseTitleFormat:
    """Verify _format_digest uses Chinese title as headline when available.

    Format (2026-06-25 Bruce feedback):
      **1. 中文标题**
      原文：English Title — Source
      一句话摘要
      🎯 入选理由
    """

    @pytest.fixture
    def articles_with_chinese_titles(self, tmp_path):
        rss_dir = tmp_path / "raw" / "rss"
        rss_dir.mkdir(parents=True, exist_ok=True)

        filepath = rss_dir / "2026-06-25-test.md"
        filepath.write_text(
            f"---\nsource: Test Source\nurl: https://example.com\n"
            f"date: 2026-06-25\n---\n\n# Test Article\n"
        )

        return [{
            "title": "Building a Stateless Git Server on Object Storage",
            "title_zh": "在对象存储上构建无状态 Git 服务器",
            "summary": "Old long summary that should not be used when short_summary exists.",
            "category": "engineering",
            "pub_date": "2026-06-25",
            "tags": ["git", "cloud"],
            "key_insights": ["insight"],
            "filepath": str(filepath),
            "quality_score": 0.85,
            "_chinese_title": "用对象存储构建无状态 Git 服务器",
            "_short_summary": "通过模拟文件系统将 Git 对象模型与 Tigris 对象存储结合，实现云原生 Git 托管。",
            "_curation_reason": "Git 对象模型与对象存储的兼容性创新",
        }]

    def test_chinese_title_is_headline(self, articles_with_chinese_titles):
        """Chinese title must appear as the bold headline (hyperlinked since 2026-09-01)."""
        digest = curator._format_digest(articles_with_chinese_titles, subtitle="测试")

        assert "**1. [用对象存储构建无状态 Git 服务器](https://example.com)**" in digest, (
            "Chinese title must be the hyperlinked bold headline. Got:\n" + digest[:500]
        )

    def test_original_title_as_subline(self, articles_with_chinese_titles):
        """English title must appear on a separate line after the headline."""
        digest = curator._format_digest(articles_with_chinese_titles, subtitle="测试")

        assert "原文：" in digest, (
            "Must have '原文：' prefix for the original English title"
        )
        assert "原文：Building a Stateless Git Server on Object Storage" in digest, (
            "Original English title must be plain text on the 原文 line"
        )
        assert "🔗 https://example.com" in digest, (
            "Bare URL line must exist so copying preserves the link"
        )

    def test_short_summary_used_over_db_summary(self, articles_with_chinese_titles):
        """_short_summary must be used instead of the long DB summary."""
        digest = curator._format_digest(articles_with_chinese_titles, subtitle="测试")

        assert "通过模拟文件系统" in digest, (
            "_short_summary content must appear in digest"
        )
        assert "Old long summary" not in digest, (
            "DB summary must NOT appear when _short_summary is available"
        )

    def test_blank_line_before_entry(self, articles_with_chinese_titles):
        """Blank line must precede each entry for visual separation."""
        digest = curator._format_digest(articles_with_chinese_titles, subtitle="测试")
        lines = digest.split("\n")

        entry_idx = None
        for i, line in enumerate(lines):
            if line.startswith("**1."):
                entry_idx = i
                break

        assert entry_idx is not None, "Entry not found"
        assert entry_idx > 0, "Entry must not be at line 0"
        assert lines[entry_idx - 1].strip() == "", (
            f"Line before entry must be blank, got: '{lines[entry_idx-1]}'"
        )


class TestDigestHyperlinks:
    """Verify article titles hyperlink to the original URL (2026-09-01 Bruce request).

    URL lives in the raw file frontmatter (written by rss-fetch.py).
    Expected format:
      **1. [中文标题](url)**
      原文：[English Title](url) — Source
    """

    @pytest.fixture
    def article_with_url(self, tmp_path):
        rss_dir = tmp_path / "raw" / "rss"
        rss_dir.mkdir(parents=True, exist_ok=True)
        filepath = rss_dir / "2026-09-01-test.md"
        filepath.write_text(
            "---\nsource: Test Source\nurl: https://example.com/post\n"
            "date: 2026-09-01\n---\n\n# Test\n"
        )
        return [{
            "title": "English Title",
            "title_zh": "英文标题",
            "summary": "summary",
            "category": "ai",
            "pub_date": "2026-09-01",
            "tags": [],
            "key_insights": [],
            "filepath": str(filepath),
            "quality_score": 0.8,
            "_chinese_title": "中文标题",
            "_short_summary": "一句话摘要",
            "_curation_reason": "理由",
        }]

    @pytest.fixture
    def article_without_url(self, article_with_url, tmp_path):
        filepath = tmp_path / "raw" / "rss" / "2026-09-01-nourl.md"
        filepath.write_text(
            "---\nsource: Test Source\ndate: 2026-09-01\n---\n\n# No URL\n"
        )
        art = dict(article_with_url[0])
        art["filepath"] = str(filepath)
        return [art]

    def test_headline_hyperlinked(self, article_with_url):
        digest = curator._format_digest(article_with_url, subtitle="测试")
        assert "**1. [中文标题](https://example.com/post)**" in digest, (
            f"Chinese headline must link to URL. Got:\n{digest[:500]}"
        )

    def test_original_title_hyperlinked(self, article_with_url):
        digest = curator._format_digest(article_with_url, subtitle="测试")
        assert "原文：English Title" in digest, (
            "Original title must be plain text (Telegram copy drops hyperlink URLs)"
        )
        assert "🔗 https://example.com/post" in digest, (
            "Bare URL line must carry the full link (copy-safe + auto-linked)"
        )

    def test_missing_url_degrades_to_plain_text(self, article_without_url):
        digest = curator._format_digest(article_without_url, subtitle="测试")
        assert "**1. 中文标题**" in digest, (
            "Without url, headline must stay plain text"
        )
        assert "原文：English Title" in digest, (
            "Without url, original title must stay plain text"
        )
        assert "](http" not in digest, "No markdown links when url is missing"

    def test_missing_file_degrades_gracefully(self, article_with_url):
        art = dict(article_with_url[0])
        art["filepath"] = "/nonexistent/path.md"
        digest = curator._format_digest([art], subtitle="测试")
        assert "**1. 中文标题**" in digest, (
            "Missing file must degrade to plain text, not crash"
        )


class TestSourceIdentity:
    """Verify source identity = article URL domain, not feed name.

    2026-09-08 Bruce (内容集中度过高): Daring Fireball is a link blog — its
    feed items point to birchtree.me / trackables.app / mckinleysymbols.com.
    Feed-name-based sources mislabel the digest AND corrupt diversity metrics
    (09-07 "DF 6/10" was actually 6 distinct sites).
    """

    def _write(self, tmp_path, name, frontmatter):
        fp = tmp_path / name
        fp.write_text(f"---\n{frontmatter}\n---\n\n# t\n")
        return {"filepath": str(fp)}

    def test_identity_is_url_domain(self, tmp_path):
        art = self._write(tmp_path, "a.md",
                          "source: Daring Fireball\nurl: https://birchtree.me/blog/x\ndate: 2026-09-08")
        assert curator._source_identity(art) == "birchtree.me"

    def test_identity_strips_www(self, tmp_path):
        art = self._write(tmp_path, "b.md",
                          "source: S\nurl: https://www.simonwillison.net/2026/x\ndate: 2026-09-08")
        assert curator._source_identity(art) == "simonwillison.net"

    def test_identity_falls_back_to_feed_without_url(self, tmp_path):
        art = self._write(tmp_path, "c.md", "source: Daring Fireball\ndate: 2026-09-08")
        assert curator._source_identity(art) == "Daring Fireball"

    def test_identity_empty_for_missing_file(self):
        assert curator._source_identity({"filepath": "/nonexistent/x.md"}) == ""


class TestSourceDiversityCap:
    """2026-09-08 Bruce: 单一来源文章过多（Simon Willison 5/9、DF 虚标 6/10）。

    Invariants:
    - No source (URL domain) exceeds max_per_source in the final list
    - LLM rank order preserved for kept items; backfill from score-ordered pool
    - Diversity metrics + digest attribution use the domain identity
    """

    @pytest.fixture
    def make_article(self, tmp_path):
        counter = {"n": 0}
        rss_dir = tmp_path / "raw" / "rss"
        rss_dir.mkdir(parents=True, exist_ok=True)

        def _make(domain, feed="Test Feed"):
            counter["n"] += 1
            n = counter["n"]
            fp = rss_dir / f"2026-09-08-art{n}.md"
            fp.write_text(
                f"---\nsource: {feed}\nurl: https://{domain}/post{n}\n"
                f"date: 2026-09-08\n---\n\n# Article {n}\n"
            )
            return {
                "title": f"Article {n}", "title_zh": "", "summary": f"Summary {n}",
                "category": "ai", "pub_date": "2026-09-08", "tags": [],
                "key_insights": [], "filepath": str(fp), "quality_score": 0.8,
            }
        return _make

    def test_metrics_count_domains_not_feed_names(self, make_article):
        arts = [make_article("birchtree.me", feed="Daring Fireball"),
                make_article("trackables.app", feed="Daring Fireball"),
                make_article("mckinleysymbols.com", feed="Daring Fireball")]
        div = curator._source_diversity(arts)
        assert div["unique_sources"] == 3, (
            "Same-feed items from different sites must count as distinct sources"
        )

    def test_digest_attribution_shows_domain(self, make_article):
        art = make_article("birchtree.me", feed="Daring Fireball")
        digest = curator._format_digest([art], subtitle="测试")
        assert "— birchtree.me" in digest, (
            "Digest must show the real site, not the link-blog feed name"
        )
        assert "— Daring Fireball" not in digest

    def test_cap_limits_overrepresented_source(self, make_article):
        simon = [make_article("simonwillison.net") for _ in range(5)]
        others = [make_article(d) for d in ("krebsonsecurity.com", "danluu.com", "matklad.github.io")]
        extra = [make_article(d) for d in ("jeffgeerling.com", "bernsteinbear.com")]
        selected = simon + others  # LLM rank order: 5 simon first, then others
        pool = selected + extra
        result = curator._enforce_source_diversity(selected, pool, top_n=6, max_per_source=2)
        domains = [curator._source_identity(a) for a in result]
        assert len(result) == 6, "Backfill must refill to top_n from unselected pool"
        assert domains.count("simonwillison.net") == 2, "Hard cap: max 2 per source"
        assert result[0] is simon[0] and result[1] is simon[1], "Kept items preserve LLM rank order"
        assert "jeffgeerling.com" in domains, "Backfill draws from unselected pool"
        assert "bernsteinbear.com" not in domains, "Backfill stops at top_n"

    def test_cap_prefers_fewer_over_concentrated(self, make_article):
        arts = [make_article("simonwillison.net") for _ in range(5)]
        pool = arts + [make_article("simonwillison.net")]
        result = curator._enforce_source_diversity(arts, pool, top_n=6, max_per_source=2)
        assert len(result) == 2, "No eligible backfill → return fewer articles, never break the cap"

    def test_cap_noop_when_under_limit(self, make_article):
        arts = [make_article(d) for d in ("a.com", "b.com", "c.com")]
        result = curator._enforce_source_diversity(arts, list(arts), top_n=3, max_per_source=2)
        assert result == arts

    def test_backfill_marks_reason(self, make_article):
        simon = [make_article("simonwillison.net") for _ in range(3)]
        extra = [make_article("danluu.com")]
        result = curator._enforce_source_diversity(simon, simon + extra, top_n=2, max_per_source=1)
        assert len(result) == 2
        assert result[1]["_curation_reason"] == "补充入选", (
            "Backfilled entries must use the hidden '补充入选' reason convention"
        )

    def test_prompt_same_source_editorial_rule(self):
        prompt = curator._build_curation_prompt(
            [{"title": "T", "summary": "x", "category": "ai"}], top_n=10)
        assert "逐篇比较" in prompt, "同源多篇必须逐篇比较择优（编辑判断，非算术上限）"


class TestEditorialReview:
    """2026-09-08 Bruce: 必须执行的专业评审关。

    - 选稿草稿推送前必须过 checklists/editorial-review.md 审计
    - FAIL → 携带评审指令重选一轮 → 复审；仍 FAIL → 降级不推送
    - 评审基础设施故障 → 显式降级（评审是强制的，不是可选的）
    """

    @staticmethod
    def _arts(n=3):
        return [{"title": f"T{i}", "filepath": f"/tmp/t{i}.md", "quality_score": 0.8}
                for i in range(n)]

    def test_pass_returns_articles_unchanged(self, monkeypatch):
        captured = {}
        def fake_call(articles, candidates, checklist, provider=None, timeout=120):
            captured["checklist"] = checklist
            return {"verdict": "PASS", "violations": [], "revision_instructions": ""}
        monkeypatch.setattr(curator, "_editorial_review_call", fake_call)
        arts = self._arts()
        result, review = curator._editorial_review(arts, list(arts))
        assert result == arts and review["verdict"] == "PASS"
        assert "编辑部评审清单" in captured["checklist"], "评审必须加载 editorial-review.md"

    def test_fail_triggers_revision_with_instructions(self, monkeypatch):
        seq = [
            {"verdict": "FAIL",
             "violations": [{"check": "独立价值", "detail": "理由空泛"}],
             "revision_instructions": "删掉第3篇，补一篇深度分析"},
            {"verdict": "PASS", "violations": [], "revision_instructions": ""},
        ]
        monkeypatch.setattr(curator, "_editorial_review_call", lambda *a, **k: seq.pop(0))
        revised = [{"title": "better", "filepath": "/tmp/b.md"}]
        captured = {}
        def fake_llm(*args, **kwargs):
            captured.update(kwargs)
            return revised
        monkeypatch.setattr(curator, "llm_curate", fake_llm)
        arts = self._arts(3)
        result, review = curator._editorial_review(arts, list(arts), top_n=10)
        assert result == revised and review["verdict"] == "PASS"
        assert "删掉第3篇" in captured.get("revision_notes", ""), "重选必须携带评审修订指令"

    def test_double_fail_returns_fail_verdict(self, monkeypatch):
        fail = {"verdict": "FAIL",
                "violations": [{"check": "同源问责", "detail": "Simon x4 无问责"}],
                "revision_instructions": "重选"}
        monkeypatch.setattr(curator, "_editorial_review_call", lambda *a, **k: dict(fail))
        monkeypatch.setattr(curator, "llm_curate", lambda *a, **k: self._arts(2))
        arts = self._arts(3)
        result, review = curator._editorial_review(arts, list(arts), top_n=10)
        assert review["verdict"] == "FAIL"

    def test_review_infra_failure_is_visible_error(self, monkeypatch):
        def boom(*a, **k):
            raise curator.CuratorError("api down")
        monkeypatch.setattr(curator, "_editorial_review_call", boom)
        result, review = curator._editorial_review(self._arts(2), list(self._arts(2)))
        assert review["verdict"] == "ERROR"
        assert "api down" in review["violations"][0]["detail"]

    def test_generate_digest_degrades_on_review_fail(self, monkeypatch):
        pool = [{"title": f"A{i}", "filepath": f"/tmp/g{i}.md", "summary": "s",
                 "category": "ai", "pub_date": "2026-09-08",
                 "quality_score": 0.9} for i in range(6)]
        monkeypatch.setattr(curator, "get_curated_articles", lambda *a, **k: pool)
        monkeypatch.setattr(curator, "llm_curate", lambda *a, **k: pool[:4])
        monkeypatch.setattr(curator, "_editorial_review_call",
                            lambda *a, **k: {"verdict": "FAIL",
                                             "violations": [{"check": "重复互文", "detail": "两篇同事件"}],
                                             "revision_instructions": "合并"})
        digest = curator.generate_digest(days=7, top_n=10, use_llm=True)
        assert "编辑评审" in digest and "⚠️" in digest, "评审 FAIL 必须= 降级不可推送"
