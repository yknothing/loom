# RUNBOOK — Cognitive Flywheel operations

Recovery procedures for the five failure modes this pipeline actually hits. Every section is
**症状 → 诊断 → 处置 → 验证**.

Evidence policy (R9 — do not pretend a command ran):
- **诊断** commands are read-only. Each one was run on 2026-12-03/04 (PST / SGT) and a
  real output excerpt is pasted under it.
- **处置** commands change real state. Where a `--dry-run` variant exists it was run and its
  output is shown. The real write is marked **【生产执行】** and was **not** run here — the
  evidence for it can only come from a real incident / a real terminal.
- No command here kills a process, writes the crontab, or sends Telegram unless it is marked
  **【生产执行】**. Read the whole section before running anything.

Paths: repo `/Users/th/GitHub/loom` · logs `/Users/th/GitHub/TechLoom/logs` · DB
`/Users/th/GitHub/TechLoom/data/task-queue.db` · digests `/Users/th/GitHub/TechLoom/wiki/daily/`.
All timestamps in DB are UTC (naive); the schedule is in **SGT** (UTC+8).

| # | Failure mode | First command |
|---|---|---|
| 1 | No digest by SGT 12:00 | `bash scripts/schedule-guard.sh --check` |
| 2 | Runner stuck | `python3 scripts/runner_lock.py status` |
| 3 | Mass fetch / proxy failure | signature grep on the latest `pipeline-*.log` |
| 4 | DLQ > 300 | `retry_dlq.py --dry-run` |
| 5 | Disk / host heat | `uptime; pmset -g therm; df -h /System/Volumes/Data` |

---

## 1. No digest by SGT 12:00

**症状** — No `wiki/daily/<SGT date>.md` (or a stub / `📭` / `⚠️ 降级模式` one) by SGT noon;
smoke says `Today's digest missing`. Before SGT 12:00 a missing digest is **normal** — smoke
reports `not due yet` and it is a warning, not a failure (`smoke.digest_due_hour_sgt`).

**诊断**

```bash
cd /Users/th/GitHub/loom
TZ=Asia/Singapore date '+SGT now: %Y-%m-%d %H:%M'
ls -t /Users/th/GitHub/TechLoom/wiki/daily/*.md | head -3
bash scripts/schedule-guard.sh --check          # launches nothing; prints the decision
uv run --with pyyaml --with feedparser python3 scripts/pipeline_runner.py --status | tail -4
ls /Users/th/GitHub/TechLoom/logs/e2e-$(date +%Y%m%d).json
```

Run 2026-12-04 00:06 SGT (digest legitimately not due yet):

```
SGT now: 2026-12-04 00:06
/Users/th/GitHub/TechLoom/wiki/daily/2026-12-03.md
/Users/th/GitHub/TechLoom/wiki/daily/2026-12-02.md
[2026-12-04 00:06:49] DRY-RUN: would run launch-pipeline-detached.sh
GUARD_CHECK=ok evening_would_launch=0 morning_would_launch=0
  "runner": { "alive": false, "state": "free" }
/Users/th/GitHub/TechLoom/logs/e2e-20261203.json
```

Read it: `morning_would_launch=1` after SGT 12:00 means the guard *would* have recovered
it but its cron line is not firing → check §1 处置 step A. `suppressed_by=runner` means a
runner holds the lock → go to §2. `e2e-*.json` absent for today = no run happened at all.

Is the guard's cron line installed? (read-only)

```bash
bash scripts/install-schedule-guard.sh --check   # exit 0 iff exactly one managed line
crontab -l | grep -c managed-loom
```

```
(2026-12-03, agent sandbox) crontab -l → 5 managed-* lines, none of them managed-loom-*
schedule-guard: NOT installed correctly (matching lines: 0)
```

**处置**

A. **Cron line missing → deploy** (installs `managed-loom-schedule-guard` + `managed-loom-dlq`,
idempotent — a second run prints `no change`):

```bash
bash scripts/deploy.sh            # 【生产执行】 from a real terminal. Hangs inside the OpenClaw sandbox.
```

Why production-only: the setuid `crontab` write stalls forever inside the agent exec sandbox
(deployment-plan.md unit 1). Verified here only against a file-backed fake `crontab`
(`tests/test_deploy.py`: 22 passed — order, fail-fast, idempotent rerun, skip banner).
In the sandbox use `DEPLOY_SKIP_CRONTAB=1` — it prints a banner saying crontab is **not** installed:

```
************************************************************************************
*  ⚠️  DEPLOY_SKIP_CRONTAB=1 — crontab 未安装，生产须在真实终端重跑                      *
************************************************************************************
▶ [1] guard            ✓ ok (exit 0)
▶ [2] pytest           ✓ ok (exit 0)
▶ [3] cron:schedule-guard   cmd: SKIPPED (DEPLOY_SKIP_CRONTAB=1)
▶ [5] smoke-test       ✓ ok (exit 0)
⚠️  DEPLOY OK EXCEPT CRONTAB — steps 1/2/5 passed, 2 warning(s).
```

B. **Run the pipeline now by hand** (what the guard would have done):

```bash
bash scripts/schedule-guard.sh --dry-run        # dry: prints the exact launch, runs nothing
bash scripts/launch-pipeline-detached.sh        # 【生产执行】 full run: fetch→ingest→digest→push
```

```dry-run output, 2026-12-04 00:06 SGT
[2026-12-04 00:06:21] launch: args=[] dry_run=1
[2026-12-04 00:06:21] DRY-RUN: would run launch-pipeline-detached.sh
[2026-12-04 00:06:21] morning: digest missing/empty — recovering with full run
```

C. **Only the digest is missing** (ingest done, queue empty): regenerate just that step.

```bash
uv run --with pyyaml --with feedparser python3 scripts/ingest/retry_dlq.py --dry-run >/dev/null  # sanity
uv run --with pyyaml --with feedparser python3 scripts/pipeline_runner.py --step digest           # 【生产执行】
```

D. **Digest state marker ahead of the content** (multi-day stall): `digest-state.json`
`last_digest_ts` points past never-curated articles. Inspect, then set it back to the
completion time of the last *real* digest. **【生产执行】** — edits pipeline state.

```bash
cat /Users/th/GitHub/TechLoom/data/digest-state.json
cp /Users/th/GitHub/TechLoom/data/digest-state.json /Users/th/GitHub/TechLoom/data/digest-state.json.bak   # 【生产执行】
```

```
{ "last_digest_ts": "2026-12-03 15:52:59" }      ← read 2026-12-04 00:06 SGT (UTC naive)
```

**验证**

```bash
ls -l /Users/th/GitHub/TechLoom/wiki/daily/$(TZ=Asia/Singapore date +%Y-%m-%d).md
bash scripts/smoke-test.sh | grep -A3 '── Digest'
uv run --with pyyaml --with feedparser python3 scripts/e2e_check.py /Users/th/GitHub/TechLoom/logs/e2e-$(date +%Y%m%d).json
```

```
(2026-12-04) E2E rc=0 ok (step(s) reported not ok: digest)     ← artifact valid; a step with ok=false is named, not hidden
```

Quality gate before calling it recovered: file > 500 bytes, no `⚠️ 降级模式` / `📭`, every
entry has a `🎯` rationale, ≥ 3 entries, `last_digest_ts` advanced.

```smoke digest line, 2026-12-04 00:06 SGT (before due — a warning, not a failure)
⚠️  Today's digest not due yet (SGT 0:00 < 12:00): /Users/th/GitHub/TechLoom/wiki/daily/2026-12-04.md
✅ Digest state fresh (0.2h ago)
```

---

## 2. Runner stuck

**症状** — `Refusing to start` / `already running`, no new `pipeline-*.log`, `dlq-cron` prints
`DLQ_SKIP` (it yields whenever a runner is alive), smoke shows running tasks not moving.

**诊断** (all read-only)

```bash
cd /Users/th/GitHub/loom
uv run --with pyyaml --with feedparser python3 scripts/runner_lock.py status
uv run --with pyyaml --with feedparser python3 scripts/runner_lock.py check; echo "exit=$?"
ls -l "$(grep lock_file config/loom.yml | cut -d'"' -f2)"
ps -axo pid,ppid,etime,%cpu,command | grep -E 'pipeline_runner[.]py|smart_runner[.]sh' | grep -v grep
sqlite3 "file:/Users/th/GitHub/TechLoom/data/task-queue.db?mode=ro" "SELECT status, COUNT(*) FROM ingest_tasks GROUP BY status"
```

`check` exit codes (from `runner_lock.py` docstring, verified): **0 = free or stale-cleared ·
1 = held by a live runner · 2 = HELD_RECENT** (dead PID younger than `pipeline.watchdog_minutes`,
owner may be mid-crash — not cleared silently).

```2026-12-04 00:07 SGT — healthy host
{"alive": false, "state": "free"}
runner_lock.py check exit=0
ls: /tmp/loom-smart-runner.lock: No such file or directory
(0 runner processes)
done|6237
failed|353
```

Decide from the state, not from `pgrep`:
- `alive` + the PID in `status` exists and is using CPU → it is **working**, leave it.
- `alive` + PID gone or 0% CPU for > `watchdog_minutes` → stale.
- `held_recent` → wait out the budget; do not clear it by hand.

**处置**

A. **Stale lock** — `runner_lock.py` clears a dead-PID lock older than the watchdog itself
on the next `acquire`; nothing to do but relaunch. To clear on purpose:

```bash
uv run --with pyyaml --with feedparser python3 scripts/runner_lock.py status   # confirm "stale"
uv run --with pyyaml --with feedparser python3 scripts/runner_lock.py release  # 【生产执行】 owner only
```

B. **Live runner that is genuinely hung** — the pipeline has its own watchdog
(`pipeline.watchdog_minutes: 150`); let it fire first. If it does not, the operator stops
the process from a real terminal. **【生产执行】** — this is the one place a kill is involved,
so it is deliberately a hand-typed command, not scripted:

```bash
ps -p <PID FROM runner_lock.py status> -o pid,etime,%cpu,command     # confirm it is the runner
kill -TERM <PID> ; sleep 20 ; kill -0 <PID> 2>/dev/null && echo "still up"   # 【生产执行】
# only if still up: kill -KILL <PID>                                     # 【生产执行】
uv run --with pyyaml --with feedparser python3 scripts/runner_lock.py status   # expect "free" / "stale"
bash scripts/launch-pipeline-detached.sh                                # 【生产执行】 relaunch
```

Not run here (would kill a process — out of scope for this unit). Dry-run of the relaunch
path: `bash scripts/schedule-guard.sh --dry-run` → `DRY-RUN: would run launch-pipeline-detached.sh`.

C. **An orphaned `smart_runner.sh` is draining the queue** (log: `External Smart Runner is
draining the queue`) — that is *not* a hang. Do not start a competing ingest; poll until
`pending` ≤ 3:

```bash
watch -n 60 'sqlite3 "file:/Users/th/GitHub/TechLoom/data/task-queue.db?mode=ro" "SELECT status, COUNT(*) FROM ingest_tasks GROUP BY status"'
```

**验证**

```bash
uv run --with pyyaml --with feedparser python3 scripts/runner_lock.py status     # {"alive": true, "pid": …} while running
ls -t /Users/th/GitHub/TechLoom/logs/pipeline-*.log | head -1                    # a NEW file, newer than the relaunch
uv run --with pyyaml --with feedparser python3 scripts/runner_lock.py status     # "free" after the run
```

---

## 3. Mass fetch / proxy failure

**症状** — digest starved to 0–1 articles; most sources fail with **one identical** error;
smoke lists many `14d zero-output sources`.

**诊断**

```bash
cd /Users/th/GitHub/TechLoom/logs
L=$(ls -t pipeline-*.log | head -1); echo "$L"
grep -E 'Failed after|Attempt .* failed' "$L" | grep -oE 'SSL: [A-Z_ ]+|timed out|HTTP Error [0-9]+|HTTP [0-9]{3}' | sort | uniq -c | sort -rn
grep -E 'New articles|Errors:|Direct rescue' "$L" | tail -3

# proxy vs direct per URL — never conclude from one domain, never use google domains
for u in https://krebsonsecurity.com/ https://danielmiessler.com/ ; do
  echo "$u proxy=[$(curl -x http://127.0.0.1:7897 -sS -o /dev/null -m 12 -w '%{http_code}' "$u")] direct=[$(curl --noproxy '*' -sS -o /dev/null -m 12 -w '%{http_code}' "$u")]"
done

# the real proxy chain (urllib reads macOS System Configuration — env vars alone lie)
scutil --proxy | grep -E 'HTTPEnable|HTTPSProxy|HTTPSPort'
python3 -c "import urllib.request as u; print(u.getproxies())"
grep -n fetch_order /Users/th/GitHub/loom/config/rss-feeds.yml
```

```2026-12-03 08:07 PST
log=pipeline-20261203-235245.log
(matches: 0)                                  ← no failure signature in the last run
https://krebsonsecurity.com/    proxy=[000] direct=[200]
https://danielmiessler.com/    proxy=[000] direct=[200]
  HTTPEnable : 1   HTTPProxy : 127.0.0.1   HTTPPort : 7897
  HTTPSEnable : 1   HTTPSProxy : 127.0.0.1  HTTPSPort : 7897
{'http': 'http://127.0.0.1:7897', 'https': 'http://127.0.0.1:7897', 'all': 'http://127.0.0.1:7897', 'no': '127.0.0.1,localhost,::1'}
10:  fetch_order: direct_first
```

Reading at the time of writing: **the proxy path is dead** (`000`) while direct works
(`200`), yet the last run shows `matches: 0` — because `fetch_order: direct_first` is in
effect. So: proxy dead **+ `direct_first`** = no incident. Proxy dead **+ a run full of
`SSL: UNEXPECTED_EOF`** = `direct_first` is not being honoured (config reverted, or a code
path bypassing it) → that is the bug.

Attribution table:

| Signature | Meaning | Action |
|---|---|---|
| `SSL: UNEXPECTED_EOF` dominating, `Direct rescue:` counter > 0 | proxy foreign routing dead; direct fallback is rescuing | keep `direct_first`; fix mihomo when convenient |
| same, `Direct rescue: 0` | direct fallback not firing | check `network.fetch_order`; see the guard R1 note below |
| `HTTP 404` on both paths | feed URL dead/moved | dead-source cleanup, not a fetch bug |
| proxy `000` **and** direct `000` | dead domain / connection blackhole | dead-source cleanup |
| a few timeouts / 502 | slow sources, mihomo upstream noise | nothing |

**处置**

A. **Proxy routing dead** — it is a `managed-macmini-openclaw-proxy` cron line (mihomo /
Clash Verge); restarting it is outside this repo. The pipeline's answer is already shipped:
`network.fetch_order: direct_first` in `config/rss-feeds.yml`. Confirm it is set:

```bash
grep -n 'fetch_order' /Users/th/GitHub/loom/config/rss-feeds.yml     # expect: direct_first
```

If a change is needed, edit that one key (R1: never hardcode a proxy or an opener in code —
`ProxyHandler({})` is banned by `guard.sh`).

B. **Re-fetch now** — one real feed end to end, read its output (rescue markers must fire):

```bash
cd /Users/th/GitHub/loom
uv run --with pyyaml --with feedparser python3 scripts/rss-fetch.py --feed Krebs on Security   # 【生产执行】 writes the queue
```

Not run here (it enqueues real articles). Restricted variant that was run — the full fetch
in dry form is not available in `rss-fetch.py`; the closest read-only check is the curl
pair above (`proxy=[000] direct=[200]`).

**验证** — do not call it fixed until **both** hold:
1. The single-feed run above prints a fetch count > 0 and, when the proxy is down, a rescue marker.
2. The next scheduled run's signature grep (step 1) no longer shows the dominant error.

```bash
L=$(ls -t /Users/th/GitHub/TechLoom/logs/pipeline-*.log | head -1); grep -E 'New articles|Direct rescue|Errors:' "$L" | tail -3
bash /Users/th/GitHub/loom/scripts/smoke-test.sh | grep -E 'Feed health|Source diversity'
```

---

## 4. DLQ > 300

**症状** — smoke: `⚠️ Failed tasks: N (growing, needs attention)` with N > 300. Today the DLQ
is **353**, of which **316 are PERMANENT** — they will never retry and are *expected* to stay.
So "DLQ > 300" is only actionable when the **non-permanent** part grows.

**诊断**

```bash
cd /Users/th/GitHub/loom
uv run --with pyyaml --with feedparser python3 scripts/ingest/retry_dlq.py --dry-run   # read-only (opens the DB mode=ro)
uv run --with pyyaml --with feedparser python3 scripts/ingest/retry_dlq.py --report | sed -n 1,14p
sqlite3 "file:/Users/th/GitHub/TechLoom/data/task-queue.db?mode=ro" "SELECT COUNT(*) FROM ingest_tasks WHERE status='failed'"
bash scripts/install-dlq.sh --check                                                     # is the cron line there?
```

```2026-12-04 00:07 SGT
DLQ_DRY_RUN total_failed=353 retried=37 archived=0 permanent=316 skipped=0
### 按错误类型分布
| permanent    | 316 | 0-0 |
| recoverable  | 35  | 0-0 |
| transient    | 2   | 0-0 |
dlq: NOT installed correctly (matching lines: 0)        ← cron line not installed (sandbox blocker, §1 处置 A)
```

Math: `retried=37` = 35 recoverable + 2 transient. `permanent=316` is the floor the count
cannot drop below by retrying. Read `--report` for *why* they are permanent.

**处置**

A. **Recoverable backlog** — this is what `dlq-cron.sh` does every 6h once installed:

```bash
bash scripts/dlq-cron.sh --dry-run                        # dry: lists what it would retry, writes nothing
uv run --with pyyaml --with feedparser python3 scripts/ingest/retry_dlq.py   # 【生产执行】 the real retry
```

```dry-run, 2026-12-04 00:07 SGT (exit 0)
[retried] 2026-09-16-trump-goes-full-hoax-on-ai-expectation-risk.md (recoverable, round 1)
[retried] 2026-09-17-ai-186-the-world-takes-notice.md (recoverable, round 1)
... and 17 more (use --max to narrow)
```

Why the write is production-only: it flips `ingest_tasks` rows to `pending` on the live DB,
and it **must not** run while a Smart Runner is alive (`dlq-cron.sh` yields with `DLQ_SKIP`
in that case). Proven against a *copy* of the live DB in smoke (`DB copy unchanged`) and in
`tests/test_dlq_recovery.py`.

B. **Cron line missing** → `bash scripts/deploy.sh` 【生产执行】 (see §1 A).

C. **Retries exhausted** — a recoverable item that fails `dlq` rounds becomes permanent and
appears in `--report` under 🔴 永久失败. Those need a human (dead URL, content filter…).
Archive nothing by hand.

**验证**

```bash
uv run --with pyyaml --with feedparser python3 scripts/ingest/retry_dlq.py --dry-run | grep DLQ_DRY_RUN
sqlite3 "file:/Users/th/GitHub/TechLoom/data/task-queue.db?mode=ro" "SELECT status, COUNT(*) FROM ingest_tasks GROUP BY status"
bash scripts/smoke-test.sh | grep -E 'Failed tasks|DLQ dry-run'
```

Expected after a real retry: `pending` up by ~37, `failed` down to ≈ 316, then `pending`
drains to 0 as the runner ingests them. `Failed tasks: 316 (acceptable)` in smoke once < …
the smoke threshold is 200 — so smoke will keep **warning** at 316 until the permanent items
are cleaned up by hand. That warning is correct; do not "fix" it by raising the threshold.

---

## 5. Disk / host heat

**症状** — fans, sluggish host, `pipeline` blamed for slowness, deploy/smoke suddenly slow.
Rule from the triage skill: **show that loom's own processes are idle before blaming the
pipeline.**

**诊断** (one batch, all read-only)

```bash
date; uptime; sysctl -n hw.ncpu; pmset -g therm; sysctl vm.swapusage
ps aux -r | head -8 | cut -c1-130
ps -axo %cpu,%mem,etime,command | grep -E 'loom|rss-fetch|pipeline_runner|smart_runner|curator' | grep -v grep \
  | awk '{c+=$1; m+=$2; n++} END {printf "loom-family procs=%d cpu=%.1f%% mem=%.1f%%\n", n, c, m}'
df -h /System/Volumes/Data; du -sh /Users/th/GitHub/TechLoom/logs
ls /Users/th/GitHub/TechLoom/logs/crontab.backup.* 2>/dev/null | wc -l
ps -axo pid,etime,%cpu,comm | grep -E 'mds|mdworker' | grep -v grep | wc -l
docker stats --no-stream --format '{{.Name}}: CPU {{.CPUPerc}} MEM {{.MemUsage}}'
```

```2026-12-03 08:07 PST
8:07  up 36 days, 21:42,  load averages: 2.48 2.22 2.08       (ncpu=10 → load is fine)
Note: No performance warning level has been recorded
total = 4096.00M  used = 2999.38M  free = 1096.62M               ← swap 73% used: watch, not yet pressure
th  4967  48.3  7.8  … /opt/homebrew/opt/node/bin/node …        ← the OpenClaw gateway, not loom
loom-family procs=3 cpu=1.8% mem=0.0%                           ← loom is idle
/dev/disk3s5   228Gi  151Gi  38Gi  80%                           ← DATA volume 80% full, 38 GiB free
9.4M  /Users/th/GitHub/TechLoom/logs
crontab backups: 7
mds+mdworker procs: 3
md-instance: CPU 0.00% MEM 114.3MiB / 7.748GiB
```

Attribution:
- load ≫ `ncpu` for the 15-min average, or one process > 100% CPU → that process, by family
  (`node` = gateway · `mds_stores` + many `mdworker_shared` = Spotlight storm ·
  `Virtualization.VirtualMachine` = Docker Desktop VM).
- `pmset -g therm` empty means no warning was *recorded*, not that the machine is cool.
- swap used ≈ total → memory: `ps aux -m | head`.
- **Disk**: the loom footprint is tiny (logs 9.4M). The 80% is not loom. Note
  `crontab.backup.*` files: each real deploy that changes the crontab adds one.

**处置**

A. **Loom is the offender** (rare; a runaway `smart_runner`/LLM loop) → §2 B. Do **not**
kill a user's Docker job or delete volumes without asking.

B. **Disk** — loom-owned things you may remove are only its own backups; keep the newest:

```bash
ls -lt /Users/th/GitHub/TechLoom/logs/crontab.backup.* | head            # read-only
ls -t /Users/th/GitHub/TechLoom/logs/crontab.backup.* | tail -n +4        # dry: what would go
# real:   ls -t /Users/th/GitHub/TechLoom/logs/crontab.backup.* | tail -n +4 | xargs rm    【生产执行】
bash scripts/log-rotate.sh --dry-run                                       # dry: shows what it would do
bash scripts/log-rotate.sh                                                # 【生产执行】 rotates pipeline logs
```

```
(dry list, 2026-12-03) 4 of 7 backups would go: crontab.backup.20261202-223738 … -223452
(log-rotate --dry-run, 2026-12-03, exit 0)
📊 Summary: 337 deleted, 380 compressed
   Total: 555 files, 9.4M
```

The rest of the 151 GiB is outside this repo — find it with `du -xhd1 ~ 2>/dev/null | sort -h | tail`
and decide per directory. Nothing else in this section is loom's to delete.

C. **Spotlight storm / Docker / sync** — follow `mdutil -as`, `docker stats`, the
Syncthing status API as in the triage skill; `sudo -n true` first — if it fails, hand the
exact command to the user instead of running it.

**验证** — load trending down, the offender < ~30% CPU, no new `*.diag` in
`/Library/Logs/DiagnosticReports`, and loom still idle:

```bash
uptime; ps aux -r | head -5 | cut -c1-120; df -h /System/Volumes/Data | tail -1
```

---

## Deploy (reference)

`bash scripts/deploy.sh` = guard → pytest → install-schedule-guard → install-dlq → smoke →
`--check` (all run, aggregated). Fail-fast. Idempotent (rerun = `no change`).
`notify --check` is **advisory** (alerts not live ≠ deploy failed). Everything else failing
→ exit 1.
