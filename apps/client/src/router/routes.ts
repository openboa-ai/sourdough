import type {
  AppearanceMode,
  AppsTabId,
  CompanyTabId,
  DecisionsMode,
  EmployeeDeskTab,
  FleetLayoutMode,
  LegacyWorkspaceId,
  RepoTabMode,
  Route,
  SystemSectionId,
  WorkspaceId,
  WorkViewMode,
} from "../api/types";

const STRING_SEARCH_KEYS = [
  "ws",
  "tab",
  "mode",
  "view",
  "section",
  "widget",
  "work",
  "agent",
  "employee",
  "diff",
  "route",
  "app",
  "shift",
  "connector",
  "oauth_connector",
  "code",
  "state",
  "path",
  "filter",
  "parent",
  "selected",
  "sidebar",
  "desktop",
] as const;

export interface RootSearch {
  ws?: string | undefined;
  tab?: string | undefined;
  mode?: string | undefined;
  view?: string | undefined;
  section?: string | undefined;
  widget?: string | undefined;
  work?: string | undefined;
  agent?: string | undefined;
  employee?: string | undefined;
  diff?: string | undefined;
  route?: string | undefined;
  app?: string | undefined;
  shift?: string | undefined;
  connector?: string | undefined;
  oauth_connector?: string | undefined;
  code?: string | undefined;
  state?: string | undefined;
  path?: string | undefined;
  filter?: string | undefined;
  parent?: string | undefined;
  selected?: string | undefined;
  theme?: AppearanceMode | undefined;
  sidebar?: string | undefined;
  desktop?: string | undefined;
}

export type SourdoughRouteLocation =
  | { to: "/"; search: RootSearch }
  | { to: "/decisions"; search: RootSearch }
  | { to: "/missions"; search: RootSearch }
  | { to: "/work/$workId"; params: { workId: string }; search: RootSearch }
  | { to: "/work/new"; search: RootSearch }
  | { to: "/employees/$agentId"; params: { agentId: string }; search: RootSearch }
  | { to: "/ceo"; search: RootSearch }
  | { to: "/diff/$workId"; params: { workId: string }; search: RootSearch }
  | { to: "/shifts/$shiftId"; params: { shiftId: string }; search: RootSearch }
  | { to: "/charter"; search: RootSearch }
  | { to: "/apps"; search: RootSearch }
  | { to: "/apps/connect"; search: RootSearch }
  | { to: "/apps/$connectorName/settings"; params: { connectorName: string }; search: RootSearch }
  | {
      to: "/apps/$connectorName/views/$viewId";
      params: { connectorName: string; viewId: string };
      search: RootSearch;
    }
  | { to: "/apps/widgets/$widgetPath"; params: { widgetPath: string }; search: RootSearch }
  | { to: "/finance"; search: RootSearch }
  | { to: "/repo"; search: RootSearch }
  | { to: "/system"; search: RootSearch }
  | { to: "/oauth/callback"; search: RootSearch };

export interface OAuthCallbackLocation {
  pathname: string;
  connector: string | null;
  code: string;
  state: string;
}

function parseAppearanceParam(raw: string | undefined): AppearanceMode | undefined {
  if (raw === "light" || raw === "dark") return raw;
  return undefined;
}

function parseWorkView(raw: string | undefined): WorkViewMode | undefined {
  if (raw === "list" || raw === "board" || raw === "dag" || raw === "routines") return raw;
  if (raw === "flow") return "dag";
  if (raw === "tree") return "list";
  return undefined;
}

function parseCompanyTab(raw: string | undefined): CompanyTabId | undefined {
  if (raw === "desks" || raw === "effectiveness" || raw === "readiness") return raw;
  return undefined;
}

function parseFleetLayoutMode(raw: string | undefined): FleetLayoutMode | undefined {
  if (raw === "floor" || raw === "grid") return raw;
  return undefined;
}

function parseDecisionsMode(raw: string | undefined): DecisionsMode | undefined {
  if (raw === "action" || raw === "updates") return raw;
  return undefined;
}

function parseAppsTab(raw: string | undefined): AppsTabId | undefined {
  if (raw === "views" || raw === "connectors" || raw === "outbox") return raw;
  return undefined;
}

function parseEmployeeDeskTab(raw: string | undefined): EmployeeDeskTab | undefined {
  if (
    raw === "overview" ||
    raw === "cycles" ||
    raw === "files" ||
    raw === "authority" ||
    raw === "direct"
  ) {
    return raw;
  }
  return undefined;
}

function parseRepoMode(raw: string | undefined): RepoTabMode | undefined {
  if (raw === "files" || raw === "branches" || raw === "history") return raw;
  return undefined;
}

function parseSystemSection(raw: string | undefined): SystemSectionId | undefined {
  if (raw === "settings" || raw === "policies" || raw === "audit" || raw === "backup") return raw;
  return undefined;
}

function safeDecodeSegment(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

function compactSearch(raw: RootSearch): RootSearch {
  const out: RootSearch = {};
  for (const key of STRING_SEARCH_KEYS) {
    const val = raw[key];
    if (typeof val === "string" && val.length > 0) {
      out[key] = val;
    }
  }
  if (raw.theme === "light" || raw.theme === "dark") {
    out.theme = raw.theme;
  }
  return out;
}

function readRawStringEntries(raw: unknown): Map<string, string> {
  const map = new Map<string, string>();
  if (typeof raw !== "object" || raw === null) return map;
  for (const [key, value] of Object.entries(raw)) {
    if (typeof value === "string" && value.length > 0) {
      map.set(key, value);
    }
  }
  return map;
}

/**
 * Lossless URLSearchParams-based search parser so OAuth codes, numeric IDs, and
 * shell flags never undergo JSON coercion.
 */
export function parseSourdoughSearch(searchStr: string): Record<string, string> {
  const params = new URLSearchParams(searchStr);
  const result: Record<string, string> = {};
  for (const [key, value] of params.entries()) {
    if (!(key in result)) {
      result[key] = value;
    }
  }
  return result;
}

export function stringifySourdoughSearch(search: object): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(search)) {
    if (typeof value === "string" && value.length > 0) {
      params.set(key, value);
    }
  }
  const encoded = params.toString();
  return encoded ? `?${encoded}` : "";
}

export function validateRootSearch(raw: unknown): RootSearch {
  const entries = readRawStringEntries(raw);
  const out: RootSearch = {};
  for (const key of STRING_SEARCH_KEYS) {
    const val = entries.get(key);
    if (val !== undefined) {
      out[key] = val;
    }
  }
  const theme = parseAppearanceParam(entries.get("theme"));
  if (theme !== undefined) {
    out.theme = theme;
  }
  return out;
}

export function extractOAuthCallback(
  pathname: string,
  search: RootSearch,
): OAuthCallbackLocation | null {
  const isCallbackPath = pathname.replace(/\/+$/, "").endsWith("/oauth/callback");
  const connector = search.connector ?? search.oauth_connector ?? null;
  const code = search.code;
  const state = search.state;
  if (!code || !state || (!isCallbackPath && !connector)) {
    return null;
  }
  return { pathname: pathname || "/", connector, code, state };
}

export function routeToParentWorkspace(route: Route, stack: readonly Route[]): WorkspaceId {
  switch (route.kind) {
    case "company":
    case "employee":
    case "direct_ceo":
    case "charter":
      return "company";
    case "decisions":
      return "decisions";
    case "missions":
    case "work_detail":
    case "work_new":
      return "missions";
    case "apps":
    case "app_view":
    case "company_widget":
    case "app_connect":
    case "app_settings":
      return "apps";
    case "finance":
      return "finance";
    case "repo":
      return "repo";
    case "system":
      return "system";
    case "diff_review":
    case "shift_trace": {
      for (let i = stack.length - 2; i >= 0; i -= 1) {
        const ancestor = stack[i];
        if (ancestor && ancestor.kind !== "diff_review" && ancestor.kind !== "shift_trace") {
          return routeToParentWorkspace(ancestor, stack.slice(0, i + 1));
        }
      }
      return "company";
    }
  }
}

export function isFullscreenRoute(route: Route): boolean {
  return (
    route.kind === "work_detail" ||
    route.kind === "work_new" ||
    route.kind === "employee" ||
    route.kind === "direct_ceo" ||
    route.kind === "diff_review" ||
    route.kind === "shift_trace" ||
    route.kind === "charter" ||
    route.kind === "app_connect" ||
    route.kind === "app_settings"
  );
}

/**
 * Stable React key for route-frame transitions: changes across distinct pages/entities,
 * but stays stable across intra-workspace tab/view/filter switches so focus and state stay intact.
 */
export function routeFrameKey(route: Route): string {
  switch (route.kind) {
    case "work_detail":
    case "diff_review":
      return `${route.kind}:${route.workId}`;
    case "work_new":
      return `work_new:${route.parentId ?? ""}`;
    case "employee":
      return `employee:${route.agentId}`;
    case "shift_trace":
      return `shift_trace:${route.shiftId}`;
    case "charter":
      return `charter:${route.agentId ?? ""}`;
    case "app_view":
      return `app_view:${route.connectorName}:${route.viewId}`;
    case "company_widget":
      return `company_widget:${route.widgetPath}`;
    case "app_settings":
      return `app_settings:${route.connectorName}`;
    default:
      return route.kind;
  }
}

function normalizeRouteEntries(route: Route): Array<[string, unknown]> {
  return Object.entries(route)
    .filter(([, value]) => value !== undefined)
    .sort(([a], [b]) => a.localeCompare(b));
}

export function routesEqual(a: Route | undefined, b: Route | undefined): boolean {
  if (!a || !b) return a === b;
  return JSON.stringify(normalizeRouteEntries(a)) === JSON.stringify(normalizeRouteEntries(b));
}

export function normalizeWorkspaceRoute(ws: LegacyWorkspaceId): Route {
  switch (ws) {
    case "briefings":
    case "decisions":
      return { kind: "decisions" };
    case "work":
    case "missions":
      return { kind: "missions" };
    case "flow":
      return { kind: "missions", view: "dag" };
    case "app":
    case "apps":
      return { kind: "apps" };
    case "repository":
    case "repo":
      return { kind: "repo" };
    case "finance":
      return { kind: "finance" };
    case "system":
      return { kind: "system" };
    case "company":
      return { kind: "company" };
  }
}

export function routeToLocation(route: Route): SourdoughRouteLocation {
  switch (route.kind) {
    case "company":
      return { to: "/", search: compactSearch({ tab: route.tab, mode: route.mode }) };
    case "decisions":
      return {
        to: "/decisions",
        search: compactSearch({ mode: route.mode, selected: route.selectedId }),
      };
    case "missions":
      return { to: "/missions", search: compactSearch({ view: route.view }) };
    case "work_detail":
      return { to: "/work/$workId", params: { workId: route.workId }, search: {} };
    case "work_new":
      return { to: "/work/new", search: compactSearch({ parent: route.parentId }) };
    case "employee":
      return {
        to: "/employees/$agentId",
        params: { agentId: route.agentId },
        search: compactSearch({ tab: route.tab }),
      };
    case "direct_ceo":
      return { to: "/ceo", search: {} };
    case "diff_review":
      return { to: "/diff/$workId", params: { workId: route.workId }, search: {} };
    case "shift_trace":
      return {
        to: "/shifts/$shiftId",
        params: { shiftId: route.shiftId },
        search: compactSearch({ agent: route.agentId }),
      };
    case "charter":
      return { to: "/charter", search: compactSearch({ agent: route.agentId }) };
    case "apps":
      return { to: "/apps", search: compactSearch({ tab: route.tab }) };
    case "app_connect":
      return { to: "/apps/connect", search: {} };
    case "app_settings":
      return {
        to: "/apps/$connectorName/settings",
        params: { connectorName: route.connectorName },
        search: {},
      };
    case "app_view":
      return {
        to: "/apps/$connectorName/views/$viewId",
        params: { connectorName: route.connectorName, viewId: route.viewId },
        search: {},
      };
    case "company_widget":
      return {
        to: "/apps/widgets/$widgetPath",
        params: { widgetPath: route.widgetPath },
        search: {},
      };
    case "finance":
      return { to: "/finance", search: {} };
    case "repo":
      return {
        to: "/repo",
        search: compactSearch({ path: route.path, mode: route.mode, filter: route.filter }),
      };
    case "system":
      return { to: "/system", search: compactSearch({ section: route.section }) };
  }
}

function resolveSystemOrPromotedApps(search: RootSearch): Route {
  if (search.section === "apps") {
    return {
      kind: "apps",
      tab: search.tab === "outbox" ? "outbox" : "connectors",
    };
  }
  return {
    kind: "system",
    section: parseSystemSection(search.section),
  };
}

function resolveRootWorkspaceFromSearch(search: RootSearch): Route {
  switch (search.ws) {
    case "flow":
      return { kind: "missions", view: "dag" };
    case "work":
    case "missions":
      return { kind: "missions", view: parseWorkView(search.view) };
    case "briefings":
    case "decisions":
      return {
        kind: "decisions",
        mode: search.mode === "updates" ? "updates" : undefined,
        ...(search.selected ? { selectedId: search.selected } : {}),
      };
    case "app":
    case "apps":
      return { kind: "apps", tab: parseAppsTab(search.tab) };
    case "system":
      return resolveSystemOrPromotedApps(search);
    case "finance":
      return { kind: "finance" };
    case "repo":
    case "repository":
      return {
        kind: "repo",
        path: search.path,
        mode: parseRepoMode(search.mode),
        filter: search.filter,
      };
    default:
      return {
        kind: "company",
        tab: parseCompanyTab(search.tab),
        mode: parseFleetLayoutMode(search.mode),
      };
  }
}

function resolveLegacyNamedRoute(root: Route, search: RootSearch): Route[] | null {
  switch (search.route) {
    case "direct_ceo":
      return [root, { kind: "direct_ceo" }];
    case "work_new":
      return [{ kind: "missions" }, { kind: "work_new", parentId: search.parent }];
    case "app_connect":
      return [{ kind: "apps" }, { kind: "app_connect" }];
    case "charter":
      return [root, { kind: "charter", agentId: search.agent }];
    default:
      return null;
  }
}

function resolveLegacyOverlayFromSearch(root: Route, search: RootSearch): Route[] | null {
  if (search.diff) return [root, { kind: "diff_review", workId: search.diff }];
  if (search.work) return [{ kind: "missions" }, { kind: "work_detail", workId: search.work }];
  if (search.employee) {
    return [
      { kind: "company" },
      { kind: "employee", agentId: search.employee, tab: parseEmployeeDeskTab(search.tab) },
    ];
  }
  if (search.shift) {
    return [root, { kind: "shift_trace", shiftId: search.shift, agentId: search.agent }];
  }
  const named = resolveLegacyNamedRoute(root, search);
  if (named) return named;
  if (search.widget) {
    return [
      { kind: "apps", tab: "views" },
      { kind: "company_widget", widgetPath: search.widget },
    ];
  }
  if (search.app) {
    return [
      { kind: "apps", tab: "connectors" },
      {
        kind: "app_view",
        connectorName: search.app,
        viewId: search.view ?? "__summary__",
      },
    ];
  }
  return null;
}

function resolveAppsSubpath(normalizedPath: string, segments: readonly string[]): Route | null {
  if (normalizedPath.startsWith("/apps/widgets/")) {
    const rawWidget = normalizedPath.slice("/apps/widgets/".length);
    if (rawWidget) {
      return { kind: "company_widget", widgetPath: safeDecodeSegment(rawWidget) };
    }
  }
  if (segments.length === 2 && segments[1] === "connect") {
    return { kind: "app_connect" };
  }
  if (segments.length === 3 && segments[1] && segments[2] === "settings") {
    return { kind: "app_settings", connectorName: safeDecodeSegment(segments[1]) };
  }
  if (segments.length === 4 && segments[1] && segments[2] === "views" && segments[3]) {
    return {
      kind: "app_view",
      connectorName: safeDecodeSegment(segments[1]),
      viewId: safeDecodeSegment(segments[3]),
    };
  }
  return null;
}

function resolveStaticPathname(normalizedPath: string, search: RootSearch): Route | null {
  switch (normalizedPath) {
    case "/decisions":
      return {
        kind: "decisions",
        mode: parseDecisionsMode(search.mode),
        ...(search.selected ? { selectedId: search.selected } : {}),
      };
    case "/missions":
      return { kind: "missions", view: parseWorkView(search.view) };
    case "/work/new":
      return { kind: "work_new", parentId: search.parent };
    case "/ceo":
      return { kind: "direct_ceo" };
    case "/charter":
      return { kind: "charter", agentId: search.agent };
    case "/apps":
      return { kind: "apps", tab: parseAppsTab(search.tab) };
    case "/finance":
      return { kind: "finance" };
    case "/repo":
      return {
        kind: "repo",
        path: search.path,
        mode: parseRepoMode(search.mode),
        filter: search.filter,
      };
    case "/system":
      return resolveSystemOrPromotedApps(search);
    case "/oauth/callback":
      return { kind: "company" };
    default:
      return null;
  }
}

function resolveDynamicPathname(normalizedPath: string, search: RootSearch): Route | null {
  const segments = normalizedPath.split("/").filter(Boolean);
  if (segments[0] === "apps") {
    return resolveAppsSubpath(normalizedPath, segments);
  }
  if (segments.length !== 2 || !segments[1]) return null;
  const id = safeDecodeSegment(segments[1]);
  switch (segments[0]) {
    case "work":
      return { kind: "work_detail", workId: id };
    case "employees":
      return { kind: "employee", agentId: id, tab: parseEmployeeDeskTab(search.tab) };
    case "diff":
      return { kind: "diff_review", workId: id };
    case "shifts":
      return { kind: "shift_trace", shiftId: id, agentId: search.agent };
    default:
      return null;
  }
}

function defaultParentForRoute(route: Route): Route | null {
  switch (route.kind) {
    case "work_detail":
    case "work_new":
      return { kind: "missions" };
    case "employee":
    case "direct_ceo":
    case "diff_review":
    case "shift_trace":
    case "charter":
      return { kind: "company" };
    case "app_connect":
      return { kind: "apps" };
    case "app_settings":
    case "app_view":
      return { kind: "apps", tab: "connectors" };
    case "company_widget":
      return { kind: "apps", tab: "views" };
    default:
      return null;
  }
}

export function resolveRouteStackFromLocation(pathname: string, search: RootSearch): Route[] {
  const normalizedPath = pathname.replace(/\/+$/, "") || "/";
  if (normalizedPath === "/") {
    const root = resolveRootWorkspaceFromSearch(search);
    return resolveLegacyOverlayFromSearch(root, search) ?? [root];
  }
  const matched =
    resolveStaticPathname(normalizedPath, search) ?? resolveDynamicPathname(normalizedPath, search);
  if (!matched) {
    return [{ kind: "company" }];
  }
  const parent = defaultParentForRoute(matched);
  return parent ? [parent, matched] : [matched];
}

export function locationToRoute(pathname: string, search: RootSearch): Route {
  const stack = resolveRouteStackFromLocation(pathname, search);
  return stack[stack.length - 1] ?? { kind: "company" };
}

function parseHrefParts(searchOrHref: string): { pathname: string; search: RootSearch } {
  const trimmed = searchOrHref.trim();
  if (!trimmed || trimmed.startsWith("?")) {
    return {
      pathname: "/",
      search: validateRootSearch(parseSourdoughSearch(trimmed)),
    };
  }
  try {
    const url = new URL(trimmed, "http://sourdough.local");
    return {
      pathname: url.pathname || "/",
      search: validateRootSearch(parseSourdoughSearch(url.search)),
    };
  } catch {
    return {
      pathname: "/",
      search: validateRootSearch(parseSourdoughSearch(trimmed)),
    };
  }
}

export function resolveInitialRouteStack(searchOrHref: string): Route[] {
  const { pathname, search } = parseHrefParts(searchOrHref);
  return resolveRouteStackFromLocation(pathname, search);
}
