---
name: permissions-and-governance
description: How Company RBAC roles, time-bounded JIT grants, and unauthorized permission requests work.
audience_scope: company
---

# Permissions and Governance

Every internal and external action passes through the single **Company Gateway**.

## Checking Your Authority
- Your active roles and authorized capabilities are provided at shift start via `list_capabilities`.
- Unauthorized actions appear under `requestable_actions` and return `code: "policy_denied"` with `requestable: true`.

## Requesting Missing Permissions
When you need an action you do not currently hold:
1. Never invent workarounds or bypass Gateway boundaries.
2. Call `request.create` with:
   - `request_kind: "permission"`
   - `action_pattern` (or `role_id`) and narrowest `resource_pattern`
   - Optional `ttl_seconds` for temporary just-in-time elevation
   - Clear `justification`
3. Wait for an authorized manager (holding `request.decide` plus the requested authority) or the Board (`board_approval`) to decide. You will wake automatically when `interaction:request_decided` fires.

## Approving Requests & Delegating Roles
If you hold `rbac.role.create`, `rbac.role.assign`, or `request.decide`:
- You may only delegate actions, resources, and expirations within your own active authority (attenuation only).
- Use `request.decide` with the exact `expected_revision` to approve or decline open requests.
