const std = @import("std");

pub const max_overview_body_bytes: usize = 64 * 1024;
pub const escalation_notification_id = "sourdough.escalation";

pub const OverviewSnapshot = struct {
    instance_id: [64]u8 = @splat(0),
    instance_id_len: usize = 0,
    company_name: [64]u8 = @splat(0),
    company_name_len: usize = 0,
    agent_count: u32 = 0,
    active_shifts: u32 = 0,
    board_decision_count: u32 = 0,
    exception_count: u32 = 0,
    outcome_unknown_count: u32 = 0,
    dead_letter_count: u32 = 0,
    paused: bool = false,

    pub fn companyName(self: *const OverviewSnapshot) []const u8 {
        if (self.company_name_len > 0) return self.company_name[0..self.company_name_len];
        if (self.instance_id_len > 0) return self.instance_id[0..self.instance_id_len];
        return "Sourdough";
    }

    pub fn instanceId(self: *const OverviewSnapshot) []const u8 {
        return self.instance_id[0..self.instance_id_len];
    }

    pub fn totalEscalations(self: *const OverviewSnapshot) u32 {
        return self.board_decision_count + self.exception_count;
    }
};

pub const EscalationAlert = struct {
    title_buf: [96]u8 = @splat(0),
    title_len: usize = 0,
    subtitle_buf: [64]u8 = @splat(0),
    subtitle_len: usize = 0,
    body_buf: [200]u8 = @splat(0),
    body_len: usize = 0,

    pub fn title(self: *const EscalationAlert) []const u8 {
        return self.title_buf[0..self.title_len];
    }

    pub fn subtitle(self: *const EscalationAlert) []const u8 {
        return self.subtitle_buf[0..self.subtitle_len];
    }

    pub fn body(self: *const EscalationAlert) []const u8 {
        return self.body_buf[0..self.body_len];
    }
};

/// Coalesces Board escalations so OS notifications fire ONLY when new decisions,
/// exceptions, unconfirmed external actions, or dead-letter wakes arrive.
/// Routine shifts and unchanged counts stay silent.
pub const EscalationTracker = struct {
    last_decisions: u32 = 0,
    last_exceptions: u32 = 0,
    last_unknown_outbox: u32 = 0,
    last_dead_letter: u32 = 0,
    initialized: bool = false,

    pub fn reset(self: *EscalationTracker) void {
        self.* = .{};
    }

    pub fn evaluate(self: *EscalationTracker, snap: *const OverviewSnapshot) ?EscalationAlert {
        const decisions = snap.board_decision_count;
        const exceptions = snap.exception_count;
        const unknown = snap.outcome_unknown_count;
        const dead_letter = snap.dead_letter_count;

        const increased = if (!self.initialized)
            (decisions > 0 or exceptions > 0 or unknown > 0 or dead_letter > 0)
        else
            (decisions > self.last_decisions or
                exceptions > self.last_exceptions or
                unknown > self.last_unknown_outbox or
                dead_letter > self.last_dead_letter);

        self.initialized = true;
        self.last_decisions = decisions;
        self.last_exceptions = exceptions;
        self.last_unknown_outbox = unknown;
        self.last_dead_letter = dead_letter;

        if (!increased) return null;

        var alert = EscalationAlert{};
        const total = snap.totalEscalations();
        const title_slice = std.fmt.bufPrint(
            &alert.title_buf,
            "{s}: {d} item{s} need Board attention",
            .{ snap.companyName(), total, if (total == 1) "" else "s" },
        ) catch "Sourdough: Board attention needed";
        alert.title_len = title_slice.len;

        const sub_slice = std.fmt.bufPrint(
            &alert.subtitle_buf,
            "{d} decision{s} · {d} exception{s}",
            .{
                decisions,
                if (decisions == 1) "" else "s",
                exceptions,
                if (exceptions == 1) "" else "s",
            },
        ) catch "";
        alert.subtitle_len = sub_slice.len;

        const body_slice = if (unknown > 0 and dead_letter > 0)
            std.fmt.bufPrint(
                &alert.body_buf,
                "Includes {d} unconfirmed external action(s) and {d} failed wake(s). Open Board to triage.",
                .{ unknown, dead_letter },
            ) catch "Open Board to review."
        else if (unknown > 0)
            std.fmt.bufPrint(
                &alert.body_buf,
                "Includes {d} unconfirmed external action(s) awaiting reconciliation.",
                .{unknown},
            ) catch "Open Board to reconcile."
        else if (dead_letter > 0)
            std.fmt.bufPrint(
                &alert.body_buf,
                "Includes {d} failed wake(s) in recovery queue.",
                .{dead_letter},
            ) catch "Open Board to inspect."
        else
            std.fmt.bufPrint(
                &alert.body_buf,
                "Autonomous operations escalated {d} decision(s) for Board sign-off.",
                .{decisions},
            ) catch "Open Board to review.";
        alert.body_len = body_slice.len;
        return alert;
    }
};

pub fn formatTrayTitle(buf: []u8, snap: *const OverviewSnapshot) []const u8 {
    if (snap.paused) {
        return std.fmt.bufPrint(buf, "Sourdough · Paused", .{}) catch "Sourdough";
    }
    const total = snap.totalEscalations();
    if (total > 0) {
        return std.fmt.bufPrint(buf, "Sourdough · {d}", .{total}) catch "Sourdough";
    }
    return std.fmt.bufPrint(buf, "Sourdough", .{}) catch "Sourdough";
}

pub fn formatTraySummary(buf: []u8, snap: *const OverviewSnapshot) []const u8 {
    if (snap.paused) {
        return std.fmt.bufPrint(buf, "{s} — Paused", .{snap.companyName()}) catch "Paused";
    }
    const total = snap.totalEscalations();
    if (total > 0) {
        return std.fmt.bufPrint(
            buf,
            "{s} — {d} decision{s}, {d} exception{s}",
            .{
                snap.companyName(),
                snap.board_decision_count,
                if (snap.board_decision_count == 1) "" else "s",
                snap.exception_count,
                if (snap.exception_count == 1) "" else "s",
            },
        ) catch "Attention needed";
    }
    return std.fmt.bufPrint(
        buf,
        "{s} — Calm ({d} active)",
        .{ snap.companyName(), snap.agent_count },
    ) catch "All calm";
}

fn copyBounded(dest: []u8, src: []const u8) usize {
    const n = @min(dest.len, src.len);
    @memcpy(dest[0..n], src[0..n]);
    return n;
}

const WireOverview = struct {
    instance_id: ?[]const u8 = null,
    company_name: ?[]const u8 = null,
    agent_count: u32 = 0,
    active_shifts: u32 = 0,
    board_decision_count: u32 = 0,
    exception_count: u32 = 0,
    outcome_unknown_count: u32 = 0,
    dead_letter_count: u32 = 0,
    active_pauses: []const []const u8 = &.{},
};

pub fn parseOverviewJson(allocator: std.mem.Allocator, raw: []const u8) !OverviewSnapshot {
    const parsed = try std.json.parseFromSlice(WireOverview, allocator, raw, .{
        .ignore_unknown_fields = true,
    });
    defer parsed.deinit();

    const w = parsed.value;
    var snap = OverviewSnapshot{
        .agent_count = w.agent_count,
        .active_shifts = w.active_shifts,
        .board_decision_count = w.board_decision_count,
        .exception_count = w.exception_count,
        .outcome_unknown_count = w.outcome_unknown_count,
        .dead_letter_count = w.dead_letter_count,
    };
    if (w.instance_id) |id| {
        snap.instance_id_len = copyBounded(&snap.instance_id, id);
    }
    if (w.company_name) |name| {
        snap.company_name_len = copyBounded(&snap.company_name, name);
    }
    for (w.active_pauses) |scope| {
        if (std.mem.eql(u8, scope, "company:all")) {
            snap.paused = true;
            break;
        }
    }
    return snap;
}

pub fn isAllowedControlPlaneUrl(url: []const u8) bool {
    return std.mem.startsWith(u8, url, "http://127.0.0.1:") or
        std.mem.startsWith(u8, url, "http://localhost:") or
        std.mem.startsWith(u8, url, "https://");
}

pub fn fetchOverview(
    allocator: std.mem.Allocator,
    io: std.Io,
    base_url: []const u8,
    bearer_token: ?[]const u8,
) !OverviewSnapshot {
    const trimmed = std.mem.trimEnd(u8, base_url, "/");
    if (!isAllowedControlPlaneUrl(trimmed)) return error.InvalidControlPlaneUrl;

    var url_buf: [512]u8 = undefined;
    const overview_url = try std.fmt.bufPrint(&url_buf, "{s}/v1/admin/overview", .{trimmed});
    const uri = try std.Uri.parse(overview_url);

    var auth_buf: [512]u8 = undefined;
    var headers_storage: [2]std.http.Header = undefined;
    var header_count: usize = 0;
    headers_storage[header_count] = .{ .name = "accept", .value = "application/json" };
    header_count += 1;
    if (bearer_token) |tok| {
        if (tok.len > 0) {
            const auth_val = try std.fmt.bufPrint(&auth_buf, "Bearer {s}", .{tok});
            headers_storage[header_count] = .{ .name = "authorization", .value = auth_val };
            header_count += 1;
        }
    }

    var client: std.http.Client = .{ .allocator = allocator, .io = io };
    defer client.deinit();

    var req = try client.request(.GET, uri, .{
        .keep_alive = false,
        .extra_headers = headers_storage[0..header_count],
        .redirect_behavior = .unhandled,
    });
    defer req.deinit();
    try req.sendBodiless();

    var redirect_buf: [2048]u8 = undefined;
    var response = try req.receiveHead(&redirect_buf);
    if (response.head.status != .ok) return error.OverviewHttpError;

    var transfer_buf: [4096]u8 = undefined;
    var decompress: std.http.Decompress = undefined;
    const decompress_buf: []u8 = switch (response.head.content_encoding) {
        .identity => &.{},
        .zstd => try allocator.alloc(u8, std.compress.zstd.default_window_len),
        .deflate, .gzip => try allocator.alloc(u8, std.compress.flate.max_window_len),
        .compress => return error.UnsupportedCompressionMethod,
    };
    defer if (decompress_buf.len > 0) allocator.free(decompress_buf);

    const reader = response.readerDecompressing(&transfer_buf, &decompress, decompress_buf);
    const body_buf = try allocator.alloc(u8, max_overview_body_bytes);
    defer allocator.free(body_buf);

    var body_writer = std.Io.Writer.fixed(body_buf);
    _ = reader.streamRemaining(&body_writer) catch |err| switch (err) {
        error.WriteFailed => return error.OverviewPayloadTooLarge,
        error.ReadFailed => return response.bodyErr() orelse error.ReadFailed,
    };
    return parseOverviewJson(allocator, body_buf[0..body_writer.end]);
}

test "parseOverviewJson parses Slice 2A overview payload and paused state" {
    const raw =
        \\{"instance_id":"sourdough-main","company_name":"Acme Autonomous Co","agent_count":4,"active_shifts":1,"board_decision_count":2,"exception_count":1,"outcome_unknown_count":1,"dead_letter_count":0,"active_pauses":["company:all"]}
    ;
    const snap = try parseOverviewJson(std.testing.allocator, raw);
    try std.testing.expectEqualStrings("sourdough-main", snap.instanceId());
    try std.testing.expectEqualStrings("Acme Autonomous Co", snap.companyName());
    try std.testing.expectEqual(@as(u32, 4), snap.agent_count);
    try std.testing.expectEqual(@as(u32, 3), snap.totalEscalations());
    try std.testing.expect(snap.paused);

    var title_buf: [64]u8 = undefined;
    try std.testing.expectEqualStrings("Sourdough · Paused", formatTrayTitle(&title_buf, &snap));
}

test "EscalationTracker coalesces alerts and stays silent on calm or steady counts" {
    var tracker = EscalationTracker{};
    var calm = OverviewSnapshot{ .agent_count = 3 };
    calm.company_name_len = copyBounded(&calm.company_name, "Acme Co");
    try std.testing.expectEqual(@as(?EscalationAlert, null), tracker.evaluate(&calm));

    // Escalation arrives: 0 -> 2 decisions -> fires once
    var esc1 = calm;
    esc1.board_decision_count = 2;
    const a1 = tracker.evaluate(&esc1);
    try std.testing.expect(a1 != null);
    try std.testing.expect(std.mem.indexOf(u8, a1.?.title(), "2 items") != null);

    // Steady count on next poll -> silent
    try std.testing.expectEqual(@as(?EscalationAlert, null), tracker.evaluate(&esc1));

    // Partial approval reduces count 2 -> 1 -> silent
    var esc2 = esc1;
    esc2.board_decision_count = 1;
    try std.testing.expectEqual(@as(?EscalationAlert, null), tracker.evaluate(&esc2));

    // New outcome_unknown exception arrives -> fires coalesced update
    var esc3 = esc2;
    esc3.exception_count = 1;
    esc3.outcome_unknown_count = 1;
    const a3 = tracker.evaluate(&esc3);
    try std.testing.expect(a3 != null);
    try std.testing.expect(std.mem.indexOf(u8, a3.?.body(), "unconfirmed external action") != null);

    // Tray title reflects total count when unpaused
    var tbuf: [64]u8 = undefined;
    try std.testing.expectEqualStrings("Sourdough · 2", formatTrayTitle(&tbuf, &esc3));
}
