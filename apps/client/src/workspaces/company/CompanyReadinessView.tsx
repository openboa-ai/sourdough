import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Badge, Button, EmptyResult, Notice, Progress, Status } from "@openboa/yogurt";
import { AdminApiError } from "../../api/client";
import type {
  CompanyReadinessReportDto,
  ReadinessCheckDto,
  ScorecardCoverage,
} from "../../api/types";
import { useCompany } from "../../state/companyStore";
import { READINESS_QUERY_ROOT, readinessQueryKey } from "../../state/queryKeys";
import { computeCompanyReadiness, type ReadinessLevel } from "./readinessModel";

const LEVEL_SEQUENCE: readonly ReadinessLevel[] = ["L1", "L2", "L3", "L4", "L5"];
const FALLBACK_LEVEL_LABELS: Record<ReadinessLevel, string> = {
  L1: "Bootstrapped",
  L2: "Sandboxed",
  L3: "Standardized",
  L4: "Optimized",
  L5: "Live-Ready",
};

interface DisplayLevelStep {
  level: string;
  label: string;
  scorePct: number;
  unlocked: boolean;
  passed: number;
  failed: number;
  dangerFailures: number;
}

interface DisplayPillar {
  id: string;
  name: string;
  description?: string;
  passed: number;
  failed: number;
  skipped: number;
  scorePct: number;
  tone: "success" | "warning" | "danger";
}

interface DisplayFailingCheck {
  id: string;
  pillarId: string;
  pillarName: string;
  level?: string;
  severity: "warning" | "danger";
  title: string;
  detail: string;
  targetPath?: string;
  remediationPrompt: string;
}

export function isValidLiveReadiness(value: unknown): value is CompanyReadinessReportDto {
  if (!value || typeof value !== "object") return false;
  const candidate = value as Partial<CompanyReadinessReportDto>;
  return (
    typeof candidate.level === "string" &&
    typeof candidate.level_label === "string" &&
    typeof candidate.overall_score === "number" &&
    typeof candidate.live_gate_ready === "boolean" &&
    Array.isArray(candidate.pillars) &&
    Array.isArray(candidate.checks)
  );
}

function checkStatusTone(
  check: ReadinessCheckDto,
): "success" | "warning" | "danger" | "neutral" {
  if (check.status === "passed") return "success";
  if (check.status === "skipped") return "neutral";
  return check.severity === "danger" ? "danger" : "warning";
}

export function CompanyReadinessView() {
  const {
    client,
    data,
    syncError,
    openDirectCeo,
    openWorkDetail,
    openWorkNew,
    openRepoFile,
    openRepoFilter,
    refreshAll,
    pushToast,
  } = useCompany();

  const queryClient = useQueryClient();
  const [assignedWorkByCheck, setAssignedWorkByCheck] = useState<Record<string, string>>({});
  const instanceScope = `${client?.baseUrl ?? ""}:${data.status?.instance_id ?? ""}`;

  useEffect(() => {
    setAssignedWorkByCheck({});
  }, [instanceScope]);

  const readinessQuery = useQuery({
    queryKey: readinessQueryKey(),
    queryFn: ({ signal }) => client!.getReadiness({ signal }),
    enabled: Boolean(client),
  });

  const liveReport = useMemo(
    () => (isValidLiveReadiness(readinessQuery.data) ? readinessQuery.data : null),
    [readinessQuery.data],
  );
  const fallbackReport = useMemo(() => computeCompanyReadiness(data), [data]);

  const showFallbackNotice =
    !liveReport &&
    (!client ||
      readinessQuery.isError ||
      (readinessQuery.isSuccess && !isValidLiveReadiness(readinessQuery.data)));

  const existingFilePaths = useMemo(
    () => new Set(data.repoFiles.filter((f) => f.kind === "file").map((f) => f.path)),
    [data.repoFiles],
  );

  const assignFixMutation = useMutation({
    mutationFn: (checkId: string) => client!.assignReadinessFix(checkId),
    onSuccess: async (res) => {
      setAssignedWorkByCheck((prev) => ({ ...prev, [res.check_id]: res.work_id }));
      pushToast(
        res.deduplicated
          ? `Readiness fix already open (${res.work_id}): ${res.title}`
          : `Assigned readiness fix ${res.work_id}: ${res.title}`,
      );
      await queryClient.invalidateQueries({ queryKey: READINESS_QUERY_ROOT });
      await refreshAll();
    },
    onError: (err) => {
      pushToast(err instanceof Error ? err.message : "Could not assign readiness fix.");
      if (err instanceof AdminApiError && (err.status === 409 || err.status === 404)) {
        void queryClient.invalidateQueries({ queryKey: READINESS_QUERY_ROOT });
      }
    },
  });

  const viewModel = useMemo(() => {
    if (liveReport) {
      const checks = liveReport.checks ?? [];
      const pillarById = new Map((liveReport.pillars ?? []).map((p) => [p.pillar_id, p.title]));
      const dangerPillars = new Set(
        checks
          .filter((c) => c.status === "failed" && c.severity === "danger")
          .map((c) => c.pillar_id),
      );
      const pillars: DisplayPillar[] = (liveReport.pillars ?? []).map((p) => ({
        id: p.pillar_id,
        name: p.title,
        passed: p.passed,
        failed: p.failed,
        skipped: p.skipped,
        scorePct: Math.round(p.score * 100),
        tone: p.failed === 0 ? "success" : dangerPillars.has(p.pillar_id) ? "danger" : "warning",
      }));
      const failingChecks: DisplayFailingCheck[] = checks
        .filter((c) => c.status === "failed")
        .map((c) => ({
          id: c.check_id,
          pillarId: c.pillar_id,
          pillarName: pillarById.get(c.pillar_id) ?? c.pillar_id,
          level: c.level,
          severity: c.severity === "danger" ? "danger" : "warning",
          title: c.title,
          detail: c.detail,
          targetPath: c.target_path || undefined,
          remediationPrompt: c.remediation_prompt,
        }));
      const levels: DisplayLevelStep[] =
        liveReport.levels && liveReport.levels.length > 0
          ? liveReport.levels.map((lv) => ({
              level: lv.level,
              label: lv.label,
              scorePct: Math.round(lv.score * 100),
              unlocked: lv.unlocked,
              passed: lv.passed,
              failed: lv.failed,
              dangerFailures: lv.danger_failures,
            }))
          : LEVEL_SEQUENCE.map((lvl) => ({
              level: lvl,
              label: FALLBACK_LEVEL_LABELS[lvl],
              scorePct: 0,
              unlocked: LEVEL_SEQUENCE.indexOf(lvl) <= LEVEL_SEQUENCE.indexOf(liveReport.level as ReadinessLevel),
              passed: 0,
              failed: 0,
              dangerFailures: 0,
            }));

      const passedChecks = checks.filter((c) => c.status === "passed").length;
      const skippedChecks = checks.filter((c) => c.status === "skipped").length;
      const evaluatedChecks = passedChecks + failingChecks.length;
      const customCriteria = liveReport.custom_criteria ?? [];
      const coverage = liveReport.coverage as ScorecardCoverage | undefined;

      return {
        isLive: true,
        level: liveReport.level,
        levelLabel: liveReport.level_label,
        scorePct: Math.round(liveReport.overall_score * 100),
        liveGateReady: liveReport.live_gate_ready,
        passedChecks,
        evaluatedChecks,
        skippedChecks,
        levels,
        pillars,
        failingChecks,
        customCriteria,
        customSummary: liveReport.custom_summary,
        coverage,
      };
    }

    const currentIdx = LEVEL_SEQUENCE.indexOf(fallbackReport.level);
    const levels: DisplayLevelStep[] = LEVEL_SEQUENCE.map((lvl, idx) => ({
      level: lvl,
      label: FALLBACK_LEVEL_LABELS[lvl],
      scorePct: idx <= currentIdx ? 100 : 0,
      unlocked: idx <= currentIdx,
      passed: 0,
      failed: 0,
      dangerFailures: 0,
    }));
    const pillars: DisplayPillar[] = fallbackReport.pillars.map((p) => ({
      id: p.id,
      name: p.name,
      description: p.description,
      passed: p.passedCount,
      failed: p.totalCount - p.passedCount,
      skipped: 0,
      scorePct: p.totalCount > 0 ? Math.round((p.passedCount / p.totalCount) * 100) : 100,
      tone: p.tone,
    }));
    const failingChecks: DisplayFailingCheck[] = fallbackReport.failingChecks.map((c) => ({
      id: c.id,
      pillarId: c.pillarId,
      pillarName: c.pillarName,
      severity: c.severity,
      title: c.title,
      detail: c.detail,
      targetPath: c.targetPath,
      remediationPrompt: c.remediationPrompt,
    }));

    return {
      isLive: false,
      level: fallbackReport.level,
      levelLabel: fallbackReport.levelLabel,
      scorePct: fallbackReport.scorePct,
      liveGateReady: fallbackReport.level === "L5",
      passedChecks: fallbackReport.passedChecks,
      evaluatedChecks: fallbackReport.totalChecks,
      skippedChecks: 0,
      levels,
      pillars,
      failingChecks,
      customCriteria: [] as ReadinessCheckDto[],
      customSummary: null,
      coverage: undefined as ScorecardCoverage | undefined,
    };
  }, [fallbackReport, liveReport]);

  const handleAssignFix = (check: DisplayFailingCheck) => {
    if (viewModel.isLive && client) {
      assignFixMutation.mutate(check.id);
      return;
    }
    openDirectCeo({
      contextLabel: `Readiness fix · ${check.pillarName}`,
      initialText: `Fix Company Readiness check "${check.title}" (${check.pillarName}): ${check.remediationPrompt}`,
      createGoal: true,
    });
  };

  return (
    <div className="sd-fleet-scroll">
      <div className="sd-stage-inner" aria-label="Company readiness maturity">
        <div className="sd-page-header">
          <div className="sd-page-header-copy">
            <h1 className="sd-page-headline">Company Readiness</h1>
            <span className="sd-coord-cap">
              8-PILLAR MATURITY GAUGE · {viewModel.passedChecks}/{viewModel.evaluatedChecks} CHECKS
              PASSING
              {viewModel.skippedChecks > 0 ? ` · ${viewModel.skippedChecks} SKIPPED` : ""}
            </span>
          </div>

          <div className="sd-section-actions">
            <Badge tone={viewModel.liveGateReady ? "success" : "warning"} dot={false}>
              {viewModel.liveGateReady ? "Live-Ready" : "L5 Gate Locked"}
            </Badge>
            <Button type="button" size="compact" emphasis="soft" onClick={() => openWorkNew()}>
              Create Mission
            </Button>
          </div>
        </div>

        {syncError && (
          <Notice tone="warning" title="Readiness computed from partial snapshot">
            Some Control Plane slices failed to refresh ({syncError}). Checks may temporarily
            reflect cached or incomplete repository/config state until sync recovers.
          </Notice>
        )}

        {showFallbackNotice && (
          <Notice
            tone="neutral"
            title="Using local readiness projection"
            action={
              client ? (
                <Button
                  type="button"
                  size="compact"
                  emphasis="quiet"
                  onClick={() => void readinessQuery.refetch()}
                >
                  Retry
                </Button>
              ) : undefined
            }
          >
            {client
              ? "Live Control Plane readiness endpoint is unavailable; displaying local snapshot projection."
              : "Disconnected from Control Plane; displaying local readiness projection."}
          </Notice>
        )}

        {viewModel.isLive && viewModel.coverage?.status === "partial" && (
          <Notice tone="warning" title="Readiness evaluated with partial coverage">
            Some readiness probes reached query limits (
            {(viewModel.coverage.reasons ?? []).join(", ") || "bounded scan"}).
          </Notice>
        )}

        <section className="sd-card-block" aria-label="Readiness maturity summary">
          <div className="sd-readiness-hero">
            <div className="sd-readiness-score-col">
              <span className="sd-kpi-label">Maturity level</span>
              <span className="sd-hero-amount sd-tabular">
                {viewModel.level} · {viewModel.scorePct}%
              </span>
              <span className="sd-muted-small">
                {viewModel.liveGateReady && viewModel.failingChecks.length === 0
                  ? `${viewModel.levelLabel} — all core L1–L5 readiness checks passing; live gate unlocked.`
                  : viewModel.failingChecks.length === 0
                    ? `${viewModel.levelLabel} — L5 live gate remains locked pending maturity requirements.`
                    : `${viewModel.levelLabel} — ${viewModel.failingChecks.length} item${viewModel.failingChecks.length === 1 ? "" : "s"} remaining for full L5 readiness.`}
              </span>
            </div>
            <div className="sd-readiness-gauge-col">
              <Progress
                label={`Company readiness ${viewModel.scorePct}%`}
                presentation="segmented"
                segments={10}
                value={viewModel.scorePct}
                max={100}
              />
              <div className="sd-readiness-ladder sd-mono" aria-label="Gated maturity levels">
                {viewModel.levels.map((lv) => (
                  <div
                    key={lv.level}
                    className="sd-readiness-step"
                    data-current={viewModel.level === lv.level ? "true" : "false"}
                    data-unlocked={lv.unlocked ? "true" : "false"}
                  >
                    <div className="sd-readiness-step-head">
                      <span>{lv.level}</span>
                      <span className="sd-tabular">{lv.scorePct}%</span>
                    </div>
                    <span className="sd-readiness-step-meta">
                      {lv.unlocked ? "Unlocked" : "Locked"}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          </div>
        </section>

        <section aria-label="Readiness pillars">
          <div className="sd-readiness-grid">
            {viewModel.pillars.map((pillar) => (
              <div key={pillar.id} className="sd-readiness-pillar">
                <div className="sd-attention-top">
                  <span className="sd-label">{pillar.name}</span>
                  <Status
                    tone={pillar.tone}
                    label={`${pillar.passed}/${pillar.passed + pillar.failed}`}
                  />
                </div>
                <span className="sd-muted-small sd-tabular">
                  {pillar.passed} passed · {pillar.failed} failed · {pillar.skipped} skipped
                </span>
                {pillar.description && (
                  <span className="sd-muted-small">{pillar.description}</span>
                )}
              </div>
            ))}
          </div>
        </section>

        <section className="sd-card-block" aria-label="Failing readiness checks">
          <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
            <span className="sd-section-title">
              Failing checks &amp; fixes ({viewModel.failingChecks.length})
            </span>
          </div>

          {viewModel.failingChecks.length === 0 ? (
            <EmptyResult
              empty={
                viewModel.liveGateReady
                  ? "All 8 readiness pillars are passing (L5 Live-Ready)."
                  : "No failing core readiness checks reported in this evaluation."
              }
            />
          ) : (
            <div className="sd-signal-list">
              {viewModel.failingChecks.map((check) => {
                const assignedWorkId = assignedWorkByCheck[check.id];
                const assigningThis =
                  assignFixMutation.isPending && assignFixMutation.variables === check.id;
                return (
                  <div key={check.id} className="sd-policy-rule-row sd-signal-row">
                    <div className="sd-signal-row-copy">
                      <div className="sd-section-actions">
                        <Status
                          tone={check.severity}
                          label={
                            check.level
                              ? `${check.level} · ${check.pillarName}`
                              : check.pillarName
                          }
                        />
                        <span className="sd-label">{check.title}</span>
                      </div>
                      <span className="sd-muted-small">{check.detail}</span>
                    </div>
                    <div className="sd-section-actions">
                      {check.targetPath && check.targetPath.endsWith("/") && (
                        <Button
                          type="button"
                          size="compact"
                          emphasis="quiet"
                          onClick={() => openRepoFilter(check.targetPath!)}
                        >
                          Browse folder
                        </Button>
                      )}
                      {check.targetPath &&
                        !check.targetPath.endsWith("/") &&
                        existingFilePaths.has(check.targetPath) && (
                          <Button
                            type="button"
                            size="compact"
                            emphasis="quiet"
                            onClick={() => openRepoFile(check.targetPath!)}
                          >
                            Inspect file
                          </Button>
                        )}
                      {assignedWorkId && (
                        <Button
                          type="button"
                          size="compact"
                          emphasis="soft"
                          onClick={() => openWorkDetail(assignedWorkId)}
                        >
                          Open {assignedWorkId}
                        </Button>
                      )}
                      <Button
                        type="button"
                        size="compact"
                        emphasis="filled"
                        tone="brand"
                        pending={assigningThis}
                        pendingLabel="Assigning"
                        disabled={assignFixMutation.isPending}
                        onClick={() => handleAssignFix(check)}
                      >
                        Assign Readiness Fix
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>

        {viewModel.customCriteria.length > 0 && (
          <section className="sd-card-block" aria-label="Custom Board criteria">
            <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
              <div className="sd-section-actions">
                <span className="sd-section-title">
                  Custom Board Criteria ({viewModel.customCriteria.length})
                </span>
                <span className="sd-muted-small">Separate from core L1–L5 gate</span>
              </div>
              {viewModel.customSummary && (
                <span className="sd-coord-cap sd-tabular">
                  {viewModel.customSummary.passed} PASSED · {viewModel.customSummary.failed} FAILED
                  · {viewModel.customSummary.skipped} SKIPPED
                </span>
              )}
            </div>

            <div className="sd-signal-list">
              {viewModel.customCriteria.map((criterion) => {
                const assignedWorkId = assignedWorkByCheck[criterion.check_id];
                const assigningThis =
                  assignFixMutation.isPending && assignFixMutation.variables === criterion.check_id;
                return (
                  <div key={criterion.check_id} className="sd-policy-rule-row sd-signal-row">
                    <div className="sd-signal-row-copy">
                      <div className="sd-section-actions">
                        <Status tone={checkStatusTone(criterion)} label={criterion.status} />
                        <span className="sd-label">{criterion.title}</span>
                      </div>
                      <span className="sd-muted-small">{criterion.detail}</span>
                    </div>
                    <div className="sd-section-actions">
                      {criterion.target_path && criterion.target_path.endsWith("/") && (
                        <Button
                          type="button"
                          size="compact"
                          emphasis="quiet"
                          onClick={() => openRepoFilter(criterion.target_path)}
                        >
                          Browse folder
                        </Button>
                      )}
                      {criterion.target_path &&
                        !criterion.target_path.endsWith("/") &&
                        existingFilePaths.has(criterion.target_path) && (
                          <Button
                            type="button"
                            size="compact"
                            emphasis="quiet"
                            onClick={() => openRepoFile(criterion.target_path)}
                          >
                            Inspect file
                          </Button>
                        )}
                      {assignedWorkId && (
                        <Button
                          type="button"
                          size="compact"
                          emphasis="soft"
                          onClick={() => openWorkDetail(assignedWorkId)}
                        >
                          Open {assignedWorkId}
                        </Button>
                      )}
                      {criterion.status === "failed" && viewModel.isLive && client && (
                        <Button
                          type="button"
                          size="compact"
                          emphasis="soft"
                          pending={assigningThis}
                          pendingLabel="Assigning"
                          disabled={assignFixMutation.isPending}
                          onClick={() => assignFixMutation.mutate(criterion.check_id)}
                        >
                          Assign Fix
                        </Button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
