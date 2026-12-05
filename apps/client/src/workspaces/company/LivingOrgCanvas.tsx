import { useMemo, useState } from "react";
import { AgentAvatar, DisclosureRow, Icon } from "@openboa/yogurt";
import type { AgentItem } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  deriveEmployeeSummary,
  type DerivedEmployeeSummary,
} from "../../state/format";
import { AgentCard } from "../../ui/AgentCard";
import { StatusDot } from "../../ui/StatusDot";

type OrgViewMode = "tree" | "roster";

export function LivingOrgCanvas() {
  const { data, openEmployeeDesk, openDirectCeo } = useCompany();
  const [viewMode, setViewMode] = useState<OrgViewMode>("tree");
  const [hoveredAgentId, setHoveredAgentId] = useState<string | null>(null);

  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const retiredAgents = useMemo(
    () => data.agents.filter((a) => a.status === "retired"),
    [data.agents],
  );
  const activePauses = data.status?.active_pauses ?? [];

  const summaryById = useMemo(() => {
    const map = new Map<string, DerivedEmployeeSummary>();
    for (const agent of activeAgents) {
      map.set(
        agent.agent_id,
        deriveEmployeeSummary({
          agent,
          allAgents: data.agents,
          workItems: data.workItems,
          shifts: data.shifts,
          timers: data.timers,
          activePauses,
        }),
      );
    }
    return map;
  }, [activeAgents, data.agents, data.workItems, data.shifts, data.timers, activePauses]);

  const ceoAgent = useMemo(
    () => activeAgents.find((a) => a.agent_id === "ceo") ?? activeAgents[0] ?? null,
    [activeAgents],
  );

  const specialists = useMemo(
    () =>
      activeAgents
        .filter((a) => a.agent_id !== ceoAgent?.agent_id)
        .sort((a, b) => {
          const sa = summaryById.get(a.agent_id)?.priorityRank ?? 9;
          const sb = summaryById.get(b.agent_id)?.priorityRank ?? 9;
          return sa - sb;
        }),
    [activeAgents, ceoAgent, summaryById],
  );

  // Bidirectional counterpart highlight (works for both bare "ceo" and "agent:ceo")
  const highlightedIds = useMemo(() => {
    const set = new Set<string>();
    if (!hoveredAgentId) return set;
    const hoveredSummary = summaryById.get(hoveredAgentId);
    if (hoveredSummary?.counterpartId) {
      set.add(hoveredSummary.counterpartId);
    }
    for (const [id, sum] of summaryById.entries()) {
      if (sum.counterpartId === hoveredAgentId) {
        set.add(id);
      }
    }
    return set;
  }, [hoveredAgentId, summaryById]);

  const handleExpandTeam = () => {
    openDirectCeo({
      contextLabel: "Expand team",
      initialText: "Hire a new autonomous specialist to cover: ",
      createGoal: true,
    });
  };

  const renderCard = (agent: AgentItem, variant: "executive" | "specialist") => {
    const summary = summaryById.get(agent.agent_id);
    if (!summary) return null;
    return (
      <AgentCard
        key={agent.agent_id}
        agent={agent}
        allAgents={data.agents}
        summary={summary}
        variant={variant}
        highlighted={highlightedIds.has(agent.agent_id)}
        onSelect={() => openEmployeeDesk(agent.agent_id)}
        onHoverChange={(h) => setHoveredAgentId(h ? agent.agent_id : null)}
      />
    );
  };

  const useCompactChips = specialists.length >= 9;

  return (
    <section aria-label="Living organization">
      <div className="sd-section-head">
        <span className="sd-section-title">
          Organization
          <span className="sd-utab-count sd-tabular">{activeAgents.length}</span>
        </span>
        <div className="sd-section-actions">
          <div className="sd-pill-switch" role="group" aria-label="Organization view mode">
            <button
              type="button"
              className="sd-pill-switch-btn"
              data-active={viewMode === "tree" ? "true" : "false"}
              onClick={() => setViewMode("tree")}
            >
              Org Tree
            </button>
            <button
              type="button"
              className="sd-pill-switch-btn"
              data-active={viewMode === "roster" ? "true" : "false"}
              onClick={() => setViewMode("roster")}
            >
              Roster
            </button>
          </div>
          <button type="button" className="sd-mini-btn" onClick={handleExpandTeam}>
            <Icon name="plus" />
            <span>Expand team</span>
          </button>
        </div>
      </div>

      {viewMode === "roster" ? (
        <div className="sd-table-scroll">
          <table className="sd-data-table">
            <thead>
              <tr>
                <th scope="col">Employee</th>
                <th scope="col">Status</th>
                <th scope="col">Current Focus</th>
                <th scope="col">Coordination</th>
              </tr>
            </thead>
            <tbody>
              {activeAgents.map((agent) => {
                const summary = summaryById.get(agent.agent_id);
                if (!summary) return null;
                const avatar = avatarPropsForAgent(agent.agent_id, data.agents);
                return (
                  <tr
                    key={agent.agent_id}
                    data-clickable="true"
                    onClick={() => openEmployeeDesk(agent.agent_id)}
                  >
                    <td>
                      <div className="sd-agent-identity">
                        <AgentAvatar
                          agent={avatar.agent}
                          color={avatar.color}
                          size={28}
                          state={summary.avatarState}
                          label=""
                        />
                        <div className="sd-agent-title-block">
                          <span className="sd-label">{agentDisplayName(agent)}</span>
                          <span className="sd-muted-small">{agentRoleLabel(agent)}</span>
                        </div>
                      </div>
                    </td>
                    <td>
                      <StatusDot tone={summary.statusTone} label={summary.statusLabel} />
                    </td>
                    <td>{summary.focusTitle}</td>
                    <td className="sd-muted-small">{summary.directionLabel ?? "Standing by"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="sd-org-open">
          <div className="sd-org-board-node">
            <Icon name="person" />
            <span>Board Chairman</span>
          </div>

          {ceoAgent && (
            <>
              <div className="sd-org-stem" aria-hidden="true" />
              <div className="sd-org-exec-slot">{renderCard(ceoAgent, "executive")}</div>
            </>
          )}

          {specialists.length > 0 && (
            <div className="sd-org-branch-bar">
              {useCompactChips ? (
                <div className="sd-org-chip-grid">
                  {specialists.map((agent) => {
                    const summary = summaryById.get(agent.agent_id);
                    if (!summary) return null;
                    const avatar = avatarPropsForAgent(agent.agent_id, data.agents);
                    return (
                      <button
                        key={agent.agent_id}
                        type="button"
                        className="sd-org-chip"
                        onClick={() => openEmployeeDesk(agent.agent_id)}
                      >
                        <AgentAvatar
                          agent={avatar.agent}
                          color={avatar.color}
                          size={22}
                          state={summary.avatarState}
                          label=""
                        />
                        <span className="sd-label">{agentDisplayName(agent)}</span>
                        <span className="sd-muted-small">{agentRoleLabel(agent)}</span>
                        <StatusDot tone={summary.statusTone} label={summary.statusLabel} />
                      </button>
                    );
                  })}
                </div>
              ) : (
                <div
                  className="sd-org-grid"
                  data-multi={specialists.length > 1 ? "true" : "false"}
                >
                  {specialists.map((agent) => renderCard(agent, "specialist"))}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {retiredAgents.length > 0 && (
        <div style={{ marginBlockStart: 12 }}>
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
