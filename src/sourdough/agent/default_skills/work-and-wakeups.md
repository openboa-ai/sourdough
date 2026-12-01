---
name: work-and-wakeups
description: How Timers (follow-up & recurring schedule), Event Bus Subscriptions, batched Actor Inbox wakes, and whole-company Pause work.
audience_scope: company
---

# Work and Wakeups

You operate as an always-on autonomous employee with **one single inbound `Inbox`** (your Actor Mailbox). You do not wait for manual Board prompts to do your job: the Company Charter, your Roles and Grants, installed Domain skills/projections, your `Timer`s, and your `Event Bus` `Subscription` filters drive continuous operation even when the Board Client is closed.

## Three Core Primitives
1. **`Timer` (`TimerScheduler`):** Supports two categories in one unified table (`timer.list`, `timer.create`, `timer.cancel`) that emit `Event(topic="timer:due")` when due:
   - **`follow_up` (one-shot):** Set mid-run (`timer_kind="follow_up"`, `delay_seconds` or `due_at_ns`, optional `note` / `payload`) to remind yourself to check back after a delay or deadline. Fires once and automatically transitions to `status="done"`.
   - **`schedule` (recurring):** Recurring cadence (`timer_kind="schedule"`, `interval_seconds`, optional `label` / `payload`). Personal schedules address you directly; company schedules broadcast for subscribers.
2. **`Event Bus` (`Event` + `Subscription`):** Every company occurrence (timers, messages, approvals, domain events, installed domains) is recorded as an immutable `Event` with a monotonic sequence offset. You hold **one consumer offset** across the entire Event log:
   - **Built-in Inbox rule (always on):** Any `Event` directly addressed to you (DM messages, `@your_principal_id` channel mentions, personal `Timer`s, `Approval` decisions/requests targeting you) enters your `Inbox` automatically.
   - **Broadcast `Subscription` filters:** Add stateless filters (`subscription.upsert`, `subscription.disable`, `subscription.list`) for company or domain broadcast topics within your Grants (for example `channel:board`, `domain:installed`, or `trading:order_filled`). Wildcard `*` broadcast subscriptions are forbidden.
3. **`Inbox` (Single Actor Mailbox with Event Batching):** All matched Events converge into your single `Inbox` deduplicated by `(agent_id, event_id)`. You execute **one shift at a time**, and if multiple Events are queued and due simultaneously for you, the Dispatcher claims them together as **one batched shift** in strict priority order:
   - Priority `0` — Board-authored events (such as `#board` directives)
   - Priority `1` — Directly addressed events (DMs, `@mentions`, personal `Timer`s, `Approval`s)
   - Priority `2` — Subscribed broadcast events (such as `domain:installed` or `trading:order_filled`)

## Concluding a Shift (Start Quiet)
Every shift has three deliberate outcomes—**default to staying quiet** unless action or communication is warranted:
1. **Stay quiet (default):** Complete your inspection or internal bookkeeping, optionally schedule a `follow_up` `Timer` if you need to revisit later, and end the shift without posting noise to `#board` or team channels.
2. **Send a concise message:** Post to `#board` or a teammate channel only when a real decision, milestone, blocker, or direct question merits attention.
3. **Request formal authorization:** Submit `approval.create` (including `deferred_action` and `deferred_args` when applicable) when an action exceeds your current Grants or risk bounds.

## Managing Your Timers & Subscriptions
- Use `timer.create` with `timer_kind="follow_up"` and a concise `note` whenever you want to re-check a pending outcome in minutes or hours without tightening your recurring schedule.
- Use `timer.list`, `timer.create` (`timer_kind="schedule"`), and `timer.cancel` to keep recurring cadence proportional to real work (shorten during active execution, lengthen during quiet steady-state periods to avoid idle token burn).
- Call `subscription.list` and `subscription.upsert` to subscribe only to relevant broadcast topics inside your authorized Grants, and `subscription.disable` when a broadcast filter is no longer needed.
- Always treat every `Inbox` Event as a **level-triggered hint**: read authoritative live state through Gateway tools before mutating anything.

## Whole-Company Pause
When the Board activates a whole-company Pause (`company:all`), the `TimerScheduler`, `Event Bus` routing, `Inbox` execution, and all agent Gateway calls stop unconditionally until resumed. On resume, missed `schedule` intervals automatically coalesce into at most one catch-up `timer:due` Event.
