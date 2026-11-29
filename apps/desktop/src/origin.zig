const std = @import("std");

pub const LOOPBACK_PREFIX = "http://127.0.0.1:";

pub const OriginError = error{
    DisallowedOrigin,
    InvalidPort,
};

pub const ParsedOrigin = struct {
    port: u16,
    /// Exact pinned origin without trailing slash (e.g. "http://127.0.0.1:43120").
    origin: []const u8,
};

/// Strictly validates a loopback ClientWebBridge URL.
/// Allows ONLY `http://127.0.0.1:<port>` or `http://127.0.0.1:<port>/<path>`
/// with an explicit non-zero port (`1..65535`), no userinfo (`@`), no backslashes,
/// and no whitespace or control characters.
pub fn parseLoopbackOrigin(url: []const u8) OriginError!ParsedOrigin {
    if (!std.mem.startsWith(u8, url, LOOPBACK_PREFIX)) {
        return error.DisallowedOrigin;
    }

    for (url) |ch| {
        if (ch <= 0x20 or ch == 0x7f or ch == '@' or ch == '\\') {
            return error.DisallowedOrigin;
        }
    }

    const rest = url[LOOPBACK_PREFIX.len..];
    if (rest.len == 0) return error.InvalidPort;

    var port_len: usize = 0;
    while (port_len < rest.len and std.ascii.isDigit(rest[port_len])) : (port_len += 1) {}
    if (port_len == 0 or port_len > 5) return error.InvalidPort;

    // Immediately after the port digits we allow ONLY end-of-string or '/'.
    if (port_len < rest.len and rest[port_len] != '/') {
        return error.DisallowedOrigin;
    }

    const port = std.fmt.parseInt(u16, rest[0..port_len], 10) catch return error.InvalidPort;
    if (port == 0) return error.InvalidPort;

    return .{
        .port = port,
        .origin = url[0 .. LOOPBACK_PREFIX.len + port_len],
    };
}

/// Validates a relative in-app route (used for notification clicks and QA capture specs).
/// Rejects empty strings, protocol-relative `//`, quotes, backslashes, and control chars.
pub fn isSafeRelativeRoute(route: []const u8) bool {
    if (route.len == 0 or route[0] != '/') return false;
    if (route.len >= 2 and route[1] == '/') return false;
    for (route) |ch| {
        if (ch <= 0x1f or ch == 0x7f or ch == '\\' or ch == '\'' or ch == '"') {
            return false;
        }
    }
    return true;
}

/// Extracts and validates `"web_url"` from a single-line JSON announcement
/// emitted by `python -m sourdough.cli run-company --web-port <port>`.
/// Returns `null` if the line is not a JSON object containing a `"web_url"` string.
/// Returns an error if `"web_url"` is present but fails strict loopback validation.
pub fn extractWebUrlFromAnnouncement(
    allocator: std.mem.Allocator,
    line: []const u8,
) !?[]u8 {
    const trimmed = std.mem.trim(u8, line, " \t\r\n");
    if (trimmed.len == 0 or trimmed[0] != '{') return null;

    var parsed = std.json.parseFromSlice(std.json.Value, allocator, trimmed, .{}) catch {
        return null;
    };
    defer parsed.deinit();

    if (parsed.value != .object) return null;
    const raw_url = parsed.value.object.get("web_url") orelse return null;
    if (raw_url != .string) return error.DisallowedOrigin;

    _ = try parseLoopbackOrigin(raw_url.string);
    return try allocator.dupe(u8, raw_url.string);
}

pub const ShotsError = error{
    InvalidShotSpec,
    UnsafeFilename,
    UnsafeRoute,
    InvalidTheme,
    InvalidDimension,
};

/// Validates a `;`-delimited QA capture shot list:
/// `<filename>|<route>|<light|dark>[|<width>|<height>]`.
pub fn validateShotsSpec(spec: []const u8) ShotsError!usize {
    if (spec.len == 0) return 0;

    var count: usize = 0;
    var entries = std.mem.splitScalar(u8, spec, ';');
    while (entries.next()) |entry| {
        if (entry.len == 0) continue;

        var parts: [6][]const u8 = undefined;
        var part_count: usize = 0;
        var it = std.mem.splitScalar(u8, entry, '|');
        while (it.next()) |part| {
            if (part_count >= parts.len) return error.InvalidShotSpec;
            parts[part_count] = part;
            part_count += 1;
        }
        if (part_count != 3 and part_count != 5) return error.InvalidShotSpec;

        const filename = parts[0];
        if (filename.len == 0 or
            std.mem.indexOfScalar(u8, filename, '/') != null or
            std.mem.indexOfScalar(u8, filename, '\\') != null or
            std.mem.indexOf(u8, filename, "..") != null)
        {
            return error.UnsafeFilename;
        }
        for (filename) |ch| {
            if (ch <= 0x1f or ch == 0x7f) return error.UnsafeFilename;
        }

        if (!isSafeRelativeRoute(parts[1])) return error.UnsafeRoute;

        const theme = parts[2];
        if (!std.mem.eql(u8, theme, "light") and !std.mem.eql(u8, theme, "dark")) {
            return error.InvalidTheme;
        }

        if (part_count == 5) {
            const w = std.fmt.parseFloat(f64, parts[3]) catch return error.InvalidDimension;
            const h = std.fmt.parseFloat(f64, parts[4]) catch return error.InvalidDimension;
            if (!std.math.isFinite(w) or !std.math.isFinite(h) or w < 320.0 or h < 320.0) {
                return error.InvalidDimension;
            }
        }
        count += 1;
    }
    return count;
}

pub const CliError = error{
    MissingArgumentValue,
    UnknownFlag,
    AmbiguousLaunchMode,
    MissingLaunchTarget,
    IncompleteCaptureArgs,
    InvalidDimension,
    InvalidWebPort,
    InvalidTickInterval,
} || OriginError || ShotsError;

pub const CliOptions = struct {
    show_help: bool = false,
    url: ?[]const u8 = null,
    store: ?[]const u8 = null,
    company_id: ?[]const u8 = null,
    python_bin: []const u8 = "python3",
    static_dir: ?[]const u8 = null,
    socket_dir: ?[]const u8 = null,
    lease_dir: ?[]const u8 = null,
    principal: ?[]const u8 = null,
    web_port: []const u8 = "0",
    tick_interval: ?[]const u8 = null,
    capture_dir: ?[]const u8 = null,
    shots: ?[]const u8 = null,
    width: f64 = 1440.0,
    height: f64 = 900.0,
};

fn parseDimensionStrict(raw: []const u8, min_val: f64) CliError!f64 {
    const val = std.fmt.parseFloat(f64, raw) catch return error.InvalidDimension;
    if (!std.math.isFinite(val) or val < min_val or val > 7680.0) {
        return error.InvalidDimension;
    }
    return val;
}

/// Parses desktop shell CLI arguments (excluding argv[0]).
pub fn parseCliArgs(args: []const []const u8) CliError!CliOptions {
    var opts = CliOptions{};
    var i: usize = 0;
    while (i < args.len) : (i += 1) {
        const arg = args[i];
        if (std.mem.eql(u8, arg, "--help") or std.mem.eql(u8, arg, "-h")) {
            opts.show_help = true;
            return opts;
        }
        const need_val = struct {
            fn next(slice: []const []const u8, idx: *usize) CliError![]const u8 {
                if (idx.* + 1 >= slice.len) return error.MissingArgumentValue;
                idx.* += 1;
                return slice[idx.*];
            }
        }.next;

        if (std.mem.eql(u8, arg, "--url")) {
            opts.url = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--store")) {
            opts.store = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--company-id")) {
            opts.company_id = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--python")) {
            opts.python_bin = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--static-dir")) {
            opts.static_dir = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--socket-dir")) {
            opts.socket_dir = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--lease-dir")) {
            opts.lease_dir = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--principal")) {
            opts.principal = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--web-port")) {
            const p = try need_val(args, &i);
            _ = std.fmt.parseInt(u16, p, 10) catch return error.InvalidWebPort;
            opts.web_port = p;
        } else if (std.mem.eql(u8, arg, "--tick-interval")) {
            const raw_ti = try need_val(args, &i);
            const ti = std.fmt.parseFloat(f64, raw_ti) catch return error.InvalidTickInterval;
            if (!std.math.isFinite(ti) or ti <= 0.0) return error.InvalidTickInterval;
            opts.tick_interval = raw_ti;
        } else if (std.mem.eql(u8, arg, "--capture-dir")) {
            opts.capture_dir = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--shots")) {
            opts.shots = try need_val(args, &i);
        } else if (std.mem.eql(u8, arg, "--width")) {
            opts.width = try parseDimensionStrict(try need_val(args, &i), 480.0);
        } else if (std.mem.eql(u8, arg, "--height")) {
            opts.height = try parseDimensionStrict(try need_val(args, &i), 400.0);
        } else {
            return error.UnknownFlag;
        }
    }

    const has_url = opts.url != null;
    const has_managed = opts.store != null or opts.company_id != null;
    if (has_url and has_managed) return error.AmbiguousLaunchMode;
    if (!has_url and (opts.store == null or opts.company_id == null)) {
        return error.MissingLaunchTarget;
    }

    if (opts.url) |u| {
        _ = try parseLoopbackOrigin(u);
    }
    const has_capture_dir = opts.capture_dir != null;
    const has_shots = opts.shots != null;
    if (has_capture_dir != has_shots) return error.IncompleteCaptureArgs;
    if (opts.shots) |s| {
        const count = try validateShotsSpec(s);
        if (count == 0) return error.IncompleteCaptureArgs;
    }
    return opts;
}

test "parseLoopbackOrigin accepts valid loopback URLs and rejects unsafe origins" {
    const ok1 = try parseLoopbackOrigin("http://127.0.0.1:43120/");
    try std.testing.expectEqual(@as(u16, 43120), ok1.port);
    try std.testing.expectEqualStrings("http://127.0.0.1:43120", ok1.origin);

    const ok2 = try parseLoopbackOrigin("http://127.0.0.1:8080/trading/paper?env=paper");
    try std.testing.expectEqual(@as(u16, 8080), ok2.port);
    try std.testing.expectEqualStrings("http://127.0.0.1:8080", ok2.origin);

    const ok3 = try parseLoopbackOrigin("http://127.0.0.1:65535");
    try std.testing.expectEqual(@as(u16, 65535), ok3.port);

    try std.testing.expectError(error.DisallowedOrigin, parseLoopbackOrigin("https://127.0.0.1:8080/"));
    try std.testing.expectError(error.DisallowedOrigin, parseLoopbackOrigin("http://localhost:8080/"));
    try std.testing.expectError(error.DisallowedOrigin, parseLoopbackOrigin("http://example.com:8080/"));
    try std.testing.expectError(error.DisallowedOrigin, parseLoopbackOrigin("http://127.0.0.1:8080@evil.com/"));
    try std.testing.expectError(error.DisallowedOrigin, parseLoopbackOrigin("http://127.0.0.1:8080.evil.com/"));
    try std.testing.expectError(error.DisallowedOrigin, parseLoopbackOrigin("http://127.0.0.1:8080/ok\n"));
    try std.testing.expectError(error.InvalidPort, parseLoopbackOrigin("http://127.0.0.1:0/"));
    try std.testing.expectError(error.InvalidPort, parseLoopbackOrigin("http://127.0.0.1:70000/"));
    try std.testing.expectError(error.InvalidPort, parseLoopbackOrigin("http://127.0.0.1:/"));
}

test "isSafeRelativeRoute enforces single-leading-slash relative routes" {
    try std.testing.expect(isSafeRelativeRoute("/"));
    try std.testing.expect(isSafeRelativeRoute("/trading/paper?book=b1"));
    try std.testing.expect(isSafeRelativeRoute("/approvals/q-1"));
    try std.testing.expect(!isSafeRelativeRoute(""));
    try std.testing.expect(!isSafeRelativeRoute("//evil.com/phish"));
    try std.testing.expect(!isSafeRelativeRoute("https://evil.com/"));
    try std.testing.expect(!isSafeRelativeRoute("/bad'quote"));
    try std.testing.expect(!isSafeRelativeRoute("/bad\nline"));
}

test "extractWebUrlFromAnnouncement parses valid run-company JSON and rejects external URLs" {
    const gpa = std.testing.allocator;

    const valid =
        \\{"company_id":"co-1","pid":1234,"web_url":"http://127.0.0.1:51234/"}
    ;
    const extracted = (try extractWebUrlFromAnnouncement(gpa, valid)).?;
    defer gpa.free(extracted);
    try std.testing.expectEqualStrings("http://127.0.0.1:51234/", extracted);

    // Non-JSON log lines return null cleanly.
    try std.testing.expectEqual(@as(?[]u8, null), try extractWebUrlFromAnnouncement(gpa, "Starting daemon..."));

    // JSON without web_url returns null cleanly.
    try std.testing.expectEqual(
        @as(?[]u8, null),
        try extractWebUrlFromAnnouncement(gpa, "{\"company_id\":\"co-1\"}"),
    );

    // Non-loopback web_url fails closed.
    try std.testing.expectError(
        error.DisallowedOrigin,
        extractWebUrlFromAnnouncement(gpa, "{\"web_url\":\"https://evil.example/\"}"),
    );
}

test "validateShotsSpec validates 3-field and 5-field shot specs" {
    try std.testing.expectEqual(
        @as(usize, 2),
        try validateShotsSpec("01_paper.png|/trading/paper|light;02_compact.png|/trading/paper|dark|1180|860"),
    );
    try std.testing.expectError(error.UnsafeFilename, validateShotsSpec("../escape.png|/|light"));
    try std.testing.expectError(error.UnsafeRoute, validateShotsSpec("a.png|//evil.com|light"));
    try std.testing.expectError(error.InvalidTheme, validateShotsSpec("a.png|/|sepia"));
    try std.testing.expectError(error.InvalidDimension, validateShotsSpec("a.png|/|light|100|800"));
}

test "parseCliArgs supports attach mode and managed run-company mode" {
    const attach = try parseCliArgs(&.{ "--url", "http://127.0.0.1:49152/", "--width", "1180", "--height", "860" });
    try std.testing.expectEqualStrings("http://127.0.0.1:49152/", attach.url.?);
    try std.testing.expectEqual(@as(f64, 1180.0), attach.width);
    try std.testing.expectEqual(@as(f64, 860.0), attach.height);

    const managed = try parseCliArgs(&.{
        "--store",
        "/tmp/company.sqlite",
        "--company-id",
        "co-123",
        "--python",
        "/usr/bin/python3",
        "--web-port",
        "0",
    });
    try std.testing.expectEqualStrings("/tmp/company.sqlite", managed.store.?);
    try std.testing.expectEqualStrings("co-123", managed.company_id.?);
    try std.testing.expectEqualStrings("/usr/bin/python3", managed.python_bin);

    try std.testing.expectError(
        error.AmbiguousLaunchMode,
        parseCliArgs(&.{ "--url", "http://127.0.0.1:49152/", "--store", "/tmp/c.sqlite", "--company-id", "co-1" }),
    );
    try std.testing.expectError(error.MissingLaunchTarget, parseCliArgs(&.{}));
    try std.testing.expectError(
        error.InvalidWebPort,
        parseCliArgs(&.{ "--store", "/tmp/c.sqlite", "--company-id", "co-1", "--web-port", "abc" }),
    );
    try std.testing.expectError(
        error.IncompleteCaptureArgs,
        parseCliArgs(&.{ "--url", "http://127.0.0.1:49152/", "--capture-dir", "/tmp/out" }),
    );
    try std.testing.expectError(
        error.InvalidTickInterval,
        parseCliArgs(&.{ "--store", "/tmp/c.sqlite", "--company-id", "co-1", "--tick-interval", "-1" }),
    );
}
