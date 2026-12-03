# Working on Sourdough (Navigation Map)

Write all repository documentation and code in English. Use the [Glossary](docs/glossary.md) for domain and systems terms. No development plugin is required.

## Authoritative Entry Points

1. **Product Intent:** [docs/intent.md](docs/intent.md) — Industry-neutral mission, institutional custody vs. employee execution, and 4-tier falsifiable proof hierarchy.
2. **System Architecture & Ports:** [docs/SPEC.md](docs/SPEC.md) — Three-Plane architecture (`Control Plane`, `Execution Plane`, `Repository Plane`), `ADR-01`..`ADR-21`, **5 Pluggable Ports + 1 Dual-Listener Control Plane Proxy** (`:8000`/`:8080`), `RuntimeConfig`, and Shift lifecycle.
3. **Core Company OS Zero-Base Design:** [docs/engineering/core-os-design.md](docs/engineering/core-os-design.md) — Locked 20-table Core OS design (`ADR-08`..`ADR-16`: `1 Instance = 1 Company`, `/agent` & `/company` Git vs. ACID DB partition, dynamic Policy Engine, `Operational Pause`, `EventTransport` + `Event Router` & `Scheduler`, 5-table Collaboration, strict DIP `foundation/contracts/` ↔ `external/`, Dual-Plane OTel + `audit_log`, 4-table General Ledger & `usage_records`, and Dual-Listener Proxy execution parity).
4. **Agent Internal Architecture:** [docs/engineering/agent-design.md](docs/engineering/agent-design.md) — Locked employee-side design (`ADR-17`..`ADR-21`: 2-layer harness context split, 100% employee-owned `/agent`, immutable provider identity, unified ACP `acpx --ttl 0` adapter, warm sessions & 3-mode Steer, Git-native memory & guardrailed Consolidation, intra-shift Tool-Repeat Guard, 4-tier self-modification safety, and role-free Founding Starter Kit).
5. **Package Layout & Strict DIP:** [docs/engineering/implementation-architecture.md](docs/engineering/implementation-architecture.md) — Four mutually disjoint Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`) depending strictly on `foundation/contracts/`, wired by `server.py`/`cli.py`; `deploy/` OCI packaging; hash-locked dependencies.
6. **Code Quality & Agentic SDLC Loop:** [docs/engineering/code-standards.md](docs/engineering/code-standards.md) — Acyclic package boundaries, Functional Core / Imperative Shell, `UnitOfWork`, 4 mechanical CI gates (`ruff`, strict typing, AST import guard, `pytest` + Port/Adapter Contracts + `Hypothesis`), and Zone A/B verification.
7. **Shift Protocol & Roadmap:** [docs/engineering/shift-protocol.md](docs/engineering/shift-protocol.md) · [docs/engineering/development-roadmap.md](docs/engineering/development-roadmap.md) · [docs/engineering/work-packages.md](docs/engineering/work-packages.md) · [docs/engineering/lifecycle.md](docs/engineering/lifecycle.md) · [CONTRIBUTING.md](CONTRIBUTING.md).

## Working Rules

- Confirm the scoped `spec.md` and `REQ-*` boundaries before mutating `src/`.
- Never bypass CI gates, weaken rulesets, import database drivers (`sqlite3`/`sqlalchemy`) outside `foundation/storage/`, import across Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`), or mount raw credentials into Plane 2 sandboxes.
- Treat agent prose and exit code `0` as unverified until backed by authoritative state transitions (`StateStore`, `RepoStore`, or external receipts).
