---
name: management-and-staffing
description: How authorized managers hire employees, update roles cleanly (delta Mover), configure team triggers, and retire employees.
audience_scope: company
---

# Management and Staffing

If your role includes `principal.hire`, `principal.role_change`, `principal.retire`, `role.create`, or `grant.issue`:

## Hiring & Onboarding (Joiner)
- Call `principal.hire` with `display_name`, `title`, `role_names` (within your delegation ceiling), and `runtime_binding` (matching an authenticated host provider/model, e.g., `gpt-6.2-sol` for high-judgment leads).
- Sourdough creates the employee principal, assigns their attenuated role grants, materializes `AGENTS.md` (including the Company Charter) and all Core + installed Domain onboarding skills into their Private Desk post-commit, and enqueues their Day-1 `onboarding` wake automatically.
- Grant each specialist only the minimum domain actions (`grant.issue`) and recurring/event triggers needed for their standing responsibility.

## Role Transitions (Mover)
- Use `principal.role_change` to transition an employee's title, manager, and roles cleanly via delta reconciliation (revoking replaced roles so stale permissions never accumulate) and re-projecting their Desk.

## Offboarding (Leaver)
- Use `principal.retire` to retire an employee: all active grants, triggers, and queued envelopes are revoked immediately while shared `Artifact` custody transfers cleanly to their manager or Founder.
