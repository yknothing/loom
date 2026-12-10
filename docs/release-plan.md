# loom 发布计划（Release Plan）— U1 基线审计

> 作者：U1 审计单元 · 审计日期：2026-12-03 · 基线 HEAD：`e5db39d` · 状态：**U1 完成，待 Bruce 对 §6 决策备忘录否决/确认**
> 本文是 U2–U6 的唯一依据。每条论断附命令证据（`$` 前缀 = 审计时实际执行的命令，输出为摘录）。
> 审计全程只读：未调真实 LLM、未写 crontab、未动 providers.default；唯一写入为本文件。

---

## 0. 基线快照（Bar 证据）

| 项 | 值 | 证据 |
|---|---|---|
| HEAD | `e5db39d test: wall off production paths and the network from the whole suite` | `$ git log --oneline \| head -1` |
| 工作树 | 审计前干净（`git status --short \| wc -l` → `0`） | 同上 |
| pytest | **703 passed, 4 skipped in 78.99s** | `$ uv run --with pyyaml --with feedparser --with pytest --with pytest-timeout python3 -m pytest tests -q --timeout=90` → 末行 `703 passed, 4 skipped in 78.99s (0:01:18)` |
| 测试文件 | 39 个 `test_*.py`（`ls tests/test_*.py \| wc -l` → 39） | 与已知一致 |
| guard.sh | **0 violations** | `$ bash scripts/guard.sh` → `🛡️  All guards passed (0 violations)` |
| git tag | 无（`$ git tag \| head` → 空） | 无版本历史 |
| 打包文件 | 无 pyproject/setup.py/setup.cfg/VERSION/CHANGELOG/LICENSE（`ls` 全部 No such file） | README 的 `pip install git+...` 不可用 |
| 真实 DB | done=6237, failed=353, pending=0 | `select status,count(*) from ingest_tasks group by status` |
| raw 文章 | 5723 个 .md（frontmatter source 可解析）；pipeline 日志口径 5497（仅 raw/rss） | 见 §3.2 |
| feeds | 117 条（`config/rss-feeds.yml` `len(feeds)`=117） | README 未写数字；STATUS 写 38 |
| 远端 | `origin https://github.com/yknothing/loom.git` | `$ git remote -v` |

---

## 1. 审计矩阵：文档声称 vs 实际行为 vs 测试覆盖

测试数按 `pytest --collect-only` 每文件计数；「生产路径」指 `pipeline_runner.py`（生产实际入口，见 §1.13）是否调用。

### 1.1 ingest/worker.py（1212 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 文档声称 | 模块 docstring：「Supports two modes: Single-shot / Two-stage」；README 组件表：「single/two-stage/long-form 三种模式」 | `$ python3 -c "ast.get_docstring(...)"` → 仅列两种模式 |
| 实际行为 | 三种模式都在：`_long_form_call`（L503）；DB stage 分布 single=6493 / two_stage=89 / long_form=8 | `$ select stage,count(*) from ingest_tasks group by 1` |
| 不一致 ① | docstring 漏 long_form（README 对、docstring 错） | 同上 |
| 不一致 ② | long_form 失败**全部记为 stage='single'**：353 条 failed 的 stage 全是 single，但其中 31 条 error_message 以 `long_form` 开头 | `select stage,count(*) from ingest_tasks where status='failed' group by 1` → `('single', 353)` |
| 测试覆盖 | test_llm_ingest 29 + test_two_stage_ingest 31 + test_worker_parse_retry 5 + test_model_tier 8 + test_prompt_caching 12 + test_daemon_mode 34；**全部 mock LLM**（`tests/test_mimo_smoke.py` 需 `--run-smoke` 才打真实 API，默认 skip） | `grep -n "run-smoke" tests/*.py` |
| 缺口 | 无「真实长文 → long_form → 落库 segment_count>1」的 e2e；生产 8 条 long_form 成功全部在 2026-06-08/09，之后零成功 | `select ... where r.segment_count>1` → 8 行，completed_at 全为 06-08~06-09 |

### 1.2 ingest/long_form.py（318 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 文档声称 | docs/STATUS.md L24：「Long-form Ingest ❌ 不可用」；BUG-001 说 outline 反复 SSL disconnect | `$ grep -n "long_form\|不可用" docs/STATUS.md` |
| 实际行为 | 代码路径完整：`generate_outline_prompt`（L47）、`segment_by_outline`（L163）；worker 有 outline 解析失败→fallback chunking 的降级链（worker L597/608/618 `stage="long_form_outline_fallback"`） | `$ grep -n "def \|outline" scripts/ingest/long_form.py` |
| 结论 | **STATUS 结论在代码层已过时**，但**生产层不成立**：近 3 个月 long_form 失败 31 条（22 permanent + 8 recoverable + 1 permanent other），成功 0 | §3.3 |
| 真实缺陷 | 22 条 `long_form validation: too many key_insights` 失败。`validator.normalize_result`（L39）会把 key_insights 软裁剪到 10，`validate_result` L59 也调它，但生产仍在报 `too many key_insights` —— 说明 long_form 合成路径（worker L872）传给 validate 的对象没先被 normalize，或 normalize 在 validate 之后才跑。**U5 需读 L860-880 复核并修** | `select count(*) ... error_message like 'long_form%' and lower(error_type)='permanent'` → 23（22 条 key_insights 超限） |

### 1.3 ingest/task_queue.py（519 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 文档声称 | docstring 自称「queue.py」（文件名漂移）；「Atomic state transitions / Dedup by filepath」 | `ast.get_docstring` → `queue.py — SQLite-based task queue` |
| 实际行为 | 与声称一致；`filepath TEXT UNIQUE`（schema） | `.schema ingest_tasks` |
| 债 | `pipeline_runs` 表 **0 行**（死表）；`merge_action` 列**全 NULL**（6257 行），只有 `llm-ingest-v2.py` L161 写入，而 v2 不在生产路径 | `select count(*) from pipeline_runs` → 0；`select merge_action,count(*) from ingest_results group by 1` → `(None, 6257)` |
| 测试覆盖 | test_db_migration 13 + test_pipeline_state 22 + test_dlq_recovery 16 + test_daemon_mode 34（共用） | collect-only |
| 缺口 | `ingest_results.task_id` 无索引：审计时一个 NOT EXISTS 子查询 >90s 未返回（已 kill），改用 Python set 比对才拿到结果 | 审计过程记录 |

### 1.4 ingest/concept_merger.py（209 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 文档声称 | 「difflib.SequenceMatcher + tag Jaccard — no LLM」 | docstring |
| 实际行为 | 与声称一致（`_title_similarity` L19 / `_tag_jaccard` L24） | `grep "^def "` |
| 债 | 审查队列 **532 条全是 duplicate_concepts、全 pending、无消费方**（updated 2026-12-03，还在增长） | `$ python3 -c "json.load(review-queue.json)"` → `items 532`、`Counter({'pending': 532})`；`grep -rn "mark_resolved\|clear_resolved" scripts/` → 除定义外**零调用方** |
| 测试覆盖 | test_concept_merger 24 + test_concept_merge_integration 27 | collect-only |

### 1.5 ingest/wiki_writer.py（495 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 实际行为 | `write_ingest_result` L282 经 `_resolve_idea_action` → concept_merger 决定 create/update | `grep "^def "` |
| 测试覆盖 | test_wiki_writer 25 | collect-only |
| 缺口 | 生产 6k+ 结果已落盘，但 merge 统计从未记录（见 1.3），无法从 DB 回答「合并率」 | 同 1.3 |

### 1.6 ingest/review_queue.py（140 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 文档声称 | 「Manages items needing review：duplicate_concepts, contradiction, thin_page, gap, stale_page」 | docstring |
| 实际行为 | 只有 duplicate_concepts 一种在产生（532 条）；contradiction 等类型零条 | `Counter(... reason)` → 仅 duplicate_concepts |
| 债 | 只进不出：`clear_resolved`/`mark_resolved` 无调用方；队列文件 330KB | 同上 |
| 测试覆盖 | test_review_queue 14 | collect-only |

### 1.7 ingest/reflector.py（743 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 文档声称 | README：「跨文章综合分析」是组件之一；`full-pipeline.sh` Step 5b 调用 | `$ grep -n reflector scripts/full-pipeline.sh` → L290/309 |
| 实际行为 | **生产入口 `pipeline_runner.py` 没有 reflector 步骤**：`grep -n "reflector" scripts/pipeline_runner.py` → 0 命中；`reflector-state.json` `last_run: 2026-06-20`；最近 synthesis 页 2026-06-22 | `$ cat data/reflector-state.json`；`ls -lt wiki/ideas \| grep synthesis` |
| 结论 | **reflector 自 2026-06-20 起在生产中静默停跑 5 个多月**。ADR-005 之后生产改走 `pipeline_runner.py`，reflector 没迁过来 | 同上 |
| 测试覆盖 | test_reflector 28（全 mock） | collect-only |

### 1.8 curator.py（1426 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 文档声称 | 三阶段（SQL 粗筛 → 去重 → LLM 精选）；「no API key 时输出 MUST include 降级 banner」 | docstring |
| 实际行为 | 由 `step_digest` 内联调用（pipeline_runner L770），每日 digest 持续产出：wiki/daily 159 个文件，最新 2026-12-03.md；pipeline_state digest completed=281 / failed=21 | `select step,status,count(*) from pipeline_state` |
| 债 | 周报停在 2026-W23（约 25 周无周报） | `ls wiki/daily \| grep "^2026-W" \| tail -2` → `2026-W22.md / 2026-W23.md` |
| 测试覆盖 | test_curator_quality 58 + test_curator_since_last 6 + test_source_quality_mapping 11 + test_pipeline_digest_guards 10 | collect-only |

### 1.9 rss-fetch.py（443 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 实际行为 | fetch 是 pipeline_state 失败最多的步骤之一（failed=15，最近 2026-12-02）；12-03/12-04 JSONL 共 28 次 `pipeline_aborted reason=fetch_failed` | `grep -c fetch_failed logs/pipeline-2026-12-0[34].jsonl` → 20 + 8 |
| 测试覆盖 | test_rss_fetch 37 + test_network_config 11 | collect-only |

### 1.10 daily-digest.py（433 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 文档声称 | docstring：「Generate weekly/monthly digest」；README：「周摘要生成」 | docstring / README |
| 实际行为 | 生产每日产出的是**日**digest（经 curator），weekly 分支约 25 周未产出 | 见 1.8 |
| 测试覆盖 | test_daily_digest 12 + test_smoke_digest_window 9 | collect-only |

### 1.11 wiki-lint.py（367 行）

| 维度 | 内容 | 证据 |
|---|---|---|
| 实际行为 | 只在 `daily-pipeline.sh` L38 以 `\|\| true` 调用（非生产入口），结果无人消费 | `grep -rn "wiki-lint" scripts/*.sh` |
| 测试覆盖 | test_wiki_lint 15 | collect-only |

### 1.12 e2e_check.py（60 行）/ web-fetch.py（196 行）/ runner_lock.py（235 行）/ notify.py（194 行）

| 模块 | 实际行为 | 测试 | 证据 |
|---|---|---|---|
| e2e_check | 校验 e2e-YYYYMMDD.json 形状（fetch/ingest/digest + ok:bool），退出码 0/1/2；纯文件读 | test_smoke_e2e 10 + test_e2e_push 16 | docstring；审计时 `ls logs \| grep -i e2e` → 无文件 |
| web-fetch | 生产在跑（pipeline_runner L568）；state 文件 12-03 04:10 更新 | test_web_fetch 6 | `grep -n "web-fetch" scripts/pipeline_runner.py` |
| runner_lock | `/tmp/loom-smart-runner.lock`；12-03 JSONL 13 次 `pipeline_refused_lock`（锁在生效） | test_runner_lock 19 | `grep -o '"event": "pipeline…lock"' ...` |
| notify | 2026-12-03 事故：测试曾发真实 Telegram；现 conftest 隔离（见 §4.1） | test_notify 16 | `tests/conftest.py` L96-110 注释 |

### 1.13 生产入口与文档入口不一致（贯穿性发现）

`launch-pipeline-detached.sh` L21 与 `schedule-guard.sh` L55 都指向 `pipeline_runner.py`；README/ARCHITECTURE 描述的流程（含 reflector、wiki-lint、contradiction-detect）来自 `full-pipeline.sh` / `daily-pipeline.sh`，这两个脚本**不在生产 cron 链路上**（`crontab -l` 只装了 schedule-guard 与 dlq 两条 loom 行）。U2 必须以 `pipeline_runner.py` 的 step_fetch_rss → step_enqueue → step_ingest → step_sync_vault → step_digest → step_push 为唯一真相重写流程图。

---

## 2. 幻影功能核实

| 声称 | 真相 | 证据 |
|---|---|---|
| README 头条「生产级 Web 控制台（FastAPI + React）」 | **代码存在，但是僵尸**：`backend/`（auth/db/digest/loom_bridge/scheduler/server + 5 routers）与 `frontend/`（React 11 页面）共 3266 行在仓库里，**最后提交 2026-06-11**，6 个月无改动；`backend/tests/` 不在 `tests/` 下、不被测试链跑；`backend/requirements.txt` 钉死 litellm 私有 wheel URL（`customer-assets.emergentagent.com`）和 50+ 传递依赖，与 README「最小依赖」矛盾 | `$ git log -1 --format=%ci -- frontend` → `2026-06-11 09:06:41 +0000`；`$ wc -l backend/*.py backend/routers/*.py frontend/src/**/*.js` → 3266 |
| 侦察说「仓库里不存在」 | **修正**：代码在，但未接入测试、未部署、README 组件表不列它。按「可工作产品」定义是幻影；按「代码存在」定义不是 | 同上 |
| `docs/REQUIREMENTS.md` L149 | 明确写「❌ Web UI」（不做） | `$ grep -n "Web UI" docs/REQUIREMENTS.md` |
| `memory/PRD.md` L22 | 写「[x] Web 控制台全功能」 | 同上 |

→ 三份文档互相矛盾；`memory/test_credentials.md` 被跟踪且含管理员密码（本文不复述其值）。

---

## 3. 真实 DB 只读证据（`/Users/th/GitHub/TechLoom/data/task-queue.db`）

连接方式：`sqlite3.connect("file:...?mode=ro", uri=True)`。注：pipeline 12:10 开跑后，含 join 的读查询被 WAL 阻塞 >90s（已 kill），改用单表查询 + Python set 比对。

### 3.1 DLQ 分类（`$ uv run --with pyyaml python3 scripts/ingest/retry_dlq.py --report` 摘录）

```
- 失败任务总数: 353
| permanent | 316 | 0-0 |
| recoverable | 35 | 0-0 |
| transient | 2 | 0-0 |
```

独立 SQL 复核（大小写归一后一致）：

```sql
select coalesce(error_type,'<NULL>'), count(*) from ingest_tasks where status='failed' group by 1;
-- permanent 315 | recoverable 35 | transient 2 | 'PERMANENT' 1   ← 大小写不一致（1 条历史脏数据）
```

**DLQ 353 按真实成因拆解**（按 error_message 前缀，SQL 计数）：

| 成因 | 条数 | error_type | 性质判断 |
|---|---|---|---|
| `json_parse: content[:200]=...` | **287** | permanent | **可疑**：文件中位 3.4KB、123/287 > 5KB；error-log 同期 JSONDecodeError 699 次，json_quote_repair 每天只修 8-13 次。single-shot 对长文输出被截断 → JSON 不完整 → 判 permanent 永不重试。大概率是**分类错误**（应为 recoverable 或走 long_form） |
| `long_form validation: too many key_insights` | 22 | permanent | 确定性缺陷（见 1.2） |
| `HTTP 400 contentFilter` | 27 | recoverable | 模型内容过滤（code 1301），换 provider 可过 |
| `long_form synthesis failed / parse failed` | 8 | recoverable | 长文合成失败 |
| `HTTP 400 SensitiveContentDetected` | 4 | permanent | 内容审核，不可恢复 |
| `HTTP 429` | 2 | transient | 配额 |
| `Skipped: 132KB article timed out` | 1 | PERMANENT（大写） | 脏数据 1 条 |

时间分布：json_parse 2026-09 起每月 ~100 条（09 月 104 / 10 月 100 / 11 月 57），**持续在产生**，不是历史遗留。

### 3.2 Feed 健康（smoke-test 同算法：按 raw/rss 文件名日期 14 天窗口）

```
smoke_algo: feeds 117  dead_14d 78  alive 39
never_seen_in_raw_rss: 32
```

**修正侦察数字：78（非 80）**。39 个有产出，78 个零产出，其中 **32 个从未产出过任何文章**（Construction Physics, Gwern Branwen, Chip Huyen, Eugene Yan, Lilian Weng, The Morning Paper, antirez.com, dwarkesh.com, Sam Altman, Shunyu Yao ...）。头部集中：Daring Fireball 756 / Netflix Tech Blog 715 / Simon Willison 586 / NVIDIA 457。

### 3.3 long_form 生产证据

```sql
select segment_count, count(*) from ingest_results group by 1;
-- 1→6249 | 13→1 | 14→2 | 18→2 | 19→1 | 30→1 | 60→1     ← 仅 8 条 long_form 成功
select max(completed_at) from ingest_tasks where status='failed' and error_message like 'long_form%';
-- 2026-12-01 00:23:07（permanent, too many key_insights）
```

8 条成功全在 2026-06-08/09；之后 long_form 失败 31 条、成功 0。**「outline 分段+合成早已修复」在代码层成立，在生产层不成立** —— U5 必须用真实长文 e2e 验证。

### 3.4 其他生产证据

| 事实 | 证据 |
|---|---|
| 14 天内 done 286 / failed 7，pending 0 | `select count(*) ... completed_at >= datetime('now','-14 days')` |
| 12-03 20:00 生产 run 摘要 | `Raw files: 5481 → 5497 (+16) / Ingested: 6221 → 6237 (+16) / Failed: 353 / ✅ All steps completed successfully`（`tail pipeline-20261203-200025.log`） |
| pipeline_runs 表 0 行 | 死表 |
| review-queue 532 条全 pending duplicate_concepts | §1.4 |

---

## 4. 质量债核实（侦察事实复核）

| 侦察说法 | 复核结论 | 证据 |
|---|---|---|
| DLQ 353 | ✅ 数字对；但 316 permanent 中 287 是 json_parse，**不该直接归档** | §3.1 |
| 80 个 feeds 零产出 | ⚠️ 实为 **78**，其中 32 从未产出 | §3.2 |
| Mimo key 401 | ⚠️ **过时**：error-log 共 111 条 HTTP_401（55）/402(36)/403(50)，**最后一次 401 是 2026-06-29**；当前 providers.default 是 zai（glm-5.3-flash），Mimo 不在默认链路。不是活跃问题 | `grep '"HTTP_401"' error-log.jsonl \| tail -1` → ts 2026-06-29；`providers.default: zai` |
| 代理路径死但 fetch_order=direct_first 兜底 | ❌ **未能复核**：`grep -n "fetch_order\|direct_first" config/loom.yml scripts/ingest/providers.py scripts/ingest/config.py` → 0 命中。实际机制是 `_apply_no_proxy_hosts`（pipeline_runner L1390）把国内 LLM 域名并入 no_proxy；RSS 抓取走不走代理由系统决定。**U2 需重新侦察** | 同上 |
| pipeline_logger JSONL 未接入 cron run | ❌ **说法不成立**：`logs/pipeline-2026-12-03.jsonl` 首行 `{"ts":"2026-12-03T08:00:23","event":"pipeline_start","run_id":"20261203-080022"}` 与 cron 08:00 的 `pipeline-20261203-080022.log` 对应；含 ingest_task_complete / json_parse_failed / llm_reply_retry 等事件 | `head -c 400 logs/pipeline-2026-12-03.jsonl` |
| 12-03 JSONL 有 147 次 pipeline_start | 补充：14:00–16:00 每分钟多次（测试 run 所致），之后 23:52 起 20 次 `fetch_failed` 中止 | `grep '"pipeline_aborted"' ... \| grep -o '"reason"'` |

### 4.1 新发现（侦察未列）

| # | 发现 | 严重度 | 证据 |
|---|---|---|---|
| N1 | **`config/loom.yml` 被 git 跟踪且含 4 个明文 api_key**（sensenova / sensenova-glm / sensenova-deepseek / volcengine-plan），15 次提交历史、已推送到 GitHub `yknothing/loom`。`.gitignore` 列了该文件但文件早已被跟踪（gitignore 对已跟踪文件无效） | 🔴 **发布阻断** | `$ git ls-files --error-unmatch config/loom.yml` → 输出路径（已跟踪）；`git log --follow -- config/loom.yml \| wc -l` → 15；`git log -p --follow ... \| grep -c "api_key: sk-"` → 4 |
| N2 | `memory/test_credentials.md` 被跟踪，含管理员邮箱+密码 | 🔴 | `$ sed -n 1,6p memory/test_credentials.md`（本文脱敏） |
| N3 | reflector 生产停跑 5 个月（§1.7） | 🟠 | 同上 |
| N4 | review_queue 只进不出，532 条积压（§1.4） | 🟠 | 同上 |
| N5 | json_parse 被判 permanent，287 篇文章永不重试，每月新增 ~100（§3.1） | 🔴 影响正确性 | 同上 |
| N6 | 周报停更约 25 周（§1.8） | 🟡 | 同上 |
| N7 | `backend/requirements.txt` 钉死私有 wheel URL，不可复现 | 🟡 | `grep litellm backend/requirements.txt` |
| N8 | `ingest_results.task_id` 无索引，聚合查询 >90s | 🟡 | 审计过程记录 |
| N9 | STATUS/ARCHITECTURE/REQUIREMENTS 最后更新 2026-06，与 HEAD 差 6 个月 | 🟡 | `grep -n "最后更新" docs/*.md` |

### 4.2 conftest 隔离（不得削弱）

`tests/conftest.py` L113-132 的 autouse fixture `_isolate_production_paths`：设 `LOOM_LOG_DIR`/`LOOM_DATA_DIR` 到 tmp、monkeypatch `pipeline_runner.LOG_DIR/PIPELINE_LOG`、**禁用 `urllib.request.urlopen`**（需要 HTTP 的测试自己 stub）。L14 autouse `_isolate_review_queue` 把 review-queue 路径指到 tmp。本次审计 703 全绿即在此隔离下取得；U2–U6 任何改动不得移除或放宽这两段。

---

## 5. 单元计划（U1 → U6）

预估为净工作时长，含 Bar 验证；每单元 Bar 全满足才可提交。所有单元共同前置：`bash scripts/guard.sh` 0 violations、pytest 全绿（基线 703 passed / 4 skipped，只许增不许减）。

### U1 审计 ✅（本单元）

- **产出**：本文
- **Bar**：guard 0 / pytest 全绿（实测 703 passed / 4 skipped）/ release-plan.md 落盘且矩阵每条有证据 / DLQ 与 feed 证据来自真实 DB 只读 / git 干净、conventional 提交
- **预估**：已完成

### U2 文档对齐现实

- **范围**：README（删 Web 控制台头条、组件表补 runner_lock/notify/e2e_check/web-fetch、删 pip install、测试数改 703、provider 表改 zai/deepseek 实际链路）；STATUS.md 全文重写到 2026-12；ARCHITECTURE 流程图以 pipeline_runner 六步为准；REQUIREMENTS 与 PRD 的 Web UI 矛盾按 D1 二选一；worker docstring 补 long_form；task_queue docstring 文件名；重新侦察代理/fetch 机制并写进 ARCHITECTURE
- **Bar**：
  1. `grep -c "Web 控制台\|FastAPI" README.md` → 0（或仅出现在「路线图/descope」段）
  2. STATUS.md 「最后更新」= 提交日；数字与 §0 快照一致（raw/feeds/tests/DLQ）
  3. ARCHITECTURE 流程图含且仅含 pipeline_runner 的 6 个 step 函数名
  4. README 测试命令 = Bar 里的 uv 命令并写明实际数
  5. guard 0、pytest 全绿、smoke 通过
- **验证**：`bash scripts/guard.sh && uv run --with pyyaml --with feedparser --with pytest --with pytest-timeout python3 -m pytest tests -q --timeout=90 && bash scripts/smoke-test.sh`
- **依赖**：U1；Bruce 对 D1 决策
- **预估**：3–4h

### U3 版本与打包

- **范围**：VERSION、CHANGELOG.md（从 git log 回溯 ADR-001~005 与 12-03 隔离事故）、`pyproject.toml`（只含 scripts/ingest 与 scripts/*.py 生产模块，deps = pyyaml/feedparser + dev pytest/pytest-timeout）、LICENSE、`git tag v1.0.0-rc1`；**backend/ frontend/ 不进发行包**（源码保留）
- **Bar**：
  1. `uv build` 成功；`uv run --isolated --with dist/loom-*.whl python -c "from scripts import ingest"`（或等价）可导入
  2. CHANGELOG 覆盖 ADR-001~005 + git log 中所有 feat/fix
  3. `git tag` 含 v1.0.0-rc1，tag 指向的 commit 通过 guard + pytest
  4. README 安装段可照抄执行
- **验证**：`uv build && uv run --isolated --with ./dist/loom-*.whl python -c "import ingest.worker"`；`git tag -n`
- **依赖**：U2；Bruce 对 D4（版本号）、D2'（密钥处置）决策
- **预估**：4–6h

### U4 质量债清偿

- **范围**（按优先级）：
  1. **N1 密钥**：`git rm --cached config/loom.yml`；Bruce 轮换 4 个 api_key；历史清洗按 D2' 决策；确认 `loom.example.yml` 无真 key
  2. **N2**：`git rm --cached memory/test_credentials.md`，改测试账号为环境变量
  3. **N5 json_parse 重分类**：`error_classifier.py` 把 json_parse 从 permanent → recoverable（TDD 先写失败测试）；存量 287 条 `retry_dlq.py --dry-run` 看计划数再真跑
  4. **D2 DLQ 归档**：22 条 key_insights 留给 U5 修后重试；4 条 SensitiveContent + 1 条脏数据 → rejected；其余按新分类重试
  5. **D3 零产出 feed**：32 个从未产出的直接 `enabled: false`；46 个 stale 的 30 天自动 suspend（smoke 检查已有，加自动动作 + 告警）
  6. **N3 reflector**：接回 pipeline_runner 作可选 step（默认关闭，周一跑）或正式 descope（按 D5）
  7. **N4 review_queue**：加消费端（digest 列 top-N 待审）+ `clear_resolved` 定期跑
  8. **N6 周报**：daily-digest weekly 分支接回（每周一）
  9. **N8 索引**：`CREATE INDEX IF NOT EXISTS idx_results_task ON ingest_results(task_id)` 走 task_queue migration 机制
- **Bar**：
  1. `git ls-files config/loom.yml memory/test_credentials.md` → 空；密钥已轮换（Bruce 确认）；历史处置结果已记录
  2. `retry_dlq.py --report` permanent 从 316 降到 ≤ 30，且剩余每条有归档理由
  3. json_parse 失败数下降 ≥ 200（重试后 done 或换分类）
  4. smoke Feed health zero_14d ≤ 10（其余已 suspend 并在报告中列出）
  5. review-queue pending < 50
  6. reflector-state.json last_run 在 7 天内（若 D5 保留）
  7. R12 覆盖率：error_classifier / retry_dlq / circuit_breaker / probe / pipeline_logger ≥ 80%
  8. 新增负面测试：json_parse→recoverable 分类、review_queue 消费、feed suspend 不误伤活跃源
- **验证**：`uv run --with pyyaml python3 scripts/ingest/retry_dlq.py --report`；`uv run --with pyyaml --with feedparser --with pytest --with pytest-timeout --with pytest-cov python3 -m pytest tests -q --cov=scripts.ingest.error_classifier --cov=scripts.ingest.retry_dlq --cov=scripts.ingest.circuit_breaker --cov=scripts.ingest.probe --cov=scripts.ingest.pipeline_logger --cov-fail-under=80`；`bash scripts/smoke-test.sh`
- **依赖**：U1；Bruce 对 D2/D2'/D3/D5 决策；**密钥轮换需 Bruce 本人操作**
- **预估**：8–12h（3 个子提交：密钥 / DLQ+分类 / feed+reflector+review）

### U5 核心流程加固（含 long_form 真实长文 e2e）

- **范围**：
  1. **long_form e2e**：取 3 篇真实 >20KB 文章，走真实 LLM（`worker._long_form_call` 直调或 `llm-ingest.py --file`），断言 stage='long_form' ∧ segment_count>1 ∧ quality_score>0 ∧ 无 validation error。**需 Bruce 授权真实 LLM 调用**（~3 篇 ≈ 20+ 请求）
  2. validator 修复：long_form 合成路径先 `normalize_result` 再校验（22 条生产失败为证）
  3. worker 失败记录加 `stage='long_form'`（现在全记 single，可观测性缺口）
  4. 负面测试：outline 解析失败→fallback 成功；synthesis 超时→recoverable；key_insights 12 条→软裁剪成功
  5. smoke 加「long_form success in last 30d」检查
  6. 22 条 key_insights 失败重试（`retry_dlq.py --max 30`）
- **Bar**：
  1. e2e 3/3 成功，DB 落库 segment_count>1，证据贴进提交信息
  2. 22 条 too many key_insights 重试后 ≥ 20 成功
  3. 新增测试 ≥ 6 条且全绿；guard 0
  4. worker 失败日志 stage 字段与实际路径一致（测试断言）
  5. smoke-test 含 long_form 30 天检查
- **验证**：`uv run --with pyyaml python3 scripts/ingest/retry_dlq.py --dry-run`；`bash scripts/smoke-test.sh`
- **依赖**：U4（DLQ 清偿后才有干净基线）；Bruce 授权真实 LLM
- **预估**：6–8h

### U6 RC 切版

- **范围**：freeze（只接 fix:）、CHANGELOG 定稿、`git tag -a v1.0.0-rc1`（含 Bar 证据摘要）、`uv build` 产物 + sha256、GitHub Release 草稿（Bruce 点发）、以 rc1 跑一次完整流程（`launch-pipeline-detached.sh` + smoke）
- **范围外**：生产化部署（cron/alerts/locks/runbook）已收口暂停
- **Bar**：
  1. tag 存在且指向全绿 commit；CHANGELOG 含产物 sha256
  2. `bash scripts/smoke-test.sh` exit 0
  3. 当日 e2e-YYYYMMDD.json 存在且 `e2e_check.py` rc=0
  4. guard 0、pytest 全绿、git 干净；tag 推送需 Bruce 授权
- **预估**：2–3h

**总计：23–33h 净工作**（不含 Bruce 决策等待与密钥轮换）。

---

## 6. 决策备忘录（默认值供 Bruce 否决）

| # | 决策 | 默认 | 备选 | 理由 / 影响 |
|---|---|---|---|---|
| D1 | Web 控制台（backend/frontend 3266 行） | **descope 进路线图**：README 头条改掉，代码保留不删，U3 不打进包 | ① 恢复为 U7+（接测试、替换 litellm 私有 wheel，≥ 2 个单元）；② 归档到独立分支 | 6 个月无改动、不在测试链、无部署、REQUIREMENTS 本就写「不做」 |
| D2 | DLQ 316 permanent | **先做 N5 重分类再归档**：json_parse 287 条改 recoverable 重试一轮；真正不可恢复的（27 条）归档为 rejected + 风险报告 | ① 全部归档不动；② 全部重试 | 287 条大概率是分类错误，重试一轮 ≈ 300 次 LLM；直接归档等于永久丢 287 篇 |
| D2' | N1 密钥泄露处置 | **`git rm --cached` + Bruce 轮换 4 个 key**；历史清洗（filter-repo + force-push）**默认不做** | ① 全量清洗历史（重写 origin/main，需明确授权） | 轮换后旧 key 失效，泄露风险归零；重写公开仓库历史有协作风险 |
| D3 | 78 个零产出 feed | **30 天自动 suspend**（从未产出的 32 个立即 disable） | ① 只告警不动；② 全部删除 | smoke 检查已存在 3 个月，只告警没动作，队列里 2/3 的源是死的 |
| D4 | 版本号 | **v1.0.0-rc1** | ① v0.9.0；② v1.0.0 直接正式 | 流程已跑 6 个月、6237 篇入库，但 long_form 6 个月零成功、reflector 停跑，不够正式版 |
| D5 | reflector | **接回作可选 step（默认关，周一跑）** | ① 正式 descope，从 README 删；② 立即默认开 | README 仍是组件、有 28 条测试、47 个历史产出；但 5 个月没跑说明价值待验证 |

> 确认方式：对每条回复「D1 确认 / D1 改为 ①」即可；未回复的按默认执行。

---

## 7. 发布阻断 vs 可带病发布

### 🔴 发布阻断（v1.0.0-rc1 之前必须解决）

| 项 | 归属 |
|---|---|
| N1 明文 api_key 被跟踪并已推送 GitHub | U4 |
| N2 test_credentials.md 含管理员密码 | U4 |
| N5 json_parse→permanent 分类错误，每月新增 ~100 篇永不重试 | U4 |
| README 幻影功能头条 + pip install 不可用 | U2 |
| 无 VERSION / CHANGELOG / 打包文件 / LICENSE | U3 |
| long_form 生产 6 个月零成功、无真实 e2e | U5 |
| 无 git tag | U3 / U6 |

### 🟡 可带病发布（记入 CHANGELOG「Known issues」）

| 项 | 归属 |
|---|---|
| 零产出 feed 78（32 从未产出） | U4（D3） |
| review_queue 532 条积压 | U4 |
| reflector 停跑 | U4（D5） |
| 周报停更约 25 周 | U4 |
| backend litellm 私有 wheel | U3（不进包即可） |
| `PERMANENT` 大写脏数据 1 条 | U4 |
| DLQ 中 27 条真实内容审核失败 | 归档即可 |
| `ingest_results.task_id` 无索引 | U4 |
| 代理/fetch 机制侦察失准 | U2 重新侦察 |
| docs 三份最后更新 2026-06 | U2 |
| 12-03/04 fetch_failed 28 次 | 单独 triage，不在本计划 |

---

## 8. 审计中最意外的 3 个发现

1. **`config/loom.yml` 含 4 个明文 API key，15 次提交、已推送到 GitHub。** `.gitignore` 列了它但文件早已被跟踪（§4.1 N1）。侦察没提，是本次最高优先级发现。
2. **「认知飞轮」三件套在生产里部分停止工作。** reflector 自 2026-06-20 停跑（`pipeline_runner.py` 没有这一步）；review_queue 532 条只进不出；concept merge 从未记录到 DB（merge_action 全 NULL）。README 把它们都列为组件（§1.4 / 1.6 / 1.7）。
3. **DLQ 的 287 条 json_parse 被判 permanent 永不重试，每月新增约 100 条。** `retry_dlq.py` docstring 写「PERMANENT errors: never retried and never archived — only reported」，所以这 287 篇文章只被「报告」了 5 个月（§3.1）。

---

## 9. 侦察事实修正汇总

| 侦察原文 | 修正 |
|---|---|
| Web 控制台「仓库里不存在」 | 代码存在（3266 行）但是僵尸：6 个月无改动、不在测试链、未部署 |
| raw 1093 / tests 346 / feeds 38（STATUS） | 5723 / 703 / 117 |
| 80 个 feeds 零产出 | 78（32 从未产出） |
| Mimo key 401 | 过时：最后一次 2026-06-29，Mimo 不在默认链路 |
| 代理死但 fetch_order=direct_first 兜底 | 未能复核：代码里没有 fetch_order/direct_first；实际是 no_proxy_hosts 机制 |
| pipeline_logger JSONL 未接入 cron run | 不成立：JSONL 与 cron run 一一对应 |
| long_form outline+合成早已修复 | 代码层是；生产层 6 个月零成功 |

## 10. 跨产品事故反馈：md 编辑器贴图故障复盘（2026-12-10）

完整复盘：/Users/th/md-deployment/postmortem-20261210-upload-outage.md
贴图目标静态追踪：/Users/th/md-deployment/paste-upload-target-trace.md

对本计划的三项直接修正：

1. **批次 0 形态修正**：服务器 curl 全绿 ≠ 用户侧正常（本次故障 10 天无监控覆盖、3 小时分层修复的核心教训）。E2E 场景必须从用户视角构造：真实 Chromium（Playwright）、带 Origin 头与跨源上下文、PNA/预检路径、断言「请求到达服务端」而非仅「服务端单元正常」。
2. **批次 0 新增两个必做件**：a) md 服务浏览器级 E2E 场景（打开 9090/md/ → 注入剪贴板图片 → 断言 POST /md/upload 到达 + 响应 200 + 图片 URL 回读 200）；b) 服务器侧合成探针已实现（/Users/th/md-deployment/probe-upload.sh，带 Origin 跨源全链路，建议 cron 30 分钟，安装命令在脚本头部）。
3. **升级必做项增补**：文章服务端持久化（IndexedDB 按 origin 隔离导致「换地址即失忆」假象，本次已实证）；出厂默认补丁（imgHost default → formCustom）必须随 deploy.sh 自动重放（4 个 chunk，/Users/th/md-deployment/ 有补丁后备份可对照）。

其余行动项（A1-A7）见复盘文档第八节。
