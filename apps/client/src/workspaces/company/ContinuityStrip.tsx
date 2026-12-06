import { useEffect, useState } from "react";
import { useCompany } from "../../state/companyStore";
import { formatRelativeNs } from "../../state/format";
import { StatusDot } from "../../ui/StatusDot";

interface PinnedAppMetric {
  connectorName: string;
  viewId: string;
  label: string;
  value: string;
}

interface ContinuityStripProps {
  totalExceptions: number;
}

export function ContinuityStrip({ totalExceptions }: ContinuityStripProps) {
  const {
    client,
    data,
    digestAcknowledged,
    acknowledgeDigest,
    openCharterAuthority,
    openAppView,
  } = useCompany();

  const [pinnedMetrics, setPinnedMetrics] = useState<PinnedAppMetric[]>([]);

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
        } catch {
          // Optional enhancement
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
  const isPaused = (data.status?.active_pauses ?? []).includes("company:all");
  const cyclesOk =
    digest?.shifts_completed ?? data.shifts.filter((s) => s.status === "succeeded").length;

  // Healthy is green even when routine Board decisions await review (fixes false amber warning)
  const healthTone = isPaused ? "neutral" : totalExceptions > 0 ? "danger" : "success";
  const healthLabel = isPaused
    ? "Paused"
    : totalExceptions > 0
      ? `${totalExceptions} exception${totalExceptions === 1 ? "" : "s"}`
      : digest?.ack_at_ns
        ? `Healthy · since ${formatRelativeNs(digest.ack_at_ns)}`
        : "Autonomy healthy";

  return (
    <section className="sd-continuity-bar" aria-label="Since last visit and autonomy health">
      <div className="sd-continuity-left sd-tabular">
        <StatusDot tone={healthTone} label={healthLabel} pulse={!isPaused && totalExceptions === 0} />
        <span className="sd-continuity-sep" aria-hidden="true">
          |
        </span>
        <div className="sd-telemetry-cells">
          <span className="sd-telemetry-cell">
            <span className="sd-coord-cap">SHIPPED</span>
            <span className="sd-telemetry-val">{digest?.work_completed ?? 0}</span>
          </span>
          <span className="sd-telemetry-cell">
            <span className="sd-coord-cap">CYCLES OK</span>
            <span className="sd-telemetry-val">{cyclesOk}</span>
          </span>
          <span className="sd-telemetry-cell">
            <span className="sd-coord-cap">LAST RUN</span>
            <span className="sd-telemetry-val">
              {formatRelativeNs(digest?.last_run_at_ns ?? data.shifts[0]?.started_at_ns)}
            </span>
          </span>
        </div>
        {pinnedMetrics.map((m) => (
          <button
            key={`${m.connectorName}:${m.viewId}`}
            type="button"
            className="sd-file-chip"
            onClick={() => openAppView(m.connectorName, m.viewId)}
          >
            <span>{m.label}</span>
            <strong className="sd-mono">{m.value}</strong>
          </button>
        ))}
      </div>

      <div className="sd-continuity-right">
        <button
          type="button"
          className="sd-link-btn"
          onClick={() => openCharterAuthority()}
        >
          Charter &amp; Boundaries
        </button>
        {!digestAcknowledged && (
          <button
            type="button"
            className="sd-mini-btn"
            onClick={() => void acknowledgeDigest()}
          >
            Acknowledge
          </button>
        )}
      </div>
    </section>
  );
}
