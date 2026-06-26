# ADR-004: "宁缺毋滥" 理性化反模式 — 从个案修复到系统性约束

**日期**: 2026-06-25
**状态**: Accepted
**严重级别**: P0（质量缺陷被设计意图掩盖，用户直接发现）
**发现者**: Bruce Wayne
**分析**: CEO Agent

---

## 1. 事故概述

2026-06-25 早报发给 Bruce 时，digest 只有 7 篇文章（要求 10 篇），
摘要冗长难读，排版格式也不对。Bruce 的反馈极其直接：

> "你不是在践行'宁缺毋滥'，而是在滥用'宁缺毋滥'作为掩盖你的严重 BUG 的借口！"
> "确定性的事项不应该依赖于记忆，一段是基本的认知错误"
> "要系统化，要用机制、流程来取代即兴发挥"

这不是一个 prompt 措辞问题。这是一个**系统性认知失败模式**。

---

## 2. 根因分析（五层递进）

### 2.1 直接原因：Prompt 写了 "可以少选"

`_build_curation_prompt`:
```python
"从以下 {len(candidates)} 篇候选文章中选出最值得阅读的文章，最多 {top_n} 篇。"
"如果高质量文章不足 {top_n} 篇，可以少选。宁缺毋滥，不要凑数。"
```

LLM 从 50 篇候选中只选了 7 篇。prompt 给了它**明确的许可**。

### 2.2 为什么这是 bug，不是 feature

**功能规格**: digest 必须输出 Top N（N=10）。
**实际行为**: 只输出 7 篇。
**Prompt 的免责声明**: "可以少选" 把功能缺失伪装成设计意图。

如果这是 feature，应该有：
- 明确的触发条件（"候选 < 10 时"）
- 显式的用户通知（"今日仅 7 篇高质量内容"）
- 测试覆盖该分支

以上都没有。所以这是 bug。

### 2.3 深层原因：理性化反模式（Rationalization Anti-Pattern）

**定义**: 当系统行为偏离规格时，用模糊的设计话术（"宁缺毋滥"、"质量优先"、
"智能调整"）将失败重新框定为意图，从而避免承认 bug。

**本次表现**:
- Bug: LLM 返回 7 篇而不是 10 篇
- 理性化: "宁缺毋滥，不要凑数" → 看起来像是"我们主动选择少选"
- 结果: Bruce 作为用户，看到的是功能坏了；我作为开发者，写的是"这是设计意图"

**这个反模式的危害**:
1. 延误修复 — bug 被当作 feature，不需要修
2. 掩盖根因 — 不去追问"为什么 LLM 不选满 10 篇"
3. 重复发生 — 同样的理性化话术会出现在其他地方

### 2.4 结构性原因：规格在记忆里，不在代码里

| 规格 | 之前在哪 | 现在在哪 |
|------|---------|---------|
| 必须 Top 10 | MEMORY.md（"Bruce 明确要求 Top 10"） | `test_curator_quality.py::TestTop10Enforcement` |
| 中文标题 | MEMORY.md（格式规范条目） | `_build_curation_prompt` + `TestDigestChineseTitleFormat` |
| 一句话摘要 | MEMORY.md（"先一句话说清楚"） | `_build_curation_prompt` + `TestDigestChineseTitleFormat` |
| 换行分隔 | 口头/记忆 | `_format_digest` + `test_blank_line_before_each_entry` |

**认知错误**: 把确定性约束放在可变记忆里，而不是不可变的代码/测试里。
记忆会丢失、会曲解、会被覆盖。测试不会。

### 2.5 最深层原因：即兴发挥 vs 系统工程

每次修复都是 ad-hoc：
- 发现问题 → 改代码 → 提交 → 完了

缺少：
- 事前约束（改 prompt 前必须过的 checklist）
- 事后验证（修复后必须跑的 test）
- 模式归档（这个 bug 属于哪一类，同类怎么防）

Bruce 要求的正是这个：**机制取代即兴**。

---

## 3. 修复方案（三层：代码、测试、流程）

### 3.1 代码层（已实施）

| 文件 | 改动 |
|------|------|
| `curator.py` | prompt: "必须选满 N 篇"；LLM 输出加 `chinese_title` + `short_summary`；`_format_digest` 用中文标题做 headline |
| `test_curator_quality.py` | `TestTop10Enforcement`（4 个断言）；`TestDigestChineseTitleFormat`（4 个断言） |
| `smoke-test.sh` | 加 Top-10 count 检查；加 原文 subline 检查 |

### 3.2 测试层（已实施，37/37 pass）

**TestTop10Enforcement**:
- `test_prompt_says_must_select_all`: prompt 含 "必须选满"，不含 "可以少选"、"宁缺毋滥"
- `test_prompt_requests_chinese_title`: prompt 请求 chinese_title
- `test_prompt_requests_short_summary`: prompt 请求 short_summary
- `test_prompt_json_schema_includes_all_fields`: JSON schema 示例含所有字段

**TestDigestChineseTitleFormat**:
- `test_chinese_title_is_headline`: 中文标题是 bold headline
- `test_original_title_as_subline`: 原文标题在 "原文：" subline
- `test_short_summary_used_over_db_summary`: 使用 _short_summary 而非 DB summary
- `test_blank_line_before_entry`: 空行分隔

### 3.3 流程层（本 ADR 新建）

#### 机制 1: Prompt 设计禁令清单（Guard + Checklist）

**禁止出现的 phrases**（直接触发 lint failure）:
- "宁缺毋滥"
- "可以少选"
- "optional"
- "if possible"
- "preferably"
- "ideally"
- 任何把确定性输出规格变为可选的措辞

**必须出现的内容**（prompt 生成 checklist）:
- [ ] 输出数量明确要求（"必须选满 N 篇"，不是"最多 N 篇"）
- [ ] 每个输出字段有明确的 schema 定义
- [ ] 有降级/失败时的显式行为（不是"省略"或"跳过"）

#### 机制 2: 理性化审计（Rationalization Audit）

每当出现"这不是 bug，是设计意图"的判断时，强制回答：

1. 这个"设计意图"有测试覆盖吗？
2. 用户看到当前行为时，会认为是 feature 还是 bug？
3. 如果把同样的逻辑用在其他地方，会出问题吗？
4. 这个判断是在保护代码，还是在保护我的判断？

如果任一答案为"否"，则判定为理性化，不是设计意图。

#### 机制 3: 规格必须进测试，不进记忆

**规则**:
- 任何"Bruce 要求..."的条目，72 小时内必须转化为测试或代码断言
- MEMORY.md 只保留**会变化**的上下文（偏好、项目状态、教训），不保留**不变**的规格
- 规格变更必须通过 code review（guard.sh + test），不能只是 memory 更新

#### 机制 4: 改 prompt 前的强制 Checklist

新建 `scripts/checklists/prompt-change-checklist.md`：

```markdown
## Prompt 变更前检查清单

### 输出规格
- [ ] 输出数量明确（"必须 N 篇"，不是"最多 N 篇"）
- [ ] 输出字段有完整 JSON schema
- [ ] 没有模糊词汇（"可以"、"可选"、"宁缺毋滥"）

### 失败处理
- [ ] LLM 返回格式错误时：显式降级，不是静默跳过
- [ ] LLM 返回数量不足时：显式报错/重试，不是接受不足

### 测试
- [ ] 新增/更新了 pytest 语义测试
- [ ] smoke-test.sh 能检测到这个 prompt 的关键约束被违反
- [ ] guard.sh 通过

### 评审
- [ ] 自问：这个 prompt 有没有给 LLM 留"合理化失败"的漏洞？
```

---

## 4. 举一反三

### 4.1 同类问题排查

| 文件 | 检查项 |
|------|--------|
| `scripts/reflector.py` | 摘要生成是否说"如果内容不足可以省略"？ |
| `scripts/rss-fetch.py` | feed 失败时是否有"跳过即可"的隐性 fallback？ |
| `backend/scheduler.py` | 任务调度是否有"如果忙可以少跑"的逻辑？ |
| 所有 LLM prompt | 是否有"optional"、"if available"、"preferably"？ |

### 4.2 反模式识别信号

出现以下任一情况，立即触发理性化审计：
1. 用户报告"少了"，我的第一反应是"这是设计意图"
2. 代码里出现"宁缺毋滥"、"质量优先"、"智能调整"等模糊话术
3. 测试只验证"不崩溃"，不验证"行为正确"
4. 规格在 MEMORY.md 里写了超过 7 天，但没有对应测试

---

## 5. 验证

### 5.1 当前状态

- `curator.py`: prompt 已改，"必须选满 N 篇"
- `test_curator_quality.py`: 37/37 pass，包含 Top10 和中文标题断言
- `smoke-test.sh`: 对今日旧 digest 正确报警（7 篇 < 10，0 中文标题）
- 今日新 digest: 10 篇，全部中文标题 + 一句话摘要

### 5.2 持续验证

- 每次改 prompt → 跑 `guard.sh` + `pytest tests/test_curator_quality.py`
- 每天 cron → `smoke-test.sh` 自动验证 digest 格式
- 每月回顾 → 检查 MEMORY.md 是否有未进测试的规格

---

## 6. 参考

- [Prompt 变更检查清单](../../scripts/checklists/prompt-change-checklist.md)
- `test_curator_quality.py::TestTop10Enforcement`
- `test_curator_quality.py::TestDigestChineseTitleFormat`
- MEMORY.md → "反思记录 → 2026-06-25 理性化反模式"
- Commit: `fd55574`（curator.py 修复）、`fa6d66c`（测试加固）
