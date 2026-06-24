# ADR-003: Pipeline Resilience Architecture

**Status:** Accepted  
**Date:** 2026-06-23  
**Author:** CEO Agent (Architect)  
**Supersedes:** ADR-002 (probe advisory mode — incorporated as Layer 1)

## Context

The Cognitive Flywheel pipeline (`full-pipeline.sh`) has suffered repeated silent failures:

- **2026-06-22**: Probe false negatives blocked ingest (ADR-002 fixed the probe)
- **2026-06-23**: Ingest process died mid-batch (4/12 done, 1 orphaned running, 7 pending). No digest generated. Bruce discovered the failure manually.

Despite multiple point fixes (probe advisory mode, circuit breaker, curator fail-fast), the pipeline remains fragile because **the process lifecycle layer was never addressed**.

## Problem Analysis

### Root Cause: Missing Resilience Layers

The pipeline has three layers of concern, but only Layer 1 was partially addressed:

| Layer | Concern | Status |
|-------|---------|--------|
| 1. Provider health | Can we reach the LLM API? | ✅ ADR-002 (advisory probe + circuit breaker) |
| 2. Process lifecycle | Is the ingest process alive? | ❌ Not addressed |
| 3. Output guarantee | Will the user get a digest? | ❌ Not addressed |

### Failure Modes Not Handled

1. **SIGTERM from cron timeout**: `full-pipeline.sh` has no signal handler. When cron kills it, all state is lost.
2. **Subprocess death**: `parallel_runner.py` dies silently. No watchdog detects this. Orphaned `running` tasks persist.
3. **No checkpointing**: If pipeline is killed at Step 3, restarting means re-running Steps 1-2 (wasteful) or manually skipping them (error-prone).
4. **No degraded output**: If ingest fails, digest is never generated. Bruce gets nothing.
5. **No self-healing**: Orphaned `running` tasks require manual SQL intervention.

### Why Previous Fixes Were Insufficient

Each fix addressed a single failure mode in isolation:
- Probe fix → Layer 1 only
- Circuit breaker → Layer 1 only
- Curator fail-fast → Layer 3 only (but unreachable if Layer 2 fails)

A resilient system requires all three layers working together.

## Decision

### Architecture: Three-Layer Resilience

```
┌─────────────────────────────────────────────────────┐
│ Layer 3: Output Guarantee                            │
│ Digest ALWAYS runs with available data               │
│ Degraded output > no output                          │
├─────────────────────────────────────────────────────┤
│ Layer 2: Process Lifecycle                           │
│ PID file + signal handler + watchdog + heartbeat     │
│ Orphaned state auto-recovery                         │
├─────────────────────────────────────────────────────┤
│ Layer 1: Provider Health                             │
│ Advisory probe + circuit breaker (ADR-002)           │
│ Provider rotation on high failure rate               │
└─────────────────────────────────────────────────────┘
```

### Component Changes

#### 1. New: `pipeline_runner.py` (replaces `full-pipeline.sh`)

Python orchestrator with:
- **Checkpoint-based resumability**: Each step records completion in `pipeline_state` table. On restart, resume from last completed step.
- **Signal handling**: SIGTERM/SIGINT → graceful shutdown with checkpoint.
- **Step isolation**: Each step's failure doesn't prevent subsequent steps from running (where possible).
- **Degraded output guarantee**: Step 5 (digest) always executes, even if Step 3 (ingest) failed.
- **PID file**: `/tmp/loom-pipeline.pid` for external monitoring.

#### 2. Enhanced: `parallel_runner.py`

- **PID file**: Writes PID to `{log_dir}/ingest.pid` on start, removes on exit.
- **Heartbeat file**: Updates `{log_dir}/ingest-heartbeat.txt` every 30s during processing.
- **Graceful shutdown**: Handles SIGTERM by completing current task, then exiting.

#### 3. Enhanced: `watchdog-ingest.sh`

- **Heartbeat monitoring**: Checks heartbeat file freshness. If stale > 2min, process is dead.
- **PID verification**: Checks PID file AND `ps -p $PID` before declaring alive.
- **Auto-restart**: If dead + pending tasks exist → restart ingest.
- **Restart limit**: Max 3 restarts per pipeline run to prevent infinite loops.
- **Alert on excessive restarts**: Logs WARNING after 2+ restarts.

#### 4. New: `pipeline_state` table

```sql
CREATE TABLE IF NOT EXISTS pipeline_state (
    run_id TEXT PRIMARY KEY,
    step TEXT NOT NULL,
    status TEXT DEFAULT 'running',
    started_at TEXT DEFAULT (datetime('now')),
    completed_at TEXT,
    error TEXT,
    metadata TEXT
);
```

Checkpoints: `fetch`, `enqueue`, `ingest`, `sync`, `digest`.

#### 5. Updated: `smoke-test.sh`

New checks:
- Pipeline PID file freshness
- Ingest heartbeat freshness
- No orphaned running tasks
- Digest exists even if ingest had failures

### Bug Fix: `smart_runner.sh` line 14

Line 14 is missing a `#` prefix on a continuation comment line, causing `codes: command not found`. Fixed.

## Consequences

### Positive

- Pipeline survives SIGTERM (cron timeout) gracefully
- Ingest process death is detected and auto-recovered within 5 minutes (watchdog interval)
- Digest is always generated, even with degraded content
- State is always consistent (no orphaned running tasks > 10 min)
- Checkpointing enables fast resume after interruption

### Negative

- Increased complexity: Python orchestrator replaces shell script
- New dependency: `pipeline_state` table must be maintained
- Watchdog adds a second cron job dependency

### Risks

- If both pipeline AND watchdog die simultaneously, manual intervention needed
- Mitigation: watchdog runs on separate cron schedule, independent of pipeline

## Alternatives Considered

### A. Keep shell script, add signal traps
Rejected: Shell signal handling is fragile. Python gives us structured error handling, proper subprocess management, and better testability.

### B. Use systemd for process supervision
Rejected: Adds OS-level dependency. Cron + watchdog is simpler and already in use.

### C. Make each step a separate cron job
Rejected: Loses pipeline ordering guarantees and makes checkpointing harder.

## References

- ADR-001: Curation Quality Redesign
- ADR-002: Probe False Negative Incident
- MEMORY.md: 后台进程运维规则
