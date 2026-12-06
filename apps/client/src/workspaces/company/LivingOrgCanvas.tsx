import { useMemo } from "react";
import {
  AgentMesh,
  DisclosureRow,
  Icon,
  type AgentMeshEdge,
  type AgentMeshNode,
} from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  deriveEmployeeSummary,
  humanRuntimeLabel,
} from "../../state/format";
import { deriveAgentConnections } from "../../state/graph";

/**
 * Zone 2 of Desk Home: Live Naked Avatar Ensemble powered directly by Yogurt's SSOT
 * <AgentMesh variant="ensemble" />. Floating sculptural silhouettes directly on the
 * calibrated stage linked by delicate live collaboration arcs.
 */
export function LivingOrgCanvas() {
  const { data, openEmployeeDesk, openDirectCeo, setWorkspace } = useCompany();

  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const retiredAgents = useMemo(
    () => data.agents.filter((a) => a.status === "retired"),
    [data.agents],
  );
  const activePauses = data.status?.active_pauses ?? [];

  const meshNodes = useMemo<AgentMeshNode[]>(() => {
    const ceoId = activeAgents.find((a) => a.agent_id === "ceo")?.agent_id ?? activeAgents[0]?.agent_id;
    const sorted = [...activeAgents].sort((a, b) => {
      if (a.agent_id === ceoId) return -1;
      if (b.agent_id === ceoId) return 1;
      return a.name.localeCompare(b.name);
    });

    return sorted.map((agent) => {
      const summary = deriveEmployeeSummary({
        agent,
        allAgents: data.agents,
        workItems: data.workItems,
        shifts: data.shifts,
        timers: data.timers,
        activePauses,
      });
      const av = avatarPropsForAgent(agent.agent_id, data.agents);
      return {
        id: agent.agent_id,
        name: agentDisplayName(agent),
        role: agentRoleLabel(agent),
        agent: av.agent,
        color: av.color,
        state: summary.avatarState,
        tier: agent.agent_id === ceoId ? "executive" : "specialist",
        statusLabel: summary.statusLabel,
        statusTone: summary.statusTone,
        focusTitle: summary.focusTitle,
        runtimeLabel: humanRuntimeLabel(agent.provider, agent.adapter),
      };
    });
  }, [activeAgents, activePauses, data.agents, data.shifts, data.timers, data.workItems]);

  const meshEdges = useMemo<AgentMeshEdge[]>(() => {
    const graph = deriveAgentConnections(data.agents, data.workItems, data.shifts);
    return graph.edges.map((e) => ({
      id: e.id,
      from: e.from,
      to: e.to,
      kind: e.kind,
      active: e.active,
      label: e.label,
      refId: e.workId,
    }));
  }, [data.agents, data.shifts, data.workItems]);

  const handleExpandTeam = () => {
    openDirectCeo({
      contextLabel: "Expand team",
      initialText: "Hire a new autonomous specialist to cover: ",
      createGoal: true,
    });
  };

  return (
    <section className="sd-ensemble-section" aria-label="Living organization">
      <div className="sd-section-head">
        <span className="sd-coord-cap">
          LIVING ORGANIZATION · {String(activeAgents.length).padStart(2, "0")}
        </span>
        <div className="sd-section-actions">
          <button
            type="button"
            className="sd-link-btn"
            onClick={() => setWorkspace("flow")}
          >
            <span>Open Flow</span>
            <Icon name="next" />
          </button>
          <button type="button" className="sd-link-btn" onClick={handleExpandTeam}>
            <span>+ Expand team</span>
          </button>
        </div>
      </div>

      <AgentMesh
        variant="ensemble"
        label="Living organization ensemble"
        nodes={meshNodes}
        edges={meshEdges}
        onOpenNode={(agentId) => openEmployeeDesk(agentId)}
      />

      {retiredAgents.length > 0 && (
        <div style={{ marginBlockStart: 8 }}>
          <DisclosureRow label={`Retired employees (${retiredAgents.length})`}>
            <div className="sd-org-chip-grid">
              {retiredAgents.map((agent) => (
                <button
                  key={agent.agent_id}
                  type="button"
                  className="sd-org-chip"
                  onClick={() => openEmployeeDesk(agent.agent_id)}
                >
                  <span className="sd-label">{agentDisplayName(agent)}</span>
                  <span className="sd-muted-small">{agentRoleLabel(agent)} · Retired</span>
                </button>
              ))}
            </div>
          </DisclosureRow>
        </div>
      )}
    </section>
  );
}
