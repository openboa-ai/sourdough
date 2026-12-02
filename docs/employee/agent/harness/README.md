# A1 · Agent Harness & Runtime Adapters

Document Class: **Normative Subsystem Index (v2)** · [System Specification (`SPEC.md §6, §9`)](../../../SPEC.md#9-deterministic-shift-execution-lifecycle--recovery-semantics) · [Documentation Index](../../../README.md#system-hierarchy) · [Development Lifecycle](../../../engineering/lifecycle.md)

**Authoritative Scope:** Verifies an `Agent`'s immutable execution profile against registered adapter capabilities, orchestrates the 10-step Shift state machine across `SandboxRuntime` (Plane 3), `RepoStore` (Plane 4), and `Unified ASGI Ingress` (Port 3), enforces generation fencing and synchronous token revocation, and settles sessions, CQRS FTS5 indexing, and corporate ledger costs. The harness MUST NOT rebind an existing `Agent` or bypass `CompanyGateway` admission.

- **[Harness & Shift Execution Protocol](protocol.md):** Authoritative separate-plane execution model, 10-step Shift protocol, Code Mode + Streamable HTTP MCP mediation, startup reconciliation, and qualification ladder.

## Adapter Registration & Qualification

### [Connect a Conforming Runtime Adapter](adapters/intent.md)
- [register](adapters/register/spec.md) — Register a versioned CLI/HTTP adapter manifest declaring supported protocol capabilities, `no-stdin` `ExecRequest` conformance, and usage telemetry; fail closed on missing capabilities or silent provider fallback.
- [qualify](adapters/qualify/spec.md) — Qualify distinct `Agent`s across distinct runtime profiles; enforce zero stale-callback admission and zero silent substitution.

## Scoped Shift Execution

### [Execute an Isolated Agent Shift](execute/intent.md)
- [context-pack](execute/context-pack/spec.md) — Stage bounded Wake-Up Briefs, Control-Plane-owned `AGENTS.md`/`skills/**`, and `/sdk` stubs inside Plane 3 while keeping `AgentStateDir` strictly on Plane 1.
- [tool-turn](execute/tool-turn/spec.md) — Mediate capability discovery and invocation exclusively through the authenticated Unified ASGI Ingress (`Code Mode` RPC, Streamable HTTP MCP, LLM Proxy).
- [settle-run](execute/settle-run/spec.md) — Decouple transport exit from durable shift settlement, `/desk` `sync_back`, `ShiftToken` revocation, JSONL session archival, and double-entry cost posting.
