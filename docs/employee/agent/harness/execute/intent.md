# Execute an Isolated Agent Shift

Document Class: **Normative Feature Intent (v2)** · [Agent Harness](../README.md) · [System Specification (`SPEC.md §9`)](../../../../SPEC.md#9-deterministic-shift-execution-lifecycle--recovery-semantics) · [Development Lifecycle](../../../../engineering/lifecycle.md)

Primary Capability: [Claim Duties & Execute Isolated Shifts](../../../../capabilities.md#judgment).

---

## 1. Operational Objective
An autonomous employee MUST be able to claim a due `Inbox` obligation, inspect authorized company records, execute scripts or Code Mode calls inside a kernel-isolated sandbox, commit personal `/desk` progress, and settle session and ledger records completely unattended while the `Board` is offline.

## 2. Normative Outcome
- Each shift executes the deterministic 10-step Shift state machine ([Harness Protocol](../protocol.md)) inside `SandboxRuntime` (Plane 3) with zero host filesystem mounts, zero raw company secrets, and one authenticated `Unified ASGI Ingress` callback channel (`Bearer ShiftToken`).
- Every state mutation and external side effect produces an independently persisted `CompanyGateway` (`gateway_call`) receipt; raw model text or process exit code `0` NEVER establishes a domain effect.
- Mid-shift `Pause`, retirement, timeout, or Control Plane crash synchronously revokes active `ShiftToken`s, terminates sandbox process groups, and leaves authoritative company state and external obligations recoverable without human repair.

## 3. Scoped Change Specifications
- [Stage Bounded Shift Context, Projected Files & SDK](context-pack/spec.md)
- [Mediate Capabilities via Code Mode & Streamable HTTP MCP](tool-turn/spec.md)
- [Settle Shift Outputs, `/desk` Sync & Corporate Ledger](settle-run/spec.md)
