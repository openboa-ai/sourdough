# Agent Subsystem

Document Class: **Normative Subsystem Index** · [System Specification (`SPEC.md`)](../../SPEC.md) · [Documentation Index](../../README.md) · [Glossary](../../glossary.md) · [Design Conventions](../../conventions.md)

An `Agent` is the software actor realizing an [Employee](../README.md) across Sourdough's Control Plane Shift Orchestration (Plane 1), Execution Plane (Plane 2, `SandboxRuntime`), and Repository Plane (Plane 3, `RepoStore`). Each `Agent` holds a unique `principal_id` (`agent_id`) pinned to an immutable execution profile (`runtime`, `adapter`, `provider`, `model`, `SandboxRuntime` policy).

- **[Agent Configuration](configuration/README.md):** Compose and validate immutable execution profiles without mutating existing principals or silently substituting backends.
- **[Agent Harness](harness/README.md):** Orchestrate the 10-step Shift state machine across `SandboxRuntime`, `RepoStore`, and the Control Plane Proxy (`Code Mode`, Streamable HTTP MCP, LLM Proxy).
- **[Agent Desk & Workspace](desk/README.md):** Rehydrate Single-Writer remote Git `/desk` working trees, enforce physical `AgentStateDir` separation, update derived FTS5 `MemoryIndex`, and publish explicitly selected artifacts or `/workspace` pull requests.
- **[Agent Learning](learning/README.md):** Execute sealed held-out evaluations, distill itemized method deltas, enforce the 3-stage pre-commit gate (`pass^k`), and preserve contamination-safe lineage DAG quarantine rollback.
