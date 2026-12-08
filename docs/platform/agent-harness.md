# Agent Harness & Memory

**Purpose:** Execute autonomous employee work inside isolated Plane 2 sandboxes using standard ACP coding harnesses, bounded shifts, clean context rollover, and Git-backed institutional memory—without re-inventing bespoke tool loops or leaking credentials.

---

## 1. Two-Layer Context Split

Employee context is split across two physically separated layers so Plane 1 system rules stay KV-cache-friendly and tamper-proof while employee workspaces remain 100% employee-owned:

- **Layer 1 (Staged Outside `/repo`, Read-Only to Employee):** System operating instructions (`agent/state_dir.py`), `O(1)` capability summary (fixed Core capability categories plus a constant-size external connector discovery pointer so prompt byte size stays constant across `1..50+` connectors), `sd` CLI cheat-sheet, and prebuilt company skill pointers—staged by Plane 1 at shift start outside `/repo` so employees cannot alter global guardrails or invalidate KV-cache prefixes. Dynamically discovered schemas or mid-shift notes append strictly at the tail of `/tmp/shift_prompt.md` (**Append-Only Deferred Context**, `deferred_context_md`).
- **Layer 2 (100% Employee-Owned Inside `/repo/agents/<id>/`):** `AGENTS.md`, `MEMORY.md`, `memory/*.md`, and `.agents/skills/<name>/SKILL.md`, with `cwd = /repo/agents/<id>`. Shared company files (`CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`, `company/**`) are readable and editable only through `work/<id>/<slug>` branches + `company.publish`.

---

## 2. Transactional Shift State Machine (`agent/runner.py`, `company/dispatch/dispatcher.py`)

Every employee activation runs as a bounded **Shift** with at most one active shift per employee:

1. **Claim & Fence:** `ShiftDispatcher` atomically claims due `inbox` items for one `session_scope`, inserts a `shifts` row with monotonic `fencing_token++` and an immutable `ExecutionProfile` snapshot, and issues an in-memory 256-bit `ShiftToken`.
2. **Context VM Decision & 4-Section Anchored Compression (`company/dispatch/context_vm.py`):** Decides whether to resume a warm sandbox session (`resume -> load -> fresh`) or trigger a clean session rollover (when peak context ratio crosses `session_rollover_ratio`, scope changes, work closes into `done` or `cancelled` with `completed_at_ns > entry.last_reset_at_ns`, or a prior shift tainted the session). Scope state persists atomically in `<data_dir>/state/agents/<agent_id>/scope_state.json` so restarts, cancellations, reopens, and independent assignee/reviewer resets remain durable. Rollover handoffs emit and iteratively merge 4 fixed anchored headings (`### Intent`, `### Artifact & File Trail`, `### Decisions & Constraints`, `### Next Steps`) within a bounded byte budget.
3. **Wake Context Hydration (`company/dispatch/wake_context.py`):** Builds a bounded (`<= 32 KiB`) self-contained `shift_prompt.md` with charter excerpt, claimed events, active work/review context, explicit `(+N omitted)` counts via `BoundedList`, optional 4-section handoff summary, untrusted-data framing for external payloads, and tail-appended `deferred_context_md`.
4. **Provision, Sync & Orphan Reconciliation:** Acquires a warm or fresh Plane 2 sandbox via `SandboxRuntime` stamped with `sourdough.instance_id`, `sourdough.run_token`, and `sourdough.agent_id`, injects strictly non-secret `SOURDOUGH_PROXY_URL` (`:8000`) + `SOURDOUGH_SHIFT_TOKEN`, syncs `/repo` via `/v1/git/repo.git`, and runs the ACP adapter. On Control Plane startup, `CompanyDispatcher.startup_reconcile()` invokes `sandbox.reconcile_orphans(instance_id, active_run_token)` to clean stale containers matching the same `instance_id` with a prior `run_token` without touching sibling instances or active shifts.
5. **Unified ACP Execution (`agent/adapters/acp.py`):** Invokes `acpx --ttl 2 --format json --max-turns <N>` with explicit-`argv` `no-stdin` execution and zero `--mcp-config`. `--ttl 2` guarantees no immortal background queue daemons survive holding revoked tokens while preserving short warm-session reuse.
6. **Three-Mode Steer (`POST /v1/admin/agents/{id}/steer`):**
   - `follow_up` — Enqueues a normal non-interrupting `inbox` item.
   - `interrupt` — Sends `acpx cancel`, settles the active shift, and immediately dispatches a `priority = 0` shift.
   - `emergency_pause` — Engages `Operational Pause`, revokes `ShiftToken` in `0ms`, and kills the active sandbox.
7. **Two-Phase Monotonic `Deadline`, Drain, Push & Settle (`foundation/deadline.py`):** A single monotonic `Deadline(work_s, finalize_s)` (`time.monotonic()`, idempotent `begin_finalize()`) budgets execution, cooperative cancel, `_git_push`, `acpx` queue drain, and `sandbox.release()`. If `sandbox.release()` raises, `AgentRunner` logs a structured warning and sets `ShiftExecutionResult.cleanup_incomplete = True` (never silently swallowing release failures). At completion, the runner parses the NDJSON transcript at the boundary into a structured **`ShiftReceipt`** (`agent/receipt.py`), settles `usage_records`, records `shifts` completion (`no_op`, `outcome_summary`), updates Context VM state, and revokes the `ShiftToken`.

---

## 3. Git-Native Memory & Three-Stage Dreaming (`agent/consolidation.py`)

- Employees maintain curated procedural memory in `/repo/agents/<id>/MEMORY.md` and detailed episodic logs in `/repo/agents/<id>/memory/`.
- Scheduled `memory.consolidation_due` shifts execute on the employee's own immutable `(adapter, provider)` strictly when new activity exists (`$0` skip when idle).
- **Guardrails:** `pre-receive` and consolidation gates enforce a `200 lines / 16 KiB` cap on `MEMORY.md`, run `foundation/scrubbing.py` (Redaction Gate), and divert any edit deleting `> 50%` of `MEMORY.md` into a `consolidation-review/<id>/<shift>` branch for review instead of pushing directly to `main`.

---

## Target Evolution (Proposed RFCs)

- Shift-Sticky Cache-Aware Model Routing (`dispatcher.py`, never mid-shift in `llm.py`): **[RFC 04](../engineering/rfcs/04-validation-governance-readiness-and-signals.md)**.
