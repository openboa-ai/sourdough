import type { AgentItem, ConnectorItem, JsonObject } from "../../api/types";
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

interface PillarDraft {
  id: string;
  name: string;
  description: string;
  checks: Array<Omit<ReadinessCheckItem, "pillarId" | "pillarName">>;
}

interface ReadinessSnapshotFacts {
  filePaths: Set<string>;
  activeAgents: AgentItem[];
  missingDeskManuals: AgentItem[];
  missingConnectorSecrets: ConnectorItem[];
  deadLetterCount: number;
  unknownOutboxCount: number;
  conflictBranchCount: number;
  failedWidgetCount: number;
  activeAlertCount: number;
  hasDangerAlerts: boolean;
  isGloballyPaused: boolean;
  budgetEnabled: boolean;
}

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function hasConfigBudgetsEnabled(data: CompanyDataState): boolean {
  const budgets = data.configSnapshot?.config?.budgets;
  return isJsonObject(budgets) && budgets.enabled === true;
}

function normalizeDeskDir(agent: AgentItem): string {
  return (agent.agent_dir || `agents/${agent.agent_id}`).replace(/^\/+|\/+$/g, "");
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

function collectReadinessFacts(data: CompanyDataState): ReadinessSnapshotFacts {
  const filePaths = new Set(data.repoFiles.filter((f) => f.kind === "file").map((f) => f.path));
  const activeAgents = activeAgentsOnly(data.agents);
  const activePauses = data.status?.active_pauses ?? [];
  const activeAlerts = data.overview?.active_alerts ?? [];
  const deadLetters = data.inboxItems.filter((i) => i.state === "dead_letter");
  const unknownOutbox = data.outbox.filter((o) => o.state === "outcome_unknown");
  const conflictBranches = data.repoBranches.filter(
    (b) => b.kind === "conflict" || b.kind === "consolidation",
  );
  const missingConnectorSecrets = data.connectors.filter(
    (c) => c.auth_kind !== "none" && c.secret_present === false,
  );
  const missingDeskManuals = activeAgents.filter(
    (agent) => !filePaths.has(`${normalizeDeskDir(agent)}/AGENTS.md`),
  );

  return {
    filePaths,
    activeAgents,
    missingDeskManuals,
    missingConnectorSecrets,
    deadLetterCount: Math.max(deadLetters.length, data.overview?.dead_letter_count ?? 0),
    unknownOutboxCount: Math.max(unknownOutbox.length, data.overview?.outcome_unknown_count ?? 0),
    conflictBranchCount: conflictBranches.length,
    failedWidgetCount: data.repoWidgets.filter((w) => Boolean(w.parseError)).length,
    activeAlertCount: activeAlerts.length,
    hasDangerAlerts: activeAlerts.some((a) => a.severity === "danger"),
    isGloballyPaused: activePauses.includes("company:all"),
    budgetEnabled: Boolean(data.overview?.budget_status?.enabled || hasConfigBudgetsEnabled(data)),
  };
}

function buildCharterPillar(data: CompanyDataState, facts: ReadinessSnapshotFacts): PillarDraft {
  const hasCharter = facts.filePaths.has("CHARTER.md");
  const companyName = data.overview?.company_name?.trim() ?? "";
  const hasCompanyNamed = companyName.length > 0;
  return {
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
  };
}

function buildStaffingPillar(facts: ReadinessSnapshotFacts): PillarDraft {
  const firstMissing = facts.missingDeskManuals[0];
  const missingManualList = facts.missingDeskManuals
    .map((agent) => `${normalizeDeskDir(agent)}/AGENTS.md`)
    .join(", ");
  return {
    id: "staffing",
    name: "Staffing & Desks",
    description: "Active autonomous employees with desk instructions",
    checks: [
      {
        id: "staffing.active",
        title: "At least one active autonomous employee",
        passed: facts.activeAgents.length > 0,
        severity: "danger",
        detail: `${facts.activeAgents.length} active employee desk(s) running.`,
        remediationPrompt:
          "Verify active staffing roster and ensure an Executive Lead desk is active.",
      },
      {
        id: "staffing.manuals",
        title: "Every active desk has AGENTS.md",
        passed: facts.activeAgents.length > 0 && facts.missingDeskManuals.length === 0,
        severity: "warning",
        detail:
          facts.missingDeskManuals.length === 0
            ? "All active employees have desk AGENTS.md manuals."
            : `Missing AGENTS.md for: ${facts.missingDeskManuals.map((a) => a.agent_id).join(", ")}.`,
        targetPath: firstMissing
          ? `${normalizeDeskDir(firstMissing)}/AGENTS.md`
          : "agents/ceo/AGENTS.md",
        remediationPrompt: `Publish missing desk instruction manuals (${missingManualList || "AGENTS.md"}) defining role scope and handoff rules.`,
      },
    ],
  };
}

function buildGovernanceAndContractsPillars(
  data: CompanyDataState,
  facts: ReadinessSnapshotFacts,
): PillarDraft[] {
  const hasPolicies = data.policies.length > 0 || data.policyBindings.length > 0;
  const repoHealthy = data.status?.repo_available !== false;
  const hasChecksContract =
    facts.filePaths.has(".sourdough/checks.json") ||
    facts.filePaths.has(".sourdough/protected_paths.json");

  return [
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
  ];
}

function buildConnectorsPillar(data: CompanyDataState, facts: ReadinessSnapshotFacts): PillarDraft {
  const missingNames = facts.missingConnectorSecrets.map((c) => c.name).join(", ");
  const secretDetail =
    facts.missingConnectorSecrets.length === 0
      ? data.connectors.length > 0
        ? `All ${data.connectors.length} connector(s) have valid credential status.`
        : "No missing connector credentials."
      : `Missing credentials on: ${missingNames}.`;
  const viewsHealthy = facts.failedWidgetCount === 0 && facts.unknownOutboxCount === 0;

  return {
    id: "connectors",
    name: "Connectors & App Views",
    description: "External connector credentials, outbox hygiene, and AppView manifests",
    checks: [
      {
        id: "connectors.secrets",
        title: "Connected apps have required credentials stored",
        passed: facts.missingConnectorSecrets.length === 0,
        severity: "danger",
        detail: secretDetail,
        remediationPrompt: `Prepare credential provisioning checklist for connectors missing secrets: ${missingNames}.`,
      },
      {
        id: "connectors.views",
        title: "Company App View manifests parse cleanly",
        passed: viewsHealthy,
        severity: facts.unknownOutboxCount > 0 ? "danger" : "warning",
        detail: viewsHealthy
          ? `${data.repoWidgets.length} Company App View(s) healthy, 0 unconfirmed outbox holds.`
          : `${facts.failedWidgetCount} manifest parse error(s), ${facts.unknownOutboxCount} unconfirmed outbox hold(s).`,
        targetPath: "company/widgets/",
        remediationPrompt:
          "Repair malformed manifests under company/widgets/ and document reconciliation steps for any outcome_unknown outbox holds.",
      },
    ],
  };
}

function buildOperationsPillars(
  data: CompanyDataState,
  facts: ReadinessSnapshotFacts,
): PillarDraft[] {
  const hasRoutinesOrShifts =
    data.timers.length > 0 || data.shifts.some((s) => s.status === "succeeded");
  const hygieneClean =
    facts.deadLetterCount === 0 &&
    facts.conflictBranchCount === 0 &&
    !facts.hasDangerAlerts &&
    !facts.isGloballyPaused;

  return [
    {
      id: "budgets",
      name: "Budget Guardrails",
      description: "Daily USD and token ceilings enforcing spend limits",
      checks: [
        {
          id: "budgets.enabled",
          title: "Daily budget guardrails enabled",
          passed: facts.budgetEnabled,
          severity: "warning",
          detail: facts.budgetEnabled
            ? "Company and default employee daily ceilings active."
            : "Budget guardrails are currently disabled in runtime configuration.",
          remediationPrompt:
            "Review recent token burn and recommend appropriate daily USD and token budget ceilings for Finance guardrails.",
        },
      ],
    },
    buildConnectorsPillar(data, facts),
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
          passed: hygieneClean,
          severity: "danger",
          detail: hygieneClean
            ? "Operations clear: 0 dead-letters, 0 conflicts, 0 critical alerts."
            : `${facts.deadLetterCount} dead-letter(s), ${facts.conflictBranchCount} conflict branch(es), ${facts.activeAlertCount} alert(s)${facts.isGloballyPaused ? ", company paused" : ""}.`,
          remediationPrompt:
            "Triage and resolve outstanding dead-letter wake items, conflict branches, and operational alerts to restore clean steady-state operations.",
        },
      ],
    },
  ];
}

/**
 * Pure deterministic 8-pillar Company Readiness maturity projection (L1-L5)
 * computed from live Control Plane snapshot state (zero extra network calls).
 */
export function computeCompanyReadiness(data: CompanyDataState): CompanyReadinessReport {
  const facts = collectReadinessFacts(data);
  const pillarsInput: PillarDraft[] = [
    buildCharterPillar(data, facts),
    buildStaffingPillar(facts),
    ...buildGovernanceAndContractsPillars(data, facts),
    ...buildOperationsPillars(data, facts),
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
