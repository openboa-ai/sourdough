# Register a Versioned Runtime Adapter Manifest

Document Class: **Normative Change Specification (v2)** · Conventions: RFC 2119 · Responsible Component: `Adapter Registry` (`src/sourdough/agent/adapters/`)

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §6.2, §6.4`)](../../../../../SPEC.md) · [Development Lifecycle](../../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Expose a deterministic, versioned manifest for each CLI or HTTP model adapter so profile composition and shift dispatch validate compatibility before acquiring sandboxes or incurring inference spend.
- **Forces & Rejected Alternatives:** Allowing adapters to execute ad-hoc subprocess probing, mutate OS sandbox profiles directly, or silently downgrade to fallback models creates uncontrolled host side effects and breaks identity pinning.
- **Decision:** Require every adapter to register a pure, immutable manifest declaring `(adapter_id, adapter_revision, supported_providers, supported_models, transport_mode, supports_codemode, supports_streamable_http_mcp, supports_no_stdin_exec, usage_reporting)`. All execution isolation and ingress authentication remain owned exclusively by `SandboxRuntime` and `Unified ASGI Ingress`.
- **Consequences & Trade-Offs:** Adapters stay thin protocol translators with zero `sqlite3`, zero `SecretStore`, and zero OS-confinement logic; incompatible capability requests fail closed before launch.

---

## 2. Input Contracts
- [authorize-actor/check](../../../../../company/systems/authority/authorize-actor/check/spec.md) · [Harness Protocol](../../protocol.md).

---

## 3. Normative Requirements
- `REQ-ADP-REG-01`: Registering an adapter manifest MUST be side-effect-free (zero container launches, zero model API calls, zero credential reads) and MUST grant neither a company principal nor spending authority.
- `REQ-ADP-REG-02`: Every registered adapter MUST conform to the explicit-`argv`, `no-stdin` `ExecRequest` contract (`REQ-SBX-02`) and authenticate exclusively via `SOURDOUGH_GATEWAY_URL` + `SOURDOUGH_SHIFT_TOKEN` (`REQ-GW-01`..`REQ-GW-03`).
- `REQ-ADP-REG-03`: Requesting an effectful shift on an adapter that lacks required tool/Code Mode capability, is disabled, or lacks required unattended consent MUST fail closed with an explicit `blocked` disposition and MUST NOT silently substitute another adapter or provider.

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Pure Registration** | Register a versioned adapter manifest and inspect supported `(provider, model)` pairs. Verify deterministic manifest digest, zero network calls, zero `SandboxRuntime` calls, and zero granted authority. |
| **Capability Mismatch Denial** | Submit a tool-requiring shift targeting a text-only or disabled adapter revision. Verify admission fails closed (`blocked`) with zero fallback substitution and zero inference charges. |

**Independent Oracle:** Inspect registry manifest snapshots, admission refusal logs, and `SandboxRuntime` invocation counters (must equal `0` on refused launch).
