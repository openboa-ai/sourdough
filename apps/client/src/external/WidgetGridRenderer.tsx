import { Card, Notice, Skeleton, Stack } from "@openboa/yogurt";
import type { ConnectorViewResponse } from "../api/types";
import { ViewBlockRenderer } from "./ViewBlockRenderer";

export interface WidgetGridItem {
  id: string;
  title: string;
  layout: ConnectorViewResponse["layout"];
  span?: number;
  connectorName?: string;
  sourceLabel?: string;
  view: ConnectorViewResponse | null;
  loading?: boolean;
  error?: string | null;
  onRefresh: () => void;
}

function resolveSpan(
  item: WidgetGridItem,
  totalCount: number,
  autoHalfCount: number,
): 4 | 6 | 8 | 12 {
  if (item.span !== undefined) {
    if (item.span <= 4) return 4;
    if (item.span <= 6) return 6;
    if (item.span <= 8) return 8;
    return 12;
  }
  if (totalCount === 1) return 12;
  if (item.layout === "table" || item.layout === "series") return 12;
  // Avoid an orphaned half-width card when there is only one auto-sized compact panel.
  if (autoHalfCount === 1) return 12;
  return 6;
}

export function WidgetGridRenderer({ items }: { items: readonly WidgetGridItem[] }) {
  const autoHalfCount = items.filter(
    (it) => it.span === undefined && it.layout !== "table" && it.layout !== "series",
  ).length;

  return (
    <div className="sd-widget-grid">
      {items.map((item) => {
        const span = resolveSpan(item, items.length, autoHalfCount);
        return (
          <div key={item.id} className="sd-widget-cell" data-span={String(span)}>
            {item.view ? (
              <ViewBlockRenderer
                title={item.title}
                connectorName={item.connectorName}
                sourceLabel={item.sourceLabel}
                view={item.view}
                refreshing={Boolean(item.loading)}
                onRefresh={item.onRefresh}
              />
            ) : item.error ? (
              <Card title={item.title} description={item.sourceLabel}>
                <Notice tone="warning" title="Could not load widget panel">
                  {item.error}
                </Notice>
              </Card>
            ) : (
              <Card title={item.title} description={item.sourceLabel}>
                <Stack gap={8}>
                  <Skeleton label={`Loading ${item.title}`} lines={4} />
                </Stack>
              </Card>
            )}
          </div>
        );
      })}
    </div>
  );
}
