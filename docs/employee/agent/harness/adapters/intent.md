# Connect a Conforming Runtime Adapter

Document Class: **Normative Feature Intent (v2)** · [Agent Harness](../README.md) · [System Specification (`SPEC.md §6.2, §6.4`)](../../../../SPEC.md#62-port-1-sandboxruntime-srcsourdoughruntimesandbox) · [Development Lifecycle](../../../../engineering/lifecycle.md)

Primary Capability: [Match Organizational Capacity to Obligations](../../../../capabilities.md#staffing).

---

## 1. Operational Objective
Sourdough MUST support heterogeneous CLI and HTTP model adapters (`codex_cli`, `gemini_cli`, `proxy_http`, and future conforming adapters) as thin protocol translators over identical `SandboxRuntime` and `Unified ASGI Ingress` contracts—so provider outages, protocol differences, or CLI upgrades never leak host authority or silently substitute one `Agent` for another.

## 2. Normative Outcome
- Adapters declare versioned manifests covering protocol capabilities (`no-stdin` `ExecRequest`, Code Mode SDK or Streamable HTTP MCP transport, structured usage telemetry, and cancellation semantics).
- Adapters contain zero OS confinement wrappers (`Seatbelt`, host-path TOML hacks, local UDS relays); kernel isolation is enforced uniformly by `SandboxRuntime` (`ADR-03`).
- Registering an adapter establishes catalog eligibility only; live qualification is verified separately via [adapters/qualify](qualify/spec.md) and [Harness Protocol §5](../protocol.md#5-qualification-ladder).

## 3. Scoped Change Specifications
- [Register a Versioned Runtime Adapter Manifest](register/spec.md)
- [Qualify Distinct Agents Across Conforming Adapters](qualify/spec.md)
