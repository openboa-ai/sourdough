const builtin = @import("builtin");
const std = @import("std");
const origin = @import("origin.zig");

const ManagedChild = struct {
    child: std.process.Child,
    io: std.Io,
    stopped: bool = false,

    fn stopGracefully(self: *ManagedChild) void {
        if (self.stopped) return;
        self.stopped = true;
        if (self.child.id) |pid| {
            if (comptime builtin.os.tag != .windows and builtin.os.tag != .wasi) {
                std.posix.kill(pid, std.posix.SIG.TERM) catch {};
            }
            _ = self.child.wait(self.io) catch {
                self.child.kill(self.io);
            };
        }
    }
};

// Active managed child pointer so Cocoa's `applicationWillTerminate:` (invoked
// right before `[NSApp terminate:]` exits the process) stops the child daemon
// cleanly with SIGTERM before AppKit calls `exit(0)`.
var active_managed_child: ?*ManagedChild = null;

fn onAppWillTerminate() callconv(.c) void {
    if (active_managed_child) |mc| {
        mc.stopGracefully();
    }
}

extern "c" fn sd_zig_run_webview(
    base_origin: [*:0]const u8,
    start_url: [*:0]const u8,
    pinned_port: c_int,
    capture_dir: [*:0]const u8,
    shots_spec: [*:0]const u8,
    width: f64,
    height: f64,
    on_terminate: ?*const fn () callconv(.c) void,
) c_int;

fn printUsage() void {
    const usage =
        \\Sourdough Desktop Shell (Zig + macOS Cocoa/WebKit)
        \\
        \\Attach to an existing loopback ClientWebBridge:
        \\  sourdough-desktop --url http://127.0.0.1:<port>/ [--width 1440] [--height 900]
        \\
        \\Managed resident company mode (spawns `sourdough run-company` and stops it on exit):
        \\  sourdough-desktop --store <company.sqlite> --company-id <id>
        \\                    [--python <bin>] [--static-dir <dir>] [--socket-dir <dir>]
        \\                    [--lease-dir <dir>] [--principal <id>] [--web-port 0]
        \\                    [--tick-interval 1.0]
        \\
        \\Deterministic QA snapshot capture mode:
        \\  sourdough-desktop --url http://127.0.0.1:<port>/ \
        \\                    --capture-dir <out-dir> \
        \\                    --shots "01_paper.png|/trading/paper|light;02_dark.png|/trading/paper|dark|1180|860"
        \\
    ;
    std.debug.print("{s}", .{usage});
}

fn startManagedCompany(
    allocator: std.mem.Allocator,
    io: std.Io,
    opts: origin.CliOptions,
) !struct { child: ManagedChild, url: []u8 } {
    var argv: std.ArrayList([]const u8) = .empty;
    defer argv.deinit(allocator);

    try argv.appendSlice(allocator, &.{
        opts.python_bin,
        "-m",
        "sourdough.cli",
        "run-company",
        opts.store.?,
        "--company-id",
        opts.company_id.?,
        "--web-port",
        opts.web_port,
    });
    if (opts.static_dir) |sd| {
        try argv.appendSlice(allocator, &.{ "--static-dir", sd });
    }
    if (opts.socket_dir) |sd| {
        try argv.appendSlice(allocator, &.{ "--socket-dir", sd });
    }
    if (opts.lease_dir) |ld| {
        try argv.appendSlice(allocator, &.{ "--lease-dir", ld });
    }
    if (opts.principal) |p| {
        try argv.appendSlice(allocator, &.{ "--principal", p });
    }
    if (opts.tick_interval) |ti| {
        try argv.appendSlice(allocator, &.{ "--tick-interval", ti });
    }

    const child = try std.process.spawn(io, .{
        .argv = argv.items,
        .stdin = .ignore,
        .stdout = .pipe,
        .stderr = .inherit,
    });
    var managed = ManagedChild{ .child = child, .io = io };
    errdefer managed.stopGracefully();

    const stdout_file = managed.child.stdout orelse return error.MissingChildStdout;
    var read_buf: [16 * 1024]u8 = undefined;
    var reader = stdout_file.readerStreaming(io, &read_buf);

    var lines_seen: usize = 0;
    while (lines_seen < 64) : (lines_seen += 1) {
        const maybe_line = reader.interface.takeDelimiter('\n') catch |err| switch (err) {
            error.StreamTooLong => return error.AnnouncementLineTooLong,
            else => return err,
        };
        const line = maybe_line orelse break;
        if (try origin.extractWebUrlFromAnnouncement(allocator, line)) |web_url| {
            return .{ .child = managed, .url = web_url };
        }
    }
    return error.BridgeAnnouncementMissing;
}

pub fn main(init: std.process.Init) !void {
    if (comptime builtin.os.tag != .macos) {
        std.debug.print("sourdough-desktop requires macOS Cocoa/WebKit.\n", .{});
        return error.UnsupportedPlatform;
    }

    const allocator = init.gpa;

    var arg_list: std.ArrayList([]const u8) = .empty;
    defer arg_list.deinit(allocator);

    var it = init.minimal.args.iterate();
    _ = it.next(); // program name
    while (it.next()) |arg| {
        try arg_list.append(allocator, arg);
    }

    const opts = origin.parseCliArgs(arg_list.items) catch |err| {
        std.debug.print("Error: {s}\n\n", .{@errorName(err)});
        printUsage();
        return err;
    };

    if (opts.show_help) {
        printUsage();
        return;
    }

    var managed_child: ?ManagedChild = null;
    defer {
        active_managed_child = null;
        if (managed_child) |*mc| mc.stopGracefully();
    }

    var owned_url: ?[]u8 = null;
    defer if (owned_url) |u| allocator.free(u);

    const start_url_slice: []const u8 = if (opts.url) |u|
        u
    else blk: {
        const started = try startManagedCompany(allocator, init.io, opts);
        managed_child = started.child;
        active_managed_child = &managed_child.?;
        owned_url = started.url;
        break :blk started.url;
    };

    const parsed_origin = try origin.parseLoopbackOrigin(start_url_slice);

    const base_origin_z = try allocator.dupeZ(u8, parsed_origin.origin);
    defer allocator.free(base_origin_z);
    const start_url_z = try allocator.dupeZ(u8, start_url_slice);
    defer allocator.free(start_url_z);
    const capture_dir_z = try allocator.dupeZ(u8, opts.capture_dir orelse "");
    defer allocator.free(capture_dir_z);
    const shots_spec_z = try allocator.dupeZ(u8, opts.shots orelse "");
    defer allocator.free(shots_spec_z);

    if (comptime builtin.os.tag == .macos) {
        const rc = sd_zig_run_webview(
            base_origin_z.ptr,
            start_url_z.ptr,
            @as(c_int, @intCast(parsed_origin.port)),
            capture_dir_z.ptr,
            shots_spec_z.ptr,
            opts.width,
            opts.height,
            onAppWillTerminate,
        );
        if (rc != 0) return error.WebViewFailed;
    }
}
