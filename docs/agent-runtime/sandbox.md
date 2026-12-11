# Lazy Air-Gapped Zero-Secret Compute Sandboxes

Every compute-using `Session` receives its own dedicated, ephemeral, air-gapped, zero-secret **`Sandbox`**—giving `Agents` full real-world execution power (shell commands, compilers, test suites, data analysis) over isolated Git branches and explicit `BlobStore` datasets without sacrificing containment or burning idle compute cost.

---

## 1. Lazy Lifecycle, Digest-Pinned Images & Per-Session Isolation (`$0` Idle)

Many autonomous turns (reading `Memory`, planning, calling MCP/HTTP `Connectors`, browsing via Isolated Browser MCP, waiting on human `Proposals`) need **no shell container at all**:

- **Lazy Provisioning With Crash-Safe Pre-Allocation:** A `Sandbox` is created **only** on the first `sandbox_exec` call—never on session queue or lightweight `workspace_write` edits. Before calling `SandboxProvider.create(...)` outside DB transactions, the Server persists a deterministic `sandbox_id` and `sandbox_created_at = now()` onto `sessions` so crashes never leak untracked containers.
- **Digest-Pinned OCI Images & Honest Air-Gap Dependencies:** Required language runtimes, compilers, and common tooling live in **batteries-included OCI images** configured via `companies.policy_json.default_sandbox_image` (with optional per-agent `agents.sandbox_image` override, validated against the deployment's allowed registry policy; **`ENV=production` / multi-tenant deployments strictly require immutable `@sha256:...` digests**, rejecting mutable `:latest` tags). Because `Sandboxes` are unconditionally air-gapped (`--network=none`), runtime package downloads never occur inside `Sandbox`: when an agent genuinely needs an unlisted package, it surfaces a `Finding` for the `owner` to update the digest-pinned image via `/policy` or `/agents`—or loads a verified artifact via an explicitly allowlisted registry `Connector` into `BlobStore` -> read-only `/blobs/`.
- **One Sandbox per Active Compute Session:** Parallel `Tasks` and `Sessions` NEVER share a container, filesystem, or working directory.
- **Fail-Closed Availability:** If no compliant sandbox runtime is available (e.g., local container daemon stopped), `sandbox_exec` fails closed with an actionable error—never silently dropping isolation onto the host OS—while non-compute work continues normally.
- **Teardown & Race-Free Orphan Reaping:** Leaving `running` (or hitting `sandbox_idle_ttl_seconds`, default `300`s, between turns) destroys the `Sandbox` post-commit and clears `sessions.sandbox_id = NULL` / `sandbox_created_at = NULL` after confirmation. A pause-exempt sweeper invokes bounded `SandboxProvider.reap_orphans(batch_limit=100, min_age_seconds=60)` using `sandbox_created_at` grace windows so newly provisioned sandboxes can NEVER be killed mid-boot by a TOCTOU race.

---

## 2. Isolation Tier Floor, Zero-Secret Air-Gap & Honest Compute Metering

The `Sandbox` is an **untrusted execution domain** (`PRINCIPLES.md` #4):

1. **Deployment-Enforced Kernel Isolation Floor:**
   - *Local Single-User (`127.0.0.1` loopback):* Hardened OCI container (`--cap-drop=ALL`, `no-new-privileges`, restrictive `seccomp` syscall filter, rootless/`userns` isolation, read-only root FS).
   - *Multi-Tenant / `ENV=production`:* Shared-kernel standard containers MUST **fail closed at startup** (`RuntimeConfig` validation). Production multi-tenant deployments require **hardware-virtualized MicroVM isolation (dedicated guest kernel) or a user-space kernel boundary** running on sandbox compute separated from the secret-holding control-plane Server.
2. **Zero Secrets Ever Inside `Sandbox`:** Company `Secrets`, LLM keys, user session tokens, PostgreSQL credentials, `BlobStore` credentials, and `GitProvider` write tokens are **NEVER** mounted, injected into env vars, or reachable from inside a `Sandbox`. Cloud metadata endpoints (`169.254.169.254`, link-local IPv6, hypervisor/host loopback services) are unreachable, and the host-to-sandbox control channel is strictly one-way host-initiated.
3. **Unconditionally Air-Gapped Networking (`network = off`):** Every `Sandbox` launches with outbound networking completely disabled (`--network=none`)—zero custom TLS-MITM proxies and zero unisolated host shells—while preserving strictly in-sandbox `127.0.0.1` loopback so test suites can spin up and test local services inside one `exec` call. All external `Connectors`, web search/fetch, and Isolated Browser MCP calls run on the Server through `Gateway`.
4. **Hard Kernel & Resource Ceilings + Mandatory Process-Group Reap:** Unprivileged non-root UID, `--cap-drop=ALL`, `no-new-privileges`, restrictive `seccomp`, read-only root FS except writable `/workspace`, read-only `/blobs` (when mounted), and bounded ephemeral `/tmp`, plus hard `RuntimeConfig` defaults `max_vcpu` (`2`), `max_memory_bytes` (`2 GiB`), `max_disk_bytes` (`4 GiB`), `max_pids` (`256`), per-command `timeout_seconds` (default `120`, max `900`), and `max_output_bytes` (`1 MiB`). **After every `exec` exit (normal, timeout, or cancel), the runtime reaps the entire command cgroup / process group (`SIGTERM -> SIGKILL`)** so leftover background daemons never leak across turns.
5. **Anti-Sleep-Bomb Honest Compute Spend Metering:** `SandboxProvider.exec` returns exact **`billed_compute_seconds`** (reflecting active allocated compute duration × vCPU/memory profile rather than raw CPU ticks alone, preventing idle `sleep` memory-hogging attacks). The Server settles `ceil(billed_compute_seconds * RuntimeConfig.sandbox_compute_second_micros)` (deployment/adapter rate card, default `0` for local/self-hosted single-user containers and non-zero when metered by a host operator or cloud provider—never tenant-editable in `companies.policy_json`) via **lease-independent fact settlement** into `budget_windows(operating)`, `sessions.cost_micros`, and `audit_log`, triggering `$0`-idle operating budget deferral (`next_utc_midnight` / `next_utc_month_start`) if a daily or monthly operating cap is reached.

---

## 3. Archive-Only `.git`-Free Sync, CBSE Defense & Explicit `BlobStore` Bridge

Neither local nor hosted `Sandboxes` EVER receive a `.git` directory, host Git repository bind-mount, or Git/BlobStore credentials ([`platform/workspace.md`](../platform/workspace.md#2-lazy-branch-isolation-surgical-edits-disjoint-cas-fast-path--crash-recovery)):

1. **Incremental Archive-Only Hydration (`sync_in`) + Peer-Review & `Merge Gate` Isolation:**
   - The Server NEVER bind-mounts live host Git directories into `Sandbox`; all files cross strictly as regular-file archives/streams (`O_NOFOLLOW`).
   - On cold `Sandbox` boot, the Server hydrates a clean `.git`-free snapshot of **`tasks.git_branch`** (falling back to `tasks.base_commit_sha` if the lazy branch has not been written yet; or **`tasks.review_branch`** strictly read-only during peer-review `Tasks` and `read_only` verification sessions) into `/workspace`, tracking `synced_head_sha` + baseline manifest server-side. On warm subsequent turns, `sync_in` applies **strictly the incremental `tree_delta` (`synced_head_sha -> current_head_sha`)**.
   - **Never Execute Checks on Host:** Server `Merge Gate` standing checks (`.sourdough/checks.json`, read strictly from **pinned `main`**) ALWAYS execute inside a fresh check-only air-gapped `Sandbox`—never on the Server host and never from an untrusted candidate branch.
2. **`BlobStore <-> Sandbox` Bridge (`input_blob_ids` & `export_paths`):**
   - **Mounting Large Inputs (Zero Credentials):** `sandbox_exec` accepts optional `input_blob_ids: list[str]` (verified strictly against `company_id`, capped at `max_sandbox_input_bytes` default `256 MiB`). Before `exec`, the Server streams those blobs from `BlobStore` into read-only `/blobs/<blob_id>` inside the `Sandbox`—letting agents analyze 50 MB+ datasets fetched via `Gateway` without touching Git's `16 MiB` file cap.
   - **Exporting Large Outputs:** `sandbox_exec` accepts optional `export_paths: list[str]` (under `/tmp` or `/workspace`, capped at `max_blob_bytes` [default `128 MiB`] per file). After completed `exec`, the Server streams declared regular-file outputs directly into `BlobStore` (scrubbed for text payloads, tagged `provenance = 'internal_workspace'`) and returns `{ path, blob_id, size_bytes, sha256 }` in `tool_result` without bloating Git history.
3. **Completed-Only, CBSE-Hardened `capture_diff` & Atomic Commit:**
   - **No Partial Commits on Timeout or Cancel:** If `sandbox_exec` hits `timeout_seconds`, loses its `lease_epoch`, or aborts via `CancellationToken` / `Company Pause`, the Server skips `capture_diff` completely (returning scrubbed partial `stdout`/`stderr`) and resets `/workspace` to `synced_head_sha` (or destroys the sandbox) so half-written files never pollute Git.
   - After a **completed** `sandbox_exec` (strictly in `isolation_scope = 'standard'` targeting the session's own `tasks.git_branch` with valid `lease_epoch`; **disabled** in `read_only` sessions, `tasks.review_branch` checks, and `Merge Gate` check-only runs), the Server diffs `/workspace` against the baseline:
     - **Respects repository `.gitignore`** plus built-in default ignores (`.git/`, `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `.DS_Store`).
     - **Configuration-Based Escape (CBSE), Ownership & Symlink/Special-File Rejection:** Hard-rejects `.git/**`, `.gitattributes`, `.gitmodules`, other agents' `agents/<slug>/**`, paths outside `agents.policy_json.writable_path_globs` (when configured), hardlinks (`nlink > 1`), non-regular special files (FIFOs, sockets, device nodes), symlinks resolving outside `/workspace` (in-workspace symlinks skipped cleanly and never committed), and files exceeding `max_file_bytes` (`16 MiB`) / `max_commit_diff_bytes` (`32 MiB`).
     - Passes all text content through the central secret scrubber, commits validated changes onto `tasks.git_branch` via `GitProvider.commit_tree` under `lease_epoch`, and returns `{ changed_files, head_commit_sha }` in `tool_result`.
4. **Scrubbed Large-Output Spilling:** Every `stdout`/`stderr` stream passes through the canonical secret scrubber before persistence, spilling oversized outputs in full to `BlobStore` and returning a bounded preview + `blob_ref`.

---

## 4. `SandboxProvider` Port Contract

`SandboxProvider` exposes one minimal, vendor-neutral contract runnable identically across local hardened OCI containers, self-hosted MicroVM/user-space-kernel workers, and Hosted Cloud Sandbox/MicroVM runtimes:

- `create(sandbox_id, company_id, session_id, spec: SandboxSpec) -> SandboxHandle` — Provisions an air-gapped (`network = off`), zero-secret sandbox with validated OCI image ref (`@sha256:...` digest in production) and kernel/resource caps.
- `sync_in(handle, tree_delta, target_head_sha, readonly_blobs: list[BlobMount])` — Applies archive-only `.git`-free additions, updates, and deletions (`O_NOFOLLOW`) into `/workspace` (incremental delta when warm) and mounts authorized input blobs read-only under `/blobs/<blob_id>`.
- `exec(handle, argv: list[str], cwd: str, env_non_secret: dict[str, str], timeout_seconds: int, max_output_bytes: int, cancel_token) -> ExecResult` — Direct `execve`-style invocation (`argv` list, zero implicit shell injection), returning exit code, bounded `stdout`/`stderr`, and exact `billed_compute_seconds`, unconditionally reaping the entire process group / cgroup (`SIGTERM -> SIGKILL`) on normal exit, timeout, or `cancel_token`.
- `capture_diff(handle, baseline_manifest, ignore_patterns) -> WorkspaceDiff` — Streams `.gitignore`-filtered, `O_NOFOLLOW` regular-file additions, modifications, and deletions inside `/workspace` (rejecting hardlinks, special files, and escaping symlinks).
- `export_blobs(handle, paths: list[str], max_blob_bytes: int) -> list[ExportedFile]` — Streams declared regular-file outputs from `/tmp` or `/workspace` (`O_NOFOLLOW`) to the Server for `BlobStore` ingestion.
- `destroy(sandbox_id)` & `reap_orphans(batch_limit: int, min_age_seconds: int, is_active_fn)` — Idempotently terminates and removes sandboxes strictly beyond the creation-age grace window.
