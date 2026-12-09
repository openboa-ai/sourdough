import type {
  ChartSeries,
  DataColumn,
  DataRow,
  Fact,
  ProgressComparisonItem,
  Reading,
} from "@openboa/yogurt";
import { MarkdownView } from "@openboa/yogurt/agent-kit";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { Card } from "@openboa/yogurt/card";
import { Chart } from "@openboa/yogurt/chart";
import { CodeBlock } from "@openboa/yogurt/code-block";
import { DataTable } from "@openboa/yogurt/data-table";
import { Inline } from "@openboa/yogurt/inline";
import { Notice } from "@openboa/yogurt/notice";
import { Progress } from "@openboa/yogurt/progress";
import { RecordFacts } from "@openboa/yogurt/record-facts";
import { Stack } from "@openboa/yogurt/stack";
import { Text } from "@openboa/yogurt/text";
import type { ConnectorViewResponse, JsonObject } from "../api/types";
import { formatNsDateTime } from "../state/format";

export interface ViewBlockRendererProps {
  title: string;
  connectorName?: string;
  sourceLabel?: string;
  view: ConnectorViewResponse;
  refreshing?: boolean;
  onRefresh: () => void;
}

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function toJsonObject(value: unknown): JsonObject {
  return isJsonObject(value) ? value : {};
}

/**
 * Normalize leading ASCII hyphen-minus on signed numeric values to typographic minus (U+2212).
 */
export function formatSignedMinus(raw: unknown): string {
  if (raw === null || raw === undefined) return "—";
  const str = String(raw);
  return str.replace(/(^|\s)-(?=\d|\$)/g, "$1\u2212");
}

function classifyDeltaDirection(delta: string): "up" | "down" | "flat" {
  const trimmed = delta.trim();
  if (trimmed.startsWith("+") || trimmed.startsWith("▲")) return "up";
  if (trimmed.startsWith("-") || trimmed.startsWith("\u2212") || trimmed.startsWith("▼")) {
    return "down";
  }
  return "flat";
}

function formatMetricDelta(raw: unknown): string | null {
  if (raw === undefined || raw === null) return null;
  const trimmed = String(raw).trim();
  return trimmed === "" ? null : formatSignedMinus(raw);
}

function toMetricFact(entry: unknown, idx: number): Fact {
  const obj = toJsonObject(entry);
  const id = String(obj.id ?? obj.label ?? idx);
  const formattedVal = formatSignedMinus(obj.value ?? "—");
  const rawDelta = formatMetricDelta(obj.delta);
  const valueNode = rawDelta ? (
    <span key={id} className="sd-metric-value-group">
      <span>{formattedVal}</span>
      <span className="sd-metric-delta" data-direction={classifyDeltaDirection(rawDelta)}>
        {rawDelta}
      </span>
    </span>
  ) : (
    formattedVal
  );
  return {
    id,
    label: String(obj.label ?? `Metric ${idx + 1}`),
    value: valueNode,
    ...(typeof obj.unit === "string" ? { unit: obj.unit } : {}),
  };
}

function asMetricsFacts(data: JsonObject): Fact[] {
  const items = Array.isArray(data.items) ? data.items : null;
  if (items) {
    return items.map((entry, idx) => toMetricFact(entry, idx));
  }
  return Object.entries(data).map(([key, val]) => ({
    id: key,
    label: key,
    value:
      typeof val === "object" && val !== null ? JSON.stringify(val) : formatSignedMinus(val ?? "—"),
  }));
}

function extractColumnId(col: unknown): string {
  if (typeof col === "string") return col;
  if (!isJsonObject(col)) return "";
  return String(col.id ?? col.key ?? "");
}

function findColumnSpec(rawCols: readonly unknown[] | null, id: string): JsonObject | undefined {
  if (!rawCols) return undefined;
  for (const col of rawCols) {
    if (isJsonObject(col) && (col.id === id || col.key === id)) {
      return col;
    }
  }
  return undefined;
}

function formatTableCell(val: unknown, numeric: boolean): string {
  if (typeof val === "object" && val !== null) {
    return JSON.stringify(val);
  }
  const isSignedNumericStr = typeof val === "string" && /^-\s*(?:\$|\d)/.test(val.trim());
  if (numeric || typeof val === "number" || isSignedNumericStr) {
    return formatSignedMinus(val ?? "—");
  }
  return String(val ?? "—");
}

function asTable(data: JsonObject): { columns: DataColumn[]; rows: DataRow[] } {
  const rawRows = Array.isArray(data.rows)
    ? data.rows
    : Array.isArray(data.items)
      ? data.items
      : [];
  const rawCols = Array.isArray(data.columns) ? data.columns : null;
  const firstRow = rawRows[0];
  const colIds: string[] = rawCols
    ? rawCols.map(extractColumnId)
    : isJsonObject(firstRow)
      ? Object.keys(firstRow)
      : [];

  const columns: DataColumn[] = colIds.filter(Boolean).map((id) => {
    const match = findColumnSpec(rawCols, id);
    return {
      id,
      label: typeof match?.label === "string" ? match.label : id,
      numeric: Boolean(match?.numeric),
    };
  });

  const rows: DataRow[] = rawRows.map((entry, idx) => {
    const obj = toJsonObject(entry);
    const cells: Record<string, string> = {};
    for (const col of columns) {
      cells[col.id] = formatTableCell(obj[col.id], Boolean(col.numeric));
    }
    return { id: String(obj.id ?? idx), cells };
  });

  return { columns, rows };
}

interface ParsedPoint {
  xLabel: string;
  value: number | null;
}

function parsePointTupleOrObject(pt: unknown, idx: number): ParsedPoint {
  if (Array.isArray(pt) && pt.length >= 2) {
    const xLabel = String(pt[0] ?? `#${idx + 1}`);
    const num = pt[1] === null || pt[1] === undefined ? Number.NaN : Number(pt[1]);
    return { xLabel, value: Number.isFinite(num) ? num : null };
  }
  const obj = toJsonObject(pt);
  const rawVal = obj.value !== undefined ? obj.value : obj.y;
  const num = rawVal === null || rawVal === undefined ? Number.NaN : Number(rawVal);
  return {
    xLabel: String(obj.label ?? obj.x ?? obj.id ?? `#${idx + 1}`),
    value: Number.isFinite(num) ? num : null,
  };
}

function isMultiSeriesItem(entry: unknown): entry is JsonObject {
  return isJsonObject(entry) && Array.isArray(entry.points);
}

interface ParsedSeriesPayload {
  series: string;
  unit: string;
  points: Reading[];
  seriesList?: ChartSeries[];
}

function parseMultiSeries(
  rawSeries: readonly JsonObject[],
  data: JsonObject,
  unit: string,
): ParsedSeriesPayload {
  const unionXOrder: string[] = [];
  const seenX = new Set<string>();
  const parsedGroups = rawSeries.map((entry, sIdx) => {
    const label = String(entry.label ?? entry.name ?? entry.id ?? `Series ${sIdx + 1}`);
    const id = String(entry.id ?? entry.name ?? `series_${sIdx + 1}`);
    const entryUnit =
      typeof entry.unit === "string" && entry.unit.trim() ? entry.unit.trim() : undefined;
    const byX = new Map<string, number | null>();
    const rawPts = Array.isArray(entry.points) ? entry.points : [];
    rawPts.forEach((pt, pIdx) => {
      const parsed = parsePointTupleOrObject(pt, pIdx);
      if (!seenX.has(parsed.xLabel)) {
        seenX.add(parsed.xLabel);
        unionXOrder.push(parsed.xLabel);
      }
      byX.set(parsed.xLabel, parsed.value);
    });
    return { id, label, entryUnit, byX };
  });

  const allIsoDates =
    unionXOrder.length > 1 &&
    unionXOrder.every((x) => /^\d{4}-\d{2}-\d{2}/.test(x) && Number.isFinite(Date.parse(x)));
  if (allIsoDates) {
    unionXOrder.sort((a, b) => Date.parse(a) - Date.parse(b));
  }

  const fallbackUnit = unit || parsedGroups.find((g) => g.entryUnit)?.entryUnit || "";
  const seriesList: ChartSeries[] = parsedGroups.map((group) => {
    const resolvedUnit = group.entryUnit ?? fallbackUnit;
    return {
      id: group.id,
      label: group.label,
      ...(resolvedUnit ? { unit: resolvedUnit } : {}),
      points: unionXOrder.map((xLabel, idx) => ({
        id: `${group.id}:${idx}`,
        label: xLabel,
        value: group.byX.has(xLabel) ? (group.byX.get(xLabel) ?? null) : null,
      })),
    };
  });

  return {
    series:
      typeof data.series_name === "string" ? data.series_name : (seriesList[0]?.label ?? "Series"),
    unit: fallbackUnit,
    points: seriesList[0]?.points ?? [],
    seriesList,
  };
}

/**
 * Parse both single-series and ADR-28 multi-series payloads.
 * Multi-series curves are aligned onto a shared union X-axis with null-padding
 * so Yogurt <Chart seriesList={...} /> plots every strategy/series faithfully.
 */
function asSeries(data: JsonObject): ParsedSeriesPayload {
  const unit = typeof data.unit === "string" ? data.unit : "";
  const rawSeries = Array.isArray(data.series) ? data.series : null;

  if (rawSeries && rawSeries.length > 0 && rawSeries.every(isMultiSeriesItem)) {
    return parseMultiSeries(rawSeries, data, unit);
  }

  const rawPoints = Array.isArray(data.points) ? data.points : (rawSeries ?? []);
  const points: Reading[] = rawPoints.map((pt, idx) => {
    const parsed = parsePointTupleOrObject(pt, idx);
    const pointId = isJsonObject(pt) ? (pt.id ?? parsed.xLabel) : idx;
    return {
      id: String(pointId),
      label: parsed.xLabel,
      value: parsed.value,
    };
  });
  return {
    series: typeof data.series_name === "string" ? data.series_name : "Series",
    unit,
    points,
  };
}

function asMarkdown(data: JsonObject): string {
  if (typeof data.markdown === "string") return data.markdown;
  if (typeof data.content === "string") return data.content;
  if (typeof data.body === "string") return data.body;
  return JSON.stringify(data, null, 2);
}

const VALID_PROGRESS_TONES: ReadonlyArray<NonNullable<ProgressComparisonItem["tone"]>> = [
  "chart-1",
  "chart-2",
  "chart-3",
  "chart-4",
  "neutral",
  "brand",
  "success",
  "warning",
  "danger",
];

function parseProgressTone(value: unknown): ProgressComparisonItem["tone"] | undefined {
  if (typeof value !== "string") return undefined;
  return VALID_PROGRESS_TONES.find((tone) => tone === value);
}

interface ParsedProgressPayload {
  label: string;
  value?: number;
  max?: number;
  valueLabel?: string;
  presentation: "bar" | "segmented" | "comparison";
  items?: ProgressComparisonItem[];
}

function asProgress(data: JsonObject, fallbackTitle: string): ParsedProgressPayload {
  const rawItems = Array.isArray(data.items) ? data.items : null;
  if (rawItems && rawItems.length > 0) {
    const items: ProgressComparisonItem[] = rawItems.map((entry, idx) => {
      const obj = toJsonObject(entry);
      const tone = parseProgressTone(obj.tone);
      return {
        id: String(obj.id ?? obj.label ?? idx),
        label: String(obj.label ?? `Item ${idx + 1}`),
        value: Number.isFinite(Number(obj.value)) ? Number(obj.value) : 0,
        ...(tone !== undefined ? { tone } : {}),
      };
    });
    return {
      label: typeof data.label === "string" ? data.label : fallbackTitle,
      presentation: "comparison",
      items,
      ...(typeof data.max === "number" ? { max: data.max } : {}),
      ...(typeof data.value_label === "string" ? { valueLabel: data.value_label } : {}),
    };
  }
  return {
    label: typeof data.label === "string" ? data.label : fallbackTitle,
    value: Number.isFinite(Number(data.value)) ? Number(data.value) : 0,
    max: typeof data.max === "number" && data.max > 0 ? data.max : 100,
    ...(typeof data.value_label === "string" ? { valueLabel: data.value_label } : {}),
    presentation: data.presentation === "segmented" ? "segmented" : "bar",
  };
}

function readLegacyConnectorName(view: ConnectorViewResponse): string | undefined {
  const descriptor = Object.getOwnPropertyDescriptor(view, "connector_name");
  return typeof descriptor?.value === "string" ? descriptor.value : undefined;
}

function renderTableView(data: JsonObject, title: string, source: string) {
  const { columns, rows } = asTable(data);
  if (!columns.length) {
    return <Text variant="help">No tabular rows returned by connector view.</Text>;
  }
  return (
    <div className="sd-table-scroll">
      <DataTable caption={`${title} (${source})`} columns={columns} rows={rows} />
    </div>
  );
}

function renderSeriesView(data: JsonObject, title: string, source: string, asOf: string) {
  const parsed = asSeries(data);
  return (
    <Chart
      title={title}
      series={parsed.series}
      {...(parsed.seriesList ? { seriesList: parsed.seriesList } : {})}
      unit={parsed.unit}
      points={parsed.points}
      source={source}
      asOf={asOf}
    />
  );
}

function renderProgressView(data: JsonObject, title: string) {
  const prog = asProgress(data, title);
  return (
    <Progress
      label={prog.label}
      {...(prog.value !== undefined ? { value: prog.value } : {})}
      {...(prog.max !== undefined ? { max: prog.max } : {})}
      presentation={prog.presentation}
      {...(prog.items !== undefined ? { items: prog.items } : {})}
      {...(prog.valueLabel !== undefined ? { valueLabel: prog.valueLabel } : {})}
    />
  );
}

function ViewBody({
  title,
  source,
  asOf,
  view,
}: {
  title: string;
  source: string;
  asOf: string;
  view: ConnectorViewResponse;
}) {
  switch (view.layout) {
    case "metrics":
      return <RecordFacts facts={asMetricsFacts(view.data)} source={source} asOf={asOf} />;
    case "table":
      return renderTableView(view.data, title, source);
    case "series":
      return renderSeriesView(view.data, title, source, asOf);
    case "markdown":
      return <MarkdownView content={asMarkdown(view.data)} />;
    case "progress":
      return renderProgressView(view.data, title);
    default:
      return <CodeBlock code={JSON.stringify(view.data, null, 2)} language="json" />;
  }
}

export function ViewBlockRenderer({
  title,
  connectorName,
  sourceLabel,
  view,
  refreshing = false,
  onRefresh,
}: ViewBlockRendererProps) {
  const asOf = formatNsDateTime(view.cached_at_ns);
  const resolvedConnector =
    view.connector ?? readLegacyConnectorName(view) ?? connectorName ?? "app";
  const source = sourceLabel ?? `connector:${resolvedConnector}`;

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
          <Notice tone="warning" title="Showing last cached read-through snapshot">
            {view.error_hint ?? "Upstream refresh returned an error; cached data preserved."}
          </Notice>
        )}

        <ViewBody title={title} source={source} asOf={asOf} view={view} />

        {view.layout !== "metrics" && view.layout !== "series" && (
          <Text variant="meta">Cached at {asOf}</Text>
        )}
      </Stack>
    </Card>
  );
}
