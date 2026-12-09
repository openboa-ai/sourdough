import { activeAgentsOnly } from "../../state/format";
import type { CompanyDataState } from "../../state/snapshotStore";

export type ReadinessLevel = "L1" | "L2" | "L3" | "L4" | "L5";
export type PillarTone = "success" | "warning" | "danger";

export interface ReadinessCheckItem {
  id: string;
  pillarId: string;
  pillarName: string;
  title: string;
  passed: boolean;
  severity: "warning" | "danger";
  detail: string;
  targetPath?: string;
  remediationPrompt: string;
}

export interface ReadinessPillar {
  id: string;
  name: string;
  description: string;
  passedCount: number;
  totalCount: number;
  tone: PillarTone;
  checks: ReadinessCheckItem[];
}

export interface CompanyReadinessReport {
  level: ReadinessLevel;
  levelLabel: string;
  scorePct: number;
  passedChecks: number;
  totalChecks: number;
  pillars: ReadinessPillar[];
  failingChecks: ReadinessCheckItem[];
}

function levelFromScore(
  scorePct: number,
  hasDangerBlocker: boolean,
): {
  level: ReadinessLevel;
  label: string;
} {
  if (scorePct >= 90 && !hasDangerBlocker) return { level: "L5", label: "Production Ready" };
  if (scorePct >= 70) return { level: "L4", label: "Autonomous" };
  if (scorePct >= 50) return { level: "L3", label: "Repeatable" };
  if (scorePct >= 30) return { level: "L2", label: "Governed" };
  return { level: "L1", label: "Founding" };
}

function pillarTone(checks: readonly ReadinessCheckItem[]): PillarTone {
  const failing = checks.filter((c) => !c.passed);
  if (failing.length === 0) return "success";
  return failing.some((c) => c.severity === "danger") ? "danger" : "warning";
}

/**
 * Pure deterministic 8-pillar Company Readiness maturity projection (L1-L5)
 * computed from live Control Plane snapshot state (zero extra network calls).
 */
export function computeCompanyReadiness(data: CompanyDataState): CompanyReadinessReport {
  const filePaths = new Set(data.repoFiles.filter((f) => f.kind === "file").map((f) => f.path));
  const activeAgents = activeAgentsOnly(data.agents);
  const activePauses = data.status?.active_pauses ?? [];
  const activeAlerts = data.overview?.active_alerts ?? [];
  const deadLetters = data.inboxItems.filter((i) => i.state === "dead_letter");
  const unknownOutbox = data.outbox.filter((o) => o.state === "outcome_unknown");
  const conflictBranches = data.repoBranches.filter(
    (b) => b.kind === "conflict" || b.kind === "consolidation",
  );
  const deadLetterCount = Math.max(deadLetters.length, data.overview?.dead_letter_count ?? 0);
  const unknownOutboxCount = Math.max(
    unknownOutbox.length,
    data.overview?.outcome_unknown_count ?? 0,
  );
  const conflictBranchCount = conflictBranches.length;
  const failedWidgetCount = data.repoWidgets.filter((w) => Boolean(w.parseError)).length;
  const missingConnectorSecrets = data.connectors.filter(
    (c) => c.auth_kind !== "none" && c.secret_present === false,
  );
  const missingDeskManuals = activeAgents.filter((a) => {
    const dir = (a.agent_dir || `agents/${a.agent_id}`).replace(/^\/+|\/+$/g, "");
    return !filePaths.has(`${dir}/AGENTS.md`);
  });

  const hasCharter = filePaths.has("CHARTER.md");
  const hasChecksContract =
    filePaths.has(".sourdough/checks.json") || filePaths.has(".sourdough/protected_paths.json");
  const hasCompanyNamed = Boolean(
    data.overview?.company_name && data.overview.company_name.trim().length > 0,
  );
  const budgetEnabled = Boolean(
    data.overview?.budget_status?.enabled ||
      (data.configSnapshot?.config?.budgets as { enabled?: boolean } | undefined)?.enabled,
  );
  const hasPolicies = data.policies.length > 0 || data.policyBindings.length > 0;
  const hasRoutinesOrShifts =
    data.timers.length > 0 || data.shifts.some((s) => s.status === "succeeded");
  const hasDangerAlerts = activeAlerts.some((a) => a.severity === "danger");
  const isGloballyPaused = activePauses.includes("company:all");
  const repoHealthy = data.status?.repo_available !== false;

  const pillarsInput: Array<{
    id: string;
    name: string;
    description: string;
    checks: Omit<ReadinessCheckItem, "pillarId" | "pillarName">[];
  }> = [
    {
      id: "charter",
      name: "Charter & Identity",
      description: "Founding mandate and named executive ownership",
      checks: [
        {
          id: "charter.file",
          title: "Company CHARTER.md published on main",
          passed: hasCharter,
          severity: "danger",
          detail: hasCharter
            ? "CHARTER.md is present in /repo."
            : "CHARTER.md is missing from /repo root.",
          targetPath: "CHARTER.md",
          remediationPrompt:
            "Draft and publish CHARTER.md in the company repository defining mission, operating boundaries, and success criteria.",
        },
        {
          id: "charter.identity",
          title: "Company identity configured",
          passed: hasCompanyNamed,
          severity: "warning",
          detail: hasCompanyNamed
            ? `Operating as ${data.overview?.company_name}.`
            : "Set company.name in RuntimeConfig so reports and alerts carry canonical identity.",
          remediationPrompt:
            "Confirm company identity and charter alignment in CHARTER.md and executive summary records.",
        },
      ],
    },
    {
      id: "staffing",
      name: "Staffing & Desks",
      description: "Active autonomous employees with desk instructions",
      checks: [
        {
          id: "staffing.active",
          title: "At least one active autonomous employee",
          passed: activeAgents.length > 0,
          severity: "danger",
          detail: `${activeAgents.length} active employee desk(s) running.`,
          remediationPrompt:
            "Verify active staffing roster and ensure an Executive Lead desk is active.",
        },
        {
          id: "staffing.manuals",
          title: "Every active desk has AGENTS.md",
          passed: activeAgents.length > 0 && missingDeskManuals.length === 0,
          severity: "warning",
          detail:
            missingDeskManuals.length === 0
              ? "All active employees have desk AGENTS.md manuals."
              : `Missing AGENTS.md for: ${missingDeskManuals.map((a) => a.agent_id).join(", ")}.`,
          targetPath: missingDeskManuals[0]
            ? `${(missingDeskManuals[0].agent_dir || `agents/${missingDeskManuals[0].agent_id}`).replace(/^\/+|\/+$/g, "")}/AGENTS.md`
            : "agents/ceo/AGENTS.md",
          remediationPrompt: `Publish missing desk instruction manuals (${missingDeskManuals.map((a) => `${(a.agent_dir || `agents/${a.agent_id}`).replace(/^\/+|\/+$/g, "")}/AGENTS.md`).join(", ") || "AGENTS.md"}) defining role scope and handoff rules.`,
        },
      ],
    },
    {
      id: "governance",
      name: "Governance & Boundaries",
      description: "Explicit least-privilege policy grants and boundaries",
      checks: [
        {
          id: "governance.policies",
          title: "Policy catalog and bindings configured",
          passed: hasPolicies,
          severity: "warning",
          detail: hasPolicies
            ? `${data.policies.length} policy definition(s), ${data.policyBindings.length} active binding(s).`
            : "No explicit governance policies or bindings found.",
          remediationPrompt:
            "Audit employee authority policies and ensure explicit least-privilege grant and boundary policies are bound.",
        },
      ],
    },
    {
      id: "contracts",
      name: "Contracts & Verification",
      description: "Repository availability and automated merge verification contracts",
      checks: [
        {
          id: "contracts.repo",
          title: "Company Git repository healthy",
          passed: repoHealthy,
          severity: "danger",
          detail: repoHealthy
            ? `Repository backend (${data.status?.repo_backend ?? "local"}) online.`
            : data.status?.repo_error || "Repository backend reported unavailable.",
          remediationPrompt:
            "Diagnose repository connectivity and confirm commits and branch verification are operational.",
        },
        {
          id: "contracts.checks",
          title: "Verification or protected-path contract defined",
          passed: hasChecksContract,
          severity: "warning",
          detail: hasChecksContract
            ? "Company contract file (.sourdough/checks.json or .sourdough/protected_paths.json) detected."
            : "Add .sourdough/checks.json or .sourdough/protected_paths.json to gate autonomous merges.",
          targetPath: ".sourdough/checks.json",
          remediationPrompt:
            "Create .sourdough/checks.json and .sourdough/protected_paths.json in the company repository to enforce automated verification gates before branch merge.",
        },
      ],
    },
    {
      id: "budgets",
      name: "Budget Guardrails",
      description: "Daily USD and token ceilings enforcing spend limits",
      checks: [
        {
          id: "budgets.enabled",
          title: "Daily budget guardrails enabled",
          passed: budgetEnabled,
          severity: "warning",
          detail: budgetEnabled
            ? "Company and default employee daily ceilings active."
            : "Budget guardrails are currently disabled in runtime configuration.",
          remediationPrompt:
            "Review recent token burn and recommend appropriate daily USD and token budget ceilings for Finance guardrails.",
        },
      ],
    },
    {
      id: "connectors",
      name: "Connectors & App Views",
      description: "External connector credentials, outbox hygiene, and AppView manifests",
      checks: [
        {
          id: "connectors.secrets",
          title: "Connected apps have required credentials stored",
          passed: missingConnectorSecrets.length === 0,
          severity: "danger",
          detail:
            missingConnectorSecrets.length === 0
              ? data.connectors.length > 0
                ? `All ${data.connectors.length} connector(s) have valid credential status.`
                : "No missing connector credentials."
              : `Missing credentials on: ${missingConnectorSecrets.map((c) => c.name).join(", ")}.`,
          remediationPrompt: `Prepare credential provisioning checklist for connectors missing secrets: ${missingConnectorSecrets.map((c) => c.name).join(", ")}.`,
        },
        {
          id: "connectors.views",
          title: "Company App View manifests parse cleanly",
          passed: failedWidgetCount === 0 && unknownOutboxCount === 0,
          severity: unknownOutboxCount > 0 ? "danger" : "warning",
          detail:
            failedWidgetCount === 0 && unknownOutboxCount === 0
              ? `${data.repoWidgets.length} Company App View(s) healthy, 0 unconfirmed outbox holds.`
              : `${failedWidgetCount} manifest parse error(s), ${unknownOutboxCount} unconfirmed outbox hold(s).`,
          targetPath: "company/widgets/",
          remediationPrompt:
            "Repair malformed manifests under company/widgets/ and document reconciliation steps for any outcome_unknown outbox holds.",
        },
      ],
    },
    {
      id: "cadence",
      name: "Autonomous Cadence",
      description: "Scheduled routines and verified shift execution",
      checks: [
        {
          id: "cadence.active",
          title: "Routines scheduled or autonomous shifts verified",
          passed: hasRoutinesOrShifts,
          severity: "warning",
          detail: hasRoutinesOrShifts
            ? `${data.timers.length} active routine(s) · ${data.shifts.length} recent shift(s).`
            : "No scheduled routines or completed autonomous shifts recorded yet.",
          remediationPrompt:
            "Establish an initial recurring operating routine (such as a daily status check) so the company runs continuously.",
        },
      ],
    },
    {
      id: "hygiene",
      name: "Audit & Recovery Hygiene",
      description: "Zero dead-letters, conflict branches, critical alerts, or global halt",
      checks: [
        {
          id: "hygiene.clean",
          title: "No unresolved dead-letters, branch conflicts, or danger alerts",
          passed:
            deadLetterCount === 0 &&
            conflictBranchCount === 0 &&
            !hasDangerAlerts &&
            !isGloballyPaused,
          severity: "danger",
          detail:
            deadLetterCount === 0 &&
            conflictBranchCount === 0 &&
            !hasDangerAlerts &&
            !isGloballyPaused
              ? "Operations clear: 0 dead-letters, 0 conflicts, 0 critical alerts."
              : `${deadLetterCount} dead-letter(s), ${conflictBranchCount} conflict branch(es), ${activeAlerts.length} alert(s)${isGloballyPaused ? ", company paused" : ""}.`,
          remediationPrompt:
            "Triage and resolve outstanding dead-letter wake items, conflict branches, and operational alerts to restore clean steady-state operations.",
        },
      ],
    },
  ];

  const pillars: ReadinessPillar[] = pillarsInput.map((p) => {
    const checks: ReadinessCheckItem[] = p.checks.map((c) => ({
      ...c,
      pillarId: p.id,
      pillarName: p.name,
    }));
    return {
      id: p.id,
      name: p.name,
      description: p.description,
      passedCount: checks.filter((c) => c.passed).length,
      totalCount: checks.length,
      tone: pillarTone(checks),
      checks,
    };
  });

  const allChecks = pillars.flatMap((p) => p.checks);
  const failingChecks = allChecks.filter((c) => !c.passed);
  const passedChecks = allChecks.length - failingChecks.length;
  const scorePct = allChecks.length > 0 ? Math.round((passedChecks / allChecks.length) * 100) : 0;
  const hasDangerBlocker = failingChecks.some((c) => c.severity === "danger");
  const { level, label } = levelFromScore(scorePct, hasDangerBlocker);

  return {
    level,
    levelLabel: label,
    scorePct,
    passedChecks,
    totalChecks: allChecks.length,
    pillars,
    failingChecks,
  };
}
