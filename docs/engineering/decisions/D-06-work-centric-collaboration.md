# D-06: Unified 3-Table Work Graph, Deadlock-Free Elicitations & Plane 1 Merge Gate

- **Status:** Active
- **Owning Page:** [Missions & Validation](../../capabilities/missions-and-validation.md)

## Context & Forces
Fragmenting organizational coordination across separate chat channels, ticket tables, approval tables, and PR trackers creates ambiguous ownership—where informal messages appear to assign work and agents can self-approve or weaken verification checks before merging.

## Chosen Boundary
1. **Unified 3-Table Work Graph:** `work_items` (8-state CAS FSM), `work_entries` (typed immutable entries including `elicitation`, `review_feedback`, `verification`, `outcome`, `escalation`), and `work_relations` (acyclic `blocks` DAG + `follows_up`/`relates_to`/`duplicates`).
2. **Deadlock-Free `$0` Elicitations:** Missing input transitions work to `needs_input` with a `WorkEntry(kind='elicitation')` and releases the sandbox cleanly until replied to.
3. **Unforgeable Plane 1 Verification & SoD Merge Gate:** Shared branch merges (`company.publish`) enforce independent review (`reviewer_id != assignee_id`), Board-only protected paths (`.sourdough/protected_paths.json` + defaults), and Plane 1 `SandboxBranchVerifier` reading `default_branch:.sourdough/checks.json` and writing `WorkEntry(author_id='system', kind='verification')`.
4. **Post-Completion Outcome Loop:** `work.record_outcome` closes execution with structured attribution (`skill | variance | process_gap | external_shock`) and automated follow-up spawning on `missed` outcomes.

## Rejected Alternatives
- **Broadcast Chat Channels Inside Core:** Blurs discussion with authoritative work ownership and causes prompt noise.
- **Trusting Agent Self-Reported `sd verify` Output:** Vulnerable to reward hacking or branch-side weakening of check scripts.

## Accepted Trade-Offs
- Free-form team chat belongs in external connected tools (via connectors), while authoritative work coordination stays structured inside `work_*`.
- Non-code deliverables need domain-agnostic verification beyond Git branch checks (addressed in [RFC 04](../rfcs/04-validation-governance-readiness-and-signals.md)).

## Reconsideration Trigger
Requirement for non-Git verifiable completion contracts and structured dual-control approvals (currently proposed in [RFC 04](../rfcs/04-validation-governance-readiness-and-signals.md)).
