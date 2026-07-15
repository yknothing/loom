# Postmortem: Daemon Mode Hardening — Why Did Issues Slip Through?

**Date:** 2026-07-15  
**Author:** CEO Agent  
**Severity:** P2 (no user impact — caught during review before production)  
**Context:** ADR-005 daemon mode had 4 issues found during adversarial review, plus 1 additional bug found by Bruce's Q4 challenge

## Summary

The initial daemon mode implementation (commit `de2366e`) shipped with:
- Log file growing unboundedly (no rotation)
- PID wait timeout too short (5s) with orphan risk
- Status showing stale log data from previous runs
- No foreground guard (agent could bypass daemon mode)

An adversarial review by the CEO agent caught a 5th bug: `--step` was incorrectly blocked by the foreground guard. This bug existed because the help text claimed "`--step` always works" but the code path sent `--step` through the foreground guard.

**The core question Bruce asked: Why wasn't this caught by automated tests?**

## Timeline

| Time | Event |
|------|-------|
| ~04:23 | Bruce requested 4 fixes (log rotation, PID wait, status filter, design mechanism) |
| ~04:23 | Subagent spawned for TDD implementation |
| ~04:35 | Subagent completed: 21 tests, all green, committed |
| ~04:36 | CEO adversarial review found `--step` guard bug (test claimed it works, code blocked it) |
| ~04:38 | Fix committed, tests updated to 22 |
| ~04:52 | Bruce challenged: "为什么现在才发现？为什么没有自动化测试覆盖？是否还有其他类似的问题？" |

## Root Cause Analysis

### Why The `--step` Bug Wasn't Caught By Subagent Tests

The subagent wrote this test:

```python
def test_status_and_kill_not_blocked_by_guard(self, monkeypatch):
    """--status and --kill should work regardless of guard."""
    # ...
    assert pr._check_foreground_guard.__name__ == "_check_foreground_guard"
```

**This test asserts nothing about `--step` behavior.** It checks that a function exists with a certain name — a structural assertion, not a behavioral one. The subagent wrote a test for the claim "status and kill not blocked" but the actual code path for `--step` was never tested.

**Violation of R8 (test as specification):** The test should have verified "when `--step` is passed in agent context, it does NOT raise SystemExit". Instead it verified "a function named `_check_foreground_guard` exists".

### Why The Other 4 Issues Existed In The First Place

The original daemon mode implementation (commit `de2366e`) was written by the same subagent pattern: implement feature → write basic tests → ship. The tests verified:
- Daemon fork works
- PID file is written
- Status JSON is produced

But did NOT verify:
- Log file doesn't grow infinitely ← **no negative test**
- Status log_tail is relevant to current run ← **no data freshness test**  
- Agent can't accidentally bypass daemon mode ← **no adversarial test**
- PID wait handles edge cases ← **no timeout test**

This is the **"happy path testing" anti-pattern**: tests verify that the feature works in the normal case, but don't probe for failure modes or missing safeguards.

### Deeper Pattern: Missing Adversarial Review Step

Our TDD skill says:
> RED → GREEN → REFACTOR

But TDD alone doesn't catch missing features. TDD catches bugs in code that exists. It doesn't answer: "what important behavior did we forget to implement?"

The missing step is **adversarial review**: after GREEN, before marking complete, explicitly ask:
1. What claims does the documentation/help text make? Is each claim tested?
2. What failure modes exist for each component? Are they tested?
3. What should NOT happen? Are there negative tests?
4. What does the agent/consumer actually need from this? Is it tested?

### Systemic Findings

**Audit of pipeline_runner.py test coverage:**
- 29 functions total
- 9 have test coverage (31%)
- 20 untested (69%)

**Critical untested modules in the codebase:**

| Module | Lines | Risk |
|--------|-------|------|
| `circuit_breaker.py` | 202 | Production reliability logic with zero tests |
| `error_classifier.py` | 145 | Error routing decisions with zero tests |
| `retry_dlq.py` | 217 | DLQ retry logic with zero tests |
| `providers.py` | 236 | API key resolution with zero tests |
| `rate_limiter.py` | 125 | Rate limiting with zero tests |
| `probe.py` | 94 | Health checking (prior incident root cause!) |

**These are the same class of risk that caused the 2026-06-22 probe false-negative incident.** Critical infrastructure code with zero test coverage.

## Action Items

### A. Immediate (Done)

- [x] Fix the 4 daemon hardening issues
- [x] Fix the `--step` guard bypass bug  
- [x] 22 semantic tests covering daemon mode
- [x] ADR-005 updated with design principles

### B. Short-term (This Week)

- [ ] **Add tests for `_kill_daemon()`** — this is a critical operational function with zero coverage
- [ ] **Add tests for `_filter_log_tail()` edge cases** — already being enhanced by Q3 subagent
- [ ] **Audit all help text/docstrings in pipeline_runner.py** — verify every claim has a test
- [ ] **Add negative tests for foreground guard** — "does DAEMON_REQUIRED=empty string work?"

### C. Medium-term (This Sprint)

- [ ] **Test coverage for critical untested modules** (priority order):
  1. `circuit_breaker.py` — reliability logic, must be correct
  2. `error_classifier.py` — error routing, affects DLQ behavior
  3. `probe.py` — prior incident root cause, still untested
  4. `retry_dlq.py` — DLQ retry logic
  5. `providers.py` — API key resolution
  6. `rate_limiter.py` — rate limiting

### D. Process Changes

1. **Adversarial review checklist** (add to AGENTS.md R-rules):
   ```
   R11: Adversarial Review Before Completion
   - After GREEN, before claiming done:
     1. List every claim in docstrings/help text → verify each has a test
     2. List every failure mode → verify each has a negative test
     3. List every consumer need → verify each has a behavioral test
     4. Read the code paths → verify tests exercise actual paths, not just function existence
   ```

2. **Subagent review protocol**: When a subagent completes TDD work, the reviewing agent must:
   - Read the actual test assertions (not just count "N tests passed")
   - Identify any structural-only tests (testing existence, not behavior)
   - Run the code paths mentally to verify they match claims

3. **Coverage gate for critical paths**: Any module touching reliability (circuit breaker, retry, error classification, probe) must have ≥80% test coverage before commit.

## Lessons

1. **Tests that assert "function exists" are not tests.** They're tautologies. A test must verify behavior, not structure.

2. **TDD doesn't catch missing features.** It catches bugs in what you built. Adversarial review catches what you forgot to build.

3. **Happy path testing is the most common testing anti-pattern.** Every developer tests that their feature works. Few test that it fails gracefully, that edge cases are handled, that documentation matches behavior.

4. **The subagent pattern amplifies this risk.** A subagent under time pressure writes tests that pass, not tests that probe. The reviewing agent must be the adversarial layer.

5. **Critical infrastructure without tests is a ticking bomb.** We have 6 modules with zero test coverage totaling ~1000 lines of reliability code. This is the same pattern that caused the 2026-06-22 probe incident.

## Metrics

| Metric | Before | After (target) |
|--------|--------|----------------|
| pipeline_runner.py test coverage | 31% (9/29) | ≥80% |
| Critical modules with tests | 0/6 | 6/6 |
| Adversarial review step | Not in process | Mandatory (R11) |
| Help text claims tested | 0% | 100% |

## References

- ADR-005: Daemon Process Isolation
- ADR-002: Probe False Negative Incident (same root cause: untested critical path)
- 2026-06-16 Curator quality incident (same root cause: test verified existence, not semantics)
- `tests/test_daemon_mode.py` — 22 tests (the model for future critical path testing)
