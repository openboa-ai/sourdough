import type { SourdoughAdminClient } from "../api/client";
import type {
  CompanyWidgetBlockSpec,
  CompanyWidgetManifest,
  LoadedRepoWidget,
  RepoFileEntry,
} from "../api/types";

const WIDGET_PREFIX = "company/widgets/";
const ALLOWED_LAYOUTS = new Set(["metrics", "table", "series", "json", "markdown", "progress"]);
export const MIN_WIDGET_REFRESH_SECONDS = 5;
export const MAX_WIDGET_REFRESH_SECONDS = 3600;

export function clampWidgetRefreshSeconds(raw: unknown): number | undefined {
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw <= 0) {
    return undefined;
  }
  return Math.min(MAX_WIDGET_REFRESH_SECONDS, Math.max(MIN_WIDGET_REFRESH_SECONDS, Math.round(raw)));
}

function titleFromPath(path: string): string {
  const base = path.slice(WIDGET_PREFIX.length).replace(/\.json$/i, "");
  return base
    .split(/[-_]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

function parseBlock(raw: unknown, idx: number): CompanyWidgetBlockSpec | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const obj = raw as Record<string, unknown>;
  const layout = typeof obj.layout === "string" && ALLOWED_LAYOUTS.has(obj.layout) ? obj.layout : null;
  const srcRaw = obj.source;
  if (!layout || !srcRaw || typeof srcRaw !== "object" || Array.isArray(srcRaw)) return null;
  const src = srcRaw as Record<string, unknown>;
  let source: CompanyWidgetBlockSpec["source"] | null = null;
  if (
    src.kind === "connector_view" &&
    typeof src.connector === "string" &&
    src.connector.trim() &&
    typeof src.view_id === "string" &&
    src.view_id.trim()
  ) {
    source = {
      kind: "connector_view",
      connector: src.connector.trim(),
      view_id: src.view_id.trim(),
    };
  } else if (src.kind === "repo_file" && typeof src.path === "string" && src.path.trim()) {
    source = {
      kind: "repo_file",
      path: src.path.trim().replace(/^\/+/, ""),
      format: src.format === "markdown" ? "markdown" : src.format === "json" ? "json" : undefined,
    };
  }
  if (!source) return null;
  const spanNum = typeof obj.span === "number" && Number.isFinite(obj.span) ? obj.span : undefined;
  return {
    id: typeof obj.id === "string" && obj.id.trim() ? obj.id.trim() : `block_${idx + 1}`,
    title: typeof obj.title === "string" && obj.title.trim() ? obj.title.trim() : `Panel ${idx + 1}`,
    layout: layout as CompanyWidgetBlockSpec["layout"],
    span: spanNum,
    source,
  };
}

export function parseCompanyWidgetManifest(path: string, rawJson: string): LoadedRepoWidget {
  const fallbackTitle = titleFromPath(path);
  let parsed: unknown;
  try {
    parsed = JSON.parse(rawJson);
  } catch (err) {
    return {
      path,
      title: fallbackTitle,
      manifest: null,
      parseError: `Invalid widget JSON: ${err instanceof Error ? err.message : "parse error"}`,
    };
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return {
      path,
      title: fallbackTitle,
      manifest: null,
      parseError: "Widget manifest must be a JSON object.",
    };
  }
  const obj = parsed as Record<string, unknown>;
  const rawBlocks = Array.isArray(obj.blocks) ? obj.blocks : [];
  const blocks = rawBlocks
    .map((b, idx) => parseBlock(b, idx))
    .filter((b): b is CompanyWidgetBlockSpec => b !== null);
  const title = typeof obj.title === "string" && obj.title.trim() ? obj.title.trim() : fallbackTitle;
  const description = typeof obj.description === "string" ? obj.description.trim() : undefined;
  const refreshSeconds = clampWidgetRefreshSeconds(obj.refresh_seconds);
  const manifest: CompanyWidgetManifest = {
    version: typeof obj.version === "number" ? obj.version : 1,
    id: typeof obj.id === "string" ? obj.id : undefined,
    title,
    description,
    refresh_seconds: refreshSeconds,
    blocks,
  };
  return {
    path,
    title,
    description,
    manifest,
    parseError: blocks.length === 0 ? "Widget manifest declares no valid declarative blocks." : undefined,
  };
}

export async function discoverRepoWidgets(
  api: SourdoughAdminClient,
  repoFiles: readonly RepoFileEntry[],
  opts?: { signal?: AbortSignal },
): Promise<LoadedRepoWidget[]> {
  const paths = repoFiles
    .filter(
      (f) =>
        f.kind === "file" &&
        f.path.startsWith(WIDGET_PREFIX) &&
        f.path.endsWith(".json") &&
        !f.path.slice(WIDGET_PREFIX.length).includes("/"),
    )
    .map((f) => f.path)
    .sort();
  if (paths.length === 0) return [];
  const settled = await Promise.all(
    paths.map(async (path): Promise<LoadedRepoWidget> => {
      try {
        const file = await api.readRepoFile(path, "main", opts);
        return parseCompanyWidgetManifest(path, file.content);
      } catch (err) {
        return {
          path,
          title: titleFromPath(path),
          manifest: null,
          parseError: err instanceof Error ? err.message : "Could not load widget manifest.",
        };
      }
    }),
  );
  return settled;
}
