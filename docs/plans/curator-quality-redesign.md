# Plan: Curator 质量评估体系重构

**创建**: 2026-06-16 | **状态**: 执行中  
**关联 ADR**: docs/adr/001-curation-quality-redesign.md

---

## 任务分解

### T1: DB Migration — 加五维度列 + generated column
**文件**: `scripts/ingest/task_queue.py` (或独立 migration 脚本)  
**内容**:
- `ALTER TABLE ingest_results ADD COLUMN info_density REAL`
- `ALTER TABLE ingest_results ADD COLUMN analytical_depth REAL`
- `ALTER TABLE ingest_results ADD COLUMN uniqueness REAL`
- `ALTER TABLE ingest_results ADD COLUMN novelty REAL`
- `ALTER TABLE ingest_results ADD COLUMN timeliness REAL`
- `ALTER TABLE ingest_results ADD COLUMN overall_score REAL GENERATED ALWAYS AS ((info_density + analytical_depth + uniqueness + novelty + timeliness) / 5.0) STORED`
- 幂等：`IF NOT EXISTS` 检查
- 验证：`PRAGMA table_info(ingest_results)` 确认列存在

### T2: prompts.py — single-shot 加 source_quality
**文件**: `scripts/ingest/prompts.py`  
**内容**:
- 在 `ARTICLE_PROMPT_TEMPLATE` 输出 JSON 中增加 `source_quality` 字段
- 复用 `ANALYSIS_PROMPT_TEMPLATE` 已有的维度定义，只加字段名和简短说明
- 增量控制在 ~80 tokens
- 验证：`python3 -c "from ingest.prompts import ARTICLE_PROMPT_TEMPLATE; print('source_quality' in ARTICLE_PROMPT_TEMPLATE)"`

### T3: worker.py — 解析 source_quality 写入列
**文件**: `scripts/ingest/worker.py`  
**内容**:
- 在 single-shot 结果解析中提取 `source_quality`，写入 5 个新列
- 兼容旧文章（无 source_quality → 列留 NULL）
- 已有 two-stage 解析逻辑可参考复用
- 验证：跑一篇 ingest，`SELECT info_density, overall_score FROM ingest_results WHERE task_id = <new_id>`

### T4: curator.py — 粗筛用 overall_score
**文件**: `scripts/curator.py`  
**内容**:
- `get_curated_articles()` 和 `get_curated_articles_since()` 的 SQL 改为 `ORDER BY COALESCE(overall_score, quality_score) DESC`
- LIMIT 从 500 降到 50（粗筛只需 Top 50 候选）
- 移除 insight_density 手调公式（或保留仅用于 fallback）
- 验证：`python3 scripts/curator.py --days 7 --top 10` 输出来源分布

### T5: curator.py — LLM 精选步骤
**文件**: `scripts/curator.py` (新增函数)  
**内容**:
- 新增 `llm_curate_top_n(candidates, n=10)` 函数
- Prompt：结构化输入（标题 + 摘要 + 五维分数 + 标签），要求输出排序 + 理由
- 复用现有 provider 配置（默认 mimo）
- 输出格式：每篇含 `rank`, `title`, `reason`
- 验证：手动跑一次，检查输出格式和理由质量

### T6: 集成测试 + 新旧对比
**内容**:
- 跑一次完整 `full-pipeline.sh` 或手动触发 ingest + curator
- 新旧两套 Top 10 对比输出
- 验证来源多样性改善
- 验证 overall_score 分布比 quality_score 更有区分度

---

## 优先级 & 依赖

```
T1 (DB) ──→ T3 (worker) ──→ T6 (集成测试)
    │
T2 (prompts) ──→ T3 (worker)
                    │
T4 (curator粗筛) ──→ T5 (LLM精选) ──→ T6 (集成测试)
```

T1+T2 可并行。T3 依赖 T1+T2。T4 独立。T5 依赖 T4。T6 依赖全部。

---

## 验收标准

1. ✅ 新 ingest 的文章 `ingest_results` 表有非 NULL 的五维分数
2. ✅ `overall_score` generated column 自动计算正确
3. ✅ curator 粗筛用 `COALESCE(overall_score, quality_score)` 排序
4. ✅ LLM 精选步骤产出 10 篇 + 每篇入选理由
5. ✅ 新旧 Top 10 对比：新方案来源多样性 > 旧方案
6. ✅ `guard.sh` 通过
7. ✅ `smoke-test.sh` 通过
