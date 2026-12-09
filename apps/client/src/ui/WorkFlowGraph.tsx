import { Button, EmptyResult, SegmentedControl } from "@openboa/yogurt";
import { TrajectoryGraph, type TrajectoryNode } from "@openboa/yogurt/agent-kit";
import { useMemo, useState } from "react";
import type { AgentItem, ShiftItem, WorkItem } from "../api/types";
import {
  avatarPropsForAgent,
  formatCompactTokens,
  hasBoardOpenElicitation,
  humanActorName,
  humanWorkStatus,
  isInternalPeerReview,
  normalizeAgentId,
} from "../state/format";
import {
  buildCausalTrajectoryLayout,
  type CausalNodeLayout,
  computeCausalLineage,
  deriveAvatarStateForAgent,
} from "../state/graph";

export interface WorkFlowGraphProps {
  items: readonly WorkItem[];
  agents: readonly AgentItem[];
  shifts?: readonly ShiftItem[];
  activePauses?: readonly string[];
  onOpenWork: (workId: string) => void;
}

type TrajectoryViewMode = "graph" | "spine";

interface TrajectoryNodeContext {
  items: readonly WorkItem[];
  agents: readonly AgentItem[];
  shifts: readonly ShiftItem[];
  activePauses: readonly string[];
}

function resolveNodeStatus(
  item: WorkItem,
  agents: readonly AgentItem[],
): { label: string; tone: TrajectoryNode["statusTone"] } {
  if (hasBoardOpenElicitation(item)) {
    return { label: "Needs input", tone: "warning" };
  }
  if (isInternalPeerReview(item, agents)) {
    return { label: "Peer review", tone: "neutral" };
  }
  return humanWorkStatus(item.status);
}

function buildNodeEyebrow(item: WorkItem): string {
  const totalTok = item.execution_stats
    ? item.execution_stats.total_input_tokens + item.execution_stats.total_output_tokens
    : 0;
  const parts: string[] = [`P${item.priority}`];
  if (item.kind === "initiative") parts.push("INITIATIVE");
  if (totalTok > 0) parts.push(formatCompactTokens(totalTok).toUpperCase());
  return parts.join(" · ");
}

function buildTrajectoryNode(node: CausalNodeLayout, ctx: TrajectoryNodeContext): TrajectoryNode {
  const { item, col, row, x, y, unblocksCount } = node;
  const statusInfo = resolveNodeStatus(item, ctx.agents);
  const ownerId = normalizeAgentId(item.assignee_id);
  const ownerName = humanActorName(item.assignee_id, ctx.agents);
  const ownerAvatar = ownerId ? avatarPropsForAgent(ownerId, ctx.agents) : undefined;
  const ownerState = ownerId
    ? deriveAvatarStateForAgent(ownerId, ctx.items, ctx.shifts, ctx.activePauses, ctx.agents)
    : "ready";

  return {
    id: item.work_id,
    title: item.title,
    eyebrow: buildNodeEyebrow(item),
    statusLabel: statusInfo.label,
    statusTone: statusInfo.tone,
    ownerName,
    ...(ownerAvatar?.agent !== undefined ? { ownerAgent: ownerAvatar.agent } : {}),
    ...(ownerAvatar?.color !== undefined ? { ownerColor: ownerAvatar.color } : {}),
    ownerState,
    unblocksCount,
    active: item.status === "in_progress",
    col,
    row,
    x,
    y,
  };
}

export function WorkFlowGraph({
  items,
  agents,
  shifts = [],
  activePauses = [],
  onOpenWork,
}: WorkFlowGraphProps) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [viewMode, setViewMode] = useState<TrajectoryViewMode>("graph");

  const layout = useMemo(() => buildCausalTrajectoryLayout(items), [items]);
  const lineageSet = useMemo(
    () => computeCausalLineage(selectedId, layout.parentsOf, layout.childrenOf),
    [layout.childrenOf, layout.parentsOf, selectedId],
  );

  const trajectoryNodes = useMemo<TrajectoryNode[]>(() => {
    const ctx: TrajectoryNodeContext = { items, agents, shifts, activePauses };
    return layout.nodes.map((node) => buildTrajectoryNode(node, ctx));
  }, [activePauses, agents, items, layout.nodes, shifts]);

  if (items.length === 0) {
    return (
      <div className="sd-p-32">
        <EmptyResult empty="No work items match the current filters." />
      </div>
    );
  }

  return (
    <div className="sd-trajectory-wrap">
      <div className="sd-trajectory-bar">
        <div className="sd-trajectory-meta">
          <span className="sd-coord-cap">
            TRAJECTORY · {layout.nodes.length} NODES · {layout.edges.length} LINKS ·{" "}
            {layout.columnCount} STAGES
          </span>
          <span className="sd-muted-small">
            Solid: Hierarchy · Dashed: Blocker · Dotted: Follow-up
          </span>
        </div>

        <div className="sd-section-actions">
          {selectedId && (
            <Button size="compact" emphasis="quiet" onClick={() => setSelectedId(null)}>
              Clear lineage
            </Button>
          )}
          <SegmentedControl
            label="Trajectory presentation"
            size="compact"
            value={viewMode}
            onValueChange={(next) => {
              if (next === "graph" || next === "spine") {
                setViewMode(next);
              }
            }}
            options={[
              { id: "graph", label: "Graph" },
              { id: "spine", label: "Causal Spine" },
            ]}
          />
        </div>
      </div>

      <TrajectoryGraph
        nodes={trajectoryNodes}
        edges={layout.edges}
        width={layout.width}
        height={layout.height}
        selectedId={selectedId}
        lineageSet={lineageSet}
        viewMode={viewMode}
        onSelectNode={setSelectedId}
        onOpenNode={onOpenWork}
      />
    </div>
  );
}
