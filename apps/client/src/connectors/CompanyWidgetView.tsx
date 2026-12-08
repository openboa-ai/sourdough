import { useCallback, useEffect, useRef, useState } from "react";
import { Badge, Button, Card, EmptyResult, Inline, Notice, Stack, Text } from "@openboa/yogurt";
import type {
  AppViewRenderResponse,
  AppViewRenderedBlock,
  ConnectorViewResponse,
} from "../api/types";
import { WidgetGridRenderer, type WidgetGridItem } from "./WidgetGridRenderer";
import { useCompany } from "../state/companyStore";

const MIN_REFRESH_SECONDS = 5;
const MAX_REFRESH_SECONDS = 3600;

function normalizeRefreshSeconds(raw: number | null | undefined): number | undefined {
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw <= 0) return undefined;
  return Math.min(MAX_REFRESH_SECONDS, Math.max(MIN_REFRESH_SECONDS, Math.round(raw)));
}

function renderedBlockToView(block: AppViewRenderedBlock): ConnectorViewResponse | null {
  if (!block.data) return null;
  return {
    connector: block.connector ?? block.source_kind,
    view_id: block.view_id ?? block.id,
    layout: block.layout,
    cached_at_ns: block.cached_at_ns,
    stale: block.stale,
    data: block.data,
    error_hint: block.error_hint ?? undefined,
  };
}

export function CompanyWidgetView({
  widgetPath,
  embedded = false,
}: {
  widgetPath: string;
  embedded?: boolean;
}) {
  const { client, data, openRepoFile } = useCompany();
  const widget =
    data.repoWidgets.find((w) => w.path === widgetPath || w.id === widgetPath) ?? null;
  const [rendered, setRendered] = useState<AppViewRenderResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [renderError, setRenderError] = useState<string | null>(null);
  const seqRef = useRef(0);

  const hasWidget = widget !== null;
  const viewKey = widget?.id ?? widget?.path ?? widgetPath;
  const widgetSignature = widget
    ? JSON.stringify({
        id: widget.id,
        path: widget.path,
        title: widget.title,
        description: widget.description,
        parseError: widget.parseError ?? null,
        manifest: widget.manifest ?? null,
      })
    : "";

  const fetchRendered = useCallback(
    async (refresh = false) => {
      if (!client || !hasWidget) return;
      const seq = seqRef.current;
      setLoading(true);
      setRenderError(null);
      try {
        const res = await client.renderAppView(viewKey, refresh);
        if (seqRef.current !== seq) return;
        setRendered(res);
        setLoading(false);
      } catch (err) {
        if (seqRef.current !== seq) return;
        setRenderError(err instanceof Error ? err.message : "Could not render company view.");
        setLoading(false);
      }
    },
    [client, hasWidget, viewKey],
  );

  useEffect(() => {
    seqRef.current += 1;
    setRendered(null);
    setRenderError(null);
    void fetchRendered(false);
    return () => {
      seqRef.current += 1;
    };
  }, [widgetPath, data.status?.instance_id, widgetSignature, fetchRendered]);

  const refreshSeconds = normalizeRefreshSeconds(
    rendered?.refresh_seconds ?? widget?.manifest?.refresh_seconds,
  );

  useEffect(() => {
    if (!refreshSeconds) return;
    const timer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      // Periodic polling honors Plane 1 read-through TTL cache (refresh=false).
      void fetchRendered(false);
    }, refreshSeconds * 1000);
    return () => window.clearInterval(timer);
  }, [refreshSeconds, fetchRendered]);

  if (!widget) {
    return (
      <div className="sd-stage-inner">
        <Card title="Company widget not found">
          <EmptyResult empty={`No widget manifest found at '${widgetPath}'.`} />
        </Card>
      </div>
    );
  }

  const gridItems: WidgetGridItem[] = rendered
    ? rendered.blocks.map((block) => ({
        id: block.id,
        title: block.title,
        layout: block.layout,
        span: block.span ?? undefined,
        sourceLabel: block.source_label,
        view: renderedBlockToView(block),
        loading,
        error: block.error ?? null,
        onRefresh: () => void fetchRendered(true),
      }))
    : (widget.manifest?.blocks ?? []).map((block) => {
        const sourceLabel = !block.source
          ? "pending"
          : block.source.kind === "connector_view"
            ? `connector:${block.source.connector}/${block.source.view_id}`
            : block.source.kind === "repo_file"
              ? `/repo/${block.source.path}`
              : `core:${block.source.metric}`;
        return {
          id: block.id,
          title: block.title,
          layout: block.layout,
          span: block.span,
          sourceLabel,
          view: null,
          loading,
          error: renderError,
          onRefresh: () => void fetchRendered(true),
        };
      });

  const parseError = rendered?.parse_error ?? widget.parseError;

  const inner = (
    <Stack gap={16}>
      <Inline justify="between" align="center" gap={12} wrap>
        <Stack gap={4}>
          <Inline gap={8} align="center" wrap>
            {embedded ? (
              <h2 className="sd-md-h2" style={{ margin: 0 }}>
                {widget.title}
              </h2>
            ) : (
              <h1 className="sd-md-h1" style={{ margin: 0 }}>
                {widget.title}
              </h1>
            )}
            <Badge tone="brand" dot={false}>
              Company View
            </Badge>
            {refreshSeconds && (
              <Badge tone="neutral" dot={false}>
                Auto {refreshSeconds}s
              </Badge>
            )}
          </Inline>
          <Text variant="help">
            {widget.description ? `${widget.description} · ` : ""}
            {widget.path}
          </Text>
        </Stack>

        <Inline gap={8}>
          <Button
            size="compact"
            emphasis="quiet"
            onClick={() => openRepoFile(widget.path)}
          >
            View source
          </Button>
          <Button
            size="compact"
            emphasis="soft"
            onClick={() => void fetchRendered(true)}
          >
            Refresh all
          </Button>
        </Inline>
      </Inline>

      {parseError && (
        <Notice tone="warning" title="Widget manifest issue">
          {parseError}
        </Notice>
      )}

      {renderError && (
        <Notice tone="danger" title="View render failed">
          {renderError}
        </Notice>
      )}

      {gridItems.length > 0 && <WidgetGridRenderer items={gridItems} />}
    </Stack>
  );

  return embedded ? inner : <div className="sd-stage-inner">{inner}</div>;
}
