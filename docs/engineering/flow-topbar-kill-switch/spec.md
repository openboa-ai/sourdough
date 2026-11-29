# Spec: Top-Bar System Controls & Emergency Kill Switch

## Intent

Give the Board immediate, always-accessible flight controls in the top navigation bar:
1. A compact operational status and Pause/Resume pill (`[● Live | ⏸]` / `[● Paused | ▶]`) wired directly to durable `company:all` restrictions.
2. A visually separated Emergency Kill Switch (`[⏻]`) with 1-step confirmation that atomically records a durable `company:all` halt restriction, interrupts every active work run, logs an append-only audit event, and gracefully stops the resident daemon and web bridge while **keeping the Board Client window open** in an authoritative **Engine Halted & Stopped** state—with a built-in **Restart Engine (Paused)** action in managed desktop mode that starts a fresh daemon safely in `Paused` state until explicitly resumed by the Board.

## Authority and Data Boundaries

- **Core SQLite (`company.sqlite`)**: Remains the sole authoritative ledger for `restriction_cause`, `work_runs`, `work_items`, `command_receipt`, and `audit_event`.
- **Table Ownership (`storage/ownership.py`)**: `work_runs` and `work_items` mutations stay strictly inside `work/runs.py`; `restriction_cause` mutations and `emergency_shutdown` command execution stay strictly inside `company/governance/restrictions.py`.
- **RBAC Enforcement**: `emergency_shutdown`, `pause_company`, and `resume_company` require `board_control` authority validated server-side under `WriterLease` and fail closed for `board_viewer`, unknown principals, or `bootstrap_locked` companies.
- **Native Desktop Bridge (`apps/desktop`)**: The native desktop shell MUST remain open when `emergency_shutdown` stops the daemon. The `sdRestart` `WKScriptMessageHandler` accepts managed restart requests strictly from the main frame of the pinned `127.0.0.1:<port>` origin, cleanly reaps any prior managed `run-company` child, spawns a fresh daemon, re-pins the new loopback port/origin, and reloads the client into the persisted `Paused` state.

## Requirements

### R1: Atomic `emergency_shutdown` Board Command (`system-control-v1`)
- Define `SYSTEM_CONTROL_COMMAND = "system-control-v1"` and `EMERGENCY_SHUTDOWN = "emergency_shutdown"` in `sourdough.company.governance.access`.
- Add `interrupt_all_active_work_runs(connection, *, company_id, actor_id, reason, command_id=None, now_ns=None)` in `sourdough.work.runs` to atomically cancel every `queued`, `running`, or `waiting` run for `company_id`, clear leases/wait fields, cancel linked non-terminal `work_items`, append a `work.run_interrupted` audit event for each interrupted run, and return the deterministic tuple of interrupted `run_id`s.
- Add `execute_emergency_shutdown(...)` in `sourdough.company.governance.restrictions` executed via `_run_idempotent_board_command`:
  - Strict preconditions: `{"charter_revision", "restriction_id"}`. Charter mismatch records a `conflicting_revision` denial without mutating state.
  - Payload: `{"reason": <nonempty str <= 1000 chars>}`.
  - Inside one `write_uow`: activates/upserts a durable `restriction_cause` with `scope_ref = "company:all"`, `cause_category = "emergency_shutdown"`, `operator_releasable = True`; invokes `interrupt_all_active_work_runs`; appends `governance.emergency_shutdown_initiated` with `restriction_id`, `effective_revision`, `interrupted_run_ids`, `interrupted_count`, and `reason`.
  - Replaying the same `command_id` with identical inputs is idempotent; conflicting payload/preconditions raise `BoardControlConflict`.

### R2: Safe-Paused Restart Gating in `CompanyRuntime`
- In `CompanyRuntime._claim_next`, inspect active company-wide `restriction_cause` rows:
  - While any active company-wide restriction has `cause_category == "emergency_shutdown"`, claim zero work items so restarting the daemon/app after a kill switch executes zero autonomous or trading shifts until the Board explicitly clears the restriction via `resume_company`.
  - While any active company-wide restriction has `cause_category == "board_pause"`, hold proactive autonomous loops (`work.discovery_review`, `work.dreaming`) while preserving Board communication (`ceo.respond_message`, `board.apply_decision`) and reconciliation (`quant.reconcile`).
  - Existing `operator_pause` behavior remains unchanged for backwards compatibility.

### R3: Graceful Daemon & Resident Shutdown Hook
- Register `EMERGENCY_SHUTDOWN: [SYSTEM_CONTROL_COMMAND]` in `CompanyDaemon._supported_commands()` and dispatch it in `CompanyDaemon._handle_submit_command`.
- Add optional `on_shutdown_requested: Callable[[], None] | None = None` on `CompanyDaemon` and `ResidentCompanyService`.
- Only when `emergency_shutdown` is freshly applied (`on_fresh_apply` with `state == "applied"`, never on idempotent replay), after writing and flushing the `200 OK` command receipt response to the peer socket, trigger `on_shutdown_requested` after a brief response-flush delay (`0.25s`) so `ClientWebBridge` finishes delivering the receipt and clearing the local pending file before shutdown tears down sockets.
- `ResidentCompanyService.request_shutdown()` immediately sets `_stop_event` and `_wake_event` so no new ticks or dispatches begin while shutting down.
- `cli.py run-company` and `serve-company-daemon` wire `on_shutdown_requested` to exit their main loops cleanly (`ExitStack` tears down `ClientWebBridge`, `ResidentCompanyService`, WAL checkpoint, `WriterLease`, and Unix socket, exiting `0`).

### R4: Additive `operational_status` in `GET /v1/meta`
- Extend `GET /v1/meta` with `"operational_status"`:
  - `state`: `"paused"` (active company-wide restriction), `"restricted"` (active non-company-wide restriction only), or `"running"` (no active restrictions).
  - `company_paused`: `bool`.
  - `active_company_pauses`: list of active company-wide restriction summaries (`restriction_id`, `cause_category`, `scope_ref`, `restriction_revision`, `operator_releasable`, `reason`).
  - `active_runs_count`: count of `work_runs` in `('queued', 'running', 'waiting')` for `company_id`.

### R5: Top-Bar System Control Capsule & Emergency Kill Switch UI
- Add `SystemControlBar` in `AppTopbar` to the left of `⌘K`:
  - **Status + Pause/Resume Pill**: displays live dot + concise status (`Live` / `Restricted` / `Paused`, clicking label navigates to `/controls`) paired with a compact Pause (`⏸`) / Resume (`▶`) button. When paused exclusively by `operator_releasable` company-wide restrictions (including stacked `board_pause` + `emergency_shutdown`), `▶` clears them sequentially via `resume_company` directly; when any non-releasable system-gated restriction exists, clicking routes to `/controls` so no gated cause is silently bypassed.
  - **Separated Emergency Kill Switch (`⏻`)**: visually separated `tone="danger"` button opening an anchored Yogurt `Popover` (dismissible via `Esc` or outside click) showing exact impact, active run count, editable reason (default `"Board emergency kill switch"`), `Cancel`, and `Kill & Stop Engine`.
  - **Fail-Closed RBAC**: interactive Pause/Resume and Kill Switch controls disable when `!canWrite`, `bootstrap_locked`, or command is unsupported.
  - **Graceful Halted Client State (Client Stays Open)**: upon applied `emergency_shutdown` (or receiving `governance.emergency_shutdown_initiated` over `/api/events`), `ControlPlaneContext` halts reconnect/SSE loops cleanly while keeping the client window open, rendering an authoritative **Engine Halted & Stopped** view with receipt details and either a **Restart Engine (Paused)** action (in managed desktop mode via `sdRestart`) or a **Reconnect** action (in standalone browser/attach mode).

### R6: Native Zig macOS Client Persistence, Managed Engine Restart, and Sourdough App Identity
- Keep the native macOS desktop window open when `emergency_shutdown` stops the managed daemon; only `Cmd+Q` / window close / POSIX signals terminate the desktop app itself.
- Register `sdRestart` in `apps/desktop/src/macos_webview.m`, verify `message.frameInfo.isMainFrame && [self isAllowedPinnedURL:message.frameInfo.request.URL]`, invoke the Zig `on_restart` callback off the main queue to reap the exited daemon and spawn a fresh `sourdough.cli run-company`, update the pinned loopback origin/port, and reload the `WKWebView` cleanly into the persisted `Paused` state.
- Package the native macOS host as `Sourdough.app` (`apps/desktop/Info.plist` with `CFBundleName`/`CFBundleDisplayName` = `Sourdough`, `CFBundleExecutable` = `Sourdough`, initial window/document title `Sourdough`) and render the canonical Sourdough loaf mark via CoreGraphics (`NSApp.applicationIconImage`) on launch so the macOS Dock, App Switcher, menu bar, and About panel display **Sourdough** with the Sourdough icon (matching SVG favicon in `apps/client/index.html`) without committing binary image assets.

## Lifecycle Failures and Compatibility

- Replay of an already-applied `emergency_shutdown` `command_id` returns the persisted receipt without double-interrupting or re-triggering shutdown (`on_fresh_apply` does not fire on replay, even after restart).
- A denied `emergency_shutdown` (wrong `charter_revision`, `board_viewer` role, invalid payload) MUST NOT apply restrictions, interrupt runs, or schedule daemon shutdown.
- All new `/v1/meta` keys (`operational_status`) and constructor kwargs (`on_shutdown_requested`) are strictly additive and backwards-compatible.
- If `ClientWebBridge` is serving a standalone browser session (no `sdRestart` handler), the daemon still stops cleanly and the browser stays open on the **Engine Halted & Stopped** view with a manual **Reconnect** action.

## Acceptance Evidence

- Backend unit tests covering R1–R4: `emergency_shutdown` RBAC/charter denial, idempotent replay, atomic pause + multi-run interruption + audit event, `CompanyRuntime` safe-paused gating on restart, `GET /v1/meta` `operational_status`, and graceful `CompanyDaemon`/`ResidentCompanyService` shutdown firing strictly after `200 OK` receipt delivery.
- Frontend Vitest tests covering R5: Live/Paused/Restricted top-bar pill states, Pause/Resume dispatch, `board_viewer` fail-closed disablement, Kill Switch 1-step popover confirmation + Cancel, staying open on **Engine Halted & Stopped**, and invoking `sdRestart` when hosted in managed desktop mode.
- Native Zig `zig build test` + `zig build` verification and live managed-mode end-to-end verification (launch `sourdough-desktop`, trigger Pause/Resume & Kill Switch, verify daemon stops cleanly while client stays open, and restart cleanly into `Paused` state via **Restart Engine (Paused)**).
- Full `ruff format --check`, `ruff check`, `unittest`, `npm test`, `npm run check:yogurt`, `npm run build`, and `zig build test` pass cleanly.
