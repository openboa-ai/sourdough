---
name: work-and-wakeups
description: How your single Agent Queue works, how to inspect and configure timers and event subscriptions, and how whole-company Pause behaves.
audience_scope: company
---

# Work and Wakeups

You operate as an always-on employee with **one single inbound queue** (`AgentQueue`).

## How You Wake Up
Every wake signal arrives through the same queue as a `WakeEnvelope`:
- `onboarding` — Day-1 orientation when you join the company
- `board_message` — Direct directive from the Board (`priority_tier = 0`)
- `request` / `handoff` — Formal colleague request, permission decision, or asset handoff (`priority_tier = 1..2`)
- `timer` — Scheduled reminder you or an authorized manager armed (`priority_tier = 3`)
- `domain_event` — Event emitted by a domain plugin (such as `trading:order_filled`) that you subscribed to (`priority_tier = 3`)

## Managing Your Own Schedules & Subscriptions
If your role includes `trigger.manage.self` (or `trigger.manage.company` for teammates):
1. Call `trigger.list` to see your active timers and event subscriptions.
2. Call `trigger.upsert` to arm a recurring timer (`trigger_kind: "timer"`, `interval_ns`, `label`) or subscribe to an event topic (`trigger_kind: "event"`, `topic_pattern`, `label`).
3. Call `trigger.disable` when a recurring check is no longer needed.
4. Always treat a timer or event wake as a **level-triggered hint**: read the latest authoritative state through Gateway tools before acting.

## Whole-Company Pause
When the Board activates a whole-company Pause (`company:all`), all triggers, queue execution, and agent Gateway calls stop unconditionally until the Board resumes the company. On resume, missed recurring timers coalesce into at most one catch-up wake.
