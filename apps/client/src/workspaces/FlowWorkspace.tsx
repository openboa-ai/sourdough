import { useMemo, useState } from "react";
import {
  AgentMesh,
  Button,
  Icon,
  type AgentMeshEdge,
  type AgentMeshNode,
} from "@openboa/yogurt";
import type { FlowTabMode } from "../api/types";
import { useCompany } from "../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  deriveEmployeeSummary,
  resolveAgentModelProfile,
} from "../state/format";
import { deriveAgentConnections } from "../state/graph";
import { AgentGlyph } from "../ui/AgentGlyph";
import { SegmentedTabs } from "../ui/SegmentedTabs";
import { StatusDot } from "../ui/StatusDot";
import { WorkFlowGraph } from "../ui/WorkFlowGraph";

export interface FlowWorkspaceProps {
  initialTab?: FlowTabMode;
}

/**
 * Full-bleed borderless agent & causal-trajectory space built directly on
 * @openboa/yogurt SSOT <AgentMesh /> and <TrajectoryGraph />.
 */
export function FlowWorkspace({ initialTab }: FlowWorkspaceProps) {
  const { data, openEmployeeDesk, openWorkDetail, openDirectCeo } = useCompany();
  const [tab, setTab] = useState<FlowTabMode>(initialTab ?? "mesh");
  const [selectedAgentId, setSelectedAgentId] = useState<string | null>(null);

  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const activePauses = data.status?.active_pauses ?? [];

  const summaryById = useMemo(() => {
    const map = new Map<string, ReturnType<typeof deriveEmployeeSummary>>();
    for (const ag of activeAgents) {
      map.set(
        ag.agent_id,
        deriveEmployeeSummary({
          agent: ag,
          allAgents: data.agents,
          workItems: data.workItems,
          shifts: data.shifts,
          timers: data.timers,
          activePauses,
        }),
      );
    }
    return map;
  }, [activeAgents, activePauses, data.agents, data.shifts, data.timers, data.workItems]);

  const connectionGraph = useMemo(
    () => deriveAgentConnections(data.agents, data.workItems, data.shifts),
    [data.agents, data.shifts, data.workItems],
  );

  const meshNodes = useMemo<AgentMeshNode[]>(() => {
    const ceoId =
      activeAgents.find((a) => a.agent_id === "ceo")?.agent_id ?? activeAgents[0]?.agent_id;

    const nodes: AgentMeshNode[] = [
      {
        id: "board",
        name: "Board Chairman",
        role: "Governance · Sign-Off",
        tier: "board",
        isBoard: true,
      },
    ];

    const sorted = [...activeAgents].sort((a, b) => {
      if (a.agent_id === ceoId) return -1;
      if (b.agent_id === ceoId) return 1;
      return a.name.localeCompare(b.name);
    });

    for (const ag of sorted) {
      const sum = summaryById.get(ag.agent_id);
      const model = resolveAgentModelProfile(ag, data.usageRecords);
      const av = avatarPropsForAgent(ag.agent_id, data.agents);
      nodes.push({
        id: ag.agent_id,
        name: agentDisplayName(ag),
        role: agentRoleLabel(ag),
        modelLabel: model.displayLabel,
        agent: av.agent,
        color: av.color,
        state: sum?.avatarState ?? "ready",
        tier: ag.agent_id === ceoId ? "executive" : "specialist",
        statusLabel: sum?.statusLabel ?? "Ready",
        statusTone: sum?.statusTone ?? "neutral",
        focusTitle: sum?.focusTitle,
        runtimeLabel: `${model.fullLabel}${model.billingMode === "subscription" ? " · SUB" : ""}`,
      });
    }

    return nodes;
  }, [activeAgents, data.agents, data.usageRecords, summaryById]);

  const meshEdges = useMemo<AgentMeshEdge[]>(
    () =>
      connectionGraph.edges.map((e) => ({
        id: e.id,
        from: e.from,
        to: e.to,
        kind: e.kind,
        active: e.active,
        label: e.label,
        refId: e.workId,
      })),
    [connectionGraph.edges],
  );

  const activeFilaments = meshEdges.filter((e) => e.active).length;

  return (
    <div className="sd-flow-workspace">
      <div className="sd-flow-header">
        <div className="sd-flow-header-copy">
          <h1 className="sd-page-headline">Flow</h1>
          <span className="sd-coord-cap">
            {String(activeAgents.length).padStart(2, "0")} AGENTS · {String(activeFilaments).padStart(2, "0")} ACTIVE FILAMENTS · {String(data.workItems.length).padStart(2, "0")} WORK ITEMS
          </span>
        </div>

        <SegmentedTabs
          label="Flow view mode"
          value={tab}
          onChange={setTab}
          options={[
            { value: "mesh", label: "Agent Mesh", count: activeAgents.length },
            { value: "dag", label: "Work DAG", count: data.workItems.length },
          ]}
        />
      </div>

      {tab === "mesh" ? (
        <AgentMesh
          variant="canvas"
          label="Organization agent mesh"
          nodes={meshNodes}
          edges={meshEdges}
          selectedId={selectedAgentId}
          onSelectNode={setSelectedAgentId}
          onOpenNode={(agentId) => {
            if (agentId !== "board") openEmployeeDesk(agentId);
          }}
          renderPeek={(node) => {
            if (node.isBoard) {
              return (
                <div className="sd-peek-row">
                  <div className="sd-peek-identity">
                    <AgentGlyph isBoard size={36} />
                    <div>
                      <div className="sd-label">{node.name}</div>
                      <div className="sd-muted-small">
                        Final sign-off &amp; charter authority across {activeAgents.length} autonomous employees.
                      </div>
                    </div>
                  </div>
                  <Button size="compact" emphasis="filled" tone="brand" onClick={() => openDirectCeo()}>
                    Direct Executive Lead
                  </Button>
                </div>
              );
            }
            const sum = summaryById.get(node.id);
            const peers = [...(connectionGraph.peersByAgent.get(node.id) ?? [])]
              .map((pid) => activeAgents.find((a) => a.agent_id === pid))
              .filter((x): x is NonNullable<typeof x> => Boolean(x));

            return (
              <div className="sd-peek-row">
                <div className="sd-peek-identity">
                  <AgentGlyph
                    agentId={node.id}
                    agents={data.agents}
                    state={sum?.avatarState ?? "ready"}
                    size={42}
                  />
                  <div className="sd-peek-meta">
                    <div className="sd-peek-title-line">
                      <span className="sd-label">{node.name}</span>
                      {node.runtimeLabel && <span className="sd-runtime-chip">{node.runtimeLabel}</span>}
                      <StatusDot
                        tone={sum?.statusTone ?? "neutral"}
                        label={sum?.statusLabel ?? "Ready"}
                        pulse={sum?.statusTone === "brand"}
                      />
                    </div>
                    <span className="sd-muted-small">
                      {sum?.focusTitle ?? node.role}
                    </span>
                    {peers.length > 0 && (
                      <span className="sd-coord-cap">
                        LINKED WITH {peers.map((p) => agentDisplayName(p).toUpperCase()).join(" · ")}
                      </span>
                    )}
                  </div>
                </div>

                <div className="sd-section-actions">
                  {sum?.focusWork && (
                    <Button
                      size="compact"
                      emphasis="soft"
                      onClick={() => openWorkDetail(sum.focusWork!.work_id)}
                    >
                      Inspect work
                    </Button>
                  )}
                  <Button
                    size="compact"
                    emphasis="filled"
                    tone="brand"
                    onClick={() => openEmployeeDesk(node.id)}
                  >
                    <span>Open Desk</span>
                    <Icon name="next" />
                  </Button>
                </div>
              </div>
            );
          }}
        />
      ) : (
        <WorkFlowGraph
          items={data.workItems}
          agents={data.agents}
          shifts={data.shifts}
          activePauses={activePauses}
          onOpenWork={openWorkDetail}
        />
      )}
    </div>
  );
}
