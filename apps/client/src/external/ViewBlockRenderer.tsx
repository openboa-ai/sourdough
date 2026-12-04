import type { DataColumn, DataRow, Fact, Reading } from "@openboa/yogurt";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { Card } from "@openboa/yogurt/card";
import { Chart } from "@openboa/yogurt/chart";
import { CodeBlock } from "@openboa/yogurt/code-block";
import { DataTable } from "@openboa/yogurt/data-table";
import { Inline } from "@openboa/yogurt/inline";
import { Notice } from "@openboa/yogurt/notice";
import { RecordFacts } from "@openboa/yogurt/record-facts";
import { Stack } from "@openboa/yogurt/stack";
import { Text } from "@openboa/yogurt/text";
import type { ConnectorViewResponse } from "../api/types";
import { formatNsDateTime } from "../state/format";

interface ViewBlockRendererProps {
  title: string;
  connectorName?: string;
  view: ConnectorViewResponse;
  refreshing?: boolean;
  onRefresh: () => void;
}

function asMetricsFacts(data: Record<string, unknown>): Fact[] {
  const items = Array.isArray(data.items) ? data.items : null;
  if (items) {
    return items.map((entry, idx) => {
      const obj = (entry && typeof entry === "object" ? entry : {}) as Record<string, unknown>;
      return {
        id: String(obj.id ?? obj.label ?? idx),
        label: String(obj.label ?? `Metric ${idx + 1}`),
        value: String(obj.value ?? "—"),
        unit: typeof obj.unit === "string" ? obj.unit : undefined,
      };
    });
  }
  return Object.entries(data).map(([key, val]) => ({
    id: key,
    label: key,
    value: typeof val === "object" && val !== null ? JSON.stringify(val) : String(val ?? "—"),
  }));
}

function asTable(data: Record<string, unknown>): { columns: DataColumn[]; rows: DataRow[] } {
  const rawRows = Array.isArray(data.rows)
    ? data.rows
    : Array.isArray(data.items)
      ? data.items
      : [];
  const rawCols = Array.isArray(data.columns) ? data.columns : null;
  const colIds: string[] = rawCols
    ? rawCols.map((c) =>
        typeof c === "string"
          ? c
          : String((c as Record<string, unknown>).id ?? (c as Record<string, unknown>).key ?? ""),
      )
    : rawRows.length > 0 && typeof rawRows[0] === "object" && rawRows[0] !== null
      ? Object.keys(rawRows[0] as Record<string, unknown>)
      : [];

  const columns: DataColumn[] = colIds.filter(Boolean).map((id) => {
    const match = rawCols?.find(
      (c) => typeof c === "object" && c !== null && (c as Record<string, unknown>).id === id,
    ) as Record<string, unknown> | undefined;
    return {
      id,
      label: typeof match?.label === "string" ? match.label : id,
      numeric: Boolean(match?.numeric),
    };
  });

  const rows: DataRow[] = rawRows.map((entry, idx) => {
    const obj = (entry && typeof entry === "object" ? entry : {}) as Record<string, unknown>;
    const cells: Record<string, string> = {};
    for (const col of columns) {
      const val = obj[col.id];
      cells[col.id] =
        typeof val === "object" && val !== null ? JSON.stringify(val) : String(val ?? "—");
    }
    return { id: String(obj.id ?? idx), cells };
  });

  return { columns, rows };
}

function asSeries(data: Record<string, unknown>): {
  series: string;
  unit: string;
  points: Reading[];
} {
  const rawPoints = Array.isArray(data.points)
    ? data.points
    : Array.isArray(data.series)
      ? data.series
      : [];
  const points: Reading[] = rawPoints.map((pt, idx) => {
    const obj = (pt && typeof pt === "object" ? pt : {}) as Record<string, unknown>;
    const num = typeof obj.value === "number" ? obj.value : Number(obj.y ?? obj.value);
    return {
      id: String(obj.id ?? obj.label ?? idx),
      label: String(obj.label ?? obj.x ?? `#${idx + 1}`),
      value: Number.isFinite(num) ? num : null,
    };
  });
  return {
    series: typeof data.series_name === "string" ? data.series_name : "Series",
    unit: typeof data.unit === "string" ? data.unit : "",
    points,
  };
}

export function ViewBlockRenderer({
  title,
  connectorName,
  view,
  refreshing = false,
  onRefresh,
}: ViewBlockRendererProps) {
  const asOf = formatNsDateTime(view.cached_at_ns);
  const resolvedConnector =
    view.connector ??
    (view as { connector_name?: string }).connector_name ??
    connectorName ??
    "app";
  const source = `connector:${resolvedConnector}`;

  return (
    <Card
      title={title}
      description={`${source} · layout: ${view.layout}`}
      headerAction={
        <Inline gap={8} align="center">
          <Badge tone={view.stale ? "warning" : "success"} dot>
            {view.stale ? "Stale cache" : "Fresh"}
          </Badge>
          <Button
            size="compact"
            emphasis="soft"
            pending={refreshing}
            pendingLabel="Refreshing"
            onClick={onRefresh}
          >
            Refresh
          </Button>
        </Inline>
      }
    >
      <Stack gap={12}>
        {view.stale && (
          <Notice
            tone="warning"
            title="Showing last cached read-through snapshot"
          >
            {view.error_hint ?? "Upstream refresh returned an error; cached data preserved."}
          </Notice>
        )}

        {view.layout === "metrics" && (
          <RecordFacts
            facts={asMetricsFacts(view.data)}
            source={source}
            asOf={asOf}
          />
        )}

        {view.layout === "table" && (() => {
          const { columns, rows } = asTable(view.data);
          if (!columns.length) {
            return <Text variant="help">No tabular rows returned by connector view.</Text>;
          }
          return (
            <div className="sd-table-scroll">
              <DataTable caption={`${title} (${source})`} columns={columns} rows={rows} />
            </div>
          );
        })()}

        {view.layout === "series" && (() => {
          const parsed = asSeries(view.data);
          return (
            <Chart
              title={title}
              series={parsed.series}
              unit={parsed.unit}
              points={parsed.points}
              source={source}
              asOf={asOf}
            />
          );
        })()}

        {view.layout === "json" && (
          <CodeBlock code={JSON.stringify(view.data, null, 2)} language="json" />
        )}

        <Text variant="meta">Cached at {asOf}</Text>
      </Stack>
    </Card>
  );
}
