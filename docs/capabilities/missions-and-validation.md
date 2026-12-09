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
2. **Board-Only Protected Paths & Two-Way Information Wall:** Any branch touching `.sourdough/protected_paths.json` entries—plus built-in immutable defaults `CHARTER.md`, `.sourdough/checks.json`, `.sourdough/protected_paths.json`, and `.sourdough/oracles/**`—is rejected (`403`) for non-Board actors inside `pre-receive`, `PublishCoordinator`, and `LocalGitRepoStore` under `repo_write_lock` using 3-dot `git -c core.quotepath=false diff --no-renames`. Held-out verification oracles under `.sourdough/oracles/**` enforce a **Two-Way Information Wall**: implementer checkouts use `--filter=blob:none --no-checkout` + sparse-checkout exclusion so oracle blobs never land in employee `.git/objects`, the Plane 1 Git proxy rejects non-Board oracle blob fetches and unfiltered clones (`403`), non-Board repo read surfaces deny reads (`403`), and `SandboxBranchVerifier` overlays trusted `default_branch:.sourdough/oracles/**` returning only bounded clustered diagnostics (category + count, never raw oracle file contents or raw stdout).
3. **Plane 1 Branch Verification (`SandboxBranchVerifier`):** When `"require_verification_for_merge": true` is enabled in `default_branch:.sourdough/checks.json`, Plane 1 spawns an ephemeral read-only Plane 2 sandbox (`access="ro"`), executes each matching check against the candidate `commit_sha`, and records an unforgeable `WorkEntry(author_id="system", kind="verification")` stamped with `verified_by="plane1"`, `commit_sha`, and `checks_manifest_sha256` (when `require_verification_for_merge` is `false`, the merge gate is bypassed). Agents cannot forge `author_id="system"`.

## Domain-Agnostic Validation (`company/work/validation.py`, `work.validate`)

Any `WorkItem` (code or non-code) may carry a declarative `validation_spec_json` validated on Plane 1 by five narrow `AssertionVerifier` kinds:

| Verifier `kind` | Deterministic Plane 1 Check & Security Invariant |
|---|---|
| `repo_check` | Wraps `SandboxBranchVerifier` bound to `(commit_sha, checks_manifest_sha256)` with held-out `.sourdough/oracles/**` clustered diagnostics. |
| `state_query` | Typed read-model DSL (zero arbitrary SQL): `children_all_done`, `artifact_present(kind, min_count)`, `outbox_confirmed(action, connector_name?)`. |
| `ledger_invariant` | Double-entry assertions over `LedgerStore`: `trial_balance_zero`, `tx_posted(source_ref)`, `account_balance_gte(account_code, min_balance_minor)`. |
| `connector_probe` | Invokes strictly OS-owned `read_only=True` connector actions (`resolve_effective_read_only == True`) or read-only connector views + bounded O(N) dot-path predicate (`eq`, `neq`, `gte`, `lte`, `gt`, `lt`, `in`, `exists`). Fails closed (`403`) on mutating actions. |
| `human_gate` | Verifies an approved/executed `approval_requests` row linked to `work_id` (and optional `required_approver`) under strict Separation of Duties (`decided_by != assignee_id`). |

- **Tamper-Proof Ownership:** Once `work_items.validation_spec_json` is attached, `assignee_id` cannot alter or clear it (`403 PolicyDeniedError`). Only Board, non-assignee `created_by`, non-assignee `reviewer_id`, or an actor holding `work.validation.manage` on `work:<work_id>` may update it (audited synchronously in `audit_log` and resetting `validation_status` to `pending`).
- **Fail-Closed Completion Enforcement:** `work.validate` and `:8080 POST /v1/admin/work/{work_id}/validate` run all declared assertions on Plane 1, update `work_items.validation_status` (`passed | failed`), and persist an unforgeable `WorkEntry(author_id="system", kind="verification", meta={"verified_by": "plane1", "passed": ..., "spec_sha256": ...})`. Every transition to `status="done"` (`work.update`, `company.publish(mode="merge", complete_work=True)`, and `:8080 POST /v1/admin/work/{work_id}/approve`) fails closed (`409 PreconditionFailedError`) unless a current Plane 1 receipt matches the active `spec_sha256` (and candidate `commit_sha` for `repo_check`).

## Post-Completion Outcome Loop (`work.record_outcome`)

After a deliverable is completed, authorized actors record structured outcomes (`outcome_status IN ('none', 'pending', 'exceeded', 'met', 'missed', 'mixed')` plus attribution `skill | variance | process_gap | external_shock`). Recording a `missed` outcome can automatically spawn a linked follow-up `WorkItem` (`follows_up` relation) so misses feed directly back into execution.

---

## Verification & Related Capabilities

- **Boundary Oracles:** `tests/flows/`, `tests/unit/test_validation_and_governance.py`, `tests/unit/test_readiness_effectiveness_signals.py`, and `evals/scenarios/` verify CAS conflicts, SoD merge blocking, protected-path & oracle-wall denials, all 5 `AssertionVerifier` kinds, tamper-proof `validation_spec_json` ownership, Plane 1 `author_id="system"` verification receipts, and `WorkOutcome` follow-up creation.
- **Related Capabilities:** [Company Readiness](company-readiness.md), [Effectiveness & Signals](effectiveness-and-signals.md), and [D-06](../engineering/decisions/D-06-work-centric-collaboration.md).
