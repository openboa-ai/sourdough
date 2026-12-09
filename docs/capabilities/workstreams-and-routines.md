# Workstreams & Routines

**Purpose:** Coordinate event-driven reactions and recurring operational schedules across all employees without polling loops, duplicate shift races, or lost events across restarts and pauses.

---

## Event Spine, Routing & Timers

```mermaid
flowchart LR
  SRC["Internal Mutations\nTimers · Webhooks · SSE Streams"] -->|"EventEnvelope + dedupe_key"| PORT5["Port 5: EventTransport\n(SqlEventTransport / NATS JetStream)"]
  PORT5 --> ROUTER["EventRouter\n(Wildcard Topic Matching + Rate Limits)"]
  ROUTER -->|"UNIQUE(agent_id, event_id)"| INBOX["Per-Agent Inbox\n(Scope-Partitioned Batching)"]
  INBOX -->|"Single Active Shift + fencing_token"| DISP["ShiftDispatcher\n(Plane 2 Sandbox Execution)"]
```

### 1. Port 5 `EventTransport` (`foundation/contracts/events.py`)
- Carries dot-delimited `EventEnvelope` topics supporting `*` (single segment) and `>` (multi-segment suffix) wildcards plus `dedupe_key` deduplication.
- Default backend: `SqlEventTransport` (owns three transport-private tables `event_stream`, `event_consumer_offsets`, `event_outbox` in `events.sqlite`).
- Optional production backend: `NatsJetStreamTransport` (`event_outbox` transactional relay with `Nats-Msg-Id`).
- Transport implementations NEVER hold RBAC logic, inbox batching, or shift execution; MQ acks are never held open across slow LLM shifts.

### 2. `TimerScheduler` (`company/scheduler/timers.py`)
- Evaluates `once` and `recurring` (`croniter` cron or interval) rows in the `timers` table.
- Pure time producer: emits `timer.due` events into `EventTransport` and NEVER mutates `inbox` directly.
- **Catch-Up Coalescing:** After downtime or an `Operational Pause`, overdue recurring timers emit at most one coalesced `timer.due` event instead of flooding employees with backlog storms.

### 3. `EventRouter` & Scope-Partitioned `Inbox` (`company/events/router.py`, `company/scheduler/inbox.py`)
- Matches incoming topics against active `event_subscriptions` rows (`agent_id`, `topic_pattern`, `filter_json`).
- Enforces per-source bounded ingestion rate limits and deduplicates per actor via `UNIQUE(agent_id, event_id)`.
- Co-batches queued sibling events sharing the same `session_scope` (e.g., `work-<id>`, `company`, `dreaming`) up to explicit `max_batch_size` and `max_shift_prompt_bytes` (`32 KiB`) bounds while enforcing **at most one active `Shift` per employee** (`WHERE state = 'running'`).

### 4. Built-In Standard Topics & Proactive Routines
- **Work lifecycle:** `work.created`, `work.triaged_in`, `work.assigned`, `work.ready_unassigned`, `work.status_updated`, `work.commented`, `work.input_requested`, `work.input_provided`, `work.review_requested`, `work.changes_requested`, `work.unblocked`, `work.completed`, `work.children_completed`, `work.cancelled`, `work.outcome_recorded`.
- **Connectors:** `connector.ready`, `connector.updated`, `connector.reconciled`, `connector.<name>.schema_drift`, `connector.<name>.outcome_unknown`, `connector.<name>.<event_type>`, `connector.<name>.financial.settled` (rewritten to `simulated_settlement` when `ledger_authority == 'simulated'` and `non_ledger_settlement` when `ledger_authority == 'none'`).
- **Governance, Finance, Alerts & Routines:** `timer.due`, `memory.consolidation_due`, `board.steer`, `board.escalation`, `company.health_alert` (including budget threshold alerts), `company.paused`, `company.resumed`, `company.published`, `company.charter_updated`, `agent.hired`, `agent.updated`, `agent.retired`, `agent.consolidation_flagged`, `agent.sync_conflict`, `policy.updated`, `ledger.posted`, `shift.started`, `shift.finished`.
- Every hired employee automatically receives standing `work-checkin` and `dreaming` recurring timers so the company runs continuously with zero human nudges.

## Behavioral & Recovery Guarantees

- **Idempotent Delivery:** Replaying an `EventEnvelope` with the same `dedupe_key` or `(agent_id, event_id)` is a no-op.
- **Crash Convergence (`start == recover`):** On Control Plane startup, `reclaim_expired_shifts()` increments `fencing_token`, marks orphaned `running` shifts failed, and re-queues retryable inbox items within bounded retry counts before moving exhausted items to dead-letter state (`HealthWatchdog` alerts Board; Board can retry or cancel via `:8080`).
