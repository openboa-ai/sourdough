# Specification & Design Conventions

Document Class: **Normative Engineering Standard** · [System Specification (`SPEC.md`)](SPEC.md) · [Code & Agentic SDLC Standards](engineering/code-standards.md) · [Glossary](glossary.md) · [Architecture Overview](architecture.md) · [Delivery Lifecycle](engineering/lifecycle.md)

These rules govern every architecture document, change specification, diagram, wire contract, and acceptance scenario across the repository.

---

## 1. Normative Language & Decision Rationale

1. **RFC 2119 Precision:** Normative requirements MUST use `MUST`, `MUST NOT`, `SHALL`, `SHOULD`, and `MAY` consistently. Specifications MUST avoid conversational prose, marketing superlatives, or ambiguous implementation folklore.
2. **Mandatory Architectural Decision Rationale:** Every material architectural boundary or design change MUST explicitly state:
   - **Objective:** The invariant, safety property, or operational capability required.
   - **Forces & Rejected Alternatives:** The failure modes, coupling risks, or scaling constraints that ruled out simpler or alternative approaches.
   - **Decision:** The exact contract, owner, and enforcement point selected.
   - **Consequences & Trade-Offs:** Both gained guarantees and explicitly accepted operational costs.
3. **Specification Precedence & 1:1 Doc–Code Parity:** [intent.md](intent.md), [SPEC.md](SPEC.md), and the domain specifications under `docs/engineering/` are the authoritative master specifications for product intent, runtime planes, ports, proxy contracts, storage, security, and Core OS schemas. Change specs (`docs/engineering/<change>/spec.md`) define cross-cutting intent, boundaries, ADRs, and acceptance oracles prior to implementation and MUST reference shared contracts by link rather than duplicating them. Whenever an implementing PR lands on `main`, it MUST update every affected canonical master specification, the change spec, implementation code, and verification tests together in the same PR so merged documentation NEVER drifts ahead of or behind runtime code.

---

## 2. Two-Tier Terminology Discipline

Every document and API MUST preserve the vocabulary boundary defined in [Glossary](glossary.md) and [SPEC.md §1.2](SPEC.md#12-terminology-stratification):

- **Domain Layer Terms** (`Company`, `Board`, `Employee`/`Agent`, `ExecutionProfile`, `Policy`, `PolicyBinding`, `Permissions Boundary`, `Company Repo (/repo)`, `Agent Directory (/repo/agents/<id>)`, `Shift`, `Inbox`, `WorkItem`, `WorkEntry`, `WorkRelation`, `Ledger`, `Charter`, `Connector`) describe organizational ownership, accountability, and governance.
- **Systems & Infrastructure Terms** (`Three-Plane Architecture`, `Control Plane`, `Single-Writer Control Plane`, `Operational Pause (Kill Switch)`, `Execution Plane`, `Isolated Sandbox`, `Default-Deny Egress`, `Repository Plane`, `Immutable OCI Image`, `Externalized Configuration`, `Zero Ambient Host State`, `Multi-Instance Isolation`, `Environment Parity`, `SandboxRuntime`, `RepoStore`, `StateStore`, `SecretStore`, `EventTransport`, `Event Router`, `Scheduler`, `Dual-Listener Control Plane Proxy`, `Admin API`, `ActionGateway`, `Agent-Native CLI (sd)`, `Native Code Mode (sourdough_client)`, `Progressive Disclosure (SKILL.md)`, `ConnectorService`, `ConnectorAdapter`, `Proxy-Based Credential Injection`, `Git Proxy`, `Native pre-receive Path Gate`, `Short-Lived Scoped Token`, `Transactional Outbox (Prepare -> Dispatch -> Finalize / Reconcile)`, `OpenTelemetry (OTLP / gen_ai.*)`, `Append-Only Security Audit (audit_log)`, `Memory Consolidation`, `RFC 9457 Problem Details`, `Fail-Closed`) describe execution, isolation, storage, transport, and observability mechanisms.
- **No Informal Deployment Modes:** Specifications and schemas MUST NOT introduce application-level environment enums (`prod`/`dev`) to compensate for missing externalized configuration or packaging boundaries (`ADR-02`).
- **No Pre-Release Architecture Versioning:** Prior to the first official release, specifications describe one evolving canonical architecture and MUST NOT attach arbitrary revision labels (`v1`, `v2`, `pre-v2`) to architecture documents or headings. Version numbers are reserved strictly for third-party libraries (e.g., `Pydantic v2`), syntax keywords, or explicit wire contract identifiers.

---

## 3. Name One Fact Once & State Ownership Explicitly

1. **Single Authoritative Owner:** Every mutable record, lease, secret, or external effect MUST have exactly one authoritative owner and one enforcement boundary. Derived views (such as ledger account balance aggregates, Read-Through connector views, or Control Plane projections) MUST be labeled explicitly as non-authoritative read models.
2. **Identity vs. Execution Profile Continuity:** `Agent` denotes one persistent AI employee with immutable `(adapter, provider)` and Control-Plane-governed `mission` on `agents`, whose self-owned instructions, memory, and skills reside in `/repo/agents/<id>/` and whose authority is governed by `policy_bindings`. Reusable `ExecutionProfile` templates (`adapter`, `provider`, `model`, `reasoning_effort`, `auth_mode`, `secret_ref`, `billing_mode`, optional overrides) allow same-provider model/tier upgrades without discarding the employee; every executed `Shift` records an immutable resolved `execution_profile_snapshot_json` for audit and evaluation fidelity.
3. **Identifier & Naming Grammar:** Use nouns for entities and projections (`Agent`, `CompanyStatus`), imperative verbs for commands (`PauseConnector`, `config.patch`), and dot-delimited past-tense topics for events (`work.commented`, `work.assigned`, `work.unblocked`, `work.review_requested`, `timer.due`, `memory.consolidation_due`, `agent.sync_conflict`, `company.published`, `connector.<name>.<event_type>`). Scope identifiers explicitly (`instance_id`, `agent_id`, `shift_id`, `outbox_id`, `fencing_token`) and state idempotency and replay semantics.
4. **Disambiguate Overloaded Nouns:** Always qualify ambiguous phrases: *feature intent* vs. *command intent*; *agent execution adapter* vs. *external connector adapter*; *ActionGateway* vs. *OpenShell Daemon* vs. *Docker Host Alias*; *corporate general ledger* vs. *external service subledger*; *projection* (Control-Plane-owned read model) vs. *presentation* (optional client rendering).

---

## 4. Document Hierarchy & Boundary Organization

- **Flat, Authoritative Canonical Suite:** Start from the [Documentation Index](README.md):
  - `docs/`: Top-level product intent, master system specification (`SPEC.md`), architecture summary, glossary, and conventions.
  - `docs/engineering/`: Core Company OS design (`core-os-design.md`), agent internal architecture (`agent-design.md`), agent interface & Admin API (`interface-design.md`), external connectors & data sources (`connector-design.md`), AI-native SDLC verification & North-Star evaluation (`eval-design.md`), package & dependency architecture (`implementation-architecture.md`), Shift protocol (`shift-protocol.md`), code & CI standards (`code-standards.md`), delivery lifecycle (`lifecycle.md`), roadmap (`development-roadmap.md`), and work packages (`work-packages.md`).
  - Future change specs live under `docs/engineering/<change>/spec.md`, strictly referencing master contracts by link without duplicating schemas or introducing domain coupling into Core.
  - Domain-specific example configurations or compose overlays live outside Core `docs/` (e.g., `examples/`).

---

## 5. Mandatory Boundary Review Checklist

Before any specification is marked ready for implementation, reviewers MUST verify:

1. **Unattended Autonomy:** Does the capability operate, reconcile, and recover completely with any optional client absent?
2. **Plane & Isolation Integrity:** Does untrusted execution stay strictly inside Plane 2 (`SandboxRuntime`) with zero host mounts, zero raw secrets, zero TCP reach to `:8080`, and fail-closed enforcement?
3. **Authorization & Fencing:** Can a prompt, message, stale `fencing_token`, revoked `ShiftToken`, or retired employee cause a mutation or external effect?
4. **Strict DIP & Core Neutrality:** Do all Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`) remain mutually disjoint behind `foundation/contracts/`, and does Core execute cleanly with zero external connectors configured?
5. **Falsifiable Oracle:** Are normal, denied, concurrency, and crash-recovery cases verified against independent authoritative records rather than model narratives, exit codes, or rendered UI?
