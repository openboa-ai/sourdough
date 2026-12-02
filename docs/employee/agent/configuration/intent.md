# Configure a New Agent

Document Class: **Normative Feature Intent (v2)** · [Agent Configuration](README.md) · [System Specification (`SPEC.md`)](../../../SPEC.md) · [Development Lifecycle](../../../engineering/lifecycle.md)

Primary Capability: [Match Organizational Capacity to Obligations](../../../capabilities.md#staffing).

---

## 1. Operational Objective
The organization MUST be able to staff roles with `Agent`s running on heterogeneous qualified models, CLI/HTTP adapters, and `SandboxRuntime` backends while retaining unambiguous audit attribution linking every decision, commit, and tool receipt to a specific pinned execution profile.

## 2. Normative Outcome
- Hiring workflows select a valid, immutable execution profile prior to minting an `Agent` principal. Multiple distinct `Agent`s MAY share identical profile definitions without collapsing identities.
- Resuming or restarting shifts on the identical pinned profile preserves the original `Agent`; modifying adapter, provider, model revision, or `SandboxRuntime` backend MUST create a distinct profile and distinct `Agent` identity.
- All non-secret instance defaults (`sandbox.runtime`, `sandbox.image`, `sandbox.policy`, `runtime_defaults`) derive externally from `<SOURDOUGH_DATA_DIR>/config.json` (`RuntimeConfig`, [SPEC.md §7](../../../SPEC.md#7-runtimeconfig-sourdough_data_dirconfigjson-specification)).

## 3. Non-Authority & Boundary Constraints
- Composing a valid execution profile confers zero hiring authorization, zero `Grant`s, zero budget reservations, and zero proof of live runtime availability.
- Execution profiles MUST NEVER embed raw provider credentials; secrets resolve strictly through Plane 1 `SecretStore` references (`SecretRef`).

## 4. Scoped Change Specifications
- [Compose an Immutable Execution Profile](compose/spec.md)
