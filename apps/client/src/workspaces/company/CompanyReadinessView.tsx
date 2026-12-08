import { useMemo } from "react";
import { Badge, Button, EmptyResult, Notice, Progress, Status } from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";
import { computeCompanyReadiness, type ReadinessCheckItem } from "./readinessModel";

export function CompanyReadinessView() {
  const { data, syncError, openDirectCeo, openWorkNew, openRepoFile, openRepoFilter } =
    useCompany();

  const report = useMemo(() => computeCompanyReadiness(data), [data]);
  const existingFilePaths = useMemo(
    () => new Set(data.repoFiles.filter((f) => f.kind === "file").map((f) => f.path)),
    [data.repoFiles],
  );

  const handleAssignFix = (check: ReadinessCheckItem) => {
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
              8-PILLAR MATURITY GAUGE · {report.passedChecks}/{report.totalChecks} CHECKS PASSING
            </span>
          </div>

          <div className="sd-section-actions">
            <Badge
              tone={
                report.level === "L5"
                  ? "success"
                  : report.level === "L4" || report.level === "L3"
                    ? "brand"
                    : "warning"
              }
              dot={false}
            >
              {report.level} · {report.levelLabel}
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

        <section className="sd-card-block" aria-label="Readiness maturity summary">
          <div className="sd-readiness-hero">
            <div className="sd-readiness-score-col">
              <span className="sd-kpi-label">Maturity level</span>
              <span className="sd-hero-amount sd-tabular">
                {report.level} · {report.scorePct}%
              </span>
              <span className="sd-muted-small">
                {report.levelLabel} — {report.failingChecks.length} item
                {report.failingChecks.length === 1 ? "" : "s"} remaining for full L5 readiness.
              </span>
            </div>
            <div className="sd-readiness-gauge-col">
              <Progress
                label={`Company readiness ${report.scorePct}%`}
                presentation="segmented"
                segments={10}
                value={report.scorePct}
                max={100}
              />
              <div className="sd-readiness-ladder sd-mono">
                {(["L1", "L2", "L3", "L4", "L5"] as const).map((lvl) => (
                  <span
                    key={lvl}
                    className="sd-readiness-step"
                    data-current={report.level === lvl ? "true" : "false"}
                  >
                    {lvl}
                  </span>
                ))}
              </div>
            </div>
          </div>
        </section>

        <section aria-label="Readiness pillars">
          <div className="sd-readiness-grid">
            {report.pillars.map((pillar) => (
              <div key={pillar.id} className="sd-readiness-pillar">
                <div className="sd-attention-top">
                  <span className="sd-label">{pillar.name}</span>
                  <Status
                    tone={pillar.tone}
                    label={`${pillar.passedCount}/${pillar.totalCount}`}
                  />
                </div>
                <span className="sd-muted-small">{pillar.description}</span>
              </div>
            ))}
          </div>
        </section>

        <section className="sd-card-block" aria-label="Failing readiness checks">
          <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
            <span className="sd-section-title">
              Failing checks &amp; fixes ({report.failingChecks.length})
            </span>
          </div>

          {report.failingChecks.length === 0 ? (
            <EmptyResult empty="All 8 readiness pillars are passing (L5 Production Ready)." />
          ) : (
            <div className="sd-signal-list">
              {report.failingChecks.map((check) => (
                <div key={check.id} className="sd-policy-rule-row sd-signal-row">
                  <div className="sd-signal-row-copy">
                    <div className="sd-section-actions">
                      <Status tone={check.severity} label={check.pillarName} />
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
                    <Button
                      type="button"
                      size="compact"
                      emphasis="filled"
                      tone="brand"
                      onClick={() => handleAssignFix(check)}
                    >
                      Assign Readiness Fix
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
