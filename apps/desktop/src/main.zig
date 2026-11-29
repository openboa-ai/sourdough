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
        active_child_pid.store(0, .release);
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

// Async-signal-safe tracking of the spawned child PID so SIGTERM/SIGINT arriving
// during startup (before AppKit installs its own signal dispatch sources) forwards
// SIGTERM to the managed `sourdough.cli run-company` child instead of orphaning it.
var active_child_pid: std.atomic.Value(i32) = .init(0);
var termination_signal: std.atomic.Value(u32) = .init(0);

const ManagedContext = struct {
    allocator: std.mem.Allocator,
    io: std.Io,
    opts: origin.CliOptions,
    child: ?ManagedChild = null,

    fn stopChild(self: *ManagedContext) void {
        if (self.child) |*mc| {
            mc.stopGracefully();
            self.child = null;
        }
    }
};

// Active managed context so Cocoa's `applicationWillTerminate:` stops any running
// child cleanly and `sdRestart` can reap an exited daemon and spawn a fresh one.
var active_managed_ctx: ?*ManagedContext = null;

fn handleStartupSignal(sig: std.posix.SIG) callconv(.c) void {
    termination_signal.store(@intFromEnum(sig), .release);
    const pid = active_child_pid.swap(0, .acq_rel);
    if (pid > 0) {
        std.posix.kill(@as(std.posix.pid_t, @intCast(pid)), std.posix.SIG.TERM) catch {};
    }
}

fn installStartupSignalHandlers() void {
    if (comptime builtin.os.tag == .windows or builtin.os.tag == .wasi) return;
    const act: std.posix.Sigaction = .{
        .handler = .{ .handler = handleStartupSignal },
        .mask = std.posix.sigemptyset(),
        .flags = 0,
    };
    std.posix.sigaction(std.posix.SIG.TERM, &act, null);
    std.posix.sigaction(std.posix.SIG.INT, &act, null);
}

fn onAppWillTerminate() callconv(.c) void {
    termination_signal.store(1, .release);
    if (active_managed_ctx) |ctx| {
        ctx.stopChild();
    }
}

fn onAppRestartManaged(
    out_origin: [*]u8,
    origin_cap: usize,
    out_url: [*]u8,
    url_cap: usize,
    out_port: *c_int,
) callconv(.c) c_int {
    if (termination_signal.load(.acquire) != 0) return -1;
    const ctx = active_managed_ctx orelse return 0;
    if (ctx.opts.url != null) return 0;

    // Ensure any previous daemon has exited cleanly and released its writer lease.
    ctx.stopChild();

    const started = startManagedCompany(ctx.allocator, ctx.io, ctx.opts) catch |err| {
        std.debug.print("Managed restart failed: {s}\n", .{@errorName(err)});
        return -1;
    };
    defer ctx.allocator.free(started.url);

    if (termination_signal.load(.acquire) != 0) {
        var child_copy = started.child;
        child_copy.stopGracefully();
        return -1;
    }

    const parsed_origin = origin.parseLoopbackOrigin(started.url) catch |err| {
        var child_copy = started.child;
        child_copy.stopGracefully();
        std.debug.print("Managed restart origin invalid: {s}\n", .{@errorName(err)});
        return -1;
    };

    if (parsed_origin.origin.len + 1 > origin_cap or started.url.len + 1 > url_cap) {
        var child_copy = started.child;
        child_copy.stopGracefully();
        return -1;
    }

    @memcpy(out_origin[0..parsed_origin.origin.len], parsed_origin.origin);
    out_origin[parsed_origin.origin.len] = 0;
    @memcpy(out_url[0..started.url.len], started.url);
    out_url[started.url.len] = 0;
    out_port.* = @as(c_int, @intCast(parsed_origin.port));

    ctx.child = started.child;
    return 1;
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
    on_restart: ?*const fn ([*]u8, usize, [*]u8, usize, *c_int) callconv(.c) c_int,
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
    if (termination_signal.load(.acquire) != 0) return error.Interrupted;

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

    if (comptime builtin.os.tag != .windows and builtin.os.tag != .wasi) {
        if (managed.child.id) |pid| {
            active_child_pid.store(@intCast(pid), .release);
        }
    }
    // Close the tiny race window if SIGTERM/SIGINT arrived right before storing pid.
    if (termination_signal.load(.acquire) != 0) return error.Interrupted;

    const stdout_file = managed.child.stdout orelse return error.MissingChildStdout;
    var read_buf: [16 * 1024]u8 = undefined;
    var reader = stdout_file.readerStreaming(io, &read_buf);

    var lines_seen: usize = 0;
    while (lines_seen < 64) : (lines_seen += 1) {
        if (termination_signal.load(.acquire) != 0) return error.Interrupted;
        const maybe_line = reader.interface.takeDelimiter('\n') catch |err| switch (err) {
            error.StreamTooLong => return error.AnnouncementLineTooLong,
            else => {
                if (termination_signal.load(.acquire) != 0) return error.Interrupted;
                return err;
            },
        };
        const line = maybe_line orelse break;
        if (try origin.extractWebUrlFromAnnouncement(allocator, line)) |web_url| {
            if (termination_signal.load(.acquire) != 0) {
                allocator.free(web_url);
                return error.Interrupted;
            }
            return .{ .child = managed, .url = web_url };
        }
    }
    if (termination_signal.load(.acquire) != 0) return error.Interrupted;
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

    // Install POSIX SIGINT/SIGTERM handling BEFORE spawning any managed child.
    installStartupSignalHandlers();

    var managed_ctx = ManagedContext{
        .allocator = allocator,
        .io = init.io,
        .opts = opts,
    };
    defer {
        active_managed_ctx = null;
        managed_ctx.stopChild();
    }

    var owned_url: ?[]u8 = null;
    defer if (owned_url) |u| allocator.free(u);

    const start_url_slice: []const u8 = if (opts.url) |u|
        u
    else blk: {
        const started = try startManagedCompany(allocator, init.io, opts);
        managed_ctx.child = started.child;
        active_managed_ctx = &managed_ctx;
        owned_url = started.url;
        break :blk started.url;
    };

    if (termination_signal.load(.acquire) != 0) return error.Interrupted;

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
        const restart_cb: ?*const fn ([*]u8, usize, [*]u8, usize, *c_int) callconv(.c) c_int =
            if (opts.url == null) onAppRestartManaged else null;
        const rc = sd_zig_run_webview(
            base_origin_z.ptr,
            start_url_z.ptr,
            @as(c_int, @intCast(parsed_origin.port)),
            capture_dir_z.ptr,
            shots_spec_z.ptr,
            opts.width,
            opts.height,
            onAppWillTerminate,
            restart_cb,
        );
        if (rc != 0) return error.WebViewFailed;
    }
}
