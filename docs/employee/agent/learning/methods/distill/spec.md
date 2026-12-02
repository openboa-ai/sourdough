# Distill an Evidence-Backed Itemized Method Delta

Document Class: **Normative Change Specification (v2)** · Conventions: RFC 2119 · Responsible Component: `Learning & Consolidation Service` (`src/sourdough/agent/dreamer.py`)

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §8`)](../../../../../SPEC.md#8-single-writer-desk-cqrs-memoryindex-consolidation--workspace) · [Development Lifecycle](../../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Convert observed shift errors, receipts, and session signals into auditable, modular candidate procedural updates without corrupting active instructions, dropping prior edge-case fixes, or leaking private `/desk` material to broader audiences.
- **Forces & Rejected Alternatives:** Monolithic prompt rewrites silently erase unrelated edge-case rules and cannot trace causal lineage when a regression occurs. Editing live `skills/**` or `AGENTS.md` directly during a shift bypasses pre-commit gating and violates Control Plane projection ownership (`REQ-DESK-01`).
- **Decision:** Model every candidate revision as a content-addressed **itemized method delta** (`ADD`, `PATCH`, or `DEPRECATE`) carrying `(method_id, revision_sha256, delta_kind, trigger_spec, audience_scope, parent_method_ids, active_snapshot_id, source_refs, uncertainty, superseded_revision, status)` where `status ∈ {candidate, active, quarantined, retired}`. Execute scheduled consolidation (`system:dream_due`) through the standard `SandboxRuntime` + `RepoStore` shift pipeline (`REQ-DESK-04`), enforcing an explicit **private-to-shared redaction gate** before any candidate derived from private `/desk` evidence enters `project` or `company` evaluation.
- **Consequences & Trade-Offs:** Preserves exact provenance DAGs required for quarantine rollback and prevents silent regressions; requires structured delta metadata rather than free-form prompt overwrites.

---

## 2. Input Contracts
- [discover-work/decide](../../../../../company/systems/work/discover-work/decide/spec.md) · [company-assets/assign](../../../../../company/systems/resources/company-assets/assign/spec.md) · [desk/reopen](../../../desk/reopen/spec.md).

---

## 3. Normative Requirements
- `REQ-DISTILL-01` (**Itemized Provenance Schema**): Every drafted candidate MUST persist `method_id`, `revision_sha256`, `delta_kind` (`ADD | PATCH | DEPRECATE`), `trigger_spec`, `audience_scope` (`one Agent | project | company`), `parent_method_ids`, `active_snapshot_id`, authoritative `source_refs`, explicit `uncertainty`, and `status = 'candidate'`. Drafting MUST NOT mutate any `active` method revision.
- `REQ-DISTILL-02` (**Standard Consolidation Shift Execution**): `system:dream_due` consolidation MUST run inside `SandboxRuntime`, staging redacted Plane 1 `AgentStateDir` session summaries read-only under `/tmp/dream_input/` via `write_file()` and persisting curated `/desk` memory via standard `RepoStore` commits (`REQ-DESK-04`).
- `REQ-DISTILL-03` (**Private-to-Shared Redaction Gate**): Any candidate moving from `one Agent` private `/desk` sources into `project` or `company` `audience_scope` MUST pass an audited redaction gate that strips secrets and restricted source excerpts; merely relabeling `audience_scope` MUST fail closed.
- `REQ-DISTILL-04` (**Meta-Procedure Provenance**): Candidates modifying an improvement procedure MUST record predecessor procedure digest, `parent_method_ids`, `active_snapshot_id`, prior attempts (including rejections), falsifiers, and evaluation conditions referencing authoritative company records.
- `REQ-DISTILL-05` (**Fact Immutability**): A distilled note or candidate MUST NEVER overwrite venue fills, `journal` postings, or `gateway_call` receipts, nor transfer private `/desk` ACLs.

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Grounded Candidate Drafting** | Draft a candidate correcting a misinterpreted duty offer (or partial fill in trading) referencing the authoritative receipt. Verify candidate records full provenance DAG metadata while the currently `active` method revision remains unchanged. |
| **Missing Source & Redaction Gate** | Remove the cited receipt and attempt drafting (expect explicit disputed/uncertain status rather than factual assertion). Attempt widening a private `/desk` candidate to `company` without passing the redaction gate (expect fail-closed denial). |

**Independent Oracle:** Inspect candidate records, `RepoStore` commit lineage, active method snapshot digests before/after drafting, and redaction gate audit logs.
