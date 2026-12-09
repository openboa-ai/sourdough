import type { AgentItem, ShiftItem, WorkItem } from "../api/types";
import {
  activeAgentsOnly,
  type DerivedEmployeeSummary,
  type EmployeeStatusTone,
  formatCompactTokens,
  hasBoardOpenElicitation,
  humanActorName,
  isBoardActor,
  isBoardEscalatedWork,
  isInternalPeerReview,
  normalizeAgentId,
} from "./format";

export type AgentConnectionKind =
  | "authority"
  | "peer_review"
  | "delegation"
  | "blocker"
  | "escalation";

export interface AgentConnectionEdge {
  id: string;
  from: string;
  to: string;
  kind: AgentConnectionKind;
  active: boolean;
  label: string;
  workId?: string;
}

export interface AgentConnectionGraph {
  edges: AgentConnectionEdge[];
  peersByAgent: Map<string, Set<string>>;
}

export type AvatarMotionState = DerivedEmployeeSummary["avatarState"];

function addToSetMap(map: Map<string, Set<string>>, key: string, value: string): void {
  let bucket = map.get(key);
  if (!bucket) {
    bucket = new Set();
    map.set(key, bucket);
  }
  bucket.add(value);
}

export function deriveAvatarStateForAgent(
  agentId: string | null | undefined,
  workItems: readonly WorkItem[],
  shifts: readonly ShiftItem[],
  activePauses: readonly string[] = [],
  allAgents: readonly AgentItem[] = [],
): AvatarMotionState {
  const norm = normalizeAgentId(agentId);
  if (!norm) return "ready";
  if (activePauses.includes("company:all") || activePauses.includes(`agent:${norm}`)) {
    return "ready";
  }

  const owned = workItems.filter(
    (w) =>
      normalizeAgentId(w.assignee_id) === norm && w.status !== "done" && w.status !== "cancelled",
  );
  const agentShifts = shifts.filter((s) => normalizeAgentId(s.agent_id) === norm);
  const runningShift = agentShifts.find((s) => s.status === "running");
  const latestShift = agentShifts[0];
  const latestFailed = latestShift?.status === "failed" || latestShift?.status === "timed_out";

  if (owned.some((w) => w.status === "blocked") || latestFailed) return "blocked";
  if (owned.some((w) => hasBoardOpenElicitation(w) || w.status === "needs_input")) return "waiting";
  if (owned.some((w) => isBoardEscalatedWork(w, allAgents))) return "waiting";
  if (runningShift || owned.some((w) => w.status === "in_progress")) return "working";
  if (owned.some((w) => isInternalPeerReview(w, allAgents))) return "thinking";
  return "ready";
}

type PushConnectionEdge = (edge: Omit<AgentConnectionEdge, "id">) => void;

interface ConnectionBuildContext {
  active: readonly AgentItem[];
  activeIds: ReadonlySet<string>;
  workById: ReadonlyMap<string, WorkItem>;
  runningByAgent: ReadonlySet<string>;
  pushEdge: PushConnectionEdge;
}

function addAuthorityEdges(ctx: ConnectionBuildContext): void {
  const ceo = ctx.active.find((a) => a.agent_id === "ceo") ?? ctx.active[0];
  if (!ceo) return;
  for (const member of ctx.active) {
    if (member.agent_id === ceo.agent_id) continue;
    ctx.pushEdge({
      from: ceo.agent_id,
      to: member.agent_id,
      kind: "authority",
      active: ctx.runningByAgent.has(member.agent_id) && ctx.runningByAgent.has(ceo.agent_id),
      label: "MANDATE",
    });
  }
}

function addBlockerConnectionEdge(
  ctx: ConnectionBuildContext,
  upstreamId: string,
  downstreamId: string,
  blockerDone: boolean,
): void {
  const upOwner = normalizeAgentId(ctx.workById.get(upstreamId)?.assignee_id);
  const downOwner = normalizeAgentId(ctx.workById.get(downstreamId)?.assignee_id);
  if (!upOwner || !downOwner || upOwner === downOwner) return;
  if (!ctx.activeIds.has(upOwner) || !ctx.activeIds.has(downOwner)) return;
  ctx.pushEdge({
    from: upOwner,
    to: downOwner,
    kind: "blocker",
    active: !blockerDone,
    label: blockerDone ? "UNBLOCKED" : "BLOCKS",
    workId: downstreamId,
  });
}

function addDelegationEdge(
  ctx: ConnectionBuildContext,
  work: WorkItem,
  assignee: string,
  isOpen: boolean,
): void {
  if (!work.parent_id) return;
  const parent = ctx.workById.get(work.parent_id);
  const parentOwner = normalizeAgentId(parent?.assignee_id);
  if (!parentOwner || parentOwner === assignee) return;
  if (!ctx.activeIds.has(parentOwner) || !ctx.activeIds.has(assignee)) return;
  ctx.pushEdge({
    from: parentOwner,
    to: assignee,
    kind: "delegation",
    active: isOpen && (work.status === "in_progress" || ctx.runningByAgent.has(assignee)),
    label: "DELEGATED",
    workId: work.work_id,
  });
}

function addWorkBlockerEdges(ctx: ConnectionBuildContext, work: WorkItem): void {
  for (const blockerId of work.blocked_by ?? []) {
    const blocker = ctx.workById.get(blockerId);
    if (blocker) addBlockerConnectionEdge(ctx, blockerId, work.work_id, blocker.status === "done");
  }
  for (const targetId of [...(work.blocks ?? []), ...(work.dependents ?? [])]) {
    if (ctx.workById.has(targetId)) {
      addBlockerConnectionEdge(ctx, work.work_id, targetId, work.status === "done");
    }
  }
}

function addWorkConnectionEdges(ctx: ConnectionBuildContext, work: WorkItem): void {
  const assignee = normalizeAgentId(work.assignee_id);
  const reviewer = normalizeAgentId(work.reviewer_id);
  const isOpen = work.status !== "done" && work.status !== "cancelled";

  if (
    assignee &&
    reviewer &&
    assignee !== reviewer &&
    !isBoardActor(work.reviewer_id) &&
    work.status === "in_review"
  ) {
    ctx.pushEdge({
      from: assignee,
      to: reviewer,
      kind: "peer_review",
      active: true,
      label: "PEER REVIEW",
      workId: work.work_id,
    });
  }

  if (assignee && (isBoardEscalatedWork(work, ctx.active) || hasBoardOpenElicitation(work))) {
    ctx.pushEdge({
      from: assignee,
      to: "board",
      kind: "escalation",
      active: true,
      label: hasBoardOpenElicitation(work) ? "BOARD INPUT" : "SIGN-OFF",
      workId: work.work_id,
    });
  }

  if (assignee) {
    addDelegationEdge(ctx, work, assignee, isOpen);
  }
  addWorkBlockerEdges(ctx, work);
}

export function deriveAgentConnections(
  agents: readonly AgentItem[],
  workItems: readonly WorkItem[],
  shifts: readonly ShiftItem[] = [],
): AgentConnectionGraph {
  const active = activeAgentsOnly(agents);
  const activeIds = new Set(active.map((a) => a.agent_id));
  const workById = new Map(workItems.map((w) => [w.work_id, w]));
  const runningByAgent = new Set(
    shifts
      .filter((s) => s.status === "running")
      .map((s) => normalizeAgentId(s.agent_id))
      .filter((x): x is string => Boolean(x)),
  );

  const edges: AgentConnectionEdge[] = [];
  const seen = new Set<string>();
  const peersByAgent = new Map<string, Set<string>>();

  const pushEdge: PushConnectionEdge = (edge) => {
    if (edge.from === edge.to || !activeIds.has(edge.from)) return;
    if (edge.to !== "board" && !activeIds.has(edge.to)) return;
    const id = `${edge.from}->${edge.to}:${edge.kind}:${edge.workId ?? "org"}`;
    if (seen.has(id)) return;
    seen.add(id);
    edges.push({ id, ...edge });
    if (edge.to !== "board") {
      addToSetMap(peersByAgent, edge.from, edge.to);
      addToSetMap(peersByAgent, edge.to, edge.from);
    }
  };

  const ctx: ConnectionBuildContext = { active, activeIds, workById, runningByAgent, pushEdge };
  addAuthorityEdges(ctx);
  for (const work of workItems) {
    addWorkConnectionEdges(ctx, work);
  }

  return { edges, peersByAgent };
}

export interface RelayStep {
  id: string;
  agentId?: string;
  isBoard?: boolean;
  name: string;
  caption?: string;
  avatarState: AvatarMotionState;
  tone: EmployeeStatusTone;
  /** Label rendered on the incoming filament from the previous step */
  edgeLabel?: string;
  edgeActive?: boolean;
}

function toneForAvatarState(state: AvatarMotionState): EmployeeStatusTone {
  if (state === "working") return "brand";
  if (state === "blocked") return "danger";
  if (state === "waiting") return "warning";
  return "neutral";
}

function assigneeCaptionForWork(work: WorkItem, tokLabel: string | null): string {
  if (work.status === "in_progress") return "Executing";
  if (work.status === "blocked") return "Blocked";
  if (work.status === "done") return "Shipped";
  return tokLabel ?? "Owner";
}

function assigneeToneForWork(status: WorkItem["status"]): EmployeeStatusTone {
  if (status === "blocked") return "danger";
  if (status === "in_progress") return "brand";
  if (status === "done") return "success";
  return "warning";
}

function resolveUpstreamRelay(
  work: WorkItem,
  assigneeNorm: string | null,
  workById: ReadonlyMap<string, WorkItem>,
): { actor: string; edgeLabel: string } | null {
  for (const blockerId of work.blocked_by ?? []) {
    const owner = normalizeAgentId(workById.get(blockerId)?.assignee_id);
    if (owner && owner !== assigneeNorm && !isBoardActor(owner)) {
      return { actor: owner, edgeLabel: "UNBLOCKED" };
    }
  }
  if (work.parent_id) {
    const parentOwner = normalizeAgentId(workById.get(work.parent_id)?.assignee_id);
    if (parentOwner && parentOwner !== assigneeNorm && !isBoardActor(parentOwner)) {
      return { actor: parentOwner, edgeLabel: "DELEGATED" };
    }
  }
  if (work.created_by) {
    const creator = normalizeAgentId(work.created_by);
    if (creator && creator !== assigneeNorm && !isBoardActor(work.created_by)) {
      return { actor: creator, edgeLabel: "PROPOSED" };
    }
  }
  return null;
}

function buildBoardRelayStep(
  work: WorkItem,
  agents: readonly AgentItem[],
  tokLabel: string | null,
  hasPriorStep: boolean,
): RelayStep | null {
  const hasElicit = hasBoardOpenElicitation(work);
  const boardEscalated = isBoardEscalatedWork(work, agents);
  if (!boardEscalated && !hasElicit && !isBoardActor(work.reviewer_id)) {
    return null;
  }
  const boardEdge = hasElicit
    ? "NEEDS INPUT"
    : tokLabel
      ? `SIGN-OFF · ${tokLabel}`
      : "AWAITING BOARD";
  return {
    id: "board",
    isBoard: true,
    name: "Board",
    caption: hasElicit ? "Input required" : boardEscalated ? "Sign-off" : "Oversight",
    avatarState: "ready",
    tone: hasElicit || boardEscalated ? "warning" : "neutral",
    ...(hasPriorStep ? { edgeLabel: boardEdge } : {}),
    edgeActive: hasElicit || boardEscalated,
  };
}

interface RelayStepContext {
  steps: RelayStep[];
  addedKeys: Set<string>;
  agents: readonly AgentItem[];
  workScope: readonly WorkItem[];
  shifts: readonly ShiftItem[];
  activePauses: readonly string[];
}

function appendAgentRelayStep(
  ctx: RelayStepContext,
  rawActorId: string | null | undefined,
  opts: { caption?: string; edgeLabel?: string; edgeActive?: boolean; tone?: EmployeeStatusTone },
): void {
  const norm = normalizeAgentId(rawActorId);
  if (!norm || isBoardActor(rawActorId)) return;
  const key = `agent:${norm}`;
  if (ctx.addedKeys.has(key)) return;
  ctx.addedKeys.add(key);
  const state = deriveAvatarStateForAgent(
    norm,
    ctx.workScope,
    ctx.shifts,
    ctx.activePauses,
    ctx.agents,
  );
  ctx.steps.push({
    id: key,
    agentId: norm,
    name: humanActorName(norm, ctx.agents),
    ...(opts.caption !== undefined ? { caption: opts.caption } : {}),
    avatarState: state,
    tone: opts.tone ?? toneForAvatarState(state),
    ...(opts.edgeLabel !== undefined ? { edgeLabel: opts.edgeLabel } : {}),
    ...(opts.edgeActive !== undefined ? { edgeActive: opts.edgeActive } : {}),
  });
}

function formatWorkTokenLabel(work: WorkItem): string | null {
  if (!work.execution_stats) return null;
  const total = work.execution_stats.total_input_tokens + work.execution_stats.total_output_tokens;
  return total > 0 ? `${formatCompactTokens(total).toUpperCase()} TOK` : null;
}

function appendPeerReviewerStep(
  ctx: RelayStepContext,
  work: WorkItem,
  assigneeNorm: string | null,
  tokLabel: string | null,
): void {
  const peerReviewer = normalizeAgentId(work.reviewer_id);
  if (!peerReviewer || isBoardActor(work.reviewer_id) || peerReviewer === assigneeNorm) {
    return;
  }
  const reviewEdgeBase = tokLabel ? `REVIEW · ${tokLabel}` : "PEER REVIEW";
  appendAgentRelayStep(ctx, peerReviewer, {
    caption: work.status === "in_review" ? "Reviewing" : "Reviewer",
    ...(ctx.steps.length > 0 ? { edgeLabel: reviewEdgeBase } : {}),
    edgeActive: work.status === "in_review",
    tone: work.status === "in_review" ? "warning" : "neutral",
  });
}

export function deriveWorkRelaySteps(input: {
  work: WorkItem;
  agents: readonly AgentItem[];
  allWork?: readonly WorkItem[];
  shifts?: readonly ShiftItem[];
  activePauses?: readonly string[];
}): RelayStep[] {
  const { work, agents, allWork = [], shifts = [], activePauses = [] } = input;
  const ctx: RelayStepContext = {
    steps: [],
    addedKeys: new Set<string>(),
    agents,
    workScope: allWork.length > 0 ? allWork : [work],
    shifts,
    activePauses,
  };
  const workById = new Map(allWork.map((w) => [w.work_id, w]));
  const assigneeNorm = normalizeAgentId(work.assignee_id);
  const upstream = resolveUpstreamRelay(work, assigneeNorm, workById);
  if (upstream) {
    appendAgentRelayStep(ctx, upstream.actor, { caption: "Origin" });
  }

  const tokLabel = formatWorkTokenLabel(work);
  if (assigneeNorm) {
    appendAgentRelayStep(ctx, assigneeNorm, {
      caption: assigneeCaptionForWork(work, tokLabel),
      ...(ctx.steps.length > 0 ? { edgeLabel: upstream?.edgeLabel ?? "HANDOFF" } : {}),
      edgeActive: work.status === "in_progress" || work.status === "in_review",
      tone: assigneeToneForWork(work.status),
    });
  }

  appendPeerReviewerStep(ctx, work, assigneeNorm, tokLabel);

  const boardStep = buildBoardRelayStep(work, agents, tokLabel, ctx.steps.length > 0);
  if (boardStep) {
    ctx.steps.push(boardStep);
  }

  return ctx.steps;
}

export type CausalEdgeKind = "child" | "blocks" | "follows_up" | "relates_to";

export interface CausalEdge {
  id: string;
  from: string;
  to: string;
  kind: CausalEdgeKind;
  ax: number;
  ay: number;
  bx: number;
  by: number;
}

export interface CausalNodeLayout {
  item: WorkItem;
  col: number;
  row: number;
  x: number;
  y: number;
  unblocksCount: number;
}

export interface CausalTrajectoryLayout {
  nodes: CausalNodeLayout[];
  edges: CausalEdge[];
  width: number;
  height: number;
  columnCount: number;
  parentsOf: Map<string, Set<string>>;
  childrenOf: Map<string, Set<string>>;
}

export interface CausalLayoutMetrics {
  nodeW?: number;
  nodeH?: number;
  colGap?: number;
  rowGap?: number;
  padX?: number;
  padY?: number;
}

interface RawCausalEdge {
  id: string;
  from: string;
  to: string;
  kind: CausalEdgeKind;
}

function compareCausalWorkItems(a: WorkItem, b: WorkItem): number {
  const doneA = a.status === "done" || a.status === "cancelled" ? 1 : 0;
  const doneB = b.status === "done" || b.status === "cancelled" ? 1 : 0;
  if (doneA !== doneB) return doneA - doneB;
  if (a.kind !== b.kind) return a.kind === "initiative" ? -1 : 1;
  return a.priority - b.priority;
}

type AddCausalEdgeFn = (
  from: string,
  to: string,
  kind: CausalEdgeKind,
  directedForRank?: boolean,
) => void;

function addIncomingCausalEdges(
  sources: readonly string[] | undefined,
  targetId: string,
  kind: CausalEdgeKind,
  byId: ReadonlyMap<string, WorkItem>,
  addEdge: AddCausalEdgeFn,
): void {
  for (const sourceId of sources ?? []) {
    if (byId.has(sourceId)) addEdge(sourceId, targetId, kind);
  }
}

function addOutgoingCausalEdges(
  sourceId: string,
  targets: readonly string[] | undefined,
  kind: CausalEdgeKind,
  byId: ReadonlyMap<string, WorkItem>,
  addEdge: AddCausalEdgeFn,
): void {
  for (const targetId of targets ?? []) {
    if (byId.has(targetId)) addEdge(sourceId, targetId, kind);
  }
}

function addWorkCausalEdges(
  work: WorkItem,
  byId: ReadonlyMap<string, WorkItem>,
  addEdge: AddCausalEdgeFn,
): void {
  if (work.parent_id && byId.has(work.parent_id)) {
    addEdge(work.parent_id, work.work_id, "child");
  }
  addIncomingCausalEdges(work.blocked_by, work.work_id, "blocks", byId, addEdge);
  addOutgoingCausalEdges(work.work_id, work.blocks, "blocks", byId, addEdge);
  addOutgoingCausalEdges(work.work_id, work.dependents, "blocks", byId, addEdge);
  addIncomingCausalEdges(work.follows_up, work.work_id, "follows_up", byId, addEdge);
  addOutgoingCausalEdges(work.work_id, work.followed_by, "follows_up", byId, addEdge);
  for (const rel of work.relates_to ?? []) {
    if (byId.has(rel) && work.work_id < rel) {
      addEdge(work.work_id, rel, "relates_to", false);
    }
  }
}

function collectCausalEdges(items: readonly WorkItem[]): {
  rawEdges: RawCausalEdge[];
  parentsOf: Map<string, Set<string>>;
  childrenOf: Map<string, Set<string>>;
} {
  const byId = new Map(items.map((w) => [w.work_id, w]));
  const rawEdges: RawCausalEdge[] = [];
  const seenEdge = new Set<string>();
  const parentsOf = new Map<string, Set<string>>();
  const childrenOf = new Map<string, Set<string>>();

  const addEdge = (from: string, to: string, kind: CausalEdgeKind, directedForRank = true) => {
    if (from === to || !byId.has(from) || !byId.has(to)) return;
    const key = `${from}->${to}:${kind}`;
    if (seenEdge.has(key)) return;
    seenEdge.add(key);
    rawEdges.push({ id: key, from, to, kind });
    if (directedForRank) {
      addToSetMap(parentsOf, to, from);
      addToSetMap(childrenOf, from, to);
    }
  };

  for (const work of items) {
    addWorkCausalEdges(work, byId, addEdge);
  }
  return { rawEdges, parentsOf, childrenOf };
}

function computeTopologicalRanks(
  items: readonly WorkItem[],
  parentsOf: ReadonlyMap<string, Set<string>>,
): Map<string, number> {
  // Unbounded topological depth rank with cycle protection (no depth-4 ceiling).
  const rankMap = new Map<string, number>();
  const computeRank = (id: string, visiting: Set<string>): number => {
    const cached = rankMap.get(id);
    if (cached !== undefined) return cached;
    if (visiting.has(id)) return 0;
    visiting.add(id);
    let maxParent = -1;
    for (const pid of parentsOf.get(id) ?? []) {
      if (!visiting.has(pid)) {
        maxParent = Math.max(maxParent, computeRank(pid, visiting));
      }
    }
    visiting.delete(id);
    const rank = maxParent + 1;
    rankMap.set(id, rank);
    return rank;
  };

  for (const work of items) {
    computeRank(work.work_id, new Set());
  }
  return rankMap;
}

function buildPositionedCausalEdges(
  rawEdges: readonly RawCausalEdge[],
  nodes: readonly CausalNodeLayout[],
  nodeW: number,
  nodeH: number,
): CausalEdge[] {
  const posMap = new Map(nodes.map((p) => [p.item.work_id, p]));
  const edges: CausalEdge[] = [];
  for (const edge of rawEdges) {
    const a = posMap.get(edge.from);
    const b = posMap.get(edge.to);
    if (!a || !b) continue;
    edges.push({
      ...edge,
      ax: a.x + nodeW,
      ay: a.y + nodeH / 2,
      bx: b.x,
      by: b.y + nodeH / 2,
    });
  }
  return edges;
}

export function buildCausalTrajectoryLayout(
  items: readonly WorkItem[],
  metrics: CausalLayoutMetrics = {},
): CausalTrajectoryLayout {
  const nodeW = metrics.nodeW ?? 298;
  const nodeH = metrics.nodeH ?? 94;
  const colGap = metrics.colGap ?? 84;
  const rowGap = metrics.rowGap ?? 26;
  const padX = metrics.padX ?? 28;
  const padY = metrics.padY ?? 28;

  const { rawEdges, parentsOf, childrenOf } = collectCausalEdges(items);
  const rankMap = computeTopologicalRanks(items, parentsOf);

  const columns = new Map<number, WorkItem[]>();
  for (const work of items) {
    const col = rankMap.get(work.work_id) ?? 0;
    const list = columns.get(col) ?? [];
    list.push(work);
    columns.set(col, list);
  }
  for (const list of columns.values()) {
    list.sort(compareCausalWorkItems);
  }

  const colKeys = [...columns.keys()].sort((a, b) => a - b);
  const nodes: CausalNodeLayout[] = [];
  let maxRows = 1;

  colKeys.forEach((col, colIdx) => {
    const list = columns.get(col) ?? [];
    maxRows = Math.max(maxRows, list.length);
    list.forEach((item, rowIdx) => {
      const downstream = childrenOf.get(item.work_id)?.size ?? 0;
      nodes.push({
        item,
        col: colIdx,
        row: rowIdx,
        x: padX + colIdx * (nodeW + colGap),
        y: padY + rowIdx * (nodeH + rowGap),
        unblocksCount: Math.max(downstream, (item.dependents ?? []).length),
      });
    });
  });

  const edges = buildPositionedCausalEdges(rawEdges, nodes, nodeW, nodeH);

  return {
    nodes,
    edges,
    width: Math.max(
      680,
      padX * 2 + Math.max(1, colKeys.length) * nodeW + Math.max(0, colKeys.length - 1) * colGap,
    ),
    height: Math.max(340, padY * 2 + maxRows * nodeH + Math.max(0, maxRows - 1) * rowGap),
    columnCount: colKeys.length,
    parentsOf,
    childrenOf,
  };
}

function traverseLineage(
  startId: string,
  adjacency: ReadonlyMap<string, Set<string>>,
  visited: Set<string>,
): void {
  const queue = [startId];
  while (queue.length > 0) {
    const cur = queue.shift();
    if (!cur) continue;
    for (const next of adjacency.get(cur) ?? []) {
      if (!visited.has(next)) {
        visited.add(next);
        queue.push(next);
      }
    }
  }
}

export function computeCausalLineage(
  selectedId: string | null,
  parentsOf: Map<string, Set<string>>,
  childrenOf: Map<string, Set<string>>,
): Set<string> {
  const lineage = new Set<string>();
  if (!selectedId) return lineage;
  lineage.add(selectedId);
  traverseLineage(selectedId, parentsOf, lineage);
  traverseLineage(selectedId, childrenOf, lineage);
  return lineage;
}
