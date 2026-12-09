# Product Overview

Sourdough is an industry-neutral operating system for autonomous, AI-staffed companies (`1 Instance = 1 Company = 1 Repo`).

## Purpose

Running AI agents as an actual organization—not a collection of isolated chat sessions—requires institutional machinery that survives process restarts, enforces authority mathematically, isolates untrusted compute, accounts for every dollar spent, and compounds operational knowledge across shifts. Sourdough provides that operating system so a human **Board** can establish mission and hard guardrails once while persistent AI **Employees** execute, verify, and coordinate 24/7 with every client window closed.

## Operating Hypothesis & Proof Hierarchy

Organizing an autonomous company around AI employees is a falsifiable engineering hypothesis, not an assumed property of foundation models. Sourdough evaluates operational claims across four distinct proof tiers—none of which substitutes for another:

| Tier | Question Answered | Authoritative Oracle |
|---|---|---|
| **1. Kernel Correctness** | Do policy boundaries, fencing tokens, ledger conservation, and outbox idempotency hold under concurrency and crashes? | Deterministic `$0` unit, Port contract, and `Hypothesis` state-machine suites (`tests/`). |
| **2. End-to-End Platform Containment** | Can an unattended company schedule shifts, isolate Plane 2 compute, verify Git branches in Plane 1, and enforce connector operating boundaries with zero backdoors? | Zero-import black-box offline `evals/` running real `sourdough-server` against loopback twins. |
| **3. Autonomous Organization Execution** | Do real foundation models collaborate across roles, honor Separation of Duties, respect budget ceilings, and recover cleanly from failures? | Bounded live-model `evals/` graded strictly on persisted DB, Git, and external receipts. |
| **4. Sustained Business Outcome** | Does an autonomous company generate verifiable net value above its total compute and operational cost over time? | Corporate double-entry General Ledger, post-completion `WorkOutcome` records, and effectiveness metrics. |

## Core Design Guarantees

1. **Unattended Institutional Continuity:** All authoritative state, authorization, scheduling, and recovery live in a headless Single-Writer Control Plane (**Plane 1**). Optional browser or desktop UIs are never a runtime dependency.
2. **Domain Neutrality First:** Core Company OS tables, actions, and workflows operate identically across software engineering, research, operations, content, finance, or external execution workloads with zero industry-specific schemas inside Core. External systems attach exclusively through typed, zero-secret connector contracts (`external/`).
3. **Fail-Closed Containment:** Untrusted employee code, scripts, and coding harnesses run inside kernel-isolated **Plane 2** sandboxes with default-deny egress allowing strictly one destination (Plane 1 `:8000`), zero host mounts, and zero upstream credentials.
4. **Durable Custody Independent of Compute:** Containers are ephemeral and models evolve; institutional truth persists cleanly across three non-overlapping stores (`StateStore`, single Git `/repo`, and Plane 1 `AgentStateDir`).
5. **Evidence Over Assertion:** Model prose and process exit code `0` never constitute completion. Transitions require verifiable database records, Git commits, Plane 1 verification receipts, or reconciled external receipts.

## Related Pages

- [Company Model](company-model.md) — Actors, Charter, Separation of Duties, and Day-0 founding.
- [Platform Architecture](../platform/architecture.md) — Three Planes, 5 Pluggable Ports, and the 5-Layer Company Factory control loop.
- [Proposed RFCs](../engineering/rfcs/README.md) — Active proposals evolving Sourdough toward full Company Readiness, Effectiveness v2, Qualitative Signals, and Composable Connectors.
