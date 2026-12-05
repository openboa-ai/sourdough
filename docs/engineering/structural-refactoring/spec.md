# Structural Refactoring Specification (Wave 1 & Wave 2)

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Core OS Design](../core-os-design.md) · [Code Standards](../code-standards.md) · [Shift Protocol](../shift-protocol.md)

---

## 1. Intent & Scope

This specification locks the architectural boundaries, invariants, failure semantics, and acceptance oracles for two vertical refactoring waves addressing high-severity runtime safety and contract-boundary defects:

- **Wave 1 (Safety Kernel — PR 1):**
  - `REQ-REF-01`: Live monotonic `fencing_token` enforcement across `ActionGateway`, `CompanyDispatcher`, `InboxCoordinator`, and `SqlSchedulerStore` (`finish_shift`, `settle_inbox_shift_fenced`), eliminating split-brain execution and stale shift overwrites.
  - `REQ-REF-02`: Lease reclamation with synchronous `ShiftToken` revocation, active shift interruption, bounded batch size (`LIMIT`), explicit lease finalize grace margin, and per-item `MAX_INBOX_ATTEMPTS` dead-lettering (eliminating collateral batch dead-lettering).
  - `REQ-REF-03`: Unified startup and crash recovery (`startup_reconcile` immediately reclaims all pre-crash `running` shifts regardless of future lease expiry), graceful shutdown interrupting live shifts and closing `EventTransport`.
  - `REQ-REF-04`: Fail-safe sandbox lifecycle (`AgentShiftRunner` `try...finally` release wrapping `_finalize()`, forced destroy on failed `drain_req` or Docker transport errors, honoring `prep_req.timeout_seconds` with `"prepare_failed"`).
  - `REQ-REF-05`: Race-free `DockerSandboxRuntime` warm-container tracking (`_in_use` serialization preventing `sweep_idle()` from destroying acquired containers, seeding `_idle_since` for preserved startup containers, and retaining failed removals in idle tracking).
- **Wave 2 (Trust & Boundary Contracts — PR 2, scoped in follow-up PR):**
  - `REQ-REF-06`: Single-source Pydantic v2 Core action models deriving `ActionDescriptor.input_schema` directly (eliminating hand-written schema drift and unsafe `bool()` coercions).
  - `REQ-REF-07`: Connector outbox transport-error normalization (`httpx.TimeoutException` / transport errors transitioning fail-closed to `outcome_unknown`), allowlist-based `McpConnectorAdapter.reconcile()`, strict `ConnectorCallPolicyConfig`, and atomic single-UoW `ConnectorService.patch_connector()`.
  - `REQ-REF-08`: Single authoritative Board identity predicate (`is_board_actor`), `:8080` actor validation, `patch_config` audit logging, fail-closed `admin_token` resolution, operator CLI Bearer authentication, OAuth callback state TTL/fail-closed posture, and `export.py` active-binding timestamp filtering.

---

## 2. Authoritative Boundaries & Contracts (Wave 1)

### 2.1 Single Lease & Fencing Owner (`REQ-REF-01`, `REQ-REF-02`)
- `InboxCoordinator` (`company/scheduler/inbox.py`) is the authoritative coordinator wired into `CompanyDispatcher` (`company/dispatcher.py`) and `ControlPlaneOrchestrator` (`company/loop.py`).
- **Action ingress gate:** When `ActionCallRequest.fencing_token` is supplied for an `agent:<id>` actor, `ActionGateway.call_action()` MUST verify `agent.fencing_token == request.fencing_token` before invoking the handler. Mismatch MUST fail closed with `ShiftFencedError` (`409`, `error.code == "shift_fenced"`) and record a `ShiftActionTrace(outcome="denied", error_code="shift_fenced")`.
- **Storage CAS settlement:**
  - `SchedulerStore.finish_shift(..., fencing_token: int | None = None) -> bool` MUST include `AND status = 'running' AND fencing_token = ?` when `fencing_token` is provided, returning `True` only when the row transitioned.
  - `SchedulerStore.settle_inbox_shift_fenced(update: InboxSettlementUpdate) -> int` MUST guard `AND fencing_token = ?` when `update.fencing_token` is provided and, when `update.final_state == "queued"` with `update.max_attempts`, transition each item individually (`attempt_count >= max_attempts` -> `dead_letter`; `attempt_count < max_attempts` -> `queued` with backoff).
  - If `CompanyDispatcher._settle_shift()` detects a fenced shift (`settled_ok == False`), it MUST NOT overwrite `shifts.status`, publish `shift.finished`, record context-VM outcome, or advance consolidation cursors.
- **Reclamation & Lease Margin:**
  - `CompanyDispatcher._claim_shift()` MUST grant `lease_duration_ns = (shift_timeout_seconds + LEASE_FINALIZE_GRACE_SECONDS) * 1e9` (`LEASE_FINALIZE_GRACE_SECONDS = 60`) so finalize/git push/drain steps do not race DB lease expiration.
  - `SchedulerStore.reclaim_expired_shifts(*, now_ns, reclaim_all_running=False, max_attempts=5, limit=64)` MUST bound reclamation to `limit`, reclaim orphaned `shifts.status = 'running'` rows alongside running inbox batches when `reclaim_all_running=True`, advance `agents.fencing_token`, and move items at `attempt_count >= max_attempts` directly to `dead_letter`.
  - Every reclaimed shift MUST trigger synchronous `ShiftTokenRegistry.revoke_shift(shift_id)` and best-effort `ShiftRunner.interrupt_shift(agent_id, shift_id)`.

### 2.2 Unified Startup/Recovery & Shutdown (`REQ-REF-03`)
- Because single-writer `WriterLease` guarantees zero live in-process shifts on Control Plane boot and `ShiftTokenRegistry` is process-local, `CompanyDispatcher.startup_reconcile()` MUST drain `reclaim_expired(reclaim_all_running=True)` in a bounded loop so all pre-crash running and orphaned shifts recover immediately without waiting for future lease timeouts.
- For agents whose crashed shifts were reclaimed at startup, `CompanyDispatcher.startup_reconcile()` MUST also destroy any stale warm sandboxes for those agents when the runtime is available and supports `destroy_agent_sandbox`.
- On shutdown, `ControlPlaneOrchestrator.run()` MUST interrupt all active shifts via `CompanyDispatcher.interrupt_active_shifts()` with a bounded grace wait before cancelling tasks, and `server.py` MUST close both sync and async `EventTransport` implementations cleanly alongside `runtime.state.close()`.

### 2.3 Fail-Safe Sandbox Execution & Docker Serialization (`REQ-REF-04`, `REQ-REF-05`)
- `ExecResult` adds `transport_error: bool = False` (default `False` for full compatibility). `DockerExecHandle` MUST synchronize result fields under a lock, set `transport_error=True` on Docker daemon/API failures (when not cancelled), and log kill errors instead of silently ignoring them.
- `AgentShiftRunner._run_shift_sync()` MUST wrap the entire post-`acquire()` lifecycle—including `_finalize()`, `_git_push()`, session recording, and `drain_req`—in `try...finally` invoking `sandbox.release(handle, destroy=should_destroy)` exactly once inside `finally:` so post-exec exceptions force destroy and a `release()` failure never double-releases or clobbers an already-succeeded shift.
- `AgentShiftRunner._run_prepare()` MUST pass `prep_req.timeout_seconds` (defaulting to `30.0` if non-positive) and classify prepare failure with `error_code="prepare_failed"` (`destroy_sandbox=True`).
- If `drain_req` raises, times out, or exits non-zero, or if `exec_res.transport_error` is `True` or `exec_res.exit_code < 0`, `AgentShiftRunner` MUST set `should_destroy=True` so tainted containers never return to warm reuse.
- `DockerSandboxRuntime` MUST track active checked-out (`_in_use`) and actively-sweeping (`_sweeping`) container IDs under `_idle_lock` so `sweep_idle()` and `acquire()` never race on the same container, MUST re-queue failed removals across `release(destroy=True)`, `sweep_idle()`, and `destroy_agent_sandbox()` in `_idle_since` with warning logs, and MUST seed `_idle_since` (and clean stray agent processes) for containers preserved during `reconcile_instance()`.

---

## 3. Prohibited Behavior

- MUST NOT silently overwrite a `timed_out` shift back to `succeeded` or `failed` during late settlement.
- MUST NOT dead-letter attempt-1 inbox items merely because a co-batched item reached `MAX_INBOX_ATTEMPTS`.
- MUST NOT leak acquired sandbox containers when `_git_push()`, `_sessions.append()`, or `drain_req` raises, nor double-release when `release()` fails.
- MUST NOT leave pre-crash `running` or orphaned shifts blocked until future lease expiration after Control Plane restart.

---

## 4. Verification & Acceptance Oracles (Wave 1)

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-REF-01` | Hypothesis stateful model (`InboxCoordinator` + `SqlStateStore`) plus live `CompanyDispatcher`, `ActionGateway`, and `:8000` `/v1/actions/call` tests prove stale `fencing_token` raises `ShiftFencedError` (`409` `shift_fenced`) and fails closed on settlement without overwriting `timed_out`, emitting `shift.finished`, or advancing consolidation cursors. | `tests/unit/test_events_and_scheduler.py`, `tests/flows/test_phase1a_shift_flow.py` |
| `REQ-REF-02` | `reclaim_expired_shifts()` revokes `ShiftToken`, interrupts runner, bounds reclaim by `limit`, and dead-letters only items with `attempt_count >= MAX_INBOX_ATTEMPTS` while requeuing healthy co-batched items. | `tests/unit/test_events_and_scheduler.py`, `tests/flows/test_phase1a_shift_flow.py` |
| `REQ-REF-03` | `startup_reconcile()` immediately reclaims both future-lease inbox shifts and orphaned `shifts.status = 'running'` rows (`reclaim_all_running=True`) and destroys dirty warm sandboxes; shutdown interrupts active shifts via `ControlPlaneOrchestrator.run()` and closes both sync and async `EventTransport` cleanly. | `tests/flows/test_phase1a_shift_flow.py` |
| `REQ-REF-04` | Exception inside `_git_push()`, `drain_req` failure/exception, `exit_code < 0`, or `ExecResult(transport_error=True)` guarantees single `sandbox.release(handle, destroy=True)`; `release()` error never clobbers succeeded shift; prepare honors `prep_req.timeout_seconds` (defaulting `<= 0` to `30.0`) and emits `"prepare_failed"`. | `tests/unit/test_agent_runner.py` |
| `REQ-REF-05` | `DockerSandboxRuntime.reconcile_instance()` seeds `_idle_since` so un-reacquired preserved containers are immediately sweepable; `sweep_idle()` skips `_in_use`, excludes `_sweeping` from `acquire()`, and retains failed removals for retry. | `tests/contracts/test_sandbox_runtime_contract.py` |
