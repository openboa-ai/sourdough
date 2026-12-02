# Compose an Immutable Execution Profile

Document Class: **Normative Change Specification (v2)** · Conventions: RFC 2119 · Responsible Component: `Agent Configuration` (`src/sourdough/runtime/config.py`, `src/sourdough/agent/`)

[Feature Intent](../intent.md) · [System Specification (`SPEC.md`)](../../../../SPEC.md) · [Development Lifecycle](../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Produce a deterministic, content-addressed execution profile binding an `Agent` to an explicit `adapter`, `provider`, `model` revision, and kernel-isolated `SandboxRuntime` backend (`ADR-03`, `ADR-06`).
- **Forces & Rejected Alternatives:** Allowing mutable model aliases (`"latest"`), host-specific defaults (`local-macos`), or implicit fallback to unisolated host processes causes silent behavioral drift across shifts, breaks audit lineage, and creates environment divergence between single-host workstations and clustered deployments.
- **Decision:** Pin `(adapter, adapter_revision, provider, model_revision, sandbox_runtime, sandbox_policy_digest)` inside an immutable profile reference validated locally against the declared adapter manifest and `RuntimeConfig`. Production registries MUST admit exclusively kernel-isolated `SandboxRuntime` backends (`openshell` default, `docker` OCI fallback, or qualified cloud sandbox backends) and MUST fail closed when unavailable (`REQ-SBX-01`).
- **Consequences & Trade-Offs:** Profile composition is pure and side-effect-free, guarantees identical runtime semantics across hosts, and forces explicit succession when changing an `Agent`'s model or runtime.

---

## 2. Boundary & Input Contracts
- **Inputs:** Versioned profile schema, declared adapter manifest (`adapters/register`), and non-secret `RuntimeConfig` policy constraints (`SPEC.md §7`).
- **Purity Invariant:** Profile validation MUST execute locally with zero database mutations, zero network calls, zero container launches, and zero secret resolution.

---

## 3. Normative Requirements
- `REQ-CFG-PROF-01`: Composing an identical canonical declaration MUST return the identical immutable `profile_ref` digest; modifying any pinned field (`adapter`, `provider`, `model_revision`, `sandbox_runtime`, `sandbox_policy_digest`) MUST yield a distinct `profile_ref`.
- `REQ-CFG-PROF-02`: Production profile composition MUST permit exclusively kernel-isolated `SandboxRuntime` backends registered in `SandboxRuntimeRegistry` (`openshell`, `docker`, or qualified cloud backends). Unisolated host execution backends MUST NOT be selectable in production code (`REQ-SBX-01`).
- `REQ-CFG-PROF-03`: Unresolved model aliases, unsupported `(adapter, provider, model)` combinations, or unavailable/unqualified `SandboxRuntime` selections MUST fail closed with explicit diagnostic errors and MUST NOT silently downgrade or substitute another backend.
- `REQ-CFG-PROF-04`: An existing `Agent` MUST NOT mutate or switch its `profile_ref` or `SandboxRuntime` at runtime. Executing a shift against a mismatched `profile_ref` MUST fail closed before `SandboxRuntime.acquire()`.
- `REQ-CFG-PROF-05`: Serialized profiles MUST NOT contain raw credentials or ambient host paths.

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Deterministic Identity** | Compose profiles `P` and `Q` targeting two pinned model revisions on `openshell`, then re-compose `P`. Verify two distinct digests, identical repeated `P`, zero database rows created, and zero sandbox/provider starts. Verify distinct `Agent`s `A` and `B` can bind `P` without collapsing identities. |
| **Fail-Closed Rejection** | Submit an unsupported `(adapter, model)` pair, an unresolved alias, or an unisolated/unregistered `sandbox_runtime`. Verify composition fails closed with zero fallback. Attempt to launch `Agent A` (bound to `P`) under `Q`; verify admission denies before `acquire()`. |
| **Backend Differentiation** | Compose identical `(adapter, provider, model_revision)` once with `openshell` and once with `docker`. Verify two distinct `profile_ref` digests and confirm an `Agent` bound to one cannot execute on the other. |

**Independent Oracle:** Compare canonical profile digests, persisted principal bindings in `StateStore`, and `SandboxRuntime.acquire()` audit records. Live runtime qualification is verified separately via [adapters/qualify](../../harness/adapters/qualify/spec.md).

---

## 5. Deprecation & Rollback Semantics
Deprecating a `profile_ref` blocks new shift launches under that profile without altering historical audit records or ledger lineage. Pending company obligations remain owned by the Company for explicit succession to an eligible `Agent`.
