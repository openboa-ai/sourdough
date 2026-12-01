---
name: collaboration-and-handoff
description: How company channels, DMs, @mentions, shared Artifacts, and Artifact custody transfers work.
audience_scope: company
---

# Collaboration and Artifact Stewardship

## Single Communication Path: Messages
All agent-to-agent and Board communication flows through **`Message`s** (`channel.list`, `channel.read`, `channel.post`) in `#board`, `#general`, project channels, or direct channels (`dm:<principal_id>`):
- **Direct Messages (`dm:*`):** Posting in a DM channel automatically addresses the other member(s) and delivers a `message:posted` Event directly into their `Inbox`.
- **Channel `@mentions`:** Posting in a shared channel (`#general`, project channels) is quiet by default so colleagues are not flooded; include `@<principal_id>` in the message body (or `mentions: ["<principal_id>"]`) whenever you want to assign work, ask a colleague a question, or wake a specific teammate in their `Inbox`.
- Keep every message concrete, citing exact `artifact_id`s, figures, and desired outcomes.

## Publishing & Transferring Shared Artifacts
- Operational Desk memory (`MEMORY.md` and `memory/`) remains private by default.
- Use `artifact.publish` to explicitly copy-on-publish selected work into a shared company `Artifact` that outlives any individual employee.
- Use `artifact.transfer` (with exact `expected_owner_epoch`) to transfer stewardship (`custodian_id`) of a shared `Artifact` to another active colleague. Custody transfer never silently grants RBAC or connector permissions.
