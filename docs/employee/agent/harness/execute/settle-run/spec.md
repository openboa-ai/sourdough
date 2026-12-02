# Settle Shift Outputs, `/desk` Sync & Corporate Ledger

Document Class: **Normative Change Specification** · Conventions: RFC 2119 · Responsible Component: `Shift Orchestrator & Settlement` (`src/sourdough/agent/runner.py`, `src/sourdough/company/dispatcher.py`, `src/sourdough/company/ledger.py`, `src/sourdough/company/memory_index.py`)

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §8, §9`)](../../../../../SPEC.md#9-deterministic-shift-execution-lifecycle--recovery-semantics) · [Development Lifecycle](../../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Guarantee that every shift terminates cleanly across normal exit, timeout, `Pause`, cancellation, and Control Plane crash—preserving `/desk` durability, revoking credentials unconditionally, updating derived search indices, and posting exact double-entry corporate costs without losing unresolved external obligations.
- **Forces & Rejected Alternatives:** Treating container exit code `0` as domain completion or tying `ShiftToken` revocation to happy-path teardown leaves dangling tokens, unindexed `/desk` changes, double-billed retries, or dropped external outbox records whenever a turn is interrupted.
- **Decision:** Execute Steps 8–10 of the Shift state machine ([Harness Protocol §2](../../protocol.md#2-ten-step-deterministic-shift-protocol)) with strict `finally` cleanup semantics: (8) `sync_back()` `/desk` commit & push (or `conflict/{agent_id}/{run_id}` branch), (9) unconditional `ShiftToken` revocation and `/tmp/shift_prompt.md` removal inside `finally`, and (10) atomic Plane 1 settlement persisting canonical JSONL session history to `AgentStateDir`, advancing derived FTS5 `MemoryIndex` to the committed `commit_sha`, posting double-entry `journal` costs, and completing/yielding/requeuing the `Inbox` lease.
- **Consequences & Trade-Offs:** Zero leaked credentials after shift termination; clean separation between transport exit, `/desk` sync status, pending external outbox items, and ledger billing.

---

## 2. Input Contracts
- [execute/tool-turn](../tool-turn/spec.md) · [resume-work/recover-shift](../../../../../company/systems/work/resume-work/recover-shift/spec.md) · [capital-budget/reserve-spend](../../../../../company/systems/finance/capital-budget/reserve-spend/spec.md).

---

## 3. Normative Requirements
- `REQ-SETTLE-01` (**Normalized Terminal Dispositions**): Settlement MUST distinguish `COMPLETED`, `WAITING` (yielded on pending `approval:decided`, releasing the agent's `'running'` slot), `INTERRUPTED` (`Pause`, retirement, timeout), `FAILED` (unrecoverable runtime/repo error), and transient `QUEUED` retry with bounded backoff (`SPEC.md §9.1`).
- `REQ-SETTLE-02` (**Unconditional `finally` Revocation & Cleanup**): `ShiftTokenRegistry.revoke(run_id)` and scratch prompt cleanup MUST execute in a `finally` block regardless of whether execution exited normally, timed out, raised an exception, or failed `sync_back()`.
- `REQ-SETTLE-03` (**Delayed Usage & Cost Integrity**): Usage telemetry arriving asynchronously MUST attach to the original `(run_id, fencing_token)` without duplicate billing; unavailable usage MUST be recorded as `unknown`, NEVER coerced to `0`. Every settled cost MUST post balanced double-entry rows (`SUM(amount_minor) = 0` per `tx_id`) to `journal`.
- `REQ-SETTLE-04` (**Outbox Preservation**): Exiting or cancelling a shift MUST NEVER cancel or mark resolved an already-admitted `in_flight` `gateway_call` external outbox record; domain reconciliation retains independent ownership.
- `REQ-SETTLE-05` (**Post-`sync_back` Derived Indexing**): `MemoryIndex` (FTS5) MUST update strictly after `sync_back()` yields a committed `commit_sha` (`REQ-DESK-03`).

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Normal Settlement & Delayed Usage** | Complete a shift with one Gateway effect, `/desk` write, and delayed inference usage telemetry. Verify committed `/desk` SHA, updated FTS5 `MemoryIndex`, canonical JSONL appended in `AgentStateDir`, revoked `ShiftToken`, single balanced `journal` posting, and completed `inbox` lease. |
| **Interrupted Shift & Stale Completion** | Trigger `Pause` mid-shift, then deliver a late completion payload after lease expiry and `fencing_token++`. Verify immediate `ShiftToken` revocation, `ExecHandle.kill()`, rejection of obsolete settlement writes, retention of any `in_flight` `gateway_call` outbox record, and zero duplicate ledger charges. |

**Independent Oracle:** Reconcile `StateStore` (`inbox`, `gateway_call`, `journal`), `MemoryIndex`, Plane 1 `AgentStateDir` JSONL records, and `RepoStore` commits by `(agent_id, run_id, fencing_token)`.
