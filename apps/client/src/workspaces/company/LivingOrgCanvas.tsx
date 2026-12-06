import { useMemo, useState } from "react";
import { DisclosureRow, Icon } from "@openboa/yogurt";
import type { AgentItem } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  agentRoleLabel,
  deriveEmployeeSummary,
  normalizeAgentId,
  type DerivedEmployeeSummary,
} from "../../state/format";
import { AgentCard, type MicroPulseOutcome } from "../../ui/AgentCard";
import { OpticalAvatarFrame } from "../../ui/OpticalAvatarFrame";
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

  const pulsesByAgent = useMemo(() => {
    const map = new Map<string, MicroPulseOutcome[]>();
    for (const sh of data.shifts) {
      const id = normalizeAgentId(sh.agent_id);
      if (!id) continue;
      const list = map.get(id) ?? [];
      if (list.length >= 5) continue;
      const outcome: MicroPulseOutcome =
        sh.status === "running"
          ? "active"
          : sh.status === "failed" || Boolean(sh.error_code)
            ? "fail"
            : "ok";
      list.push(outcome);
      map.set(id, list);
    }
    return map;
  }, [data.shifts]);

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
        recentPulses={pulsesByAgent.get(agent.agent_id) ?? []}
        onSelect={() => openEmployeeDesk(agent.agent_id)}
        onHoverChange={(h) => setHoveredAgentId(h ? agent.agent_id : null)}
      />
    );
  };

  const useCompactChips = specialists.length >= 9;
  const ceoSummary = ceoAgent ? summaryById.get(ceoAgent.agent_id) : undefined;
  const ceoBoardSignalActive =
    ceoSummary?.statusTone === "warning" ||
    ceoSummary?.statusTone === "brand" ||
    hoveredAgentId === ceoAgent?.agent_id;

  return (
    <section aria-label="Living organization">
      <div className="sd-section-head">
        <span className="sd-section-title">
          Organization
          <span className="sd-utab-count sd-tabular">{activeAgents.length}</span>
        </span>
        <div className="sd-section-actions">
          <div className="sd-seg-group" role="tablist" aria-label="Organization view mode">
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === "tree"}
              className="sd-seg-btn"
              onClick={() => setViewMode("tree")}
            >
              Org Tree
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === "roster"}
              className="sd-seg-btn"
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
                return (
                  <tr
                    key={agent.agent_id}
                    data-clickable="true"
                    onClick={() => openEmployeeDesk(agent.agent_id)}
                  >
                    <td>
                      <div className="sd-agent-identity">
                        <OpticalAvatarFrame
                          agentId={agent.agent_id}
                          agents={data.agents}
                          size={26}
                          frameSize="sm"
                          state={summary.avatarState}
                        />
                        <div className="sd-agent-title-block">
                          <span className="sd-label">{agentDisplayName(agent)}</span>
                          <span className="sd-muted-small">{agentRoleLabel(agent)}</span>
                        </div>
                      </div>
                    </td>
                    <td>
                      <StatusDot
                        tone={summary.statusTone}
                        label={summary.statusLabel}
                        pulse={summary.statusTone === "brand"}
                      />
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
        <div className="sd-org-stage">
          {/* Pure SVG dot-matrix precision canvas (inherits theme token via currentColor) */}
          <svg className="sd-org-dotgrid" aria-hidden="true">
            <defs>
              <pattern id="sd-org-dots" width="24" height="24" patternUnits="userSpaceOnUse">
                <circle cx="12" cy="12" r="1" fill="currentColor" />
              </pattern>
            </defs>
            <rect width="100%" height="100%" fill="url(#sd-org-dots)" />
          </svg>
          <span className="sd-org-regmark" data-pos="tl" aria-hidden="true" />
          <span className="sd-org-regmark" data-pos="tr" aria-hidden="true" />
          <span className="sd-org-regmark" data-pos="bl" aria-hidden="true" />
          <span className="sd-org-regmark" data-pos="br" aria-hidden="true" />

          <div className="sd-org-content">
            <div className="sd-org-board-node">
              <Icon name="person" />
              <span>Board Chairman</span>
              <span className="sd-coord-cap" style={{ marginInlineStart: 4 }}>
                GOV-01
              </span>
            </div>

            {ceoAgent && (
              <>
                <div style={{ inlineSize: 2, blockSize: 24, position: "relative" }} aria-hidden="true">
                  <svg viewBox="0 0 2 24" style={{ inlineSize: 2, blockSize: 24, overflow: "visible" }}>
                    <path
                      d="M 1 0 L 1 24"
                      className="sd-bus-path"
                      data-active={ceoBoardSignalActive ? "true" : "false"}
                      data-tone={ceoSummary?.statusTone === "warning" ? "warning" : undefined}
                    />
                    {ceoBoardSignalActive && (
                      <path
                        d="M 1 24 L 1 0"
                        className="sd-bus-pulse"
                        data-tone={ceoSummary?.statusTone === "warning" ? "warning" : undefined}
                      />
                    )}
                  </svg>
                </div>
                <div className="sd-org-exec-slot">{renderCard(ceoAgent, "executive")}</div>
              </>
            )}

            {specialists.length > 0 && (
              <>
                {/* Responsive orthogonal SVG collaboration signal bus */}
                {!useCompactChips && (
                  <div className="sd-org-bus-wrap" aria-hidden="true">
                    <svg
                      className="sd-org-bus-svg"
                      viewBox="0 0 1000 36"
                      preserveAspectRatio="none"
                    >
                      {specialists.map((sp, idx) => {
                        const sum = summaryById.get(sp.agent_id);
                        const x =
                          specialists.length === 1
                            ? 500
                            : ((idx + 0.5) / specialists.length) * 1000;
                        const pathD = `M 500 0 L 500 18 L ${x} 18 L ${x} 36`;
                        const reverseD = `M ${x} 36 L ${x} 18 L 500 18 L 500 0`;
                        const isPeerActive =
                          hoveredAgentId === sp.agent_id ||
                          highlightedIds.has(sp.agent_id) ||
                          sum?.statusTone === "brand" ||
                          sum?.statusTone === "warning" ||
                          Boolean(sum?.counterpartId && ceoAgent && sum.counterpartId === ceoAgent.agent_id);
                        const isWarn = sum?.statusTone === "warning";
                        return (
                          <g key={sp.agent_id}>
                            <path
                              d={pathD}
                              className="sd-bus-path"
                              data-active={isPeerActive ? "true" : "false"}
                              data-tone={isWarn ? "warning" : undefined}
                            />
                            {isPeerActive && (
                              <path
                                d={sum?.counterpartId === ceoAgent?.agent_id ? reverseD : pathD}
                                className="sd-bus-pulse"
                                data-tone={isWarn ? "warning" : undefined}
                              />
                            )}
                          </g>
                        );
                      })}
                    </svg>
                  </div>
                )}

                <div style={{ inlineSize: "100%", maxInlineSize: 920 }}>
                  {useCompactChips ? (
                    <div className="sd-org-chip-grid" style={{ marginTop: 14 }}>
                      {specialists.map((agent) => {
                        const summary = summaryById.get(agent.agent_id);
                        if (!summary) return null;
                        return (
                          <button
                            key={agent.agent_id}
                            type="button"
                            className="sd-org-chip"
                            onClick={() => openEmployeeDesk(agent.agent_id)}
                          >
                            <OpticalAvatarFrame
                              agentId={agent.agent_id}
                              agents={data.agents}
                              size={20}
                              frameSize="sm"
                              state={summary.avatarState}
                            />
                            <span className="sd-label">{agentDisplayName(agent)}</span>
                            <span className="sd-muted-small">{agentRoleLabel(agent)}</span>
                            <StatusDot tone={summary.statusTone} label={summary.statusLabel} />
                          </button>
                        );
                      })}
                    </div>
                  ) : (
                    <div className="sd-org-grid" data-multi="false">
                      {specialists.map((agent) => renderCard(agent, "specialist"))}
                    </div>
                  )}
                </div>
              </>
            )}
          </div>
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
