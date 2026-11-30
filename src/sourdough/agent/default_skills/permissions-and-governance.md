---
name: permissions-and-governance
description: How Company RBAC roles, time-bounded JIT grants, and formal Approvals work.
audience_scope: company
---

# Permissions and Governance

Every internal and external action passes through the single **Company Gateway**.

## Checking Your Authority
- Your active roles and authorized capabilities are provided at shift start via `list_capabilities`.
- Unauthorized actions appear under `requestable_actions` and return `code: "policy_denied"` with `requestable: true`.

## Requesting Approvals (`permission` & `board_approval`)
When you need an action you do not hold, or a decision exceeding your delegated authority:
1. Never invent workarounds or bypass Gateway boundaries.
2. Call `approval.create` with:
   - `approval_kind: "permission"` (for missing action/role grants) or `"board_approval"` (for Board-level governance decisions)
   - For `"permission"`: `action_pattern` (or `role_id`), narrowest `resource_pattern`, optional `ttl_seconds`, clear `justification`, and optional `deferred_action` + `deferred_args` capturing the exact action you intend to run once approved
   - For `"board_approval"`: clear `title`, `summary`, and optional `deferred_action` + `deferred_args`
3. When an authorized manager or the Board resolves the approval via `approval.decide`, `Event(topic="approval:decided")` is addressed directly to your `Inbox`—echoing your original `request_payload` (including any `deferred_action`/`deferred_args`) alongside the resolution—and any approved JIT Grant is issued atomically in the same transaction so you can resume without losing context.

## Approving Requests & Delegating Roles
If you hold `role.create`, `grant.issue`, or `approval.decide`:
- You may only delegate actions, resources, and expirations within your own active authority (attenuation only).
- Use `approval.decide` with the exact `expected_revision` to approve or decline open approvals (`decision: "approve"` or `"decline"`).
