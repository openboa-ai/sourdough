const std = @import("std");
const runner = @import("runner");
const native_sdk = @import("native_sdk");

pub const panic = std.debug.FullPanic(native_sdk.debug.capturePanic);

pub const app_name = "sourdough-desktop";
pub const display_name = "Sourdough";
pub const bundle_id = "ai.openboa.sourdough.desktop";
pub const staged_dist_dir = "dist";
pub const sibling_dist_dir = "../client/dist";
pub const dist_override_env = "SOURDOUGH_CLIENT_DIST";

pub const allowed_origins = [_][]const u8{
    "zero://app",
    "zero://inline",
    "http://127.0.0.1:5173",
};

pub const security_policy = native_sdk.SecurityPolicy{
    .permissions = &.{},
    .navigation = .{
        .allowed_origins = &allowed_origins,
        .external_links = .{
            .action = .deny,
        },
    },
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

fn pickDefaultDist(io: std.Io) []const u8 {
    if (std.Io.Dir.cwd().access(io, "dist/index.html", .{})) |_| {
        return staged_dist_dir;
    } else |_| {
        return sibling_dist_dir;
    }
}

const DesktopApp = struct {
    env_map: *std.process.Environ.Map,
    default_dist: []const u8,

    fn app(self: *@This()) native_sdk.App {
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
        };
    }

    fn source(context: *anyopaque) anyerror!native_sdk.WebViewSource {
        const self: *@This() = @ptrCast(@alignCast(context));
        return resolveFrontendSource(self.env_map, self.default_dist);
    }
};

pub fn main(init: std.process.Init) !void {
    var app = DesktopApp{
        .env_map = init.environ_map,
        .default_dist = pickDefaultDist(init.io),
    };
    try runner.runWithOptions(app.app(), .{
        .app_name = display_name,
        .window_title = display_name,
        .bundle_id = bundle_id,
        .security = security_policy,
    }, init);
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

test "SOURDOUGH_CLIENT_DIST overrides relative bundle path" {
    var env = std.process.Environ.Map.init(std.testing.allocator);
    defer env.deinit();
    try env.put(dist_override_env, "/opt/sourdough/client/dist");

    const src = resolveFrontendSource(&env, staged_dist_dir);
    try std.testing.expectEqual(native_sdk.WebViewSourceKind.assets, src.kind);
    try std.testing.expectEqualStrings("/opt/sourdough/client/dist", src.asset_options.?.root_path);
}

test "navigation security policy pins origins and denies external links" {
    try std.testing.expect(native_sdk.security.allowsOrigin(&allowed_origins, "zero://app"));
    try std.testing.expect(native_sdk.security.allowsOrigin(&allowed_origins, "zero://inline"));
    try std.testing.expect(native_sdk.security.allowsOrigin(&allowed_origins, "http://127.0.0.1:5173"));
    try std.testing.expect(!native_sdk.security.allowsOrigin(&allowed_origins, "https://untrusted.example"));
    try std.testing.expect(!native_sdk.security.allowsOrigin(&allowed_origins, "http://192.168.1.50:5173"));
    try std.testing.expect(!native_sdk.security.allowsExternalUrl(
        security_policy.navigation.external_links,
        "https://example.com/",
    ));
}
