import type {
  AgentItem,
  AuditEntryItem,
  InboxItem,
  JsonObject,
  LedgerAccountItem,
  LedgerTxItem,
  RepoCommitItem,
  RepoFileEntry,
  ShiftItem,
  SsePulseEvent,
  TimerItem,
  UsageRecordItem,
  WorkItem,
} from "../../api/types";
import {
  type AgentModelProfile,
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  type ConfiguredExecutionProfileLike,
  type DerivedEmployeeSummary,
  deriveEmployeeSummary,
  findOperatingCashAccount,
  formatCompactTokens,
  formatMinorAmount,
  formatRelativeNs,
  isBoardEscalatedWork,
  normalizeAgentId,
  resolveAgentModelProfile,
} from "../../state/format";
import type { AgentConnectionEdge, AgentConnectionGraph } from "../../state/graph";
import type { CompanyDataState } from "../../state/snapshotStore";

export type DeskViewportMode =
  | "boot"
  | "blocked"
  | "ledger"
  | "usage_series"
  | "code"
  | "brief"
  | "standby";

export interface DeskLedgerRow {
  code: string;
  label: string;
  col1: string;
  col1Frac?: string;
  col2: string;
  col3: string;
  highlight?: boolean;
}

export interface DeskChecklistItem {
  id: string;
  title: string;
  state: "done" | "active" | "open" | "blocked";
  ownerLabel?: string;
}

export interface DeskRelayPeer {
  id: string;
  name: string;
  direction: "out" | "in" | "both";
  label: string;
  active: boolean;
}

export interface DeskKpiMetric {
  label: string;
  value: string;
  frac?: string;
}

export interface DeskMountStep {
  label: string;
  done: boolean;
  active: boolean;
}

export interface DeskRunEntry {
  id: string;
  label: string;
  tokens: string;
  timeLabel: string;
}

export interface DeskTraceLine {
  tone: "done" | "live" | "warn" | "danger" | "idle";
  glyph: string;
  text: string;
}

export interface AgentDeskViewport {
  agent: AgentItem;
  agentId: string;
  name: string;
  role: string;
  isCeo: boolean;
  avatarAgent: ReturnType<typeof avatarPropsForAgent>["agent"];
  avatarColor: ReturnType<typeof avatarPropsForAgent>["color"];
  summary: DerivedEmployeeSummary;
  model: AgentModelProfile;
  mode: DeskViewportMode;
  statusBadge: string;
  statusTone: "success" | "warning" | "danger" | "neutral";
  escalatedToBoard: boolean;
  isActive: boolean;
  taskPhrase: string;
  modelCompact: string;
  modelFull: string;
  tokensLabel: string;
  cachePct: number;
  shiftCount: number;
  latestShift: ShiftItem | null;
  runningShift: ShiftItem | null;
  activeWork: WorkItem | null;
  deskFiles: RepoFileEntry[];
  primaryFilePath: string | null;
  /** Mode-specific 100% real-data visual payloads */
  checklistItems: DeskChecklistItem[];
  relayPeers: DeskRelayPeer[];
  financeKpis: DeskKpiMetric[];
  ledgerRows: DeskLedgerRow[];
  ledgerUtilizationPct: number;
  usageSeries: number[];
  usageCaption: string;
  usageHeadline: string;
  usageExcerpt: string;
  recentRuns: DeskRunEntry[];
  codeLines: string[];
  codeStatus: string;
  mountSteps: DeskMountStep[];
  briefMeta: string;
  briefDone: boolean;
  blockedTitle: string;
  blockedDetail: string;
  standbyLabel: string;
  standbySub: string;
  shiftRhythm: number[];
  recentTrace: DeskTraceLine[];
  peerIds: string[];
  relaySummary: string;
  edges: AgentConnectionEdge[];
}

const CODE_EXT_RE = /\.(ts|tsx|js|jsx|mjs|cjs|py|zig|rs|go|sql|json|toml|yaml|yml|sh|css)$/i;

function formatElapsedShort(startedAtNs: number, nowMs: number): string {
  const sec = Math.max(0, Math.floor(nowMs / 1000 - startedAtNs / 1e9));
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}m`;
  const hrs = Math.floor(min / 60);
  return `${hrs}h${String(min % 60).padStart(2, "0")}m`;
}

function formatWakeShort(dueAtNs: number, nowMs: number): string {
  const diffSec = Math.floor(dueAtNs / 1e9 - nowMs / 1000);
  if (diffSec <= 0) return "wake due";
  if (diffSec < 60) return `T-${diffSec}s`;
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `T-${mins}m`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `T-${hrs}h${String(mins % 60).padStart(2, "0")}m`;
  return `T-${Math.floor(hrs / 24)}d`;
}

function shortMoney(minor: number, currency = "USD", exponent = 6): string {
  const major = Math.abs(minor) / 10 ** exponent;
  if (major >= 1000) return `${(major / 1000).toFixed(2)}k`;
  if (major >= 100) return major.toFixed(0);
  if (major >= 1) return major.toFixed(1);
  return formatMinorAmount(minor, currency, exponent).replace(/^\$/, "");
}

function splitCurrencyParts(formatted: string): { main: string; frac?: string } {
  const idx = formatted.lastIndexOf(".");
  if (idx === -1) return { main: formatted };
  return { main: formatted.slice(0, idx), frac: formatted.slice(idx) };
}

function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function extractConfiguredExecutionProfiles(
  raw: unknown,
): Record<string, ConfiguredExecutionProfileLike> | null {
  if (!isJsonObject(raw)) return null;
  const profiles: Record<string, ConfiguredExecutionProfileLike> = {};
  for (const [key, entry] of Object.entries(raw)) {
    if (!isJsonObject(entry)) continue;
    profiles[key] = {
      ...(typeof entry.provider === "string" ? { provider: entry.provider } : {}),
      ...(typeof entry.model === "string" ? { model: entry.model } : {}),
      ...(typeof entry.billing_mode === "string" ? { billing_mode: entry.billing_mode } : {}),
    };
  }
  return profiles;
}

function buildShiftRhythm24h(shifts: readonly ShiftItem[], nowMs: number): number[] {
  const buckets = Array<number>(20).fill(0);
  const windowMs = 24 * 60 * 60 * 1000;
  const startMs = nowMs - windowMs;
  const stepMs = windowMs / buckets.length;

  for (const s of shifts) {
    const sStart = s.started_at_ns / 1e6;
    const sEnd = s.finished_at_ns ? s.finished_at_ns / 1e6 : nowMs;
    if (sEnd < startMs || sStart > nowMs) continue;
    const first = Math.max(0, Math.floor((sStart - startMs) / stepMs));
    const last = Math.min(buckets.length - 1, Math.floor((sEnd - startMs) / stepMs));
    const level = s.status === "running" ? 2 : 1;
    for (let i = first; i <= last; i += 1) {
      buckets[i] = Math.max(buckets[i] ?? 0, level);
    }
  }
  return buckets;
}

function ledgerRowsFromAccounts(accounts: readonly LedgerAccountItem[]): DeskLedgerRow[] {
  return accounts.slice(0, 3).map((acc) => {
    const exp = acc.minor_exponent ?? 6;
    const net = acc.posted_debit_minor - acc.posted_credit_minor;
    const pending = acc.pending_debit_minor - acc.pending_credit_minor;
    const parts = splitCurrencyParts(formatMinorAmount(Math.abs(net), acc.currency, exp));
    return {
      code: (acc.code || acc.name).slice(0, 4).toUpperCase(),
      label: acc.name,
      col1: parts.main,
      ...(parts.frac !== undefined ? { col1Frac: parts.frac } : {}),
      col2: pending !== 0 ? shortMoney(pending, acc.currency, exp) : acc.account_type.slice(0, 5),
      col3: pending !== 0 ? "pend" : acc.account_type.toUpperCase(),
      highlight: pending !== 0,
    };
  });
}

function ledgerRowsFromTransactions(
  transactions: readonly LedgerTxItem[],
  limit: number,
): DeskLedgerRow[] {
  return transactions.slice(0, limit).map((tx) => {
    const formatted =
      tx.amount_minor !== undefined
        ? formatMinorAmount(tx.amount_minor, tx.currency ?? "USD", 6)
        : "—";
    const parts = splitCurrencyParts(formatted);
    return {
      code: (tx.status || "TX").slice(0, 4).toUpperCase(),
      label: tx.description || tx.tx_id,
      col1: parts.main,
      ...(parts.frac !== undefined ? { col1Frac: parts.frac } : {}),
      col2: tx.status === "pending" ? "pend" : "post",
      col3: tx.currency ?? "USD",
      highlight: tx.status === "pending",
    };
  });
}

function ledgerRowsFromUsage(
  usageRecords: readonly UsageRecordItem[],
  apiExponent: number,
): DeskLedgerRow[] {
  const byProv = new Map<string, { cost: number; tokens: number; mode: string }>();
  for (const u of usageRecords) {
    const cur = byProv.get(u.provider) ?? { cost: 0, tokens: 0, mode: u.billing_mode };
    cur.cost += u.cost_minor ?? 0;
    cur.tokens += u.input_tokens + u.output_tokens;
    byProv.set(u.provider, cur);
  }
  return [...byProv.entries()].slice(0, 3).map(([prov, v]) => ({
    code: prov.slice(0, 4).toUpperCase(),
    label: `${prov} compute`,
    col1: formatCompactTokens(v.tokens),
    col2:
      v.mode === "subscription" && v.cost === 0 ? "SUB" : shortMoney(v.cost, "USD", apiExponent),
    col3: v.mode === "subscription" ? "flat" : "API",
  }));
}

function extractLedgerRows(
  accounts: readonly LedgerAccountItem[],
  transactions: readonly LedgerTxItem[],
  usageRecords: readonly UsageRecordItem[],
  escalatedWork: WorkItem | null,
): DeskLedgerRow[] {
  const apiExponent = usageRecords.find((u) => u.minor_exponent != null)?.minor_exponent ?? 6;
  const rows = ledgerRowsFromAccounts(accounts);
  if (rows.length < 3 && transactions.length > 0) {
    rows.push(...ledgerRowsFromTransactions(transactions, 3 - rows.length));
  }
  if (rows.length === 0 && usageRecords.length > 0) {
    rows.push(...ledgerRowsFromUsage(usageRecords, apiExponent));
  }
  if (escalatedWork && rows.length > 0) {
    const targetIdx = Math.min(1, rows.length - 1);
    const targetRow = rows[targetIdx];
    if (targetRow) {
      rows[targetIdx] = { ...targetRow, col3: "sign-off", highlight: true };
    }
  }
  return rows.slice(0, 3);
}

function traceLinesFromPulses(
  agentId: string,
  pulseEvents: readonly SsePulseEvent[],
): DeskTraceLine[] {
  return pulseEvents
    .filter((ev) => normalizeAgentId(ev.actor_id) === agentId)
    .slice(0, 2)
    .map((ev) => {
      const payload = ev.payload ?? {};
      const action = typeof payload.action === "string" ? payload.action : ev.event_type;
      const resource =
        typeof payload.resource === "string" ? payload.resource : (ev.resource_ref ?? "");
      const failed = ev.event_type.includes("failed");
      return {
        tone: failed ? "danger" : "live",
        glyph: failed ? "!" : "→",
        text: resource ? `${action} · ${resource}` : action,
      };
    });
}

function traceLinesFromShiftActions(latestShift: ShiftItem | null): DeskTraceLine[] {
  const actions = latestShift?.receipt?.actions ?? [];
  return actions.slice(-3).map((act) => {
    const denied = act.outcome === "denied" || act.outcome === "error";
    return {
      tone: denied ? "danger" : "done",
      glyph: denied ? "!" : "✓",
      text: act.resource ? `${act.action} (${act.resource})` : act.action,
    };
  });
}

function traceLinesFromAudits(
  agentId: string,
  auditEntries: readonly AuditEntryItem[],
  limit: number,
): DeskTraceLine[] {
  return auditEntries
    .filter((a) => normalizeAgentId(a.actor_id) === agentId)
    .slice(0, limit)
    .map((a) => {
      const bad = a.outcome === "denied" || a.outcome === "error";
      return {
        tone: bad ? "danger" : "done",
        glyph: bad ? "!" : "✓",
        text: a.resource ? `${a.action} · ${a.resource}` : a.action,
      };
    });
}

function fallbackTraceLine(
  agent: AgentItem,
  latestShift: ShiftItem | null,
  blockedReason: string | null,
  hasLines: boolean,
): DeskTraceLine | null {
  if (blockedReason) {
    return { tone: "danger", glyph: "!", text: blockedReason };
  }
  if (latestShift?.status === "running") {
    return {
      tone: "live",
      glyph: "→",
      text: `running isolated shift (${latestShift.session_scope ?? "standard"})`,
    };
  }
  if (latestShift?.receipt?.outcome_summary) {
    return { tone: "done", glyph: "✓", text: latestShift.receipt.outcome_summary };
  }
  if (!hasLines) {
    return {
      tone: "idle",
      glyph: "·",
      text: `mounted ${agent.agent_dir || `agents/${agent.agent_id}`}/AGENTS.md`,
    };
  }
  return null;
}

function buildTraceLines(
  agent: AgentItem,
  latestShift: ShiftItem | null,
  auditEntries: readonly AuditEntryItem[],
  pulseEvents: readonly SsePulseEvent[],
  blockedReason: string | null,
): DeskTraceLine[] {
  const lines: DeskTraceLine[] = [
    ...traceLinesFromPulses(agent.agent_id, pulseEvents),
    ...traceLinesFromShiftActions(latestShift),
  ];
  if (lines.length < 3) {
    lines.push(...traceLinesFromAudits(agent.agent_id, auditEntries, 3 - lines.length));
  }
  const tail = fallbackTraceLine(agent, latestShift, blockedReason, lines.length > 0);
  if (tail) lines.push(tail);
  return lines.slice(0, 4);
}

function selectActiveWork(
  ownedOpen: readonly WorkItem[],
  escalatedWork: WorkItem | null,
  blockedWork: WorkItem | null,
): WorkItem | null {
  return (
    escalatedWork ??
    ownedOpen.find((w) => w.status === "in_progress") ??
    ownedOpen.find((w) => w.status === "needs_input" || w.status === "in_review") ??
    blockedWork ??
    ownedOpen[0] ??
    null
  );
}

function buildUsageSeries(agentUsage: readonly UsageRecordItem[]): number[] {
  return agentUsage
    .slice(0, 8)
    .reverse()
    .map((u) => {
      if (u.input_tokens > 0 && u.cached_tokens !== undefined) {
        return Math.max(8, Math.min(100, Math.round((u.cached_tokens / u.input_tokens) * 100)));
      }
      return Math.max(
        12,
        Math.min(100, Math.round(((u.input_tokens + u.output_tokens) / 20_000) * 100)),
      );
    });
}

function buildCodeLines(
  latestShift: ShiftItem | null,
  agentCommits: readonly RepoCommitItem[],
  changedFiles: readonly string[],
  deskFiles: readonly RepoFileEntry[],
  prefix: string,
): string[] {
  const codeLines: string[] = [];
  const pushedBranch = latestShift?.receipt?.branches_pushed?.[0];
  const latestCommit = agentCommits[0];
  if (pushedBranch) {
    codeLines.push(`git ${pushedBranch}`);
  } else if (latestCommit) {
    codeLines.push(`commit ${latestCommit.sha.slice(0, 7)} · ${latestCommit.subject.slice(0, 26)}`);
  }
  for (const fp of changedFiles.slice(0, 2)) {
    codeLines.push(`M ${fp.replace(/^agents\/[^/]+\//, "")}`);
  }
  if (codeLines.length < 3) {
    for (const f of deskFiles
      .filter((x) => CODE_EXT_RE.test(x.path))
      .slice(0, 3 - codeLines.length)) {
      codeLines.push(`  ${f.path.replace(prefix, "")}`);
    }
  }
  if (codeLines.length === 0) {
    codeLines.push(`desk ${prefix}AGENTS.md`);
  }
  return codeLines;
}

function deriveCodeStatus(latestShift: ShiftItem | null, shiftCount: number): string {
  if (latestShift?.status === "failed") return `! ${latestShift.error_code ?? "shift failed"}`;
  if (latestShift?.status === "running") return "→ running harness check";
  if (shiftCount > 0) return `✓ ${shiftCount} cycles clean`;
  return "✓ harness isolated";
}

function resolveBlockedInfo(
  deadLetters: readonly InboxItem[],
  latestShift: ShiftItem | null,
  blockedWork: WorkItem | null,
): { latestFailed: boolean; blockedTitle: string; blockedDetail: string } {
  const latestFailed = Boolean(
    latestShift && (latestShift.status === "failed" || latestShift.status === "timed_out"),
  );
  const firstDead = deadLetters[0];
  const failedTitle =
    latestFailed && latestShift ? `shift ${latestShift.error_code ?? latestShift.status}` : null;
  const blockedTitle = firstDead?.topic ?? failedTitle ?? (blockedWork ? blockedWork.title : "");
  const blockedDetail =
    firstDead?.last_error ??
    (latestFailed ? "Inspect trace or retry shift" : null) ??
    (blockedWork ? "Waiting on upstream blocker" : "");
  return { latestFailed, blockedTitle, blockedDetail };
}

function selectViewportMode(params: {
  agentId: string;
  role: string;
  isCeo: boolean;
  blockedWork: WorkItem | null;
  deadLetterCount: number;
  latestFailed: boolean;
  justBooted: boolean;
  hasLedgerActivity: boolean;
  ledgerRowCount: number;
  hasCodeFiles: boolean;
  changedFileCount: number;
  commitCount: number;
  usageSeriesLength: number;
  runningShift: ShiftItem | null;
  ownedOpenCount: number;
}): DeskViewportMode {
  if (params.blockedWork || params.deadLetterCount > 0 || params.latestFailed) return "blocked";
  if (params.justBooted) return "boot";
  if (params.hasLedgerActivity && params.ledgerRowCount > 0) return "ledger";
  const hasCodeSignal =
    params.changedFileCount > 0 ||
    params.commitCount > 0 ||
    /eng|dev|code/i.test(`${params.agentId} ${params.role}`);
  if (params.hasCodeFiles && hasCodeSignal) return "code";
  if (params.usageSeriesLength >= 3 && !params.isCeo) return "usage_series";
  if (params.runningShift || params.ownedOpenCount > 0) return "brief";
  return "standby";
}

function deriveStatusBadgeAndTone(params: {
  mode: DeskViewportMode;
  escalatedWork: WorkItem | null;
  runningShift: ShiftItem | null;
  ownedOpen: readonly WorkItem[];
  nextTimer: TimerItem | null;
  latestShift: ShiftItem | null;
  nowMs: number;
}): { statusBadge: string; statusTone: AgentDeskViewport["statusTone"] } {
  if (params.mode === "blocked") return { statusBadge: "blocked", statusTone: "danger" };
  if (params.escalatedWork) return { statusBadge: "sign-off", statusTone: "warning" };
  if (params.runningShift) {
    return {
      statusBadge: formatElapsedShort(params.runningShift.started_at_ns, params.nowMs),
      statusTone: "success",
    };
  }
  if (params.mode === "boot") return { statusBadge: "booting", statusTone: "neutral" };
  if (params.ownedOpen.some((w) => w.status === "in_progress")) {
    return { statusBadge: "active", statusTone: "success" };
  }
  if (params.ownedOpen.some((w) => w.status === "needs_input" || w.status === "in_review")) {
    return { statusBadge: "review", statusTone: "warning" };
  }
  if (params.nextTimer) {
    return {
      statusBadge: formatWakeShort(params.nextTimer.due_at_ns, params.nowMs),
      statusTone: "neutral",
    };
  }
  if (params.latestShift?.finished_at_ns) {
    return {
      statusBadge: formatRelativeNs(params.latestShift.finished_at_ns).replace(/\s+ago$/, ""),
      statusTone: "neutral",
    };
  }
  return { statusBadge: "ready", statusTone: "neutral" };
}

function deriveTaskPhrase(params: {
  mode: DeskViewportMode;
  blockedTitle: string;
  activeWork: WorkItem | null;
  latestShift: ShiftItem | null;
  nextTimer: TimerItem | null;
  deskFileCount: number;
}): string {
  if (params.mode === "boot") return "Mounting isolated Desk…";
  if (params.mode === "blocked") return params.blockedTitle || "Needs Board intervention";
  return (
    params.activeWork?.title ??
    params.latestShift?.receipt?.outcome_summary ??
    (params.nextTimer
      ? `Next: ${params.nextTimer.label}`
      : `${params.deskFileCount} Desk files ready`)
  );
}

function buildRelaySummary(
  agentId: string,
  edges: readonly AgentConnectionEdge[],
  peerIds: readonly string[],
  agents: readonly AgentItem[],
): string {
  const relayParts = edges
    .filter((e) => e.active)
    .slice(0, 2)
    .map((e) => {
      if (e.to === "board") return "→ Board gate";
      if (e.from === agentId) {
        const target = agents.find((a) => a.agent_id === e.to);
        return `→ ${target ? agentDisplayName(target) : e.to}`;
      }
      const src = agents.find((a) => a.agent_id === e.from);
      return `← ${src ? agentDisplayName(src) : e.from}`;
    });
  if (relayParts.length > 0) return relayParts.join(" · ");
  if (peerIds.length > 0)
    return `Linked with ${peerIds.length} peer${peerIds.length > 1 ? "s" : ""}`;
  return "Isolated harness ready";
}

function checklistStateForStatus(status: WorkItem["status"]): DeskChecklistItem["state"] {
  if (status === "done") return "done";
  if (status === "blocked") return "blocked";
  if (status === "in_progress" || status === "in_review" || status === "needs_input") {
    return "active";
  }
  return "open";
}

function childChecklistState(status: WorkItem["status"]): DeskChecklistItem["state"] {
  if (status === "done") return "done";
  if (status === "blocked") return "blocked";
  if (status === "in_progress" || status === "in_review") return "active";
  return "open";
}

function buildChecklistItems(
  agentId: string,
  isCeo: boolean,
  activeWork: WorkItem | null,
  workItems: readonly WorkItem[],
  agents: readonly AgentItem[],
): DeskChecklistItem[] {
  if (activeWork?.children && activeWork.children.length > 0) {
    return activeWork.children.slice(0, 4).map((child) => {
      const ownerAgent = child.assignee_id
        ? agents.find((a) => a.agent_id === normalizeAgentId(child.assignee_id))
        : null;
      return {
        id: child.work_id,
        title: child.title,
        state: childChecklistState(child.status),
        ...(ownerAgent ? { ownerLabel: agentDisplayName(ownerAgent) } : {}),
      };
    });
  }
  return workItems
    .filter(
      (w) =>
        normalizeAgentId(w.assignee_id) === agentId ||
        (isCeo && w.parent_id && normalizeAgentId(w.reviewer_id) === agentId),
    )
    .slice(0, 4)
    .map((w) => ({
      id: w.work_id,
      title: w.title,
      state: checklistStateForStatus(w.status),
    }));
}

function upsertRelayPeer(
  relayPeerMap: Map<string, DeskRelayPeer>,
  agentId: string,
  edge: AgentConnectionEdge,
  agents: readonly AgentItem[],
): void {
  if (edge.from === "board" || edge.to === "board") return;
  const direction: "out" | "in" = edge.from === agentId ? "out" : "in";
  const otherId = direction === "out" ? edge.to : edge.from;
  const otherAgent = agents.find((a) => a.agent_id === otherId);
  if (!otherAgent) return;
  const existing = relayPeerMap.get(otherId);
  if (existing) {
    if (existing.direction !== direction) existing.direction = "both";
    existing.active = existing.active || edge.active;
    return;
  }
  relayPeerMap.set(otherId, {
    id: otherId,
    name: agentDisplayName(otherAgent),
    direction,
    label: edge.label || edge.kind.replace(/_/g, " "),
    active: edge.active,
  });
}

function buildRelayPeers(
  agentId: string,
  edges: readonly AgentConnectionEdge[],
  agents: readonly AgentItem[],
): DeskRelayPeer[] {
  const relayPeerMap = new Map<string, DeskRelayPeer>();
  for (const edge of edges) {
    upsertRelayPeer(relayPeerMap, agentId, edge, agents);
  }
  return [...relayPeerMap.values()].slice(0, 3);
}

function buildFinanceMetrics(data: CompanyDataState): {
  financeKpis: DeskKpiMetric[];
  ledgerUtilizationPct: number;
} {
  const apiExponent = data.usageRecords.find((u) => u.minor_exponent != null)?.minor_exponent ?? 6;
  const financeKpis: DeskKpiMetric[] = [];
  const cashAcc = findOperatingCashAccount(data.accounts);
  const cashExponent = cashAcc?.minor_exponent ?? 6;
  if (cashAcc) {
    const netCash = cashAcc.posted_debit_minor - cashAcc.posted_credit_minor;
    const parts = splitCurrencyParts(formatMinorAmount(netCash, cashAcc.currency, cashExponent));
    financeKpis.push({
      label: "Operating cash",
      value: parts.main,
      ...(parts.frac !== undefined ? { frac: parts.frac } : {}),
    });
  }
  const mtdApiMinor =
    data.usageSummary?.total_api_cost_minor ??
    data.usageRecords.reduce((s, u) => s + (u.cost_minor ?? 0), 0);
  const spendParts = splitCurrencyParts(formatMinorAmount(mtdApiMinor, "USD", apiExponent));
  financeKpis.push({
    label: "API spend",
    value: spendParts.main,
    ...(spendParts.frac !== undefined ? { frac: spendParts.frac } : {}),
  });
  const pendingTxCount = data.transactions.filter((t) => t.status === "pending").length;
  financeKpis.push({
    label: pendingTxCount > 0 ? "Pending tx" : "Posted tx",
    value: String(pendingTxCount > 0 ? pendingTxCount : data.transactions.length),
  });

  const cashMajor = cashAcc ? cashAcc.posted_debit_minor / 10 ** cashExponent : 0;
  const spendMajor = mtdApiMinor / 10 ** apiExponent;
  let ledgerUtilizationPct = 0;
  if (cashMajor > 0) {
    ledgerUtilizationPct = Math.max(6, Math.min(100, Math.round((spendMajor / cashMajor) * 100)));
  } else if (data.transactions.length > 0) {
    ledgerUtilizationPct = Math.min(
      100,
      Math.round(((data.transactions.length - pendingTxCount) / data.transactions.length) * 100),
    );
  }
  return { financeKpis, ledgerUtilizationPct };
}

function buildRecentRuns(agentShifts: readonly ShiftItem[]): DeskRunEntry[] {
  return agentShifts.slice(0, 3).map((sh) => {
    const tok = (sh.receipt?.input_tokens ?? 0) + (sh.receipt?.output_tokens ?? 0);
    return {
      id: sh.shift_id,
      label:
        sh.receipt?.outcome_summary?.slice(0, 44) ||
        (sh.status === "running" ? "Active shift" : `Cycle ${sh.shift_id.slice(-6)}`),
      tokens: tok > 0 ? formatCompactTokens(tok) : sh.status,
      timeLabel: formatRelativeNs(sh.finished_at_ns ?? sh.started_at_ns).replace(/\s+ago$/, ""),
    };
  });
}

function buildMountSteps(
  prefix: string,
  deskFiles: readonly RepoFileEntry[],
  runningShift: ShiftItem | null,
  shiftCount: number,
): DeskMountStep[] {
  const hasAgentsMd = deskFiles.some((f) => f.path.endsWith("/AGENTS.md"));
  return [
    { label: `Mount ${prefix}AGENTS.md`, done: hasAgentsMd, active: !hasAgentsMd },
    {
      label: "Bind scoped tools & policy",
      done: hasAgentsMd && Boolean(runningShift),
      active: hasAgentsMd && !runningShift,
    },
    {
      label: "Start first isolated shift",
      done: shiftCount > 0 && !runningShift,
      active: Boolean(runningShift),
    },
  ];
}

function summarizeAgentUsage(agentUsage: readonly UsageRecordItem[]): {
  totalTokens: number;
  cachePct: number;
} {
  const totalInput = agentUsage.reduce((s, u) => s + u.input_tokens, 0);
  const totalOutput = agentUsage.reduce((s, u) => s + u.output_tokens, 0);
  const totalCached = agentUsage.reduce((s, u) => s + (u.cached_tokens ?? 0), 0);
  return {
    totalTokens: totalInput + totalOutput,
    cachePct: totalInput > 0 ? Math.round((totalCached / totalInput) * 100) : 0,
  };
}

function collectAgentRuntimeContext(agent: AgentItem, data: CompanyDataState) {
  const agentId = agent.agent_id;
  const agentShifts = data.shifts.filter((s) => normalizeAgentId(s.agent_id) === agentId);
  const runningShift = agentShifts.find((s) => s.status === "running") ?? null;
  const latestShift = runningShift ?? agentShifts[0] ?? null;
  const ownedOpen = data.workItems.filter(
    (w) =>
      normalizeAgentId(w.assignee_id) === agentId &&
      w.status !== "done" &&
      w.status !== "cancelled",
  );
  const escalatedWork = ownedOpen.find((w) => isBoardEscalatedWork(w, data.agents)) ?? null;
  const blockedWork = ownedOpen.find((w) => w.status === "blocked") ?? null;
  const activeWork = selectActiveWork(ownedOpen, escalatedWork, blockedWork);
  const prefix = `agents/${agentId}/`;
  const deskFiles = data.repoFiles.filter(
    (f) => f.kind === "file" && f.path.startsWith(prefix) && !f.path.endsWith("/.gitkeep"),
  );
  const changedFiles = latestShift?.receipt?.changed_files ?? [];
  const agentCommits = data.repoCommits
    .filter((c) => normalizeAgentId(c.agent_id) === agentId)
    .slice(0, 3);
  const agentUsage = data.usageRecords.filter((u) => normalizeAgentId(u.agent_id) === agentId);
  const queuedInbox = data.inboxItems.filter(
    (i) =>
      normalizeAgentId(i.agent_id) === agentId && (i.state === "queued" || i.state === "running"),
  );
  const deadLetters = data.inboxItems.filter(
    (i) => normalizeAgentId(i.agent_id) === agentId && i.state === "dead_letter",
  );
  const nextTimer =
    data.timers
      .filter((t) => normalizeAgentId(t.agent_id) === agentId && t.status === "active")
      .sort((a, b) => a.due_at_ns - b.due_at_ns)[0] ?? null;

  return {
    agentShifts,
    runningShift,
    latestShift,
    ownedOpen,
    escalatedWork,
    blockedWork,
    activeWork,
    prefix,
    deskFiles,
    changedFiles,
    agentCommits,
    agentUsage,
    queuedInbox,
    deadLetters,
    nextTimer,
  };
}

function deriveDeskActivitySignals(
  agentId: string,
  role: string,
  ctx: ReturnType<typeof collectAgentRuntimeContext>,
  data: CompanyDataState,
  nowMs: number,
) {
  const primaryFilePath =
    ctx.changedFiles[0] ??
    ctx.deskFiles.find((f) => !f.path.endsWith("/AGENTS.md"))?.path ??
    ctx.deskFiles[0]?.path ??
    null;

  const hasCodeFiles =
    ctx.changedFiles.some((p) => CODE_EXT_RE.test(p)) ||
    ctx.deskFiles.some((f) => CODE_EXT_RE.test(f.path)) ||
    /eng|dev|code|infra|build/i.test(`${agentId} ${role}`);

  const hasLedgerActivity =
    /fin|treasury|account|ledger|cfo/i.test(`${agentId} ${role}`) ||
    data.transactions.some((tx) => normalizeAgentId(tx.actor_id) === agentId) ||
    (ctx.latestShift?.receipt?.actions ?? []).some((a) => a.action.startsWith("ledger."));

  const justBooted =
    (ctx.agentShifts.length === 0 && ctx.queuedInbox.length > 0) ||
    (ctx.runningShift !== null &&
      nowMs - ctx.runningShift.started_at_ns / 1e6 < 8_000 &&
      ctx.agentShifts.length <= 1);

  return { primaryFilePath, hasCodeFiles, hasLedgerActivity, justBooted };
}

function isDeskViewportActive(
  mode: DeskViewportMode,
  ctx: ReturnType<typeof collectAgentRuntimeContext>,
): boolean {
  return (
    Boolean(ctx.runningShift) ||
    Boolean(ctx.escalatedWork) ||
    mode === "blocked" ||
    mode === "boot" ||
    ctx.ownedOpen.some(
      (w) => w.status === "in_progress" || w.status === "needs_input" || w.status === "in_review",
    )
  );
}

function formatDeskBriefMeta(
  activeWork: WorkItem | null,
  deskFileCount: number,
  shiftCount: number,
): string {
  const briefChildren = activeWork?.children?.length ?? 0;
  if (briefChildren > 0) return `AGENTS.md · ${briefChildren} delegated`;
  const fileNoun = deskFileCount === 1 ? "desk file" : "desk files";
  const cycleNoun = shiftCount === 1 ? "cycle" : "cycles";
  return `${deskFileCount} ${fileNoun} · ${shiftCount} ${cycleNoun}`;
}

function deriveUsageExcerpt(
  activeWork: WorkItem | null,
  latestShift: ShiftItem | null,
  agent: AgentItem,
): string {
  const workDesc = (activeWork?.description ?? "")
    .replace(/[#*`>_]/g, "")
    .trim()
    .slice(0, 140);
  return workDesc || latestShift?.receipt?.outcome_summary || agent.mission || "";
}

/**
 * Pure deterministic projection mapping an employee's real Control Plane state
 * into a 3-anchor Living Fleet Desk viewport. Never fabricates telemetry.
 */
export function buildAgentDeskViewport({
  agent,
  data,
  connectionGraph,
  nowMs,
}: {
  agent: AgentItem;
  data: CompanyDataState;
  connectionGraph: AgentConnectionGraph;
  nowMs: number;
}): AgentDeskViewport {
  const agentId = agent.agent_id;
  const summary = deriveEmployeeSummary({
    agent,
    allAgents: data.agents,
    workItems: data.workItems,
    shifts: data.shifts,
    timers: data.timers,
    activePauses: data.status?.active_pauses ?? [],
  });
  const configuredProfiles = extractConfiguredExecutionProfiles(
    data.configSnapshot?.config?.execution_profiles,
  );
  const model = resolveAgentModelProfile(agent, data.usageRecords, configuredProfiles);
  const av = avatarPropsForAgent(agentId, data.agents);
  const name = agentDisplayName(agent);
  const role = agentRoleLabel(agent);
  const isCeo = agentId === "ceo";

  const ctx = collectAgentRuntimeContext(agent, data);
  const { totalTokens, cachePct } = summarizeAgentUsage(ctx.agentUsage);
  const usageSeries = buildUsageSeries(ctx.agentUsage);
  const signals = deriveDeskActivitySignals(agentId, role, ctx, data, nowMs);
  const ledgerRows = extractLedgerRows(
    data.accounts,
    data.transactions,
    data.usageRecords,
    ctx.escalatedWork,
  );
  const blocked = resolveBlockedInfo(ctx.deadLetters, ctx.latestShift, ctx.blockedWork);

  const mode = selectViewportMode({
    agentId,
    role,
    isCeo,
    blockedWork: ctx.blockedWork,
    deadLetterCount: ctx.deadLetters.length,
    latestFailed: blocked.latestFailed,
    justBooted: signals.justBooted,
    hasLedgerActivity: signals.hasLedgerActivity,
    ledgerRowCount: ledgerRows.length,
    hasCodeFiles: signals.hasCodeFiles,
    changedFileCount: ctx.changedFiles.length,
    commitCount: ctx.agentCommits.length,
    usageSeriesLength: usageSeries.length,
    runningShift: ctx.runningShift,
    ownedOpenCount: ctx.ownedOpen.length,
  });

  const { statusBadge, statusTone } = deriveStatusBadgeAndTone({
    mode,
    escalatedWork: ctx.escalatedWork,
    runningShift: ctx.runningShift,
    ownedOpen: ctx.ownedOpen,
    nextTimer: ctx.nextTimer,
    latestShift: ctx.latestShift,
    nowMs,
  });

  const billingTag = model.billingMode === "subscription" ? "SUB" : "API";
  const modelShortName = model.model || model.displayLabel || agent.provider;
  const peerIds = [...(connectionGraph.peersByAgent.get(agentId) ?? [])];
  const edges = connectionGraph.edges.filter((e) => e.from === agentId || e.to === agentId);
  const { financeKpis, ledgerUtilizationPct } = buildFinanceMetrics(data);
  const tokenText = totalTokens > 0 ? `${formatCompactTokens(totalTokens)} tok` : "0 tok";

  return {
    agent,
    agentId,
    name,
    role,
    isCeo,
    avatarAgent: av.agent,
    avatarColor: av.color,
    summary,
    model,
    mode,
    statusBadge,
    statusTone,
    escalatedToBoard: Boolean(ctx.escalatedWork),
    isActive: isDeskViewportActive(mode, ctx),
    taskPhrase: deriveTaskPhrase({
      mode,
      blockedTitle: blocked.blockedTitle,
      activeWork: ctx.activeWork,
      latestShift: ctx.latestShift,
      nextTimer: ctx.nextTimer,
      deskFileCount: ctx.deskFiles.length,
    }),
    modelCompact: `${modelShortName} · ${billingTag}`,
    modelFull: `${model.fullLabel} · ${billingTag}`,
    tokensLabel: tokenText,
    cachePct,
    shiftCount: ctx.agentShifts.length,
    latestShift: ctx.latestShift,
    runningShift: ctx.runningShift,
    activeWork: ctx.activeWork,
    deskFiles: ctx.deskFiles,
    primaryFilePath: signals.primaryFilePath,
    checklistItems: buildChecklistItems(
      agentId,
      isCeo,
      ctx.activeWork,
      data.workItems,
      data.agents,
    ),
    relayPeers: buildRelayPeers(agentId, edges, data.agents),
    financeKpis,
    ledgerRows,
    ledgerUtilizationPct,
    usageSeries,
    usageCaption: `${ctx.agentShifts.length || ctx.agentUsage.length} shifts · ${formatCompactTokens(totalTokens)} tok`,
    usageHeadline: cachePct > 0 ? `${cachePct}% cache` : `${formatCompactTokens(totalTokens)} tok`,
    usageExcerpt: deriveUsageExcerpt(ctx.activeWork, ctx.latestShift, agent),
    recentRuns: buildRecentRuns(ctx.agentShifts),
    codeLines: buildCodeLines(
      ctx.latestShift,
      ctx.agentCommits,
      ctx.changedFiles,
      ctx.deskFiles,
      ctx.prefix,
    ),
    codeStatus: deriveCodeStatus(ctx.latestShift, ctx.agentShifts.length),
    mountSteps: buildMountSteps(
      ctx.prefix,
      ctx.deskFiles,
      ctx.runningShift,
      ctx.agentShifts.length,
    ),
    briefMeta: formatDeskBriefMeta(ctx.activeWork, ctx.deskFiles.length, ctx.agentShifts.length),
    briefDone: !ctx.runningShift && ctx.ownedOpen.length === 0 && ctx.agentShifts.length > 0,
    blockedTitle: blocked.blockedTitle || "Action blocked",
    blockedDetail: blocked.blockedDetail || "Inspect trace in Semi-Detail",
    standbyLabel: ctx.nextTimer
      ? `NEXT ${formatWakeShort(ctx.nextTimer.due_at_ns, nowMs).toUpperCase()}`
      : "STANDBY",
    standbySub: `AGENTS.md · ${ctx.deskFiles.length} files`,
    shiftRhythm: buildShiftRhythm24h(ctx.agentShifts, nowMs),
    recentTrace: buildTraceLines(
      agent,
      ctx.latestShift,
      data.auditEntries,
      data.pulseEvents,
      mode === "blocked" ? blocked.blockedDetail || blocked.blockedTitle : null,
    ),
    peerIds: peerIds.filter((id) => id !== "board"),
    relaySummary: buildRelaySummary(agentId, edges, peerIds, data.agents),
    edges,
  };
}
