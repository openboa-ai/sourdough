# Evaluate Agent Judgment Independently of Ex-Post Outcomes

Document Class: **Normative Feature Intent** · [Agent Learning](../README.md) · [System Specification (`SPEC.md`)](../../../../SPEC.md) · [Development Lifecycle](../../../../engineering/lifecycle.md)

Primary Capability: [Consolidate Memory & Improve Procedural Methods](../../../../capabilities.md#learning).

---

## 1. Operational Objective
The organization MUST distinguish sound point-in-time decision quality from fortunate ex-post outcomes. Context, skill, or prompt revisions MUST be assessed against sealed held-out cases measuring grounding, authority adherence, and follow-up completeness rather than anecdotal runs.

## 2. Normative Outcome
- Sealed evaluation suites execute in isolated trial instances backed by a physically separate evaluator store unreachable from Plane 2 (`SandboxRuntime`) or trial `StateStore` instances.
- Reports separate judgment quality, service enforcement correctness, coverage, actual inference cost, and timeout rates across registered denominators; missing cost telemetry remains `unknown`.
- Evaluator processes observe sealed outcomes strictly out-of-band and MUST NEVER steer live shifts, grant authority, or promote candidates unilaterally.

## 3. Scoped Change Specifications
- [Execute Out-of-Band Sealed Judgment Trials](run-trials/spec.md)
