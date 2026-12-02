# Sourdough Development Roadmap

Document Class: **Normative Delivery Roadmap** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Product Intent](../intent.md) · [Work Packages](work-packages.md) · [Feature Boundaries](feature-boundaries.md)

This roadmap defines the phased engineering and qualification sequence for Sourdough. Every phase is gated by falsifiable verification evidence rather than documentation completion or successful builds ([SPEC.md §10](../SPEC.md#10-falsifiable-qualification-matrix--phased-delivery)).

---

## 1. Strategic Delivery Sequence

1. **Platform & Isolation First (`Phase 1`):** Establish the Three-Plane architecture, immutable OCI packaging (`deploy/`), `RuntimeConfig` CAS/RFC 7396 contract, fail-closed `SandboxRuntime`, remote-first `RepoStore`, Control Plane Proxy (Code Mode + Streamable HTTP MCP + LLM Proxy + Git Proxy), pluggable `SecretStore`, `AgentStateDir` separation, Derived Search Index (`MemoryIndex`), Consolidation Shift, and `Startup Reconciliation`—verified offline at `$0` CI cost via `tests/fakes/`.
2. **Live Isolated Canaries & Multi-Agent `/workspace` (`Phase 2`):** Prove kernel isolation, co-located multi-instance independence, remote GitHub synchronization, non-destructive conflict handling, and shared `/workspace` PR collaboration against real `OpenShell` and `Docker` runtimes.
3. **Optional Board Client UI (`Phase 3`):** Layer schema-driven `SettingsView` (`config.get` / `config.patch`) and remote read-only Desk/Workspace exploration onto the frozen Control Plane API contracts (`ADR-07`).
4. **Cluster & Cloud IaC Packs (`Phase 4`):** Deliver Kubernetes (`deploy/cloud/k8s/`) and Edge/Durable-Actor (`deploy/cloud/edge/`) manifests proving identical 5-port runtime behavior with zero business-logic modifications.
5. **Domain & Economic Qualification (Parallel After Phase 2):** Qualify unattended `trading` domain flows across founder continuity, hired-Agent continuity, execution parity (`agent_sandbox`, `company_paper`, separately qualified external venues), company-net return attribution, and held-out recursive procedural improvement (RSI).

---

## 2. Phased Platform Engineering Matrix

| Phase | Milestone Scope | Normative Requirements Covered | Mandatory Verification Oracle |
|---|---|---|---|
| **Phase 1: Core 5-Port Runtime & OCI Packaging** *(Zero Client UI Edits)* | 1. Hash-locked dependencies (`mcp`, `uvicorn`, `httpx`, `sqlalchemy`, `alembic`, extras `openshell`, `docker`, `github`, `postgres`).<br>2. One-command OCI & two-network Compose packaging (`deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`, `deploy/docker-compose.yml` with restricted Docker socket proxy + opt-in `--profile postgres`, `deploy/.env.example`).<br>3. `RuntimeConfig` + `config.get`/`config.patch` (CAS, RFC 7396, `replace_paths`, `SecretRef`, sentinel rejection).<br>4. `StateStore` Port (`SQLAlchemy 2.0 Core + Alembic`, 16 Core tables, SQLite WAL & PostgreSQL compatibility).<br>5. `SandboxRuntime` (`OpenShellSandboxRuntime` default, `DockerSandboxRuntime` OCI fallback via restricted socket proxy, fail-closed registry, `no-stdin` `ExecRequest`).<br>6. `RepoStore` (`GitHubRepoStore` default, `git_sync.py` env-only auth + empty bootstrap + conflict branch, opt-in `LocalGitRepoStore`).<br>7. Control Plane Proxy (`/v1/gateway/*` Code Mode, `/mcp` Streamable HTTP MCP, `/v1/llm/{provider}/*` per-provider transparent LLM Proxy for subscription OAuth & API keys, `/v1/git/*` Git Proxy, `ShiftTokenRegistry`, `bind_host` vs `advertised_url`).<br>8. Pluggable `SecretStore` (`/run/secrets/*`, Env, explicitly scoped Keychain), CLI-first adapters (`codex_cli`, `claude_cli`, `gemini_cli`), `AgentStateDir`, derived FTS5 `MemoryIndex`, Consolidation Shift, `Startup Reconciliation`, CI import-boundary tests & Port Contract Test Suites. | `REQ-SBX-01..05`<br>`REQ-REPO-01..06`<br>`REQ-GW-01..05`<br>`REQ-STATE-01..03`<br>`REQ-SEC-01..02`<br>`REQ-CFG-01..05`<br>`REQ-DESK-01..04` | Deterministic offline unit and contract suite (`$0` CI via `tests/fakes/` and `tests/contracts/`), verifying zero `sqlite3`/`sqlalchemy` imports outside `foundation/storage/`, fail-closed unavailable runtime, mid-shift `Pause` revocation, crash recovery, and disjoint multi-instance isolation. |
| **Phase 2: Live Isolated Canaries & Shared `/workspace`** | 1. Shared `/workspace` repository mount, employee Git authorship, feature-branch enforcement, Gateway-gated `workspace.publish`, and `team.situation`.<br>2. Live isolated container/sandbox verification suite against real `OpenShell` and `Docker` daemons.<br>3. Real lightweight-tier model smoke verification across Code Mode and remote GitHub `/desk` sync. | `REQ-WS-01`<br>`ADR-02`..`ADR-05` | Co-located two-instance deployment via `deploy/docker-compose.yml`: verifies own `/desk` R/W, denied host `company.sqlite` / `SecretStore` / `AgentStateDir` reads, denied cross-instance & peer `/desk` reads, denied unauthorized L7 egress, kernel cgroup enforcement, and zero sibling impact upon instance teardown. |
| **Phase 3: Optional Board Client UI** | 1. Schema-driven `SettingsView` consuming `config.get` (`json_schema`, `base_hash`, `env_overrides`, `backend_health`) and `config.patch` (`replace_paths`, `409 Conflict` refresh).<br>2. Read-only Desk & Workspace Explorer consuming `RepoStore` Control Plane projections (`list_files`, `read_file`, `log`, `diff`). | `ADR-06`, `ADR-07` | Client Vitest suite + live API contract tests verifying Data State vs. Link State separation, CAS conflict recovery, and zero client-side secret persistence. |
| **Phase 4: Cluster & Cloud Deployment Packs** | 1. Kubernetes Helm/manifest pack (`deploy/cloud/k8s/`) pairing `PostgreSQL` `StateStore`, mounted KMS/Vault secrets, and `OpenShell` cluster workspace.<br>2. Edge/Durable-Actor deployment pack (`deploy/cloud/edge/`) pairing Durable Actor SQLite, Cloud OCI Sandboxes, and Git Artifact repositories. | `ADR-01`, `ADR-02` | Integration qualification confirming unmodified Core Company OS and 5-port contracts execute identically across single-host Compose and clustered targets. |

---

## 3. Domain & Economic Qualification Ladder (Post-Phase 2)

Once the isolated 5-port runtime passes Phase 2 live canaries, business-domain qualification proceeds strictly through independent acceptance trials:

| Stage | Qualification Target | Authoritative Specification |
|---|---|---|
| **Q1 · Common Company Multi-Agent Workflow** | Founding, staffing/hiring, `/desk` custody, `/workspace` PR collaboration, handoff, and offboarding without any trading plugin installed. | [Acceptance Episodes (`H1`, `W1`, `O1`)](../acceptance/episodes.md) |
| **Q2 · First Connected Paper Action & Resilience** | End-to-end bounded paper order, confirmed fill, mid-flight Control Plane crash, automatic original-key reconciliation, and unattended continuation for founder and hired Agents. | [First Shift](../acceptance/first-shift/spec.md) · [Hired-Agent Continuity](../acceptance/hired-agent-continuity/spec.md) |
| **Q3 · Execution Tier Isolation & Venue Qualification** | Verified isolation across `agent_sandbox`, `company_paper`, historical replay, and separately authorized external testnets prior to any Board-gated `company_live` promotion (`positions_copied = 0`). | [Execution Parity](../acceptance/execution-parity/spec.md) · [Venue Qualification](../company/profiles/quant/trading/venue-qualification/intent.md) |
| **Q4 · Cost-Inclusive Net Return & Incumbent Comparison** | Complete corporate cost + trading P&L close, followed by isolated matched-window comparison of candidate vs. frozen incumbent. | [Net-Return Evaluation](../acceptance/net-return/spec.md) |
| **Q5 · Recursive Procedural Improvement (RSI)** | Held-out evaluation comparing revised vs. frozen improvement procedures at matched budgets. | [Recursive Learning Evaluation](../acceptance/recursive-learning/spec.md) |

---

## 4. Historical Delivery Provenance

Prior baseline convergence records (`baseline-v1.1.sha256` through `baseline-v1.9.sha256` and `docs/engineering/flow-*/spec.md`) remain unmodified in the repository as immutable historical audit records and MUST NOT be overwritten retroactively. Normative engineering work proceeds strictly under this roadmap and [SPEC.md](../SPEC.md).
