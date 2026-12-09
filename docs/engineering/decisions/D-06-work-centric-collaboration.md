# D-06: Unified 3-Table Work Graph, Deadlock-Free Elicitations & Plane 1 Merge Gate

- **Status:** Active
- **Owning Page:** [Missions & Validation](../../capabilities/missions-and-validation.md)

## Context & Forces
Fragmenting organizational coordination across separate chat channels, ticket tables, approval tables, and PR trackers creates ambiguous ownership—where informal messages appear to assign work and agents can self-approve or weaken verification checks before merging.

## Chosen Boundary
1. **Unified 3-Table Work Graph:** `work_items` (8-state CAS FSM with tamper-proof `validation_spec_json`, `validation_status`, and per-mission delivery budgets), `work_entries` (typed immutable entries including `elicitation`, `review_feedback`, `verification`, `outcome`, `escalation`), and `work_relations` (acyclic `blocks` DAG + `follows_up`/`relates_to`/`duplicates`).
2. **Deadlock-Free `$0` Elicitations:** Missing input transitions work to `needs_input` with a `WorkEntry(kind='elicitation')` and releases the sandbox cleanly until replied to.
3. **Unforgeable Plane 1 Verification, Two-Way Oracle Information Wall & SoD Merge Gate:** Shared branch merges (`company.publish`) enforce independent review (`reviewer_id != assignee_id`), Board-only protected paths (`.sourdough/protected_paths.json`, `CHARTER.md`, `.sourdough/checks.json`, `.sourdough/oracles/**`), sparse-checkout + proxy blocking so implementers never read held-out oracles, and Plane 1 `SandboxBranchVerifier` writing `WorkEntry(author_id='system', kind='verification')`.
4. **Domain-Agnostic 5-Kind `AssertionVerifier` (`company/work/validation.py`, `work.validate`):** Enforces `repo_check`, `state_query`, `ledger_invariant`, `connector_probe` (`read_only=True` only), and `human_gate` (SoD-checked `approval_requests`) before ANY transition to `status='done'`, with `validation_spec_json` immutable to `assignee_id`.
5. **Post-Completion Outcome Loop:** `work.record_outcome` closes execution with structured attribution (`skill | variance | process_gap | external_shock`) and automated follow-up spawning on `missed` outcomes.

## Rejected Alternatives
- **Broadcast Chat Channels Inside Core:** Blurs discussion with authoritative work ownership and causes prompt noise.
- **Trusting Agent Self-Reported `sd verify` Output:** Vulnerable to reward hacking or branch-side weakening of check scripts.
- **Allowing Arbitrary SQL in Validation Specs:** Creates query-injection and DoS surfaces; typed read-model DSL predicates (`state_query`) keep validation bounded and safe.

## Accepted Trade-Offs
- Free-form team chat belongs in external connected tools (via connectors), while authoritative work coordination stays structured inside `work_*`.
- Custom verification beyond the 5 declarative assertion kinds must be exposed as a repo check or read-only connector probe rather than arbitrary server-side plugins.

## Reconsideration Trigger
Cross-company federated work graphs spanning independent Control Plane instances.
