# Sourdough (`apps/desktop`)

Native macOS app host (`Sourdough.app`) for Sourdough, built with Zig (`0.16.0`) and Objective-C ARC (`Cocoa`, `WebKit`, `Foundation`, `UserNotifications`).

## Capabilities

- **Strict loopback origin pinning:** Allows navigation strictly to the pinned `http://127.0.0.1:<port>` origin served by `ClientWebBridge`, using a non-persistent `WKWebsiteDataStore`.
- **Unified macOS window chrome:** Transparent full-size content titlebar (`[data-desktop-host="macos"]`), synchronized `document.title` → `NSWindow.title`, canonical Sourdough loaf icon, `Sourdough.app` bundle identity, and complete native `NSMenu` (`Sourdough`, `Edit`, `View`, `History`, `Window`).
- **Native host security & alerts:** macOS screen-lock (`com.apple.screenIsLocked`) and sleep (`NSWorkspaceWillSleepNotification`) events trigger `window.__sdLockScreen()` (`PrivacyShield`), and `sdNotify` messages deliver local macOS notifications.
- **Attach or managed company lifecycle:** Connect directly to a running loopback bridge (`--url`), or spawn, restart (`sdRestart`), and cleanly terminate `python -m sourdough.cli run-company` (`--store` + `--company-id`).
- **Deterministic QA capture mode:** Capture PNG snapshots across routes, themes, and viewports via `--capture-dir` and `--shots`.

## Build & Test

Requires Zig `0.16.0` and macOS Xcode Command Line Tools (`xcrun --show-sdk-path`):

```sh
cd apps/desktop
zig build test
zig build
```

## Run

### Attach to an existing `ClientWebBridge`

```sh
./zig-out/Sourdough.app/Contents/MacOS/Sourdough --url http://127.0.0.1:<port>/
```

### Launch with managed `sourdough run-company`

```sh
./zig-out/Sourdough.app/Contents/MacOS/Sourdough \
  --store /path/to/company.sqlite \
  --company-id <company-id> \
  --python /path/to/venv/bin/python \
  --static-dir ../client/dist \
  --principal board-owner
```

### QA Screenshot Capture

```sh
./zig-out/Sourdough.app/Contents/MacOS/Sourdough \
  --url http://127.0.0.1:<port>/ \
  --capture-dir /tmp/sd-shots \
  --shots "01_paper.png|/trading/paper|light;02_paper_dark.png|/trading/paper|dark;03_compact.png|/trading/paper|light|1180|860"
```
