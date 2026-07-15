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
| `--step <name>` | Run single step (bypasses foreground guard) | varies |
| `--allow-foreground` | Override guard for dev testing | varies |

All control commands return in under 1 second. The agent session's 1800s cron timeout now gates the _polling loop_, not individual exec calls.

### Hardening (2026-07-15 v2)

Four issues identified and fixed after initial implementation:

1. **Log rotation**: Daemon log rotates at 5MB, keeps 3 backups. Best-effort (disk full → skip, don't block).
2. **PID wait recovery**: Timeout 5s→15s, with `ps` fallback to find orphaned grandchild.
3. **Status log filtering**: `--status` filters log_tail by run_id, preventing stale data misjudgment.
4. **Foreground guard**: Agent context auto-detected; full pipeline blocked, `--step` and `--daemon` bypass.

### Design Principle: Make the Safe Path the Default Path

The foreground guard embodies a key design principle for LLM-agent-facing tools:
- **Default behavior = safe behavior** (daemon mode, or blocked)
- **Unsafe behavior requires explicit opt-in** (`--allow-foreground` flag)
- **Quick safe operations always work** (`--step`, `--status`, `--kill`)

This prevents the agent from accidentally choosing a path that leads to SIGTERM, regardless of which model is running or what timeout it picks.

### Design Principle: Structurally Prevent Recurring Failures

The original problem (agent choosing too-short timeout) recurred for 3+ weeks across 5+ incidents because the fix was attempted at the wrong level:
- ❌ Prompt engineering ("use timeout=3600") → agent ignored it
- ❌ Internal signal handling (ADR-003) → external kill beat it
- ✅ Process isolation (double-fork) → structurally decoupled lifecycle

**Lesson: When the same failure recurs 3+ times, the fix is at the wrong architectural level. Escalate to structural decoupling.**

### Process Mechanism: Adversarial Review + Semantic Tests

The hardening v2 fixes were found through adversarial review of the initial implementation. Two process mechanisms prevent recurrence:

1. **Test semantic behavior, not existence**: Tests verify "guard blocks foreground in agent context" (semantic), not "guard function exists" (structural).
2. **Adversarial review after implementation**: Before marking complete, explicitly enumerate: What does the help message claim? Does the code match the claim? What path does --step actually take? What if env vars are empty strings?

## Consequences

### Positive

- **Zero tolerance for exec timeout**: daemon is immune to agent-chosen timeouts
- **Simple agent contract**: 3 commands, each <1s, no more `while kill -0` loops
- **State visible**: `--status` gives exact pipeline progress, not just "it's running"
- **Backward compatible**: `--daemon` is optional; foreground mode unchanged (with guard)
- **Self-cleaning**: daemon PID removed on completion or kill; stale PID detection built-in
- **Self-healing**: orphaned daemon can be found via `ps` fallback

### Negative

- **Two PID files**: `/tmp/loom-pipeline-daemon.pid` + `/tmp/loom-pipeline.pid`
- **Double-fork complexity**: harder to debug if fork itself fails
- **Log rotation adds I/O at startup**: mitigated by best-effort design

### Risks and Mitigations

| Risk | Mitigation |
|------|-----------|
| Daemon leak (kill fails) | Stale PID detection + `--daemon` refuses if PID alive |
| Log fills /tmp | Rotation at 5MB, 3 backups max = 20MB ceiling |
| ps finds wrong process | Matches `pipeline_runner.py --daemon` specifically, excludes self |
| Agent bypasses guard | `--step` allowed (quick), full pipeline blocked, `--allow-foreground` for dev |

## Alternative Considered

### A. Fix the agent's exec timeout choice (cron prompt change)
- Rejected: Not reliable. LLM agents are not deterministic.

### B. Pre-wrap pipeline in a background shell script
- Rejected: `&` from shell still ties to the agent's process group.

### C. Use cron directly (not via OpenClaw agent)
- Rejected: Loses the agent's intelligence (quality checking, conditional delivery).

### D. Use systemd service
- Rejected: OS-level dependency. Cron + daemon is simpler and self-contained.

## References

- ADR-003: Pipeline Resilience Architecture
- ADR-002: Probe False Negative Incident
- 2026-07-14 cron failure analysis (SIGTERM at 299s)
- `tests/test_daemon_mode.py` — 22 tests covering all hardening fixes
