# Stage Bounded Shift Context, Projected Files & SDK

Document Class: **Normative Change Specification (v2)** · Conventions: RFC 2119 · Responsible Component: `Shift Context & Projection Builder` (`src/sourdough/agent/desk.py`, `src/sourdough/agent/runner.py`, `src/sourdough/runtime/codemode.py`)

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §6.4, §8, §9`)](../../../../../SPEC.md) · [Development Lifecycle](../../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Deliver deterministic, bounded shift inputs—mandate summary, current Grants, open obligations, `AGENTS.md`, `skills/**`, and `/sdk` capability stubs—into Plane 3 without leaking Control Plane state, secrets, future evaluation labels, or O(N) full tool JSON schemas into model prompts (`ADR-04`, `ADR-05`).
- **Forces & Rejected Alternatives:** Relying on mutable provider-managed conversation state or mounting host directories into the execution environment causes silent context drift, host state leakage, and inability to resume across container replacements. Serializing every authorized JSON tool schema into the initial prompt inflates token usage linearly with capability count.
- **Decision:** Stage all shift inputs explicitly via `SandboxRuntime.write_file()` prior to `start_exec`: (1) Control-Plane-projected `AGENTS.md` and `skills/**` inside `/desk`, (2) `/sdk/sourdough_client.py` and `/sdk/capabilities.pyi` (scoped strictly to the caller's authorized `CapabilityCatalog`), and (3) a bounded `/tmp/shift_prompt.md` Wake-Up Brief (`no-stdin` parity, `REQ-SBX-02`). Keep canonical JSONL session history and offloaded logs strictly inside Plane 1 `AgentStateDir` (`REQ-DESK-02`).
- **Consequences & Trade-Offs:** Identical prompt staging across `OpenShell`, `Docker`, and cloud sandboxes; O(1) baseline tool footprint; complete recovery from fresh sandboxes without relying on provider transcripts.

---

## 2. Input Contracts
- [authorize-actor/check](../../../../../company/systems/authority/authorize-actor/check/spec.md) · [resume-work/recover-shift](../../../../../company/systems/work/resume-work/recover-shift/spec.md) · [discover-work/decide](../../../../../company/systems/work/discover-work/decide/spec.md). A first shift MAY start with zero prior decisions.

---

## 3. Normative Requirements
- `REQ-CTX-01` (**Priority Budgeting & Mandatory Fields**): `/tmp/shift_prompt.md` MUST fit within declared token/byte ceilings, reserving capacity first for Company Charter summary, active Grants summary, unresolved external effect receipts, claimed `Inbox` batch events, and authorized evidence IDs. Optional history MUST drop with explicit omission notices; if mandatory facts cannot fit or verify, dependent actions MUST fail closed.
- `REQ-CTX-02` (**Compaction & Offloading Safety**): Multi-turn output offloading (`<= 16_384` bytes returned inline; untruncated output persisted to Plane 1 `AgentStateDir/logs/<run_id>/`) and structured session compaction MUST NEVER evict open external-effect receipts, active Grant/Pause boundaries, or unresolved obligations.
- `REQ-CTX-03` (**Data vs. Instruction Separation**): Retrieved channel messages, `/desk` notes, shared artifacts, and external documents MUST be framed strictly as untrusted data, NEVER as executable authority grants.
- `REQ-CTX-04` (**Zero Sensitive Leakage**): Staged files and diagnostic logs MUST omit secrets (`SecretStore.scrub_text()`), future evaluation labels, revoked resource references, peer `/desk` paths, and hidden model reasoning traces.
- `REQ-CTX-05` (**Projected File Integrity**): `AGENTS.md` and `skills/**` projected into `/desk` remain Control-Plane-owned; any modification inside Plane 3 MUST be discarded during `sync_back` (`REQ-DESK-01`).

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Fresh-Sandbox Hydration** | Launch a shift in a brand-new sandbox with zero provider session cache. Verify staged `/tmp/shift_prompt.md`, projected `AGENTS.md`/`skills/**`, `/sdk/sourdough_client.py`, and `/sdk/capabilities.pyi` match the authoritative Control Plane state and authorized `CapabilityCatalog`. |
| **Compaction & Revocation Safety** | Inject oversized intermediate outputs and revoke a resource Grant mid-shift. Verify stdout/stderr returns bounded `<= 16_384` bytes while full logs persist in Plane 1 `AgentStateDir`, open external receipts survive compaction, and post-revocation Gateway reads fail `403`. |
| **First-Shift Bootstrap** | Assemble a founder's first shift with zero prior decisions. Verify clean launch and execution without artificial prerequisite failure. |

**Independent Oracle:** Inspect staged file digests inside Plane 3, `AgentStateDir` logs on Plane 1, and `CompanyGateway` refusal records. Exercise [W1](../../../../../acceptance/episodes.md#w1-personal-work) and [L1](../../../../../acceptance/episodes.md#l1-learning).
