import { Badge, Button, EmptyResult, Notice, Progress, Status, Tabs } from "@openboa/yogurt";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { AdminApiError } from "../../api/client";
import type {
  OperationalSignalItem,
  OperationalSignalListResponse,
  ScorecardCoverage,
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

const COVERAGE_RANK: Record<"complete" | "partial" | "unknown", number> = {
  complete: 0,
  partial: 1,
  unknown: 2,
};

function fmtMinorSafe(minor: number | null | undefined): string {
  return typeof minor === "number" && Number.isFinite(minor)
    ? formatMinorAmount(minor, "USD", 6)
    : "—";
}

function fmtTokensSafe(count: number | null | undefined): string {
  return typeof count === "number" && Number.isFinite(count) ? formatCompactTokens(count) : "0";
}

function mergeSignalCoverage(
  list: ReadonlyArray<Record<string, unknown> | undefined>,
): ScorecardCoverage | null {
  let status: "complete" | "partial" | "unknown" | null = null;
  const reasons = new Set<string>();
  const omitted: Record<string, number> = {};

  for (const cov of list) {
    if (!cov || typeof cov !== "object") continue;
    const rawStatus = cov.status;
    if (rawStatus === "complete" || rawStatus === "partial" || rawStatus === "unknown") {
      if (status === null || COVERAGE_RANK[rawStatus] > COVERAGE_RANK[status]) {
        status = rawStatus;
      }
    }
    if (Array.isArray(cov.reasons)) {
      for (const reason of cov.reasons) {
        if (typeof reason === "string" && reason.trim()) reasons.add(reason.trim());
      }
    }
    if (cov.omitted_counts && typeof cov.omitted_counts === "object") {
      for (const [k, v] of Object.entries(cov.omitted_counts as Record<string, unknown>)) {
        if (typeof v === "number" && Number.isFinite(v) && v > 0) {
          omitted[k] = (omitted[k] ?? 0) + v;
        }
      }
    }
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
  const [windowDays, setWindowDays] = useState<7 | 14 | 30>(7);

  const scorecardQuery = useQuery({
    queryKey: scorecardQueryKey(undefined, windowDays),
    queryFn: ({ signal }) => client!.getScorecard(undefined, windowDays, { signal }),
    enabled: Boolean(client),
  });

  const signalsQuery = useQuery({
    queryKey: signalsQueryKey(),
    queryFn: async ({ signal }): Promise<OperationalSignalListResponse> => {
      const [openRes, ackedRes] = await Promise.all([
        client!.listSignals({ status: "open" }, { signal }),
        client!.listSignals({ status: "acked" }, { signal }),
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
    },
    enabled: Boolean(client),
  });

  const ackSignalMutation = useMutation({
    mutationFn: (signalId: string) => client!.ackSignal(signalId),
    onSuccess: async (updated) => {
      pushToast(formatSignalToast("Acknowledged", updated));
      await queryClient.invalidateQueries({ queryKey: SIGNALS_QUERY_ROOT });
    },
    onError: (err) => {
      pushToast(err instanceof Error ? err.message : "Could not acknowledge signal.");
      if (err instanceof AdminApiError && (err.status === 409 || err.status === 404)) {
        void queryClient.invalidateQueries({ queryKey: SIGNALS_QUERY_ROOT });
      }
    },
  });

  const resolveSignalMutation = useMutation({
    mutationFn: ({ signalId, note }: { signalId: string; note?: string }) =>
      client!.resolveSignal(signalId, note),
    onSuccess: async (updated) => {
      pushToast(formatSignalToast("Resolved", updated));
      await queryClient.invalidateQueries({ queryKey: SIGNALS_QUERY_ROOT });
      await refreshAll();
    },
    onError: (err) => {
      pushToast(err instanceof Error ? err.message : "Could not resolve signal.");
      if (err instanceof AdminApiError && (err.status === 409 || err.status === 404)) {
        void queryClient.invalidateQueries({ queryKey: SIGNALS_QUERY_ROOT });
      }
    },
  });

  const scorecard = scorecardQuery.data ?? null;
  const totals = scorecard?.company_totals ?? null;
  const byAgent = scorecard?.by_agent ?? [];
  const coverage = scorecard?.coverage ?? null;
  const throughput = scorecard?.throughput ?? null;
  const strategicOutput = scorecard?.strategic_output ?? null;
  const attribution = scorecard?.attribution ?? null;
  const routerAndCache = scorecard?.router_and_cache ?? null;

  const durableSignals = useMemo<OperationalSignalItem[]>(() => {
    const raw = signalsQuery.data?.items;
    if (!Array.isArray(raw)) return [];
    return raw.filter((s) => s.status === "open" || s.status === "acked");
  }, [signalsQuery.data]);

  const signalsCoverage = useMemo<ScorecardCoverage | null>(
    () => mergeSignalCoverage([signalsQuery.data?.coverage]),
    [signalsQuery.data],
  );

  const liveAnomalySignals = useMemo<OperationalSignalRow[]>(() => {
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

  const totalSignalCount = durableSignals.length + liveAnomalySignals.length;
  const dangerCount =
    durableSignals.filter((s) => s.severity === "danger").length +
    liveAnomalySignals.filter((s) => s.severity === "danger").length;

  const intentEntries = useMemo(() => {
    if (!strategicOutput?.by_intent) return [];
    return Object.entries(strategicOutput.by_intent);
  }, [strategicOutput]);

  const routerEntries = useMemo(() => {
    if (!routerAndCache?.by_router_reason) return [];
    return Object.entries(routerAndCache.by_router_reason);
  }, [routerAndCache]);

  const coverageTone =
    coverage?.status === "complete"
      ? "success"
      : coverage?.status === "partial"
        ? "warning"
        : "neutral";

  const omittedSummary = useMemo(() => {
    const entries = Object.entries(coverage?.omitted_counts ?? {}).filter(([, v]) => v > 0);
    if (entries.length === 0) return "";
    return entries.map(([k, v]) => `${k}: ${v} omitted`).join(", ");
  }, [coverage]);

  return (
    <div className="sd-fleet-scroll">
      <div className="sd-stage-inner" aria-label="Company effectiveness and operational signals">
        <div className="sd-page-header">
          <div className="sd-page-header-copy">
            <h1 className="sd-page-headline">Effectiveness &amp; Signals</h1>
            <span className="sd-coord-cap">
              COMPANY-WIDE SCORECARD ({windowDays}D) · {totalSignalCount} ACTIVE SIGNAL
              {totalSignalCount === 1 ? "" : "S"}
            </span>
          </div>

          <div className="sd-section-actions">
            {coverage?.status && (
              <Badge tone={coverageTone} dot={false}>
                Coverage: {coverage.status}
              </Badge>
            )}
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
        </div>

        {scorecardQuery.isError && (
          <Notice
            tone="warning"
            title="Could not load company scorecard"
            action={
              <Button size="compact" emphasis="quiet" onClick={() => void scorecardQuery.refetch()}>
                Retry
              </Button>
            }
          >
            {scorecardQuery.error instanceof Error
              ? scorecardQuery.error.message
              : "Scorecard query failed."}
          </Notice>
        )}

        {coverage?.status === "partial" && (
          <Notice tone="warning" title="Partial telemetry coverage">
            Some effectiveness queries reached their scan ceiling and reflect partial history
            {coverage.reasons && coverage.reasons.length > 0
              ? ` (${coverage.reasons.join(", ")})`
              : ""}
            {omittedSummary ? ` · ${omittedSummary}` : ""}.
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
                {routerAndCache
                  ? fmtPct(routerAndCache.cache_hit_ratio)
                  : totals
                    ? fmtPct(totals.cache_hit_ratio)
                    : "—"}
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

        {throughput && (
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
        )}

        {strategicOutput && intentEntries.length > 0 && (
          <section className="sd-card-block" aria-label="Strategic output distribution">
            <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
              <div className="sd-section-actions">
                <span className="sd-section-title">Strategic output distribution</span>
                <Badge
                  tone={strategicOutput.noise_ratio > 0.25 ? "warning" : "neutral"}
                  dot={false}
                >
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
                    <Progress
                      label={`${humanIntentLabel(intentKey)} ${pct}%`}
                      value={pct}
                      max={100}
                    />
                    <span className="sd-muted-small sd-tabular">
                      {bucket.count} shift{bucket.count === 1 ? "" : "s"} ·{" "}
                      {fmtTokensSafe(bucket.tokens)} tok · {fmtMinorSafe(bucket.api_cost_minor)}
                    </span>
                  </div>
                );
              })}
            </div>
          </section>
        )}

        {attribution && (
          <section className="sd-card-block" aria-label="Initiative attribution">
            <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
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
                              onClick={() => openWorkDetail(init.work_id)}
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
        )}

        {routerAndCache && (
          <section className="sd-card-block" aria-label="Prompt cache and router efficiency">
            <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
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
        )}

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
                Operational signals &amp; exceptions ({totalSignalCount})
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

          {signalsQuery.isError && (
            <Notice
              tone="warning"
              title="Could not load durable operational signals"
              action={
                <Button
                  type="button"
                  size="compact"
                  emphasis="quiet"
                  onClick={() => void signalsQuery.refetch()}
                >
                  Retry
                </Button>
              }
            >
              {signalsQuery.error instanceof Error
                ? signalsQuery.error.message
                : "Operational signals query failed."}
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
              {durableSignals.map((sig) => {
                const ackingThis =
                  ackSignalMutation.isPending && ackSignalMutation.variables === sig.signal_id;
                const resolvingThis =
                  resolveSignalMutation.isPending &&
                  resolveSignalMutation.variables?.signalId === sig.signal_id;
                const anyMutating = ackSignalMutation.isPending || resolveSignalMutation.isPending;
                const remediationWorkId = extractRemediationWorkId(sig);

                return (
                  <div key={`sig:${sig.signal_id}`} className="sd-policy-rule-row sd-signal-row">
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
                          Acknowledged by {humanActorName(sig.acked_by, data.agents)}
                        </span>
                      )}
                    </div>
                    <div className="sd-section-actions">
                      {remediationWorkId && (
                        <Button
                          type="button"
                          size="compact"
                          emphasis="quiet"
                          onClick={() => openWorkDetail(remediationWorkId)}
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
                          onClick={() => ackSignalMutation.mutate(sig.signal_id)}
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
                        onClick={() => resolveSignalMutation.mutate({ signalId: sig.signal_id })}
                      >
                        Resolve
                      </Button>
                    </div>
                  </div>
                );
              })}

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
      </div>
    </div>
  );
}
