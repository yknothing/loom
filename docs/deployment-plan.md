# Deployment Plan — Cognitive Flywheel to Production

Status: **code complete** (2026-12-03, units 1–6 of goal 9e4b5447). Remaining production steps are owner-terminal only: the real `crontab` write via `bash scripts/deploy.sh` (sandbox setuid hang, unit 1) and the Telegram token (unit 3). Target state = the 7 points below.
Every unit is a verifiable slice with a **Bar** (acceptance) and **verification commands**.
A unit is done only when its commands pass from a plain terminal (R9: not "works in the agent shell").

## Audit — current state vs target (2026-12-02)

Baseline evidence: `guard.sh` → 0 violations; `pytest tests -q` → **586 passed, 4 skipped**;
`smoke-test.sh` → exit 0 with warnings (353 failed tasks; 80+ feeds zero-output in 14d).
`crontab -l` → 5 `managed-*` lines (jarvis relay, mihomo, gateway, ops-health, nginx) — **no loom line**.
`launchctl list` → no loom/schedule jobs. `providers.default: deepseek` (Bruce pending zai decision — do not touch).

| # | Target | Where it lives today | Gap |
|---|--------|----------------------|-----|
| ① | One-shot deploy script + docs | `setup-cron.sh` (legacy, writes `daily-pipeline.sh` line with hardcoded 06:00, no merge safety, not idempotent-tag) ; no deploy doc | No single entrypoint; SCHEDULING.md still says "system crontab rejected" |
| ② | schedule-guard crontab installed + self-check | `schedule-guard.sh` exists (05bb108) but **crontab line NOT installed**; guard called `pipeline_runner.py --daemon` directly | **Unit 1 (this slice)** — launcher path, installer, `--check` |
| ③ | Failure alerts → Telegram | None in repo (`grep -i telegram scripts` → only a curator comment). Delivery today = OpenClaw cron agent relays digest text | No alert path that survives session-layer failure (the exact failure class the guard exists for) |
| ④ | Idempotent restart + single-instance lock + DLQ recovery | Smart Runner PID lock (`smart_runner.sh`, `loom_runner_alive`); daemon PID file; `retry_dlq.py` (6h cron, **not scheduled anywhere**); checkpoints via `pipeline_state` | DLQ never runs; two lock schemes (smart-runner vs daemon pid) not unified; no stale-lock age policy |
| ⑤ | smoke + guard + pytest all green | All three exist and pass today | Add schedule-guard tests (done in unit 1); smoke has no check for ② |
| ⑥ | Production e2e fetch→ingest→digest→push | `pipeline_runner.py` runs fetch→enqueue→ingest→sync→digest; **push = OpenClaw agent relaying stdout** — no script-level push | No verifiable "push" step independent of the agent session; e2e has no recorded evidence artifact |
| ⑦ | Ops runbook | `flywheel-outage-recovery` + `fetch-proxy-failure-triage` + `macos-host-heat-triage` workshop-skills (agent-only, not in repo); `docs/SCHEDULING.md` stale | No human-readable runbook in repo; knowledge locked in agent skills |

Known base problems (reported, not fixed here): 353 failed tasks in DLQ; ~80 feeds with zero output in 14d.

## Phased units

### Unit 1 — schedule-guard crontab: launcher path + idempotent installer + self-check  ✅ (code) / ⛔ crontab write blocked in agent sandbox
Scope: `scripts/schedule-guard.sh`, new `scripts/install-schedule-guard.sh`, `config/loom.yml` (`schedule_guard:` block), `tests/test_schedule_guard_install.py`.

Decisions:
- Guard launches through `launch-pipeline-detached.sh` (double-fork + setsid launcher is the daemonization). `--daemon` removed from the guard — a cron-spawned shell must exit, and `--daemon` inside cron has no session to escape from.
- Installer **merges**: reads `crontab -l`, strips any line tagged `# managed-loom-schedule-guard` or invoking `schedule-guard.sh`, appends exactly one. Unrelated lines are byte-identical. Built in a temp file, loaded with `crontab <file>` (never interpolated). Backup of the prior crontab written to `log_dir/crontab.backup.<ts>`.
- Cron line uses `lockf -s -t 0` so a slow guard never piles up (same pattern as the other `managed-*` lines).
- Schedule `17 * * * *` from `schedule_guard.cron` (R1); `schedule_guard.enabled: false` → installer removes the line.
- Self-check: `schedule-guard.sh --check` runs both windows in dry-run and prints `GUARD_CHECK=ok evening_would_launch=N morning_would_launch=N`; `install-schedule-guard.sh --check` exits 0 iff exactly one line is installed and it carries no `--daemon`.

**Bar**
- guard.sh 0 violations; pytest all green
- `crontab -l | grep -c managed-loom-schedule-guard` == 1, and re-running the installer leaves it at 1
- `bash scripts/schedule-guard.sh --check` exits 0 with a decision line
- All changes committed

**Verify (plain terminal)**
```bash
cd /Users/th/GitHub/loom
bash scripts/install-schedule-guard.sh          # → "installed"
bash scripts/install-schedule-guard.sh          # → "no change (already installed)"
bash scripts/install-schedule-guard.sh --check  # → exit 0, prints the line
crontab -l | grep -c managed-loom-schedule-guard   # → 1
bash scripts/schedule-guard.sh --check          # → GUARD_CHECK=ok ...
bash scripts/guard.sh | tail -1
uv run --with pyyaml --with feedparser --with pytest --with pytest-timeout python3 -m pytest tests -q --timeout=90
```

⚠️ **Blocker found in unit 1**: `crontab <file>` (any write form) hangs indefinitely when run from the OpenClaw exec sandbox — the setuid `crontab` stalls in "Retrieve User by ID" (seen in `log show`). `crontab -l` works. The installer is proven against a file-backed fake `crontab` (8 tests) and must be run **once from a normal terminal** (or via an approved elevated exec) to land the line. This is the single remaining step for ②.

### Unit 2 — DLQ recovery on the schedule  ✅ (code) / ⛔ crontab write blocked in agent sandbox
Scope: `scripts/dlq-cron.sh` (new), `scripts/install-dlq.sh` (new), `scripts/lib_cron_install.sh` (new, shared), `scripts/install-schedule-guard.sh` (now a thin wrapper), `scripts/ingest/retry_dlq.py`, `config/loom.yml` (`dlq:` block), `tests/test_dlq_recovery.py` (new), `scripts/smoke-test.sh` (DLQ dry-run semantic check).

Decisions:
- **Installer generalised, not duplicated** (Subtract Before You Add): the merge/idempotent/remove logic moved into `lib_cron_install.sh`; `install-schedule-guard.sh` and `install-dlq.sh` are ~40-line wrappers that set `CRON_TAG / CRON_EXPR / CRON_COMMAND`. The 8 unit-1 guard tests are unchanged and still pass.
- Cron line: `23 */6 * * * /usr/bin/lockf -s -t 0 -k $LOG_DIR/dlq.lock /bin/bash scripts/dlq-cron.sh >> $LOG_DIR/dlq.log 2>&1 # managed-loom-dlq` — schedule and paths from `dlq.cron` / `log_dir` (R1); `dlq.enabled: false` → removed.
- `dlq-cron.sh` yields (`DLQ_SKIP`, exit 0) when `loom_runner_alive` — a live runner owns `ingest_tasks`; resetting rows under it would race.
- **Base bug found & fixed**: `retry_dlq.py` crashed on import (`ModuleNotFoundError: timezone`) when run as a script — it has never executed. Fixed by putting `scripts/ingest` on `sys.path`.
- **Policy tightened to match its own docstring**: PERMANENT (matched case-insensitively — prod holds one `'PERMANENT'` row) is never retried *and never archived* by a retry run; it surfaces only in `--report`. The old code archived all permanent items on the first run, which would have silently emptied the DLQ. `--dry-run` now opens the DB `mode=ro` (the old path ran schema exec + migration even in dry-run).
- `LOOM_DB_OVERRIDE` / `LOOM_RUNNER_LOCK` env overrides exist for tests and the smoke probe copy; production ignores them.
- smoke-test gained a semantic check (R8): runs `--dry-run` against a **copy** of the live DB and asserts exit 0 + `DLQ_DRY_RUN` line + sha256 unchanged.

**Bar**
- guard.sh 0 violations; pytest all green (**609 passed, 4 skipped**; base 586)
- `retry_dlq.py --dry-run` exits 0, prints stats, DB byte-identical (353 → 353 on the real DB)
- new crontab behaviour tests pass (15); installer `--check` reflects the dlq line (`install-dlq.sh --check`)
- All changes committed
- ⛔ `crontab -l` shows the dlq line once — **blocked in agent sandbox** (same setuid hang as unit 1); land it from a plain terminal via `bash scripts/install-dlq.sh` (wired into `deploy.sh` in unit 6)
- ⏳ failed-task count < 200 — requires the cron line to actually run; current real-DB dry-run: `total_failed=353 retried=37 archived=0 permanent=316`. PERMANENT items already appear in the `--report` risk report.

**Verify (plain terminal)**
```bash
cd /Users/th/GitHub/loom
bash scripts/install-dlq.sh                  # → "dlq: installed"
bash scripts/install-dlq.sh                  # → "dlq: no change (already installed)"
bash scripts/install-dlq.sh --check          # → exit 0, prints the line
crontab -l | grep -c managed-loom-dlq        # → 1
uv run --with pyyaml --with feedparser python3 scripts/ingest/retry_dlq.py --dry-run   # → DLQ_DRY_RUN total_failed=... exit 0
uv run --with pyyaml --with feedparser python3 scripts/ingest/retry_dlq.py --report    # → PERMANENT risk report
bash scripts/smoke-test.sh | grep 'DLQ dry-run'
```

⚠️ **Known base problem (not fixed here)**: `smoke-test.sh` exits 1 early at the live `probe.py mimo` call under `set -e` (reproduced on base without this unit's changes); no summary line is printed. Everything before the probe, including the new DLQ check, passes.


### Unit 3 — Telegram alerts module — ✅ **code complete, real sending awaits Bruce's token**
Scope: `scripts/notify.py` reading the `alerts:` block (`enabled`, `telegram_bot_token`, `chat_id`, optional `timeout_seconds`) of `config/loom.yml` (R1). Token and chat_id ship as empty strings; no token was fabricated or copied from anywhere.
Status: the module, its CLI and its tests are done. **Nothing is delivered until Bruce fills `alerts.telegram_bot_token` + `alerts.chat_id`.** Until then every call degrades loudly (R7), never silently.
Not in this slice (deferred with the token): wiring `schedule-guard.sh` and step-failure alerts in `pipeline_runner` to call `notify` on WARNING / failure. The digest push (Unit 5) already goes through it.

Decisions:
- Exit codes are the contract callers branch on: `0` sent/ready · `1` transport/Telegram error · `3` disabled · `4` degraded · `5` --check missing. Three outcomes, three codes (sent / degraded / disabled never collide).
- `alerts.enabled=false` → skip with one explicit `NOTIFY status=disabled` line, exit 3. Enabled with blank token or chat_id → `⚠️  NOTIFY status=degraded reason=…` naming the missing key, exit 4, nothing sent.
- `--check` prints `ALERTS status=<missing|degraded|ready|disabled>` with the token masked to 4 chars. It never opens a socket.
- HTTP via `urllib` (repo convention), Telegram Bot API `sendMessage`, JSON body, timeout from `alerts.timeout_seconds`. Tests stub `urlopen`; no test reaches the network.
- Bar wording changed from the draft: the draft's "absence of config exits non-zero" holds (4/5), but the *delivery* half of the Bar cannot be met without a real token, so this unit is marked code-complete, not done.

**Bar evidence**: `pytest tests/test_notify.py` → 16 passed (disabled skip, ⚠️ degradation banner + named missing key, three distinct exit codes, stubbed sendMessage URL/body, HTTP/network errors, timeout from config, --check three states, token never echoed); `python3 scripts/notify.py --check` against the live config → `ALERTS status=missing … token=(empty)`, exit 5.
**Bruce's remaining step (one line)**: put the bot token and chat id into `config/loom.yml` under `alerts:`, run `python3 scripts/notify.py --check` until it says `ready`, then `python3 scripts/notify.py --message "unit3 probe"` once and confirm it arrives.

### Unit 4 — Single-instance lock unification + stale-lock policy — **DONE** (2026-12-02)

*Sequencing note: 3 was deferred because its delivery Bar needs a Telegram bot
token decision from the owner; 4 has no external dependency, so 4 ran first.
Unit 4 still precedes 5, which is the dependency that actually matters.*

Decisions:
- `scripts/runner_lock.py` is the one gate: `FREE | ALIVE | STALE | HELD_RECENT`.
  Path from `pipeline.lock_file` (R1); `LOOM_RUNNER_LOCK` is a test-only override.
  Format: line 1 PID, line 2 start epoch (legacy bare-PID locks still parse).
- Stale policy: dead PID **and** older than `pipeline.watchdog_minutes` (150) →
  cleared, structured `runner_lock_stale_cleared` WARNING (R10). A dead PID
  younger than the budget is `HELD_RECENT` (owner may be mid-crash) and is not
  cleared silently.
- Ownership belongs to the *calling shell*, not the short-lived helper: the
  shell wrappers pass `$$`, so a later `release` from another helper process is
  recognised as the same owner. (Bug found by the shell test: `acquire` had
  recorded the CLI's own PID, so `release` refused and left the lock behind.)
- `smart_runner.sh` is a *subordinate* when `pipeline_runner` already holds the
  lock (`LOOM_LOCK_OWNER_PID`): it neither re-acquires nor releases, which
  removes the old "parent refuses its own child" race.
- `PID_FILE`, `DAEMON_PID_FILE`, `ingest.pid` are demoted to monitoring files:
  written after the lock, no gating power.
- `_checkpoint()` no longer kills the pipeline when `pipeline_state` is missing
  or unwritable: it creates the table on first use and logs a WARNING (R5/R10 —
  losing the audit trail must not lose the run). Found by the stale-lock test.

**Bar evidence**: `pytest tests/test_runner_lock.py` → 19 passed (second
instance exits non-zero <5s with "already running"; stale lock cleared and run
continues; live lock untouched; subordinate inherits without touching); full
suite 628 passed, 4 skipped; `bash scripts/guard.sh` → 0 violations; manual
`loom_runner_lock acquire/status/release` cycle leaves no file behind.

**Verify**: `pytest tests/test_runner_lock.py -q`; `uv run … python3 scripts/pipeline_runner.py --status` shows `runner=alive(pid=…,age=…)` or `runner=free`.

### Unit 5 — Script-level push + e2e evidence artifact — ✅ **DONE** (2026-12-03)
Scope: `pipeline_runner` step 6 `push` (`step_push`: digest summary via `notify.notify`, always records `log_dir/digest-sent.json`), `_E2eTrace` → `log_dir/e2e-YYYYMMDD.json`, `scripts/e2e_check.py`, smoke-test "E2E Evidence" section.

Decisions:
- **Red line held in one place**: `step_push` pushes only when today's digest is a *real* digest (`_is_real_digest`: exists and ≥1000 bytes — a degradation stub counts as missing). No digest → no Telegram call **and** no `digest-sent.json`.
- Push message = digest title + "Top N" line + first 🔗 link (title, link, quality line). The body is not sent.
- `digest-sent.json`: `{digest, time, run_id, status: pushed|degraded|disabled, error?, message_id?}`. Disabled is kept distinct from degraded — switch-off is a decision, missing token is a gap.
- e2e file is **flat** (`doc["fetch"]`, not `doc["steps"]["fetch"]`): each step `{ok: bool, counts: dict, duration_ms: int, error?}`, plus `run_id`, `started_at`, `finished_at`. Steps skipped by `--resume` appear as `{ok: true, skipped: true, …}`; steps that never ran do not appear.
- Crash safety: the trace is written in `finally`, so a crash still emits every completed step and attributes the in-flight one to `error`. It is plain JSON with no DB access (proven by a test with `sqlite3.connect` raising).
- A `--step <single>` rescue run never rewrites the day's evidence; a full run or `--resume` does (last run of the day wins).
- smoke-test semantic (R8): `e2e_check.py` → `0` present + valid shape (fetch/ingest/digest keys exist, `ok` is bool) → pass; `1` present but malformed → **fail**; `2` file absent → **warn** (today's run may not have happened yet). A valid file whose step reports `ok=false` still passes the *shape* check and names the step in the output — the smoke check validates the artifact, it does not re-judge the run (the pipeline's own exit code does that).

**Bar evidence** (2026-12-03): `pytest tests/test_e2e_push.py tests/test_smoke_e2e.py` → 16 + 10 passed (no digest / stub digest → no push + no sent file; digest vanishing at read time does not crash; pushed/degraded/disabled recorded; message shape; per-step fields incl. `bool` ok and `int` duration_ms; crash best-effort; failed digest not pushed; fetch failure; e2e writer DB-free; blocked e2e path leaves exit code unchanged; single-step leaves evidence; resume marks skipped; smoke mapping present→pass, absent→warn-not-fail, malformed→fail). **Full suite: 670 passed, 4 skipped** (base 628 / 4; +42). **`bash scripts/guard.sh` → 0 violations.**
⏳ **R9 production run still owed**: `log_dir/e2e-$(date +%Y%m%d).json` with `push.ok=true` can only appear after a cron-launched run *and* a real token. Until the token exists a real run will correctly show `push.ok=false, error=degraded`.

### Unit 6 — One-shot deploy script + runbook — ✅ **code complete** / ⛔ real crontab + deploy final run left to Bruce's terminal (2026-12-03)
Scope: `scripts/deploy.sh` (new), `docs/RUNBOOK.md` (new), `docs/SCHEDULING.md` (rewritten), `scripts/setup-cron.sh` (retired), `tests/test_deploy.py` (new), plus three base bugs found on the way (below).

Decisions:
- `deploy.sh` = guard → pytest → `install-schedule-guard.sh` → `install-dlq.sh` → smoke-test → `--check` aggregate. `set -euo pipefail`; every step prints `▶ [n] name`, its command, and `✓ ok` or `✗ STEP FAILED … later steps were not run`. Exit code = the failing step's.
- The `--check` step is an **aggregate, not fail-fast**: all five checks run, then `DEPLOY INCOMPLETE — N --check(s) failed` → exit 1. `notify --check` is **advisory** (unit 3's token is still blank; a missing alert channel is an owner decision, not a deploy defect).
- `DEPLOY_SKIP_CRONTAB=1` (sandbox/testing only; production default runs the installers) skips steps 3–4 and prints the banner `crontab 未安装，生产须在真实终端重跑` at start, on failure and at the end. Only the literal `1` skips; `true`/`yes`/`0` are production mode. `DEPLOY_*_CMD` overrides exist so the behaviour tests can swap the long steps; caller's PATH is kept first so they resolve.
- **Base bug 1 (fixed, `lib_cron_install.sh`)**: the installers compared the rebuilt crontab *byte-wise*. Each installer strips its own line and appends it at the end, so with both managed lines present every run swapped their order → every deploy **rewrote the whole crontab and wrote a backup** while still ending in the same state. "Idempotent" was only ever tested by line count. Now "no change" = same *set* of lines (cron ignores order). Regression test proves the old code reported `dlq: installed` on a no-op run.
- **Base bug 2 (fixed, `smoke-test.sh`)**: unit 5's E2E check read `$JSONL_DIR` 150 lines before it was defined → `unbound variable`, exit 1 at "── E2E Evidence ──". `JSONL_DIR` is now defined once up front via `loom_cfg`.
- **Base bug 3 (fixed, `smoke-test.sh`)**: `fail "Today's digest missing"` fired from SGT 00:00, so every smoke/deploy run between midnight and the morning run exited 1 — right before the guard's own 09–11 recovery window. Now a missing digest is a **warning** before `smoke.digest_due_hour_sgt` (new config key, default 12, in `loom.yml` + `loom.example.yml`) and a failure at/after it. Non-numeric value → fail closed. Caught live: the first real `deploy.sh` run crossed SGT midnight and failed exactly this way.
- RUNBOOK: 5 sections (no digest by SGT 12:00 · runner stuck · proxy mass failure · DLQ > 300 · disk/heat), each 症状 → 诊断 → 处置 → 验证. Every read-only diagnostic was run and its real output pasted; every state-changing command is marked **【生产执行】** with the dry-run variant's real output next to it (R9: nothing is presented as run that was not).
- `setup-cron.sh` removed via `git rm`; references in `ARCHITECTURE.md` / `REQUIREMENTS.md` point at `deploy.sh` (historical `docs/plans/*` and `HANDOFF-*` left as written).
- `SCHEDULING.md` rewritten from the verified present state: OpenClaw cron is primary (two live jobs `0 8` / `0 20` Asia/Singapore, isolated, announce→telegram — from `openclaw cron list`), the two `managed-loom-*` crontab lines are the safety net, with a table of which installer owns which line, the merge/idempotency semantics, and the `--check` commands.

**Bar evidence** (2026-12-03): `pytest tests -q --timeout=90` → **703 passed, 4 skipped** (base 670/4; +33 = deploy 22, smoke digest-window 9, cron no-op regression 2); `bash scripts/guard.sh` → 0 violations; `tests/test_deploy.py` → 22 passed (step order, fail-fast at guard/pytest/cron/smoke with later steps proven not to run, idempotent rerun → `no change`, merge keeps unrelated lines verbatim, skip banner at start+end+on-failure, only `1` skips, `--check` aggregate runs every check and exits 1, notify advisory); `bash scripts/deploy.sh` with `DEPLOY_SKIP_CRONTAB=1` (real guard, real smoke, real `--check`s) → exit 0 with the banner.

⛔ **Left for Bruce's terminal — real crontab / deploy final run** (setuid `crontab` write hangs in the agent sandbox; not worked around, not retried):
```bash
cd /Users/th/GitHub/loom && bash scripts/deploy.sh; echo $?        # expect 0, two "installed" lines, then "DEPLOY OK WITH WARNINGS" (notify has no token yet)
bash scripts/deploy.sh                                          # expect "no change (already installed)" twice
crontab -l | grep -c managed-loom                              # expect 2
bash scripts/install-schedule-guard.sh --check; bash scripts/install-dlq.sh --check   # both exit 0
```
Then, separately (unit 3): fill `alerts.telegram_bot_token` + `alerts.chat_id` so `notify --check` reports `ready`.

## Order & dependencies
1 → 2 (same installer) → 4 (done: no external dependency) → 3 (guard calls notify; needs owner's bot token) → 5 → 6. Units 2 and 3 are independent of each other; 4 must precede 5 so e2e evidence is produced under the unified lock.
