# Prompt 变更前检查清单

> **规则**: 任何 LLM prompt 变更必须先过此清单，再提交。

---

## 一、输出规格

- [ ] 输出数量明确（"必须选满 N 篇"，不是"最多 N 篇"、"可以少选"）
- [ ] 输出字段有完整 JSON schema 示例
- [ ] 没有以下模糊词汇：
  - [ ] 宁缺毋滥
  - [ ] 可以少选 / 可以省略 / 可以跳过
  - [ ] optional / optionally
  - [ ] if possible / if available
  - [ ] preferably / ideally / typically
  - [ ] usually / generally / in most cases
  - [ ] 视情况 / 酌情

## 二、失败处理

- [ ] LLM 返回格式错误时：定义了显式降级行为（不是在代码里静默跳过）
- [ ] LLM 返回数量不足时：定义了显式行为（报错/重试/告警，不是接受不足）
- [ ] 降级必须可见 — 输出中必须包含 ⚠️ banner 或等效标记

## 三、测试

- [ ] 新增/更新了 pytest 语义测试（不只要"不崩溃"，要"行为正确"）
- [ ] `smoke-test.sh` 能检测到这个 prompt 的关键约束被违反
- [ ] 测试覆盖：正常路径 + 失败路径 + 边界条件

## 四、评审

- [ ] 自问：这个 prompt 有没有给 LLM 留"合理化失败"的漏洞？
- [ ] 自问：用户看到 LLM 不遵守这个 prompt 时，会认为是 bug 还是 feature？
- [ ] 如果有"不足时可少选"的意图 → 必须有测试验证触发条件 + 用户通知
- [ ] `bash scripts/guard.sh` 通过
- [ ] `pytest tests/test_curator_quality.py` 通过（如果改的是 curator 相关 prompt）

---

## 反模式速查

以下都是**已被证伪**的设计话术，禁止在新 prompt 中出现：

| 禁止话术 | 为什么被禁止 | 替代方案 |
|----------|-------------|---------|
| 宁缺毋滥 | 把少选伪装成质量选择 | 必须选满 N 篇 |
| 可以少选 | 把 bug 伪装成 feature | 候选不足时报错/告警 |
| 如果内容不足 | 不留痕迹地掩盖失败 | 候选不足时显式标注 ⚠️ |
| 最多 N 篇 | 允许任意小于 N | 必须选满 N 篇 |
| 质量不够可跳过 | 没有定义"质量不够"的阈值 | 有量化阈值 + 有告警 |

---

**参考**: [ADR-004: 理性化反模式](../../docs/adr/004-rationalization-anti-pattern.md)
