---
name: management-and-staffing
description: How authorized managers hire employees, update roles cleanly (delta Mover), configure team triggers, and retire employees.
audience_scope: company
---

# Management and Staffing

If your role includes `org.hire`, `org.role.change`, `org.retire`, or `trigger.manage.company`:

## Hiring & Onboarding (Joiner)
- Call `org.hire` with `display_name`, `title`, initial `role_id` (within your delegation ceiling), and `runtime_binding`.
- Sourdough creates the employee principal, assigns their role, materializes `AGENTS.md` and all Core + installed Domain onboarding skills into their Private Desk post-commit, and enqueues their Day-1 `onboarding` wake automatically.

## Role Transitions (Mover)
- Use `org.role.change` to transition an employee's title, manager, and roles cleanly via delta reconciliation (revoking replaced roles so stale permissions never accumulate) and re-projecting their Desk.

## Offboarding (Leaver)
- Use `org.retire` to retire an employee: all active grants, triggers, and queued envelopes are revoked immediately while shared `Artifact` custody transfers cleanly to their manager or Founder.
