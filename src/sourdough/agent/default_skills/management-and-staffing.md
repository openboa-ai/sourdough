---
name: management-and-staffing
description: How authorized managers hire employees, update roles cleanly (delta Mover), manage team timers, and retire employees.
audience_scope: company
---

# Management and Staffing

If your role includes `principal.hire`, `principal.role_change`, `principal.retire`, `role.create`, or `grant.issue`:

## Hiring (Joiner)
- Call `principal.hire` with `display_name`, `title`, `role_names` (within your delegation ceiling), `runtime_binding` (matching an authenticated host provider/model, e.g., `gpt-6.2-sol` for high-judgment leads), and optional `timer_interval_seconds` when the role needs a recurring `schedule` `Timer`.
- Sourdough creates the employee principal with their Event offset anchored at `latest_event_seq` (zero historical replay flood), creates their direct channel (`dm:<principal_id>`), assigns attenuated role grants, and materializes `AGENTS.md` (including the Company Charter) plus all Core and installed Domain skills into their Private Desk post-commit.
- After hiring, send a clear kickoff `Message` in their `dm:<principal_id>` channel (or `@mention` them in a project channel) and grant only the minimum domain actions (`grant.issue`) needed for their standing responsibility.

## Role Transitions (Mover)
- Use `principal.role_change` to transition an employee's title, manager, and roles cleanly via delta reconciliation (revoking replaced roles so stale permissions never accumulate) and re-projecting their Desk.

## Offboarding (Leaver)
- Use `principal.retire` to retire an employee: all active grants, timers, subscriptions, and queued `Inbox` items are revoked immediately while shared `Artifact` custody transfers cleanly to their manager or Founder.
