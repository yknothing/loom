# Deployment Plan — Cognitive Flywheel to Production

Status: **draft** (2026-12-02, units 1–2 of goal 9e4b5447). Target state = the 7 points below.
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


### Unit 3 — Failure alerts to Telegram (independent of the agent session)
Scope: `scripts/notify.py` reading `alerts.telegram_bot_token` / `alerts.telegram_chat_id` from `config/loom.yml`; called from `schedule-guard.sh` on `WARNING` and from `pipeline_runner` on step failure / digest failure. No-op with a visible ⚠️ log line when unconfigured (R7).
**Bar**: a forced-failure run (`LOOM_NOTIFY_TEST=1` path in tests only — no TEST_MODE in prod code) delivers a message; absence of config logs a WARNING and exits non-zero; tests assert the message body contains run_id + failing step.
**Verify**: `uv run … python3 -m pytest tests -q -k notify`; manual: `python3 scripts/notify.py --message "unit3 probe"` → message arrives in Telegram.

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

### Unit 5 — Script-level push + e2e evidence artifact
Scope: `pipeline_runner` step 6 `push` (sends digest via `notify.py`, falls back to writing `log_dir/digest-sent.json`). E2E writes `log_dir/e2e-<date>.json` with per-step status, counts, durations.
**Bar**: a production run (cron-launched, not dev shell — R9) produces `e2e-<date>.json` with `fetch.ok, ingest.ok, digest.ok, push.ok`; smoke-test gains a semantic check for it (R8).
**Verify**: `cat $LOG_DIR/e2e-$(date +%Y%m%d).json | jq`; `smoke-test.sh | grep e2e`.

### Unit 6 — One-shot deploy script + runbook
Scope: `scripts/deploy.sh` = guard → pytest → `install-schedule-guard.sh` → `install-dlq.sh` (unit 2) → smoke → `--check` all; `docs/RUNBOOK.md` (recover from: no digest by SGT 12:00, runner stuck, proxy mass failure, DLQ > 300, disk/heat) distilled from the three workshop-skills; retire `setup-cron.sh` and fix `SCHEDULING.md`.
**Bar**: on a clean checkout `bash scripts/deploy.sh` exits 0 and every `--check` passes; RUNBOOK has a tested command for each of the 5 failure modes (each command actually run once, output pasted in the PR).
**Verify**: `bash scripts/deploy.sh; echo $?`.

## Order & dependencies
1 → 2 (same installer) → 4 (done: no external dependency) → 3 (guard calls notify; needs owner's bot token) → 5 → 6. Units 2 and 3 are independent of each other; 4 must precede 5 so e2e evidence is produced under the unified lock.
