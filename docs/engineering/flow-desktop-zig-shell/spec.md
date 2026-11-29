# Engineering Specification: Native Zig macOS Desktop Shell (`apps/desktop`)

## 1. Intent & Scope

Promote the Sourdough Board Client desktop host into `apps/desktop/` as a lightweight native macOS application built with Zig (`0.16.0`) and Objective-C ARC (`Cocoa`, `WebKit`, `Foundation`, `UserNotifications`).

The desktop shell renders the authenticated local Board Client served by `ClientWebBridge` over `http://127.0.0.1:<port>/`, integrates with macOS window chrome, menus, screen-lock/sleep privacy shielding, and local Tier-0 desktop notifications, and supports both attach mode (`--url`) and managed `sourdough run-company` lifecycle mode (`--store` + `--company-id`), plus deterministic QA screenshot capture (`--capture-dir` / `--shots`).

## 2. Authority, Security & Lifecycle Boundaries

- **Strict loopback origin pinning:** Both the Zig CLI startup validator (`src/origin.zig`) and `WKNavigationDelegate` (`decidePolicyForNavigationAction` and `createWebViewWithConfiguration`) must allow **only** the pinned `http://127.0.0.1:<port>` origin. Any non-`http` scheme, non-`127.0.0.1` host, userinfo (`@`), invalid/zero port, or external navigation is rejected and cancelled.
- **No WebKit persistence across ephemeral ports:** `WKWebView` uses `[WKWebsiteDataStore nonPersistentDataStore]` so ephemeral loopback session cookies and stale bundles are not retained across bridge restarts; durable UI preferences persist on the host via `/api/local/preferences`.
- **Safe child process lifecycle (managed mode):** Managed `run-company` execution passes an explicit `argv` array (never a shell command string), reads the single-line JSON announcement from stdout to extract and validate `"web_url"`, and sends `SIGTERM` on desktop exit so `ResidentCompanyService` releases its writer lease cleanly before terminating.
- **Safe notification routing:** `sdNotify` script messages validate string fields and only navigate to relative same-origin routes beginning with `/` (rejecting `//` protocol-relative or external URLs). `UNUserNotificationCenter` access guards against unbundled CLI execution so launching `zig-out/bin/sourdough-desktop` directly never crashes.
- **Build artifacts stay untracked:** `/apps/desktop/zig-out/` and `/apps/desktop/.zig-cache/` are ignored in `.gitignore`.

## 3. Detailed Requirements

### R1. Unified Transparent Titlebar & Host Signal
- Configure `NSWindow` with `NSWindowStyleMaskFullSizeContentView`, `titlebarAppearsTransparent = YES`, and `titleVisibility = NSWindowTitleHidden` so the Board Client topbar integrates cleanly alongside macOS traffic lights (`minSize` `960x640`, default `1440x900`).
- Inject `document.documentElement.dataset.desktopHost = "macos"` at `WKUserScriptInjectionTimeAtDocumentStart` so the web client activates its macOS titlebar inset (`[data-desktop-host="macos"]`) and native notification bridge defaults.
- Observe `webView.title` via KVO and synchronize `window.title` automatically.

### R2. Complete macOS Application Menu (`NSMenu`)
- Provide standard macOS menus wired to `NSApp`, First Responder, and `WKWebView`:
  - `Sourdough`: About Sourdough, Lock Screen (`Cmd+Shift+L` invoking `window.__sdLockScreen()`), Hide (`Cmd+H`), Hide Others, Show All, Quit (`Cmd+Q`).
  - `Edit`: Undo (`Cmd+Z`), Redo (`Cmd+Shift+Z`), Cut (`Cmd+X`), Copy (`Cmd+C`), Paste (`Cmd+V`), Select All (`Cmd+A`) routed to the responder chain so text inputs work natively inside `WKWebView`.
  - `View`: Reload (`Cmd+R`), Actual Size (`Cmd+0`), Zoom In (`Cmd+=`), Zoom Out (`Cmd+-`).
  - `History`: Back (`Cmd+[`), Forward (`Cmd+]`).
  - `Window`: Minimize (`Cmd+M`), Zoom, Close (`Cmd+W`).

### R3. Native Screen-Lock & Sleep → `PrivacyShield`
- Subscribe to `com.apple.screenIsLocked` on `[NSDistributedNotificationCenter defaultCenter]` and `NSWorkspaceWillSleepNotification` on `[[NSWorkspace sharedWorkspace] notificationCenter]`.
- On either event, dispatch to the main queue and evaluate `window.__sdLockScreen && window.__sdLockScreen();` so the Board Client activates `PrivacyShield` immediately.

### R4. Native Tier-0 Notifications (`sdNotify`)
- Register a `WKScriptMessageHandler` named `"sdNotify"` accepting `{ title, body, category, route }`.
- When running inside a bundled macOS application (`NSBundle.mainBundle.bundleIdentifier != nil`), request alert/sound notification authorization lazily and schedule a local `UNNotificationRequest` carrying validated `route` metadata; clicking the notification brings the window forward and navigates within the pinned origin to `route`.
- When launched outside a `.app` bundle (e.g., direct CLI binary), handle cleanly without throwing an `NSInternalInconsistencyException`.

### R5. Attach Mode & Managed `run-company` Mode
- **Attach mode:** `sourdough-desktop --url http://127.0.0.1:<port>/ [--width W] [--height H]` connects directly to an existing `ClientWebBridge`.
- **Managed mode:** `sourdough-desktop --store <path> --company-id <id> [--python <bin>] [--static-dir <dir>] [--socket-dir <dir>] [--lease-dir <dir>] [--principal <id>] [--web-port <port>] [--tick-interval <sec>]` spawns `<python> -m sourdough.cli run-company ...`, parses `"web_url"` from the JSON startup line, validates its loopback origin, runs the desktop window, and sends `SIGTERM` to the child process before exiting.

### R6. Deterministic QA Snapshot Capture Mode
- Support `--capture-dir <dir>` and `--shots "<file>|<route>|<theme>[|<width>|<height>];..."` in accessory activation mode.
- Synchronize appearance via both `localStorage` and `PUT /api/local/preferences` before navigating/waiting so host-persisted preferences never override the requested capture theme.
- Wait for lazy route chunks, projections, and skeletons to settle before capturing PNGs via `takeSnapshotWithConfiguration`, and print a machine-readable JSON summary (`captured`, `js_errors`) to stdout.

### R7. Pure-Zig Core Unit Tests & Build System (`build.zig`)
- Isolate pure-Zig logic in `apps/desktop/src/origin.zig` (strict loopback origin parser & validator, CLI flag parser, `run-company` announcement `"web_url"` extractor, shot spec parser) with comprehensive `test` blocks executed by `zig build test`.
- Provide `apps/desktop/build.zig` targeting Zig `0.16.0`, dynamically locating the active macOS SDK via `xcrun --show-sdk-path` (with `-Dsdk-path=...` override) and linking `Cocoa`, `WebKit`, `Foundation`, `UserNotifications`, and `-fobjc-arc`.

### R8. Live WebKit Bundle & Desktop Chrome Compatibility (`apps/client`)
- Remove the forced Rolldown `maxSize` split on `@openboa/yogurt` in `apps/client/vite.config.ts` so Vite/Rolldown emits non-cyclic ESM chunks `< 500 kB` that execute cleanly in macOS `WKWebView` with zero module-init errors.
- Align desktop `PageHeader` actions on a single horizontal row (`>= 720px`), compact `ContextualApprovalCard`'s inline impact summary strip so the Trading Desk chart stays above the fold on `1440x900`, keep agent role badges untruncated inside `AgentGraphCanvas` cards, and resolve pixel font sizes in `ChartSvg` X-axis Canvas measurement so ticks never collide in WebKit.

## 4. Verification & Acceptance Evidence

- **Native Zig verification (macOS with Zig `0.16.0`):**
  - `zig build test` passes all pure-Zig origin/CLI/announcement/shots unit tests.
  - `zig build` compiles `zig-out/bin/sourdough-desktop` cleanly with zero warnings.
  - Live native launch in `--capture-dir` mode against a live `CompanyDaemon` + `ClientWebBridge` captures verified PNGs with `js_errors: 0`.
- **Python CI connected flow (`tests/flows/flow-desktop-zig-shell/test_flow.py`):**
  - Unconditionally verifies the `apps/desktop/` source contract, `.gitignore` rules, and real `python -m sourdough.cli run-company --web-port 0` startup JSON `"web_url"` emission, loopback serving, and graceful `SIGTERM` shutdown releasing the company writer lease.
