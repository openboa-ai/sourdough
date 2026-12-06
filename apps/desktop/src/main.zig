const std = @import("std");
const builtin = @import("builtin");
const runner = @import("runner");
const native_sdk = @import("native_sdk");
const watcher = @import("watcher.zig");

const use_macos_surface = builtin.os.tag == .macos and !builtin.is_test;

extern fn sourdough_macos_configure_surface() void;
extern fn sourdough_macos_set_appearance(mode: c_int) void;
extern fn sourdough_macos_start_window_drag() void;

fn macosConfigureSurface() void {
    if (comptime use_macos_surface) sourdough_macos_configure_surface();
}

fn macosSetAppearance(mode: c_int) void {
    if (comptime use_macos_surface) sourdough_macos_set_appearance(mode);
}

fn macosStartWindowDrag() void {
    if (comptime use_macos_surface) sourdough_macos_start_window_drag();
}

pub const panic = std.debug.FullPanic(native_sdk.debug.capturePanic);

pub const app_name = "sourdough-desktop";
pub const display_name = "Sourdough";
pub const bundle_id = "ai.openboa.sourdough.desktop";
pub const staged_dist_dir = "dist";
pub const sibling_dist_dir = "../client/dist";
pub const dist_override_env = "SOURDOUGH_CLIENT_DIST";
pub const server_url_override_env = "SOURDOUGH_SERVER_URL";

pub const watcher_timer_id: u64 = 1001;
pub const watcher_interval_ns: u64 = 15 * std.time.ns_per_s;

pub const cmd_open_board = "board.open";
pub const cmd_sync_now = "board.sync";
pub const cmd_switch_company = "board.switch_company";
pub const cmd_quit = "board.quit";

pub const bridge_set_watch_target = "sourdough.desktop.setWatchTarget";
pub const bridge_sync_tray = "sourdough.desktop.syncTray";
pub const bridge_set_appearance = "sourdough.desktop.setAppearance";
pub const bridge_start_window_drag = "sourdough.desktop.startWindowDrag";

pub const desktop_permissions = [_][]const u8{
    native_sdk.security.permission_notifications,
    native_sdk.security.permission_credentials,
    native_sdk.security.permission_command,
    native_sdk.security.permission_network,
};

pub const allowed_origins = [_][]const u8{
    "zero://app",
    "zero://inline",
    "http://127.0.0.1:5173",
};

pub const allowed_external_urls = [_][]const u8{
    "http://127.0.0.1:8080/*",
    "http://127.0.0.1:18080/*",
    "https://openboa.ai/*",
    "https://github.com/openboa-ai/*",
};

pub const security_policy = native_sdk.SecurityPolicy{
    .permissions = &desktop_permissions,
    .navigation = .{
        .allowed_origins = &allowed_origins,
        .external_links = .{
            .action = .open_system_browser,
            .allowed_urls = &allowed_external_urls,
        },
    },
};

const perm_network = [_][]const u8{native_sdk.security.permission_network};
const perm_notifications = [_][]const u8{native_sdk.security.permission_notifications};
const perm_credentials = [_][]const u8{native_sdk.security.permission_credentials};
const perm_command = [_][]const u8{native_sdk.security.permission_command};

pub const builtin_bridge_commands = [_]native_sdk.BridgeCommandPolicy{
    .{ .name = "native-sdk.os.openUrl", .permissions = &perm_network, .origins = &allowed_origins },
    .{ .name = "native-sdk.os.showNotification", .permissions = &perm_notifications, .origins = &allowed_origins },
    .{ .name = "native-sdk.credentials.set", .permissions = &perm_credentials, .origins = &allowed_origins },
    .{ .name = "native-sdk.credentials.get", .permissions = &perm_credentials, .origins = &allowed_origins },
    .{ .name = "native-sdk.credentials.delete", .permissions = &perm_credentials, .origins = &allowed_origins },
    .{ .name = "native-sdk.command.invoke", .permissions = &perm_command, .origins = &allowed_origins },
};

pub const builtin_bridge_policy = native_sdk.BridgePolicy{
    .enabled = true,
    .permissions = &desktop_permissions,
    .commands = &builtin_bridge_commands,
};

pub const app_bridge_commands = [_]native_sdk.BridgeCommandPolicy{
    .{ .name = bridge_set_watch_target, .permissions = &perm_network, .origins = &allowed_origins },
    .{ .name = bridge_sync_tray, .permissions = &perm_notifications, .origins = &allowed_origins },
    .{ .name = bridge_set_appearance, .permissions = &perm_command, .origins = &allowed_origins },
    .{ .name = bridge_start_window_drag, .permissions = &perm_command, .origins = &allowed_origins },
};

pub const app_bridge_policy = native_sdk.BridgePolicy{
    .enabled = true,
    .permissions = &desktop_permissions,
    .commands = &app_bridge_commands,
};

pub fn resolveFrontendSource(env_map: *std.process.Environ.Map, fallback_dist: []const u8) native_sdk.WebViewSource {
    const dist = if (env_map.get(dist_override_env)) |override|
        if (override.len > 0) override else fallback_dist
    else
        fallback_dist;

    return native_sdk.frontend.sourceFromEnv(env_map, .{
        .dist = dist,
        .entry = "index.html",
        .origin = "zero://app",
        .spa_fallback = true,
    });
}

fn dirHasIndex(io: std.Io, dir_path: []const u8) bool {
    var check_buf: [1200]u8 = undefined;
    const index_path = std.fmt.bufPrint(&check_buf, "{s}/index.html", .{dir_path}) catch return false;
    if (std.Io.Dir.cwd().access(io, index_path, .{})) |_| {
        return true;
    } else |_| {
        return false;
    }
}

pub fn candidateDistFromExePath(exe_path: []const u8, relative_suffix: []const u8, out_buf: []u8) ?[]const u8 {
    const exe_dir = std.fs.path.dirname(exe_path) orelse return null;
    // Walk up 2 levels from zig-out/bin/<exe> -> apps/desktop, or 1 level for macOS .app/Contents/MacOS/<exe>.
    if (std.mem.eql(u8, relative_suffix, "app_root_dist")) {
        const up1 = std.fs.path.dirname(exe_dir) orelse return null;
        const up2 = std.fs.path.dirname(up1) orelse return null;
        return std.fmt.bufPrint(out_buf, "{s}/dist", .{up2}) catch null;
    }
    if (std.mem.eql(u8, relative_suffix, "sibling_client_dist")) {
        const up1 = std.fs.path.dirname(exe_dir) orelse return null;
        const up2 = std.fs.path.dirname(up1) orelse return null;
        const up3 = std.fs.path.dirname(up2) orelse return null;
        return std.fmt.bufPrint(out_buf, "{s}/client/dist", .{up3}) catch null;
    }
    if (std.mem.eql(u8, relative_suffix, "bundle_resources_dist")) {
        const up1 = std.fs.path.dirname(exe_dir) orelse return null;
        return std.fmt.bufPrint(out_buf, "{s}/Resources/dist", .{up1}) catch null;
    }
    return std.fmt.bufPrint(out_buf, "{s}/dist", .{exe_dir}) catch null;
}

fn pickDefaultDist(io: std.Io, out_buf: []u8) []const u8 {
    if (dirHasIndex(io, staged_dist_dir)) return staged_dist_dir;
    if (dirHasIndex(io, sibling_dist_dir)) return sibling_dist_dir;

    var exe_buf: [1024]u8 = undefined;
    if (std.process.executablePath(io, &exe_buf)) |exe_len| {
        const exe_path = exe_buf[0..exe_len];
        const suffixes = [_][]const u8{
            "app_root_dist",
            "bundle_resources_dist",
            "sibling_client_dist",
            "exe_dir_dist",
        };
        for (suffixes) |suffix| {
            if (candidateDistFromExePath(exe_path, suffix, out_buf)) |cand| {
                if (dirHasIndex(io, cand)) return cand;
            }
        }
    } else |_| {}

    return sibling_dist_dir;
}

fn copySlice(dest: []u8, src: []const u8) usize {
    const n = @min(dest.len, src.len);
    @memcpy(dest[0..n], src[0..n]);
    return n;
}

const WatchTargetPayload = struct {
    base_url: ?[]const u8 = null,
    instance_id: ?[]const u8 = null,
    company_name: ?[]const u8 = null,
};

const AppearancePayload = struct {
    appearance: ?[]const u8 = null,
};

pub const DesktopApp = struct {
    allocator: std.mem.Allocator,
    io: ?std.Io = null,
    env_map: *std.process.Environ.Map,
    default_dist: []const u8,
    runtime_ptr: ?*native_sdk.Runtime = null,
    tray_installed: bool = false,
    poll_enabled: bool = true,
    watch_url_buf: [256]u8 = @splat(0),
    watch_url_len: usize = 0,
    watch_instance_buf: [64]u8 = @splat(0),
    watch_instance_len: usize = 0,
    tracker: watcher.EscalationTracker = .{},
    last_snapshot: watcher.OverviewSnapshot = .{},
    has_snapshot: bool = false,

    pub fn init(
        allocator: std.mem.Allocator,
        io: ?std.Io,
        env_map: *std.process.Environ.Map,
        default_dist: []const u8,
    ) DesktopApp {
        var self = DesktopApp{
            .allocator = allocator,
            .io = io,
            .env_map = env_map,
            .default_dist = default_dist,
        };
        const initial_url = if (env_map.get(server_url_override_env)) |v|
            if (v.len > 0) v else "http://127.0.0.1:8080"
        else
            "http://127.0.0.1:8080";
        self.watch_url_len = copySlice(&self.watch_url_buf, initial_url);
        return self;
    }

    pub fn watchUrl(self: *const DesktopApp) []const u8 {
        return self.watch_url_buf[0..self.watch_url_len];
    }

    pub fn watchInstanceId(self: *const DesktopApp) []const u8 {
        return self.watch_instance_buf[0..self.watch_instance_len];
    }

    pub fn app(self: *@This()) native_sdk.App {
        return .{
            .context = self,
            .name = app_name,
            .source = native_sdk.frontend.productionSource(.{
                .dist = self.default_dist,
                .entry = "index.html",
                .origin = "zero://app",
                .spa_fallback = true,
            }),
            .source_fn = source,
            .start_fn = onStart,
            .event_fn = onEvent,
            .stop_fn = onStop,
        };
    }

    pub fn bridgeHandlers(self: *@This()) [4]native_sdk.BridgeHandler {
        return .{
            .{
                .name = bridge_set_watch_target,
                .context = self,
                .invoke_fn = handleSetWatchTarget,
            },
            .{
                .name = bridge_sync_tray,
                .context = self,
                .invoke_fn = handleSyncTray,
            },
            .{
                .name = bridge_set_appearance,
                .context = self,
                .invoke_fn = handleSetAppearance,
            },
            .{
                .name = bridge_start_window_drag,
                .context = self,
                .invoke_fn = handleStartWindowDrag,
            },
        };
    }

    fn source(context: *anyopaque) anyerror!native_sdk.WebViewSource {
        const self: *@This() = @ptrCast(@alignCast(context));
        return resolveFrontendSource(self.env_map, self.default_dist);
    }

    fn onStart(context: *anyopaque, runtime: *native_sdk.Runtime) anyerror!void {
        const self: *@This() = @ptrCast(@alignCast(context));
        self.runtime_ptr = runtime;
        // Ensure primary WebView exists prior to initial load so native chrome and appearance hooks bind cleanly.
        runtime.options.platform.services.setWebViewLayer(1, "main", 0) catch {};
        macosConfigureSurface();
        self.installTray(runtime);
        if (self.poll_enabled) {
            runtime.startTimer(watcher_timer_id, watcher_interval_ns, true) catch {};
            self.pollOverview(runtime);
        }
    }

    fn onStop(context: *anyopaque, runtime: *native_sdk.Runtime) anyerror!void {
        const self: *@This() = @ptrCast(@alignCast(context));
        runtime.cancelTimer(watcher_timer_id) catch {};
        self.runtime_ptr = null;
    }

    fn onEvent(context: *anyopaque, runtime: *native_sdk.Runtime, event: native_sdk.Event) anyerror!void {
        const self: *@This() = @ptrCast(@alignCast(context));
        self.runtime_ptr = runtime;
        switch (event) {
            .command => |cmd| {
                if (std.mem.eql(u8, cmd.name, cmd_open_board)) {
                    runtime.showWindow(1) catch {};
                    runtime.focusWindow(1) catch {};
                } else if (std.mem.eql(u8, cmd.name, cmd_sync_now)) {
                    if (self.poll_enabled) self.pollOverview(runtime);
                    runtime.emitWindowEvent(1, "sourdough:sync", "{}") catch {};
                } else if (std.mem.eql(u8, cmd.name, cmd_switch_company)) {
                    runtime.showWindow(1) catch {};
                    runtime.focusWindow(1) catch {};
                    runtime.emitWindowEvent(1, "sourdough:switch_company", "{}") catch {};
                } else if (std.mem.eql(u8, cmd.name, cmd_quit)) {
                    runtime.quitApp() catch {};
                }
            },
            .lifecycle => |lc| {
                if (lc == .activate) {
                    if (self.poll_enabled) self.pollOverview(runtime);
                    runtime.emitWindowEvent(1, "sourdough:sync", "{}") catch {};
                }
            },
            .timer => |tm| {
                if (tm.id == watcher_timer_id and self.poll_enabled) {
                    self.pollOverview(runtime);
                }
            },
            else => {},
        }
    }

    fn installTray(self: *@This(), runtime: *native_sdk.Runtime) void {
        const items = [_]native_sdk.platform.TrayMenuItem{
            .{ .id = 1, .label = "Sourdough — Connecting...", .enabled = false },
            .{ .id = 2, .separator = true },
            .{ .id = 3, .label = "Open Board", .command = cmd_open_board },
            .{ .id = 4, .label = "Sync now", .command = cmd_sync_now },
            .{ .id = 5, .label = "Switch company...", .command = cmd_switch_company },
            .{ .id = 6, .separator = true },
            .{ .id = 7, .label = "Quit Sourdough", .command = cmd_quit },
        };
        runtime.createTray(.{
            .title = display_name,
            .tooltip = "Sourdough",
            .visible = true,
            .items = &items,
            .activation_command = cmd_open_board,
        }) catch return;
        self.tray_installed = true;
    }

    pub fn applyOverviewSnapshot(self: *@This(), runtime: *native_sdk.Runtime, snap: watcher.OverviewSnapshot) void {
        self.last_snapshot = snap;
        self.has_snapshot = true;

        if (self.tray_installed) {
            var title_buf: [64]u8 = undefined;
            const title = watcher.formatTrayTitle(&title_buf, &snap);
            runtime.updateTrayTitle(title) catch {};

            var summary_buf: [128]u8 = undefined;
            const summary = watcher.formatTraySummary(&summary_buf, &snap);
            const items = [_]native_sdk.platform.TrayMenuItem{
                .{ .id = 1, .label = summary, .enabled = false },
                .{ .id = 2, .separator = true },
                .{ .id = 3, .label = "Open Board", .command = cmd_open_board },
                .{ .id = 4, .label = "Sync now", .command = cmd_sync_now },
                .{ .id = 5, .label = "Switch company...", .command = cmd_switch_company },
                .{ .id = 6, .separator = true },
                .{ .id = 7, .label = "Quit Sourdough", .command = cmd_quit },
            };
            runtime.updateTrayMenu(&items) catch {};
        }

        if (self.tracker.evaluate(&snap)) |alert| {
            runtime.showNotification(.{
                .id = watcher.escalation_notification_id,
                .title = alert.title(),
                .subtitle = alert.subtitle(),
                .body = alert.body(),
                .action_label = "Open Board",
                .action_command = cmd_open_board,
            }) catch {};
        }
    }

    fn pollOverview(self: *@This(), runtime: *native_sdk.Runtime) void {
        const io = self.io orelse return;
        const target_url = self.watchUrl();
        if (target_url.len == 0) return;

        var cred_buf: [512]u8 = undefined;
        var token: ?[]const u8 = null;
        const iid = self.watchInstanceId();
        if (iid.len > 0) {
            token = runtime.getCredential(.{
                .service = bundle_id,
                .account = iid,
            }, &cred_buf) catch null;
        }

        const snap = watcher.fetchOverview(self.allocator, io, target_url, token) catch return;
        self.applyOverviewSnapshot(runtime, snap);
    }

    fn handleSetWatchTarget(
        context: *anyopaque,
        invocation: native_sdk.bridge.Invocation,
        output: []u8,
    ) anyerror![]const u8 {
        const self: *@This() = @ptrCast(@alignCast(context));
        const parsed = try std.json.parseFromSlice(
            WatchTargetPayload,
            self.allocator,
            invocation.request.payload,
            .{ .ignore_unknown_fields = true },
        );
        defer parsed.deinit();

        const p = parsed.value;
        if (p.base_url) |url| {
            const trimmed = std.mem.trimEnd(u8, url, "/");
            if (!watcher.isAllowedControlPlaneUrl(trimmed)) {
                return error.InvalidControlPlaneUrl;
            }
            if (!std.mem.eql(u8, self.watchUrl(), trimmed)) {
                self.watch_url_len = copySlice(&self.watch_url_buf, trimmed);
                self.tracker.reset();
            }
        }
        if (p.instance_id) |iid| {
            if (!std.mem.eql(u8, self.watchInstanceId(), iid)) {
                self.watch_instance_len = copySlice(&self.watch_instance_buf, iid);
                self.tracker.reset();
            }
        }
        if (self.runtime_ptr) |rt| {
            if (self.poll_enabled) self.pollOverview(rt);
        }
        return std.fmt.bufPrint(output, "{{\"ok\":true}}", .{});
    }

    fn handleSyncTray(
        context: *anyopaque,
        invocation: native_sdk.bridge.Invocation,
        output: []u8,
    ) anyerror![]const u8 {
        const self: *@This() = @ptrCast(@alignCast(context));
        const snap = try watcher.parseOverviewJson(self.allocator, invocation.request.payload);
        if (self.runtime_ptr) |rt| {
            self.applyOverviewSnapshot(rt, snap);
        }
        return std.fmt.bufPrint(output, "{{\"ok\":true}}", .{});
    }

    fn handleSetAppearance(
        context: *anyopaque,
        invocation: native_sdk.bridge.Invocation,
        output: []u8,
    ) anyerror![]const u8 {
        const self: *@This() = @ptrCast(@alignCast(context));
        const parsed = try std.json.parseFromSlice(
            AppearancePayload,
            self.allocator,
            invocation.request.payload,
            .{ .ignore_unknown_fields = true },
        );
        defer parsed.deinit();

        const raw = parsed.value.appearance orelse "system";
        var scheme: native_sdk.platform.WindowColorScheme = .system;
        var mode: c_int = 0;
        if (std.mem.eql(u8, raw, "light")) {
            scheme = .light;
            mode = 1;
        } else if (std.mem.eql(u8, raw, "dark")) {
            scheme = .dark;
            mode = 2;
        }

        if (self.runtime_ptr) |rt| {
            rt.options.platform.services.setWindowColorScheme(1, scheme) catch {};
        }
        macosSetAppearance(mode);
        return std.fmt.bufPrint(output, "{{\"ok\":true,\"appearance\":\"{s}\"}}", .{raw});
    }

    fn handleStartWindowDrag(
        context: *anyopaque,
        invocation: native_sdk.bridge.Invocation,
        output: []u8,
    ) anyerror![]const u8 {
        _ = context;
        _ = invocation;
        macosStartWindowDrag();
        return std.fmt.bufPrint(output, "{{\"ok\":true}}", .{});
    }
};

pub fn main(init: std.process.Init) !void {
    var dist_buf: [1024]u8 = undefined;
    const default_dist = pickDefaultDist(init.io, &dist_buf);
    var desktop = DesktopApp.init(
        std.heap.page_allocator,
        init.io,
        init.environ_map,
        default_dist,
    );
    var handlers = desktop.bridgeHandlers();
    const dispatcher = native_sdk.BridgeDispatcher{
        .policy = app_bridge_policy,
        .registry = .{ .handlers = &handlers },
    };

    try runner.runWithOptions(desktop.app(), .{
        .app_name = display_name,
        .window_title = display_name,
        .bundle_id = bundle_id,
        .security = security_policy,
        .builtin_bridge = builtin_bridge_policy,
        .bridge = dispatcher,
    }, init);
}

test {
    _ = watcher;
}

test "production frontend source pins zero://app with SPA fallback" {
    var env = std.process.Environ.Map.init(std.testing.allocator);
    defer env.deinit();

    const src = resolveFrontendSource(&env, staged_dist_dir);
    try std.testing.expectEqual(native_sdk.WebViewSourceKind.assets, src.kind);
    const assets = src.asset_options.?;
    try std.testing.expectEqualStrings(staged_dist_dir, assets.root_path);
    try std.testing.expectEqualStrings("index.html", assets.entry);
    try std.testing.expectEqualStrings("zero://app", assets.origin);
    try std.testing.expect(assets.spa_fallback);
}

test "dev server env overrides production bundle for HMR" {
    var env = std.process.Environ.Map.init(std.testing.allocator);
    defer env.deinit();
    try env.put("NATIVE_SDK_FRONTEND_URL", "http://127.0.0.1:5173/");

    const src = resolveFrontendSource(&env, staged_dist_dir);
    try std.testing.expectEqual(native_sdk.WebViewSourceKind.url, src.kind);
    try std.testing.expectEqualStrings("http://127.0.0.1:5173/", src.bytes);
}

test "candidateDistFromExePath resolves desktop dist regardless of working directory" {
    var buf: [256]u8 = undefined;
    const dev_dist = candidateDistFromExePath(
        "/opt/sourdough/apps/desktop/zig-out/bin/sourdough-desktop",
        "app_root_dist",
        &buf,
    ).?;
    try std.testing.expectEqualStrings("/opt/sourdough/apps/desktop/dist", dev_dist);

    const sibling = candidateDistFromExePath(
        "/opt/sourdough/apps/desktop/zig-out/bin/sourdough-desktop",
        "sibling_client_dist",
        &buf,
    ).?;
    try std.testing.expectEqualStrings("/opt/sourdough/apps/client/dist", sibling);

    const bundle = candidateDistFromExePath(
        "/Applications/Sourdough.app/Contents/MacOS/sourdough-desktop",
        "bundle_resources_dist",
        &buf,
    ).?;
    try std.testing.expectEqualStrings("/Applications/Sourdough.app/Contents/Resources/dist", bundle);
}

test "SOURDOUGH_CLIENT_DIST overrides relative bundle path" {
    var env = std.process.Environ.Map.init(std.testing.allocator);
    defer env.deinit();
    try env.put(dist_override_env, "/opt/sourdough/client/dist");

    const src = resolveFrontendSource(&env, staged_dist_dir);
    try std.testing.expectEqual(native_sdk.WebViewSourceKind.assets, src.kind);
    try std.testing.expectEqualStrings("/opt/sourdough/client/dist", src.asset_options.?.root_path);
}

test "security policy pins origins, scopes external browser URLs, and grants required permissions" {
    try std.testing.expect(native_sdk.security.allowsOrigin(&allowed_origins, "zero://app"));
    try std.testing.expect(native_sdk.security.allowsOrigin(&allowed_origins, "zero://inline"));
    try std.testing.expect(native_sdk.security.allowsOrigin(&allowed_origins, "http://127.0.0.1:5173"));
    try std.testing.expect(!native_sdk.security.allowsOrigin(&allowed_origins, "https://untrusted.example"));

    try std.testing.expect(native_sdk.security.hasPermissions(&desktop_permissions, &.{
        native_sdk.security.permission_notifications,
        native_sdk.security.permission_credentials,
        native_sdk.security.permission_command,
        native_sdk.security.permission_network,
    }));

    try std.testing.expect(native_sdk.security.allowsExternalUrl(
        security_policy.navigation.external_links,
        "http://127.0.0.1:8080/v1/admin/connectors/crm/oauth/start",
    ));
    try std.testing.expect(native_sdk.security.allowsExternalUrl(
        security_policy.navigation.external_links,
        "https://openboa.ai/docs",
    ));
    try std.testing.expect(!native_sdk.security.allowsExternalUrl(
        security_policy.navigation.external_links,
        "https://evil.example/phish",
    ));
}

test "builtin and app bridge policies allowlist expected commands strictly on pinned origins" {
    try std.testing.expect(builtin_bridge_policy.allows("native-sdk.os.openUrl", "zero://app"));
    try std.testing.expect(builtin_bridge_policy.allows("native-sdk.os.showNotification", "zero://app"));
    try std.testing.expect(builtin_bridge_policy.allows("native-sdk.credentials.get", "zero://app"));
    try std.testing.expect(builtin_bridge_policy.allows("native-sdk.credentials.set", "zero://app"));
    try std.testing.expect(builtin_bridge_policy.allows("native-sdk.credentials.delete", "zero://app"));
    try std.testing.expect(builtin_bridge_policy.allows("native-sdk.command.invoke", "zero://app"));
    try std.testing.expect(!builtin_bridge_policy.allows("native-sdk.credentials.get", "https://untrusted.example"));
    try std.testing.expect(!builtin_bridge_policy.allows("native-sdk.os.revealPath", "zero://app"));

    try std.testing.expect(app_bridge_policy.allows(bridge_set_watch_target, "zero://app"));
    try std.testing.expect(app_bridge_policy.allows(bridge_sync_tray, "zero://app"));
    try std.testing.expect(app_bridge_policy.allows(bridge_set_appearance, "zero://app"));
    try std.testing.expect(app_bridge_policy.allows(bridge_start_window_drag, "zero://app"));
    try std.testing.expect(!app_bridge_policy.allows(bridge_set_watch_target, "https://untrusted.example"));
    try std.testing.expect(!app_bridge_policy.allows(bridge_set_appearance, "https://untrusted.example"));
    try std.testing.expect(!app_bridge_policy.allows(bridge_start_window_drag, "https://untrusted.example"));
}

test "DesktopApp installs tray, updates badge, coalesces escalation notifications, and routes commands" {
    var env = std.process.Environ.Map.init(std.testing.allocator);
    defer env.deinit();

    var desktop = DesktopApp.init(std.testing.allocator, null, &env, staged_dist_dir);
    desktop.poll_enabled = false;

    const harness = try native_sdk.TestHarness().createWithCredentials(
        std.testing.allocator,
        .{ .size = native_sdk.geometry.SizeF.init(1360, 860), .scale_factor = 2.0 },
    );
    defer harness.destroy(std.testing.allocator);

    const app_iface = desktop.app();
    try harness.start(app_iface);
    try std.testing.expect(desktop.tray_installed);

    // Apply overview snapshot with 2 Board decisions -> tray title updates and 1 notification fires
    const snap1 = try watcher.parseOverviewJson(
        std.testing.allocator,
        "{\"instance_id\":\"acme\",\"company_name\":\"Acme Co\",\"agent_count\":4,\"board_decision_count\":2,\"exception_count\":0,\"outcome_unknown_count\":0,\"dead_letter_count\":0}",
    );
    desktop.applyOverviewSnapshot(&harness.runtime, snap1);
    try std.testing.expectEqualStrings("Sourdough · 2", harness.null_platform.lastTrayTitle());
    try std.testing.expectEqual(@as(usize, 1), harness.null_platform.notificationCount());

    // Steady snapshot does not fire duplicate notification
    desktop.applyOverviewSnapshot(&harness.runtime, snap1);
    try std.testing.expectEqual(@as(usize, 1), harness.null_platform.notificationCount());

    // Tray command board.sync emits sourdough:sync WebView event
    const events_before = harness.null_platform.windowEventCount();
    try app_iface.event(&harness.runtime, .{ .command = .{ .name = cmd_sync_now, .source = .tray } });
    try std.testing.expectEqual(events_before + 1, harness.null_platform.windowEventCount());
    try std.testing.expectEqualStrings("sourdough:sync", harness.null_platform.lastWindowEventName());

    // Tray command board.switch_company emits sourdough:switch_company WebView event
    try app_iface.event(&harness.runtime, .{ .command = .{ .name = cmd_switch_company, .source = .tray } });
    try std.testing.expectEqualStrings("sourdough:switch_company", harness.null_platform.lastWindowEventName());

    // Per-instance OS Keychain isolation
    try harness.runtime.setCredential(.{ .service = bundle_id, .account = "acme", .secret = "tok-acme" });
    var cred_buf: [64]u8 = undefined;
    const loaded = (try harness.runtime.getCredential(.{ .service = bundle_id, .account = "acme" }, &cred_buf)).?;
    try std.testing.expectEqualStrings("tok-acme", loaded);
    try std.testing.expectEqual(@as(?[]const u8, null), try harness.runtime.getCredential(.{ .service = bundle_id, .account = "other" }, &cred_buf));

    try harness.stop(app_iface);
}
