"""source_quality: five-dimension scores must survive every ingest path.

2026-12-02: the 66KB long-form article 1033288 finished with all five
dimensions written as 0.0 → overall_score 0.0. Three separate defects:

  * long_form synthesis asked for `multi_quality_score`, but complete_task
    only read top-level `source_quality`, so every long-form article scored 0;
  * the two vocabularies disagree (multi_quality_score has `actionability`,
    source_quality has `novelty`), so a naive rename still loses a dimension;
  * a missing block was written as 0.0 instead of NULL. curator ranks with
    COALESCE(overall_score, quality_score), so 0.0 pins a good article to the
    bottom of the queue instead of falling back to quality_score.
"""

import sqlite3

import pytest

from ingest.task_queue import TaskQueue


def _task_with_file(tmp_path):
    db = tmp_path / "q.db"
    art = tmp_path / "a.md"
    art.write_text("---\ntitle: T\n---\n\nbody")
    q = TaskQueue(str(db))
    q.init_queue([str(art)])
    tid = q._conn.execute("SELECT id FROM ingest_tasks LIMIT 1").fetchone()[0]
    return q, tid


BASE = {"title_zh": "标题", "summary_zh": "摘要" * 30, "category": "ai",
        "tags": ["a", "b"], "key_insights": ["i"], "sentiment": "neutral",
        "quality_score": 0.8}


def _dims(q, tid):
    conn = sqlite3.connect(str(q.db_path))
    try:
        return conn.execute(
            "SELECT info_density, analytical_depth, uniqueness, novelty, "
            "timeliness, overall_score FROM ingest_results WHERE task_id=?",
            (tid,)).fetchone()
    finally:
        conn.close()


class TestQualityMapping:
    def test_top_level_source_quality_is_stored(self, tmp_path):
        q, tid = _task_with_file(tmp_path)
        r = dict(BASE, source_quality={"information_density": 0.9,
                                       "analytical_depth": 0.8,
                                       "uniqueness": 0.7,
                                       "novelty": 0.6,
                                       "timeliness": 0.5})
        q.complete_task(tid, r, "m", 0, 0)
        q.close()
        dims = _dims(q, tid)
        assert dims[:5] == (0.9, 0.8, 0.7, 0.6, 0.5), dims
        assert dims[5] == pytest.approx(0.7), dims

    def test_stage2_multi_quality_score_is_stored(self, tmp_path):
        """Stage-2 / long-form emit multi_quality_score, with actionability."""
        q, tid = _task_with_file(tmp_path)
        r = dict(BASE, multi_quality_score={"information_density": 0.9,
                                           "analytical_depth": 0.8,
                                           "actionability": 0.7,
                                           "uniqueness": 0.6,
                                           "timeliness": 0.5,
                                           "overall": 0.7})
        q.complete_task(tid, r, "m", 0, 0)
        q.close()
        dims = _dims(q, tid)
        assert dims[:5] == (0.9, 0.8, 0.6, None, 0.5), (
            f"multi_quality_score must be mapped; unknown novelty stays NULL: {dims}")
        assert dims[5] is not None, "overall must still be computed from known dims"

    def test_stage1_analysis_source_quality_is_stored(self, tmp_path):
        q, tid = _task_with_file(tmp_path)
        r = dict(BASE, _stage1_analysis={"source_quality": {
            "information_density": 0.4, "analytical_depth": 0.4,
            "uniqueness": 0.4, "novelty": 0.4, "timeliness": 0.4}})
        q.complete_task(tid, r, "m", 0, 0, stage="two_stage")
        q.close()
        dims = _dims(q, tid)
        assert dims[:5] == (0.4, 0.4, 0.4, 0.4, 0.4), dims

    def test_missing_quality_block_is_null_not_zero(self, tmp_path):
        """0.0 would defeat curator's COALESCE(overall_score, quality_score)."""
        q, tid = _task_with_file(tmp_path)
        q.complete_task(tid, dict(BASE), "m", 0, 0)
        dims = _dims(q, tid)
        q.close()
        assert dims[0] is None, f"unknown dims must be NULL, got {dims}"

    def test_missing_quality_is_logged(self, tmp_path, caplog):
        import logging
        q, tid = _task_with_file(tmp_path)
        with caplog.at_level(logging.WARNING):
            q.complete_task(tid, dict(BASE), "m", 0, 0)
        q.close()
        assert any("source_quality" in rec.message for rec in caplog.records), (
            "a missing quality block must be observable, not silent (R10)"
        )


class TestLongFormPromptContract:
    """The synthesis prompt must request the dimensions the writer stores."""

    def _analyses(self, n):
        return [{"segment": i + 1, "source_quality": {"information_density": 0.5}}
                for i in range(n)]

    def test_single_segment_prompt_requests_canonical_block(self):
        from ingest.long_form import cross_segment_synthesis_prompt
        prompt = cross_segment_synthesis_prompt(self._analyses(1))
        assert "source_quality" in prompt, (
            "single-segment synthesis never asked for source_quality, so every "
            "single-segment long article scored 0"
        )
        for key in ("information_density", "analytical_depth", "uniqueness",
                    "novelty", "timeliness"):
            assert key in prompt, f"dimension {key} missing from synthesis prompt"

    def test_multi_segment_prompt_requests_canonical_block(self):
        from ingest.long_form import cross_segment_synthesis_prompt
        prompt = cross_segment_synthesis_prompt(self._analyses(3))
        assert "source_quality" in prompt
        for key in ("information_density", "analytical_depth", "uniqueness",
                    "novelty", "timeliness"):
            assert key in prompt, f"dimension {key} missing from synthesis prompt"

    def test_prompt_skeleton_is_valid_json_example(self):
        """The example block must be parseable so the model can copy its shape."""
        import json
        from ingest.long_form import cross_segment_synthesis_prompt
        prompt = cross_segment_synthesis_prompt(self._analyses(3))
        start = prompt.index("{\n  \"title_zh\"")
        block = prompt[start:prompt.index("\n\n", start)]
        json.loads(block)  # raises if the skeleton is malformed


class TestOverallScoreDerivation:
    """overall_score is derived; 'unknown' must not collapse to 0."""

    def test_all_unknown_dims_leave_overall_null(self, tmp_path):
        q, tid = _task_with_file(tmp_path)
        q.complete_task(tid, dict(BASE), "m", 0, 0)
        dims = _dims(q, tid)
        q.close()
        assert dims[5] is None, (
            f"overall_score must stay NULL when no dimension is known, got {dims[5]}"
        )

    def test_partial_dims_average_over_known_dimensions(self, tmp_path):
        """Two known dims must not be diluted by three unknown ones."""
        q, tid = _task_with_file(tmp_path)
        r = dict(BASE, source_quality={"information_density": 0.4,
                                       "analytical_depth": 0.6})
        q.complete_task(tid, r, "m", 0, 0)
        dims = _dims(q, tid)
        q.close()
        assert dims[:2] == (0.4, 0.6), dims
        assert dims[5] == pytest.approx(0.5), (
            f"average of known dims only, expected 0.5, got {dims[5]}"
        )

    def test_zero_quality_repair_migration_restores_fallback(self, tmp_path):
        """The repair migration must make curator's COALESCE pick quality_score."""
        q, tid = _task_with_file(tmp_path)
        # Simulate the historical failure mode: five zeros, good quality_score
        q._conn.execute("""
            UPDATE ingest_results SET info_density=0, analytical_depth=0,
                   uniqueness=0, novelty=0, timeliness=0, overall_score=0
            WHERE 1=0""")
        q._conn.execute("""
            INSERT INTO ingest_results (task_id, raw_filepath, title_zh, summary_zh,
                category, tags, people, orgs, key_insights, sentiment, quality_score,
                related_topics, raw_llm_response, merge_action, segment_count,
                segments_json, info_density, analytical_depth, uniqueness, novelty,
                timeliness, overall_score)
            VALUES (?, 'f', 't', 's', 'ai', '[]', '[]', '[]', '[]', 'neutral', 0.8,
                    '[]', '', NULL, 1, NULL, 0, 0, 0, 0, 0, 0)
        """, (tid,))
        q._conn.commit()
        db = str(q.db_path)
        q.close()

        import subprocess, sys
        root = str(__import__("pathlib").Path(__file__).resolve().parent.parent)
        subprocess.run([sys.executable, f"{root}/scripts/ingest/migrate_nullify_zero_quality.py",
                        "--apply", "--db", db], check=True, capture_output=True)
        conn = sqlite3.connect(db)
        row = conn.execute(
            "SELECT overall_score, quality_score, "
            "COALESCE(overall_score, quality_score) FROM ingest_results WHERE task_id=?",
            (tid,)).fetchone()
        conn.close()
        assert row[0] is None, f"overall_score must be NULL after repair, got {row[0]}"
        assert row[2] == pytest.approx(0.8), "curator fallback must now use quality_score"

        # Idempotent: a second run must not match the repaired (NULL) row again.
        fresh = subprocess.run(
            [sys.executable, f"{root}/scripts/ingest/migrate_nullify_zero_quality.py",
             "--apply", "--db", db], check=True, capture_output=True, text=True)
        assert "repair 0 row(s)" in fresh.stdout or "repaired 0 row(s)" in fresh.stdout, (
            f"repair must be idempotent, got: {fresh.stdout}"
        )
