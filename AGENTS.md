# Working on Sourdough (Navigation Map)

Write all repository documentation and code in English. Use the [Glossary](docs/glossary.md) for domain and systems terms. No development plugin is required.

## Authoritative Entry Points

1. **System Architecture & Ports:** [docs/SPEC.md](docs/SPEC.md) — Three-Plane architecture (`Control Plane`, `Execution Plane`, `Repository Plane`), `ADR-01`..`ADR-16`, 6 Symmetric Pluggable Ports, Dual-Listener Control Plane Proxy (`:8000`/`:8080`), strict DIP `foundation/contracts/` ↔ `external/`, Dual-Plane Observability (`OTLP` + `audit_log`), Corporate General Ledger & `usage_records`, `RuntimeConfig`, and Shift lifecycle.
2. **Core Company OS Zero-Base Design (All 5 Parts Locked):** [docs/engineering/core-os-design.md](docs/engineering/core-os-design.md) — Complete 20-table Core OS design (`ADR-08`..`ADR-16`: `1 Instance = 1 Company`, `/agent` & `/company` Git vs. ACID DB partition, dynamic 3-table Policy Engine, `Operational Pause`, Port 6 `EventTransport` + `Event Router` & `Scheduler`, 5-table Collaboration, strict DIP `ConnectorAdapter` + `ConnectorService`, Dual-Plane OTel + `audit_log`, 4-table General Ledger & `usage_records`, and Dual-Listener Proxy + CLI-first execution parity).
3. **Code Quality & Agentic SDLC Loop:** [docs/engineering/code-standards.md](docs/engineering/code-standards.md) — Acyclic package boundaries, Functional Core / Imperative Shell, `UnitOfWork`, 4 mechanical CI gates (`ruff`, strict typing, AST architecture guard, `pytest` + Port Contracts), deterministic vs. non-deterministic verification, and single-slice SDLC handoff discipline.
4. **Package Layout & Dependencies:** [docs/engineering/implementation-architecture.md](docs/engineering/implementation-architecture.md) — `src/sourdough/` boundaries, `deploy/` one-command Compose / OCI packaging, and hash-locked dependencies.
5. **Roadmap & Delivery Governance:** [docs/engineering/development-roadmap.md](docs/engineering/development-roadmap.md) · [docs/engineering/lifecycle.md](docs/engineering/lifecycle.md) · [CONTRIBUTING.md](CONTRIBUTING.md).

## Working Rules

- Confirm the scoped `spec.md` and `REQ-*` boundaries before mutating `src/`.
- Never bypass CI gates, weaken rulesets, import database drivers (`sqlite3`/`sqlalchemy`) outside `foundation/storage/`, or mount raw credentials into Plane 2 sandboxes.
- Treat agent prose and exit code `0` as unverified until backed by authoritative state transitions (`StateStore`, `RepoStore`, or external receipts).
- Keep historical records (`docs/engineering/flow-*/spec.md`, `baseline-v1.*.sha256`) immutable.
