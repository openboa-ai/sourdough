# Sourdough Native Desktop Shell (`apps/desktop/`)

Lightweight Attach-First desktop shell for the Sourdough Board Client (`docs/engineering/client-design.md`, `ADR-32`, `REQ-UI-10`), built on the Apache-2.0 **Native SDK** (`@native-sdk/cli`, Zig + OS system WebView).

## Attach-First Autonomy

`apps/desktop/` hosts the compiled `apps/client/dist` bundle inside a native OS WebView (`WKWebView` on macOS, `WebKitGTK` on Linux) and attaches over HTTP (`http://127.0.0.1:<port>`) or HTTPS (`https://<host>`) to an independently running Sourdough Control Plane (`:8080`).

Opening or closing the desktop window never starts, pauses, or stops the autonomous Control Plane, active Shifts, scheduled timers, or webhook ingestion.

## Security Boundaries

- **Pinned WebView origins (`app.zon` + `src/main.zig`)**: `zero://app`, `zero://inline`, and local Vite HMR (`http://127.0.0.1:5173`).
- **External navigation**: denied by default (`external_links.action = "deny"`).
- **Minimal capabilities**: `capabilities = .{ "webview" }`, `permissions = .{}`, `web_engine = "system"`.
- **Native unified chrome**: `titlebar = "hidden_inset_tall"` (`52pt` unified macOS toolbar height with vertically centered traffic lights) and `restore_state = true` across launches.

## Build, Test & Run

### 1. Build the Board Client SPA (`apps/client/dist`)

Follow [apps/client/README.md](../client/README.md) to install dependencies and build the SPA bundle:

```sh
cd apps/client
npm install
npm run build
```

### 2. Install the Native SDK dependency and verify

```sh
cd apps/desktop
npm install
npm run validate   # Validate app.zon manifest schema
npm run check      # Run Native SDK manifest & project check
npm run test       # Run Zig unit tests (`zig build test`)
npm run build      # Build native desktop binary (`zig-out/bin/sourdough-desktop`)
```

You can also invoke Zig `0.16.0` directly once `npm install` populates `node_modules/@native-sdk/cli`:

```sh
zig build test
zig build
```

### 3. Launch against a running `:8080` Control Plane

Ensure your Control Plane is running (for example via `deploy/docker-compose.yml` or `sourdough-server` on `http://127.0.0.1:8080`), then launch:

```sh
cd apps/desktop
./zig-out/bin/sourdough-desktop
```

When launching the executable from outside `apps/desktop/`, point it at the built SPA directory with `SOURDOUGH_CLIENT_DIST=/path/to/apps/client/dist`. For live Vite HMR development, run `npm run dev` (or set `NATIVE_SDK_FRONTEND_URL=http://127.0.0.1:5173/`).
