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
import type { ConnectorViewResponse } from "../api/types";
import { formatNsDateTime } from "../state/format";

export interface ViewBlockRendererProps {
  title: string;
  connectorName?: string;
  sourceLabel?: string;
  view: ConnectorViewResponse;
  refreshing?: boolean;
  onRefresh: () => void;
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

function asMetricsFacts(data: Record<string, unknown>): Fact[] {
  const items = Array.isArray(data.items) ? data.items : null;
  if (items) {
    return items.map((entry, idx) => {
      const obj = (entry && typeof entry === "object" ? entry : {}) as Record<string, unknown>;
      const formattedVal = formatSignedMinus(obj.value ?? "—");
      const rawDelta =
        obj.delta !== undefined && obj.delta !== null && String(obj.delta).trim() !== ""
          ? formatSignedMinus(obj.delta)
          : null;
      const valueNode = rawDelta ? (
        <span className="sd-metric-value-group">
          <span>{formattedVal}</span>
          <span
            className="sd-metric-delta"
            data-direction={classifyDeltaDirection(rawDelta)}
          >
            {rawDelta}
          </span>
        </span>
      ) : (
        formattedVal
      );
      return {
        id: String(obj.id ?? obj.label ?? idx),
        label: String(obj.label ?? `Metric ${idx + 1}`),
        value: valueNode,
        unit: typeof obj.unit === "string" ? obj.unit : undefined,
      };
    });
  }
  return Object.entries(data).map(([key, val]) => ({
    id: key,
    label: key,
    value:
      typeof val === "object" && val !== null ? JSON.stringify(val) : formatSignedMinus(val ?? "—"),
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
    const match = rawCols?.find((c) => {
      if (typeof c !== "object" || c === null) return false;
      const obj = c as Record<string, unknown>;
      return obj.id === id || obj.key === id;
    }) as Record<string, unknown> | undefined;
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
      const isSignedNumericStr =
        typeof val === "string" && /^-\s*(?:\$|\d)/.test(val.trim());
      cells[col.id] =
        typeof val === "object" && val !== null
          ? JSON.stringify(val)
          : col.numeric || typeof val === "number" || isSignedNumericStr
            ? formatSignedMinus(val ?? "—")
            : String(val ?? "—");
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
    const num = pt[1] === null || pt[1] === undefined ? NaN : Number(pt[1]);
    return { xLabel, value: Number.isFinite(num) ? num : null };
  }
  const obj = (pt && typeof pt === "object" ? pt : {}) as Record<string, unknown>;
  const rawVal = obj.value !== undefined ? obj.value : obj.y;
  const num = rawVal === null || rawVal === undefined ? NaN : Number(rawVal);
  return {
    xLabel: String(obj.label ?? obj.x ?? obj.id ?? `#${idx + 1}`),
    value: Number.isFinite(num) ? num : null,
  };
}

function isMultiSeriesItem(entry: unknown): entry is Record<string, unknown> {
  return (
    Boolean(entry) &&
    typeof entry === "object" &&
    !Array.isArray(entry) &&
    Array.isArray((entry as Record<string, unknown>).points)
  );
}

/**
 * Parse both single-series and ADR-28 multi-series payloads.
 * Multi-series curves are aligned onto a shared union X-axis with null-padding
 * so Yogurt <Chart seriesList={...} /> plots every strategy/series faithfully.
 */
function asSeries(data: Record<string, unknown>): {
  series: string;
  unit: string;
  points: Reading[];
  seriesList?: ChartSeries[];
} {
  const unit = typeof data.unit === "string" ? data.unit : "";
  const rawSeries = Array.isArray(data.series) ? data.series : null;

  if (rawSeries && rawSeries.length > 0 && rawSeries.every(isMultiSeriesItem)) {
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
    const seriesList: ChartSeries[] = parsedGroups.map((group) => ({
      id: group.id,
      label: group.label,
      ...(group.entryUnit ?? fallbackUnit ? { unit: group.entryUnit ?? fallbackUnit } : {}),
      points: unionXOrder.map((xLabel, idx) => ({
        id: `${group.id}:${idx}`,
        label: xLabel,
        value: group.byX.has(xLabel) ? (group.byX.get(xLabel) ?? null) : null,
      })),
    }));

    return {
      series:
        typeof data.series_name === "string"
          ? data.series_name
          : (seriesList[0]?.label ?? "Series"),
      unit: fallbackUnit,
      points: seriesList[0]?.points ?? [],
      seriesList,
    };
  }

  const rawPoints = Array.isArray(data.points) ? data.points : (rawSeries ?? []);
  const points: Reading[] = rawPoints.map((pt, idx) => {
    const parsed = parsePointTupleOrObject(pt, idx);
    return {
      id: String(
        !Array.isArray(pt) && pt && typeof pt === "object"
          ? ((pt as Record<string, unknown>).id ?? parsed.xLabel)
          : idx,
      ),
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

function asMarkdown(data: Record<string, unknown>): string {
  if (typeof data.markdown === "string") return data.markdown;
  if (typeof data.content === "string") return data.content;
  if (typeof data.body === "string") return data.body;
  return JSON.stringify(data, null, 2);
}

const VALID_PROGRESS_TONES = new Set([
  "chart-1",
  "chart-2",
  "chart-3",
  "chart-4",
  "neutral",
  "brand",
  "success",
  "warning",
  "danger",
]);

function asProgress(
  data: Record<string, unknown>,
  fallbackTitle: string,
): {
  label: string;
  value?: number;
  max?: number;
  valueLabel?: string;
  presentation: "bar" | "segmented" | "comparison";
  items?: ProgressComparisonItem[];
} {
  const rawItems = Array.isArray(data.items) ? data.items : null;
  if (rawItems && rawItems.length > 0) {
    const items: ProgressComparisonItem[] = rawItems.map((entry, idx) => {
      const obj = (entry && typeof entry === "object" ? entry : {}) as Record<string, unknown>;
      const rawTone = typeof obj.tone === "string" ? obj.tone : "";
      return {
        id: String(obj.id ?? obj.label ?? idx),
        label: String(obj.label ?? `Item ${idx + 1}`),
        value: Number.isFinite(Number(obj.value)) ? Number(obj.value) : 0,
        tone: VALID_PROGRESS_TONES.has(rawTone)
          ? (rawTone as ProgressComparisonItem["tone"])
          : undefined,
      };
    });
    return {
      label: typeof data.label === "string" ? data.label : fallbackTitle,
      presentation: "comparison",
      items,
      max: typeof data.max === "number" ? data.max : undefined,
      valueLabel: typeof data.value_label === "string" ? data.value_label : undefined,
    };
  }
  return {
    label: typeof data.label === "string" ? data.label : fallbackTitle,
    value: Number.isFinite(Number(data.value)) ? Number(data.value) : 0,
    max: typeof data.max === "number" && data.max > 0 ? data.max : 100,
    valueLabel: typeof data.value_label === "string" ? data.value_label : undefined,
    presentation: data.presentation === "segmented" ? "segmented" : "bar",
  };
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
    view.connector ??
    (view as { connector_name?: string }).connector_name ??
    connectorName ??
    "app";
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

        {view.layout === "metrics" && (
          <RecordFacts facts={asMetricsFacts(view.data)} source={source} asOf={asOf} />
        )}

        {view.layout === "table" &&
          (() => {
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

        {view.layout === "series" &&
          (() => {
            const parsed = asSeries(view.data);
            return (
              <Chart
                title={title}
                series={parsed.series}
                seriesList={parsed.seriesList}
                unit={parsed.unit}
                points={parsed.points}
                source={source}
                asOf={asOf}
              />
            );
          })()}

        {view.layout === "markdown" && <MarkdownView content={asMarkdown(view.data)} />}

        {view.layout === "progress" &&
          (() => {
            const prog = asProgress(view.data, title);
            return (
              <Progress
                label={prog.label}
                value={prog.value}
                max={prog.max}
                presentation={prog.presentation}
                items={prog.items}
                valueLabel={prog.valueLabel}
              />
            );
          })()}

        {view.layout === "json" && (
          <CodeBlock code={JSON.stringify(view.data, null, 2)} language="json" />
        )}

        {view.layout !== "metrics" && view.layout !== "series" && (
          <Text variant="meta">Cached at {asOf}</Text>
        )}
      </Stack>
    </Card>
  );
}
