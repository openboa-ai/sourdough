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

export function WorkFlowGraph({
  items,
  agents,
  shifts = [],
  activePauses = [],
  onOpenWork,
}: WorkFlowGraphProps) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [viewMode, setViewMode] = useState<"graph" | "spine">("graph");

  const layout = useMemo(() => buildCausalTrajectoryLayout(items), [items]);
  const lineageSet = useMemo(
    () => computeCausalLineage(selectedId, layout.parentsOf, layout.childrenOf),
    [layout.childrenOf, layout.parentsOf, selectedId],
  );

  const trajectoryNodes = useMemo<TrajectoryNode[]>(() => {
    return layout.nodes.map(({ item, col, row, x, y, unblocksCount }) => {
      const statusInfo = hasBoardOpenElicitation(item)
        ? { label: "Needs input", tone: "warning" as const }
        : isInternalPeerReview(item, agents)
          ? { label: "Peer review", tone: "neutral" as const }
          : humanWorkStatus(item.status);
      const ownerId = normalizeAgentId(item.assignee_id);
      const ownerName = humanActorName(item.assignee_id, agents);
      const ownerAvatar = ownerId ? avatarPropsForAgent(ownerId, agents) : undefined;
      const ownerState = ownerId
        ? deriveAvatarStateForAgent(ownerId, items, shifts, activePauses, agents)
        : "ready";

      const totalTok = item.execution_stats
        ? item.execution_stats.total_input_tokens + item.execution_stats.total_output_tokens
        : 0;
      const eyebrowParts = [
        `P${item.priority}`,
        item.kind === "initiative" ? "INITIATIVE" : null,
        totalTok > 0 ? formatCompactTokens(totalTok).toUpperCase() : null,
      ].filter(Boolean);

      return {
        id: item.work_id,
        title: item.title,
        eyebrow: eyebrowParts.join(" · "),
        statusLabel: statusInfo.label,
        statusTone: statusInfo.tone,
        ownerName,
        ownerAgent: ownerAvatar?.agent,
        ownerColor: ownerAvatar?.color,
        ownerState,
        unblocksCount,
        active: item.status === "in_progress",
        col,
        row,
        x,
        y,
      };
    });
  }, [activePauses, agents, items, layout.nodes, shifts]);

  if (items.length === 0) {
    return (
      <div style={{ padding: 32 }}>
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
            onValueChange={(next) => setViewMode(next as "graph" | "spine")}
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
