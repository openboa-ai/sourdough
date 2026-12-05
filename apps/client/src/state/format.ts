import type { AgentColor, AgentVariant } from "@openboa/yogurt";
import { getAgentFamily } from "@openboa/yogurt/agent-avatar";
import type {
  AgentItem,
  OutboxItem,
  RepoBranchItem,
  WorkEntryItem,
  WorkHealth,
  WorkItem,
  WorkOutcomeStatus,
} from "../api/types";

const FAMILY_VARIANTS = Object.keys(getAgentFamily().variants) as AgentVariant[];
const FAMILY_VARIANT_SET = new Set<string>(FAMILY_VARIANTS);

export function avatarForAgent(agentId: string): "Kai" | "Sol" | AgentVariant {
  if (agentId === "ceo") return "Kai";
  if (agentId === "finance") return "Sol";
  if (FAMILY_VARIANTS.length === 0) return "Kai";
  let hash = 0;
  for (let i = 0; i < agentId.length; i += 1) {
    hash = (hash * 31 + agentId.charCodeAt(i)) >>> 0;
  }
  return FAMILY_VARIANTS[hash % FAMILY_VARIANTS.length] ?? "Kai";
}

export function avatarPropsForAgent(
  agentId: string,
  agents?: readonly AgentItem[],
): { agent: "Kai" | "Sol" | AgentVariant; color?: AgentColor } {
  const normalized = agentId.startsWith("agent:") ? agentId.slice("agent:".length) : agentId;
  const matched = agents?.find((a) => a.agent_id === normalized);
  const pinnedType = matched?.avatar?.type?.trim();
  const pinnedColor = matched?.avatar?.color?.trim();
  if (pinnedType && FAMILY_VARIANT_SET.has(pinnedType)) {
    return {
      agent: pinnedType as AgentVariant,
      ...(pinnedColor ? { color: pinnedColor as AgentColor } : {}),
    };
  }
  return { agent: avatarForAgent(normalized) };
}

export function agentDisplayName(agent: Pick<AgentItem, "agent_id" | "name" | "display_name">): string {
  return agent.name?.trim() || agent.display_name?.trim() || agent.agent_id;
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

export function isDesktopWebView(): boolean {
  if (typeof window === "undefined") return false;
  if (window.location.origin.startsWith("zero://")) return true;
  return new URLSearchParams(window.location.search).get("desktop") === "1";
}

export function humanActorName(actorId: string | null | undefined, agents: readonly AgentItem[]): string {
  if (!actorId) return "Unassigned";
  if (actorId === "board:owner" || actorId === "board" || actorId.startsWith("board:")) {
    return "Board Chairman";
  }
  const normalized = actorId.startsWith("agent:") ? actorId.slice("agent:".length) : actorId;
  const matched = agents.find((a) => a.agent_id === normalized);
  if (matched) return agentDisplayName(matched);
  return normalized
    .replace(/[_-]+/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export function isBoardActor(actorId?: string | null): boolean {
  return Boolean(actorId && (actorId === "board" || actorId.startsWith("board:")));
}

export function stripAgentPrefix(actorId?: string | null): string {
  if (!actorId) return "";
  return actorId.startsWith("agent:") ? actorId.slice("agent:".length) : actorId;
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

export function activeAgentsOnly(agents: readonly AgentItem[]): AgentItem[] {
  return agents.filter((a) => a.status !== "retired");
}

export function cleanBriefingCopy(raw: string): string {
  return raw
    .replace(/^(?:@[a-z0-9_-]+\s+)+/i, "")
    .replace(/\s+/g, " ")
    .trim();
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

export function humanWorkHealth(health?: WorkHealth | null): {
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

export function humanOutcomeStatus(status?: WorkOutcomeStatus | null): {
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

export function humanCron(cronExpr?: string | null): string {
  if (!cronExpr) return "One-time schedule";
  const parts = cronExpr.trim().split(/\s+/);
  if (parts.length !== 5) return cronExpr;
  const [min, hour, dom, mon, dow] = parts;
  const pad = (v: string) => v.padStart(2, "0");
  if (dom === "*" && mon === "*" && dow === "*" && /^\d+$/.test(hour) && /^\d+$/.test(min)) {
    return `Every day at ${pad(hour)}:${pad(min)}`;
  }
  const days = ["Sundays", "Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays"];
  if (dom === "*" && mon === "*" && /^\d+$/.test(dow) && /^\d+$/.test(hour) && /^\d+$/.test(min)) {
    const dayLabel = days[Number(dow) % 7] ?? `Day ${dow}`;
    return `${dayLabel} at ${pad(hour)}:${pad(min)}`;
  }
  if (min.startsWith("*/") && hour === "*") {
    return `Every ${min.slice(2)} minutes`;
  }
  return cronExpr;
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
): string {
  const scale = 10 ** Math.max(0, Math.min(9, minorExponent));
  const major = minor / scale;
  const formatted = major.toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: Math.min(4, Math.max(2, minorExponent)),
  });
  return `${currency} ${formatted}`;
}

export function splitMinorAmount(
  minor: number,
  currency = "USD",
  minorExponent = 6,
): { currency: string; whole: string; decimals: string } {
  const scale = 10 ** Math.max(0, Math.min(9, minorExponent));
  const major = minor / scale;
  const formatted = major.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: Math.min(4, Math.max(2, minorExponent)),
  });
  const dotIdx = formatted.indexOf(".");
  if (dotIdx === -1) {
    return { currency, whole: formatted, decimals: ".00" };
  }
  return {
    currency,
    whole: formatted.slice(0, dotIdx),
    decimals: formatted.slice(dotIdx),
  };
}

export function formatTokenCount(count: number): string {
  return count.toLocaleString();
}

export function extractRepoPaths(text: string): string[] {
  const matches = text.match(/(?:\/repo\/)?[A-Za-z0-9._/-]+\.(?:md|yaml|yml|json|py|ts|tsx|csv)/g) ?? [];
  const cleaned = matches.map((m) => (m.startsWith("/repo/") ? m.slice("/repo/".length) : m));
  return Array.from(new Set(cleaned)).slice(0, 3);
}

export function encodeUtf8Base64(text: string): string {
  const bytes = new TextEncoder().encode(text);
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return btoa(binary);
}
