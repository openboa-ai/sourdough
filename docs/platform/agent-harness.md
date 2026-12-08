# Agent Harness & Memory

**Purpose:** Execute autonomous employee work inside isolated Plane 2 sandboxes using standard ACP coding harnesses, bounded shifts, clean context rollover, and Git-backed institutional memory—without re-inventing bespoke tool loops or leaking credentials.

---

## 1. Two-Layer Context Split

Employee context is split across two physically separated layers so Plane 1 system rules stay KV-cache-friendly and tamper-proof while employee workspaces remain 100% employee-owned:

- **Layer 1 (Staged Outside `/repo`, Read-Only to Employee):** System operating instructions (`agent/state_dir.py`), authorized action summary, `sd` CLI cheat-sheet, and prebuilt company skill pointers—staged by Plane 1 at shift start outside `/repo` so employees cannot alter global guardrails.
- **Layer 2 (100% Employee-Owned Inside `/repo/agents/<id>/`):** `AGENTS.md`, `MEMORY.md`, `memory/*.md`, and `.agents/skills/<name>/SKILL.md`, with `cwd = /repo/agents/<id>`. Shared company files (`CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`, `company/**`) are readable and editable only through `work/<id>/<slug>` branches + `company.publish`.

---

## 2. Transactional Shift State Machine (`agent/runner.py`, `company/dispatch/dispatcher.py`)

Every employee activation runs as a bounded **Shift** with at most one active shift per employee:

1. **Claim & Fence:** `ShiftDispatcher` atomically claims due `inbox` items for one `session_scope`, inserts a `shifts` row with monotonic `fencing_token++` and an immutable `ExecutionProfile` snapshot, and issues an in-memory 256-bit `ShiftToken`.
2. **Context VM Decision (`company/dispatch/context_vm.py`):** Decides whether to resume a warm sandbox session (`resume -> load -> fresh`) or trigger a clean session rollover (when peak context ratio crosses `session_rollover_ratio`, scope changes, work closes into `done` or `cancelled` with `completed_at_ns > entry.last_reset_at_ns`, or a prior shift tainted the session). Scope state persists atomically in `<data_dir>/state/agents/<agent_id>/scope_state.json` so restarts, cancellations, reopens, and independent assignee/reviewer resets remain durable.
3. **Wake Context Hydration (`company/dispatch/wake_context.py`):** Builds a bounded (`<= 32 KiB`) self-contained `shift_prompt.md` with charter excerpt, claimed events, active work/review context, explicit `(+N omitted)` counts via `BoundedList`, optional handoff summary, and untrusted-data framing for external payloads.
4. **Provision & Sync Sandbox:** Acquires a warm or fresh Plane 2 sandbox via `SandboxRuntime`, injects strictly non-secret `SOURDOUGH_PROXY_URL` (`:8000`) + `SOURDOUGH_SHIFT_TOKEN`, syncs `/repo` via `/v1/git/repo.git`, and runs the ACP adapter.
5. **Unified ACP Execution (`agent/adapters/acp.py`):** Invokes `acpx --ttl 2 --format json --max-turns <N>` with explicit-`argv` `no-stdin` execution and zero `--mcp-config`. `--ttl 2` guarantees no immortal background queue daemons survive holding revoked tokens while preserving short warm-session reuse.
6. **Three-Mode Steer (`POST /v1/admin/agents/{id}/steer`):**
   - `follow_up` — Enqueues a normal non-interrupting `inbox` item.
   - `interrupt` — Sends `acpx cancel`, settles the active shift, and immediately dispatches a `priority = 0` shift.
   - `emergency_pause` — Engages `Operational Pause`, revokes `ShiftToken` in `0ms`, and kills the active sandbox.
7. **Drain, Push & Settle:** Drains the `acpx` queue, pushes valid employee desk updates to `/v1/git/repo.git`, parses the NDJSON transcript at the boundary into a structured **`ShiftReceipt`** (`agent/receipt.py`), settles `usage_records`, records `shifts` completion (`no_op`, `outcome_summary`), updates Context VM state, and revokes the `ShiftToken`.

---

## 3. Git-Native Memory & Three-Stage Dreaming (`agent/consolidation.py`)

- Employees maintain curated procedural memory in `/repo/agents/<id>/MEMORY.md` and detailed episodic logs in `/repo/agents/<id>/memory/`.
- Scheduled `memory.consolidation_due` shifts execute on the employee's own immutable `(adapter, provider)` strictly when new activity exists (`$0` skip when idle).
- **Guardrails:** `pre-receive` and consolidation gates enforce a `200 lines / 16 KiB` cap on `MEMORY.md`, run `foundation/scrubbing.py` (Redaction Gate), and divert any edit deleting `> 50%` of `MEMORY.md` into a `consolidation-review/<id>/<shift>` branch for review instead of pushing directly to `main`.

---

## Target Evolution (Proposed RFCs)

- `O(1)` Layer 1 action summaries, Append-Only Deferred Context, 4-Section Anchored Iterative Compression, and unified 2-phase monotonic `Deadline(work_s, finalize_s)`: **[RFC 02](../engineering/rfcs/02-composable-connectors-and-delivery-budget.md)**.
- Shift-Sticky Cache-Aware Model Routing (`dispatcher.py`, never mid-shift in `llm.py`): **[RFC 04](../engineering/rfcs/04-validation-governance-readiness-and-signals.md)**.
