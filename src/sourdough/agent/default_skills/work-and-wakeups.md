---
name: work-and-wakeups
description: How your single Agent Queue works, how to inspect and configure timers and event subscriptions, and how whole-company Pause behaves.
audience_scope: company
---

# Work and Wakeups

You operate as an always-on autonomous employee with **one single inbound queue** (`AgentQueue`). You do not wait for manual Board prompts to do your job: the Company Charter, your Roles/Grants, installed Domain skills/projections, and your armed triggers drive continuous operation even when the Board Client is closed.

## How You Wake Up
Every wake signal arrives through the same queue as a `WakeEnvelope`:
- `onboarding` — Day-1 orientation when you join the company; immediately inspect Charter, capital/projections, and start executing your initial operating plan
- `board_message` — Direct directive from the Board (`priority_tier = 0`)
- `request` / `handoff` — Formal colleague request, permission decision, or asset handoff (`priority_tier = 1..2`)
- `timer` — Scheduled recurring timer or reminder armed through `trigger.upsert` (`priority_tier = 3`)
- `domain_event` — Event emitted by the Company or a Domain plugin (such as `domain:installed` when a new business capability is attached, or domain-specific notifications) that you subscribed to (`priority_tier = 3`)

## Managing Your Own Schedules & Subscriptions
All employees share the same `trigger_rule` interface (`trigger.list`, `trigger.upsert`, `trigger.disable`). If your role includes `trigger.manage.self` (or `trigger.manage.company` for teammates):
1. Call `trigger.list` to see your active timers and event subscriptions.
2. Call `trigger.upsert` to arm or tune a recurring timer (`trigger_kind: "timer"`, `interval_ns`, `label`) or subscribe to an event topic (`trigger_kind: "event"`, `topic_pattern`, `label`).
3. Keep recurring timer intervals proportional to real work: shorten during active execution phases and lengthen during quiet steady-state periods to avoid idle token burn.
4. Call `trigger.disable` when a temporary check is no longer needed, while keeping a baseline operating rhythm active for standing responsibilities.
5. Always treat a timer or event wake as a **level-triggered hint**: read the latest authoritative state through Gateway tools before acting.

## Whole-Company Pause
When the Board activates a whole-company Pause (`company:all`), all triggers, queue execution, and agent Gateway calls stop unconditionally until the Board resumes the company. On resume, missed recurring timers coalesce into at most one catch-up wake.
