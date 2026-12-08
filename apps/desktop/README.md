# Sourdough Native Desktop Host (`apps/desktop`)

Lightweight attach-first ambient desktop host for the Sourdough Board Client, built on the Apache-2.0 **Native SDK** (`@native-sdk/cli`, Zig + OS system WebView). See [Board Client & Desktop Host](../../docs/platform/board-client.md) for architecture and packaging contracts.

The desktop host is strictly optional: the headless Control Plane (`sourdough-server`) runs autonomously 24/7 regardless of whether any desktop or browser window is open.
