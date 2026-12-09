import { Badge, Button, Card, EmptyResult, Inline, Notice, Stack, Text } from "@openboa/yogurt";
import { QueryClientContext, useQuery } from "@tanstack/react-query";
import { useContext, useRef, useState } from "react";
import type {
  AppViewRenderedBlock,
  AppViewRenderResponse,
  CompanyWidgetBlockSpec,
  ConnectorViewResponse,
  LoadedRepoWidget,
} from "../api/types";
import { useCompany } from "../state/companyStore";
import { COMPANY_WIDGET_QUERY_ROOT, createSourdoughQueryClient } from "../state/queryKeys";
import { type WidgetGridItem, WidgetGridRenderer } from "./WidgetGridRenderer";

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
    ...(block.error_hint !== null && block.error_hint !== undefined
      ? { error_hint: block.error_hint }
      : {}),
  };
}

function formatManifestBlockSource(block: CompanyWidgetBlockSpec): string {
  if (!block.source) return "pending";
  if (block.source.kind === "connector_view") {
    return `connector:${block.source.connector}/${block.source.view_id}`;
  }
  if (block.source.kind === "repo_file") {
    return `/repo/${block.source.path}`;
  }
  return `core:${block.source.metric}`;
}

function buildWidgetSignature(widget: LoadedRepoWidget | null): string {
  if (!widget) return "";
  return JSON.stringify({
    id: widget.id,
    path: widget.path,
    title: widget.title,
    description: widget.description,
    parseError: widget.parseError ?? null,
    manifest: widget.manifest ?? null,
  });
}

function buildGridItems(params: {
  rendered: AppViewRenderResponse | null;
  widget: LoadedRepoWidget;
  loading: boolean;
  renderError: string | null;
  onRefresh: () => void;
}): WidgetGridItem[] {
  const { rendered, widget, loading, renderError, onRefresh } = params;
  if (rendered) {
    return rendered.blocks.map((block) => ({
      id: block.id,
      title: block.title,
      layout: block.layout,
      ...(block.span !== null && block.span !== undefined ? { span: block.span } : {}),
      sourceLabel: block.source_label,
      view: renderedBlockToView(block),
      loading,
      error: block.error ?? null,
      onRefresh,
    }));
  }
  return (widget.manifest?.blocks ?? []).map((block) => ({
    id: block.id,
    title: block.title,
    layout: block.layout,
    ...(block.span !== undefined ? { span: block.span } : {}),
    sourceLabel: formatManifestBlockSource(block),
    view: null,
    loading,
    error: renderError,
    onRefresh,
  }));
}

function formatRenderError(error: unknown): string | null {
  if (!error) return null;
  return error instanceof Error ? error.message : "Could not render company view.";
}

function CompanyWidgetHeader({
  widget,
  embedded,
  refreshSeconds,
  onOpenSource,
  onRefresh,
}: {
  widget: LoadedRepoWidget;
  embedded: boolean;
  refreshSeconds: number | undefined;
  onOpenSource: () => void;
  onRefresh: () => void;
}) {
  return (
    <Inline justify="between" align="center" gap={12} wrap>
      <Stack gap={4}>
        <Inline gap={8} align="center" wrap>
          {embedded ? (
            <h2 className="sd-md-h2 sd-m-0">{widget.title}</h2>
          ) : (
            <h1 className="sd-md-h1 sd-m-0">{widget.title}</h1>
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
        <Button size="compact" emphasis="quiet" onClick={onOpenSource}>
          View source
        </Button>
        <Button size="compact" emphasis="soft" onClick={onRefresh}>
          Refresh all
        </Button>
      </Inline>
    </Inline>
  );
}

export function CompanyWidgetView({
  widgetPath,
  embedded = false,
}: {
  widgetPath: string;
  embedded?: boolean;
}) {
  const { baseUrl, client, data, openRepoFile } = useCompany();
  const contextQueryClient = useContext(QueryClientContext);
  const [fallbackQueryClient] = useState(() => createSourdoughQueryClient());
  const queryClient = contextQueryClient ?? fallbackQueryClient;
  const forceRefreshRef = useRef(false);

  const widget = data.repoWidgets.find((w) => w.path === widgetPath || w.id === widgetPath) ?? null;
  const hasWidget = widget !== null;
  const viewKey = widget?.id ?? widget?.path ?? widgetPath;
  const widgetSignature = buildWidgetSignature(widget);
  const manifestRefreshSeconds = widget?.manifest?.refresh_seconds;

  const widgetQuery = useQuery<AppViewRenderResponse>(
    {
      queryKey: [
        ...COMPANY_WIDGET_QUERY_ROOT,
        baseUrl ?? "",
        data.status?.instance_id ?? "",
        viewKey,
        widgetSignature,
      ],
      queryFn: () => {
        if (!client) {
          return Promise.reject(new Error("Not connected."));
        }
        const refresh = forceRefreshRef.current;
        forceRefreshRef.current = false;
        return client.renderAppView(viewKey, refresh);
      },
      enabled: Boolean(client) && hasWidget,
      retry: false,
      staleTime: 0,
      refetchInterval: (query) => {
        const seconds = normalizeRefreshSeconds(
          query.state.data?.refresh_seconds ?? manifestRefreshSeconds,
        );
        return seconds ? seconds * 1000 : false;
      },
      refetchIntervalInBackground: false,
    },
    queryClient,
  );

  const rendered = widgetQuery.data ?? null;
  const loading = widgetQuery.isFetching;
  const renderError = formatRenderError(widgetQuery.error);

  const handleManualRefresh = () => {
    if (!client || !hasWidget) return;
    forceRefreshRef.current = true;
    void widgetQuery.refetch();
  };

  const refreshSeconds = normalizeRefreshSeconds(
    rendered?.refresh_seconds ?? manifestRefreshSeconds,
  );

  if (!widget) {
    return (
      <div className="sd-stage-inner">
        <Card title="Company widget not found">
          <EmptyResult empty={`No widget manifest found at '${widgetPath}'.`} />
        </Card>
      </div>
    );
  }

  const gridItems = buildGridItems({
    rendered,
    widget,
    loading,
    renderError,
    onRefresh: handleManualRefresh,
  });
  const parseError = rendered?.parse_error ?? widget.parseError;

  const inner = (
    <Stack gap={16}>
      <CompanyWidgetHeader
        widget={widget}
        embedded={embedded}
        refreshSeconds={refreshSeconds}
        onOpenSource={() => openRepoFile(widget.path)}
        onRefresh={handleManualRefresh}
      />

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
