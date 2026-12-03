# Specification & Design Conventions

Document Class: **Normative Engineering Standard** · [System Specification (`SPEC.md`)](SPEC.md) · [Code & Agentic SDLC Standards](engineering/code-standards.md) · [Glossary](glossary.md) · [Architecture Overview](architecture.md) · [Development Lifecycle](engineering/lifecycle.md)

These rules govern every architecture document, feature intent, change specification, diagram, wire contract, and acceptance scenario across the repository.

---

## 1. Normative Language & Decision Rationale

1. **RFC 2119 Precision:** Normative requirements MUST use `MUST`, `MUST NOT`, `SHALL`, `SHOULD`, and `MAY` consistently. Specifications MUST avoid conversational prose, marketing superlatives, or ambiguous implementation folklore.
2. **Mandatory Architectural Decision Rationale:** Every material architectural boundary or design change MUST explicitly state:
   - **Objective:** The invariant, safety property, or operational capability required.
   - **Forces & Rejected Alternatives:** The failure modes, coupling risks, or scaling constraints that ruled out simpler or alternative approaches.
   - **Decision:** The exact contract, owner, and enforcement point selected.
   - **Consequences & Trade-Offs:** Both gained guarantees and explicitly accepted operational costs.
3. **Specification Precedence:** [SPEC.md](SPEC.md) is the authoritative master specification for runtime planes, infrastructure ports, packaging, storage, security, and recovery. Subsystem specs MUST reference shared contracts by link rather than duplicating or contradicting them.

---

## 2. Two-Tier Terminology Discipline

Every document and API MUST preserve the vocabulary boundary defined in [Glossary](glossary.md) and [SPEC.md §1.2](SPEC.md#12-terminology-stratification):

- **Domain Layer Terms** (`Company`, `Board`, `Employee`/`Agent`, `ExecutionProfile`, `Policy`, `PolicyBinding`, `Permissions Boundary`, `Agent Repo (/agent)`, `Company Repo (/company)`, `Shift`, `Inbox`, `Channel`, `Message`, `WorkItem`, `Ledger`, `Charter`, `Connector`) describe organizational ownership, accountability, and governance.
- **Systems & Infrastructure Terms** (`Three-Plane Architecture`, `Control Plane`, `Single-Writer Control Plane`, `Operational Pause (Kill Switch)`, `Execution Plane`, `Isolated Sandbox`, `Default-Deny Egress`, `Repository Plane`, `Immutable OCI Image`, `Externalized Configuration`, `Zero Ambient Host State`, `Multi-Instance Isolation`, `Environment Parity`, `SandboxRuntime`, `RepoStore`, `StateStore`, `SecretStore`, `EventTransport`, `Event Router`, `Scheduler`, `Control Plane Proxy`, `ActionGateway`, `ConnectorService`, `ConnectorAdapter`, `Proxy-Based Credential Injection`, `Git Proxy`, `Harness-Managed Git Sync`, `Short-Lived Scoped Token`, `On-Demand Tool Discovery`, `Programmatic Tool Calling (Code Mode)`, `Transactional Outbox (Prepare -> Dispatch -> Finalize / Reconcile)`, `OpenTelemetry (OTLP / gen_ai.*)`, `Append-Only Security Audit (audit_log)`, `Fail-Closed`) describe execution, isolation, storage, transport, and observability mechanisms.
- **No Informal Deployment Modes:** Specifications and schemas MUST NOT introduce application-level environment enums (`prod`/`dev`) to compensate for missing externalized configuration or packaging boundaries (`ADR-02`).
- **No Pre-Release Architecture Versioning:** Prior to the first official release, specifications describe one evolving canonical architecture and MUST NOT attach arbitrary revision labels (`v1`, `v2`, `pre-v2`) to architecture documents or headings. Version numbers are reserved strictly for third-party libraries (e.g., `Pydantic v2`), syntax keywords, or explicit wire contract identifiers.

---

## 3. Name One Fact Once & State Ownership Explicitly

1. **Single Authoritative Owner:** Every mutable record, lease, secret, or external effect MUST have exactly one authoritative owner and one enforcement boundary. Derived views (such as ledger account balance aggregates, Read-Through connector views, or Control Plane projections) MUST be labeled explicitly as non-authoritative read models.
2. **Identity vs. Execution Profile Continuity:** `Agent` denotes one persistent AI employee whose identity, purpose, KPI, memory, and skills reside in `/agent` and whose authority is governed by `policy_bindings`. Reusable `ExecutionProfile` templates (`adapter`, `provider`, `model`, `reasoning_effort`, `sandbox_image`) are decoupled from employee identity so models or runtimes can be upgraded without discarding the employee; every executed `Shift` records an immutable resolved `execution_profile_snapshot_json` for audit and evaluation fidelity.
3. **Identifier & Naming Grammar:** Use nouns for entities and projections (`Agent`, `WorkTimeline`), imperative verbs for commands (`SuspendNewRisk`, `config.patch`), and dot-delimited past-tense topics for events (`message.posted`, `work.assigned`, `work.unblocked`, `work.review_requested`, `timer.due`, `agent.sync_conflict`, `company.published`, `connector.<name>.<event_type>`). Scope identifiers explicitly (`instance_id`, `agent_id`, `shift_id`, `outbox_id`, `fencing_token`) and state idempotency and replay semantics.
4. **Disambiguate Overloaded Nouns:** Always qualify ambiguous phrases: *feature intent* vs. *order intent*; *runtime adapter* vs. *external connector adapter*; *corporate general ledger* vs. *domain subledger*; *projection* (Control-Plane-owned read model) vs. *presentation* (optional client rendering).

---

## 4. Document Hierarchy & Boundary Organization

- **Organize by Ownership, Not Technology:** Start from the [Documentation Index](README.md).
  - `docs/company/systems/`: Core Company OS capabilities (industry-neutral).
  - `docs/company/profiles/quant/`: Opt-in quantitative trading company profile (charter templates, skills, evaluation trials, and standalone external execution connector guidance). Base Core Company OS specs MUST NOT depend on any trading account, instrument, or order schema.
  - `docs/employee/agent/`: Employee execution, configuration, `/agent` custody, harness protocol, and learning specifications.
  - `docs/client/`: Optional decoupled Board Client specifications. No Control Plane service, projection producer, or recovery workflow MAY depend on client code or UI state.
  - `docs/acceptance/`: Cross-domain falsifiable qualification scenarios.
  - `docs/engineering/`: Implementation architecture, roadmaps, work packages, lifecycle controls, and immutable historical change records (`flow-*/spec.md`).
- **One Intent per Feature, One Spec per Change:** Place feature intent at `<capability>/<feature>/intent.md` and reviewable change specs at `<feature>/<change>/spec.md`. Share upstream contracts by link under **Input contracts** (prerequisites only; never list downstream consumers as prerequisites).
- **Views Are Lenses, Not Second Owners:** [Architecture Views](views.md) and [Capabilities](capabilities.md) index and cross-reference owning specifications without forking requirements.

---

## 5. Mandatory Boundary Review Checklist

Before any specification is marked ready for implementation, reviewers MUST verify:

1. **Unattended Autonomy:** Does the capability operate, reconcile, and recover completely with the optional Board Client absent?
2. **Plane & Isolation Integrity:** Does untrusted execution stay strictly inside Plane 2 (`SandboxRuntime`) with zero host mounts, zero raw secrets, and fail-closed enforcement?
3. **Authorization & Fencing:** Can a prompt, message, stale `fencing_token`, revoked `ShiftToken`, or retired employee cause a mutation or external effect?
4. **Core Neutrality:** Does the Core Company OS path execute cleanly with zero external connectors or business-domain profiles configured?
5. **Falsifiable Oracle:** Are normal, denied, concurrency, and crash-recovery cases verified against independent authoritative records rather than model narratives, exit codes, or rendered UI?
