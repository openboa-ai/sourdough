const std = @import("std");
const builtin = @import("builtin");
const native_sdk = @import("native_sdk");

pub fn build(b: *std.Build) void {
    // GTK on Linux has no system tray re-show affordance, so close_policy="hide"
    // is scoped strictly to macOS (app.zon) while Linux builds use app.linux.zon ("quit").
    const manifest = if (builtin.os.tag == .linux) "app.linux.zon" else "app.zon";
    const artifacts = native_sdk.addAppArtifacts(b, b.dependency("native_sdk", .{}), .{
        .name = "sourdough-desktop",
        .manifest = manifest,
    });

    if (artifacts.exe.rootModuleTarget().os.tag == .macos) {
        const sdk_include = if (b.sysroot) |sysroot| b.fmt("{s}/usr/include", .{sysroot}) else "";
        const sdk_frameworks = if (b.sysroot) |sysroot| b.fmt("{s}/System/Library/Frameworks", .{sysroot}) else "";
        const flags: []const []const u8 = if (b.sysroot) |sysroot|
            &.{
                "-fobjc-arc",
                "-fno-sanitize=builtin",
                "-ObjC",
                "-mmacosx-version-min=11.0",
                "-Wno-nullability-completeness",
                "-Wno-deprecated-declarations",
                "-Wno-unguarded-availability-new",
                "-isysroot",
                sysroot,
                "-isystem",
                sdk_include,
                "-iframework",
                sdk_frameworks,
            }
        else
            &.{
                "-fobjc-arc",
                "-fno-sanitize=builtin",
                "-ObjC",
                "-mmacosx-version-min=11.0",
                "-Wno-nullability-completeness",
                "-Wno-deprecated-declarations",
                "-Wno-unguarded-availability-new",
            };
        artifacts.exe.root_module.addCSourceFile(.{
            .file = b.path("src/macos_surface.m"),
            .flags = flags,
        });
    }
}
