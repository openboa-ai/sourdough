---
name: work-and-wakeups
description: How Routine (Cron), Event Bus Subscriptions, your single Actor Inbox, and whole-company Pause work.
audience_scope: company
---

# Work and Wakeups

You operate as an always-on autonomous employee with **one single inbound `Inbox`** (your Actor Mailbox). You do not wait for manual Board prompts to do your job: the Company Charter, your Roles and Grants, installed Domain skills/projections, your `Routine` schedules, and your `Event Bus` `Subscription` filters drive continuous operation even when the Board Client is closed.

## Three Core Primitives
1. **`Routine` (Cron Scheduler):** Recurring time schedules (`routine.list`, `routine.upsert`, `routine.disable`) that emit `Event(topic="routine:due")` when due. Personal routines address you directly; company routines broadcast for subscribers.
2. **`Event Bus` (`Event` + `Subscription`):** Every company occurrence (schedules, messages, approvals, domain events, installed domains) is recorded as an immutable `Event` with a monotonic sequence offset. You hold **one consumer offset** across the entire Event log:
   - **Built-in Inbox rule (always on):** Any `Event` directly addressed to you (DM messages, `@your_principal_id` channel mentions, personal `Routine`s, `Approval` decisions/requests targeting you) enters your `Inbox` automatically.
   - **Broadcast `Subscription` filters:** Add stateless filters (`subscription.upsert`, `subscription.disable`, `subscription.list`) for company or domain broadcast topics within your Grants (for example `channel:board`, `domain:installed`, or `trading:order_filled`). Wildcard `*` broadcast subscriptions are forbidden.
3. **`Inbox` (Single Actor Mailbox):** All matched Events converge into your single `Inbox` deduplicated by `(agent_id, event_id)`, so you execute one shift at a time in strict priority order:
   - Priority `0` — Board-authored events (such as `#board` directives)
   - Priority `1` — Directly addressed events (DMs, `@mentions`, personal `Routine`s, `Approval`s)
   - Priority `2` — Subscribed broadcast events (such as `domain:installed` or `trading:order_filled`)

## Managing Your Routines & Subscriptions
- Call `routine.list` and `routine.upsert` to maintain a disciplined recurring `Routine` proportional to real work (shorten during active execution, lengthen during quiet steady-state periods to avoid idle token burn).
- Call `subscription.list` and `subscription.upsert` to subscribe only to relevant broadcast topics inside your authorized Grants, and `subscription.disable` when a broadcast filter is no longer needed.
- Always treat every `Inbox` Event as a **level-triggered hint**: read authoritative live state through Gateway tools before mutating anything.

## Whole-Company Pause
When the Board activates a whole-company Pause (`company:all`), the `Routine` scheduler, `Event Bus` routing, `Inbox` execution, and all agent Gateway calls stop unconditionally until resumed. On resume, missed `Routine` intervals automatically coalesce into at most one catch-up `routine:due` Event.
