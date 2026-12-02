# Engineering Spec: Native Desk Git, OS Sandbox & CLI Hook Guardrails, and Board Desk Explorer (`flow-native-desk-git-and-explorer`)

Status: **Approved Specification** · Base: `main@a88c369f` · Target Branch: `feat/flow-native-desk-git-and-explorer` · Owner: Foundation (`foundation/`), Agent Runtime (`agent/`), Company OS (`company/`), Board Client (`apps/client/`)

---

## 1. Intent & Architectural Boundary

This change eliminates bespoke directory-copy memory backup machinery and unlocks native filesystem editing for employee Desks by leaning directly on standard OS `git`, native CLI OS sandboxes, and native CLI hooks, while keeping all security invariants, secret scrubbing, and governance strictly enforced by Company OS (Zone 2):

1. **Ultra-Thin `foundation/git_helper.py` (~100 lines, zero wrapper class hierarchy):**
   - Provides a hardened `run_git(cwd, *args, ...)` function over the host `git` binary with `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_TERMINAL_PROMPT=0`, `GIT_ALLOW_PROTOCOL=`, `-c core.hooksPath=/dev/null`, `-c core.symlinks=false`, `-c core.fsmonitor=false`, `-c gc.auto=0`, strict ref validation (`validate_git_ref`), and `--` path separation.
   - Provides minimal stateless Desk Git helpers (`ensure_desk_git_repo`, `commit_desk_snapshot`, `list_desk_commits`, `list_desk_tags`, `show_desk_commit_diff`, `read_tree_curated_files`).
2. **Delete `.harness/versions/` Manual Folder-Copy Backups:**
   - Remove manual directory-copy snapshot backup/restore/prune functions from both `foundation/desk_fs.py` and `agent/dreamer.py`.
   - Move durable harness state files (`dream_state.json`, `pending_commit.json`, `last_rollback_receipt.json`) directly under `.harness/`.
   - Every employee Desk is initialized as a private `0o700` Git repository (`.gitignore` excludes `.harness/`, `workspace/`, `*.tmp.*`, `.DS_Store`).
   - Dream consolidation creates pre-dream Git tag `snapshot/<version_id>` and post-dream Git tag `dream/<version_id>`; `desk.rollback_memory` accepts either a snapshot/dream `version_id` or any valid Git commit SHA, restores curated memory (`MEMORY.md`, `memory/{topics,tasks,procedures}/`) directly from Git without touching immutable daily logs (`memory/YYYY-MM-DD.md`) or `members`-scoped notes, commits the rollback, and rebuilds FTS5.
3. **Native Desk Filesystem Editing Inside OS Sandbox + CLI Hook Guardrail:**
   - `CodexCliAdapter` and `GeminiCliAdapter` grant native filesystem read/write on `MEMORY.md` and `memory/` inside the employee's OS kernel sandbox (`network=false`), while enforcing strict kernel-level protection:
     - `AGENTS.md` and `skills/` remain strictly **read-only**.
     - `.git`, `.harness/` (sessions, logs, runtime, scratch, `scope_manifest.json`, state files), other agents' Desks, `company.sqlite`, and `Vault` remain strictly **denied**.
     - Any `members`-scoped note in `.harness/scope_manifest.json` that does not belong to the current shift's authorized channel scope (`excluded_paths`) is **individually denied at the OS kernel level** (Codex permission profile, macOS Seatbelt SBPL, Linux bubblewrap).
   - Add a lightweight stdlib-only CLI hook script (`agent/adapters/desk_hook.py`) wired into Codex (`CODEX_HOME/hooks.json` `PreToolUse` with vetted `--dangerously-bypass-hook-trust`) and Gemini (`settings.json` `BeforeTool`) that provides fast pre-execution guardrails against protected path writes, `MEMORY.md` 200-line / 24 KiB overflow, high-confidence raw secret patterns, and active Pause sentinels.
   - `desk.{read,write,list,delete,search,rollback_memory}` remain available for HTTP-only adapters and Board rollback, and MCP writes also commit to Desk Git cleanly.
4. **Zone 2 Post-Shift Finalization (`company/dispatcher.py` + `foundation/desk_fs.py`):**
   - At shift end, Zone 2 appends the daily shift episode, runs `finalize_native_desk_writes()` (scrubs any secrets accidentally written natively to `MEMORY.md` or `memory/**`, enforces the `MEMORY.md` 200-line / 24 KiB cap, records any newly created `memory/` files from a `members`-scoped shift into `.harness/scope_manifest.json`, and creates one attributed Desk Git commit `<display_name> <<agent_id>@company.local>`), and synchronizes FTS5 (`MemoryIndexStore`).
5. **Read-Only `agent-desk` Projection & Board Client Desk Explorer:**
   - Control Plane exposes `GET /v1/projections/agent-desk/<agent_id>` (with optional `?path=<rel>` and `?commit=<sha>`), returning non-members-scoped Desk files, selected file content (scrubbed), Desk Git commit history, selected commit diff (excluding members-scoped paths and scrubbed), and available rollback refs.
   - Board Client adds a **Desk** tab (`AgentDeskExplorerTab.tsx`) inside `AgentDetailView` allowing the Board to browse files (`MEMORY.md`, `memory/**`, `AGENTS.md`, `skills/**`), inspect Git commit diffs, and trigger 1-click confirmed Git rollback via the existing `desk.rollback_memory` governance command.

---

## 2. Authority, Security & Failure Modes

- **3-Zone Isolation (`test_architecture_layers.py`):** `foundation/git_helper.py` lives in Zone 0 (Foundation, stdlib-only). `agent/` remains strictly free of SQLite, `CompanyVault`, and direct external network egress. `company/dispatcher.py` computes channel-scoped `excluded_paths` in Zone 2 and passes only relative path strings via `LocalDeskHandle.open_for_run(..., excluded_paths=...)`.
- **Fail-Closed Git Execution:** All `git` invocations disable system/global gitconfig, hooks, symlinks, fsmonitor, terminal prompts, and remote protocols (`GIT_ALLOW_PROTOCOL=`). Ref arguments are validated before execution and separated from paths with `--`.
- **Crash-Safe Dream & Rollback Recovery:** Before mutating curated files during Dreaming or `desk.rollback_memory`, Zone 2 / Dreamer creates a pre-mutation Git commit + `snapshot/<id>` tag and writes `.harness/pending_commit.json`. On crash before completion, `recover_pending_memory_commit` / `reconcile_outbox` restores curated memory from that Git snapshot tag and preserves `last_rollback_receipt.json` idempotency.
- **Privacy & Portability:** `.git/` is classified `NEVER_EXPORT` in `foundation/portability.py`. `agent-desk` never exposes `.git/`, `.harness/`, or `members`-scoped private channel notes, and scrubs all file contents and diffs through `CompanyVault.scrub_text()`.

---

## 3. Acceptance Evidence (Requirement-Linked)

| Requirement | Verification |
|---|---|
| R1: Ultra-thin `run_git()` & `.harness/versions/` removal | Unit tests verify `foundation/git_helper.py` rejects option injection/bad refs, initializes `0o700` Desk `.git`, creates attributed commits/tags, lists commits/diffs, and no `.harness/versions/` directory is created during Desk init, Dreaming, or rollback. |
| R2: Git-backed Dreaming & `desk.rollback_memory` | Existing Dreaming, crash-recovery, and `desk.rollback_memory` tests pass using Git tags and commit SHAs without touching daily logs or `members`-scoped notes, plus new test verifying rollback by raw commit SHA. |
| R3: Native Desk FS + OS Sandbox + CLI Hook | Live macOS `sandbox-exec` (and Codex/Seatbelt/bwrap config assertions) prove `MEMORY.md` and `memory/` are natively writable, while `AGENTS.md`, `skills/`, `.git`, `.harness/`, and cross-channel `excluded_paths` fail with `PermissionError`. Direct unit tests verify `desk_hook.py` blocks protected paths, `MEMORY.md` cap overflow, secret patterns, and Pause sentinel while allowing clean edits. |
| R4: Zone 2 post-shift scrubbing, Git commit & FTS5 sync | Connected flow test (`tests/flows/flow-native-desk-git-and-explorer/test_flow.py`) proves native Desk write containing a secret and over-cap `MEMORY.md` is scrubbed, capped, tagged in `scope_manifest` when in a `members` shift, committed to Desk Git with verified agent author identity, and immediately searchable via FTS5. |
| R5: `agent-desk` projection & Board UI Desk Explorer | Control Plane test verifies `agent-desk` returns files, `MEMORY.md`, Git commits, scrubbed diffs, and hides `members`-scoped notes & `.harness`/`.git`. Client Vitest (`AgentDeskExplorerTab.test.tsx`), `tsc`/`vite build`, `npx yogurt check`, and real Chrome verification confirm browsing files/commits/diffs and 1-click Git rollback command dispatch. |
