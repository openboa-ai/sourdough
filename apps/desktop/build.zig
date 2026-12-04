const std = @import("std");
const builtin = @import("builtin");
const native_sdk = @import("native_sdk");

pub fn build(b: *std.Build) void {
    // GTK on Linux has no system tray re-show affordance, so close_policy="hide"
    // is scoped strictly to macOS (app.zon) while Linux builds use app.linux.zon ("quit").
    const manifest = if (builtin.os.tag == .linux) "app.linux.zon" else "app.zon";
    native_sdk.addApp(b, b.dependency("native_sdk", .{}), .{
        .name = "sourdough-desktop",
        .manifest = manifest,
    });
}
