# A4 · Agent Configuration

Document Class: **Normative Subsystem Index (v2)** · [System Specification (`SPEC.md`)](../../../SPEC.md) · [Documentation Index](../../../README.md#system-hierarchy) · [Glossary](../../../glossary.md)

**Authoritative Scope:** Defines immutable `Agent` execution profile composition and validation (`adapter`, `provider`, `model`, `SandboxRuntime` policy reference). Configuration MUST NOT register adapters, mint company principals, authorize budgets, or launch shifts. Adding catalog options MUST NOT retroactively alter existing `Agent` bindings.

### [Configure a New Agent](intent.md)

- [compose](compose/spec.md) — Compose a deterministic, immutable execution profile pinned to an explicit adapter, provider, model revision, and kernel-isolated `SandboxRuntime` backend; fail closed on unresolved aliases or unqualified runtimes.
