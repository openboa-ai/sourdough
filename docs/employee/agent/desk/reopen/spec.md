# Hydrate & Sync a Single-Writer Remote `/desk`

Document Class: **Normative Change Specification** · Conventions: RFC 2119 · Responsible Component: `Agent Desk & RepoStore Orchestration` (`src/sourdough/runtime/repos/`, `src/sourdough/agent/desk.py`, `src/sourdough/company/memory_index.py`)

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §6.3, §8`)](../../../../SPEC.md#8-single-writer-desk-derived-search-index-consolidation--workspace) · [Development Lifecycle](../../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Provide durable, versioned, compute-location-independent `/desk` persistence without shared Control-Plane-to-Execution-Plane host mounts or split-brain write conflicts (`ADR-04`).
- **Forces & Rejected Alternatives:** Storing authoritative desk drafts inside Control Plane SQLite (`private_desk`) or local host directories while simultaneously allowing sandbox file edits creates split-brain synchronization failures, couples Execution Plane containers to Control Plane disk topology, and leaks internal harness state (`.harness/`) into agent-visible files. Aborting headless Git pushes on merge conflict wedges unattended shifts.
- **Decision:** Designate remote Git `commit_sha` behind `RepoStore` (**Port 2**, standard default: `GitHubRepoStore` with `repo_per_agent` layout) as the Single Source of Truth for `/desk`. Enforce Single-Writer mutation strictly in Plane 2 during a shift, deterministic Control Plane projection of `AGENTS.md` and `skills/**`, physical separation of `AgentStateDir` (`<SOURDOUGH_DATA_DIR>/state/agents/<agent_id>/`) on Plane 1, derived SQLite FTS5 `MemoryIndex` updates post-`sync_back`, ephemeral env-only `GIT_CONFIG_*` credentials, deterministic empty-repo bootstrap, and non-destructive `conflict/{agent_id}/{run_id}` branch recovery.
- **Consequences & Trade-Offs:** Zero shared host mounts, zero split-brain desk writers, full Git history and rollback (`RepoStore.rollback(target_sha)`), and guaranteed unattended liveness under push races, in exchange for bounded Git fetch/push round-trips per shift.

---

## 2. Input Contracts
- [company-assets/assign](../../../../company/systems/resources/company-assets/assign/spec.md) · [authorize-actor/check](../../../../company/systems/authority/authorize-actor/check/spec.md) · [SPEC.md §6.2–§6.3](../../../../SPEC.md#62-port-1-sandboxruntime-srcsourdoughruntimesandbox).

---

## 3. Normative Requirements
- `REQ-DESK-SYNC-01` (**Proxy-Mediated Remote Authority & Zero Upstream Credentials in Plane 2**): `RepoMountSpec` MUST contain zero host filesystem paths and zero upstream Git credentials (`REQ-REPO-01`). `git_sync.py` MUST point `origin` exclusively to Plane 1's Git Proxy (Git Smart HTTP) (`{advertised_url}/v1/git/desk.git`), authenticating strictly via per-invocation `Bearer ShiftToken` (`GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=http.<origin>.extraheader`, `GIT_CONFIG_VALUE_0=AUTHORIZATION: Bearer <shift_token>`) and MUST NEVER write tokens into `.git/config`, shell history, or `argv` (`REQ-REPO-03`). Upstream `GitHub` / `GenericGit` credentials remain strictly inside Plane 1 `SecretStore`.
- `REQ-DESK-SYNC-02` (**Empty Repository Bootstrap**): When `git ls-remote --heads` reports an empty remote repository, hydration MUST deterministically initialize `main` with projected `AGENTS.md`, `skills/`, and empty `MEMORY.md` (`REQ-REPO-04`).
- `REQ-DESK-SYNC-03` (**Projected Path Ownership**): Prior to `start_exec`, Plane 1 (`AgentRunner`) MUST stage Control-Plane-projected `AGENTS.md` and `skills/**` via `SandboxRuntime.write_file()`. During `sync_back`, any agent modification to those projected paths MUST be discarded before staging and committing `/desk` changes (`REQ-DESK-01`).
- `REQ-DESK-SYNC-04` (**Physical `AgentStateDir` Isolation & Legacy Migration**): Canonical JSONL session transcripts, offloaded logs, consolidation cursors, and locks MUST reside strictly under `<SOURDOUGH_DATA_DIR>/state/agents/<agent_id>/` and MUST NEVER be mounted into Plane 2. Any legacy `<desk_root>/.harness/` directory MUST migrate losslessly into `AgentStateDir` on startup (`REQ-DESK-02`).
- `REQ-DESK-SYNC-05` (**Non-Destructive Conflict Recovery**): If `git push` is rejected due to non-fast-forward history, `git_sync.py` MUST fetch and attempt `git rebase origin/<branch>`. On conflict, it MUST execute `git rebase --abort`, MUST NEVER invoke `git push --force`, MUST push the shift commit to `conflict/{agent_id}/{run_id}`, and MUST emit `desk:sync_conflict` (`REQ-REPO-05`).
- `REQ-DESK-SYNC-06` (**Derived Search Index (`MemoryIndex`) & Checkpoint Alignment**): `MemoryIndex` (SQLite FTS5) MUST track `(agent_id, indexed_commit_sha)` and update strictly post-`sync_back` from the committed Git tree (`REQ-DESK-03`). Company checkpoints and isolated comparison arms MUST pin exact `RepoStore` `commit_sha` references rather than mutating live `/desk` repositories.
- `REQ-DESK-SYNC-07` (**Restricted Audience Mode**): Shifts operating in restricted or untrusted contexts MUST configure `RepoMountSpec.access = "ro"` or omit `/desk` mount at the `SandboxSpec` boundary rather than applying userspace redaction heuristics.

---

## 4. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Normal Hydration & Sync** | Start a shift on an empty remote `/desk` repo; verify deterministic `main` bootstrap, agent write to `MEMORY.md`, clean `sync_back` commit authored as `{display_name} <{agent_id}@{company_id}.sourdough>`, zero tokens in `.git/config`, and FTS5 `MemoryIndex` advancing to the new `commit_sha`. |
| **Projected File Protection** | Inside the sandbox, modify `AGENTS.md` and `skills/core/SKILL.md` alongside a valid note in `memory/notes.md`. Verify `sync_back` commits `memory/notes.md` while discarding edits to `AGENTS.md` and `skills/**`. |
| **Headless Push Conflict** | Advance `origin/main` concurrently while a shift mutates the same lines of `MEMORY.md`. Verify `sync_back` aborts rebase cleanly, never executes `--force`, pushes the shift commit to `conflict/{agent_id}/{run_id}`, and emits `desk:sync_conflict`. |
| **Cross-Agent Isolation** | Verify Agent `B`'s sandbox token and filesystem mount cannot read or enumerate Agent `A`'s `/desk` repository or Plane 1 `AgentStateDir`, even after a duty handoff from `A` to `B`. |

**Independent Oracle:** Inspect remote `RepoStore` refs/commits, sandbox `.git/config` contents, `MemoryIndex` `(agent_id, indexed_commit_sha)` rows, and `EventBus` records.
