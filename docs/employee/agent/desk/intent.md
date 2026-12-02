# Reopen an Agent's Personal Desk & Publish Selected Outputs

Document Class: **Normative Feature Intent** · [Agent Desk](README.md) · [System Specification (`SPEC.md §8`)](../../../SPEC.md#8-single-writer-desk-derived-search-index-consolidation--workspace) · [Development Lifecycle](../../../engineering/lifecycle.md)

Primary Capability: [Persist Personal `/desk` & Collaborate on Shared `/workspace`](../../../capabilities.md#collaboration).

---

## 1. Operational Objective
Ephemeral sandbox filesystems, model transcripts, and ambient host home directories MUST NOT serve as an employee's durable repository working tree. Every `Agent` requires a version-controlled, company-owned personal `/desk` backed by remote Git hosting (`RepoStore`, `ADR-04`) so work survives container destruction, host restarts, and cloud migration without shared host mounts.

## 2. Normative Outcome
- On each shift, the Control Plane provisions a clean remote Git working tree at `/desk` inside Plane 2 (`SandboxRuntime`) using ephemeral env-only credentials (`GIT_CONFIG_*`), keeping `AgentStateDir` (JSONL sessions, offloaded logs, consolidation cursors) strictly on Plane 1 outside the sandbox.
- Only Plane 2 mutates `/desk` during a shift (Single-Writer invariant); Control Plane retains authoritative ownership over deterministically projected `AGENTS.md` and `skills/**` files.
- Private `/desk` content remains inaccessible to peer `Agent`s until explicitly disclosed via copy-on-publish (`desk.publish`) or shared `/workspace` feature-branch promotion (`workspace.publish`). See [W1 Personal Work](../../../acceptance/episodes.md#w1-personal-work).

## 3. Non-Authority & Privacy Constraints
- Privacy denotes scoped visibility within Company custody, NEVER employee ownership or implicit visibility to peers.
- Publishing a selected excerpt or opening a `/workspace` pull request NEVER transfers duty ownership, `Grant`s, or private `/desk` read access; explicit duty transfers remain governed by Work handoffs.

## 4. Scoped Change Specifications
- [Hydrate & Sync a Single-Writer Remote `/desk`](reopen/spec.md)
- [Publish a Bounded Private Selection or Shared `/workspace` Change](publish/spec.md)
