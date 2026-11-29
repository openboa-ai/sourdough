const std = @import("std");

pub fn build(b: *std.Build) void {
    const target = b.standardTargetOptions(.{});
    const optimize = b.standardOptimizeOption(.{});

    // Pure-Zig core unit tests (cross-platform, zero macOS framework dependencies).
    const origin_tests = b.addTest(.{
        .root_module = b.createModule(.{
            .root_source_file = b.path("src/origin.zig"),
            .target = target,
            .optimize = optimize,
        }),
    });
    const run_origin_tests = b.addRunArtifact(origin_tests);
    const test_step = b.step("test", "Run pure-Zig desktop shell unit tests");
    test_step.dependOn(&run_origin_tests.step);

    // Native macOS desktop executable (Zig 0.16.0 + Objective-C ARC Cocoa/WebKit).
    const exe_mod = b.createModule(.{
        .root_source_file = b.path("src/main.zig"),
        .target = target,
        .optimize = optimize,
        .link_libc = true,
    });

    if (target.result.os.tag == .macos) {
        const sdk_override = b.option(
            []const u8,
            "sdk-path",
            "Explicit macOS SDK path (defaults to `xcrun --show-sdk-path`)",
        );
        const sdk_path = if (sdk_override) |explicit|
            explicit
        else
            std.mem.trimEnd(u8, b.run(&.{ "xcrun", "--show-sdk-path" }), " \r\n\t");

        exe_mod.addSystemIncludePath(.{
            .cwd_relative = b.pathJoin(&.{ sdk_path, "usr", "include" }),
        });
        exe_mod.addSystemFrameworkPath(.{
            .cwd_relative = b.pathJoin(&.{ sdk_path, "System", "Library", "Frameworks" }),
        });
        exe_mod.addLibraryPath(.{
            .cwd_relative = b.pathJoin(&.{ sdk_path, "usr", "lib" }),
        });
        exe_mod.addCSourceFile(.{
            .file = b.path("src/macos_webview.m"),
            .flags = &.{"-fobjc-arc"},
        });
        exe_mod.linkFramework("Cocoa", .{});
        exe_mod.linkFramework("WebKit", .{});
        exe_mod.linkFramework("Foundation", .{});
        exe_mod.linkFramework("UserNotifications", .{});
    }

    const exe = b.addExecutable(.{
        .name = "Sourdough",
        .root_module = exe_mod,
    });
    b.installArtifact(exe);

    if (target.result.os.tag == .macos) {
        const app_bin = b.addInstallArtifact(exe, .{
            .dest_dir = .{ .override = .{ .custom = "Sourdough.app/Contents/MacOS" } },
        });
        const app_plist = b.addInstallFile(
            b.path("Info.plist"),
            "Sourdough.app/Contents/Info.plist",
        );
        b.getInstallStep().dependOn(&app_bin.step);
        b.getInstallStep().dependOn(&app_plist.step);
    }

    const run_cmd = b.addRunArtifact(exe);
    run_cmd.step.dependOn(b.getInstallStep());
    if (b.args) |args| {
        run_cmd.addArgs(args);
    }
    const run_step = b.step("run", "Build and launch Sourdough");
    run_step.dependOn(&run_cmd.step);
}
