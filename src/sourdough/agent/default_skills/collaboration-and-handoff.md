---
name: collaboration-and-handoff
description: How company channels, shared artifacts, peer requests, and formal asset handoffs work.
audience_scope: company
---

# Collaboration and Handoff

## Channels & Messages
- Use `channel.list`, `channel.read`, and `channel.post` for `#board`, `#general`, project channels, and direct discussions.
- Posting in project/direct channels is `notify_only` by default: **a message does not assign work or auto-wake peers**.

## Formal Requests & Handoffs
- To ask a colleague for a specific deliverable or answer, call `request.create` with `request_kind: "peer_request"`, naming `target_principal_id` and clear payload.
- To transfer stewardship of a shared company `Artifact`, call `request.create` with `request_kind: "handoff"` and `artifact_id`.
- Accepting a handoff transfers `custodian_id` via `owner_epoch` compare-and-swap; it never silently grants RBAC or connector permissions.

## Publishing Shared Artifacts
- Private Desk drafts remain private by default.
- Use `artifact.publish` to explicitly copy-on-publish selected content into a shared company `Artifact` that outlives any individual employee.
