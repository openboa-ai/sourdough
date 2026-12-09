import type {
  AgentItem,
  AuditEntryItem,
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
      buckets[i] = Math.max(buckets[i], level);
    }
  }
  return buckets;
}

function extractLedgerRows(
  accounts: readonly LedgerAccountItem[],
  transactions: readonly LedgerTxItem[],
  usageRecords: readonly UsageRecordItem[],
  escalatedWork: WorkItem | null,
): DeskLedgerRow[] {
  const apiExponent = usageRecords.find((u) => u.minor_exponent != null)?.minor_exponent ?? 6;
  const rows: DeskLedgerRow[] = [];
  for (const acc of accounts.slice(0, 3)) {
    const exp = acc.minor_exponent ?? 6;
    const net = acc.posted_debit_minor - acc.posted_credit_minor;
    const pending = acc.pending_debit_minor - acc.pending_credit_minor;
    const formatted = formatMinorAmount(Math.abs(net), acc.currency, exp);
    const parts = splitCurrencyParts(formatted);
    rows.push({
      code: (acc.code || acc.name).slice(0, 4).toUpperCase(),
      label: acc.name,
      col1: parts.main,
      col1Frac: parts.frac,
      col2: pending !== 0 ? shortMoney(pending, acc.currency, exp) : acc.account_type.slice(0, 5),
      col3: pending !== 0 ? "pend" : acc.account_type.toUpperCase(),
      highlight: pending !== 0,
    });
  }
  if (rows.length < 3 && transactions.length > 0) {
    for (const tx of transactions.slice(0, 3 - rows.length)) {
      const formatted =
        tx.amount_minor !== undefined
          ? formatMinorAmount(tx.amount_minor, tx.currency ?? "USD", 6)
          : "—";
      const parts = splitCurrencyParts(formatted);
      rows.push({
        code: (tx.status || "TX").slice(0, 4).toUpperCase(),
        label: tx.description || tx.tx_id,
        col1: parts.main,
        col1Frac: parts.frac,
        col2: tx.status === "pending" ? "pend" : "post",
        col3: tx.currency ?? "USD",
        highlight: tx.status === "pending",
      });
    }
  }
  if (rows.length === 0 && usageRecords.length > 0) {
    const byProv = new Map<string, { cost: number; tokens: number; mode: string }>();
    for (const u of usageRecords) {
      const cur = byProv.get(u.provider) ?? { cost: 0, tokens: 0, mode: u.billing_mode };
      cur.cost += u.cost_minor ?? 0;
      cur.tokens += u.input_tokens + u.output_tokens;
      byProv.set(u.provider, cur);
    }
    for (const [prov, v] of [...byProv.entries()].slice(0, 3)) {
      rows.push({
        code: prov.slice(0, 4).toUpperCase(),
        label: `${prov} compute`,
        col1: formatCompactTokens(v.tokens),
        col2:
          v.mode === "subscription" && v.cost === 0
            ? "SUB"
            : shortMoney(v.cost, "USD", apiExponent),
        col3: v.mode === "subscription" ? "flat" : "API",
      });
    }
  }
  if (escalatedWork && rows.length > 0) {
    const targetIdx = Math.min(1, rows.length - 1);
    rows[targetIdx] = {
      ...rows[targetIdx],
      col3: "sign-off",
      highlight: true,
    };
  }
  return rows.slice(0, 3);
}

function buildTraceLines(
  agent: AgentItem,
  latestShift: ShiftItem | null,
  auditEntries: readonly AuditEntryItem[],
  pulseEvents: readonly SsePulseEvent[],
  blockedReason: string | null,
): DeskTraceLine[] {
  const lines: DeskTraceLine[] = [];
  const norm = agent.agent_id;

  const recentPulses = pulseEvents
    .filter((ev) => normalizeAgentId(ev.actor_id) === norm)
    .slice(0, 2);

  for (const ev of recentPulses) {
    const payload = ev.payload ?? {};
    const action = typeof payload.action === "string" ? payload.action : ev.event_type;
    const resource =
      typeof payload.resource === "string" ? payload.resource : (ev.resource_ref ?? "");
    lines.push({
      tone: ev.event_type.includes("failed") ? "danger" : "live",
      glyph: ev.event_type.includes("failed") ? "!" : "→",
      text: resource ? `${action} · ${resource}` : action,
    });
  }

  const actions = latestShift?.receipt?.actions ?? [];
  for (const act of actions.slice(-3)) {
    const denied = act.outcome === "denied" || act.outcome === "error";
    lines.push({
      tone: denied ? "danger" : "done",
      glyph: denied ? "!" : "✓",
      text: act.resource ? `${act.action} (${act.resource})` : act.action,
    });
  }

  if (lines.length < 3) {
    const agentAudits = auditEntries
      .filter((a) => normalizeAgentId(a.actor_id) === norm)
      .slice(0, 3 - lines.length);
    for (const a of agentAudits) {
      const bad = a.outcome === "denied" || a.outcome === "error";
      lines.push({
        tone: bad ? "danger" : "done",
        glyph: bad ? "!" : "✓",
        text: a.resource ? `${a.action} · ${a.resource}` : a.action,
      });
    }
  }

  if (blockedReason) {
    lines.push({ tone: "danger", glyph: "!", text: blockedReason });
  } else if (latestShift?.status === "running") {
    lines.push({
      tone: "live",
      glyph: "→",
      text: `running isolated shift (${latestShift.session_scope ?? "standard"})`,
    });
  } else if (latestShift?.receipt?.outcome_summary) {
    lines.push({
      tone: "done",
      glyph: "✓",
      text: latestShift.receipt.outcome_summary,
    });
  } else if (lines.length === 0) {
    lines.push({
      tone: "idle",
      glyph: "·",
      text: `mounted ${agent.agent_dir || `agents/${agent.agent_id}`}/AGENTS.md`,
    });
  }

  return lines.slice(0, 4);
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
  const activePauses = data.status?.active_pauses ?? [];
  const summary = deriveEmployeeSummary({
    agent,
    allAgents: data.agents,
    workItems: data.workItems,
    shifts: data.shifts,
    timers: data.timers,
    activePauses,
  });
  const configuredProfiles = (data.configSnapshot?.config?.execution_profiles ?? null) as Record<
    string,
    { provider?: string; model?: string; billing_mode?: string }
  > | null;
  const model = resolveAgentModelProfile(agent, data.usageRecords, configuredProfiles);
  const av = avatarPropsForAgent(agentId, data.agents);
  const name = agentDisplayName(agent);
  const role = agentRoleLabel(agent);
  const isCeo = agentId === "ceo";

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
  const activeWork =
    escalatedWork ??
    ownedOpen.find((w) => w.status === "in_progress") ??
    ownedOpen.find((w) => w.status === "needs_input" || w.status === "in_review") ??
    blockedWork ??
    ownedOpen[0] ??
    null;

  const prefix = `agents/${agentId}/`;
  const deskFiles = data.repoFiles.filter(
    (f) => f.kind === "file" && f.path.startsWith(prefix) && !f.path.endsWith("/.gitkeep"),
  );
  const changedFiles = latestShift?.receipt?.changed_files ?? [];
  const agentCommits: RepoCommitItem[] = data.repoCommits
    .filter((c) => normalizeAgentId(c.agent_id) === agentId)
    .slice(0, 3);
  const primaryFilePath =
    changedFiles[0] ??
    deskFiles.find((f) => !f.path.endsWith("/AGENTS.md"))?.path ??
    deskFiles[0]?.path ??
    null;

  const agentUsage = data.usageRecords.filter((u) => normalizeAgentId(u.agent_id) === agentId);
  const totalInput = agentUsage.reduce((s, u) => s + u.input_tokens, 0);
  const totalOutput = agentUsage.reduce((s, u) => s + u.output_tokens, 0);
  const totalCached = agentUsage.reduce((s, u) => s + (u.cached_tokens ?? 0), 0);
  const totalTokens = totalInput + totalOutput;
  const cachePct = totalInput > 0 ? Math.round((totalCached / totalInput) * 100) : 0;

  const queuedInbox = data.inboxItems.filter(
    (i) =>
      normalizeAgentId(i.agent_id) === agentId && (i.state === "queued" || i.state === "running"),
  );
  const deadLetters = data.inboxItems.filter(
    (i) => normalizeAgentId(i.agent_id) === agentId && i.state === "dead_letter",
  );
  const nextTimer: TimerItem | null =
    data.timers
      .filter((t) => normalizeAgentId(t.agent_id) === agentId && t.status === "active")
      .sort((a, b) => a.due_at_ns - b.due_at_ns)[0] ?? null;

  // Compute real step-chart series from actual usageRecords (cache efficiency or token volume per recorded run)
  const usageSeries = agentUsage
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

  // Real code / git lines
  const hasCodeFiles =
    changedFiles.some((p) => CODE_EXT_RE.test(p)) ||
    deskFiles.some((f) => CODE_EXT_RE.test(f.path)) ||
    /eng|dev|code|infra|build/i.test(`${agentId} ${role}`);

  const codeLines: string[] = [];
  if (latestShift?.receipt?.branches_pushed?.[0]) {
    codeLines.push(`git ${latestShift.receipt.branches_pushed[0]}`);
  } else if (agentCommits[0]) {
    codeLines.push(
      `commit ${agentCommits[0].sha.slice(0, 7)} · ${agentCommits[0].subject.slice(0, 26)}`,
    );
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
  const codeStatus =
    latestShift?.status === "failed"
      ? `! ${latestShift.error_code ?? "shift failed"}`
      : latestShift?.status === "running"
        ? "→ running harness check"
        : agentShifts.length > 0
          ? `✓ ${agentShifts.length} cycles clean`
          : "✓ harness isolated";

  // Ledger qualification (real finance role, real ledger actions, or real ledger tx by actor)
  const hasLedgerActivity =
    /fin|treasury|account|ledger|cfo/i.test(`${agentId} ${role}`) ||
    data.transactions.some((tx) => normalizeAgentId(tx.actor_id) === agentId) ||
    (latestShift?.receipt?.actions ?? []).some((a) => a.action.startsWith("ledger."));

  const ledgerRows = extractLedgerRows(
    data.accounts,
    data.transactions,
    data.usageRecords,
    escalatedWork,
  );

  // Blocked qualification
  const latestFailed =
    latestShift && (latestShift.status === "failed" || latestShift.status === "timed_out");
  const blockedTitle =
    deadLetters[0]?.topic ??
    (latestFailed ? `shift ${latestShift.error_code ?? latestShift.status}` : null) ??
    (blockedWork ? blockedWork.title : "");
  const blockedDetail =
    deadLetters[0]?.last_error ??
    (latestFailed ? "Inspect trace or retry shift" : null) ??
    (blockedWork ? "Waiting on upstream blocker" : "");

  // Deterministic Mode Selection (strictly grounded in real runtime signals)
  let mode: DeskViewportMode = "brief";
  const justBooted =
    (agentShifts.length === 0 && queuedInbox.length > 0) ||
    (runningShift !== null &&
      nowMs - runningShift.started_at_ns / 1e6 < 8_000 &&
      agentShifts.length <= 1);

  if (blockedWork || deadLetters.length > 0 || latestFailed) {
    mode = "blocked";
  } else if (justBooted) {
    mode = "boot";
  } else if (hasLedgerActivity && ledgerRows.length > 0) {
    mode = "ledger";
  } else if (
    hasCodeFiles &&
    (changedFiles.length > 0 ||
      agentCommits.length > 0 ||
      /eng|dev|code/i.test(`${agentId} ${role}`))
  ) {
    mode = "code";
  } else if (usageSeries.length >= 3 && !isCeo) {
    mode = "usage_series";
  } else if (runningShift || ownedOpen.length > 0) {
    mode = "brief";
  } else {
    mode = "standby";
  }

  // Status badge & tone (Anchor 1 right)
  let statusBadge = "ready";
  let statusTone: AgentDeskViewport["statusTone"] = "neutral";
  if (mode === "blocked") {
    statusBadge = "blocked";
    statusTone = "danger";
  } else if (escalatedWork) {
    statusBadge = "sign-off";
    statusTone = "warning";
  } else if (runningShift) {
    statusBadge = formatElapsedShort(runningShift.started_at_ns, nowMs);
    statusTone = "success";
  } else if (mode === "boot") {
    statusBadge = "booting";
    statusTone = "neutral";
  } else if (ownedOpen.some((w) => w.status === "in_progress")) {
    statusBadge = "active";
    statusTone = "success";
  } else if (ownedOpen.some((w) => w.status === "needs_input" || w.status === "in_review")) {
    statusBadge = "review";
    statusTone = "warning";
  } else if (nextTimer) {
    statusBadge = formatWakeShort(nextTimer.due_at_ns, nowMs);
    statusTone = "neutral";
  } else if (latestShift?.finished_at_ns) {
    statusBadge = formatRelativeNs(latestShift.finished_at_ns).replace(/\s+ago$/, "");
    statusTone = "neutral";
  }

  const isActive =
    Boolean(runningShift) ||
    Boolean(escalatedWork) ||
    mode === "blocked" ||
    mode === "boot" ||
    ownedOpen.some(
      (w) => w.status === "in_progress" || w.status === "needs_input" || w.status === "in_review",
    );

  const billingTag = model.billingMode === "subscription" ? "SUB" : "API";
  const modelShortName = model.model || model.displayLabel || agent.provider;
  const modelCompact = `${modelShortName} · ${billingTag}`;
  const modelFull = `${model.fullLabel} · ${billingTag}`;

  const taskPhrase =
    mode === "boot"
      ? "Mounting isolated Desk…"
      : mode === "blocked"
        ? blockedTitle || "Needs Board intervention"
        : (activeWork?.title ??
          latestShift?.receipt?.outcome_summary ??
          (nextTimer ? `Next: ${nextTimer.label}` : `${deskFiles.length} Desk files ready`));

  const peerIds = [...(connectionGraph.peersByAgent.get(agentId) ?? [])];
  const edges = connectionGraph.edges.filter((e) => e.from === agentId || e.to === agentId);
  const activeEdges = edges.filter((e) => e.active);
  const relayParts: string[] = [];
  for (const e of activeEdges.slice(0, 2)) {
    if (e.to === "board") {
      relayParts.push("→ Board gate");
    } else if (e.from === agentId) {
      const target = data.agents.find((a) => a.agent_id === e.to);
      relayParts.push(`→ ${target ? agentDisplayName(target) : e.to}`);
    } else {
      const src = data.agents.find((a) => a.agent_id === e.from);
      relayParts.push(`← ${src ? agentDisplayName(src) : e.from}`);
    }
  }
  const relaySummary =
    relayParts.length > 0
      ? relayParts.join(" · ")
      : peerIds.length > 0
        ? `Linked with ${peerIds.length} peer${peerIds.length > 1 ? "s" : ""}`
        : "Isolated harness ready";

  const recentTrace = buildTraceLines(
    agent,
    latestShift,
    data.auditEntries,
    data.pulseEvents,
    mode === "blocked" ? blockedDetail || blockedTitle : null,
  );

  const briefChildren = activeWork?.children?.length ?? 0;
  const briefMeta =
    briefChildren > 0
      ? `AGENTS.md · ${briefChildren} delegated`
      : `${deskFiles.length} desk file${deskFiles.length === 1 ? "" : "s"} · ${agentShifts.length} cycle${agentShifts.length === 1 ? "" : "s"}`;

  // Real checklist items (active work children, owned work, or delegated child items)
  const checklistItems: DeskChecklistItem[] = [];
  if (activeWork?.children && activeWork.children.length > 0) {
    for (const child of activeWork.children.slice(0, 4)) {
      const ownerAgent = child.assignee_id
        ? data.agents.find((a) => a.agent_id === normalizeAgentId(child.assignee_id))
        : null;
      checklistItems.push({
        id: child.work_id,
        title: child.title,
        state:
          child.status === "done"
            ? "done"
            : child.status === "blocked"
              ? "blocked"
              : child.status === "in_progress" || child.status === "in_review"
                ? "active"
                : "open",
        ownerLabel: ownerAgent ? agentDisplayName(ownerAgent) : undefined,
      });
    }
  } else {
    const relevantWork = data.workItems
      .filter(
        (w) =>
          normalizeAgentId(w.assignee_id) === agentId ||
          (isCeo && w.parent_id && normalizeAgentId(w.reviewer_id) === agentId),
      )
      .slice(0, 4);
    for (const w of relevantWork) {
      checklistItems.push({
        id: w.work_id,
        title: w.title,
        state:
          w.status === "done"
            ? "done"
            : w.status === "blocked"
              ? "blocked"
              : w.status === "in_progress" || w.status === "in_review" || w.status === "needs_input"
                ? "active"
                : "open",
      });
    }
  }

  // Real employee-to-employee relay peers (excluding "board" — Board is separated!)
  const relayPeerMap = new Map<string, DeskRelayPeer>();
  for (const e of edges) {
    if (e.from === "board" || e.to === "board") continue;
    const isOut = e.from === agentId;
    const otherId = isOut ? e.to : e.from;
    const otherAgent = data.agents.find((a) => a.agent_id === otherId);
    if (!otherAgent) continue;
    const existing = relayPeerMap.get(otherId);
    if (existing) {
      existing.direction =
        existing.direction !== (isOut ? "out" : "in") ? "both" : existing.direction;
      existing.active = existing.active || e.active;
    } else {
      relayPeerMap.set(otherId, {
        id: otherId,
        name: agentDisplayName(otherAgent),
        direction: isOut ? "out" : "in",
        label: e.label || e.kind.replace(/_/g, " "),
        active: e.active,
      });
    }
  }
  const relayPeers = [...relayPeerMap.values()].slice(0, 3);

  // Real Finance KPI strip (strictly from real ledger accounts & usage summary)
  const apiExponent = data.usageRecords.find((u) => u.minor_exponent != null)?.minor_exponent ?? 6;
  const financeKpis: DeskKpiMetric[] = [];
  const cashAcc = findOperatingCashAccount(data.accounts);
  const cashExponent = cashAcc?.minor_exponent ?? 6;
  if (cashAcc) {
    const netCash = cashAcc.posted_debit_minor - cashAcc.posted_credit_minor;
    const parts = splitCurrencyParts(formatMinorAmount(netCash, cashAcc.currency, cashExponent));
    financeKpis.push({ label: "Operating cash", value: parts.main, frac: parts.frac });
  }
  const mtdApiMinor =
    data.usageSummary?.total_api_cost_minor ??
    data.usageRecords.reduce((s, u) => s + (u.cost_minor ?? 0), 0);
  const spendParts = splitCurrencyParts(formatMinorAmount(mtdApiMinor, "USD", apiExponent));
  financeKpis.push({ label: "API spend", value: spendParts.main, frac: spendParts.frac });
  const pendingTxCount = data.transactions.filter((t) => t.status === "pending").length;
  financeKpis.push({
    label: pendingTxCount > 0 ? "Pending tx" : "Posted tx",
    value: String(pendingTxCount > 0 ? pendingTxCount : data.transactions.length),
  });

  const cashMajor = cashAcc ? cashAcc.posted_debit_minor / 10 ** cashExponent : 0;
  const spendMajor = mtdApiMinor / 10 ** apiExponent;
  const ledgerUtilizationPct =
    cashMajor > 0
      ? Math.max(6, Math.min(100, Math.round((spendMajor / cashMajor) * 100)))
      : data.transactions.length > 0
        ? Math.min(
            100,
            Math.round(
              ((data.transactions.length - pendingTxCount) / data.transactions.length) * 100,
            ),
          )
        : 0;

  // Real usage excerpt & recent runs (for Research / Analyst mode & Semi-Detail)
  const usageExcerpt =
    (activeWork?.description ?? "")
      .replace(/[#*`>_]/g, "")
      .trim()
      .slice(0, 140) ||
    latestShift?.receipt?.outcome_summary ||
    agent.mission ||
    "";

  const recentRuns: DeskRunEntry[] = agentShifts.slice(0, 3).map((sh) => {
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

  // Real harness mount steps (for booting state)
  const hasAgentsMd = deskFiles.some((f) => f.path.endsWith("/AGENTS.md"));
  const mountSteps: DeskMountStep[] = [
    { label: `Mount ${prefix}AGENTS.md`, done: hasAgentsMd, active: !hasAgentsMd },
    {
      label: "Bind scoped tools & policy",
      done: hasAgentsMd && Boolean(runningShift),
      active: hasAgentsMd && !runningShift,
    },
    {
      label: "Start first isolated shift",
      done: agentShifts.length > 0 && !runningShift,
      active: Boolean(runningShift),
    },
  ];

  const shiftRhythm = buildShiftRhythm24h(agentShifts, nowMs);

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
    escalatedToBoard: Boolean(escalatedWork),
    isActive,
    taskPhrase,
    modelCompact,
    modelFull,
    tokensLabel: totalTokens > 0 ? `${formatCompactTokens(totalTokens)} tok` : "0 tok",
    cachePct,
    shiftCount: agentShifts.length,
    latestShift,
    runningShift,
    activeWork,
    deskFiles,
    primaryFilePath,
    checklistItems,
    relayPeers,
    financeKpis,
    ledgerRows,
    ledgerUtilizationPct,
    usageSeries,
    usageCaption: `${agentShifts.length || agentUsage.length} shifts · ${formatCompactTokens(totalTokens)} tok`,
    usageHeadline: cachePct > 0 ? `${cachePct}% cache` : `${formatCompactTokens(totalTokens)} tok`,
    usageExcerpt,
    recentRuns,
    codeLines,
    codeStatus,
    mountSteps,
    briefMeta,
    briefDone: !runningShift && ownedOpen.length === 0 && agentShifts.length > 0,
    blockedTitle: blockedTitle || "Action blocked",
    blockedDetail: blockedDetail || "Inspect trace in Semi-Detail",
    standbyLabel: nextTimer
      ? `NEXT ${formatWakeShort(nextTimer.due_at_ns, nowMs).toUpperCase()}`
      : "STANDBY",
    standbySub: `AGENTS.md · ${deskFiles.length} files`,
    shiftRhythm,
    recentTrace,
    peerIds: peerIds.filter((id) => id !== "board"),
    relaySummary,
    edges,
  };
}
