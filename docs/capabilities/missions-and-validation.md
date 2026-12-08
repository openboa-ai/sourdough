# Missions & Validation

**Purpose:** Give autonomous employees a single authoritative coordination graph for decomposing Board mandates into verifiable deliverables, collaborating across roles under Separation of Duties, and closing the loop with post-completion outcome feedback.

---

## Unified Work Graph (`work_items`, `work_entries`, `work_relations`)

Sourdough unifies initiatives, tasks, reviews, escalations, and structured clarifications in three core tables (`foundation/storage/schema.py` & `schema_work.py`):

| Entity | Role | Authoritative Invariants |
|---|---|---|
| **`WorkItem`** | Unit of work (`kind IN ('initiative', 'work')`) with `parent_work_id`, `assignee_id`, `reviewer_id`, `branch_name`, `expected_outcome`, `health`, `outcome_status`, and CAS `version`. | 8-state FSM: `triage -> open -> in_progress -> (needs_input \| blocked \| in_review) -> done \| cancelled`. Mutations require `expected_version` CAS; `work.create` supports `idempotency_key`. |
| **`WorkEntry`** | Immutable chronological thread records (`kind IN ('comment', 'elicitation', 'status_update', 'review_feedback', 'verification', 'outcome', 'escalation')`) with 1-level `reply_to_entry_id`. | `author_id` is stamped by Plane 1 (`agent:<id>`, `board:<id>`, or `system`). Posting an entry never executes side effects or confers permission. |
| **`WorkRelation`** | Directed typed edges (`blocks`, `follows_up`, `relates_to`, `duplicates`) between `WorkItem`s. | `blocks` relations enforce acyclicity (DAG) on insert; blocked items surface automatically in wake context. |

### Deadlock-Free Elicitation (`needs_input`)

When an employee hits missing authority, ambiguous mandate, or an external prerequisite, it posts a `WorkEntry(kind='elicitation')` and transitions the item to `needs_input` rather than polling or blocking a sandbox (`$0` wait). When the Board or peer replies (`reply_to_entry_id`), `EventRouter` wakes the assignee in a fresh or warm shift with the reply hydrated into wake context.

---

## Unforgeable Plane 1 Verification & Merge Gate (`company.publish`)

Shared repository changes (`company/**`, root `AGENTS.md`, root `.agents/skills/**`) MUST land through `work/<id>/<slug>` branches and `company.publish`:

1. **Separation of Duties (SoD):** For non-Board merges, an independent reviewer (`reviewer_id != assignee_id`) MUST approve the work item (`review_feedback` / Board approval) before `mode="merge"` succeeds.
2. **Board-Only Protected Paths:** Any branch touching `.sourdough/protected_paths.json` entries—plus built-in immutable defaults `CHARTER.md`, `.sourdough/checks.json`, and `.sourdough/protected_paths.json`—is rejected (`403`) for non-Board actors inside both `PublishCoordinator` and `LocalGitRepoStore` under `repo_write_lock` using 3-dot `git -c core.quotepath=false diff --no-renames`.
3. **Plane 1 Branch Verification (`SandboxBranchVerifier`):** When `"require_verification_for_merge": true` is enabled in `default_branch:.sourdough/checks.json`, Plane 1 spawns an ephemeral read-only Plane 2 sandbox (`access="ro"`), executes each matching check against the candidate `commit_sha`, and records an unforgeable `WorkEntry(author_id="system", kind="verification")` stamped with `verified_by="plane1"`, `commit_sha`, and `checks_manifest_sha256` (when `require_verification_for_merge` is `false`, the merge gate is bypassed). Agents cannot forge `author_id="system"`.

## Post-Completion Outcome Loop (`work.record_outcome`)

After a deliverable is completed, authorized actors record structured outcomes (`outcome_status IN ('none', 'pending', 'exceeded', 'met', 'missed', 'mixed')` plus attribution `skill | variance | process_gap | external_shock`). Recording a `missed` outcome can automatically spawn a linked follow-up `WorkItem` (`follows_up` relation) so misses feed directly back into execution.

---

## Verification & Target Evolution

- **Boundary Oracles:** `tests/flows/` and `evals/scenarios/` verify CAS conflicts, SoD merge blocking, protected-path denials, Plane 1 `author_id="system"` verification receipts, and `WorkOutcome` follow-up creation.
- **Proposed Upgrade:** Domain-agnostic validation for non-code deliverables (`AssertionVerifier` supporting `repo_check`, `state_query`, `ledger_invariant`, `connector_probe`, and `human_gate`), assignee-immutable `validation_spec_json`, and a held-out Two-Way Information Wall (`.sourdough/oracles/**`) are specified in **[RFC 04](../engineering/rfcs/04-validation-governance-readiness-and-signals.md)**.
