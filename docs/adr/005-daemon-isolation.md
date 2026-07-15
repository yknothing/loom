# ADR-005: Daemon Process Isolation

**Status:** Accepted  
**Date:** 2026-07-15  
**Author:** CEO Agent (Architect)  
**Supersedes:** ADR-003 (incorporates its output guarantee, fixes its lifecycle gap)

## Context

The Cognitive Flywheel morning cron has suffered repeated SIGTERM aborts for 3+ weeks. The pattern:

| Date | Outcome | Root Cause |
|------|---------|------------|
| 7/14 | SIGTERM at 299s, digest missing | `exec timeout:300` (chosen by LLM agent, not config) |
| 7/9 | SIGTERM, digest missing | Same |
| 7/8 | Partial ingest, digest rescued | Same |
| 7/7 | SIGTERM, digest missing | Same |
| 7/2 | SIGTERM, digest missing | Same |

Despite ADR-003 (checkpointing, signal handling, output guarantee) and ADR-002 (probe advisory), the pipeline kept dying because the agent-selected `exec timeout:300` was too short (ingest takes 30s/article, 14 articles = 7+ minutes).

### Why ADR-003 Was Insufficient

ADR-003 gave the pipeline _internal_ resilience (signal handlers, checkpoints, degraded output) but the _external_ lifecycle remained tied to the agent's exec session. The agent chose `timeout:300`, and when the exec timed out, OpenClaw killed the entire subprocess tree — including the signal-handling pipeline.

ADR-003's signal handler works when SIGTERM comes from `kill` or system shutdown. It does NOT protect against OpenClaw's exec timeout, which kills the parent `exec` process tree.

### Why We Can't Just Change the Cron Prompt

The cron payload says "run the pipeline" — it's up to the LLM agent to choose exec parameters. Different agents / different models make different choices. We've seen:
- `timeout: 300` (zai/glm-5.2, 2026-07-14)
- `timeout: 300, yieldMs: 60000` (zai/glm-5.2, 2026-07-14)
- Agent waits/loops with `while kill -0` pattern (no timeout, but wastes tokens)
- DeepSeek sometimes chooses longer timeouts

This is not a single-model problem. It's a structural coupling problem: **the pipeline's lifecycle should not depend on the LLM agent's exec parameter choices**.

## Decision

### Architecture: Daemon Process Isolation

Detach the pipeline from the agent session's process tree entirely:

```
┌─ Cron Session (agent) ────────────────┐
│ 1. ──daemon → fork → return <1s       │  ← agent never waits for pipeline
│ 2. ──status → JSON <1s                │  ← poll every 30-120s
│ 3. ──kill (on timeout) + read digest  │  ← cron's 1800s timeout, not exec's
└───────────────────────────────────────┘
          ↓ (daemon PID file)
┌─ Daemon Process (independent) ────────┐
│ double-fork → setsid → run pipeline    │  ← zero coupling to agent session
│ PID: /tmp/loom-pipeline-daemon.pid     │
│ Log: /tmp/loom-pipeline-daemon.log     │
│ Immune to: exec timeout, agent crash   │
└───────────────────────────────────────┘
```

### New CLI Surface

| Flag | Purpose | Max exec time |
|------|---------|--------------|
| `--daemon` | Double-fork and run pipeline in background | <1s |
| `--status` | JSON status: alive/running/completed/steps/log_tail | <1s |
| `--kill` | SIGTERM daemon + wait 10s + SIGKILL if stuck | <1s |

All three commands return in under 1 second. The agent session's 1800s cron timeout now gates the _polling loop_, not individual exec calls.

### Double-Fork Rationale

```
Fork 1: parent → exit (original caller gets PID immediately)
         child → setsid() → fork 2

Fork 2: child → write PID file → exit
         grandchild → actual daemon (run pipeline)
```

- `setsid()` creates a new session → grandchild is NOT in the agent's process group
- Grandchild is NOT a session leader → can never re-acquire a controlling terminal
- OpenClaw's exec timeout can only kill the original caller process (Fork 1 parent)
- The daemon grandchild survives independently

### Status Polling Protocol

`--status` returns JSON:

```json
{
  "alive": true,
  "pid": 12345,
  "run_id": "20260715-080010",
  "state": "running",
  "steps": {
    "fetch": {"status": "completed", ...},
    "enqueue": {"status": "completed", ...},
    "ingest": {"status": "running", ...}
  },
  "log_tail": ["last 20 lines"],
  "log_file": "/tmp/loom-pipeline-daemon.log"
}
```

Agent can poll this every 30-120s to check progress. No more guessing whether pipeline is alive.

### Kill + Cleanup Protocol

When cron timeout nears (e.g., 1500s of 1800s elapsed):
1. `--kill` sends SIGTERM to daemon
2. Pipeline's signal handler triggers graceful shutdown (ADR-003 checkpoints)
3. After daemon is dead: read digest from wiki/daily/YYYY-MM-DD.md
4. Deliver digest or error report

## Consequences

### Positive

- **Zero tolerance for exec timeout**: daemon is immune to agent-chosen timeouts
- **Simple agent contract**: 3 commands, each <1s, no more `while kill -0` loops
- **State visible**: `--status` gives exact pipeline progress, not just "it's running"
- **Backward compatible**: `--daemon` is optional; foreground mode unchanged
- **Self-cleaning**: daemon PID removed on completion or kill; stale PID detection built in

### Negative

- **New PID file**: `/tmp/loom-pipeline-daemon.pid` parallel to existing `/tmp/loom-pipeline.pid`
- **Double-fork complexity**: harder to debug if fork itself fails
- **Status polling relies on DB**: must check `pipeline_state` table, not just PID

### Risks

- **Daemon leak**: if `--kill` fails and daemon keeps running → next cron detects stale PID and refuses to start new daemon. Mitigation: add `--daemon --force` or detect stale PIDs.
- **Log rotation**: daemon log is `/tmp/loom-pipeline-daemon.log` (rotates per run). Large runs could fill `/tmp`. Mitigation: pipeline log already in TechLoom/logs/; daemon log is stdout/stderr only.

## Alternative Considered

### A. Fix the agent's exec timeout choice (cron prompt change)
- Rejected: Not reliable. LLM agents are not deterministic. Even with explicit instructions ("use timeout=1800"), different models/contexts make different choices. We've tried this before (7/9 cron prompt said "timeout=3600" but agent still chose 300).

### B. Pre-wrap pipeline in a background shell script
- Rejected: `&` from shell still ties to the agent's process group. OpenClaw can kill the process tree.

### C. Use cron directly (not via OpenClaw agent)
- Rejected: Loses the agent's intelligence (quality checking, conditional delivery, error reporting).

### D. Use systemd service
- Rejected: OS-level dependency. Cron + daemon is simpler and self-contained.

## Migration

### Cron Payload Update

Old (fragile):

```
1. cd ... && python3 pipeline_runner.py   → agent chooses timeout:300 → SIGTERM
```

New (resilient):

```
1. --daemon: start detached pipeline      → returns <1s
2. Poll --status every 60s until:
   a. state=completed → read digest, deliver
   b. elapsed > 1500s → --kill, read digest (degraded), deliver
   c. state=dead → read digest, deliver error report
```

### Verification

1. `--daemon` returns immediately with PID
2. `ps aux | grep pipeline_runner` shows independent process (PPID=1)
3. Kill the agent session — daemon keeps running
4. `--status` reflects real pipeline state
5. Digest generated even if agent exits early

## References

- ADR-003: Pipeline Resilience Architecture
- ADR-002: Probe False Negative Incident
- 2026-07-14 cron failure analysis (SIGTERM at 299s, timeout:300 chosen by zai/glm-5.2)
