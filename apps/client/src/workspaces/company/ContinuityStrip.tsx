import { useEffect, useState } from "react";
import { Badge, Button, Inline } from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";
import { formatNsTime, formatRelativeNs } from "../../state/format";

interface PinnedAppMetric {
  connectorName: string;
  viewId: string;
  label: string;
  value: string;
}

export interface ContinuityStripProps {
  totalDecisions: number;
  totalExceptions: number;
}

export function ContinuityStrip({ totalDecisions, totalExceptions }: ContinuityStripProps) {
  const {
    client,
    data,
    digestAcknowledged,
    acknowledgeDigest,
    openCharterAuthority,
    openAppView,
  } = useCompany();

  const [pinnedMetrics, setPinnedMetrics] = useState<PinnedAppMetric[]>([]);

  // Fetch up to 2 optional pinned metrics from connected metrics-layout Apps (Q1)
  useEffect(() => {
    if (!client) return;
    const metricSources = data.connectors
      .flatMap((c) =>
        c.views
          .filter((v) => v.layout === "metrics")
          .map((v) => ({ connectorName: c.name, viewId: v.view_id })),
      )
      .slice(0, 2);
    if (metricSources.length === 0) {
      setPinnedMetrics([]);
      return;
    }
    let cancelled = false;
    void Promise.all(
      metricSources.map(async (src) => {
        try {
          const res = await client.fetchConnectorView(src.connectorName, src.viewId, false);
          const payload = res.data as {
            items?: Array<{ label?: string; value?: unknown; unit?: string }>;
            metrics?: Array<{ label?: string; value?: unknown; unit?: string }>;
          };
          const list = Array.isArray(payload.items)
            ? payload.items
            : Array.isArray(payload.metrics)
              ? payload.metrics
              : null;
          if (list && list.length > 0 && list[0].label) {
            const unit = list[0].unit ? ` ${list[0].unit}` : "";
            return {
              connectorName: src.connectorName,
              viewId: src.viewId,
              label: String(list[0].label),
              value: `${String(list[0].value ?? "—")}${unit}`,
            };
          }
          const flatEntry = Object.entries(res.data).find(
            ([, v]) => typeof v === "string" || typeof v === "number",
          );
          if (flatEntry) {
            return {
              connectorName: src.connectorName,
              viewId: src.viewId,
              label: flatEntry[0],
              value: String(flatEntry[1]),
            };
          }
        } catch {
          // Optional enhancement — never block Home render.
        }
        return null;
      }),
    ).then((items) => {
      if (!cancelled) {
        setPinnedMetrics(items.filter((x): x is PinnedAppMetric => x !== null));
      }
    });
    return () => {
      cancelled = true;
    };
  }, [client, data.connectors]);

  const digest = data.digest;
  const overview = data.overview;

  return (
    <section className="sd-continuity-strip" aria-label="Since last visit and autonomy health">
      <div className="sd-continuity-metrics">
        <Badge
          tone={totalExceptions > 0 ? "danger" : totalDecisions > 0 ? "warning" : "success"}
          dot={false}
        >
          {digest?.ack_at_ns
            ? `Since ${formatRelativeNs(digest.ack_at_ns)}`
            : "Autonomy Health"}
        </Badge>
        <span className="sd-metric-pill">
          <strong>{digest?.work_completed ?? 0}</strong> shipped
        </span>
        <span className="sd-verdict-sep" aria-hidden="true">
          ·
        </span>
        <span className="sd-metric-pill">
          <strong>
            {digest?.shifts_completed ?? data.shifts.filter((s) => s.status === "succeeded").length}
          </strong>{" "}
          cycles ok
        </span>
        <span className="sd-verdict-sep" aria-hidden="true">
          ·
        </span>
        <span className="sd-metric-pill">
          Last run {formatRelativeNs(digest?.last_run_at_ns ?? data.shifts[0]?.started_at_ns)}
        </span>
        {overview?.next_scheduled_wake_ns && (
          <>
            <span className="sd-verdict-sep" aria-hidden="true">
              ·
            </span>
            <span className="sd-metric-pill">
              Next wake {formatNsTime(overview.next_scheduled_wake_ns)}
            </span>
          </>
        )}
        {pinnedMetrics.map((m) => (
          <button
            key={`${m.connectorName}:${m.viewId}`}
            type="button"
            className="sd-outcome-pill"
            onClick={() => openAppView(m.connectorName, m.viewId)}
          >
            <span>{m.label}</span>
            <strong>{m.value}</strong>
          </button>
        ))}
      </div>

      <Inline gap={8} align="center" wrap={false}>
        <Button size="compact" emphasis="quiet" onClick={() => openCharterAuthority()}>
          Charter &amp; Boundaries
        </Button>
        {!digestAcknowledged && (
          <Button size="compact" emphasis="soft" onClick={() => void acknowledgeDigest()}>
            Acknowledge
          </Button>
        )}
      </Inline>
    </section>
  );
}
