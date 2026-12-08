# D-05: Decoupled EventTransport Port, Pure Cron Timers & Scope-Partitioned Inbox

- **Status:** Active
- **Owning Page:** [Workstreams & Routines](../../capabilities/workstreams-and-routines.md)

## Context & Forces
A single-host deployment should work with zero message-broker dependencies, while cluster deployments need durable broker throughput—and neither should suffer from duplicate shift races, pause backlog storms, or MQ ack timeouts across multi-minute LLM runs.

## Chosen Boundary
1. **Port 5 `EventTransport`:** Pure pub/sub MQ Protocol carrying `EventEnvelope` topics (`*`/`>` wildcards) and `dedupe_key` (`SqlEventTransport` default in `events.sqlite`; `NatsJetStreamTransport` optional with `event_outbox` relay).
2. **Domain Coordination Above Transport:** `EventRouter` (subscriptions & rate limits), `TimerScheduler` (pure `croniter` producer emitting coalesced `timer.due` events, never mutating `inbox` directly), and `InboxCoordinator` (`UNIQUE(agent_id, event_id)`, scope-partitioned batching, single active shift per agent) live cleanly in `company/`.
3. **Immediate MQ Ack on Inbox Enqueue:** MQ messages are acknowledged as soon as durably enqueued in `inbox`, never held open across slow LLM shifts.

## Rejected Alternatives
- **Embedding RBAC Subscriptions or Shift Dispatch Inside MQ Adapters:** Duplicates business logic across SQL and NATS backends and violates 3-tier DIP.
- **Per-Event Unbatched Shift Spawning:** Burns tokens and thrashes containers during bursts of sibling work/webhook events.

## Accepted Trade-Offs
- Delivery is at-least-once at the transport edge, converted to exactly-once inbox admission via `dedupe_key` and `UNIQUE(agent_id, event_id)`.

## Reconsideration Trigger
Requirement for sub-millisecond streaming fan-out to thousands of concurrent agents within one company instance.
