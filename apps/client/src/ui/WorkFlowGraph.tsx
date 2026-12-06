import { useMemo, useState } from "react";
import { EmptyResult } from "@openboa/yogurt";
import type { AgentItem, WorkItem } from "../api/types";
import {
  hasBoardOpenElicitation,
  humanActorName,
  humanWorkStatus,
  isInternalPeerReview,
  normalizeAgentId,
} from "../state/format";
import { OpticalAvatarFrame } from "./OpticalAvatarFrame";
import { StatusDot } from "./StatusDot";

export interface WorkFlowGraphProps {
  items: readonly WorkItem[];
  agents: readonly AgentItem[];
  onOpenWork: (workId: string) => void;
}

interface GraphEdge {
  id: string;
  from: string;
  to: string;
  kind: "child" | "blocks";
}

const NODE_W = 248;
const NODE_H = 104;
const COL_GAP = 72;
const ROW_GAP = 24;
const PAD_X = 24;
const PAD_Y = 24;

export function WorkFlowGraph({ items, agents, onOpenWork }: WorkFlowGraphProps) {
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const { nodes, edges, width, height, lineageSet } = useMemo(() => {
    const byId = new Map(items.map((w) => [w.work_id, w]));
    const edgeList: GraphEdge[] = [];
    const seenEdge = new Set<string>();
    const parentsOf = new Map<string, Set<string>>();
    const childrenOf = new Map<string, Set<string>>();

    const addEdge = (from: string, to: string, kind: "child" | "blocks") => {
      if (from === to || !byId.has(from) || !byId.has(to)) return;
      const key = `${from}->${to}:${kind}`;
      if (seenEdge.has(key)) return;
      seenEdge.add(key);
      edgeList.push({ id: key, from, to, kind });
      if (!parentsOf.has(to)) parentsOf.set(to, new Set());
      parentsOf.get(to)!.add(from);
      if (!childrenOf.has(from)) childrenOf.set(from, new Set());
      childrenOf.get(from)!.add(to);
    };

    for (const w of items) {
      if (w.parent_id && byId.has(w.parent_id)) {
        addEdge(w.parent_id, w.work_id, "child");
      }
      for (const b of w.blocked_by ?? []) {
        if (byId.has(b)) addEdge(b, w.work_id, "blocks");
      }
      for (const d of w.dependents ?? []) {
        if (byId.has(d)) addEdge(w.work_id, d, "blocks");
      }
      for (const fu of w.follows_up ?? []) {
        if (byId.has(fu)) addEdge(fu, w.work_id, "blocks");
      }
    }

    // Topological depth rank with cycle protection
    const rankMap = new Map<string, number>();
    const computeRank = (id: string, stack: Set<string>): number => {
      const cached = rankMap.get(id);
      if (cached !== undefined) return cached;
      if (stack.has(id)) return 0;
      stack.add(id);
      let maxParent = -1;
      for (const pid of parentsOf.get(id) ?? []) {
        maxParent = Math.max(maxParent, computeRank(pid, stack));
      }
      stack.delete(id);
      const rank = Math.min(4, maxParent + 1);
      rankMap.set(id, rank);
      return rank;
    };

    for (const w of items) {
      computeRank(w.work_id, new Set());
    }

    // Group into columns
    const columns = new Map<number, WorkItem[]>();
    for (const w of items) {
      const col = rankMap.get(w.work_id) ?? 0;
      const list = columns.get(col) ?? [];
      list.push(w);
      columns.set(col, list);
    }

    // Sort within each column: active/initiatives first, completed last
    for (const list of columns.values()) {
      list.sort((a, b) => {
        const doneA = a.status === "done" || a.status === "cancelled" ? 1 : 0;
        const doneB = b.status === "done" || b.status === "cancelled" ? 1 : 0;
        if (doneA !== doneB) return doneA - doneB;
        return a.priority - b.priority;
      });
    }

    const colKeys = [...columns.keys()].sort((a, b) => a - b);
    const positioned: Array<{ item: WorkItem; x: number; y: number }> = [];
    let maxRows = 1;

    colKeys.forEach((col, colIdx) => {
      const list = columns.get(col) ?? [];
      maxRows = Math.max(maxRows, list.length);
      list.forEach((item, rowIdx) => {
        positioned.push({
          item,
          x: PAD_X + colIdx * (NODE_W + COL_GAP),
          y: PAD_Y + rowIdx * (NODE_H + ROW_GAP),
        });
      });
    });

    const posMap = new Map(positioned.map((p) => [p.item.work_id, p]));
    const resolvedEdges = edgeList
      .map((e) => {
        const a = posMap.get(e.from);
        const b = posMap.get(e.to);
        if (!a || !b) return null;
        return { ...e, ax: a.x + NODE_W, ay: a.y + NODE_H / 2, bx: b.x, by: b.y + NODE_H / 2 };
      })
      .filter((x): x is NonNullable<typeof x> => x !== null);

    // Lineage set when a node is selected (ancestors + descendants + self)
    const lineage = new Set<string>();
    if (selectedId && byId.has(selectedId)) {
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
    }

    return {
      nodes: positioned,
      edges: resolvedEdges,
      width: Math.max(640, PAD_X * 2 + Math.max(1, colKeys.length) * NODE_W + Math.max(0, colKeys.length - 1) * COL_GAP),
      height: Math.max(360, PAD_Y * 2 + maxRows * NODE_H + Math.max(0, maxRows - 1) * ROW_GAP),
      lineageSet: lineage,
    };
  }, [items, selectedId]);

  if (items.length === 0) {
    return (
      <div style={{ padding: 32 }}>
        <EmptyResult empty="No work items match the current filters." />
      </div>
    );
  }

  return (
    <div style={{ padding: "16px 20px 28px", display: "flex", flexDirection: "column", gap: 12 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 10 }}>
        <div style={{ display: "inline-flex", alignItems: "center", gap: 14, flexWrap: "wrap" }}>
          <span className="sd-coord-cap">CAUSAL EXECUTION GRAPH · {nodes.length} NODES · {edges.length} EDGES</span>
          <span className="sd-muted-small">Solid: Initiative hierarchy · Dashed: Blocker / dependency</span>
        </div>
        {selectedId && (
          <button
            type="button"
            className="sd-link-btn"
            onClick={() => setSelectedId(null)}
          >
            Clear lineage highlight
          </button>
        )}
      </div>

      <div className="sd-flow-shell">
        <svg className="sd-org-dotgrid" aria-hidden="true">
          <defs>
            <pattern id="sd-flow-dots" width="24" height="24" patternUnits="userSpaceOnUse">
              <circle cx="12" cy="12" r="1" fill="currentColor" />
            </pattern>
          </defs>
          <rect width="100%" height="100%" fill="url(#sd-flow-dots)" />
        </svg>

        <div className="sd-flow-stage" style={{ inlineSize: width, blockSize: height }}>
          <svg className="sd-flow-svg" width={width} height={height} aria-hidden="true">
            {edges.map((e) => {
              const midX = (e.ax + e.bx) / 2;
              const d = `M ${e.ax} ${e.ay} C ${midX} ${e.ay}, ${midX} ${e.by}, ${e.bx} ${e.by}`;
              const highlighted = selectedId !== null && lineageSet.has(e.from) && lineageSet.has(e.to);
              const dimmed = selectedId !== null && !highlighted;
              return (
                <path
                  key={e.id}
                  d={d}
                  className="sd-flow-edge"
                  data-kind={e.kind}
                  data-highlighted={highlighted ? "true" : "false"}
                  data-dimmed={dimmed ? "true" : "false"}
                />
              );
            })}
          </svg>

          {nodes.map(({ item, x, y }) => {
            const statusInfo = hasBoardOpenElicitation(item)
              ? { label: "Needs input", tone: "warning" as const }
              : isInternalPeerReview(item, agents)
                ? { label: "Peer review", tone: "neutral" as const }
                : humanWorkStatus(item.status);
            const ownerId = normalizeAgentId(item.assignee_id);
            const ownerName = humanActorName(item.assignee_id, agents);
            const isSelected = selectedId === item.work_id;
            const dimmed = selectedId !== null && !lineageSet.has(item.work_id);

            return (
              <div
                key={item.work_id}
                role="button"
                tabIndex={0}
                className="sd-flow-node"
                data-selected={isSelected ? "true" : "false"}
                data-dimmed={dimmed ? "true" : "false"}
                style={{ insetInlineStart: x, insetBlockStart: y, inlineSize: NODE_W, minBlockSize: NODE_H }}
                onClick={() => setSelectedId((prev) => (prev === item.work_id ? null : item.work_id))}
                onDoubleClick={() => onOpenWork(item.work_id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") onOpenWork(item.work_id);
                }}
              >
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                  <StatusDot
                    tone={statusInfo.tone}
                    label={statusInfo.label}
                    pulse={item.status === "in_progress" || statusInfo.tone === "warning"}
                  />
                  <span className="sd-prio-tag" data-p={item.priority}>
                    P{item.priority}
                  </span>
                </div>

                <span
                  style={{
                    fontSize: 13,
                    fontWeight: 540,
                    color: "var(--yg-text)",
                    lineHeight: 1.3,
                    display: "-webkit-box",
                    WebkitLineClamp: 2,
                    WebkitBoxOrient: "vertical",
                    overflow: "hidden",
                  }}
                >
                  {item.title}
                </span>

                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6, marginTop: "auto" }}>
                  <span style={{ display: "inline-flex", alignItems: "center", gap: 6, minWidth: 0 }}>
                    {ownerId && (
                      <OpticalAvatarFrame agentId={ownerId} agents={agents} size={18} frameSize="sm" />
                    )}
                    <span className="sd-muted-small">{ownerName}</span>
                  </span>
                  <button
                    type="button"
                    className="sd-link-btn"
                    style={{ fontSize: 11.5 }}
                    onClick={(e) => {
                      e.stopPropagation();
                      onOpenWork(item.work_id);
                    }}
                  >
                    Open →
                  </button>
                </div>

                {item.status === "in_progress" && (
                  <div className="sd-scan-rail" aria-hidden="true">
                    <span className="sd-scan-rail-bar" />
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}
