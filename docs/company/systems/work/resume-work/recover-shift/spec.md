# Fence interrupted claims and redelivered wakes

Document Class: **Normative Change Specification** · Responsible Component: Scheduler

[Feature intent](../intent.md) · [Documentation Index](../../../../../README.md) · [Development Lifecycle](../../../../../engineering/lifecycle.md)

## Boundary and dependencies

Restarting a session on the same bound Agent preserves identity; replacing its runtime/model binding creates a different Agent and requires explicit handoff. A dependent trading duty consumes reconciled domain facts rather than transcript estimates. An unresolved external effect remains with its domain reconciler even when work is reassigned.

Claim a durable work/event ID using a lease and generation. Bind mutations to that generation. Process relaunch belongs to the supervisor; the scheduler scans on startup and decides what is due.

Input contracts: [Persist the founding charter](../../../organization/found-company/bootstrap/spec.md) · [Product-owned relaunch](../supervise/spec.md).

## Design decision and review

Keep a renewable monotonic claim generation (`fencing_token` in `inbox`, advanced via `principal.next_fencing_token`) inside Plane 1 (`Control Plane`) paired with the in-memory `ShiftTokenRegistry` instead of trusting a provider session ID after restart. A partial unique index on `inbox` enforces at most one active `'running'` shift per `agent_id` (protecting Single-Writer `/desk` integrity). Long waits transition a shift to a zero-compute durable `'waiting'` state releasing the execution slot without holding worker threads or sandbox compute.

**Concern for the responsible component:** Confirm every mutating Gateway call and domain commit verifies both active `ShiftToken` validity and current `(run_id, fencing_token)` under `inbox`, not only the settlement endpoint.

## Functional and quality requirements

- **FR.** On Control Plane startup recovery—after acquiring `WriterLease` (`flock`)—initialize an empty `ShiftTokenRegistry` (invalidating 100% of pre-crash shift tokens), execute `reclaim_expired_runs()` (incrementing `fencing_token` and requeuing expired `inbox` leases), invoke `SandboxRuntime.reconcile_instance(instance_id)` (cancelling orphaned remote executions and deleting leaked ephemeral sandboxes strictly within this instance's scope), and reconcile `in_flight` rows in `gateway_call` by original `(company_id, call_id)` before admitting new risk.
- **FR.** Release execution slots cleanly on durable waits (`state = 'waiting'`) and re-enqueue atomically when due `Timer` or matching `EventBus` events commit, enforcing anti-self-wake and `loop_depth < 6`.
- **NFR.** Only the current `fencing_token` can complete or mutate a work item. Sequence timestamps separately for process exit, restart and work resumption.

## Acceptance and independent evidence

**Oracle:** Correlate duplicate input delivery and both claimant generations with a count of durable work mutations and the unaffected next wake.

| Case | Setup, action and expected observation |
| --- | --- |
| Normal | Kill a claimant before model start with the supervisor already active. Without a test-harness restart, verify one recovered work ID and a distinct later work ID from a new condition. |
| Failure or contention | Redeliver the wake and a delayed completion from the old claimant. Neither can create a second mutation or cancel the new wake. |

For a next duty that needs the result of an outstanding effect, the due timer makes it eligible but does not satisfy its data dependency. Retain the due occurrence until the owning domain supplies its durable disposition and result revision; admit the dependent decision once, against that revision or later. Test both arrival orders and a redelivery. Other eligible work continues. Work handles opaque result references, not order or fill schemas.

When a company review turn ends without a committed decision, retain the same duty and Desk as incomplete. Its old turn can no longer mutate the review, and the scheduler runs independent due reviews within the original activation limits before reporting the interruption. A later bounded worker start can reclaim that incomplete review under a new generation. Do not retry it in the same worker, infer a decision or apply this path to an unsettled external effect. If the decision already committed, recognize that effect instead of reopening the duty.

## Operations and change review

Observe oldest due work and stale claims. Back off restarts on repeated failure while keeping unresolved work visible.

Attach observed results and unresolved cases to the tested revision. Apply the shared lifecycle for review, delivery, rollback and incident follow-up.
