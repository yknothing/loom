# ADR-001: Curator 质量评估体系重构

**状态**: 已采纳  
**日期**: 2026-06-16  
**决策者**: Bruce Wayne (产品), CEO Agent (架构)  
**影响范围**: `prompts.py`, `worker.py`, `curator.py`, `ingest_results` schema

---

## 背景

### 问题现象

2026-06-16 晨报出现 10 篇中 9 篇来自 NVIDIA Technical Blog 的霸榜现象。用户反馈不可接受。

### 根因分析

1. **quality_score 区分度不足**：57% 的文章聚集在 0.8，只有 2.4% 达到 0.9。LLM 在真空中打绝对分，缺乏参照系，倾向于给出"安全"的中间值。

2. **insight_density 公式是手调启发式**：`+0.1 for ai category`、`+0.05 per insight` 等权重未经验证，可被游戏。NVIDIA 文章 87% 分类为 `ai`，享受系统性加成。

3. **窄时间窗口放大偏差**：`--since-last` 模式下，如果上次 digest 后只有 NVIDIA 有新内容，即使 curator 正常工作也会出现单源霸榜。

4. **已有更优信号未被使用**：two-stage ingest 产出的 `multi_quality_score`（五维度：information_density, analytical_depth, actionability, uniqueness, timeliness）区分度远好于单一 quality_score，但只有 89/2480 篇文章走了 two-stage 流程，curator 也完全未读取。

### 核心洞察

**无法单纯用指标判断文章优劣。** 质量判断本质上是相对的——需要比较视角。当前系统让 LLM 在真空中打绝对分，然后用手调公式排序，两个环节都不可靠。

---

## 决策

### 架构：三阶段管道

```
┌─ Phase 1: Ingest 内嵌多维评估 ───────────────────────────┐
│  每篇文章 ingest 时，LLM 产出五维度 source_quality：       │
│  • information_density  • analytical_depth                │
│  • uniqueness            • novelty                        │
│  • timeliness                                            │
│  成本：0 额外 LLM 调用（在现有 prompt 中加字段）           │
│  存储：ingest_results 表结构化列 + generated column        │
└──────────────────────────────────────────────────────────┘
                           ↓
┌─ Phase 2: Curator 粗筛 ──────────────────────────────────┐
│  SQL: WHERE overall_score >= 0.5 ORDER BY overall DESC    │
│  LIMIT 30 → topic dedup → 候选集                          │
│  成本：纯 SQL，毫秒级，0 LLM 调用                          │
└──────────────────────────────────────────────────────────┘
                           ↓
┌─ Phase 3: LLM 精选 ──────────────────────────────────────┐
│  将 Top 30 候选（结构化摘要 + 五维分数）喂给 LLM：         │
│  "从以下候选集中选出最值得读的 10 篇。                     │
│   考虑：洞察深度、主题多样性、来源多样性。                 │
│   返回排序列表 + 每篇入选理由。"                           │
│  成本：1 次 LLM 调用/天 (~3000 tokens)                    │
└──────────────────────────────────────────────────────────┘
```

### 关键设计决策

#### D1: 五维分数作为结构化列存储

**决策**：在 `ingest_results` 表添加 5 个 REAL 列 + 1 个 GENERATED ALWAYS AS STORED 的 `overall_score`。

**理由**：
- 这是 LLM 产出的一次事实判断，不是可重算的派生值——与 title、summary 同级
- 查询路径：`ORDER BY overall_score DESC LIMIT 30` vs Python 逐行 `json.loads()` 排序——O(log n) vs O(n)
- 可观测性：`SELECT title, * FROM ingest_results ORDER BY overall_score DESC` 即可审计
- Generated column 避免应用层计算不一致

**替代方案被否决**：
- JSON blob 存储：查询和审计成本高，不符合"事实数据"定位
- 不存储仅内存计算：无法跨 session 复用，无法审计历史

#### D2: single-shot prompt 统一加五维度

**决策**：修改 `ARTICLE_PROMPT_TEMPLATE`，在输出 JSON 中增加 `source_quality` 字段，复用 `ANALYSIS_PROMPT_TEMPLATE` 已有的维度定义。

**理由**：
- 2383 篇 single-shot 文章 vs 89 篇 two-stage——不统一则新旧分数不可比
- 增量 ~80 tokens，不增加 LLM 调用次数
- 定义已在 ANALYSIS_PROMPT 中写好，single-shot 只需引用，不重复

#### D3: 渐进式冷启动

**决策**：新文章有完整五维分数；旧文章用 `COALESCE(overall_score, quality_score)` fallback。

**理由**：
- 2480 篇旧文章无法回溯重新 ingest
- 单维 fallback 区分度更差，天然排在后面，随时间自然淘汰
- 不需要一次性迁移，零风险

#### D4: 新旧并行评估

**决策**：保留旧 `quality_score` 列和旧排序逻辑，新增 `overall_score` 排序逻辑，curator 同时输出新旧两套 Top 10 做 diff。

**理由**：
- 新系统的效果需要数据验证，不能靠直觉
- 评估指标：新旧重叠率、来源多样性（Simpson's D）、Bruce 主观反馈
- 运行一周后基于数据决定是否切

#### D5: LLM 精选步骤的结构化 prompt

**决策**：不给 LLM 看原始文章，只给结构化摘要 + 五维分数 + 标签。要求输出每篇入选理由。

**理由**：
- 输入可控：不会被文笔或标题迷惑
- 输出可审计：每篇有理由，Bruce 可以 challenge
- 可复现：同样输入 → 同样输出，方便调试

---

## 后果

### 正面

- 质量信号从单一维度升级为五维度，区分度显著提升
- LLM 精选步骤利用比较优势，而非绝对打分
- 粗筛纯 SQL，精选每天仅 1 次 LLM 调用，性能影响可忽略
- 结构化列存储使审计和调试成本大幅降低

### 负面

- DB schema 变更（5 列 + 1 generated column），需要 migration
- prompt 长度增加 ~80 tokens，边际成本可忽略
- 新旧并行期间 curator 输出两份结果，需要人工对比

### 风险

| 风险 | 缓解 |
|------|------|
| LLM 精选步骤可能引入新的偏差（如偏好知名来源） | 结构化 prompt + 入选理由审计 |
| 五维分数本身也可能被 LLM miscalibrate | 维度定义具体化（0-1 锚点描述），定期抽查 |
| 冷启动期间旧文章排序不公 | 渐进式，1-2 周自然过渡 |

---

## 参考资料

- 问题发现：2026-06-16 晨报 NVIDIA 9/10 霸榜
- 数据分析：quality_score 分布 57% 聚集在 0.8，multi_quality_score 区分度更好
- 用户反馈："无法单纯地用指标来判断文章的优劣"
- 用户指示："在 ingest 过程中进行切面级别的打分"

---

## 事后分析 (2026-06-16 21:30)

### 上线后发现的三个问题

1. **API key 解析路径不统一**：`smart_runner.sh` 从 gateway 动态注入的 `auth-profiles.json` 读 key，`curator.py` 的 `llm_curate()` 走 `providers.resolve_api_key()` 只查 env var 和 config → 找不到 → 静默失败 → 回退粗筛。
2. **静默降级掩盖失败**：`llm_curate()` 返回 `None` 时 `generate_digest()` 回退到粗筛结果，输出看起来"正常"（10 篇文章），但实际是劣化结果。
3. **冷启动比预期严重**：2495/2496 篇文章 overall_score=NULL，只有 T3 测试的 1 篇有分数。

### 为什么测试未发现

- **环境不对等**：dev shell (gateway exec session, auth-profiles.json 存在) ≠ cron (干净环境, auth-profiles.json 不存在)
- **测试只验证"不崩溃"**：smoke test 检查"digest 文件存在"，不检查"LLM 精选是否执行"
- **checklist 未随功能更新**：新增 LLM 精选步骤后，smoke test 没有加对应的语义检查

### 系统性改进 (已实施)

| 层面 | 改进 | 状态 |
|------|------|------|
| 设计 | `llm_curate()` fail-fast: API key 不可用 → raise CuratorError | ✅ |
| 设计 | 降级可见: `_format_digest()` 输出 ⚠️ 降级模式 banner | ✅ |
| 设计 | 可观测性: 结构化日志 (curation_started/success/failed/degraded) | ✅ |
| 设计 | 来源多样性指标: Simpson's D, max_source_ratio | ✅ |
| 测试 | smoke test 加语义检查: 入选理由存在 + 来源多样性 + auth 可用 | ✅ |
| 流程 | `resolve_api_key()` 统一读 OpenClaw SQLite auth store | ✅ |

### 工程教训

1. **契约优先**：关键函数的依赖（如 API key）必须显式声明 + fail-fast，不能靠隐式假设
2. **降级必须可见**：任何 fallback 都必须在输出中标注，静默降级 = 欺骗
3. **测试即规范**：新功能上线前先更新测试定义"什么是正确"，再写代码
4. **环境对等**：测试必须在类生产环境中跑，不能只在 dev shell 里验证
5. **可观测性不是事后**：关键决策点（如 LLM 精选）必须从第一天就有日志和指标
