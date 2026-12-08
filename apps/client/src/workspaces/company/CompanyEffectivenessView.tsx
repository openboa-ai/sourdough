import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Badge, Button, EmptyResult, Notice, Status, Tabs } from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";
import {
  formatCompactTokens,
  formatMinorAmount,
  humanActorName,
} from "../../state/format";
import { scorecardQueryKey } from "../../state/queryKeys";
import type { CompanyDataState } from "../../state/snapshotStore";

function fmtPct(v: number | null | undefined): string {
  return typeof v === "number" ? `${Math.round(v * 100)}%` : "—";
}

export function countOperationalSignals(data: CompanyDataState): number {
  return (
    (data.overview?.active_alerts?.length ?? 0) +
    data.outbox.filter((o) => o.state === "outcome_unknown").length +
    data.inboxItems.filter((i) => i.state === "dead_letter").length +
    data.repoBranches.filter((b) => b.kind === "conflict" || b.kind === "consolidation").length
  );
}

interface OperationalSignalRow {
  id: string;
  severity: "danger" | "warning";
  category: string;
  resourceRef: string;
  summary: string;
  actionLabel: string;
  onAction: () => void;
}

export function CompanyEffectivenessView() {
  const {
    client,
    data,
    openEmployeeDesk,
    openDirectCeo,
    openAppsTab,
    openSystemSection,
    setWorkspace,
  } = useCompany();

  const [windowDays, setWindowDays] = useState<7 | 14 | 30>(7);

  const scorecardQuery = useQuery({
    queryKey: scorecardQueryKey(undefined, windowDays),
    queryFn: ({ signal }) => client!.getScorecard(undefined, windowDays, { signal }),
    enabled: Boolean(client),
  });

  const totals = scorecardQuery.data?.company_totals ?? null;
  const byAgent = scorecardQuery.data?.by_agent ?? [];

  const signals = useMemo<OperationalSignalRow[]>(() => {
    const rows: OperationalSignalRow[] = [];

    for (const [idx, alert] of (data.overview?.active_alerts ?? []).entries()) {
      const isAuth = alert.kind === "llm_auth_relogin_required";
      const isConnector = alert.kind.includes("connector");
      const isBudget = alert.kind.includes("budget");
      rows.push({
        id: `alert:${alert.kind}:${alert.resource_ref}:${idx}`,
        severity: alert.severity === "danger" ? "danger" : "warning",
        category: alert.kind.replace(/_/g, " "),
        resourceRef: alert.resource_ref,
        summary: alert.summary,
        actionLabel: isAuth
          ? "Rotate credential"
          : isConnector
            ? "Open Connectors"
            : isBudget
              ? "Open Finance"
              : "Inspect",
        onAction: () => {
          if (isAuth) openSystemSection("settings");
          else if (isConnector) openAppsTab("connectors");
          else if (isBudget) setWorkspace("finance");
          else openSystemSection("policies");
        },
      });
    }

    for (const ob of data.outbox.filter((o) => o.state === "outcome_unknown")) {
      rows.push({
        id: `outbox:${ob.outbox_id}`,
        severity: "danger",
        category: "outbox hold",
        resourceRef: ob.idempotency_key,
        summary: `External action '${ob.action_name}' timed out with unknown outcome.`,
        actionLabel: "Reconcile outbox",
        onAction: () => openAppsTab("outbox"),
      });
    }

    for (const item of data.inboxItems.filter((i) => i.state === "dead_letter")) {
      rows.push({
        id: `deadletter:${item.item_id}`,
        severity: "danger",
        category: "dead letter",
        resourceRef: `${item.agent_id}/${item.topic}`,
        summary: item.last_error || `Wake item ${item.item_id} exhausted retries.`,
        actionLabel: "Open Recovery",
        onAction: () => openSystemSection("policies"),
      });
    }

    for (const br of data.repoBranches.filter(
      (b) => b.kind === "conflict" || b.kind === "consolidation",
    )) {
      rows.push({
        id: `branch:${br.name}`,
        severity: "warning",
        category: "branch conflict",
        resourceRef: br.name,
        summary: br.subject || `Branch ${br.name} requires Board triage.`,
        actionLabel: "Open Decisions",
        onAction: () => setWorkspace("decisions"),
      });
    }

    return rows;
  }, [
    data.inboxItems,
    data.outbox,
    data.overview?.active_alerts,
    data.repoBranches,
    openAppsTab,
    openSystemSection,
    setWorkspace,
  ]);

  const dangerCount = signals.filter((s) => s.severity === "danger").length;

  return (
    <div className="sd-fleet-scroll">
      <div className="sd-stage-inner" aria-label="Company effectiveness and operational signals">
        <div className="sd-page-header">
          <div className="sd-page-header-copy">
            <h1 className="sd-page-headline">Effectiveness &amp; Signals</h1>
            <span className="sd-coord-cap">
              COMPANY-WIDE SCORECARD ({windowDays}D) · {signals.length} ACTIVE SIGNAL
              {signals.length === 1 ? "" : "S"}
            </span>
          </div>

          <Tabs
            label="Scorecard time window"
            presentation="pill"
            value={String(windowDays)}
            onValueChange={(v) => setWindowDays(Number(v) as 7 | 14 | 30)}
            items={[
              { id: "7", label: "7d" },
              { id: "14", label: "14d" },
              { id: "30", label: "30d" },
            ]}
          />
        </div>

        {scorecardQuery.isError && (
          <Notice
            tone="warning"
            title="Could not load company scorecard"
            action={
              <Button
                size="compact"
                emphasis="quiet"
                onClick={() => void scorecardQuery.refetch()}
              >
                Retry
              </Button>
            }
          >
            {scorecardQuery.error instanceof Error
              ? scorecardQuery.error.message
              : "Scorecard query failed."}
          </Notice>
        )}

        <section aria-label="Company scorecard summary">
          <div className="sd-kpi-strip">
            <div className="sd-kpi-cell">
              <span className="sd-kpi-label">Shift success</span>
              <span className="sd-kpi-val sd-tabular">
                {totals ? fmtPct(totals.shift_success_rate) : "—"}
              </span>
              <span className="sd-muted-small sd-tabular">
                {totals
                  ? `${totals.shifts_succeeded}/${totals.shifts_total} shifts · no-op ${fmtPct(totals.noop_ratio)}`
                  : "Awaiting shift telemetry"}
              </span>
            </div>

            <div className="sd-kpi-cell">
              <span className="sd-kpi-label">First-pass review</span>
              <span className="sd-kpi-val sd-tabular">
                {totals ? fmtPct(totals.first_pass_review_rate) : "—"}
              </span>
              <span className="sd-muted-small sd-tabular">
                {totals
                  ? `${totals.works_completed} completed · avg rounds ${totals.avg_review_rounds ?? 0}`
                  : "No completed reviews"}
              </span>
            </div>

            <div className="sd-kpi-cell">
              <span className="sd-kpi-label">Cache efficiency</span>
              <span className="sd-kpi-val sd-tabular">
                {totals ? fmtPct(totals.cache_hit_ratio) : "—"}
              </span>
              <span className="sd-muted-small sd-tabular">
                {totals
                  ? `${formatCompactTokens((totals.total_input_tokens ?? 0) + (totals.total_output_tokens ?? 0))} tok · ${formatMinorAmount(totals.api_cost_minor ?? 0, "USD", 6)}`
                  : "0 tokens observed"}
              </span>
            </div>

            <div className="sd-kpi-cell">
              <span className="sd-kpi-label">Governance safety</span>
              <span className="sd-kpi-val sd-tabular">
                {totals ? `${totals.policy_denials} / ${totals.thrashing_count}` : "—"}
              </span>
              <span className="sd-muted-small sd-tabular">
                {totals
                  ? `denials / thrashing · esc ${fmtPct(totals.escalation_rate)}`
                  : "No safety events"}
              </span>
            </div>
          </div>
        </section>

        {byAgent.length > 0 && (
          <section className="sd-card-block" aria-label="Effectiveness by employee">
            <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
              <span className="sd-section-title">Employee effectiveness ({byAgent.length})</span>
            </div>
            <div className="sd-table-scroll">
              <table className="sd-data-table">
                <thead>
                  <tr>
                    <th scope="col">Employee</th>
                    <th scope="col" data-align="right">Shifts</th>
                    <th scope="col" data-align="right">Success</th>
                    <th scope="col" data-align="right">First-pass</th>
                    <th scope="col" data-align="right">Cache hit</th>
                    <th scope="col" data-align="right">Denials</th>
                  </tr>
                </thead>
                <tbody>
                  {byAgent.map((row) => {
                    const aid = row.agent_id ?? "";
                    return (
                      <tr key={aid || row.name}>
                        <td>
                          {aid ? (
                            <Button
                              type="button"
                              emphasis="quiet"
                              size="compact"
                              onClick={() => openEmployeeDesk(aid)}
                            >
                              {humanActorName(aid, data.agents)}
                            </Button>
                          ) : (
                            <span className="sd-label">{row.name ?? "Unknown"}</span>
                          )}
                        </td>
                        <td data-align="right" className="sd-tabular">
                          {row.shifts_succeeded}/{row.shifts_total}
                        </td>
                        <td data-align="right" className="sd-tabular">
                          {fmtPct(row.shift_success_rate)}
                        </td>
                        <td data-align="right" className="sd-tabular">
                          {fmtPct(row.first_pass_review_rate)}
                        </td>
                        <td data-align="right" className="sd-tabular">
                          {fmtPct(row.cache_hit_ratio)}
                        </td>
                        <td data-align="right" className="sd-tabular">
                          {row.policy_denials}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>
        )}

        <section className="sd-card-block" aria-label="Operational signals inbox">
          <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
            <div className="sd-section-actions">
              <span className="sd-section-title">
                Operational signals &amp; exceptions ({signals.length})
              </span>
              {dangerCount > 0 && (
                <Badge tone="danger" dot={false}>
                  {dangerCount} critical
                </Badge>
              )}
            </div>
            <Button
              type="button"
              size="compact"
              emphasis="soft"
              onClick={() =>
                openDirectCeo({
                  contextLabel: "Operational signals triage",
                  initialText:
                    "Review current operational alerts, exceptions, and scorecard bottlenecks and propose corrective actions.",
                  createGoal: true,
                })
              }
            >
              Assign triage to CEO
            </Button>
          </div>

          {signals.length === 0 ? (
            <EmptyResult empty="No active operational signals, alerts, or exceptions." />
          ) : (
            <div className="sd-signal-list">
              {signals.map((sig) => (
                <div key={sig.id} className="sd-policy-rule-row sd-signal-row">
                  <div className="sd-signal-row-copy">
                    <div className="sd-section-actions">
                      <Status tone={sig.severity} label={sig.category} />
                      <span className="sd-mono sd-muted-small">{sig.resourceRef}</span>
                    </div>
                    <span className="sd-label">{sig.summary}</span>
                  </div>
                  <Button
                    type="button"
                    size="compact"
                    emphasis="quiet"
                    onClick={sig.onAction}
                  >
                    {sig.actionLabel}
                  </Button>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
