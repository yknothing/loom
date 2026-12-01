#!/usr/bin/env python3
"""
curator.py — Smart digest curator for Cognitive Flywheel

Three-stage curation pipeline:
  1. SQL coarse filter: ORDER BY COALESCE(overall_score, quality_score) DESC LIMIT 50
  2. Topic dedup: remove near-duplicate articles by tag/title similarity
  3. LLM curation: select Top N from candidates with diversity + quality reasoning

Degradation policy:
  - If LLM curation is unavailable (no API key), the output MUST include a visible
    ⚠️ warning banner. Silent fallback is forbidden.
  - Structured log events are emitted for every curation run (start/success/fail).

Usage:
    python scripts/curator.py                      # This week's Top 10
    python scripts/curator.py --top 5              # Top 5
    python scripts/curator.py --days 14            # Last 2 weeks
    python scripts/curator.py --days 30 --json     # Monthly JSON export
    python scripts/curator.py --no-llm             # Skip LLM curation (coarse filter only)
"""

import argparse
import json
import random
import re
import sys
import time
import urllib.request
import urllib.error
from urllib.parse import urlparse
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

# Global timezone singleton
try:
    from scripts.timezone import TZ
except ImportError:
    from timezone import TZ

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

from ingest.task_queue import TaskQueue
from ingest.config import db_path, data_dir
from ingest.config import get as get_config

DB_PATH = db_path()
DIGEST_STATE_PATH = data_dir() / "digest-state.json"

# Minimum article count to advance digest state marker.
# Below this, save_digest_state() is NOT called so articles remain available
# for the next run.
MIN_ARTICLES_FOR_STATE_SAVE = 3


def curation_timeout() -> int:
    """LLM curation socket timeout in seconds (curation.timeout_seconds, R1).

    Default 600: reasoning_effort=max over a 50-article prompt exceeds the old
    hardcoded 120s on every provider (2026-11-30 incident).
    """
    return int(get_config("curation.timeout_seconds", 600))


def should_save_digest_state(articles: list, degraded: bool) -> bool:
    """Only a NON-degraded digest with >= MIN_ARTICLES_FOR_STATE_SAVE articles may
    advance the incremental marker. A degraded (LLM-fallback / review-failed)
    digest must leave the articles in the window so a later healthy run curates
    them properly."""
    return (not degraded) and bool(articles) and len(articles) >= MIN_ARTICLES_FOR_STATE_SAVE


def maybe_save_digest_state(articles: list, degraded: bool) -> bool:
    """Advance the marker iff allowed; always print WHY when it is not advanced."""
    if should_save_digest_state(articles, degraded):
        save_digest_state(TZ.fmt_utc())
        return True
    if degraded and articles:
        print("⚠️ 降级模式（LLM 精选失败/评审未过）— 不推进增量标记，下次重试", file=sys.stderr)
    elif articles:
        print(f"⚠️ 只有 {len(articles)} 篇文章，不推进增量标记（阈值 {MIN_ARTICLES_FOR_STATE_SAVE}）", file=sys.stderr)
    return False

# Categories that tend to be news-heavy, not insight-rich → pull them down
NEWSY_CATEGORIES = {"opinion", "other"}
# Categories that tend to carry lasting insight → push them up
INSIGHT_CATEGORIES = {"engineering", "science", "ai", "hardware"}


# ── Structured Logging ─────────────────────────────────────────

def _log_event(event: str, **kwargs) -> None:
    """Emit a structured log event for observability.

    Format: [ISO timestamp] [curator] EVENT key=value ...
    All events go to stderr so they don't pollute digest stdout.
    """
    ts = TZ.now_display().strftime("%Y-%m-%dT%H:%M:%S")
    parts = [f"[{ts}]", "[curator]", event]
    for k, v in kwargs.items():
        parts.append(f"{k}={v}")
    print(" ".join(parts), file=sys.stderr)


# ── Error Types ────────────────────────────────────────────────

class CuratorError(Exception):
    """Non-recoverable curator error. Caller should surface to user."""
    pass


# ── Utility Functions ──────────────────────────────────────────

def parse_date_from_filepath(filepath: str) -> Optional[date]:
    """Extract publication date from RSS filename like '2026-06-01-article-slug.md'."""
    basename = Path(filepath).name
    match = re.match(r"^(\d{4}-\d{2}-\d{2})-", basename)
    if match:
        try:
            return datetime.strptime(match.group(1), "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


def title_similarity(a: str, b: str) -> float:
    """Detect near-duplicate titles."""
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def topic_similarity(a: dict, b: dict) -> float:
    """Compare two articles by tags overlap and title similarity."""
    title_sim = SequenceMatcher(
        None,
        (a.get("title_en") or a.get("title", "")).lower(),
        (b.get("title_en") or b.get("title", "")).lower(),
    ).ratio()

    tags_a = set(a.get("tags", []) or [])
    tags_b = set(b.get("tags", []) or [])
    if tags_a and tags_b:
        tag_sim = len(tags_a & tags_b) / max(len(tags_a | tags_b), 1)
    else:
        tag_sim = 0

    return max(title_sim, tag_sim)


def insight_density(article: dict) -> float:
    """Score an article by insight richness.

    ⚠️ DEPRECATED (2026-06-16): Replaced by SQL-based
    COALESCE(overall_score, quality_score) ordering in get_curated_articles().
    The new five-dimensional quality scores (info_density, analytical_depth,
    uniqueness, novelty, timeliness) provide better signal than this
    hand-tuned heuristic.

    Kept for backward compatibility with existing tests that import this
    function. Will be removed in a future release once all callers migrate.
    """
    score = article.get("quality_score", 0)

    insights = article.get("key_insights", [])
    if isinstance(insights, str):
        try:
            insights = json.loads(insights)
        except (json.JSONDecodeError, TypeError):
            insights = []
    insight_count = len(insights)
    score += min(insight_count * 0.05, 0.3)

    cat = article.get("category", "")
    if cat in INSIGHT_CATEGORIES:
        score += 0.1
    elif cat in NEWSY_CATEGORIES:
        score -= 0.1

    summary = article.get("summary_zh", "") or ""
    if len(summary) < 20:
        score -= 0.15

    return score


def _parse_json_field(raw, default=None) -> list:
    """Parse a JSON field that may be a list, a JSON string, or None."""
    if default is None:
        default = []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return default
    return default


def load_digest_state() -> Optional[str]:
    """Read last digest timestamp from state file. Returns ISO string or None."""
    try:
        with open(DIGEST_STATE_PATH, "r") as f:
            data = json.load(f)
        return data.get("last_digest_ts")
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        return None


def save_digest_state(timestamp_str: str) -> None:
    """Write current timestamp to digest state file."""
    DIGEST_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(DIGEST_STATE_PATH, "w") as f:
        json.dump({"last_digest_ts": timestamp_str}, f, indent=2)
        f.write("\n")


def _pub_date_from_filepath(filepath: str) -> Optional[date]:
    """Extract publication date from RSS filename like '2026-06-01-article-slug.md'."""
    basename = Path(filepath).name
    match = re.match(r"^(\d{4}-\d{2}-\d{2})-", basename)
    if match:
        try:
            return datetime.strptime(match.group(1), "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


def _recency_weight(pub_date: Optional[date], half_life_days: int = 7) -> float:
    """Exponential decay: 1.0 today, 0.5 at 7 days, ~0.25 at 14 days.

    Prevents old articles from dominating the daily/weekly digest.
    """
    if pub_date is None:
        return 1.0
    days_ago = (TZ.today() - pub_date).days
    if days_ago <= 0:
        return 1.0
    return 0.5 ** (days_ago / half_life_days)


def _effective_score(article: dict) -> float:
    """Composite score: base quality × recency decay."""
    base = article.get("overall_score") or article.get("quality_score", 0)
    pub_date = article.get("_pub_date")
    return base * _recency_weight(pub_date)


def _row_to_article(row) -> dict:
    """Convert a DB row to an article dict with all fields including 5-dim scores."""
    title = row["title_en"] or row["title_zh"] or "Untitled"
    pub_date = _pub_date_from_filepath(row["filepath"])
    return {
        "title": title,
        "title_zh": row["title_zh"],
        "summary": row["summary_zh"],
        "category": row["category"],
        "tags": _parse_json_field(row["tags"]),
        "key_insights": _parse_json_field(row["key_insights"]),
        "sentiment": row["sentiment"],
        "quality_score": row["quality_score"],
        "overall_score": row["overall_score"],
        "info_density": row["info_density"],
        "analytical_depth": row["analytical_depth"],
        "uniqueness": row["uniqueness"],
        "novelty": row["novelty"],
        "timeliness": row["timeliness"],
        "related_topics": _parse_json_field(row["related_topics"]),
        "people": _parse_json_field(row["people"]),
        "orgs": _parse_json_field(row["orgs"]),
        "pub_date": pub_date.isoformat() if pub_date else str(TZ.today()),
        "_pub_date": pub_date,
        "filepath": row["filepath"],
    }


def _strip_internal_fields(articles: list[dict]) -> list[dict]:
    """Remove non-JSON-serializable internal fields before output.

    _pub_date is a date object used for Python-side sorting.
    _curation_rank is an int used for ordering.
    These must be stripped before json.dumps().
    """
    cleaned = []
    for art in articles:
        clean = {k: v for k, v in art.items() if not k.startswith("_")}
        cleaned.append(clean)
    return cleaned

def _pub_date_filter(max_days_old: int) -> str:
    """SQL fragment: exclude articles whose filename date is too old.

    Uses a generous window (max_days_old + 4) to tolerate RSS fetch lag
    and ingest delays. The recency_weight (7-day half-life) handles ranking
    within the window, so a wider hard cutoff doesn't surface stale content —
    it just prevents empty digests when ingest is a few days behind.

    If the date parsing fails (non-standard filename), the row is KEPT
    (defensive — don't exclude what we can't parse).
    """
    # SQLite basename idiom: replace(filepath, rtrim(filepath, replace(filepath, '/', '')), '')
    # This strips everything before the last '/', leaving just the filename.
    # The filename starts with YYYY-MM-DD for all RSS articles.
    basename = (
        "replace(t.filepath, rtrim(t.filepath, replace(t.filepath, '/', '')), '')"
    )
    padded = max_days_old + 4
    return (
        f"COALESCE("
        f"  date(substr({basename}, 1, 10)), "
        f"  date('now')"  # fallback: keep rows we can't parse
        f") >= date('now', '-{padded} days')"
    )


# Shared SQL column list for both query functions.
# Includes the five-dimensional quality scores (T1 migration columns).
_COARSE_FILTER_COLUMNS = """
    t.filepath,
    t.completed_at,
    r.title_en,
    r.title_zh,
    r.summary_zh,
    r.category,
    r.tags,
    r.key_insights,
    r.sentiment,
    r.quality_score,
    r.overall_score,
    r.info_density,
    r.analytical_depth,
    r.uniqueness,
    r.novelty,
    r.timeliness,
    r.related_topics,
    r.people,
    r.orgs
"""


def get_curated_articles_since(
    since_ts: str,
    min_quality: float = 0.4,
    top_n: int = 10,
    dedup_threshold: float = 0.68,
) -> list[dict]:
    """Fetch and rank articles completed after a given timestamp.

    Uses COALESCE(overall_score, quality_score) for ranking — new articles
    with five-dimensional scores get priority, old articles fall back to
    the legacy quality_score. Returns up to 50 candidates for downstream
    LLM curation; top_n controls the dedup output limit.
    """

    queue = TaskQueue(str(DB_PATH))
    conn = queue._conn

    rows = conn.execute(f"""
        SELECT {_COARSE_FILTER_COLUMNS}
        FROM ingest_tasks t
        JOIN ingest_results r ON r.task_id = t.id
        WHERE t.status = 'done'
          AND r.quality_score >= ?
          AND t.completed_at > ?
          AND {_pub_date_filter(7)}
        ORDER BY COALESCE(r.overall_score, r.quality_score) DESC
        LIMIT 50
    """, (min_quality, since_ts))

    candidates = [_row_to_article(row) for row in rows]
    queue.close()

    # Sort by effective score (quality × recency decay)
    candidates.sort(key=_effective_score, reverse=True)

    # Dedup by topic similarity
    selected = []
    for art in candidates:
        is_dup = False
        for existing in selected:
            if topic_similarity(art, existing) > dedup_threshold:
                is_dup = True
                break
        if not is_dup:
            selected.append(art)
        if len(selected) >= top_n:
            break

    return selected


def get_curated_articles(
    days: int = 7,
    min_quality: float = 0.4,
    top_n: int = 10,
    dedup_threshold: float = 0.68,
) -> list[dict]:
    """Fetch and rank articles by multi-dimensional quality score.

    Uses COALESCE(overall_score, quality_score) for ranking — new articles
    with five-dimensional scores get priority, old articles fall back to
    the legacy quality_score. Returns up to 50 candidates from SQL;
    top_n controls the dedup output limit.

    Callers that need the full candidate pool for LLM curation should pass
    top_n=50; callers that want a final list directly should pass the
    desired output size.
    """

    queue = TaskQueue(str(DB_PATH))
    conn = queue._conn

    today = TZ.today()
    cutoff = today - timedelta(days=days)
    cutoff_str = cutoff.strftime("%Y-%m-%d")

    rows = conn.execute(f"""
        SELECT {_COARSE_FILTER_COLUMNS}
        FROM ingest_tasks t
        JOIN ingest_results r ON r.task_id = t.id
        WHERE t.status = 'done'
          AND r.quality_score >= ?
          AND t.completed_at >= ?
          AND {_pub_date_filter(days)}
        ORDER BY COALESCE(r.overall_score, r.quality_score) DESC
        LIMIT 50
    """, (min_quality, cutoff_str))

    candidates = [_row_to_article(row) for row in rows]
    queue.close()

    # Sort by effective score (quality × recency decay)
    candidates.sort(key=_effective_score, reverse=True)

    # Dedup by topic similarity
    selected = []
    for art in candidates:
        is_dup = False
        for existing in selected:
            if topic_similarity(art, existing) > dedup_threshold:
                is_dup = True
                break
        if not is_dup:
            selected.append(art)
        if len(selected) >= top_n:
            break

    return selected


def _resolve_source(filepath: str) -> str:
    """Extract source/author from raw file frontmatter."""
    try:
        with open(filepath, encoding="utf-8") as f:
            content = f.read(2048)
        if content.startswith("---"):
            end = content.find("---", 3)
            if end != -1:
                for line in content[3:end].strip().splitlines():
                    if line.startswith("source:"):
                        return line.split(":", 1)[1].strip().strip('"\'')
    except Exception:
        pass
    return ""


def _source_diversity(articles: list[dict]) -> dict:
    """Compute source diversity metrics for a list of articles.

    Returns:
        dict with keys: unique_sources, max_source_ratio, simpson_d
        simpson_d = 1 - sum(p_i^2), where p_i is the proportion of articles
        from source i. 0 = all from one source, 1 = perfectly even.
    """
    from collections import Counter

    sources = Counter()
    for art in articles:
        src = _source_identity(art)
        sources[src] += 1

    n = len(articles)
    if n == 0:
        return {"unique_sources": 0, "max_source_ratio": 0, "simpson_d": 0}

    max_ratio = max(sources.values()) / n if sources else 0
    simpson_d = 1 - sum((c / n) ** 2 for c in sources.values())

    return {
        "unique_sources": len(sources),
        "max_source_ratio": round(max_ratio, 2),
        "simpson_d": round(simpson_d, 3),
    }


def _url_from_frontmatter(filepath: str) -> str:
    """Read the `url:` field from a raw article's frontmatter.

    rss-fetch.py writes `url: <link>` into every raw markdown file's
    frontmatter. Returns "" when the file is missing or has no url —
    digest formatting then degrades to plain text titles.
    """
    if not filepath:
        return ""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            if f.readline().strip() != "---":
                return ""
            for line in f:
                line = line.rstrip("\n")
                if line.strip() == "---":
                    break
                if line.startswith("url:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        return ""
    return ""


def _source_identity(art: dict) -> str:
    """True source of an article: its URL domain, falling back to feed name.

    Feed names are unreliable for link blogs (e.g. Daring Fireball): their
    feed items point to articles living on other sites (birchtree.me,
    trackables.app, ...). The URL domain is the real source — what diversity
    metrics and per-source capping must count. Returns "" when neither the
    URL nor a feed name is available.
    """
    url = art.get("url") or _url_from_frontmatter(art.get("filepath", ""))
    if url:
        try:
            netloc = urlparse(url).netloc.lower().split(":")[0]
        except ValueError:
            netloc = ""
        if netloc:
            return netloc[4:] if netloc.startswith("www.") else netloc
    return _resolve_source(art.get("filepath", ""))


def _enforce_source_diversity(selected: list[dict], pool: list[dict],
                              top_n: int, max_per_source: int) -> list[dict]:
    """Hard per-source cap on the final selection, with score-ordered backfill.

    The prompt's soft source-diversity guidance loses to 'must fill top_n'
    when a prolific source dominates the candidate pool (2026-09-08: 5/9
    articles from simonwillison.net). This is the deterministic guarantee
    the prompt cannot provide.

    - Walk `selected` in rank order, keep articles while their source
      (URL domain) is under `max_per_source`.
    - Backfill from `pool` (score-ordered, includes `selected`) until
      `top_n`, respecting the same cap.
    - Backfilled entries get _curation_reason='补充入选' (hidden in the
      digest by the existing display filter).
    - If no eligible backfill candidate remains, the capped size is the
      final size: the diversity cap is a hard constraint and wins over
      the top_n target.
    """
    kept: list[dict] = []
    counts: dict[str, int] = {}
    seen: set = set()
    for art in selected:
        seen.add(art.get("filepath") or id(art))
        src = _source_identity(art)
        if counts.get(src, 0) < max_per_source:
            kept.append(art)
            counts[src] = counts.get(src, 0) + 1
    for art in pool:
        if len(kept) >= top_n:
            break
        key = art.get("filepath") or id(art)
        if key in seen:
            continue
        src = _source_identity(art)
        if counts.get(src, 0) < max_per_source:
            art["_curation_reason"] = "补充入选"
            kept.append(art)
            counts[src] = counts.get(src, 0) + 1
            seen.add(key)
    return kept


def _format_digest(articles: list[dict], subtitle: str,
                   degraded: bool = False, degrade_reason: str = "") -> str:
    """Format a list of articles into a concise digest string.

    Design: one entry = title + source + 2-3 sentence summary + curation reason.
    Titles hyperlink to the original article when its URL is available
    from the raw frontmatter; otherwise they degrade to plain text.
    No metadata soup, no redundant subtitle lines, no emoji noise.
    """
    if not articles:
        return "📭 暂无新文章。"

    today_str = TZ.today().isoformat()
    lines = [f"🧠 **Cognitive Flywheel 洞见精选** ({today_str})", ""]

    if degraded:
        lines.append(f"⚠️ **降级模式**: {degrade_reason or 'LLM 精选未执行'}")
        lines.append("")

    lines.append(f"_{subtitle} | Top {len(articles)}_")

    for i, art in enumerate(articles, 1):
        source = _source_identity(art)
        source_attr = f" — {source}" if source else ""

        # Prefer LLM-generated Chinese title; fall back to original
        chinese_title = art.get("_chinese_title", "")
        original_title = art.get("title", "")

        url = art.get("url") or _url_from_frontmatter(art.get("filepath", ""))

        def _link(text: str) -> str:
            return f"[{text}]({url})" if url else text

        # Prefer LLM-generated one-line summary; fall back to DB summary
        short_summary = art.get("_short_summary", "")
        summary = short_summary if short_summary else art.get("summary", "")
        if len(summary) > 200:
            summary = summary[:200] + "…"

        lines.append("")
        if chinese_title:
            lines.append(f"**{i}. {_link(chinese_title)}**")
            lines.append(f"原文：{original_title}{source_attr}")
        else:
            lines.append(f"**{i}. {_link(original_title)}**{source_attr}")
        if url:
            # 裸链接：Telegram 复制文本时超链接 URL 会丢失，裸 URL 既可点又可复制
            lines.append(f"🔗 {url}")
        if summary:
            lines.append(f"{summary}")

        reason = art.get("_curation_reason", "")
        if reason and reason != "补充入选" and reason != "自动入选（候选不足）":
            lines.append(f"🎯 {reason}")

    return "\n".join(lines)


# ── LLM Curation ──────────────────────────────────────────────

_CURATION_SYSTEM_PROMPT = """You are the chief editor of a daily technology reading list for engineers and technical decision-makers.

Your task: exercise editorial judgment — select the entries genuinely worth the reader's time.

Standards:
1. Insight depth — the reason for each pick must answer "what does the reader gain or what judgment changes", not "what happened".
2. Topic discipline — never two entries on the same event.
3. Same-source discipline — when several entries share one source, compare them one by one and keep only the strongest.
4. Audience common sense — exclude marketing pieces and hyper-niche minutiae.

Quantity: target 5-8 entries (hard cap and any reviewer instructions are stated in the task). When genuinely strong candidates are scarce, output only the entries that meet the bar and state the supply situation in the last reason.

For each selected article, provide a concise reason in Chinese explaining what the reader gains.

Output strictly as JSON, no markdown fences, no extra text."""


def _build_curation_prompt(candidates: list[dict], top_n: int, revision_notes: str = "") -> str:
    """Build the editorial selection prompt for LLM curation.

    2026-09-08 policy (Bruce): selection is editorial judgment, not quota —
    target 5-8 entries, quality governs, and the draft is audited by the
    mandatory editorial review gate (checklists/editorial-review.md).
    """
    lines = [
        f"从以下 {len(candidates)} 篇候选文章中，选出真正值得读者花时间阅读的文章。",
        f"目标数量：5-8 篇（硬上限 {top_n} 篇）。高质量候选不足 5 篇时，只输出真正达标的条目，并在最后一条的 reason 中注明当日供给状况。",
        "",
        "⚠️ 编辑规则：",
        "- 主题锚：只选与 AI/科技直接相关的文章；纯商业/政治/社会题材不得入选，除非其论证核心依赖科技或 AI 因素",
        "- 洞察优先：只选有深度分析或独到见解的文章，跳过纯新闻报道和表面资讯",
        "- 同一事件/话题最多只选1篇（多篇报道同一新闻时，选质量最高的一篇）",
        "- 同一来源（按文章所属网站域名计）出现多篇时，逐篇比较、择优保留",
        "- 排除受众极窄的内容（如某个小工具的 UI 微调）",
        "- reason 必须回答‘读者读到它获得了什么/改变了什么判断’，而非‘发生了什么’",
        "- 取舍说明：候选池中若有与入选条目同题材的高分落选稿，必须在对应入选条目的 reason 末尾用『取舍：』注明为何选此篇而非彼篇",
        "",
        "每篇需要提供：",
        "- chinese_title: 中文标题（翻译原文标题或用一句话概括主旨，15-30字）",
        "- short_summary: 一句话摘要（核心观点，让读者一眼看懂这篇文章在说什么）",
        "- reason: 入选理由（一句话，说明核心价值）",
        "",
        "--- 候选文章 ---",
        "",
    ]

    for i, art in enumerate(candidates, 1):
        title = art.get("title", "Untitled")
        summary = (art.get("summary") or "")[:200]
        category = art.get("category", "")
        tags = ", ".join(art.get("tags", [])[:5])

        # Five-dimensional quality scores
        score_parts = []
        for dim, label in [
            ("info_density", "信息密度"),
            ("analytical_depth", "分析深度"),
            ("uniqueness", "独特性"),
            ("novelty", "新颖性"),
            ("timeliness", "时效性"),
        ]:
            val = art.get(dim)
            if val is not None:
                score_parts.append(f"{label}={val:.2f}")
        scores_str = ", ".join(score_parts) if score_parts else "N/A"

        lines.append(f"[{i}] 标题: {title}")
        lines.append(f"    摘要: {summary}")
        lines.append(f"    分类: {category} | 标签: {tags}")
        lines.append(f"    质量分: {scores_str}")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("请返回 JSON 格式：")
    lines.append(
        '{"selections": [{"rank": 1, "title": "原始英文标题", "chinese_title": "中文标题", "short_summary": "一句话摘要", "reason": "入选理由"}, ...]}'
    )
    lines.append("")
    if revision_notes:
        lines.append("上一轮编辑评审意见（必须逐条落实）：")
        lines.append(revision_notes)
        lines.append("")

    lines.append("只返回 JSON，不要有其他内容。")

    return "\n".join(lines)


def _parse_llm_curation(content: str) -> Optional[list[dict]]:
    """Parse LLM curation response into selections list."""
    # Clean markdown fences
    content = re.sub(r"^```(?:json)?\s*\n?", "", content)
    content = re.sub(r"\n?```\s*$", "", content)
    content = content.strip()

    parsed = None
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        json_match = re.search(r"\{[\s\S]*\}", content)
        if json_match:
            try:
                parsed = json.loads(json_match.group())
            except json.JSONDecodeError:
                pass

    if parsed and isinstance(parsed, dict):
        return parsed.get("selections", [])

    return None


def _resolve_curation_api_key(provider: str = None) -> str:
    """Resolve API key for LLM curation. Raises CuratorError if unavailable.

    Contract: LLM curation REQUIRES a valid API key. If none is available,
    we fail fast with a clear error rather than silently degrading.
    """
    from ingest.providers import get_provider, resolve_api_key, default_provider

    if provider is None:
        provider = default_provider()
    prov = get_provider(provider)
    key_profile = prov.get("key_profile", provider)

    try:
        return resolve_api_key(key_profile)
    except KeyError as e:
        raise CuratorError(
            f"LLM curation unavailable: no API key for provider "
            f"'{provider}' (key_profile='{key_profile}'). "
            f"Set env LOOM_API_KEY_{key_profile.upper().replace('-', '_')} "
            f"or ensure OpenClaw auth store has '{key_profile}:default'."
        ) from e


def _resolve_tier(provider: str = None) -> list:
    """LLM 调用梯队：显式 provider > 配置 providers.max > 默认 provider。"""
    from ingest.providers import default_provider, max_providers
    if provider:
        return [{"name": provider}]
    raw = max_providers()
    tier = [{"name": e["provider"], "model": e.get("model"),
             "reasoning_effort": e.get("reasoning_effort")} for e in raw]
    if not tier:
        tier = [{"name": default_provider()}]
    return tier


def _build_openai_payload(prov: dict, model: str, system_prompt: str,
                          user_prompt: str, max_tokens: int) -> dict:
    """OpenAI 格式 payload；按 provider 配置透传 reasoning_effort/thinking。"""
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": max_tokens,
    }
    if prov.get("reasoning_effort"):
        payload["reasoning_effort"] = prov["reasoning_effort"]
    if prov.get("thinking") == "enabled":
        payload["thinking"] = {"type": "enabled"}
    return payload


def llm_curate(
    candidates: list[dict],
    top_n: int = 10,
    provider: str = None,
    timeout: int = None,
    revision_notes: str = "",
) -> list[dict]:
    """Use LLM to curate the final reading list from coarse-filtered candidates.

    2026-09-09 (Bruce): provider 未显式指定时走 Max 梯队（providers.max 顺位，
    逐个尝试）；全部失败才抛出 CuratorError。
    """
    if timeout is None:
        timeout = curation_timeout()
    tier = _resolve_tier(provider)
    last_err = None
    for entry in tier:
        try:
            return _llm_curate_once(candidates, top_n, entry, timeout, revision_notes)
        except CuratorError as e:
            last_err = e
            _log_event("curation_tier_fallback", provider=entry.get("name"),
                       detail=str(e)[:120])
    raise last_err


def _llm_curate_once(
    candidates: list[dict],
    top_n: int,
    entry: dict,
    timeout: int = 120,
    revision_notes: str = "",
) -> list[dict]:
    """单次 LLM 精选（单一 provider 尝试）。"""
    if not candidates:
        return []

    # Even when candidates <= top_n, we still call LLM for:
    # 1. Source diversity re-ordering (DF dominance prevention)
    # 2. Chinese titles, short summaries, curation reasons
    # 3. Topic de-duplication within the small set
    # The LLM prompt already says "候选不足时全部入选" so it won't drop articles.

    # ── Pre-condition: API key MUST be available ──
    from ingest.providers import get_provider
    name = entry["name"]
    prov = get_provider(name)
    api_key = _resolve_curation_api_key(name)
    base_url = prov["base_url"]
    model = entry.get("model") or prov["model"]
    max_tokens = prov["max_tokens"]
    api_format = prov["api"]
    auth_header = prov["auth_header"]

    _log_event("curation_started", candidates=len(candidates),
               top_n=top_n, provider=name, model=model)

    user_prompt = _build_curation_prompt(candidates, top_n, revision_notes=revision_notes)

    if api_format == "anthropic":
        url = f"{base_url}/v1/messages"
        payload = {
            "model": model,
            "system": _CURATION_SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_prompt}],
            "max_tokens": max_tokens,
        }
    else:
        url = f"{base_url}/chat/completions"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": _CURATION_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": max_tokens,
            "temperature": 0.3,
            "stream": False,
        }
        if prov.get("reasoning_effort"):
            payload["reasoning_effort"] = prov["reasoning_effort"]
        if prov.get("thinking") == "enabled":
            payload["thinking"] = {"type": "enabled"}

    # ⛔ NEVER use ProxyHandler({}) — Mimo SGP requires system HTTPS_PROXY
    req = urllib.request.Request(url, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_format == "anthropic":
        req.add_header(auth_header, api_key)
        req.add_header("anthropic-version", "2023-06-01")
    else:
        req.add_header("Authorization", f"Bearer {api_key}")

    data = json.dumps(payload).encode("utf-8")

    max_retries = 3
    last_error = None

    for attempt in range(max_retries + 1):
        try:
            with urllib.request.urlopen(req, data, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                result_json = json.loads(raw)

            if api_format == "anthropic":
                content = "\n".join(
                    b["text"]
                    for b in result_json.get("content", [])
                    if b.get("type") == "text"
                )
            else:
                content = (
                    result_json.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                )

            selections = _parse_llm_curation(content)
            if not selections:
                _log_event("curation_failed", reason="no_valid_selections",
                           candidates=len(candidates))
                raise CuratorError(
                    "LLM curation returned no valid selections"
                )

            # Map selections back to candidate articles by title
            result = []
            seen_titles = set()
            for sel in selections:
                rank = sel.get("rank", len(result) + 1)
                sel_title = sel.get("title", "")
                reason = sel.get("reason", "")

                # Find matching candidate (case-insensitive substring match)
                matched = None
                for art in candidates:
                    art_title = art.get("title", "")
                    if art_title and art_title not in seen_titles:
                        if (
                            sel_title.lower() in art_title.lower()
                            or art_title.lower() in sel_title.lower()
                        ):
                            matched = art
                            seen_titles.add(art_title)
                            break

                if matched:
                    matched["_curation_rank"] = rank
                    matched["_curation_reason"] = reason
                    matched["_chinese_title"] = sel.get("chinese_title", "")
                    matched["_short_summary"] = sel.get("short_summary", "")
                    result.append(matched)

            if result:
                div = _source_diversity(result)
                _log_event("curation_success", selected=len(result),
                           unique_sources=div["unique_sources"],
                           max_source_ratio=div["max_source_ratio"],
                           simpson_d=div["simpson_d"])
                return result
            else:
                _log_event("curation_failed", reason="no_title_matches",
                           candidates=len(candidates))
                raise CuratorError(
                    "LLM curation could not match any selections to candidates"
                )

        except urllib.error.HTTPError as e:
            last_error = f"HTTP {e.code}"
            if e.code == 429 and attempt < max_retries:
                wait = min(30 * (attempt + 1), 120) * (0.5 + random.random())
                print(
                    f"  ⚠️ Curation 429 → retry in {wait:.0f}s "
                    f"({attempt + 2}/{max_retries + 1})",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue
            elif e.code >= 500 and attempt < max_retries:
                wait = min(10 * (attempt + 1), 60) * (0.5 + random.random())
                print(
                    f"  ⚠️ Curation {e.code} → retry in {wait:.0f}s",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue
            break

        except (
            urllib.error.URLError,
            ConnectionError,
            TimeoutError,
            OSError,
        ) as e:
            last_error = f"{type(e).__name__}: {e}"
            if attempt < max_retries:
                wait = min(10 * (2**attempt), 60) * (0.5 + random.random())
                print(
                    f"  ⚠️ Curation network → retry in {wait:.0f}s "
                    f"({attempt + 2}/{max_retries + 1})",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue
            break

        except CuratorError:
            raise  # Re-raise fail-fast errors

        except Exception as e:
            last_error = str(e)
            break

    _log_event("curation_failed", reason="exhausted_retries",
               attempts=max_retries + 1, last_error=str(last_error))
    raise CuratorError(
        f"LLM curation failed after {max_retries + 1} attempts: {last_error}"
    )


# ── Digest Generation ──────────────────────────────────────────


_EDITORIAL_REVIEW_SYSTEM_PROMPT = """You are the editorial reviewer for a daily technology reading digest.
You are independent from the selector. Audit the draft against the checklist, then issue a verdict.
Be strict: the digest's value is insight density, not coverage.
Output strictly as JSON, no markdown fences, no extra text."""


def _load_editorial_checklist() -> str:
    path = Path(__file__).resolve().parent / "checklists" / "editorial-review.md"
    return path.read_text(encoding="utf-8")


def _parse_review(content: str):
    """Parse reviewer JSON into a verdict dict; None if invalid."""
    content = re.sub(r"^```(?:json)?\s*\n?", "", content)
    content = re.sub(r"\n?```\s*$", "", content).strip()
    parsed = None
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", content)
        if match:
            try:
                parsed = json.loads(match.group())
            except json.JSONDecodeError:
                return None
    if not isinstance(parsed, dict):
        return None
    verdict = parsed.get("verdict")
    if verdict not in ("PASS", "FAIL"):
        return None
    violations = parsed.get("violations") or []
    if not isinstance(violations, list):
        violations = []
    if verdict == "FAIL" and not violations:
        return None  # FAIL without cited evidence is invalid
    return {"verdict": verdict, "violations": violations,
            "revision_instructions": str(parsed.get("revision_instructions", ""))}


def _editorial_review_call(articles: list[dict], candidates: list[dict],
                           checklist_text: str, provider: str = None,
                           timeout: int = 120) -> dict:
    """One editorial-review LLM call. Returns a validated verdict dict.

    Same provider machinery as llm_curate; up to 3 attempts on retryable
    failures. Raises CuratorError when no review can be produced — the
    orchestrator converts that into verdict ERROR (the review is mandatory,
    R7: no silent skip).
    """
    from ingest.providers import default_provider, get_provider  # 局部导入：必须无条件，否则条件分支内导入会使名称在整个函数作用域未绑定
    if provider is None:
        provider = default_provider()
    prov = get_provider(provider)
    api_key = _resolve_curation_api_key(provider)
    base_url = prov["base_url"]
    model = prov["model"]
    max_tokens = prov["max_tokens"]
    api_format = prov["api"]
    auth_header = prov["auth_header"]

    selected_keys = {a.get("filepath") for a in articles}
    unselected = [c for c in candidates if c.get("filepath") not in selected_keys][:10]

    selected_blocks = []
    for i, art in enumerate(articles, 1):
        src = _source_identity(art)
        reason = str(art.get("_curation_reason", ""))[:120]
        summary = str(art.get("_short_summary") or art.get("summary") or "")[:100]
        url = art.get("url") or _url_from_frontmatter(art.get("filepath", ""))
        pub = art.get("pub_date") or ""
        # 完整性审计需要评审员亲眼看到四要素：标题/摘要/链接/来源（2026-09-11 round2 完整性 FAIL 教训）
        selected_blocks.append(
            f"[{i}] {art.get('title', '')} | 来源: {src} | 发布: {pub} | 摘要: {summary} | 链接: {url} | 理由: {reason}"
        )
    unselected_blocks = []
    for i, art in enumerate(unselected, 1):
        score = art.get("overall_score") or art.get("quality_score") or 0
        unselected_blocks.append(f"[{i}] {art.get('title', '')} (score={score:.2f})")

    user_prompt = (
        f"今日 digest 草稿共 {len(articles)} 篇；未入选高分候选 {len(unselected)} 篇（用于机会成本对照）。\n"
        "请按评审清单逐条审计，返回 JSON：\n"
        '{"verdict": "PASS" 或 "FAIL", "violations": [{"check": "检查项名", "detail": "违规明细"}], '
        '"revision_instructions": "FAIL 时的修订指令；PASS 时留空"}\n'
        "PASS 仅当所有检查项通过；FAIL 时 violations 必须逐条引用具体条目。\n"
        "\n--- 评审清单 ---\n" + checklist_text +
        "\n\n--- 草稿条目 ---\n" + ("\n".join(selected_blocks) or "（空）") +
        "\n\n--- 未入选高分候选 ---\n" + ("\n".join(unselected_blocks) or "（无）")
    )

    if api_format == "anthropic":
        url = f"{base_url}/v1/messages"
        payload = {"model": model, "system": _EDITORIAL_REVIEW_SYSTEM_PROMPT,
                   "messages": [{"role": "user", "content": user_prompt}],
                   "max_tokens": max_tokens}
    else:
        url = f"{base_url}/chat/completions"
        payload = {"model": model,
                   "messages": [{"role": "system", "content": _EDITORIAL_REVIEW_SYSTEM_PROMPT},
                                {"role": "user", "content": user_prompt}],
                   "max_tokens": max_tokens}

    req = urllib.request.Request(url, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_format == "anthropic":
        req.add_header(auth_header, api_key)
        req.add_header("anthropic-version", "2023-06-01")
    else:
        req.add_header("Authorization", f"Bearer {api_key}")

    data = json.dumps(payload).encode("utf-8")
    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, data, timeout=timeout) as resp:
                result_json = json.loads(resp.read().decode("utf-8"))
            if api_format == "anthropic":
                content = "\n".join(b["text"] for b in result_json.get("content", [])
                                    if b.get("type") == "text")
            else:
                content = result_json.get("choices", [{}])[0].get("message", {}).get("content", "")
            verdict = _parse_review(content)
            if verdict is not None:
                return verdict
            last_error = "reviewer returned invalid JSON"
        except urllib.error.HTTPError as e:
            last_error = f"HTTP {e.code}"
            if e.code == 429 and attempt < 2:
                time.sleep(min(30 * (attempt + 1), 120))
                continue
            if e.code >= 500 and attempt < 2:
                time.sleep(min(10 * (attempt + 1), 60))
                continue
            break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_error = str(e)[:120]
    raise CuratorError(f"editorial review failed: {last_error}")


def _editorial_review(articles: list[dict], candidates: list[dict],
                      top_n: int = 10, provider: str = None,
                      timeout: int = 120) -> tuple:
    """Mandatory editorial review gate (Bruce, 2026-09-08).

    Second LLM stage: audit the selection draft against
    checklists/editorial-review.md before the digest may ship.

    - PASS  -> draft ships unchanged
    - FAIL  -> one revision round (re-selection carrying the reviewer's
      instructions), then re-review; the revised draft ships only on PASS
    - ERROR -> review infrastructure failure; generate_digest degrades the
      digest (visible banner) so it is reported, not pushed. The review is
      mandatory — failing to review is a push blocker, never a silent skip.
    """
    revised = articles
    try:
        checklist = _load_editorial_checklist()
        review = _editorial_review_call(articles, candidates, checklist, provider, timeout)
    except Exception as e:  # noqa: BLE001 — infra failure must degrade visibly (R7)
        _log_event("editorial_review", verdict="ERROR", detail=str(e)[:120])
        return articles, {"verdict": "ERROR",
                          "violations": [{"check": "评审基础设施", "detail": str(e)[:120]}],
                          "revision_instructions": ""}
    if review["verdict"] != "FAIL":
        return articles, review

    instructions = review.get("revision_instructions", "")
    _log_event("editorial_review", verdict="FAIL", round=1,
               violations=len(review.get("violations", [])))
    try:
        # 修订轮与首轮同 provider：否则 zai 故障时修订轮仍会撞默认档（2026-09-11 夜间事故）
        revised = llm_curate(candidates, top_n=top_n, provider=provider,
                             revision_notes=instructions)
        review = _editorial_review_call(revised, candidates, checklist, provider, timeout)
    except Exception as e:  # noqa: BLE001
        _log_event("editorial_review", verdict="ERROR", stage="revision",
                   detail=str(e)[:120])
        return revised, {"verdict": "ERROR",
                         "violations": [{"check": "修订轮", "detail": str(e)[:120]}],
                         "revision_instructions": instructions}
    _log_event("editorial_review", verdict=review.get("verdict"), round=2,
               violations=len(review.get("violations", [])))
    return revised, review


def generate_digest(
    days: int = 7, top_n: int = 10, use_llm: bool = True
) -> str:
    """Generate a human-readable insight digest.

    Pipeline:
      1. SQL coarse filter → up to 50 candidates (ordered by overall_score)
      2. Topic dedup (built into get_curated_articles)
      3. LLM curation → final Top N

    If LLM curation fails, the output includes a visible ⚠️ degradation banner.
    Silent fallback is forbidden by design.
    """
    _log_event("digest_started", days=days, top_n=top_n, use_llm=use_llm)
    # 2026-09-08: 单源硬上限默认关闭——同源问责由编辑评审关接管；config >0 可重新启用
    max_per_source = int(get_config("curation.max_per_source", 0))

    # Step 1-2: Coarse filter + dedup (returns up to 50 candidates)
    candidates = get_curated_articles(days=days, top_n=50)

    if not candidates:
        _log_event("digest_done", reason="no_candidates")
        return f"📭 最近 {days} 天暂无高质量洞见文章。"

    degraded = False
    degrade_reason = ""

    review = {"verdict": "SKIPPED", "violations": []}

    # Step 3: LLM curation + mandatory editorial review gate (2026-09-08, Bruce)
    if use_llm and candidates:
        try:
            articles = llm_curate(candidates, top_n=top_n)
        except CuratorError as e:
            # ── Visible degradation (NOT silent) ──
            degraded = True
            degrade_reason = str(e)
            _log_event("digest_degraded", reason=degrade_reason,
                       fallback="coarse_filter")
            articles = candidates[:top_n]
        else:
            if max_per_source > 0:
                before_cap = len(articles)
                articles = _enforce_source_diversity(articles, candidates, top_n, max_per_source)
                if len(articles) != before_cap:
                    _log_event("source_diversity_enforced", max_per_source=max_per_source,
                               before=before_cap, after=len(articles))
            articles, review = _editorial_review(articles, candidates, top_n=top_n)
            if review["verdict"] != "PASS":
                degraded = True
                details = "; ".join(
                    f'{v.get("check", "?")}: {str(v.get("detail", ""))[:60]}'
                    for v in review.get("violations", [])[:2]
                )
                degrade_reason = (f"编辑评审{review['verdict']}: {details}"
                                  if details else f"编辑评审{review['verdict']}")
                _log_event("digest_degraded", reason=degrade_reason,
                           stage="editorial_review", articles=len(articles))
    else:
        if not use_llm:
            degraded = True
            degrade_reason = "LLM 精选已禁用 (--no-llm)"
        articles = candidates[:top_n]

    div = _source_diversity(articles)
    _log_event("digest_done", articles=len(articles), review=review.get("verdict"),
               unique_sources=div["unique_sources"],
               max_source_ratio=div["max_source_ratio"],
               simpson_d=div["simpson_d"],
               degraded=degraded)

    return _format_digest(articles, subtitle=f"最近 {days} 天",
                          degraded=degraded, degrade_reason=degrade_reason)


def main():
    parser = argparse.ArgumentParser(
        description="Multi-dimensional Quality Digest for Cognitive Flywheel"
    )
    parser.add_argument(
        "--top", type=int, default=10, help="Number of articles (default: 10)"
    )
    parser.add_argument(
        "--days", type=int, default=7, help="Look back N days (default: 7)"
    )
    parser.add_argument(
        "--min-quality",
        type=float,
        default=0.4,
        help="Minimum quality_score (default: 0.4)",
    )
    parser.add_argument(
        "--since-last",
        action="store_true",
        help="Query articles since last digest timestamp",
    )
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="Skip LLM curation step (coarse filter only)",
    )
    args = parser.parse_args()

    use_llm = not args.no_llm

    if args.since_last:
        since_ts = load_digest_state()
        if since_ts is None:
            days = 1
            candidates = get_curated_articles(
                days=days, min_quality=args.min_quality, top_n=50
            )

            degraded = False
            degrade_reason = ""
            if use_llm and candidates:
                try:
                    articles = llm_curate(candidates, top_n=args.top)
                except CuratorError as e:
                    degraded = True
                    degrade_reason = str(e)
                    articles = candidates[: args.top]
            else:
                if not use_llm:
                    degraded = True
                    degrade_reason = "LLM 精选已禁用 (--no-llm)"
                articles = candidates[: args.top]

            if args.json:
                print(json.dumps(_strip_internal_fields(articles), ensure_ascii=False, indent=2))
            else:
                print(_format_digest(articles, subtitle=f"最近 {days} 天",
                                     degraded=degraded,
                                     degrade_reason=degrade_reason))

            maybe_save_digest_state(articles, degraded)
        else:
            candidates = get_curated_articles_since(
                since_ts, min_quality=args.min_quality, top_n=50
            )

            degraded = False
            degrade_reason = ""
            if use_llm and candidates:
                try:
                    articles = llm_curate(candidates, top_n=args.top)
                except CuratorError as e:
                    degraded = True
                    degrade_reason = str(e)
                    articles = candidates[: args.top]
            else:
                if not use_llm:
                    degraded = True
                    degrade_reason = "LLM 精选已禁用 (--no-llm)"
                articles = candidates[: args.top]

            if args.json:
                print(json.dumps(_strip_internal_fields(articles), ensure_ascii=False, indent=2))
            else:
                if not articles:
                    print(
                        f"📭 自上次摘要以来暂无新文章 (since {since_ts})"
                    )
                else:
                    print(
                        _format_digest(articles, subtitle=f"Since {since_ts}",
                                       degraded=degraded,
                                       degrade_reason=degrade_reason)
                    )

            maybe_save_digest_state(articles, degraded)
    else:
        candidates = get_curated_articles(
            days=args.days, min_quality=args.min_quality, top_n=50
        )

        degraded = False
        degrade_reason = ""
        if use_llm and candidates:
            try:
                articles = llm_curate(candidates, top_n=args.top)
            except CuratorError as e:
                degraded = True
                degrade_reason = str(e)
                articles = candidates[: args.top]
        else:
            if not use_llm:
                degraded = True
                degrade_reason = "LLM 精选已禁用 (--no-llm)"
            articles = candidates[: args.top]

        if args.json:
            print(json.dumps(_strip_internal_fields(articles), ensure_ascii=False, indent=2))
        else:
            print(
                _format_digest(articles, subtitle=f"最近 {args.days} 天",
                               degraded=degraded,
                               degrade_reason=degrade_reason)
            )


if __name__ == "__main__":
    main()
