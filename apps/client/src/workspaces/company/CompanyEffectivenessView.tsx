import { Badge, Button, EmptyResult, Notice, Progress, Status, Tabs } from "@openboa/yogurt";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { AdminApiError, type SourdoughAdminClient } from "../../api/client";
import type {
  ActiveAlertItem,
  AgentItem,
  AppsTabId,
  JsonObject,
  OperationalSignalItem,
  OperationalSignalListResponse,
  ScorecardAttribution,
  ScorecardCoverage,
  ScorecardMetricsRow,
  ScorecardRouterAndCache,
  ScorecardStrategicOutput,
  ScorecardThroughput,
  SystemSectionId,
  WorkspaceId,
} from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  formatCompactTokens,
  formatMinorAmount,
  humanActorName,
  humanOutcomeStatus,
} from "../../state/format";
import { SIGNALS_QUERY_ROOT, scorecardQueryKey, signalsQueryKey } from "../../state/queryKeys";
import type { CompanyDataState } from "../../state/snapshotStore";

type WindowDays = 7 | 14 | 30;
type CoverageStatus = "complete" | "partial" | "unknown";

const INTENT_LABELS: Record<string, string> = {
  core_value_delivery: "Core value delivery",
  research_and_experimentation: "Research & experimentation",
  quality_and_verification: "Quality & verification",
  ops_and_maintenance: "Ops & maintenance",
  org_and_tooling: "Org & tooling",
  incident_recovery: "Incident recovery",
  governance_and_compliance: "Governance & compliance",
  noise_or_thrash: "Noise or thrash",
};

const COVERAGE_RANK: Record<CoverageStatus, number> = {
  complete: 0,
  partial: 1,
  unknown: 2,
};

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isCoverageStatus(value: unknown): value is CoverageStatus {
  return value === "complete" || value === "partial" || value === "unknown";
}

function parseWindowDays(value: string): WindowDays | null {
  if (value === "7") return 7;
  if (value === "14") return 14;
  if (value === "30") return 30;
  return null;
}

function requireClient(client: SourdoughAdminClient | null): SourdoughAdminClient {
  if (!client) throw new Error("Control Plane client is not connected.");
  return client;
}

function fmtPct(v: number | null | undefined): string {
  return typeof v === "number" && Number.isFinite(v) ? `${Math.round(v * 100)}%` : "—";
}

function fmtDurationS(seconds: number | null | undefined): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds)) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${(seconds / 60).toFixed(1)}m`;
  if (seconds < 86_400) return `${(seconds / 3600).toFixed(1)}h`;
  return `${(seconds / 86_400).toFixed(1)}d`;
}

function fmtRatio(v: number | null | undefined): string {
  return typeof v === "number" && Number.isFinite(v) ? `${v.toFixed(1)}×` : "—";
}

function fmtDays(days: number | null | undefined): string {
  return typeof days === "number" && Number.isFinite(days) ? `${days.toFixed(1)}d` : "—";
}

function humanIntentLabel(key: string): string {
  return INTENT_LABELS[key] ?? key.replace(/_/g, " ").replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function fmtMinorSafe(minor: number | null | undefined): string {
  return typeof minor === "number" && Number.isFinite(minor)
    ? formatMinorAmount(minor, "USD", 6)
    : "—";
}

function fmtTokensSafe(count: number | null | undefined): string {
  return typeof count === "number" && Number.isFinite(count) ? formatCompactTokens(count) : "0";
}

function pickWorseCoverageStatus(
  current: CoverageStatus | null,
  rawStatus: unknown,
): CoverageStatus | null {
  if (!isCoverageStatus(rawStatus)) return current;
  if (current === null || COVERAGE_RANK[rawStatus] > COVERAGE_RANK[current]) {
    return rawStatus;
  }
  return current;
}

function collectCoverageReasons(reasons: Set<string>, rawReasons: unknown): void {
  if (!Array.isArray(rawReasons)) return;
  for (const reason of rawReasons) {
    if (typeof reason === "string" && reason.trim()) {
      reasons.add(reason.trim());
    }
  }
}

function mergeOmittedCounts(omitted: Record<string, number>, rawCounts: unknown): void {
  if (!isJsonObject(rawCounts)) return;
  for (const [k, v] of Object.entries(rawCounts)) {
    if (typeof v === "number" && Number.isFinite(v) && v > 0) {
      omitted[k] = (omitted[k] ?? 0) + v;
    }
  }
}

function mergeSignalCoverage(
  list: ReadonlyArray<JsonObject | undefined>,
): ScorecardCoverage | null {
  let status: CoverageStatus | null = null;
  const reasons = new Set<string>();
  const omitted: Record<string, number> = {};

  for (const cov of list) {
    if (!isJsonObject(cov)) continue;
    status = pickWorseCoverageStatus(status, cov.status);
    collectCoverageReasons(reasons, cov.reasons);
    mergeOmittedCounts(omitted, cov.omitted_counts);
  }

  if (status === null) return null;
  return {
    status,
    reasons: Array.from(reasons),
    omitted_counts: omitted,
  };
}

function extractRemediationWorkId(sig: OperationalSignalItem): string | null {
  const raw = sig.details?.remediation_work_id;
  return typeof raw === "string" && raw.trim() ? raw.trim() : null;
}

function formatSignalToast(verb: "Acknowledged" | "Resolved", sig: OperationalSignalItem): string {
  const ref = sig.resource_ref?.trim();
  return ref ? `${verb} ${sig.category} signal (${ref}).` : `${verb} ${sig.category} signal.`;
}

function durableSignalTone(sig: OperationalSignalItem): "danger" | "warning" | "success" | "brand" {
  if (sig.severity === "danger") return "danger";
  if (sig.severity === "warning") return "warning";
  if (sig.category === "delight") return "success";
  return "brand";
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

interface AnomalyNavHandlers {
  openAppsTab: (tab: AppsTabId) => void;
  openSystemSection: (section: SystemSectionId) => void;
  setWorkspace: (ws: WorkspaceId) => void;
}

function alertActionConfig(
  alert: ActiveAlertItem,
  nav: AnomalyNavHandlers,
): { actionLabel: string; onAction: () => void } {
  if (alert.kind === "llm_auth_relogin_required") {
    return { actionLabel: "Rotate credential", onAction: () => nav.openSystemSection("settings") };
  }
  if (alert.kind.includes("connector")) {
    return { actionLabel: "Open Connectors", onAction: () => nav.openAppsTab("connectors") };
  }
  if (alert.kind.includes("budget")) {
    return { actionLabel: "Open Finance", onAction: () => nav.setWorkspace("finance") };
  }
  return { actionLabel: "Inspect", onAction: () => nav.openSystemSection("policies") };
}

function buildAlertAnomalyRows(
  alerts: readonly ActiveAlertItem[],
  nav: AnomalyNavHandlers,
): OperationalSignalRow[] {
  return alerts.map((alert, idx) => {
    const action = alertActionConfig(alert, nav);
    return {
      id: `alert:${alert.kind}:${alert.resource_ref}:${idx}`,
      severity: alert.severity === "danger" ? "danger" : "warning",
      category: alert.kind.replace(/_/g, " "),
      resourceRef: alert.resource_ref,
      summary: alert.summary,
      actionLabel: action.actionLabel,
      onAction: action.onAction,
    };
  });
}

function buildLiveAnomalySignals(
  data: CompanyDataState,
  nav: AnomalyNavHandlers,
): OperationalSignalRow[] {
  const alertRows = buildAlertAnomalyRows(data.overview?.active_alerts ?? [], nav);
  const outboxRows: OperationalSignalRow[] = data.outbox
    .filter((o) => o.state === "outcome_unknown")
    .map((ob) => ({
      id: `outbox:${ob.outbox_id}`,
      severity: "danger",
      category: "outbox hold",
      resourceRef: ob.idempotency_key,
      summary: `External action '${ob.action_name}' timed out with unknown outcome.`,
      actionLabel: "Reconcile outbox",
      onAction: () => nav.openAppsTab("outbox"),
    }));
  const deadLetterRows: OperationalSignalRow[] = data.inboxItems
    .filter((i) => i.state === "dead_letter")
    .map((item) => ({
      id: `deadletter:${item.item_id}`,
      severity: "danger",
      category: "dead letter",
      resourceRef: `${item.agent_id}/${item.topic}`,
      summary: item.last_error || `Wake item ${item.item_id} exhausted retries.`,
      actionLabel: "Open Recovery",
      onAction: () => nav.openSystemSection("policies"),
    }));
  const branchRows: OperationalSignalRow[] = data.repoBranches
    .filter((b) => b.kind === "conflict" || b.kind === "consolidation")
    .map((br) => ({
      id: `branch:${br.name}`,
      severity: "warning",
      category: "branch conflict",
      resourceRef: br.name,
      summary: br.subject || `Branch ${br.name} requires Board triage.`,
      actionLabel: "Open Decisions",
      onAction: () => nav.setWorkspace("decisions"),
    }));
  return [...alertRows, ...outboxRows, ...deadLetterRows, ...branchRows];
}

async function fetchActiveSignals(
  client: SourdoughAdminClient,
  signal: AbortSignal,
): Promise<OperationalSignalListResponse> {
  const [openRes, ackedRes] = await Promise.all([
    client.listSignals({ status: "open" }, { signal }),
    client.listSignals({ status: "acked" }, { signal }),
  ]);
  const byId = new Map<string, OperationalSignalItem>();
  for (const item of [...(openRes.items ?? []), ...(ackedRes.items ?? [])]) {
    if (item.status === "open" || item.status === "acked") {
      byId.set(item.signal_id, item);
    }
  }
  const items = Array.from(byId.values()).sort(
    (a, b) => b.updated_at_ns - a.updated_at_ns || b.detected_at_ns - a.detected_at_ns,
  );
  const mergedCov = mergeSignalCoverage([openRes.coverage, ackedRes.coverage]);
  return {
    items,
    coverage: mergedCov
      ? {
          status: mergedCov.status,
          reasons: mergedCov.reasons ?? [],
          omitted_counts: mergedCov.omitted_counts ?? {},
        }
      : {},
  };
}

function ScorecardSummarySection({
  totals,
  routerAndCache,
}: {
  totals: ScorecardMetricsRow | null;
  routerAndCache: ScorecardRouterAndCache | null;
}) {
  const cacheHitRatio = routerAndCache
    ? fmtPct(routerAndCache.cache_hit_ratio)
    : totals
      ? fmtPct(totals.cache_hit_ratio)
      : "—";
  const tokenSpendText = totals
    ? `${formatCompactTokens((totals.total_input_tokens ?? 0) + (totals.total_output_tokens ?? 0))} tok · ${formatMinorAmount(totals.api_cost_minor ?? 0, "USD", 6)}`
    : "0 tokens observed";

  return (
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
          <span className="sd-kpi-val sd-tabular">{cacheHitRatio}</span>
          <span className="sd-muted-small sd-tabular">{tokenSpendText}</span>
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
  );
}

function ThroughputKpiSection({ throughput }: { throughput: ScorecardThroughput }) {
  return (
    <section aria-label="Effectiveness throughput KPIs">
      <div className="sd-kpi-strip">
        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Cycle time p50 / p90</span>
          <span className="sd-kpi-val sd-tabular">
            {fmtDurationS(throughput.cycle_time_p50_s)} /{" "}
            {fmtDurationS(throughput.cycle_time_p90_s)}
          </span>
          <span className="sd-muted-small">Created to verified completion</span>
        </div>

        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Autonomy ratio</span>
          <span className="sd-kpi-val sd-tabular">{fmtRatio(throughput.autonomy_ratio)}</span>
          <span className="sd-muted-small sd-tabular">
            {throughput.board_elicitations} Board elicitation
            {throughput.board_elicitations === 1 ? "" : "s"}
          </span>
        </div>

        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Cost / verified outcome</span>
          <span className="sd-kpi-val sd-tabular">
            {fmtMinorSafe(throughput.cost_per_verified_outcome_minor)}
          </span>
          <span className="sd-muted-small sd-tabular">
            {throughput.verified_outcomes} verified outcome
            {throughput.verified_outcomes === 1 ? "" : "s"}
          </span>
        </div>

        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Deliverable shelf life</span>
          <span className="sd-kpi-val sd-tabular">
            {fmtDays(throughput.deliverable_shelf_life_days)}
          </span>
          <span className="sd-muted-small">Median survival before hotfix or miss</span>
        </div>
      </div>
    </section>
  );
}

function StrategicOutputSection({
  strategicOutput,
}: {
  strategicOutput: ScorecardStrategicOutput;
}) {
  const intentEntries = Object.entries(strategicOutput.by_intent ?? {});
  if (intentEntries.length === 0) return null;

  return (
    <section className="sd-card-block" aria-label="Strategic output distribution">
      <div className="sd-section-head sd-mb-0">
        <div className="sd-section-actions">
          <span className="sd-section-title">Strategic output distribution</span>
          <Badge tone={strategicOutput.noise_ratio > 0.25 ? "warning" : "neutral"} dot={false}>
            Noise {fmtPct(strategicOutput.noise_ratio)}
          </Badge>
        </div>
        {strategicOutput.charter_alignment_note && (
          <span className="sd-muted-small">{strategicOutput.charter_alignment_note}</span>
        )}
      </div>

      <div className="sd-intent-grid">
        {intentEntries.map(([intentKey, bucket]) => {
          const pct = Math.round((bucket.share ?? 0) * 100);
          return (
            <div key={intentKey} className="sd-intent-card">
              <div className="sd-attention-top">
                <span className="sd-label">{humanIntentLabel(intentKey)}</span>
                <span className="sd-mono sd-muted-small sd-tabular">{pct}%</span>
              </div>
              <Progress label={`${humanIntentLabel(intentKey)} ${pct}%`} value={pct} max={100} />
              <span className="sd-muted-small sd-tabular">
                {bucket.count} shift{bucket.count === 1 ? "" : "s"} · {fmtTokensSafe(bucket.tokens)}{" "}
                tok · {fmtMinorSafe(bucket.api_cost_minor)}
              </span>
            </div>
          );
        })}
      </div>
    </section>
  );
}

function InitiativeAttributionSection({
  attribution,
  windowDays,
  onOpenWorkDetail,
}: {
  attribution: ScorecardAttribution;
  windowDays: WindowDays;
  onOpenWorkDetail: (workId: string) => void;
}) {
  return (
    <section className="sd-card-block" aria-label="Initiative attribution">
      <div className="sd-section-head sd-mb-0">
        <span className="sd-section-title">
          Initiative attribution ({attribution.initiatives.length})
        </span>
        <span className="sd-coord-cap sd-tabular">
          DEDUPLICATED SUBTREE SHIFTS · {windowDays}D API SPEND{" "}
          {fmtMinorSafe(attribution.daily_cash_spend_minor)}
        </span>
      </div>

      {attribution.initiatives.length === 0 ? (
        <EmptyResult empty="No active or completed initiatives recorded in this window." />
      ) : (
        <div className="sd-table-scroll">
          <table className="sd-data-table">
            <thead>
              <tr>
                <th scope="col">Initiative</th>
                <th scope="col" data-align="right">
                  Subtasks
                </th>
                <th scope="col" data-align="right">
                  Unique shifts
                </th>
                <th scope="col" data-align="right">
                  Tokens
                </th>
                <th scope="col" data-align="right">
                  API spend
                </th>
                <th scope="col">Outcome</th>
              </tr>
            </thead>
            <tbody>
              {attribution.initiatives.map((init) => {
                const outcome = humanOutcomeStatus(init.outcome_status);
                return (
                  <tr key={init.work_id}>
                    <td>
                      <Button
                        type="button"
                        emphasis="quiet"
                        size="compact"
                        onClick={() => onOpenWorkDetail(init.work_id)}
                      >
                        {init.title}
                      </Button>
                    </td>
                    <td data-align="right" className="sd-tabular">
                      {init.children_done}/{init.children_total}
                    </td>
                    <td data-align="right" className="sd-tabular">
                      {init.unique_shift_count}
                    </td>
                    <td data-align="right" className="sd-tabular">
                      {fmtTokensSafe(init.tokens_total)}
                    </td>
                    <td data-align="right" className="sd-tabular">
                      {fmtMinorSafe(init.api_cost_minor)}
                    </td>
                    <td>
                      {outcome ? (
                        <Status tone={outcome.tone} label={outcome.label} />
                      ) : (
                        <span className="sd-muted-small">{init.outcome_status || "—"}</span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function RouterAndCacheSection({ routerAndCache }: { routerAndCache: ScorecardRouterAndCache }) {
  const routerEntries = Object.entries(routerAndCache.by_router_reason ?? {});

  return (
    <section className="sd-card-block" aria-label="Prompt cache and router efficiency">
      <div className="sd-section-head sd-mb-0">
        <span className="sd-section-title">Prompt cache &amp; router efficiency</span>
        <span className="sd-coord-cap sd-tabular">
          PROMPT CACHE HIT {fmtPct(routerAndCache.cache_hit_ratio)} ·{" "}
          {formatCompactTokens(routerAndCache.total_cached_tokens)} /{" "}
          {formatCompactTokens(routerAndCache.total_input_tokens)} CACHED INPUT
        </span>
      </div>

      {routerEntries.length > 0 && (
        <div className="sd-table-scroll">
          <table className="sd-data-table">
            <thead>
              <tr>
                <th scope="col">Router reason</th>
                <th scope="col" data-align="right">
                  Requests
                </th>
                <th scope="col" data-align="right">
                  Cache hit
                </th>
                <th scope="col" data-align="right">
                  Input tok
                </th>
                <th scope="col" data-align="right">
                  API spend
                </th>
              </tr>
            </thead>
            <tbody>
              {routerEntries.map(([reason, row]) => (
                <tr key={reason}>
                  <td className="sd-mono">{reason}</td>
                  <td data-align="right" className="sd-tabular">
                    {row.requests}
                  </td>
                  <td data-align="right" className="sd-tabular">
                    {fmtPct(row.cache_hit_ratio)}
                  </td>
                  <td data-align="right" className="sd-tabular">
                    {fmtTokensSafe(row.input_tokens)}
                  </td>
                  <td data-align="right" className="sd-tabular">
                    {fmtMinorSafe(row.api_cost_minor)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function EmployeeEffectivenessSection({
  byAgent,
  agents,
  onOpenEmployeeDesk,
}: {
  byAgent: readonly ScorecardMetricsRow[];
  agents: readonly AgentItem[];
  onOpenEmployeeDesk: (agentId: string) => void;
}) {
  if (byAgent.length === 0) return null;

  return (
    <section className="sd-card-block" aria-label="Effectiveness by employee">
      <div className="sd-section-head sd-mb-0">
        <span className="sd-section-title">Employee effectiveness ({byAgent.length})</span>
      </div>
      <div className="sd-table-scroll">
        <table className="sd-data-table">
          <thead>
            <tr>
              <th scope="col">Employee</th>
              <th scope="col" data-align="right">
                Shifts
              </th>
              <th scope="col" data-align="right">
                Success
              </th>
              <th scope="col" data-align="right">
                First-pass
              </th>
              <th scope="col" data-align="right">
                Cache hit
              </th>
              <th scope="col" data-align="right">
                Denials
              </th>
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
                        onClick={() => onOpenEmployeeDesk(aid)}
                      >
                        {humanActorName(aid, agents)}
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
  );
}

function DurableSignalRow({
  sig,
  agents,
  ackingThis,
  resolvingThis,
  anyMutating,
  onOpenWorkDetail,
  onAck,
  onResolve,
}: {
  sig: OperationalSignalItem;
  agents: readonly AgentItem[];
  ackingThis: boolean;
  resolvingThis: boolean;
  anyMutating: boolean;
  onOpenWorkDetail: (workId: string) => void;
  onAck: (signalId: string) => void;
  onResolve: (signalId: string) => void;
}) {
  const remediationWorkId = extractRemediationWorkId(sig);

  return (
    <div className="sd-policy-rule-row sd-signal-row">
      <div className="sd-signal-row-copy">
        <div className="sd-section-actions">
          <Status
            tone={durableSignalTone(sig)}
            label={sig.status === "acked" ? `${sig.category} · acked` : sig.category}
          />
          {sig.resource_ref?.trim() && (
            <span className="sd-mono sd-muted-small">{sig.resource_ref}</span>
          )}
        </div>
        <span className="sd-label">{sig.summary}</span>
        {sig.acked_by && (
          <span className="sd-muted-small">
            Acknowledged by {humanActorName(sig.acked_by, agents)}
          </span>
        )}
      </div>
      <div className="sd-section-actions">
        {remediationWorkId && (
          <Button
            type="button"
            size="compact"
            emphasis="quiet"
            onClick={() => onOpenWorkDetail(remediationWorkId)}
          >
            Open {remediationWorkId}
          </Button>
        )}
        {sig.status === "open" && (
          <Button
            type="button"
            size="compact"
            emphasis="soft"
            pending={ackingThis}
            pendingLabel="Acking"
            disabled={anyMutating}
            onClick={() => onAck(sig.signal_id)}
          >
            Ack
          </Button>
        )}
        <Button
          type="button"
          size="compact"
          emphasis="quiet"
          pending={resolvingThis}
          pendingLabel="Resolving"
          disabled={anyMutating}
          onClick={() => onResolve(sig.signal_id)}
        >
          Resolve
        </Button>
      </div>
    </div>
  );
}

function OperationalSignalsSection({
  totalSignalCount,
  dangerCount,
  durableSignals,
  liveAnomalySignals,
  signalsError,
  signalsCoverage,
  agents,
  ackingSignalId,
  resolvingSignalId,
  anyMutating,
  onRetrySignals,
  onAssignTriage,
  onOpenWorkDetail,
  onAck,
  onResolve,
}: {
  totalSignalCount: number;
  dangerCount: number;
  durableSignals: readonly OperationalSignalItem[];
  liveAnomalySignals: readonly OperationalSignalRow[];
  signalsError: Error | null;
  signalsCoverage: ScorecardCoverage | null;
  agents: readonly AgentItem[];
  ackingSignalId: string | null;
  resolvingSignalId: string | null;
  anyMutating: boolean;
  onRetrySignals: () => void;
  onAssignTriage: () => void;
  onOpenWorkDetail: (workId: string) => void;
  onAck: (signalId: string) => void;
  onResolve: (signalId: string) => void;
}) {
  return (
    <section className="sd-card-block" aria-label="Operational signals inbox">
      <div className="sd-section-head sd-mb-0">
        <div className="sd-section-actions">
          <span className="sd-section-title">
            Operational signals &amp; exceptions ({totalSignalCount})
          </span>
          {dangerCount > 0 && (
            <Badge tone="danger" dot={false}>
              {dangerCount} critical
            </Badge>
          )}
        </div>
        <Button type="button" size="compact" emphasis="soft" onClick={onAssignTriage}>
          Assign triage to CEO
        </Button>
      </div>

      {signalsError && (
        <Notice
          tone="warning"
          title="Could not load durable operational signals"
          action={
            <Button type="button" size="compact" emphasis="quiet" onClick={onRetrySignals}>
              Retry
            </Button>
          }
        >
          {signalsError.message}
        </Notice>
      )}

      {signalsCoverage?.status === "partial" && (
        <Notice tone="warning" title="Partial durable signals coverage">
          Durable operational signals reached their query ceiling and may omit older active rows
          {signalsCoverage.reasons && signalsCoverage.reasons.length > 0
            ? ` (${signalsCoverage.reasons.join(", ")})`
            : ""}
          .
        </Notice>
      )}

      {totalSignalCount === 0 ? (
        <EmptyResult empty="No active operational signals, alerts, or exceptions." />
      ) : (
        <div className="sd-signal-list">
          {durableSignals.map((sig) => (
            <DurableSignalRow
              key={`sig:${sig.signal_id}`}
              sig={sig}
              agents={agents}
              ackingThis={ackingSignalId === sig.signal_id}
              resolvingThis={resolvingSignalId === sig.signal_id}
              anyMutating={anyMutating}
              onOpenWorkDetail={onOpenWorkDetail}
              onAck={onAck}
              onResolve={onResolve}
            />
          ))}

          {liveAnomalySignals.map((sig) => (
            <div key={sig.id} className="sd-policy-rule-row sd-signal-row">
              <div className="sd-signal-row-copy">
                <div className="sd-section-actions">
                  <Status tone={sig.severity} label={sig.category} />
                  <span className="sd-mono sd-muted-small">{sig.resourceRef}</span>
                </div>
                <span className="sd-label">{sig.summary}</span>
              </div>
              <Button type="button" size="compact" emphasis="quiet" onClick={sig.onAction}>
                {sig.actionLabel}
              </Button>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

function coverageBadgeTone(status: CoverageStatus | undefined): "success" | "warning" | "neutral" {
  if (status === "complete") return "success";
  if (status === "partial") return "warning";
  return "neutral";
}

function formatOmittedSummary(coverage: ScorecardCoverage | null): string {
  const entries = Object.entries(coverage?.omitted_counts ?? {}).filter(([, v]) => v > 0);
  return entries.map(([k, v]) => `${k}: ${v} omitted`).join(", ");
}

function normalizeQueryError(isError: boolean, error: unknown, fallback: string): Error | null {
  if (!isError) return null;
  return error instanceof Error ? error : new Error(fallback);
}

function ScorecardNotices({
  scorecardError,
  coverage,
  onRetryScorecard,
}: {
  scorecardError: Error | null;
  coverage: ScorecardCoverage | null;
  onRetryScorecard: () => void;
}) {
  const omittedSummary = formatOmittedSummary(coverage);
  const reasonsText =
    coverage?.reasons && coverage.reasons.length > 0 ? ` (${coverage.reasons.join(", ")})` : "";

  return (
    <>
      {scorecardError && (
        <Notice
          tone="warning"
          title="Could not load company scorecard"
          action={
            <Button size="compact" emphasis="quiet" onClick={onRetryScorecard}>
              Retry
            </Button>
          }
        >
          {scorecardError.message}
        </Notice>
      )}

      {coverage?.status === "partial" && (
        <Notice tone="warning" title="Partial telemetry coverage">
          Some effectiveness queries reached their scan ceiling and reflect partial history
          {reasonsText}
          {omittedSummary ? ` · ${omittedSummary}` : ""}.
        </Notice>
      )}
    </>
  );
}

function EffectivenessHeader({
  windowDays,
  totalSignalCount,
  coverageStatus,
  onChangeWindowDays,
}: {
  windowDays: WindowDays;
  totalSignalCount: number;
  coverageStatus: CoverageStatus | undefined;
  onChangeWindowDays: (next: WindowDays) => void;
}) {
  return (
    <div className="sd-page-header">
      <div className="sd-page-header-copy">
        <h1 className="sd-page-headline">Effectiveness &amp; Signals</h1>
        <span className="sd-coord-cap">
          COMPANY-WIDE SCORECARD ({windowDays}D) · {totalSignalCount} ACTIVE SIGNAL
          {totalSignalCount === 1 ? "" : "S"}
        </span>
      </div>

      <div className="sd-section-actions">
        {coverageStatus && (
          <Badge tone={coverageBadgeTone(coverageStatus)} dot={false}>
            Coverage: {coverageStatus}
          </Badge>
        )}
        <Tabs
          label="Scorecard time window"
          presentation="pill"
          value={String(windowDays)}
          onValueChange={(v) => {
            const next = parseWindowDays(v);
            if (next !== null) onChangeWindowDays(next);
          }}
          items={[
            { id: "7", label: "7d" },
            { id: "14", label: "14d" },
            { id: "30", label: "30d" },
          ]}
        />
      </div>
    </div>
  );
}

export function CompanyEffectivenessView() {
  const {
    client,
    data,
    openEmployeeDesk,
    openDirectCeo,
    openWorkDetail,
    openAppsTab,
    openSystemSection,
    setWorkspace,
    refreshAll,
    pushToast,
  } = useCompany();

  const queryClient = useQueryClient();
  const [windowDays, setWindowDays] = useState<WindowDays>(7);

  const scorecardQuery = useQuery({
    queryKey: scorecardQueryKey(undefined, windowDays),
    queryFn: ({ signal }) => requireClient(client).getScorecard(undefined, windowDays, { signal }),
    enabled: Boolean(client),
  });

  const signalsQuery = useQuery({
    queryKey: signalsQueryKey(),
    queryFn: ({ signal }) => fetchActiveSignals(requireClient(client), signal),
    enabled: Boolean(client),
  });

  const handleSignalMutationError = (err: unknown, fallbackMessage: string) => {
    pushToast(err instanceof Error ? err.message : fallbackMessage);
    if (err instanceof AdminApiError && (err.status === 409 || err.status === 404)) {
      void queryClient.invalidateQueries({ queryKey: SIGNALS_QUERY_ROOT });
    }
  };

  const ackSignalMutation = useMutation({
    mutationFn: (signalId: string) => requireClient(client).ackSignal(signalId),
    onSuccess: async (updated) => {
      pushToast(formatSignalToast("Acknowledged", updated));
      await queryClient.invalidateQueries({ queryKey: SIGNALS_QUERY_ROOT });
    },
    onError: (err) => handleSignalMutationError(err, "Could not acknowledge signal."),
  });

  const resolveSignalMutation = useMutation({
    mutationFn: ({ signalId, note }: { signalId: string; note?: string }) =>
      requireClient(client).resolveSignal(signalId, note),
    onSuccess: async (updated) => {
      pushToast(formatSignalToast("Resolved", updated));
      await queryClient.invalidateQueries({ queryKey: SIGNALS_QUERY_ROOT });
      await refreshAll();
    },
    onError: (err) => handleSignalMutationError(err, "Could not resolve signal."),
  });

  const scorecard = scorecardQuery.data ?? null;
  const coverage = scorecard?.coverage ?? null;

  const durableSignals = useMemo<OperationalSignalItem[]>(() => {
    const raw = signalsQuery.data?.items;
    if (!Array.isArray(raw)) return [];
    return raw.filter((s) => s.status === "open" || s.status === "acked");
  }, [signalsQuery.data]);

  const signalsCoverage = useMemo<ScorecardCoverage | null>(
    () => mergeSignalCoverage([signalsQuery.data?.coverage]),
    [signalsQuery.data],
  );

  const liveAnomalySignals = useMemo<OperationalSignalRow[]>(
    () => buildLiveAnomalySignals(data, { openAppsTab, openSystemSection, setWorkspace }),
    [data, openAppsTab, openSystemSection, setWorkspace],
  );

  const totalSignalCount = durableSignals.length + liveAnomalySignals.length;
  const dangerCount =
    durableSignals.filter((s) => s.severity === "danger").length +
    liveAnomalySignals.filter((s) => s.severity === "danger").length;

  const scorecardError = normalizeQueryError(
    scorecardQuery.isError,
    scorecardQuery.error,
    "Scorecard query failed.",
  );
  const signalsError = normalizeQueryError(
    signalsQuery.isError,
    signalsQuery.error,
    "Operational signals query failed.",
  );
  const ackingSignalId = ackSignalMutation.isPending ? (ackSignalMutation.variables ?? null) : null;
  const resolvingSignalId = resolveSignalMutation.isPending
    ? (resolveSignalMutation.variables?.signalId ?? null)
    : null;

  return (
    <div className="sd-fleet-scroll">
      <section
        className="sd-stage-inner"
        aria-label="Company effectiveness and operational signals"
      >
        <EffectivenessHeader
          windowDays={windowDays}
          totalSignalCount={totalSignalCount}
          coverageStatus={coverage?.status}
          onChangeWindowDays={setWindowDays}
        />

        <ScorecardNotices
          scorecardError={scorecardError}
          coverage={coverage}
          onRetryScorecard={() => void scorecardQuery.refetch()}
        />

        <ScorecardSummarySection
          totals={scorecard?.company_totals ?? null}
          routerAndCache={scorecard?.router_and_cache ?? null}
        />

        {scorecard?.throughput && <ThroughputKpiSection throughput={scorecard.throughput} />}

        {scorecard?.strategic_output && (
          <StrategicOutputSection strategicOutput={scorecard.strategic_output} />
        )}

        {scorecard?.attribution && (
          <InitiativeAttributionSection
            attribution={scorecard.attribution}
            windowDays={windowDays}
            onOpenWorkDetail={openWorkDetail}
          />
        )}

        {scorecard?.router_and_cache && (
          <RouterAndCacheSection routerAndCache={scorecard.router_and_cache} />
        )}

        <EmployeeEffectivenessSection
          byAgent={scorecard?.by_agent ?? []}
          agents={data.agents}
          onOpenEmployeeDesk={openEmployeeDesk}
        />

        <OperationalSignalsSection
          totalSignalCount={totalSignalCount}
          dangerCount={dangerCount}
          durableSignals={durableSignals}
          liveAnomalySignals={liveAnomalySignals}
          signalsError={signalsError}
          signalsCoverage={signalsCoverage}
          agents={data.agents}
          ackingSignalId={ackingSignalId}
          resolvingSignalId={resolvingSignalId}
          anyMutating={ackSignalMutation.isPending || resolveSignalMutation.isPending}
          onRetrySignals={() => void signalsQuery.refetch()}
          onAssignTriage={() =>
            openDirectCeo({
              contextLabel: "Operational signals triage",
              initialText:
                "Review current operational alerts, exceptions, and scorecard bottlenecks and propose corrective actions.",
              createGoal: true,
            })
          }
          onOpenWorkDetail={openWorkDetail}
          onAck={(signalId) => ackSignalMutation.mutate(signalId)}
          onResolve={(signalId) => resolveSignalMutation.mutate({ signalId })}
        />
      </section>
    </div>
  );
}
