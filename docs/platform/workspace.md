# Git Workspace & Parallel Branch Custody

Every `Company` owns **one authoritative standard Git repository**—its `Workspace`—managed through the `GitProvider` port. Sourdough borrows standard Git near the atomic floor rather than inventing custom file-versioning databases: all human-readable company truth (`Charter`, `.sourdough/**`, `Memory`, `agentskills.io` `Skills`, and project deliverables) stays inspectable, diffable, auditable, and portable via ordinary `git` commands across local machines, self-hosted VPS/VPCs, and dedicated single-tenant cloud boxes—while optimizing the agent-native seams (surgical server-side edits, lazy branches, disjoint-path CAS fast merges, and `BlobStore` bridges for external repos) so collaboration never becomes a bottleneck.

---

## 1. Canonical Repository Layout

```text
<company-workspace>/
├── COMPANY.md                  # Single living Company Charter: purpose, strategy & operating conventions (Proposal-gated)
├── .sourdough/
│   ├── checks.json             # Standing deterministic Merge Gate checks (Proposal-gated; read strictly from pinned main)
│   └── ...                     # Optional standing check scripts invoked by checks.json (entire .sourdough/** Proposal-gated)
├── memory/
│   └── <topic>.md              # Durable company topic memory maintained by Agents
├── agents/
│   └── <agent-slug>/
│       └── memory.md           # Agent-scoped working notes (immutable agent slug; isolated from all other agents)
├── skills/
│   ├── learning/
│   │   └── SKILL.md            # Default shared agentskills.io learning skill (default non-author peer review; non-deletable by agents)
│   ├── verification/
│   │   └── SKILL.md            # Default shared agentskills.io verification & peer-review skill (default non-author peer review; non-deletable by agents)
│   └── <skill-name>/
│       └── SKILL.md            # Autonomous Agent-managed reusable procedures (verbatim agentskills.io; 1-click [Undo])
└── <project files>             # Code, research, notebooks, reports, and task deliverables
```

- **Two Clean Governance Roots (`TASTE.md` §II):** Core enforces exactly two governance roots—`COMPANY.md` (single `Charter` combining purpose, strategy, risk posture, and standing conventions) and `.sourdough/**` (deterministic `Merge Gate` checks). If a specific company wants a project-level conventions file (e.g., coding guidelines for a software repo), it lives as a normal project file (optionally added to `require_non_author_review_paths`) rather than a second hardcoded OS governance file.
- **Single Truth for Prose, Checks & Code:** SQLite (`state.db`) never duplicates `Memory`, `Skills`, `.sourdough/**`, or derived search indexes—and Git never duplicates resolved `Proposals` (which live solely in `proposals`). Live bounded lexical search executes directly over `GitProvider` with 100% freshness on both `main` and active `Task` branches.
- **External Repositories as `Connectors` (With Air-Gapped `Sandbox` Bridge):** Customer-owned external Git repositories attach cleanly as `Connectors` (`kind = 'git'`, HTTPS Smart HTTP only) mediated by `Gateway`—never duplicating or replacing the company's own `Workspace`. To let agents edit and test external repositories inside air-gapped `--network=none` `Sandboxes`, the `git` `Connector` fetches a `.git`-free snapshot of the target ref into `BlobStore` (mounted via `sandbox_exec.input_blob_ids`), and pushes validated patches exported via `sandbox_exec.export_paths` back as external branches/PRs through `Gateway` under `Policy`.
- **Large Binary & Dataset Exclusion:** `workspace_write` and `capture_diff` enforce portable single-file and commit-diff size caps (`max_file_bytes` default `16 MiB`, `max_commit_diff_bytes` default `32 MiB`) so repos stay lean across all storage backends. Large datasets and bulky outputs live in `BlobStore` and move into/out of `Sandboxes` via explicit `input_blob_ids` / `export_paths` bridges ([`agent-runtime/sandbox.md`](../agent-runtime/sandbox.md)).

---

## 2. Lazy Branch Isolation, Surgical Edits, Disjoint CAS Fast-Path & Crash Recovery

Concurrent `Agents` and `Tasks` NEVER mutate `main` directly or share a mutable working directory:

1. **Lazy Branch Materialization per `Task` & Surgical Server-Side Edits (Zero `.git` Metadata in `Sandbox`):**
   - At `Task` creation, the Server records `tasks.base_commit_sha` (live `main` head) and deterministic branch name `tasks.git_branch = 'task/<task_id>'`, **materializing the Git branch ref lazily on the first write** (`workspace_write` or non-empty `capture_diff`). Read-only research, peer-review (`tasks.review_branch`), and zero-diff tasks create **zero Git branches** (`0` ref RPCs, `0` branch cleanup).
   - **Zero-Container Surgical Patching (`workspace_write`):** Lightweight edits execute directly on the Server via `GitProvider.commit_tree` without booting a `Sandbox`, supporting **surgical exact-match patches (`edits: [{ old_text, new_text }]`, fail-closed on missing or ambiguous match)** alongside whole-file upsert and file deletion (`delete: true`)—matching the speed and token efficiency of local coding agents!
   - Neither local nor remote `Sandboxes` EVER receive `.git` metadata or Git write credentials. Server-side Git operations execute strictly against local bare repositories (`Dulwich` with zero untrusted `.git/config` hook execution on the Server host). `sandbox_exec` syncs a clean `.git`-free snapshot into `/workspace` (ephemeral scratch belongs in `/tmp`) and commits `.gitignore`-filtered, scrubbed diffs onto `task/<task_id>` only when `/workspace` changed (preserving work across `$0`-idle pauses and crashes).
   - **Branch-Write Gate:** Every branch commit (`workspace_write` and `capture_diff`) runs synchronously through the Protected-Path Gate (immediately rejecting Hard-Denied paths in §3.1) and the central secret scrubber before writing to `GitProvider`.
2. **Strict Non-Force Git Protocol & Mandatory Single-Commit Squash / `--no-ff` Merges:**
   - Force pushes and history rewrites on `main` are unconditionally forbidden.
   - Every merge onto `main` (`GitProvider.merge_branch`) MUST produce **one atomic revertible commit** (single-commit squash merge or `--no-ff` merge commit whose first parent is `expected_main_sha`) carrying a deterministic Git commit trailer **`Sourdough-Merge-Id: <task_id|proposal_id>`**. This guarantees that (a) per-turn `task/<task_id>` checkpoints squash into one clean commit so 1-click `[Undo]` via `revert_commit(rollback_ref)` ALWAYS reverts the entire task cleanly, and (b) post-merge crash recovery is 100% idempotent.
3. **Atomic Git Compare-and-Swap (`expected_main_sha`), Disjoint-Path Fast-Merge & Crash-Safe `start == recover`:**
   - Sourdough relies directly on Git's atomic ref compare-and-swap on `main` (zero DB merge locks for autonomous tasks; gated-merge `Proposal` fulfillments use a short SQLite `fulfillment_lease_epoch` lease so concurrent worker coroutines never race):
     1. **Idempotent Crash-Convergence Check:** Before rebasing or merging, call `GitProvider.find_merge_commit(company_id, merge_id, since_commit_sha)` against `main` (paginating first-parent history back to the known pre-merge base `tasks.base_commit_sha` / `base_main_sha`—never treating an incomplete scan as proof of absence!). If a prior worker already landed `Sourdough-Merge-Id` on `main` and crashed before committing DB state, load its pre-merge `session_events(event_type = 'merge_gate_receipt')` and **skip straight to Step 5** using that authoritative commit SHA and verification receipt—preventing Zero-Diff Fast Path audit loss and self-inflicted `409 proposal_stale_base` errors!
     2. Read live `current_main_sha`. If `main` advanced since branch creation, run a non-force 3-way merge of `current_main_sha` into the candidate branch (`GitProvider.merge_into_branch`); on textual conflict, return structured `merge_conflict` paths directly to the active `Session` so the `Agent` reconciles semantically (bounded by `max_merge_rebase_attempts`, default `3`).
     3. Run matching `.sourdough/checks.json` commands (read strictly from **pinned `main`**) in independent [check sandboxes](../company-os/orchestration.md), verify Protected-Path rules (§3) and any required non-author peer attestation (bound to the normalized candidate `diff_digest_sha256`, surviving clean non-overlapping rebases), and verify approved `Proposal` payload hash if applicable.
     4. Execute `GitProvider.merge_branch(company_id, branch, expected_main_sha, merge_id)` atomically (bounded by `max_cas_retries = 5` with short jittered backoff). **Disjoint-Path Anti-Livelock Fast-Path:** If a concurrent merge won first (`409 Conflict`), inspect the intervening `main` diff (`diff(expected_main_sha, new_main_sha)`):
        - If intervening `main` changes are **strictly disjoint** from `candidate changed_paths`, `.sourdough/**`, AND every executed check's watched `path_globs` (for example, another `Agent` merged `memory/**` or `agents/*/memory.md` while a code test ran), run a clean server-side 3-way merge onto `new_main_sha` and retry Step 4 directly **without re-running unaffected `.sourdough/checks.json`**!
        - Only if intervening `main` changes touch `.sourdough/**`, overlap `changed_paths`, or intersect an executed check's watched `path_globs` (including global checks with no `path_globs`), loop back to Step 2 and re-run affected checks so truth is never compromised.
     5. Commit `tasks.status = 'done'`, `tasks.rollback_ref`, `tasks.completed_at`, `tasks.merge_receipt_json`, `proposals.fulfillment_status = 'completed'` (if gated), and `Audit` in SQLite (`BEGIN IMMEDIATE`), publish an ephemeral in-process SSE invalidation hint, and delete the merged ephemeral branch asynchronously (backed by the pause-exempt stale-branch sweeper reaping any remaining `task/<task_id>` branches belonging to terminal `done | cancelled` tasks).

---

## 3. Protected-Path Write Gate (Enforced Server-Side)

Modifications to institutional governance and control paths are enforced mechanically on the Server (strict normalized POSIX paths, case-insensitive matching, rejecting traversal, symlinks escaping `/workspace`, symlink commits, and submodules):

### 3.1 Hard-Denied Paths (Rejected Immediately on Branch Write — Never `Proposal`-Eligible)
| Path Pattern (Case-Insensitive) | Who May Mutate | Rule |
|---|---|---|
| **`.git`, `.git/**`, `.gitattributes`, `.gitmodules`** | Nobody via Workspace tools | Unconditionally forbidden to prevent Git config/hook/submodule hijacking. |
| **`agents/<slug>/**`** *(for any `<slug>` not matching the acting `Agent`'s immutable `slug`)* | Strictly the matching active `Agent`, or an `owner` via `PUT`/`DELETE /workspace/file` | **Agents can never write another agent's working memory or hijack a retired agent's slug.** *(When `agents.policy_json.writable_path_globs` is configured on a multi-agent team, writes outside the acting agent's owned path globs and own `agents/<slug>/memory.md` are likewise rejected server-side on branch write and `Merge Gate`.)* |

### 3.2 `Proposal`-Gated Governance & Security Paths (Blocked From `main` Without `owner` `Proposal`)
| Path Pattern (Case-Insensitive) | Who May Mutate Directly | Required Gate for Agent-Proposed Changes |
|---|---|---|
| **`COMPANY.md`** (`Charter`) | `owner` (`PUT /workspace/file` with `expected_head_sha` CAS + signed step-up + `Audit`) | Mandatory `owner` `Proposal` (`stop_kind = 'authority_expansion'`, `action_kind = 'gated_merge'`) bound to `(branch, base_main_sha, head_commit_sha, head_tree_sha, diff_digest_sha256, changed_paths)`. |
| **`.sourdough/**`** *(entire directory: `checks.json` and all helper scripts)* | `owner` (`PUT`/`DELETE /workspace/file` with signed step-up) | Mandatory `owner` `Proposal` (`authority_expansion`, `gated_merge`). **Standing checks always execute strictly from pinned `main`** so no agent can weaken `checks.json` or any script it invokes on its own branch! |
| **`skills/learning/SKILL.md`**, **`skills/verification/SKILL.md`** *(built-in meta-skills; non-deletable by agents)* | `owner` (`PUT`/`DELETE /workspace/file` with signed step-up) | Mandatory `owner` `Proposal` (`authority_expansion`, `gated_merge`). **Model peer review (`workspace_attest`) is strictly an advisory quality signal here and NEVER bypasses `owner` authorization**, preventing prompt-injected peer-collusion takeover of company-wide learning or verification instructions! |
| **`company.policy_json.review_policy.require_owner_approval_paths`** *(optional owner-configured security globs, e.g. `src/risk/**`)* | `owner` (`PUT`/`DELETE /workspace/file` with signed step-up) | Mandatory `owner` `Proposal` (`authority_expansion`, `gated_merge`)—model peer review never substitutes for human `owner` authorization on security-sensitive paths. |

- **Anti-Starvation Disjoint 3-Way Merge for Gated Proposals:** When fulfilling an approved `gated_merge` `Proposal`, if `main` has advanced strictly on paths **disjoint** from `changed_paths` and `.sourdough/**`, `Merge Gate` computes a clean non-force 3-way merge from the immutable approved `proposed_action_json.head_commit_sha` onto live `main` in an ephemeral ref / in-memory tree (never mutating `tasks.git_branch` in place, so crash recovery always preserves the exact approved snapshot!) and re-verifies `.sourdough/checks.json` inside a `max_cas_retries = 5` disjoint-path loop rather than failing `409 proposal_stale_base`. Fulfillment fails closed (`409 proposal_stale_base`) ONLY if `main` modified any overlapping path in `changed_paths` or anything under `.sourdough/**`, or if standing checks fail.

### 3.3 Autonomous Domain Optimization & Peer Quality-Review Paths (`skills/**` & `memory/**`)
- **Autonomous Domain `skills/<domain>/SKILL.md` & `memory/**`:** Routine domain skills and institutional memory evolve autonomously behind `.sourdough/checks.json`, lightweight `agentskills.io` schema validation, and 1-click `[Undo]`.
- **Optional Peer Quality-Review Paths (`require_non_author_review_paths`):** `owner` may configure optional non-security quality path globs (e.g., `docs/**`, `src/product/**`) requiring a distinct active peer `Agent`'s `workspace_attest(outcome == 'approved')` as an AI quality signal before autonomous merge (falling back to `owner` `Proposal` in single-agent companies). This quality gate **never** weakens or bypasses §3.2 `owner` authorization.
- **Domain `skills/<skill-name>/SKILL.md`:** `Agents` autonomously create, refine, and delete domain `skills/**` and merge onto `main` **without a human `Proposal`**, subject strictly to lightweight deterministic checks (safe normalized path, valid YAML frontmatter with parseable `name` matching dir slug and non-empty `description` for the 4 KiB prompt index, `allowed-tools` strictly non-authoritative for `Policy`), matching `.sourdough/checks.json` checks, and `tasks.rollback_ref` for 1-click `[Undo]` ([`agent-runtime/learning.md`](../agent-runtime/learning.md)).
- **`memory/<topic>.md`, `agents/<own-slug>/memory.md`, & Project Deliverables:** Merge autonomously once the deterministic `Merge Gate` passes, recording `tasks.rollback_ref` for 1-click `[Undo]` (zero-diff pure research / `BlobStore` / external-receipt `Tasks` skip merge cleanly with `rollback_ref = NULL`).

---

## 4. `GitProvider` Port Contract & Lossless Portability

`GitProvider` exposes a minimal, vendor-neutral contract runnable identically over local bare Git repositories (`Dulwich`) under `<company_dir>/workspace.git/` and optional encrypted remote Git/object-store mirror adapters:

- `init_company_repo(company_id, empty: bool = false)` — Idempotently initializes a company `Workspace` with starter `COMPANY.md`, `.sourdough/checks.json`, and default shared `skills/learning/SKILL.md` & `skills/verification/SKILL.md` (or a zero-commit empty repo for bundle import).
- `head_sha(company_id, ref)` & `tree_manifest(company_id, ref)` — Returns authoritative commit SHA, tree SHA, and file manifest directly from Git.
- `read_file(company_id, ref, path)` · `list_tree(company_id, ref, path)` · `search(company_id, ref, query, path_prefix, mode, limit, max_files, max_bytes, timeout_ms)` — Fresh reads (mechanically stamping `[EXPIRED]` on `memory/**` files past frontmatter `expires_at`) and bounded live search (`mode = 'ranked'` multi-term lexical scoring boosting paths/frontmatter/headings OR `mode = 'exact'` literal/regex matching) directly against the authoritative Git ref returning `{ results, ref, head_commit_sha, has_more, coverage_complete }`.
- `create_branch(company_id, branch, base_ref)` & `delete_branch(company_id, branch)` — Manages lazy isolated branch lifecycle (called strictly on first write and post-merge cleanup).
- `diff(company_id, base_ref, head_ref)` — Computes strictly the **three-dot merge-base diff (`merge_base(base_ref, head_ref)..head_ref`)** for all branch comparisons (`workspace_diff`, `workspace_attest`, `Merge Gate`, `PATCH /tasks/{id}` handoff checks), returning normalized changed paths, modes, blob SHAs, canonical `diff_digest_sha256` (SHA-256 over sorted `(normalized_path, mode, base_blob_sha, head_blob_sha)` of changed three-dot entries—invariant across unrelated concurrent `main` commits!), and unified diff. Both diff and three-way merge require a unique best common ancestor when multiple candidates exist. Discard older ancestors only when one candidate descends from every other candidate. Refuse independent bases even when their trees match.
- `commit_tree(company_id, branch, expected_head_sha, changes, author, message)` — Atomic object-level server commit supporting surgical exact-match patches (`edits`), file upserts, and deletions (`delete: true`), lazily creating `branch` from `expected_head_sha` on first write and rejecting stale `expected_head_sha` (`409 Conflict`), ambiguous patches, Hard-Denied paths, symlinks, submodules, and size cap breaches.
- `merge_into_branch(company_id, source_branch, target_branch, expected_target_sha)` — Non-force 3-way merge returning structured conflict paths on textual conflict without mutating `target_branch`.
- `merge_branch(company_id, branch, expected_main_sha, merge_id)` — Atomic compare-and-swap single-commit squash (or `--no-ff`) merge onto `main` carrying `Sourdough-Merge-Id: <merge_id>`, rejecting stale `expected_main_sha` (`409 Conflict`).
- `find_merge_commit(company_id, merge_id, since_commit_sha, page_limit=200, cursor=None)` — Paginates `main` first-parent history back to the known pre-merge ancestor `since_commit_sha` searching for trailer `Sourdough-Merge-Id: <merge_id>`, returning `{ commit_sha: str | None, scan_complete: bool, next_cursor: str | None }`. Callers MUST continue paginating until `commit_sha IS NOT NULL` or `scan_complete == true` (failing closed rather than treating an incomplete scan as proof that no merge occurred), guaranteeing lossless crash convergence even across `> 200` concurrent commits.
- `revert_commit(company_id, commit_sha, expected_main_sha, parent_number=1)` — Non-destructive CAS revert on `main` returning `409 undo_merge_conflict` with `conflicting_paths` and intervening `later_task_ids` on overlap (enabling 1-click P1 semantic-unwind `Task` creation).
- `restore_tree(company_id, target_commit_sha, expected_main_sha, author, message)` — `owner`-only non-force atomic CAS commit on `main` whose tree matches `target_commit_sha` (preserving full immutable Git history and itself reversible via another `POST /workspace/restore` targeting the prior head SHA), enabling clean multi-commit emergency rollback across multi-day autonomous drift.
- `export_archive(company_id, ref='main')` & `import_archive(company_id, archive_bytes)` — Exports/imports a portable standard Git bundle/archive for lossless company portability.
- `delete_company_repo(company_id)` — Irreversible purge on company deletion.

Because the repository format is 100% standard Git, moving a `Company` between local open-source Sourdough, a self-hosted VPS/VPC, and a dedicated single-tenant cloud box requires zero proprietary file formats.
