# System & Software Design Principles

*Universal Principles for Building Simple, Enduring, Composable Systems in an AI-Native SDLC*

> These principles translate a first-principles mental model into timeless system architecture and software design laws applicable across **any programming language, platform, or domain**. Concrete language conventions, toolchains, and automated checks derive from this document downstream without contradicting it.

---

## Premise: Tight Rails, High Creative Freedom

Robustness and velocity are not opposing forces. Systems diverge, rot, or stall from the same two root failures—operating continuously from macro architecture down to individual functions:

1. **Accidental Entanglement:** Braiding independent axes of change, authority, state, or failure together so modifying one part unpredictably breaks another.
2. **Implicit, Unbounded Assumptions:** Leaving truth ownership, trust boundaries, resource limits, or failure recovery unspoken in prose or hidden inside untested fallback paths.

In an **AI-Native SDLC**, where humans and autonomous agents build and evolve software across many discrete sessions, quality control cannot rely on tribal memory or suffocating bureaucracy. Arbitrary quotas and dogmatic boilerplate choke speed and creativity while fracturing cohesive code. Instead, enduring systems **lock a small set of load-bearing invariants tightly**—and verify them mechanically—while leaving **wide creative freedom inside cleanly bounded, cohesive, replaceable modules**.

---

## Eight Universal Design Principles

### 1. Conceptual Integrity, Minimal Core & General Primitives
- Protect **one coherent mental model** across the entire system; a unified, predictable design always outperforms a pile of incompatible good ideas. Eliminate accidental complexity until designs are *so simple there are obviously no deficiencies*—clarity always beats cleverness.
- Favor **a small core of general, composable primitives** over sprawling, prescriptive workflows, redundant modes, or hand-coded heuristics. Separate mechanism from policy so the core stays domain-independent.
- Expose narrow, timeless attachment seams **above** (so any surface, channel, or higher service attaches without polluting the core) and **beneath** (so any implementation, storage engine, or external capability swaps cleanly behind a substitutable behavioral contract).
- At the module level, build **deep modules**: hide heavy implementation decisions behind small, obvious interfaces and pull unavoidable complexity downward rather than leaking choreography onto callers. Introduce an abstraction strictly when a genuine axis of substitution or volatility exists—never wrap single-use internals in speculative indirection, and never optimize before measuring a real bottleneck.

### 2. Data Dominates: One Truth, Valid by Construction
- **Get the data model and state contracts right first**—clear data structures and state machines make algorithms and control flow self-evident, whereas crooked data shapes breed endless defensive patches. Prefer **immutable append-only facts** and computed projections over tangled in-place shared mutation.
- Every persistent fact has **exactly one authoritative System of Record**—never dual masters. Caches, search indexes, read projections, and transient working views are strictly derived and disposable, with explicit freshness bounds. Borrow mature, floor-level infrastructure wherever it already owns a truth cleanly; invest custom engineering only where the gap justifies it.
- Enforce semantic correctness at the authoritative endpoint that owns the state. At every system and module boundary, **parse untrusted raw input once** into invariant-carrying domain representations rather than scattering repetitive validation checks inside the core. Structure types, schemas, and interfaces so **illegal states cannot be represented**—encoding constraints directly into structure rather than comments or prose.

### 3. Separate Orthogonal Axes & Own Every Write
- Never conflate concerns that evolve at different speeds, fail for different reasons, or carry different authority—control versus execution, durable truth versus disposable compute, active working state versus background distillation, slow institutional foundations versus fast-expiring outer layers.
- Isolate non-trivial decisions, state transitions, and calculations in **pure, deterministic, acyclic cores** that accept explicit inputs (including injected time and randomness) and perform zero hidden I/O. Push network, storage, process, and rendering side effects to thin, replaceable outer shells. Where measured latency or frame-rate budgets demand localized mutation, encapsulate it completely inside a deep module behind a value-level contract.
- Keep module dependency graphs strictly **acyclic** and data flow explicit—zero hidden globals, zero import-time side effects, zero action-at-a-distance.
- **Maintain clear single-owner write authority** over shared mutable state. Actions carry implicit assumptions; never let uncoordinated parallel actors mutate the same shared truth concurrently. Run parallelism strictly across read-only work or isolated execution branches and boundaries.

### 4. Zero-Trust Boundaries & Structural Containment
- Model every crossing between trust domains—tenants, untrusted inputs, untrusted execution environments, external networks—as an explicit control loop carrying **zero implicit authority** and **zero raw credentials**.
- **Break toxic capability combinations structurally:** never place untrusted external input, sensitive data or secrets, and unrestricted external egress inside one unmediated execution boundary, and never allow untrusted data to steer privileged control flow or mutate authoritative state directly. Enforce authentication, least-privilege capability bounds, provenance/isolation barriers, and instant revocation deterministically at the owning control boundary—accounting for omitted, delayed, reordered, and stale control signals.
- Centralize every security, authorization, and state-conservation invariant in **one canonical owner** and **fail closed** on any violation—never silently clamping inputs or substituting permissive defaults. Reserve error-eliminating total semantics strictly for genuinely benign operational edges, and keep security ceremony out of pure internal helpers already inside one verified trust boundary.

### 5. Built for Failure, Concurrency, Load, and Limits
- Scale distributed rigor proportionally to concurrency, network exposure, and irreversibility. Wherever state crosses asynchronous, concurrent, or external boundaries, delay is indistinguishable from failure: guard non-idempotent side effects with explicit idempotency contracts, fence exclusive ownership monotonically against stale actors, declare fail-closed partition behavior, and resolve uncertain external outcomes by **querying authoritative external state first**—never blind-retrying an ambiguous mutation.
- Physically isolate failure domains to bound blast radius, unify normal startup with crash recovery into **one continuously exercised idempotent convergence path (`start == recover`)**, and avoid untested failure-only fallback paths or failure-time control-plane dependencies that trigger cascading collapse under real outages.
- Under saturation, apply **backpressure, priority load shedding, and multi-tenant fairness** so one runaway workload never starves critical paths or neighboring tenants. Eliminate wasteful idle polling and unbounded background work; spend active compute proportionally to real signals and demand.
- At every level of code, enforce **explicit, named upper bounds** on every loop, recursion, query, queue, batch, buffer, timeout, retry, and resource budget. Use exact numeric representations for money and precise quantities (never approximate floats), check write and read invariants symmetrically, and separate recoverable operational errors from fatal invariant violations in types.

### 6. Finite Attention & Dual Legibility
- Treat **human and AI-agent attention** as a scarce physical resource alongside compute, memory, and bandwidth. Scattered indirection, sprawling documentation, bloated payloads, and cryptic APIs degrade reliability just like memory leaks.
- Design repositories, specifications, modules, and interfaces for immediate **local comprehension by both humans and autonomous agents**:
  - Provide compact navigation maps with **progressive disclosure** rather than monolithic manuals.
  - Separate high-signal structure from bulk data and noisy history—keeping active working sets small, bounding responses, and offloading raw bulk payloads out of the hot path.
  - Keep co-changing feature logic locally legible with domain-aligned, unambiguous naming, focused functions, bounded cohesive modules (blocking runaway God-files without shattering cohesive invariants), and small reviewable change batches.
  - Make every error **structured, bounded, and actionable** so callers can diagnose root cause and recover cleanly without guessing.

### 7. Independent Verification, Causal Observability & Radical Honesty
- **Define objective success criteria before building**, and verify behavior independently across **stable public boundaries** (normal, denied, concurrent, failure, and recovery paths)—never trusting builder self-reports, exit code zero alone, or brittle mocks of private internals.
- For high-consequence concurrent, crash-recoverable, financial, or multi-phase state machines, verify the abstract protocol and explicit fault model mechanically **before implementation**—keeping invariants and fault models independent of the transitions under test, requiring full action coverage and deliberate negative-mutant failure checks, and anchoring production code to the verified model via model-based tests or trace conformance.
- Wherever probabilistic or non-deterministic components exist, separate fast, offline, 100%-reproducible **deterministic regression verification** from multi-trial **capability evaluation** inspecting both execution traces and final real-world outcomes. On high-stakes deliverables, isolate creators from verifiers so self-grading and test-weakening cannot pass.
- Shift architectural enforcement left into **automated mechanical checks** (dependency direction, type contracts, boundary fitness) so structural rules cannot silently decay in prose.
- Build end-to-end **causal traceability and deterministic reproducibility** from Day 0 (protecting privacy), and practice **radical honesty**: expose missing, partial, or uncertain reality plainly—never fabricating reassuring zeros, silently truncating bounded queries, weakening assertions, or swallowing broad exceptions.

### 8. Two Clocks of Time: Durable Evolution & Sacrificial Speed
- Govern change on **two distinct clocks**:
  - **Slow durable commitments** (persisted schemas, append-only logs, public APIs, shared design tokens, wire protocols) assume every observable behavior will eventually become a dependency. Evolve them **additively and reversibly** (expand, migrate, switch, contract) with explicit deprecation and rollback handles so active consumers never break.
  - **Fast volatile layers** (feature flows, outer views, adapters, temporary scaffolding) stay **local, concrete, and easy to delete or replace**—preferring a small amount of local clarity over locking into a wrong shared abstraction, and shrinking scaffolding cleanly whenever underlying capabilities leap.
- Keep durable truth outside transient conversations for lossless continuity, maintain **same-change parity** across intent, specifications, implementation, and boundary tests so truth never drifts across sessions, and **automate recurring processes or remediation strictly last**, after real operational evidence proves the pattern endures.

---

## When Forces Collide

1. **Safety and Truth before Convenience:** Never weaken an authority boundary, introduce dual-master state, swallow errors, or fabricate zeros for speed or surface polish.
2. **Simplicity and Deletability before Speculative Generality:** Prefer concrete, clear, replaceable code over premature frameworks; introduce an abstraction only where a real substitution or volatility axis exists.
3. **Orthogonal Separation versus Functional Cohesion:** Split distinct authorities and rates of change so no single file or PR swallows an entire subsystem; keep parts of one cohesive invariant together inside one deep module rather than shattering it into shallow pass-through shards.
4. **Proportionality to Blast Radius:** Scale isolation, fencing, idempotency, compatibility ceremony, and verification investment monotonically with irreversibility, concurrency, and risk—never importing distributed or enterprise ceremony into domains lacking those hazards.

---

## What We Refuse

- **Dual-master truth** or mutating derived caches, indexes, or projections as authoritative state.
- **Implicit trust across boundaries**, raw secrets in untrusted execution, or security enforced only by prose instructions or UI hiding.
- **Blind retries of uncertain external mutations**, untested disaster-only fallback paths, or unbounded loops, queries, queues, and retries.
- **Dishonest failure handling:** swallowing broad exceptions, silent truncation without partial-coverage indicators, or coercing missing values to `0`.
- **Speculative `N=1` abstractions**, premature performance hacks before measurement, shallow pass-through sharding, **or runaway God-files and monolithic PR batches** that overwhelm human and agent review.
- **Tautological verification:** tests coupled to mocked private internals, weakening tests or models (such as dropping fault transitions or writing vacuous invariants) to turn broken code green, or accepting self-attestation in place of boundary proof.
- **Specification and code drift:** letting documentation, contracts, implementation, and verification diverge across turns.

---

## Scope Boundary

This document remains strictly language-, vendor-, and project-agnostic. Downstream executable language configurations, architectural fitness guards, and verification suites specialize these principles monotonically into mechanically verifiable gates without contradicting any law declared here.
