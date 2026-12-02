# Qualify Distinct Agents Across Conforming Adapters

Document Class: **Normative Change Specification (v2)** · Conventions: RFC 2119 · Responsible Component: `Runtime Integration Qualification` (`src/sourdough/agent/`)

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §9, §10`)](../../../../../SPEC.md) · [Development Lifecycle](../../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Prove independently that each registered adapter conforms to the 10-step Shift protocol, preserves distinct `Agent` identities across handoffs, respects `ShiftToken` fencing, and reports cost coverage truthfully.
- **Forces & Rejected Alternatives:** Treating static documentation or offline mock tests as proof of real CLI/API adapter compatibility masks consent prompts, broken MCP auth headers, or unnormalized usage accounting until production shifts fail.
- **Decision:** Separate qualification into three explicit, non-substitutable tiers ([Harness Protocol §5](../../protocol.md#5-qualification-ladder)): offline contract conformance (`$0` CI via `tests/fakes/`), live isolated sandbox canaries (`OpenShell` / `Docker`), and live model-backed continuity including cross-Agent handoff.
- **Consequences & Trade-Offs:** Only empirically observed `(adapter, provider, model, sandbox_runtime)` bindings may be marked qualified; missing usage telemetry stays `unknown`, never coerced to zero.

---

## 2. Input Contracts
- [adapters/register](../register/spec.md) · [execute/tool-turn](../../execute/tool-turn/spec.md) · [collaborate/handoff](../../../../../company/systems/work/collaborate/handoff/spec.md).

---

## 3. Normative Requirements
- `REQ-ADP-QUAL-01`: Qualification results MUST record `offline_conformance`, `live_sandbox_canary`, `live_model_shift`, and `cross_agent_handoff` as separate boolean/structured dispositions; passing one tier MUST NOT imply another.
- `REQ-ADP-QUAL-02`: Replaying a stale `ShiftToken` or obsolete `fencing_token` callback from `Agent A` after shift completion or handoff to `Agent B` MUST return `HTTP 401` or `run_fenced` with zero state mutations.
- `REQ-ADP-QUAL-03`: Unreported provider token or cost usage MUST be recorded as `unknown`, NEVER normalized to `0`.
- `REQ-ADP-QUAL-04`: A model narrative claiming an external action occurred MUST NOT be accepted as evidence without a persisted `CompanyGateway` (`gateway_call`) receipt.

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Distinct-Agent Handoff** | Provision `Agent A` and `Agent B` on distinct qualified profiles. Observe `Agent A` execute an authorized Gateway action, fence `A`'s lease, transfer an open duty to `B`, and observe `B` accept under `B`'s own Grant. Verify attribution preserves `A`'s historical work and zero duplicate external effects occur. |
| **Fencing & Cross-Profile Denial** | Attempt to launch `Agent A` on `Agent B`'s profile, replay `A`'s revoked `ShiftToken`, or open `A`'s `/desk` repo as `B`. Verify fail-closed denial (`401`/`403`), zero mutations, and zero copied Grants. |

**Independent Oracle:** Join `StateStore` (`gateway_call`, `inbox`, `journal`), `RepoStore` commits, and `ShiftTokenRegistry` denial telemetry by `(agent_id, run_id, fencing_token)`.
