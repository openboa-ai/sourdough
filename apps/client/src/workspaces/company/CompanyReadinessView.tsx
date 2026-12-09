import { Badge, Button, EmptyResult, Notice, Progress, Status } from "@openboa/yogurt";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { AdminApiError, type SourdoughAdminClient } from "../../api/client";
import type {
  CompanyReadinessReportDto,
  JsonObject,
  ReadinessCheckDto,
  ReadinessCustomSummaryDto,
  ScorecardCoverage,
} from "../../api/types";
import { useCompany } from "../../state/companyStore";
import { READINESS_QUERY_ROOT, readinessQueryKey } from "../../state/queryKeys";
import {
  type CompanyReadinessReport,
  computeCompanyReadiness,
  type ReadinessLevel,
} from "./readinessModel";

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

interface ReadinessViewModel {
  isLive: boolean;
  level: string;
  levelLabel: string;
  scorePct: number;
  liveGateReady: boolean;
  passedChecks: number;
  evaluatedChecks: number;
  skippedChecks: number;
  levels: DisplayLevelStep[];
  pillars: DisplayPillar[];
  failingChecks: DisplayFailingCheck[];
  customCriteria: ReadinessCheckDto[];
  customSummary: ReadinessCustomSummaryDto | null;
  coverage?: ScorecardCoverage;
}

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function requireClient(client: SourdoughAdminClient | null): SourdoughAdminClient {
  if (!client) throw new Error("Control Plane client is not connected.");
  return client;
}

const LEVEL_INDEX: Readonly<Record<string, number>> = {
  L1: 0,
  L2: 1,
  L3: 2,
  L4: 3,
  L5: 4,
};

function readinessLevelIndex(level: string): number {
  return LEVEL_INDEX[level] ?? -1;
}

function parseScorecardCoverage(raw: unknown): ScorecardCoverage | undefined {
  if (!isJsonObject(raw)) return undefined;
  const status = raw.status;
  if (status !== "complete" && status !== "partial" && status !== "unknown") {
    return undefined;
  }
  const reasons = Array.isArray(raw.reasons)
    ? raw.reasons.filter((item): item is string => typeof item === "string")
    : undefined;
  let omittedCounts: Record<string, number> | undefined;
  if (isJsonObject(raw.omitted_counts)) {
    omittedCounts = {};
    for (const [k, v] of Object.entries(raw.omitted_counts)) {
      if (typeof v === "number" && Number.isFinite(v)) omittedCounts[k] = v;
    }
  }
  return {
    status,
    ...(reasons !== undefined ? { reasons } : {}),
    ...(omittedCounts !== undefined ? { omitted_counts: omittedCounts } : {}),
  };
}

export function isValidLiveReadiness(value: unknown): value is CompanyReadinessReportDto {
  if (!isJsonObject(value)) return false;
  return (
    typeof value.level === "string" &&
    typeof value.level_label === "string" &&
    typeof value.overall_score === "number" &&
    typeof value.live_gate_ready === "boolean" &&
    Array.isArray(value.pillars) &&
    Array.isArray(value.checks)
  );
}

function checkStatusTone(check: ReadinessCheckDto): "success" | "warning" | "danger" | "neutral" {
  if (check.status === "passed") return "success";
  if (check.status === "skipped") return "neutral";
  return check.severity === "danger" ? "danger" : "warning";
}

function buildLiveReadinessViewModel(liveReport: CompanyReadinessReportDto): ReadinessViewModel {
  const checks = liveReport.checks ?? [];
  const pillarById = new Map((liveReport.pillars ?? []).map((p) => [p.pillar_id, p.title]));
  const dangerPillars = new Set(
    checks.filter((c) => c.status === "failed" && c.severity === "danger").map((c) => c.pillar_id),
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
      ...(c.target_path ? { targetPath: c.target_path } : {}),
      remediationPrompt: c.remediation_prompt,
    }));
  const liveLevelIdx = readinessLevelIndex(liveReport.level);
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
      : LEVEL_SEQUENCE.map((lvl, idx) => ({
          level: lvl,
          label: FALLBACK_LEVEL_LABELS[lvl],
          scorePct: 0,
          unlocked: idx <= liveLevelIdx,
          passed: 0,
          failed: 0,
          dangerFailures: 0,
        }));

  const passedChecks = checks.filter((c) => c.status === "passed").length;
  const skippedChecks = checks.filter((c) => c.status === "skipped").length;
  const coverage = parseScorecardCoverage(liveReport.coverage);

  return {
    isLive: true,
    level: liveReport.level,
    levelLabel: liveReport.level_label,
    scorePct: Math.round(liveReport.overall_score * 100),
    liveGateReady: liveReport.live_gate_ready,
    passedChecks,
    evaluatedChecks: passedChecks + failingChecks.length,
    skippedChecks,
    levels,
    pillars,
    failingChecks,
    customCriteria: liveReport.custom_criteria ?? [],
    customSummary: liveReport.custom_summary,
    ...(coverage !== undefined ? { coverage } : {}),
  };
}

function buildFallbackReadinessViewModel(
  fallbackReport: CompanyReadinessReport,
): ReadinessViewModel {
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
    ...(c.targetPath !== undefined ? { targetPath: c.targetPath } : {}),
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
    customCriteria: [],
    customSummary: null,
  };
}

function readinessSummaryText(viewModel: ReadinessViewModel): string {
  if (viewModel.liveGateReady && viewModel.failingChecks.length === 0) {
    return `${viewModel.levelLabel} — all core L1–L5 readiness checks passing; live gate unlocked.`;
  }
  if (viewModel.failingChecks.length === 0) {
    return `${viewModel.levelLabel} — L5 live gate remains locked pending maturity requirements.`;
  }
  const plural = viewModel.failingChecks.length === 1 ? "" : "s";
  return `${viewModel.levelLabel} — ${viewModel.failingChecks.length} item${plural} remaining for full L5 readiness.`;
}

function TargetPathButton({
  targetPath,
  existingFilePaths,
  onOpenRepoFilter,
  onOpenRepoFile,
}: {
  targetPath: string | undefined;
  existingFilePaths: ReadonlySet<string>;
  onOpenRepoFilter: (prefix: string) => void;
  onOpenRepoFile: (path: string) => void;
}) {
  if (!targetPath) return null;
  if (targetPath.endsWith("/")) {
    return (
      <Button
        type="button"
        size="compact"
        emphasis="quiet"
        onClick={() => onOpenRepoFilter(targetPath)}
      >
        Browse folder
      </Button>
    );
  }
  if (!existingFilePaths.has(targetPath)) return null;
  return (
    <Button
      type="button"
      size="compact"
      emphasis="quiet"
      onClick={() => onOpenRepoFile(targetPath)}
    >
      Inspect file
    </Button>
  );
}

function ReadinessHeroSection({ viewModel }: { viewModel: ReadinessViewModel }) {
  return (
    <section className="sd-card-block" aria-label="Readiness maturity summary">
      <div className="sd-readiness-hero">
        <div className="sd-readiness-score-col">
          <span className="sd-kpi-label">Maturity level</span>
          <span className="sd-hero-amount sd-tabular">
            {viewModel.level} · {viewModel.scorePct}%
          </span>
          <span className="sd-muted-small">{readinessSummaryText(viewModel)}</span>
        </div>
        <div className="sd-readiness-gauge-col">
          <Progress
            label={`Company readiness ${viewModel.scorePct}%`}
            presentation="segmented"
            segments={10}
            value={viewModel.scorePct}
            max={100}
          />
          <section className="sd-readiness-ladder sd-mono" aria-label="Gated maturity levels">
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
          </section>
        </div>
      </div>
    </section>
  );
}

function ReadinessPillarsSection({ pillars }: { pillars: readonly DisplayPillar[] }) {
  return (
    <section aria-label="Readiness pillars">
      <div className="sd-readiness-grid">
        {pillars.map((pillar) => (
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
            {pillar.description && <span className="sd-muted-small">{pillar.description}</span>}
          </div>
        ))}
      </div>
    </section>
  );
}

function FailingChecksSection({
  failingChecks,
  liveGateReady,
  assignedWorkByCheck,
  existingFilePaths,
  assigningCheckId,
  anyAssigning,
  onOpenRepoFilter,
  onOpenRepoFile,
  onOpenWorkDetail,
  onAssignFix,
}: {
  failingChecks: readonly DisplayFailingCheck[];
  liveGateReady: boolean;
  assignedWorkByCheck: Readonly<Record<string, string>>;
  existingFilePaths: ReadonlySet<string>;
  assigningCheckId: string | null;
  anyAssigning: boolean;
  onOpenRepoFilter: (prefix: string) => void;
  onOpenRepoFile: (path: string) => void;
  onOpenWorkDetail: (workId: string) => void;
  onAssignFix: (check: DisplayFailingCheck) => void;
}) {
  return (
    <section className="sd-card-block" aria-label="Failing readiness checks">
      <div className="sd-section-head sd-mb-0">
        <span className="sd-section-title">
          Failing checks &amp; fixes ({failingChecks.length})
        </span>
      </div>

      {failingChecks.length === 0 ? (
        <EmptyResult
          empty={
            liveGateReady
              ? "All 8 readiness pillars are passing (L5 Live-Ready)."
              : "No failing core readiness checks reported in this evaluation."
          }
        />
      ) : (
        <div className="sd-signal-list">
          {failingChecks.map((check) => {
            const assignedWorkId = assignedWorkByCheck[check.id];
            return (
              <div key={check.id} className="sd-policy-rule-row sd-signal-row">
                <div className="sd-signal-row-copy">
                  <div className="sd-section-actions">
                    <Status
                      tone={check.severity}
                      label={
                        check.level ? `${check.level} · ${check.pillarName}` : check.pillarName
                      }
                    />
                    <span className="sd-label">{check.title}</span>
                  </div>
                  <span className="sd-muted-small">{check.detail}</span>
                </div>
                <div className="sd-section-actions">
                  <TargetPathButton
                    targetPath={check.targetPath}
                    existingFilePaths={existingFilePaths}
                    onOpenRepoFilter={onOpenRepoFilter}
                    onOpenRepoFile={onOpenRepoFile}
                  />
                  {assignedWorkId && (
                    <Button
                      type="button"
                      size="compact"
                      emphasis="soft"
                      onClick={() => onOpenWorkDetail(assignedWorkId)}
                    >
                      Open {assignedWorkId}
                    </Button>
                  )}
                  <Button
                    type="button"
                    size="compact"
                    emphasis="filled"
                    tone="brand"
                    pending={assigningCheckId === check.id}
                    pendingLabel="Assigning"
                    disabled={anyAssigning}
                    onClick={() => onAssignFix(check)}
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
  );
}

function CustomCriteriaSection({
  customCriteria,
  customSummary,
  canAssignLiveFix,
  assignedWorkByCheck,
  existingFilePaths,
  assigningCheckId,
  anyAssigning,
  onOpenRepoFilter,
  onOpenRepoFile,
  onOpenWorkDetail,
  onAssignLiveFix,
}: {
  customCriteria: readonly ReadinessCheckDto[];
  customSummary: ReadinessCustomSummaryDto | null;
  canAssignLiveFix: boolean;
  assignedWorkByCheck: Readonly<Record<string, string>>;
  existingFilePaths: ReadonlySet<string>;
  assigningCheckId: string | null;
  anyAssigning: boolean;
  onOpenRepoFilter: (prefix: string) => void;
  onOpenRepoFile: (path: string) => void;
  onOpenWorkDetail: (workId: string) => void;
  onAssignLiveFix: (checkId: string) => void;
}) {
  if (customCriteria.length === 0) return null;

  return (
    <section className="sd-card-block" aria-label="Custom Board criteria">
      <div className="sd-section-head sd-mb-0">
        <div className="sd-section-actions">
          <span className="sd-section-title">Custom Board Criteria ({customCriteria.length})</span>
          <span className="sd-muted-small">Separate from core L1–L5 gate</span>
        </div>
        {customSummary && (
          <span className="sd-coord-cap sd-tabular">
            {customSummary.passed} PASSED · {customSummary.failed} FAILED · {customSummary.skipped}{" "}
            SKIPPED
          </span>
        )}
      </div>

      <div className="sd-signal-list">
        {customCriteria.map((criterion) => {
          const assignedWorkId = assignedWorkByCheck[criterion.check_id];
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
                <TargetPathButton
                  targetPath={criterion.target_path || undefined}
                  existingFilePaths={existingFilePaths}
                  onOpenRepoFilter={onOpenRepoFilter}
                  onOpenRepoFile={onOpenRepoFile}
                />
                {assignedWorkId && (
                  <Button
                    type="button"
                    size="compact"
                    emphasis="soft"
                    onClick={() => onOpenWorkDetail(assignedWorkId)}
                  >
                    Open {assignedWorkId}
                  </Button>
                )}
                {criterion.status === "failed" && canAssignLiveFix && (
                  <Button
                    type="button"
                    size="compact"
                    emphasis="soft"
                    pending={assigningCheckId === criterion.check_id}
                    pendingLabel="Assigning"
                    disabled={anyAssigning}
                    onClick={() => onAssignLiveFix(criterion.check_id)}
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
  );
}

function ReadinessNotices({
  syncError,
  showFallbackNotice,
  hasClient,
  onRetry,
  partialCoverageReasons,
}: {
  syncError: string | null;
  showFallbackNotice: boolean;
  hasClient: boolean;
  onRetry: () => void;
  partialCoverageReasons: readonly string[] | null;
}) {
  return (
    <>
      {syncError && (
        <Notice tone="warning" title="Readiness computed from partial snapshot">
          Some Control Plane slices failed to refresh ({syncError}). Checks may temporarily reflect
          cached or incomplete repository/config state until sync recovers.
        </Notice>
      )}

      {showFallbackNotice && (
        <Notice
          tone="neutral"
          title="Using local readiness projection"
          {...(hasClient
            ? {
                action: (
                  <Button type="button" size="compact" emphasis="quiet" onClick={onRetry}>
                    Retry
                  </Button>
                ),
              }
            : {})}
        >
          {hasClient
            ? "Live Control Plane readiness endpoint is unavailable; displaying local snapshot projection."
            : "Disconnected from Control Plane; displaying local readiness projection."}
        </Notice>
      )}

      {partialCoverageReasons !== null && (
        <Notice tone="warning" title="Readiness evaluated with partial coverage">
          Some readiness probes reached query limits (
          {partialCoverageReasons.join(", ") || "bounded scan"}).
        </Notice>
      )}
    </>
  );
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
  const instanceScope = `${client?.baseUrl ?? ""}:${data.status?.instance_id ?? ""}`;
  const [assignedWorkByScope, setAssignedWorkByScope] = useState<
    Record<string, Record<string, string>>
  >({});
  const assignedWorkByCheck = assignedWorkByScope[instanceScope] ?? {};

  const readinessQuery = useQuery({
    queryKey: readinessQueryKey(),
    queryFn: ({ signal }) => requireClient(client).getReadiness({ signal }),
    enabled: Boolean(client),
  });

  const liveReport = useMemo(
    () => (isValidLiveReadiness(readinessQuery.data) ? readinessQuery.data : null),
    [readinessQuery.data],
  );
  const fallbackReport = useMemo(() => computeCompanyReadiness(data), [data]);

  const showFallbackNotice =
    !liveReport && (!client || readinessQuery.isError || readinessQuery.isSuccess);

  const existingFilePaths = useMemo(
    () => new Set(data.repoFiles.filter((f) => f.kind === "file").map((f) => f.path)),
    [data.repoFiles],
  );

  const assignFixMutation = useMutation({
    mutationFn: async (checkId: string) => {
      const res = await requireClient(client).assignReadinessFix(checkId);
      return { res, scope: instanceScope };
    },
    onSuccess: async ({ res, scope }) => {
      setAssignedWorkByScope((prev) => ({
        ...prev,
        [scope]: { ...(prev[scope] ?? {}), [res.check_id]: res.work_id },
      }));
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

  const viewModel = useMemo<ReadinessViewModel>(
    () =>
      liveReport
        ? buildLiveReadinessViewModel(liveReport)
        : buildFallbackReadinessViewModel(fallbackReport),
    [fallbackReport, liveReport],
  );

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

  const assigningCheckId = assignFixMutation.isPending
    ? (assignFixMutation.variables ?? null)
    : null;
  const partialCoverageReasons =
    viewModel.isLive && viewModel.coverage?.status === "partial"
      ? (viewModel.coverage.reasons ?? [])
      : null;

  return (
    <div className="sd-fleet-scroll">
      <section className="sd-stage-inner" aria-label="Company readiness maturity">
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

        <ReadinessNotices
          syncError={syncError}
          showFallbackNotice={showFallbackNotice}
          hasClient={Boolean(client)}
          onRetry={() => void readinessQuery.refetch()}
          partialCoverageReasons={partialCoverageReasons}
        />

        <ReadinessHeroSection viewModel={viewModel} />
        <ReadinessPillarsSection pillars={viewModel.pillars} />
        <FailingChecksSection
          failingChecks={viewModel.failingChecks}
          liveGateReady={viewModel.liveGateReady}
          assignedWorkByCheck={assignedWorkByCheck}
          existingFilePaths={existingFilePaths}
          assigningCheckId={assigningCheckId}
          anyAssigning={assignFixMutation.isPending}
          onOpenRepoFilter={openRepoFilter}
          onOpenRepoFile={openRepoFile}
          onOpenWorkDetail={openWorkDetail}
          onAssignFix={handleAssignFix}
        />
        <CustomCriteriaSection
          customCriteria={viewModel.customCriteria}
          customSummary={viewModel.customSummary}
          canAssignLiveFix={viewModel.isLive && Boolean(client)}
          assignedWorkByCheck={assignedWorkByCheck}
          existingFilePaths={existingFilePaths}
          assigningCheckId={assigningCheckId}
          anyAssigning={assignFixMutation.isPending}
          onOpenRepoFilter={openRepoFilter}
          onOpenRepoFile={openRepoFile}
          onOpenWorkDetail={openWorkDetail}
          onAssignLiveFix={(checkId) => assignFixMutation.mutate(checkId)}
        />
      </section>
    </div>
  );
}
