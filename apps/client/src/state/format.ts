import {
  type AgentColor,
  type AgentVariant,
  formatCurrencyParts,
  formatNumber,
  type ParsedDiffFile,
} from "@openboa/yogurt";
import { getAgentFamily } from "@openboa/yogurt/agent-avatar";
import type {
  AgentItem,
  LedgerAccountItem,
  OutboxItem,
  RepoBranchItem,
  ShiftItem,
  TimerItem,
  UsageRecordItem,
  WorkEntryItem,
  WorkHealth,
  WorkItem,
  WorkOutcomeStatus,
} from "../api/types";

const AGENT_FAMILY = getAgentFamily();

function isAgentVariant(value: string): value is AgentVariant {
  return Object.hasOwn(AGENT_FAMILY.variants, value);
}

function isAgentColor(value: string): value is AgentColor {
  return Object.hasOwn(AGENT_FAMILY.colors, value);
}

const FAMILY_VARIANTS: readonly AgentVariant[] = Object.keys(AGENT_FAMILY.variants).filter(
  isAgentVariant,
);

function avatarForAgent(agentId: string): "Kai" | "Sol" | AgentVariant {
  if (agentId === "ceo") return "Kai";
  if (agentId === "finance") return "Sol";
  if (FAMILY_VARIANTS.length === 0) return "Kai";
  let hash = 0;
  for (let i = 0; i < agentId.length; i += 1) {
    hash = (hash * 31 + agentId.charCodeAt(i)) >>> 0;
  }
  return FAMILY_VARIANTS[hash % FAMILY_VARIANTS.length] ?? "Kai";
}

export function normalizeAgentId(actorId?: string | null): string | null {
  if (!actorId) return null;
  const trimmed = actorId.trim();
  if (!trimmed) return null;
  return trimmed.startsWith("agent:") ? trimmed.slice("agent:".length) : trimmed;
}

export function avatarPropsForAgent(
  agentId: string,
  agents?: readonly AgentItem[],
): { agent: "Kai" | "Sol" | AgentVariant; color?: AgentColor } {
  const normalized = normalizeAgentId(agentId) ?? agentId;
  const matched = agents?.find((a) => a.agent_id === normalized);
  const pinnedType = matched?.avatar?.type?.trim();
  const pinnedColor = matched?.avatar?.color?.trim();
  if (pinnedType && isAgentVariant(pinnedType)) {
    const validColor = pinnedColor && isAgentColor(pinnedColor) ? pinnedColor : undefined;
    return validColor ? { agent: pinnedType, color: validColor } : { agent: pinnedType };
  }
  return { agent: avatarForAgent(normalized) };
}

export function agentDisplayName(agent: Pick<AgentItem, "agent_id" | "name">): string {
  return agent.name?.trim() || agent.agent_id;
}

export function agentRoleLabel(
  agent: Pick<AgentItem, "agent_id" | "role">,
  fallback?: string,
): string {
  const explicit = agent.role?.trim();
  if (explicit) return explicit;
  if (fallback) return fallback;
  return agent.agent_id === "ceo" ? "Executive Lead" : "Autonomous Specialist";
}

export function humanRuntimeLabel(provider?: string | null, adapter?: string | null): string {
  const raw = (provider ?? adapter ?? "").trim().toLowerCase();
  if (!raw) return "";
  if (raw === "openai_codex" || raw === "codex") return "CODEX";
  if (raw === "anthropic_claude" || raw === "claude_code") return "CLAUDE";
  if (raw === "google_gemini" || raw === "gemini") return "GEMINI";
  return raw.replace(/_/g, " ").toUpperCase();
}

function hasDesktopBridgeGlobal(win: Window): boolean {
  if ("__SOURDOUGH_DESKTOP__" in win && win.__SOURDOUGH_DESKTOP__) {
    return true;
  }
  return "zero" in win && Boolean(win.zero);
}

export function isDesktopWebView(): boolean {
  if (typeof window === "undefined") return false;
  if (window.location.origin.startsWith("zero://")) return true;
  if (hasDesktopBridgeGlobal(window)) return true;
  if (typeof document !== "undefined" && document.documentElement.dataset.sdDesktop === "true") {
    return true;
  }
  return new URLSearchParams(window.location.search).get("desktop") === "1";
}

export function humanActorName(
  actorId: string | null | undefined,
  agents: readonly AgentItem[],
): string {
  if (!actorId) return "Unassigned";
  if (actorId === "board:owner" || actorId === "board" || actorId.startsWith("board:")) {
    return "Board Chairman";
  }
  const normalized = normalizeAgentId(actorId) ?? actorId;
  const matched = agents.find((a) => a.agent_id === normalized);
  if (matched) return agentDisplayName(matched);
  return normalized.replace(/[_-]+/g, " ").replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function isBoardActor(actorId?: string | null): boolean {
  return Boolean(actorId && (actorId === "board" || actorId.startsWith("board:")));
}

export function isBoardEscalatedWork(item: WorkItem, agents: readonly AgentItem[]): boolean {
  if (item.status !== "in_review") return false;
  const reviewer = item.reviewer_id?.trim() ?? "";
  if (!reviewer) return true;
  if (isBoardActor(reviewer)) return true;
  if (reviewer.startsWith("agent:")) return false;
  if (agents.some((a) => a.agent_id === reviewer)) return false;
  return true;
}

export function isInternalPeerReview(item: WorkItem, agents: readonly AgentItem[]): boolean {
  return item.status === "in_review" && !isBoardEscalatedWork(item, agents);
}

export function getBoardOpenElicitations(item: WorkItem): WorkEntryItem[] {
  return (item.open_elicitations ?? []).filter((el) => {
    const rawTarget = typeof el.meta?.target_id === "string" ? el.meta.target_id.trim() : "";
    return isBoardActor(rawTarget);
  });
}

export function hasBoardOpenElicitation(item: WorkItem): boolean {
  return getBoardOpenElicitations(item).length > 0;
}

export function countBoardDecisions(input: {
  workItems: readonly WorkItem[];
  agents: readonly AgentItem[];
  outbox: readonly OutboxItem[];
  repoBranches: readonly RepoBranchItem[];
}): number {
  const approvals = input.workItems.filter((w) => isBoardEscalatedWork(w, input.agents)).length;
  const elicitations = input.workItems.reduce(
    (sum, w) => sum + getBoardOpenElicitations(w).length,
    0,
  );
  const unknownOutbox = input.outbox.filter((o) => o.state === "outcome_unknown").length;
  const escalations = input.repoBranches.filter(
    (b) => b.kind === "consolidation" || b.kind === "conflict",
  ).length;
  return approvals + elicitations + unknownOutbox + escalations;
}

export function countActiveWork(items: readonly WorkItem[]): number {
  return items.filter(
    (w) =>
      w.status === "triage" ||
      w.status === "open" ||
      w.status === "in_progress" ||
      w.status === "blocked" ||
      w.status === "needs_input" ||
      w.status === "in_review",
  ).length;
}

export function findOperatingCashAccount(
  accounts: readonly LedgerAccountItem[],
  preferredCurrency?: string,
): LedgerAccountItem | null {
  const byPreferred = (pred: (a: LedgerAccountItem) => boolean) =>
    (preferredCurrency
      ? accounts.find((a) => pred(a) && a.currency === preferredCurrency)
      : undefined) ?? accounts.find(pred);

  return (
    byPreferred((a) => typeof a.code === "string" && a.code.startsWith("asset:cash")) ??
    byPreferred(
      (a) => a.account_type === "asset" && /\bcash\b|\btreasury\b|\bchecking\b/i.test(a.name),
    ) ??
    null
  );
}

export function formatDeliverableChip(rawLink: string): string {
  const clean = rawLink.replace(/^(?:branch|path|file|commit):/i, "").trim();
  if (clean.length <= 28 || !clean.includes("/")) return clean;
  const parts = clean.split("/").filter(Boolean);
  if (parts.length <= 1) return clean;
  const base = parts[parts.length - 1] ?? clean;
  const tailTwo = `${parts[parts.length - 2]}/${base}`;
  if (tailTwo.length <= 28) return `…/${tailTwo}`;
  return base.length <= 28 ? `…/${base}` : `…/${base.slice(0, 25)}…`;
}

export function extractWorkBranch(item: WorkItem): string | null {
  const branchLink = (item.links ?? []).find(
    (l) => l.startsWith("branch:") || l.startsWith("work/"),
  );
  if (!branchLink) return null;
  return branchLink.replace(/^branch:/, "");
}

export function extractWorkFiles(item: WorkItem): string[] {
  const explicit = (item.links ?? [])
    .filter((l) => !l.startsWith("branch:") && !l.startsWith("work/") && !l.startsWith("http"))
    .map((l) => l.replace(/^(?:path|file):/i, "").trim())
    .filter(Boolean);
  if (explicit.length > 0) return explicit;
  return extractRepoPaths(item.description ?? "");
}

export function activeAgentsOnly(agents: readonly AgentItem[]): AgentItem[] {
  return agents.filter((a) => a.status !== "retired");
}

export function cleanBriefingCopy(raw: string): string {
  return raw
    .replace(/^(?:@[a-z0-9_-]+\s+)+/i, "")
    .replace(/\s+/g, " ")
    .trim();
}

export function humanConfigHeading(raw: string): string {
  const cleaned = raw
    .replace(/(?:Config|Settings|Schema)$/i, "")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/[_-]+/g, " ")
    .trim();
  if (!cleaned) return raw;
  if (/^repo$/i.test(cleaned)) return "Repository";
  return cleaned.replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function humanWorkStatus(status: WorkItem["status"]): {
  label: string;
  tone: "warning" | "brand" | "danger" | "success" | "neutral";
} {
  switch (status) {
    case "triage":
      return { label: "Triage", tone: "warning" };
    case "needs_input":
      return { label: "Needs input", tone: "warning" };
    case "in_review":
      return { label: "Needs approval", tone: "warning" };
    case "in_progress":
      return { label: "In progress", tone: "brand" };
    case "blocked":
      return { label: "Blocked", tone: "danger" };
    case "done":
      return { label: "Completed", tone: "success" };
    case "cancelled":
      return { label: "Cancelled", tone: "neutral" };
    default:
      return { label: "Open", tone: "neutral" };
  }
}

export function humanWorkHealth(health?: WorkHealth | string | null): {
  label: string;
  tone: "success" | "warning" | "danger" | "neutral";
} | null {
  switch (health) {
    case "on_track":
      return { label: "On track", tone: "success" };
    case "at_risk":
      return { label: "At risk", tone: "warning" };
    case "off_track":
      return { label: "Off track", tone: "danger" };
    default:
      return null;
  }
}

export function humanOutcomeStatus(status?: WorkOutcomeStatus | string | null): {
  label: string;
  tone: "success" | "warning" | "danger" | "neutral";
} | null {
  switch (status) {
    case "exceeded":
      return { label: "Exceeded", tone: "success" };
    case "met":
      return { label: "Met", tone: "success" };
    case "mixed":
      return { label: "Mixed", tone: "warning" };
    case "missed":
      return { label: "Missed", tone: "danger" };
    case "pending":
      return { label: "Outcome due", tone: "warning" };
    default:
      return null;
  }
}

export function humanShiftStatus(status: string): {
  label: string;
  tone: "brand" | "success" | "danger" | "warning" | "neutral";
} {
  switch (status) {
    case "running":
      return { label: "Working", tone: "brand" };
    case "succeeded":
      return { label: "Completed", tone: "success" };
    case "failed":
    case "timed_out":
      return { label: "Failed", tone: "danger" };
    case "cancelled":
    case "paused":
      return { label: "Paused", tone: "warning" };
    default:
      return { label: status.replace(/_/g, " "), tone: "neutral" };
  }
}

const CRON_WEEKDAYS = [
  "Sundays",
  "Mondays",
  "Tuesdays",
  "Wednesdays",
  "Thursdays",
  "Fridays",
  "Saturdays",
] as const;

function isNumericCronPart(value: string): boolean {
  return /^\d+$/.test(value);
}

function padCronPart(value: string): string {
  return value.padStart(2, "0");
}

function formatEveryMinutesCron(min: string, hour: string): string | null {
  if (!min.startsWith("*/") || hour !== "*") return null;
  const mins = Number(min.slice(2));
  if (!Number.isFinite(mins) || mins <= 0) return null;
  return mins === 1 ? "Every minute" : `Every ${mins}m`;
}

function formatEveryHoursCron(min: string, hour: string): string | null {
  if (hour === "*" && isNumericCronPart(min)) {
    return min === "0" || min === "00" ? "Hourly" : `Hourly at :${padCronPart(min)}`;
  }
  if (!hour.startsWith("*/")) return null;
  const hrs = Number(hour.slice(2));
  if (!Number.isFinite(hrs) || hrs <= 0) return null;
  if (min === "0" || min === "00" || min === "*") {
    return hrs === 1 ? "Hourly" : `Every ${hrs}h`;
  }
  return isNumericCronPart(min) ? `Every ${hrs}h at :${padCronPart(min)}` : null;
}

function formatCronFixedTime(min: string, hour: string, dow: string): string | null {
  if (!isNumericCronPart(hour) || !isNumericCronPart(min)) return null;
  const hhmm = `${padCronPart(hour)}:${padCronPart(min)}`;
  if (dow === "*") return `Daily at ${hhmm}`;
  if (dow === "1-5" || dow.toLowerCase() === "mon-fri") return `Weekdays at ${hhmm}`;
  if (isNumericCronPart(dow)) {
    const dayLabel = CRON_WEEKDAYS[Number(dow) % 7] ?? `Day ${dow}`;
    return `${dayLabel} at ${hhmm}`;
  }
  return null;
}

export function humanCron(cronExpr?: string | null): string {
  if (!cronExpr) return "One-time schedule";
  const parts = cronExpr.trim().split(/\s+/);
  if (parts.length !== 5) return cronExpr;
  const [min, hour, dom, mon, dow] = parts;
  if (!min || !hour || !dow || dom !== "*" || mon !== "*") return cronExpr;

  if (dow === "*") {
    const interval = formatEveryMinutesCron(min, hour) ?? formatEveryHoursCron(min, hour);
    if (interval) return interval;
  }
  return formatCronFixedTime(min, hour, dow) ?? cronExpr;
}

export function formatFutureRelativeNs(ns?: number | null): string | null {
  if (!ns || !Number.isFinite(ns)) return null;
  const diffSec = Math.floor((ns / 1_000_000 - Date.now()) / 1000);
  if (diffSec <= 0) return "due now";
  if (diffSec < 60) return `in ${diffSec}s`;
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `in ${mins}m`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (hrs < 24) return remMins > 0 ? `in ${hrs}h ${remMins}m` : `in ${hrs}h`;
  return `in ${Math.floor(hrs / 24)}d`;
}

export type EmployeeStatusTone = "success" | "warning" | "danger" | "brand" | "neutral";

export interface DerivedEmployeeSummary {
  statusLabel: string;
  statusTone: EmployeeStatusTone;
  avatarState: "ready" | "thinking" | "working" | "waiting" | "blocked" | "done";
  priorityRank: number;
  focusWork: WorkItem | null;
  focusTitle: string;
  directionLabel: string | null;
  artifactSummary: string | null;
  counterpartId: string | null;
}

function summarizeWorkArtifacts(work: WorkItem | null): string | null {
  if (!work) return null;
  const files = extractWorkFiles(work);
  const first = files[0];
  if (!first) return null;
  if (files.length === 1) return formatDeliverableChip(first);
  return `${formatDeliverableChip(first)}, +${files.length - 1}`;
}

function resolvePeerCounterpartId(
  candidateId: string | null | undefined,
  selfAgentId: string,
  allAgents: readonly AgentItem[],
): string | null {
  const norm = normalizeAgentId(candidateId);
  if (!norm || norm === selfAgentId || isBoardActor(candidateId)) return null;
  return allAgents.some((a) => a.agent_id === norm) ? norm : null;
}

function findActivePeerCounterpart(
  agentId: string,
  allAgents: readonly AgentItem[],
  peerReviewWork: WorkItem | undefined,
  workItems: readonly WorkItem[],
): string | null {
  const outgoing = resolvePeerCounterpartId(peerReviewWork?.reviewer_id, agentId, allAgents);
  if (outgoing) return outgoing;
  const reviewingForPeer = workItems.find(
    (w) =>
      w.status === "in_review" &&
      normalizeAgentId(w.reviewer_id) === agentId &&
      normalizeAgentId(w.assignee_id) !== agentId,
  );
  return resolvePeerCounterpartId(reviewingForPeer?.assignee_id, agentId, allAgents);
}

function classifyAgentWorkload(
  agentId: string,
  allAgents: readonly AgentItem[],
  workItems: readonly WorkItem[],
) {
  const ownedWork = workItems.filter(
    (w) =>
      normalizeAgentId(w.assignee_id) === agentId &&
      w.status !== "done" &&
      w.status !== "cancelled",
  );
  return {
    boardElicitWork: ownedWork.find(
      (w) => hasBoardOpenElicitation(w) || w.status === "needs_input",
    ),
    boardApprovalWork: ownedWork.find((w) => isBoardEscalatedWork(w, allAgents)),
    peerReviewWork: ownedWork.find((w) => isInternalPeerReview(w, allAgents)),
    blockedWork: ownedWork.find((w) => w.status === "blocked"),
    activeWork:
      ownedWork.find((w) => w.status === "in_progress") ??
      ownedWork.find((w) => w.status === "open") ??
      ownedWork[0] ??
      null,
  };
}

function buildBlockedEmployeeSummary(
  blockedWork: WorkItem | undefined,
  activeWork: WorkItem | null,
  latestShift: ShiftItem | null,
): DerivedEmployeeSummary {
  const focusWork = blockedWork ?? activeWork;
  return {
    statusLabel: blockedWork ? "Blocked" : "Cycle failed",
    statusTone: "danger",
    avatarState: "blocked",
    priorityRank: 0,
    focusWork,
    focusTitle:
      blockedWork?.title ??
      latestShift?.receipt?.outcome_summary ??
      `Last cycle failed (${latestShift?.error_code ?? "error"})`,
    directionLabel: blockedWork ? "Requires unblock" : "Inspect failed cycle",
    artifactSummary: summarizeWorkArtifacts(focusWork),
    counterpartId: null,
  };
}

function buildWorkingEmployeeSummary(
  runningShift: ShiftItem,
  activeWork: WorkItem | null,
  workItems: readonly WorkItem[],
  counterpartId: string | null,
): DerivedEmployeeSummary {
  const runningWork =
    (runningShift.work_id ? workItems.find((w) => w.work_id === runningShift.work_id) : null) ??
    activeWork;
  return {
    statusLabel: "Working",
    statusTone: "brand",
    avatarState: "working",
    priorityRank: 3,
    focusWork: runningWork,
    focusTitle: runningWork?.title ?? runningShift.session_scope ?? "Running autonomous cycle",
    directionLabel: "Active cycle",
    artifactSummary: summarizeWorkArtifacts(runningWork),
    counterpartId,
  };
}

function buildReadyEmployeeSummary(
  agent: AgentItem,
  activeWork: WorkItem | null,
  nextTimer: TimerItem | null,
): DerivedEmployeeSummary {
  const cadence = nextTimer ? humanCron(nextTimer.cron_expr) : null;
  const dueRel = nextTimer?.due_at_ns ? formatFutureRelativeNs(nextTimer.due_at_ns) : null;
  const idleTitle = cadence
    ? `Standing routine (${cadence})`
    : agent.mission || "Standing by for next directive";
  return {
    statusLabel: cadence ? `Scheduled · ${cadence}` : "Ready",
    statusTone: "success",
    avatarState: "ready",
    priorityRank: 5,
    focusWork: activeWork,
    focusTitle: activeWork?.title ?? idleTitle,
    directionLabel: dueRel ? `Next wake ${dueRel}` : cadence,
    artifactSummary: summarizeWorkArtifacts(activeWork),
    counterpartId: null,
  };
}

export function deriveEmployeeSummary(input: {
  agent: AgentItem;
  allAgents: readonly AgentItem[];
  workItems: readonly WorkItem[];
  shifts: readonly ShiftItem[];
  timers: readonly TimerItem[];
  activePauses: readonly string[];
}): DerivedEmployeeSummary {
  const { agent, allAgents, workItems, shifts, timers, activePauses } = input;
  const isPaused =
    activePauses.includes("company:all") || activePauses.includes(`agent:${agent.agent_id}`);
  const { boardElicitWork, boardApprovalWork, peerReviewWork, blockedWork, activeWork } =
    classifyAgentWorkload(agent.agent_id, allAgents, workItems);

  if (isPaused) {
    return {
      statusLabel: "Paused",
      statusTone: "neutral",
      avatarState: "ready",
      priorityRank: 2,
      focusWork: activeWork,
      focusTitle: activeWork?.title ?? "Autonomous execution paused",
      directionLabel: null,
      artifactSummary: summarizeWorkArtifacts(activeWork),
      counterpartId: null,
    };
  }

  const agentShifts = shifts.filter((s) => normalizeAgentId(s.agent_id) === agent.agent_id);
  const runningShift = agentShifts.find((s) => s.status === "running") ?? null;
  const latestShift = agentShifts[0] ?? null;
  const latestFailed = latestShift?.status === "failed" || latestShift?.status === "timed_out";

  if (blockedWork || latestFailed) {
    return buildBlockedEmployeeSummary(blockedWork, activeWork, latestShift);
  }
  if (boardElicitWork) {
    return {
      statusLabel: "Needs your input",
      statusTone: "warning",
      avatarState: "waiting",
      priorityRank: 1,
      focusWork: boardElicitWork,
      focusTitle: boardElicitWork.title,
      directionLabel: "Asked Board Chairman",
      artifactSummary: summarizeWorkArtifacts(boardElicitWork),
      counterpartId: null,
    };
  }
  if (boardApprovalWork) {
    return {
      statusLabel: "Awaiting approval",
      statusTone: "warning",
      avatarState: "waiting",
      priorityRank: 1,
      focusWork: boardApprovalWork,
      focusTitle: boardApprovalWork.title,
      directionLabel: "Handed off → Board",
      artifactSummary: summarizeWorkArtifacts(boardApprovalWork),
      counterpartId: null,
    };
  }
  if (runningShift) {
    const peerCounterpart = findActivePeerCounterpart(
      agent.agent_id,
      allAgents,
      peerReviewWork,
      workItems,
    );
    return buildWorkingEmployeeSummary(runningShift, activeWork, workItems, peerCounterpart);
  }
  if (peerReviewWork) {
    return {
      statusLabel: "In peer review",
      statusTone: "neutral",
      avatarState: "thinking",
      priorityRank: 4,
      focusWork: peerReviewWork,
      focusTitle: peerReviewWork.title,
      directionLabel: `Review → ${humanActorName(peerReviewWork.reviewer_id, allAgents)}`,
      artifactSummary: summarizeWorkArtifacts(peerReviewWork),
      counterpartId: resolvePeerCounterpartId(
        peerReviewWork.reviewer_id,
        agent.agent_id,
        allAgents,
      ),
    };
  }

  const nextTimer =
    timers.find((t) => normalizeAgentId(t.agent_id) === agent.agent_id && t.status === "active") ??
    timers.find((t) => normalizeAgentId(t.agent_id) === agent.agent_id) ??
    null;
  return buildReadyEmployeeSummary(agent, activeWork, nextTimer);
}

export function formatNsTime(ns?: number | null): string {
  if (!ns || !Number.isFinite(ns)) return "—";
  const ms = Math.floor(ns / 1_000_000);
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function formatNsDateTime(ns?: number | null): string {
  if (!ns || !Number.isFinite(ns)) return "—";
  const ms = Math.floor(ns / 1_000_000);
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatRelativeMs(timestampMs?: number | null): string {
  if (!timestampMs || !Number.isFinite(timestampMs)) return "Just now";
  const diffSec = Math.max(0, Math.floor((Date.now() - timestampMs) / 1000));
  if (diffSec < 15) return "Just now";
  if (diffSec < 60) return `${diffSec}s ago`;
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  return `${Math.floor(diffHr / 24)}d ago`;
}

export function formatRelativeNs(ns?: number | null): string {
  if (!ns || !Number.isFinite(ns)) return "—";
  return formatRelativeMs(Math.floor(ns / 1_000_000));
}

export function formatMinorAmount(
  minor: number,
  currency = "USD",
  minorExponent = 6,
  locale?: string,
): string {
  const scale = 10 ** Math.max(0, Math.min(9, minorExponent));
  const major = minor / scale;
  const formatted = formatNumber(major, {
    ...(locale !== undefined ? { locale } : {}),
    minimumFractionDigits: 2,
    maximumFractionDigits: Math.min(4, Math.max(2, minorExponent)),
  });
  return `${currency} ${formatted}`;
}

export function splitMinorAmount(
  minor: number,
  currency = "USD",
  minorExponent = 6,
  locale?: string,
): { currency: string; whole: string; decimals: string } {
  const scale = 10 ** Math.max(0, Math.min(9, minorExponent));
  const major = minor / scale;
  const parts = formatCurrencyParts(major, currency, {
    ...(locale !== undefined ? { locale } : {}),
    minimumFractionDigits: 2,
    maximumFractionDigits: Math.min(4, Math.max(2, minorExponent)),
  });
  return {
    currency,
    whole: `${parts.sign}${parts.integer}`,
    decimals: parts.fraction ? `${parts.decimal}${parts.fraction}` : ".00",
  };
}

export function formatTokenCount(count: number, locale?: string): string {
  return formatNumber(count, locale !== undefined ? { locale } : {});
}

export function summarizeDiff(files: readonly ParsedDiffFile[]): {
  fileCount: number;
  added: number;
  removed: number;
} {
  let added = 0;
  let removed = 0;
  for (const f of files) {
    added += f.added;
    removed += f.removed;
  }
  return { fileCount: files.length, added, removed };
}

export function formatCompactTokens(count: number): string {
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(1)}M`;
  if (count >= 10_000) return `${(count / 1_000).toFixed(1)}k`;
  if (count >= 1_000) return `${(count / 1_000).toFixed(1)}k`;
  return String(count);
}

export function extractRepoPaths(text: string): string[] {
  const matches =
    text.match(/(?:\/repo\/)?[A-Za-z0-9._/-]+\.(?:md|yaml|yml|json|py|ts|tsx|csv)/g) ?? [];
  const cleaned = matches.map((m) => (m.startsWith("/repo/") ? m.slice("/repo/".length) : m));
  return Array.from(new Set(cleaned)).slice(0, 4);
}

export interface AgentModelProfile {
  provider: string;
  model: string | null;
  displayLabel: string;
  fullLabel: string;
  billingMode: "api_usage" | "subscription" | "mixed" | "unknown";
  extraModelCount: number;
}

export interface ConfiguredExecutionProfileLike {
  provider?: string;
  model?: string;
  billing_mode?: string;
}

function resolveObservedModelProfile(
  matching: readonly UsageRecordItem[],
): AgentModelProfile | null {
  if (matching.length === 0) return null;
  const byModel = new Map<
    string,
    {
      provider: string;
      model: string;
      tokens: number;
      latestNs: number;
      modes: Set<"api_usage" | "subscription">;
    }
  >();
  const allModes = new Set<"api_usage" | "subscription">();
  for (const r of matching) {
    const key = `${r.provider}/${r.model}`;
    allModes.add(r.billing_mode);
    const cur = byModel.get(key) ?? {
      provider: r.provider,
      model: r.model,
      tokens: 0,
      latestNs: 0,
      modes: new Set(),
    };
    cur.tokens += r.input_tokens + r.output_tokens;
    cur.latestNs = Math.max(cur.latestNs, r.recorded_at_ns ?? 0);
    cur.modes.add(r.billing_mode);
    byModel.set(key, cur);
  }
  const ranked = Array.from(byModel.values()).sort(
    (a, b) => b.latestNs - a.latestNs || b.tokens - a.tokens,
  );
  const primary = ranked[0];
  if (!primary) return null;
  const billingMode: AgentModelProfile["billingMode"] =
    allModes.size > 1 ? "mixed" : allModes.has("subscription") ? "subscription" : "api_usage";
  return {
    provider: primary.provider,
    model: primary.model,
    displayLabel: primary.model,
    fullLabel: `${primary.provider}/${primary.model}`,
    billingMode,
    extraModelCount: Math.max(0, ranked.length - 1),
  };
}

function resolveConfiguredModelProfile(
  agent: AgentItem | null | undefined,
  executionProfiles?: Record<string, ConfiguredExecutionProfileLike> | null,
): AgentModelProfile | null {
  const configuredRef = agent?.execution_profile_ref?.trim();
  const configured =
    configuredRef && executionProfiles ? executionProfiles[configuredRef] : undefined;
  const configuredModel = configured?.model?.trim();
  if (!configuredModel) return null;

  const cfgProvider = configured?.provider?.trim() || agent?.provider || "unconfigured";
  const rawBilling = configured?.billing_mode;
  const billingMode: AgentModelProfile["billingMode"] =
    rawBilling === "subscription" || rawBilling === "api_usage" ? rawBilling : "unknown";
  return {
    provider: cfgProvider,
    model: configuredModel,
    displayLabel: configuredModel,
    fullLabel: `${cfgProvider}/${configuredModel}`,
    billingMode,
    extraModelCount: 0,
  };
}

/**
 * Derive an employee's distinct active LLM model & billing posture from observed
 * usage_records (falling back cleanly to configured execution_profile or provider).
 */
export function resolveAgentModelProfile(
  agent: AgentItem | null | undefined,
  usageRecords: readonly UsageRecordItem[],
  executionProfiles?: Record<string, ConfiguredExecutionProfileLike> | null,
): AgentModelProfile {
  const normId = normalizeAgentId(agent?.agent_id);
  const matching = normId
    ? usageRecords.filter((r) => normalizeAgentId(r.agent_id) === normId)
    : [];
  const observed = resolveObservedModelProfile(matching);
  if (observed) return observed;

  const configured = resolveConfiguredModelProfile(agent, executionProfiles);
  if (configured) return configured;

  const provider = agent?.provider || "unconfigured";
  const runtime = humanRuntimeLabel(agent?.provider, agent?.adapter);
  return {
    provider,
    model: null,
    displayLabel: runtime || provider,
    fullLabel: runtime || provider,
    billingMode: "unknown",
    extraModelCount: 0,
  };
}

export function encodeUtf8Base64(text: string): string {
  const bytes = new TextEncoder().encode(text);
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return btoa(binary);
}
