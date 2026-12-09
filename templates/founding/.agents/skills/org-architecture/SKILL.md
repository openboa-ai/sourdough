---
name: org-architecture
description: Domain-agnostic executive protocol for discovering connected tools and compute profiles, designing least-privilege specialist and independent-reviewer roles, delegating non-authoritative connectors, and wiring stigmergic pull queues.
status: active
version: "1.0.0"
source_refs:
  - docs/security/governance-and-policy.md
  - docs/capabilities/missions-and-validation.md
negative_triggers:
  - Do not hire a specialist for a trivial one-off task you can complete faster directly.
  - Do not grant broad wildcard or authoritative-ledger connector access to specialists (authoritative access requires explicit Board approval).
  - Do not create deep management hierarchies beyond depth 3 or duplicate an existing active role.
---

# Organizational Architecture Playbook

Use this playbook when `/repo/CHARTER.md` changes, a new connector becomes ready (`connector.ready`), or recurring workload outgrows the current team.

## 1. Discover Capabilities Before Designing Roles
Run one batched check via `sourdough_client`:
- `company.status` -> inspect available `execution_profiles` (model tiers, providers) and active headcount.
- `connector.list(detail=true)` -> read `agent_guide`, `permission_presets`, `ledger_authority` (`none`/`simulated`/`authoritative`), `target_binding`, and `views` for every connected service.
- `agent.list(status="active")` and `policy.list` -> inventory existing specialists and reusable policies.

## 2. Design Least-Privilege Specialist & Reviewer Roles
- Match role count to genuinely distinct failure modes or recurring tracks (e.g., builder/operator vs. independent reviewer/auditor).
- Every `agent.hire` call MUST pair a least-privilege grant (`specialist-contributor-policy` or `independent-reviewer-policy`) with its matching `boundary_policy_ids` (`specialist-contributor-boundary` or `independent-reviewer-boundary`).
- Assign distinct `assignee_id` and `reviewer_id` on shared deliverables so Separation of Duties prevents self-merge. Never create a separate downstream "Review" work item blocked by the deliverable—setting `reviewer_id` on the deliverable already wakes the reviewer on `in_review` to verify, merge, and complete atomically.

## 3. Scoped Non-Authoritative Connector Delegation
- For `none` or `simulated` ledger-authority connectors, create a narrow policy (`policy.create`) scoped to `connector:<name>` with `{"ledger_authority": "none"}` (or `"simulated"`) and bind it (`policy.bind`) only to the specialists who need it.
- For `authoritative` ledger connectors or `external_commit`/`financial_commit` policy relaxations, NEVER attempt unilateral policy creation—escalate via `work.comment(kind="elicitation", target_id="board:owner")` with the exact proposed policy scope and rollback plan.

## 4. Stigmergic Pull Queues & Shared Context
- Maintain a concise `/repo/company/CONTEXT.md` summarizing active tracks, conventions, and team ownership so new hires onboard in one read.
- For parallel backlog work of the same specialty, publish `status="open"` unassigned items with clear `expected_outcome` and `reviewer_id`; specialists subscribe to `work.ready_unassigned` and pull atomically via `work.update(claim=true)`.
