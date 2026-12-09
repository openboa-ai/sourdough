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
  const latestFailed =
    latestShift && (latestShift.status === "failed" || latestShift.status === "timed_out");

  if (owned.some((w) => w.status === "blocked") || latestFailed) return "blocked";
  if (owned.some((w) => hasBoardOpenElicitation(w) || w.status === "needs_input")) return "waiting";
  if (owned.some((w) => isBoardEscalatedWork(w, allAgents))) return "waiting";
  if (runningShift || owned.some((w) => w.status === "in_progress")) return "working";
  if (owned.some((w) => isInternalPeerReview(w, allAgents))) return "thinking";
  return "ready";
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

  const linkPeers = (a: string, b: string) => {
    if (!peersByAgent.has(a)) peersByAgent.set(a, new Set());
    if (!peersByAgent.has(b)) peersByAgent.set(b, new Set());
    peersByAgent.get(a)!.add(b);
    peersByAgent.get(b)!.add(a);
  };

  const pushEdge = (edge: Omit<AgentConnectionEdge, "id">) => {
    if (edge.from === edge.to) return;
    if (!activeIds.has(edge.from)) return;
    if (edge.to !== "board" && !activeIds.has(edge.to)) return;
    const id = `${edge.from}->${edge.to}:${edge.kind}:${edge.workId ?? "org"}`;
    if (seen.has(id)) return;
    seen.add(id);
    edges.push({ id, ...edge });
    if (edge.to !== "board") {
      linkPeers(edge.from, edge.to);
    }
  };

  // 1. Authority reporting lines (Executive Lead -> active specialists)
  const ceo = active.find((a) => a.agent_id === "ceo") ?? active[0];
  if (ceo) {
    for (const member of active) {
      if (member.agent_id === ceo.agent_id) continue;
      pushEdge({
        from: ceo.agent_id,
        to: member.agent_id,
        kind: "authority",
        active: runningByAgent.has(member.agent_id) && runningByAgent.has(ceo.agent_id),
        label: "MANDATE",
      });
    }
  }

  // 2. Operational edges derived from Work DAG + Reviews + Elicitations
  for (const w of workItems) {
    const assignee = normalizeAgentId(w.assignee_id);
    const reviewer = normalizeAgentId(w.reviewer_id);
    const isOpen = w.status !== "done" && w.status !== "cancelled";

    // Internal peer review (preserved even if assignee is concurrently working/blocked/waiting)
    if (
      assignee &&
      reviewer &&
      assignee !== reviewer &&
      !isBoardActor(w.reviewer_id) &&
      activeIds.has(assignee) &&
      activeIds.has(reviewer) &&
      w.status === "in_review"
    ) {
      pushEdge({
        from: assignee,
        to: reviewer,
        kind: "peer_review",
        active: true,
        label: "PEER REVIEW",
        workId: w.work_id,
      });
    }

    // Board escalation or open Board elicitation
    if (
      assignee &&
      activeIds.has(assignee) &&
      (isBoardEscalatedWork(w, active) || hasBoardOpenElicitation(w))
    ) {
      pushEdge({
        from: assignee,
        to: "board",
        kind: "escalation",
        active: true,
        label: hasBoardOpenElicitation(w) ? "BOARD INPUT" : "SIGN-OFF",
        workId: w.work_id,
      });
    }

    // Delegation across parent -> child ownership
    if (w.parent_id && assignee) {
      const parent = workById.get(w.parent_id);
      const parentOwner = normalizeAgentId(parent?.assignee_id);
      if (
        parentOwner &&
        parentOwner !== assignee &&
        activeIds.has(parentOwner) &&
        activeIds.has(assignee)
      ) {
        pushEdge({
          from: parentOwner,
          to: assignee,
          kind: "delegation",
          active: isOpen && (w.status === "in_progress" || runningByAgent.has(assignee)),
          label: "DELEGATED",
          workId: w.work_id,
        });
      }
    }

    // Cross-agent blockers (blocked_by / blocks / dependents)
    const addBlockerLink = (upstreamId: string, downstreamId: string, blockerDone: boolean) => {
      const upOwner = normalizeAgentId(workById.get(upstreamId)?.assignee_id);
      const downOwner = normalizeAgentId(workById.get(downstreamId)?.assignee_id);
      if (!upOwner || !downOwner || upOwner === downOwner) return;
      if (!activeIds.has(upOwner) || !activeIds.has(downOwner)) return;
      pushEdge({
        from: upOwner,
        to: downOwner,
        kind: "blocker",
        active: !blockerDone,
        label: blockerDone ? "UNBLOCKED" : "BLOCKS",
        workId: downstreamId,
      });
    };

    for (const blockerId of w.blocked_by ?? []) {
      const blocker = workById.get(blockerId);
      if (blocker) addBlockerLink(blockerId, w.work_id, blocker.status === "done");
    }
    for (const targetId of [...(w.blocks ?? []), ...(w.dependents ?? [])]) {
      if (workById.has(targetId)) addBlockerLink(w.work_id, targetId, w.status === "done");
    }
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

export function deriveWorkRelaySteps(input: {
  work: WorkItem;
  agents: readonly AgentItem[];
  allWork?: readonly WorkItem[];
  shifts?: readonly ShiftItem[];
  activePauses?: readonly string[];
}): RelayStep[] {
  const { work, agents, allWork = [], shifts = [], activePauses = [] } = input;
  const steps: RelayStep[] = [];
  const addedKeys = new Set<string>();
  const workById = new Map(allWork.map((w) => [w.work_id, w]));

  const pushAgentStep = (
    rawActorId: string | null | undefined,
    opts: { caption?: string; edgeLabel?: string; edgeActive?: boolean; tone?: EmployeeStatusTone },
  ) => {
    const norm = normalizeAgentId(rawActorId);
    if (!norm || isBoardActor(rawActorId)) return;
    const key = `agent:${norm}`;
    if (addedKeys.has(key)) return;
    addedKeys.add(key);
    const state = deriveAvatarStateForAgent(
      norm,
      allWork.length > 0 ? allWork : [work],
      shifts,
      activePauses,
      agents,
    );
    steps.push({
      id: key,
      agentId: norm,
      name: humanActorName(norm, agents),
      caption: opts.caption,
      avatarState: state,
      tone:
        opts.tone ??
        (state === "working"
          ? "brand"
          : state === "blocked"
            ? "danger"
            : state === "waiting"
              ? "warning"
              : "neutral"),
      edgeLabel: opts.edgeLabel,
      edgeActive: opts.edgeActive,
    });
  };

  // 1. Upstream collaborator (blocker owner, parent owner, or creator when distinct from assignee)
  const assigneeNorm = normalizeAgentId(work.assignee_id);
  let upstreamActor: string | null = null;
  let upstreamEdge = "HANDOFF";

  for (const bId of work.blocked_by ?? []) {
    const bOwner = normalizeAgentId(workById.get(bId)?.assignee_id);
    if (bOwner && bOwner !== assigneeNorm && !isBoardActor(bOwner)) {
      upstreamActor = bOwner;
      upstreamEdge = "UNBLOCKED";
      break;
    }
  }
  if (!upstreamActor && work.parent_id) {
    const pOwner = normalizeAgentId(workById.get(work.parent_id)?.assignee_id);
    if (pOwner && pOwner !== assigneeNorm && !isBoardActor(pOwner)) {
      upstreamActor = pOwner;
      upstreamEdge = "DELEGATED";
    }
  }
  if (!upstreamActor && work.created_by) {
    const creator = normalizeAgentId(work.created_by);
    if (creator && creator !== assigneeNorm && !isBoardActor(work.created_by)) {
      upstreamActor = creator;
      upstreamEdge = "PROPOSED";
    }
  }

  if (upstreamActor) {
    pushAgentStep(upstreamActor, { caption: "Origin" });
  }

  // 2. Primary Assignee
  const totalTok = work.execution_stats
    ? work.execution_stats.total_input_tokens + work.execution_stats.total_output_tokens
    : 0;
  const tokLabel = totalTok > 0 ? `${formatCompactTokens(totalTok).toUpperCase()} TOK` : null;
  const assigneeCaption =
    work.status === "in_progress"
      ? "Executing"
      : work.status === "blocked"
        ? "Blocked"
        : work.status === "done"
          ? "Shipped"
          : (tokLabel ?? "Owner");

  if (assigneeNorm) {
    pushAgentStep(assigneeNorm, {
      caption: assigneeCaption,
      edgeLabel: steps.length > 0 ? upstreamEdge : undefined,
      edgeActive: work.status === "in_progress" || work.status === "in_review",
      tone:
        work.status === "blocked"
          ? "danger"
          : work.status === "in_progress"
            ? "brand"
            : work.status === "done"
              ? "success"
              : "warning",
    });
  }

  // 3. Reviewer / Escalation Target
  const hasElicit = hasBoardOpenElicitation(work);
  const boardEscalated = isBoardEscalatedWork(work, agents);
  const peerReviewer = normalizeAgentId(work.reviewer_id);
  const reviewEdgeBase = tokLabel ? `REVIEW · ${tokLabel}` : "PEER REVIEW";

  if (peerReviewer && !isBoardActor(work.reviewer_id) && peerReviewer !== assigneeNorm) {
    pushAgentStep(peerReviewer, {
      caption: work.status === "in_review" ? "Reviewing" : "Reviewer",
      edgeLabel: steps.length > 0 ? reviewEdgeBase : undefined,
      edgeActive: work.status === "in_review",
      tone: work.status === "in_review" ? "warning" : "neutral",
    });
  }

  if (boardEscalated || hasElicit || isBoardActor(work.reviewer_id)) {
    const boardEdge = hasElicit
      ? "NEEDS INPUT"
      : tokLabel
        ? `SIGN-OFF · ${tokLabel}`
        : "AWAITING BOARD";
    steps.push({
      id: "board",
      isBoard: true,
      name: "Board",
      caption: hasElicit ? "Input required" : boardEscalated ? "Sign-off" : "Oversight",
      avatarState: "ready",
      tone: hasElicit || boardEscalated ? "warning" : "neutral",
      edgeLabel: steps.length > 0 ? boardEdge : undefined,
      edgeActive: hasElicit || boardEscalated,
    });
  }

  return steps;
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

  const byId = new Map(items.map((w) => [w.work_id, w]));
  const rawEdges: Array<{ id: string; from: string; to: string; kind: CausalEdgeKind }> = [];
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
      if (!parentsOf.has(to)) parentsOf.set(to, new Set());
      parentsOf.get(to)!.add(from);
      if (!childrenOf.has(from)) childrenOf.set(from, new Set());
      childrenOf.get(from)!.add(to);
    }
  };

  for (const w of items) {
    if (w.parent_id && byId.has(w.parent_id)) {
      addEdge(w.parent_id, w.work_id, "child");
    }
    for (const b of w.blocked_by ?? []) {
      if (byId.has(b)) addEdge(b, w.work_id, "blocks");
    }
    for (const d of [...(w.blocks ?? []), ...(w.dependents ?? [])]) {
      if (byId.has(d)) addEdge(w.work_id, d, "blocks");
    }
    for (const fu of w.follows_up ?? []) {
      if (byId.has(fu)) addEdge(fu, w.work_id, "follows_up");
    }
    for (const fb of w.followed_by ?? []) {
      if (byId.has(fb)) addEdge(w.work_id, fb, "follows_up");
    }
    for (const rel of w.relates_to ?? []) {
      if (byId.has(rel) && w.work_id < rel) {
        addEdge(w.work_id, rel, "relates_to", false);
      }
    }
  }

  // Unbounded topological depth rank with cycle protection (no depth-4 ceiling!)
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

  for (const w of items) {
    computeRank(w.work_id, new Set());
  }

  const columns = new Map<number, WorkItem[]>();
  for (const w of items) {
    const col = rankMap.get(w.work_id) ?? 0;
    const list = columns.get(col) ?? [];
    list.push(w);
    columns.set(col, list);
  }

  for (const list of columns.values()) {
    list.sort((a, b) => {
      const doneA = a.status === "done" || a.status === "cancelled" ? 1 : 0;
      const doneB = b.status === "done" || b.status === "cancelled" ? 1 : 0;
      if (doneA !== doneB) return doneA - doneB;
      if (a.kind !== b.kind) return a.kind === "initiative" ? -1 : 1;
      return a.priority - b.priority;
    });
  }

  const colKeys = [...columns.keys()].sort((a, b) => a - b);
  const positioned: CausalNodeLayout[] = [];
  let maxRows = 1;

  colKeys.forEach((col, colIdx) => {
    const list = columns.get(col) ?? [];
    maxRows = Math.max(maxRows, list.length);
    list.forEach((item, rowIdx) => {
      const downstream = childrenOf.get(item.work_id)?.size ?? 0;
      positioned.push({
        item,
        col: colIdx,
        row: rowIdx,
        x: padX + colIdx * (nodeW + colGap),
        y: padY + rowIdx * (nodeH + rowGap),
        unblocksCount: Math.max(downstream, (item.dependents ?? []).length),
      });
    });
  });

  const posMap = new Map(positioned.map((p) => [p.item.work_id, p]));
  const edges: CausalEdge[] = rawEdges
    .map((e) => {
      const a = posMap.get(e.from);
      const b = posMap.get(e.to);
      if (!a || !b) return null;
      return {
        ...e,
        ax: a.x + nodeW,
        ay: a.y + nodeH / 2,
        bx: b.x,
        by: b.y + nodeH / 2,
      };
    })
    .filter((x): x is CausalEdge => x !== null);

  return {
    nodes: positioned,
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

export function computeCausalLineage(
  selectedId: string | null,
  parentsOf: Map<string, Set<string>>,
  childrenOf: Map<string, Set<string>>,
): Set<string> {
  const lineage = new Set<string>();
  if (!selectedId) return lineage;
  lineage.add(selectedId);

  const upQ = [selectedId];
  while (upQ.length > 0) {
    const cur = upQ.shift()!;
    for (const p of parentsOf.get(cur) ?? []) {
      if (!lineage.has(p)) {
        lineage.add(p);
        upQ.push(p);
      }
    }
  }

  const downQ = [selectedId];
  while (downQ.length > 0) {
    const cur = downQ.shift()!;
    for (const c of childrenOf.get(cur) ?? []) {
      if (!lineage.has(c)) {
        lineage.add(c);
        downQ.push(c);
      }
    }
  }

  return lineage;
}
