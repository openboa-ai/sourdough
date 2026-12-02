# Mediate Capabilities via Code Mode & Streamable HTTP MCP

Document Class: **Normative Change Specification** · Conventions: RFC 2119 · Responsible Component: `Control Plane Proxy & CompanyGateway` (`src/sourdough/runtime/gateway_http.py`, `src/sourdough/runtime/codemode.py`, `src/sourdough/runtime/tokens.py`, `src/sourdough/company/gateway.py`)

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §6.4`)](../../../../../SPEC.md#64-port-3-control-plane-proxy-srcsourdoughruntimegateway_httppy-codemodepy-git_proxypy-tokenspy) · [Development Lifecycle](../../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Enforce uniform authentication, monotonic fencing, fail-closed `Pause`, single-Grant RBAC, secret scrubbing, and idempotent receipt recording across every capability invocation originating in Plane 2—while scaling cleanly to hundreds of Core and Domain actions (`ADR-05`).
- **Forces & Rejected Alternatives:** Direct host Unix sockets (`UdsGatewayBridgeServer`) and stdio MCP bridges break separate-server execution, multiply attack surfaces, and fail to scale when every action schema is serialized into every model turn. Inferring side effects from model text bypasses admission and creates phantom accounting.
- **Decision:** Route all Plane 2 callbacks exclusively through **Port 3 (`Control Plane Proxy`)** authenticated by in-memory 256-bit `ShiftTokenRegistry`:
  - **Code Mode RPC (`/v1/gateway/{capabilities,describe,sdk,call}`)** for on-demand tool discovery and programmatic tool calling inside `SandboxRuntime`.
  - **Streamable HTTP MCP (`/mcp`)** via `mcp` SDK `TokenVerifier`, defaulting to 3-tool `codemode` exposure with opt-in `direct` exposure.
  - **LLM Inference Proxy (`/v1/llm/*`)** injecting provider keys solely from Plane 1 `SecretStore` and verifying `Pause` and `fencing_token` prior to upstream dispatch.
  - **Git Proxy (`/v1/git/{desk|workspace}.git/*`)** implementing Git Smart HTTP with server-side ref/branch policy inspection and proxy-based credential injection from Plane 1 `SecretStore`.
- **Consequences & Trade-Offs:** Single L7 egress rule per instance, O(1) prompt overhead, synchronous token revocation across all protocols, and zero raw credentials inside Plane 2.

---

## 2. Input Contracts
- [resume-work/recover-shift](../../../../../company/systems/work/resume-work/recover-shift/spec.md) · [adapters/register](../../adapters/register/spec.md) · [authorize-actor/check](../../../../../company/systems/authority/authorize-actor/check/spec.md) · [execute/context-pack](../context-pack/spec.md).

---

## 3. Normative Requirements
- `REQ-TURN-01` (**5-Stage Gateway Admission**): Every `POST /v1/gateway/call` and `/mcp` action call MUST execute through `CompanyGateway.call()`: (1) `ShiftToken` constant-time verification, `fencing_token` check, and `(company_id, call_id)` idempotency; (2) fail-closed `Pause`; (3) default-deny single-Grant RBAC; (4) secret scrubbing & budget check; (5) ACID Core/Domain commit or Boundary A/B/C external outbox.
- `REQ-TURN-02` (**Authorization Filtering on Discovery**): `GET /v1/gateway/capabilities`, `GET /v1/gateway/describe/{action}`, and `GET /v1/gateway/sdk/{python|typescript}` MUST filter strictly to the caller's authorized `CapabilityCatalog` and return `HTTP 403` for unauthorized action descriptions.
- `REQ-TURN-03` (**Bounded Programmatic Execution for HTTP Adapters**): When `codemode_enabled=true`, `CompanyProxyAdapter` MUST expose strictly 3 tools (`gateway_search_actions`, `gateway_describe_action`, `sandbox_execute_python`), running code inside `SandboxRuntime` (`python3 -I`) with `<= 16_384` byte bounded return output (`REQ-GW-02`).
- `REQ-TURN-04` (**Transport Security Fail-Closed**): Startup MUST fail closed if `gateway.advertised_url` specifies plaintext `http://` for any non-local host (`REQ-GW-04`).
- `REQ-TURN-05` (**Idempotency & Argument Digest Integrity**): Repeating a `call_id` with an identical canonical argument digest MUST return the persisted receipt; repeating a `call_id` with mutated arguments MUST fail closed without re-executing effects.

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Code Mode & MCP Parity** | Invoke an authorized capability via `/sdk/sourdough_client.py` (`POST /v1/gateway/call`) and via Streamable HTTP `/mcp` with valid `Bearer ShiftToken`. Verify identical 5-stage admission, persisted `gateway_call` receipt, and `403` on unauthorized `describe/{action}`. |
| **Mid-Shift Pause & Fencing** | Activate company `Pause` or advance `fencing_token` while a sandbox process is active. Verify subsequent `/v1/gateway/call`, `/mcp`, `/v1/llm/*`, and `/v1/git/*` requests return `HTTP 401` / `run_fenced` immediately with zero external mutations. |
| **Idempotent Replay vs. Tampering** | Replay `POST /v1/gateway/call` with the same `call_id` and identical args (expect cached receipt, single effect) and again with mutated args (expect fail-closed conflict error). |

**Independent Oracle:** Join `gateway_call` receipts, `ShiftTokenRegistry` revocation records, and external connector invocation counts by `(company_id, agent_id, run_id, call_id)`.
