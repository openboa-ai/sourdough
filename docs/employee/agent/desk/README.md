# A2 · Agent Desk & Workspace Custody

Document Class: **Normative Subsystem Index (v2)** · [System Specification (`SPEC.md §8`)](../../../SPEC.md#8-single-writer-desk-cqrs-memoryindex-consolidation--workspace) · [Documentation Index](../../../README.md#system-hierarchy) · [Glossary](../../../glossary.md)

**Authoritative Scope:** Governs Single-Writer remote Git `/desk` working trees (`RepoStore`), physical separation of `AgentStateDir` (`<SOURDOUGH_DATA_DIR>/state/agents/<agent_id>/`), CQRS derived FTS5 `MemoryIndex` synchronization, explicit copy-on-publish to shared company `Artifact`s, and shared `/workspace` feature-branch collaboration. Company custody survives container loss and host migration.

### [Reopen an Agent's Personal Desk & Publish Selected Outputs](intent.md)

- [reopen](reopen/spec.md) — Hydrate an `Agent`'s remote Git `/desk` working tree inside `SandboxRuntime`, enforce projected-file ownership (`AGENTS.md`, `skills/**`), preserve `AgentStateDir` strictly on Plane 1, update CQRS `MemoryIndex` post-`sync_back`, and resolve headless push conflicts non-destructively (`conflict/{agent_id}/{run_id}`).
- [publish](publish/spec.md) — Copy-on-publish an explicitly bounded, sanitized `/desk` selection to a shared company `Artifact`, or promote `/workspace` feature-branch changes through Gateway-authorized `workspace.publish`.
