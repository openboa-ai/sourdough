import { useCallback, useEffect, useRef, useState } from "react";
import { Badge, Button, Card, EmptyResult, Inline, Notice, Stack, Text } from "@openboa/yogurt";
import type { CompanyWidgetBlockSpec, ConnectorViewResponse } from "../api/types";
import { clampWidgetRefreshSeconds } from "./repoWidgets";
import { WidgetGridRenderer, type WidgetGridItem } from "./WidgetGridRenderer";
import { useCompany } from "../state/companyStore";

interface ResolvedBlockState {
  view: ConnectorViewResponse | null;
  error: string | null;
  loading: boolean;
}

export function CompanyWidgetView({ widgetPath }: { widgetPath: string }) {
  const { client, data, openRepoFile } = useCompany();
  const widget = data.repoWidgets.find((w) => w.path === widgetPath) ?? null;
  const [blockStates, setBlockStates] = useState<Record<string, ResolvedBlockState>>({});
  const seqRef = useRef(0);

  const fetchBlock = useCallback(
    async (block: CompanyWidgetBlockSpec, refresh = false) => {
      if (!client) return;
      const seq = seqRef.current;
      setBlockStates((prev) => ({
        ...prev,
        [block.id]: {
          view: prev[block.id]?.view ?? null,
          error: null,
          loading: true,
        },
      }));
      try {
        let view: ConnectorViewResponse;
        if (block.source.kind === "connector_view") {
          const res = await client.fetchConnectorView(
            block.source.connector,
            block.source.view_id,
            refresh,
          );
          view = { ...res, layout: block.layout || res.layout };
        } else {
          const file = await client.readRepoFile(block.source.path, "main");
          const isMd =
            block.layout === "markdown" ||
            block.source.format === "markdown" ||
            /\.(?:md|markdown)$/i.test(block.source.path);
          let parsedData: Record<string, unknown>;
          if (isMd) {
            parsedData = { markdown: file.content };
          } else {
            const raw: unknown = JSON.parse(file.content);
            parsedData =
              raw && typeof raw === "object" && !Array.isArray(raw)
                ? (raw as Record<string, unknown>)
                : { items: Array.isArray(raw) ? raw : [raw] };
          }
          view = {
            connector: "repo",
            view_id: block.source.path,
            layout: block.layout,
            cached_at_ns: Date.now() * 1_000_000,
            stale: false,
            data: parsedData,
          };
        }
        if (seqRef.current !== seq) return;
        setBlockStates((prev) => ({
          ...prev,
          [block.id]: { view, error: null, loading: false },
        }));
      } catch (err) {
        if (seqRef.current !== seq) return;
        setBlockStates((prev) => ({
          ...prev,
          [block.id]: {
            view: prev[block.id]?.view ?? null,
            error: err instanceof Error ? err.message : "Could not load widget block.",
            loading: false,
          },
        }));
      }
    },
    [client],
  );

  const refreshAllBlocks = useCallback(
    async (refresh = false) => {
      if (!widget?.manifest) return;
      await Promise.all(widget.manifest.blocks.map((block) => fetchBlock(block, refresh)));
    },
    [widget, fetchBlock],
  );

  useEffect(() => {
    seqRef.current += 1;
    setBlockStates({});
    void refreshAllBlocks(false);
    return () => {
      seqRef.current += 1;
    };
  }, [widgetPath, data.status?.instance_id, refreshAllBlocks]);

  const clampedRefreshSeconds = clampWidgetRefreshSeconds(widget?.manifest?.refresh_seconds);

  useEffect(() => {
    if (!clampedRefreshSeconds) return;
    const timer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      // Periodic polling honors Plane 1 read-through TTL cache (refresh=false).
      void refreshAllBlocks(false);
    }, clampedRefreshSeconds * 1000);
    return () => window.clearInterval(timer);
  }, [clampedRefreshSeconds, refreshAllBlocks]);

  if (!widget) {
    return (
      <div className="sd-stage-inner">
        <Card title="Company widget not found">
          <EmptyResult empty={`No widget manifest found at '${widgetPath}'.`} />
        </Card>
      </div>
    );
  }

  const manifest = widget.manifest;
  const gridItems: WidgetGridItem[] = (manifest?.blocks ?? []).map((block) => {
    const st = blockStates[block.id];
    const sourceLabel =
      block.source.kind === "connector_view"
        ? `connector:${block.source.connector}`
        : `repo:${block.source.path}`;
    return {
      id: block.id,
      title: block.title,
      layout: block.layout,
      span: block.span,
      sourceLabel,
      view: st?.view ?? null,
      loading: st?.loading ?? false,
      error: st?.error ?? null,
      onRefresh: () => void fetchBlock(block, true),
    };
  });

  return (
    <div className="sd-stage-inner">
      <Stack gap={16}>
        <Inline justify="between" align="center" gap={12} wrap>
          <Stack gap={4}>
            <Inline gap={8} align="center" wrap>
              <h1 className="sd-md-h1" style={{ margin: 0 }}>
                {widget.title}
              </h1>
              <Badge tone="brand" dot={false}>
                Company Widget
              </Badge>
              {clampedRefreshSeconds && (
                <Badge tone="neutral" dot={false}>
                  Auto {clampedRefreshSeconds}s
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
              onClick={() => void refreshAllBlocks(true)}
            >
              Refresh all
            </Button>
          </Inline>
        </Inline>

        {widget.parseError && (
          <Notice tone="warning" title="Widget manifest issue">
            {widget.parseError}
          </Notice>
        )}

        {gridItems.length > 0 && <WidgetGridRenderer items={gridItems} />}
      </Stack>
    </div>
  );
}
