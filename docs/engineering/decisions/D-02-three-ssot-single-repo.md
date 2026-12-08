# D-02: Strict Three-SSOT Partition & Single Company Git Repository

- **Status:** Active
- **Owning Page:** [Custody & State](../../platform/custody-and-state.md)

## Context & Forces
Blending live relational authority, collaborative files, and raw agent harness logs into one store—or mirroring live state bidirectionally between SQL and Git—creates dual-master split-brain bugs, bloated databases, and noisy Git history.

## Chosen Boundary
1. **SSOT 1 (Core DB via `StateStore`):** Owns relational authority (agents, policies, scheduling, work graph, connectors/outbox, audit, ledger, usage).
2. **SSOT 2 (Single Company Repo via `RepoStore`):** `1 Company = 1 Repo` (`LocalGitRepoStore` default, `GitHubRepoStore` swappable) owns all shared files (`CHARTER.md`, `company/**`, `.sourdough/**`) and employee desks (`agents/<id>/**`), accessed strictly through Plane 1's Git Proxy (`/v1/git/repo.git/*`) behind a native `pre-receive` path and redaction gate.
3. **SSOT 3 (Plane 1 `AgentStateDir`):** Owns raw JSONL shift transcripts, offloaded logs, and consolidation cursors physically outside `/repo`.
4. **Externalized Non-Secret Config (`config.json`):** Validated with Pydantic v2 (`extra="forbid"`), SHA-256 `base_hash` CAS, RFC 7396 Merge Patch + `replace_paths`, and `SecretRef` handles pointing to `SecretStore`.

## Rejected Alternatives
- **One Repo Per Employee (`repo_per_agent`):** Multiplies clone/sync/credential complexity and breaks atomic cross-team reviews.
- **Bidirectional Live `team.yaml` <-> SQLite Sync:** Creates conflicting sources of truth whenever policies or agents mutate at runtime.
- **Embedding `.harness/` Logs Inside `/repo` or FTS5 File Mirrors in SQLite:** Pollutes company Git history or duplicates filesystem search.

## Accepted Trade-Offs
- Employees push desk edits directly to `main` only when 100% of touched files lie inside `agents/<id>/**`; shared edits require `work/<id>/<slug>` branches and `company.publish`.

## Reconsideration Trigger
Enterprise requirement for multi-repository polyrepo governance inside a single company instance.
