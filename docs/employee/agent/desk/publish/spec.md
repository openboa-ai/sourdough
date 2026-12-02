# Publish a Bounded Private Selection or Shared `/workspace` Change

Document Class: **Normative Change Specification (v2)** · Conventions: RFC 2119 · Responsible Component: `Gateway Publication & Workspace Service` (`src/sourdough/company/gateway_core_handlers.py`, `src/sourdough/company/interactions.py`, `src/sourdough/runtime/repos/`)

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §5, §8`)](../../../../SPEC.md#8-single-writer-desk-cqrs-memoryindex-consolidation--workspace) · [Development Lifecycle](../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Enable employees to disclose reviewed work products from private `/desk` into shared company `Artifact` custody (`Copy-on-Publish`) and promote shared `/workspace` code changes without exposing surrounding private notes, transferring unrelated `Grant`s, or allowing unreviewed direct pushes to `main`.
- **Forces & Rejected Alternatives:** Widening repository ACLs on an employee's private `/desk` leaks unrelated drafts and internal scratch context to peers. Allowing direct sandbox pushes to shared `/workspace` `main` bypasses code review, CI verification, and Control Plane audit records.
- **Decision:** Provide two distinct, Gateway-admitted disclosure paths:
  1. **Copy-on-Publish `Artifact` (`desk.publish`):** Copies a bounded, sanitized selection from a committed `/desk` `commit_sha` into an immutable company `Artifact` scoped to an explicit `audience` and `custodian_id` (`owner_epoch` CAS), stripping private paths and unshared context.
  2. **Shared `/workspace` Promotion (`workspace.publish`):** Employees commit and push solely to feature branches (`agent/{agent_id}/{slug}`) in `/workspace`; promotion to `main` flows strictly through `CompanyGateway`-authorized `workspace.publish` (`RepoStore.publish_change()` creating a PR or verified merge and emitting `workspace:published`).
- **Consequences & Trade-Offs:** Private `/desk` repositories stay strictly single-tenant; shared company assets outlive their authors; every shared publication produces an idempotent, auditable Control Plane receipt.

---

## 2. Input Contracts
- [desk/reopen](../reopen/spec.md) · [authorize-actor/check](../../../../company/systems/authority/authorize-actor/check/spec.md) · [company-assets/assign](../../../../company/systems/resources/company-assets/assign/spec.md).

---

## 3. Normative Requirements
- `REQ-PUB-01` (**Copy-on-Publish Immutability**): `desk.publish` MUST verify source disclosure authorization, destination write Grant, and audience policy via `CompanyGateway` 5-stage admission, persisting an immutable `Artifact` revision with explicit `custodian_id` and `owner_epoch`.
- `REQ-PUB-02` (**Zero Private Provenance Leakage**): Published `Artifact` payloads and receipts MUST NOT expose private `/desk` filesystem paths, sibling drafts, secrets (scrubbed via `SecretStore.scrub_value()`), or unauthorized embedded attachments.
- `REQ-PUB-03` (**Idempotency & Conflict Detection**): Repeating a publication with identical `(company_id, call_id)` and payload digest MUST return the original receipt; repeating the same `call_id` with a mutated payload MUST fail closed.
- `REQ-PUB-04` (**Shared `/workspace` Feature-Branch Discipline**): Execution Plane sandboxes MUST push `/workspace` commits exclusively to `agent/{agent_id}/{slug}` branches authored as `{display_name} <{agent_id}@{company_id}.sourdough>`. Promotion to `main` MUST traverse `workspace.publish` (`REQ-WS-01`).
- `REQ-PUB-05` (**Duty Non-Transfer**): Publishing an `Artifact` or opening a `/workspace` PR MUST NOT alter `Inbox` duty ownership or confer `Grant`s.

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Bounded `desk.publish`** | Publish a bounded selection from committed `/desk` `commit_sha` to a scoped audience. Verify authorized recipient reads exact published bytes, cannot access author's `/desk` repo or sibling drafts, and publication receipt carries zero private paths. |
| **Revocation & Conflict** | Revoke publication Grant prior to commit, retry with mismatched payload on same `call_id`, and inspect from an unauthorized principal. Verify denial, zero duplicate `Artifact`, and zero unauthorized disclosure. |
| **Shared `/workspace` PR Promotion** | Commit on `agent/{agent_id}/feature-x` inside sandbox `/workspace`, invoke `workspace.publish` via Code Mode Gateway, verify PR/merge receipt in `RepoStore`, confirm `workspace:published` event emission, and verify direct push to `main` from sandbox fails closed. |
| **Lost Reply Idempotency** | Interrupt after publication commits before response returns to sandbox; reopen shift and inspect receipts. Verify original receipt recovery without duplicate `Artifact` or duplicate PR creation. |

**Independent Oracle:** Compare `StateStore` `artifact` and `gateway_call` records, `RepoStore` branch/PR state, and recipient access attempts across author, authorized peer, and outsider. Run [W1](../../../../acceptance/episodes.md#w1-personal-work).
