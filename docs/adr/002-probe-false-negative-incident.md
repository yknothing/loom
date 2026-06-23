# ADR-002: Probe 假阴性事故 — 根因分析与修复方案

**日期**: 2026-06-22
**状态**: Accepted
**严重级别**: P1（反复触发，持续 2+ 周）
**发现者**: Bruce Wayne
**分析**: CEO Agent + 架构师 Subagent + SRE Subagent 交叉评审

---

## 1. 事故概述

smart_runner.sh 的 Mimo probe 机制在过去 2 周内反复触发假阴性，
导致 pipeline 阻断、错误 fallback、cron 超时。probe 本应是防御性设计，
实际却成为系统最大的单点故障。

### 影响时间线

| 日期 | 事件 | 影响 |
|------|------|------|
| 6/13-6/14 | probe 连续 FAIL (Connection reset) | 48h ingest 停滞，fallback 到 Kimi 也大量失败 |
| 6/15 | probe 恢复 OK | 正常运行 |
| 6/18-6/19 | 散发 probe FAIL | digest 降级为 Top 3（无 LLM 精选） |
| 6/21 | 第一次 probe OK (4篇成功)，第二次 probe FAIL (SSL) | pipeline 被 sleep 600s 卡住，cron 超时 |
| 6/22 | 两次 pipeline 运行：第一次异常截断，第二次成功 | 日报延迟 |

### 量化影响

- **Probe 假阴性率**: 27%（8/30 次，全部为网络层错误）
- **可用性损失**: probe 把 Mimo 从 ~99% 可用性拉低到 ~72.5%（SRE 评审）
- **平均每批次浪费**: 2.7 分钟（假阴性 × sleep 600s 的期望值）
- **最长停滞**: 48h（6/13-6/14）

---

## 2. 根因分析

### 2.1 直接原因

Probe 是一个**单次 GET /v1/models 请求**，零容错。任何瞬态网络错误（代理抖动、
TLS 握手超时、Connection reset）都会被判为 "Mimo 不可用"，触发 sleep 600s。

### 2.2 为什么 probe 的失败率 (27%) 远高于实际 ingest 的失败率 (~1%)

三个结构性原因：

1. **样本量差异**: probe 是 1 次请求定生死；worker 每篇文章有 5 次重试 + 指数退避。
   单次请求命中瞬态错误的概率远高于 5 次重试的全失败概率。

2. **端点差异**: probe 打 GET /v1/models（轻量列表端点），
   实际工作打 POST /v1/chat/completions（推理端点）。
   两个端点可能经过不同的负载均衡、路由、速率限制策略。
   probe 通过 ≠ ingest 能成功；probe 失败 ≠ ingest 会失败。

3. **网络路径差异（推测）**: probe 在 smart_runner.sh 中用 inline Python
   执行，环境继承可能与 parallel_runner 的 Python 进程不完全一致
   （虽然两者都使用 urllib.request.urlopen + HTTPS_PROXY env）。

### 2.3 深层原因：设计缺陷

**Probe 的错误使用模式**: 把一个 advisory 信号（provider 健康度）当作
authoritative 门控（全停或全行）。正确的设计应该是：

- Probe 失败 → 记录警告 → **继续尝试 ingest** → 让 worker 的重试机制处理瞬态错误
- 只有在实际批次成功率持续低于阈值时，才触发 circuit breaker

### 2.4 为什么这个问题持续 2 周未被发现

1. **错误归因**: 每次看到 "Mimo probe FAIL"，我归因为 "Mimo 集群不稳定"，
   而不是质疑 probe 本身的可靠性。（MEMORY.md 2026-06-07 记录的错误结论）

2. **症状掩盖**: fallback 到 Kimi 时部分文章仍能处理，系统"看起来在运行"，
   只是质量下降（digest 降级、文章缺失），不触发硬告警。

3. **缺乏交叉验证**: 没有人问过"probe 说的 FAIL 和实际 ingest 的成功率一致吗？"
   直到 Bruce 直接指出"Mimo 是正常的"。

4. **修复方向错误**: 我反复在修 probe 的外围（sleep 时间、fallback provider、
   代理配置），从未评估 probe 作为门控机制的根本合理性。

---

## 3. 架构评审结论

### 三方共识

| 评审方 | 核心结论 |
|--------|---------|
| CEO (我) | probe 是不必要的单点故障；worker 重试已覆盖所有设计意图 |
| SRE | 27% 假阴性率不可接受；probe 可靠性 < 被监控系统，违反 SRE 金标准 |
| 架构师 | probe 用错误端点测错误维度；worker.py 在所有维度严格优于 probe |

### Probe 设计意图 vs 实际能力

| 设计意图 | Probe 实际能力 | Worker 已有的更好方案 |
|----------|---------------|---------------------|
| Fast-fail | 单次请求，27% 假阴性 | worker 首次请求即测试真实端点 |
| Auth validation | GET /models 的 auth ≠ POST /chat 的 auth | worker 的 401 分类 = 真实 auth 检测 |
| Rate-limit awareness | GET 不触发推理速率限制 | worker 的 429 分类 + 退避 = 真实限流处理 |

### 架构师评审的纠错

架构师 subagent 声称 probe 代码包含 `ProxyHandler({})`，这是**捏造的**。
实际代码使用 `urllib.request.urlopen()`（走系统代理），不存在 ProxyHandler 绕过。
但最终结论（probe 作为 blocking gate 不合理）仍然成立，只是根因不同。

---

## 4. 修复方案

### 4.1 核心原则

- **不过度设计**: 不移除有价值的 health signal，只移除错误的 blocking 行为
- **用真实数据驱动决策**: 基于实际批次成功率，而非合成探测
- **保留 fast-fail 能力**: 但通过 worker 的首次请求自然实现

### 4.2 改动 1: probe 从 blocking 改为 advisory

**文件**: `scripts/ingest/smart_runner.sh`

Probe 失败时：
- ~~sleep 600s~~
- 改为：打印 ⚠️ 警告，记录到日志，**继续启动 ingest**
- 保留 probe 作为 health signal（可观测性）

### 4.3 改动 2: 基于实际批次成功率的 circuit breaker

在 parallel_runner 的批次完成后，解析 `Done: X | Failed: Y` 输出：
- 失败率 > 50% 且失败数 > 3 → 标记 provider 降级，下一批切 provider
- 连续 2 批次高失败率 → 进入 cooldown（300s）

### 4.4 改动 3: full-pipeline.sh Step 5 降级标记修复

当前代码在 `CuratorError` 时 catch 但不设 `degraded=True`，
导致 LLM 精选失败时 _format_digest 不显示降级 banner。
修复为显式传递 degraded 标记。

---

## 5. 测试方案

### 5.1 单元测试

- `test_probe_advisory.py`: probe 失败时 ingest 仍然启动
- `test_circuit_breaker.py`: 连续高失败率触发 provider 切换
- `test_curator_degraded.py`: CuratorError 时输出包含降级 banner

### 5.2 集成测试 (smoke-test.sh 新增)

- 模拟 probe 超时（mock endpoint）→ 验证 ingest 仍执行
- 模拟批次 100% 失败 → 验证 circuit breaker 触发
- 验证 digest 降级 banner 在 CuratorError 时出现

### 5.3 同行评审

- 代码提交前由独立 agent review
- 验证：不引入新的 ProxyHandler({})、不硬编码值、不绕过代理

---

## 6. 举一反三

### 6.1 同类问题排查

- **reflector.py**: 是否也有类似的 probe/gate 机制？
- **curator.py 的 llm_curate()**: 失败时的 fallback 是否也有 silent degradation？
- **rss-fetch.py**: 单个 feed 失败时是否阻塞其他 feed？

### 6.2 流程改进

1. **Memory 记录规则**: 排查结论必须附带证据链，不能只写结论
2. **架构变更前评审**: 新增 gate/probe/blocking 机制前，必须评估假阳性/假阴性率
3. **监控信号验证**: 任何 health check 上线后，必须跟踪其 false positive/negative 率

---

## 参考

- [SRE 评审报告](../../logs/reviews/sre-probe-review-2026-06-22.md)（subagent 输出）
- [架构师评审报告](../../logs/reviews/arch-review-probe-2026-06-22.md)（subagent 输出，需注意 ProxyHandler 捏造）
- [ADR-001: Curation Quality Redesign](001-curation-quality-redesign.md)
- MEMORY.md → "Mimo 硬性约束"、"反思记录"
