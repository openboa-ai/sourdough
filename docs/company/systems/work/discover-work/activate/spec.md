# Activate an Agent for a company responsibility

Document Class: **Normative Change Specification** · Responsible Component: Work service

[Intent](../intent.md) · [Decision and next condition](../decide/spec.md) · [Conversation delivery](../../conversations/notify/spec.md) · [Handoff](../../collaborate/handoff/spec.md) · [Claim and wake](../../resume-work/recover-shift/spec.md)

## Outcome

An Agent can discover and take useful work that nobody assigned. With the Client closed, a company-approved standing responsibility makes a bounded review of permitted observations eligible. The Agent decides whether to take work within its delegation, ask a colleague, schedule a return or do nothing. The company can explain each resulting turn without reconstructing a conversation or provider transcript.

Scheduled continuation and discovery use the same Work scheduler but different inputs. A continuation carries an existing duty and its unmet condition. A discovery review carries a standing responsibility and a scoped set of observations, not a preassigned action. A changed observation can prompt a review but does not determine what work is done.

## Ownership and path

| Component | Owns | Does not own |
| --- | --- | --- |
| Conversation | Thread history, audience and recipient delivery | Work ownership or permission to run |
| Work | Responsibilities, scoped requests, next conditions, causal receipts and claims | Interpretation of business facts or authority to produce external effects |
| Harness | Running the claimed duty on the bound runtime, in the Agent's own Desk, with scoped tools | A parallel scheduler, standing grants or Work custody |
| Company authority and finance | Current permission and available operating limits | The Agent's business judgment |

    scoped condition → queued `inbox` event → current claim → Agent turn
                           ↑                                      |
                           └──── decision, work or next check ────┘

Use Plane 1's pure Event-first scheduling primitives in the 16 `STRICT` Core tables (`core.sql`):
- `timer` produces `timer:due` events (`follow_up` one-shot or recurring `schedule` with automatic `Pause` catch-up coalescing) without mutating `inbox` directly.
- `event` and `subscription` route due events via `EventBus.route()`, advancing `principal.last_event_seq`, enforcing **anti-self-wake** and `loop_depth < 6`, prohibiting bare `*` subscriptions, and enqueuing authorized matches into each employee's single Actor `inbox`.
- `inbox` enforces `UNIQUE(company_id, agent_id, event_id)`, a partial unique index permitting at most one active `'running'` shift per `agent_id`, atomic sibling event batching up to `max_batch_size`, monotonic `fencing_token`, and zero-compute `'waiting'` yields releasing the active execution slot until a matching event or timer fires.

Start with one-shot time conditions and typed internal domain events (such as a committed shared `Artifact` or `workspace:published`). MUST NOT introduce parallel scenario worker loops, secondary work queues, provider-native schedulers, or external brokers; all external connectors and recurring schedules enter exclusively through `TimerScheduler` -> `EventBus` -> `inbox`.

## Requirements

| ID | Contract | Independent evidence |
| --- | --- | --- |
| FR-1 · Discovery | A standing review names its owner, remit and readable scope. An eligible review opens without a specific task, action or expected answer. The Agent may leave no new work or create work only within current delegation. | With the Client absent, inspect the seeded responsibility, scoped context and real Agent tool receipts. Supply observations but do not submit a duty, choose its outcome or wake either Agent in the acceptance test harness. |
| FR-2 · Own schedule | An Agent with authority for its responsibility can list, set, replace or cancel its own next condition. A condition links work or a standing review, its owner, time or typed source, expiry and policy. Completing a duty with a next condition persists both together. | Compare the condition revision and work decision in the store. Replace a pending time with a designated asset revision; deliver both and show only the current condition can become eligible. Cancel another pending condition and show no turn. |
| FR-3 · Peer request | An explicit Work request records sender, recipient, expected response, due condition and permitted references. When the company permits that request route, one bounded recipient turn may respond, defer or decline. This is a response duty, not acceptance of the underlying work. A handoff offer alone remains discoverable without creating a recipient duty. | Send a context post, direct message and mention: zero dedicated turns. Submit an authorized request and observe one separately identified response duty, with no change in the original owner or grants. Deny an unauthorized peer route without starting the recipient. |
| NFR-1 · Bound and explain | Deduplicate by source identity and condition revision before creating eligible work; claim each logical occurrence through the existing scheduler. Recheck Agent status, scope and budget before admission and respect the existing effect gate. Serialize turns for the same Agent initially and retain independent obligations. | Replay a typed event; deliver one after access revocation or retirement. Compare stable work/claim IDs and recorded cause or denial. A retired identity has no next turn. Cancellation does not delete audit or undo an admitted action. |

Record the triggering actor or service, source fact or due slot, matching condition and Work ID, decision time, run disposition, and next condition. Record why a relevant trigger was held or denied. No audit of every irrelevant message or private reasoning is needed. Preserve the rules for an existing duty whose deadline arrives without any change in the source.

The first [request and response work unit](../../collaborate/respond/spec.md) applies the peer-request contract when the requester cannot finish before a colleague answers. The response does not wait for the requester's publication or transfer ownership.

## First verification and delivery

1. Exercise the Work entry point for time, typed event, peer request, no-wake communication, replacement, replay and revocation. Assert durable state separately from the returned receipt. Neither a fixture nor a local spec check proves a real Agent turn.
2. With the Client closed, observe A in a standing review identify a plausible discrepancy in an authorized shared asset without an investigation ticket. A may ask B for a check and arm its own return. Observe B's independently scoped response and A's later disposition using that result. Compare with a quiet observation; report unnecessary launches, missed or late responsibilities and spent resources separately from useful decisions. Do not force a model answer or turn this evaluation into a prerequisite for an independent platform change.

Reuse existing identities, grants, run budgets and paper boundaries. This design does not grant deployment authority, external writes or new provider spend. It does not replace the separate company-only, fund or handoff acceptance cases. Admission of a concrete implementation remains subject to review of this contract and the existing flow gates.
