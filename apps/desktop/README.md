# Sourdough Ambient Native Desktop Host (`apps/desktop/`)

Lightweight Attach-First ambient desktop host for the Sourdough Board Client (`docs/engineering/client-design.md`, `ADR-32`, `REQ-UI-10`), built on the Apache-2.0 **Native SDK** (`@native-sdk/cli`, Zig + OS system WebView).

## Attach-First Ambient Autonomy

`apps/desktop/` hosts the compiled `apps/client/dist` bundle inside a native OS WebView (`WKWebView` on macOS, `WebKitGTK` on Linux) and attaches over HTTP (`http://127.0.0.1:<port>`) or HTTPS (`https://<host>`) to an independently running Sourdough Control Plane (`:8080`).

- **macOS menu-bar ambient mode (`app.zon`)**: `close_policy = "hide"` keeps the menu-bar watcher alive when the window is closed (`Cmd+W` / traffic-light close), while `Quit Sourdough` (`Cmd+Q` or tray menu) exits cleanly. Closing or hiding the desktop window never starts, pauses, or stops the autonomous Control Plane, active Shifts, scheduled timers, or webhook ingestion.
- **Linux desktop mode (`app.linux.zon`)**: `build.zig` automatically selects `app.linux.zon` (`close_policy = "quit"`) on Linux targets where GTK has no status-item re-show affordance.
- **Coalesced escalation-only notifications**: a Zig background watcher (`src/watcher.zig`) polls `GET /v1/admin/overview` every 15 seconds and on app activation/wake, updates the live menu-bar title (`Sourdough` when calm, `Sourdough · N` when escalations exist, `Sourdough · Paused` when paused), and emits a single deduplicated OS notification (`id = "sourdough.escalation"`) strictly when Board decisions, exceptions, unconfirmed outbox actions, or dead-letter wakes increase.
- **Per-instance OS Keychain isolation**: bearer tokens for attached companies are stored in OS Keychain (`service = "ai.openboa.sourdough.desktop"`, `account = <instance_id>`) via the allowlisted Native SDK credentials bridge rather than browser `localStorage`.

## Security Boundaries

- **Pinned WebView origins (`app.zon` + `src/main.zig`)**: `zero://app`, `zero://inline`, and local Vite HMR (`http://127.0.0.1:5173`).
- **Scoped system-browser handoff**: `external_links.action = "open_system_browser"` scoped strictly by `.allowed_urls` (local Control Plane OAuth/admin loopback URLs and approved OpenBoa URLs; never unrestricted wildcards), paired with `"open_url"` and the `"sourdough"` URL scheme.
- **Explicit permissions & bridge allowlist**: `.permissions = .{ "notifications", "credentials", "command", "network" }` declared identically in `app.zon` and `src/main.zig`, with `.bridge.commands` explicitly allowlisting `native-sdk.os.openUrl`, `native-sdk.os.showNotification`, `native-sdk.credentials.{get,set,delete}`, `native-sdk.command.invoke`, `sourdough.desktop.setWatchTarget`, and `sourdough.desktop.syncTray`.
- **Native unified chrome**: `titlebar = "hidden_inset_tall"` (`52pt` unified macOS toolbar height with vertically centered traffic lights) and `restore_state = true` across launches.

## Build, Test & Run

### 1. Build the Board Client SPA (`apps/client/dist`)

```sh
cd apps/client
npm install
npm run build
```

### 2. Verify and build `apps/desktop/`

```sh
cd apps/desktop
npm install
npm run validate   # Validate app.zon manifest schema
npm run check      # Run Native SDK manifest & project check
npm run test       # Run Zig unit & lifecycle harness tests
npm run build      # Sync SPA dist and build native binary (zig-out/bin/sourdough-desktop)
```

### 3. Launch against a running `:8080` Control Plane

```sh
cd apps/desktop
SOURDOUGH_SERVER_URL=http://127.0.0.1:8080 ./zig-out/bin/sourdough-desktop
```

When launching from outside `apps/desktop/`, point it at the built SPA directory with `SOURDOUGH_CLIENT_DIST=/path/to/apps/client/dist`. For live Vite HMR development, run `npm run dev` (or set `NATIVE_SDK_FRONTEND_URL=http://127.0.0.1:5173/`).
