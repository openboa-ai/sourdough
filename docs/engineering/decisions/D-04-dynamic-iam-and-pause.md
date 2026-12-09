# D-04: Dynamic Policy Engine, Non-Escalating Delegation & External Operational Pause

- **Status:** Active
- **Owning Page:** [Governance & Policy](../../security/governance-and-policy.md)

## Context & Forces
Autonomous organizations evolve their roles, teams, and temporary permissions at runtime, yet must never permit a compromised or mistaken executive agent to grant privileges exceeding its own authority or bypass an incident kill switch.

## Chosen Boundary
1. **Dynamic Policy Engine (Zero Hardcoded Role Enums):** Pure 6-step monotonic lattice (`deny > require_approval > allow > default_deny`, `company/governance/policy.py`) intersecting company guardrails (`denied_actions`, `external_effect_policy` over OS-owned connector `effect_class`), explicit denies, `Permissions Boundary` ceilings, standing/time-bounded `grant` bindings with ABAC predicates (`effect_class`, `ledger_authority`, `is_self`), and single-use `approval_requests` receipts bound to `(actor_id, action, resource, args_hash)`.
2. **Mathematical Non-Escalation & Dual-Control Approvals (`company/governance/policy.py`, `approvals.py`):** Every delegated statement MUST be a proven subset of the delegator's effective allowed authority (a delegator holding `require_approval` cannot delegate unconditional `allow`); Board policies are immutable to non-Board actors; self-approval is denied (`403`); local secret-free Core actions (`config.stage_patch`, `agent.hire`, `policy.upsert`) execute atomically under CAS on approval while external connector approvals store `payload_json=NULL` and wake the requester without blocking Board HTTP.
3. **Two-Direction Managed Controls & Testable Policies:** Top-Down Hard Controls are strictly non-weakening while Bottom-Up Operating Defaults clamp cleanly; `/repo/.sourdough/policies/*.json` inline assertions are enforced by `pre-receive`.
4. **External `Operational Pause` (`company/governance/pause.py`):** Stored outside IAM in `<data_dir>/state/pause_state.json`, revoking in-memory `ShiftToken`s in `0ms` and failing closed (`503`) across actions, LLM proxy, Git proxy, and webhooks.

## Rejected Alternatives
- **Hardcoded Role Enums (`CEO`, `CFO`, `Engineer`):** Couples Core OS to a fixed organizational chart and blocks arbitrary company topologies.
- **External Policy Sidecar (e.g., OPA/Rego):** Adds network latency, deployment complexity, and policy-language overhead disproportionate to a concise formally tested pure Python evaluator.
- **Storing Kill Switch Flags in IAM Policy Tables:** Makes emergency containment vulnerable to DB write contention or accidental policy overwrites.

## Accepted Trade-Offs
- Policy rules are expressed in structured JSON statements with ABAC predicates and inline `pre-receive` assertions rather than a Turing-complete policy language.

## Reconsideration Trigger
Cross-company multi-tenant federation requiring external enterprise policy decision points (PDPs).
