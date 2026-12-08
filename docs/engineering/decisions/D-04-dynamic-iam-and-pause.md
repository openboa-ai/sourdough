# D-04: Dynamic Policy Engine, Non-Escalating Delegation & External Operational Pause

- **Status:** Active
- **Owning Page:** [Governance & Policy](../../security/governance-and-policy.md)

## Context & Forces
Autonomous organizations evolve their roles, teams, and temporary permissions at runtime, yet must never permit a compromised or mistaken executive agent to grant privileges exceeding its own authority or bypass an incident kill switch.

## Chosen Boundary
1. **Dynamic Policy Engine (Zero Hardcoded Role Enums):** Pure 5-step evaluator (`company/governance/policy.py`) intersecting company guardrails (`denied_actions`, `allow_live_connectors`), explicit denies, `Permissions Boundary` ceilings, and standing/time-bounded `grant` bindings with ABAC predicates (`env`, `is_self`).
2. **Mathematical Non-Escalation (`company/governance/policy.py`):** Every delegated statement MUST be a proven subset of the delegator's effective allowed authority; Board policies are immutable to non-Board actors.
3. **External `Operational Pause` (`company/governance/pause.py`):** Stored outside IAM in `<data_dir>/state/pause_state.json`, revoking in-memory `ShiftToken`s in `0ms` and failing closed (`503`) across actions, LLM proxy, Git proxy, and webhooks.

## Rejected Alternatives
- **Hardcoded Role Enums (`CEO`, `CFO`, `Engineer`):** Couples Core OS to a fixed organizational chart and blocks arbitrary company topologies.
- **External Policy Sidecar (e.g., OPA/Rego):** Adds network latency, deployment complexity, and policy-language overhead disproportionate to a ~300-LOC formally tested pure Python evaluator.
- **Storing Kill Switch Flags in IAM Policy Tables:** Makes emergency containment vulnerable to DB write contention or accidental policy overwrites.

## Accepted Trade-Offs
- Policy rules are expressed in structured JSON statements rather than a Turing-complete policy language (planned expansion to 6-step `require_approval` lattice in [RFC 04](../rfcs/04-validation-governance-readiness-and-signals.md)).

## Reconsideration Trigger
Cross-company multi-tenant federation requiring external enterprise policy decision points (PDPs).
