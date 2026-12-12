export const SURFACE_IDS = ["briefing", "company", "work", "audit", "settings"] as const;
export type SurfaceId = (typeof SURFACE_IDS)[number];

export interface ParsedRoute {
  readonly slug: string | null;
  readonly surface: SurfaceId;
}

function parseSurfaceSegment(segment: string | undefined): SurfaceId {
  if (segment === "company") return "company";
  if (segment === "work") return "work";
  if (segment === "audit") return "audit";
  if (segment === "settings") return "settings";
  return "briefing";
}

export function parseLocationPath(pathname: string): ParsedRoute {
  const parts = pathname
    .split("/")
    .map((p) => p.trim())
    .filter((p) => p.length > 0);
  if (parts.length === 0) {
    return { slug: null, surface: "briefing" };
  }
  const slug = parts[0] ?? null;
  const surface = parseSurfaceSegment(parts[1]);
  return { slug, surface };
}

export function buildSurfaceHref(slug: string, surface: SurfaceId): string {
  if (surface === "briefing") return `/${encodeURIComponent(slug)}`;
  return `/${encodeURIComponent(slug)}/${surface}`;
}

export function readCurrentRoute(): ParsedRoute {
  return parseLocationPath(window.location.pathname);
}

export function navigateToRoute(slug: string, surface: SurfaceId): void {
  const href = buildSurfaceHref(slug, surface);
  if (window.location.pathname !== href) {
    window.history.pushState({}, "", href);
  }
}

export function subscribePopstate(onChange: (route: ParsedRoute) => void): () => void {
  const handler = () => {
    onChange(parseLocationPath(window.location.pathname));
  };
  window.addEventListener("popstate", handler);
  return () => {
    window.removeEventListener("popstate", handler);
  };
}

export function consumeBootstrapTokenFromFragment(): string | null {
  const rawHash = window.location.hash;
  if (!rawHash.startsWith("#")) return null;
  const params = new URLSearchParams(rawHash.slice(1));
  const token = params.get("bootstrap-token");
  if (!token) return null;
  window.history.replaceState({}, "", window.location.pathname + window.location.search);
  return token;
}
