import { useMemo, useState } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  DisclosureRow,
  EmptyResult,
  Icon,
  Inline,
  Stack,
  Text,
} from "@openboa/yogurt";
import type { AgentItem } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  formatDeliverableChip,
  humanActorName,
  humanCron,
  isBoardEscalatedWork,
  isInternalPeerReview,
} from "../../state/format";

interface LivingOrgCanvasProps {
  runningAgentIds: Set<string>;
  pendingApprovalsCount: number;
  totalExceptions: number;
}

export function LivingOrgCanvas({
  runningAgentIds,
  pendingApprovalsCount,
  totalExceptions,
}: LivingOrgCanvasProps) {
  const { data, openDirectCeo, openEmployeeDesk } = useCompany();
  const [hoveredAgentId, setHoveredAgentId] = useState<string | null>(null);

  const isPaused = (data.status?.active_pauses ?? []).includes("company:all");
  const activePauses = useMemo(
    () => new Set(data.status?.active_pauses ?? []),
    [data.status?.active_pauses],
  );
  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const retiredAgents = useMemo(
    () => data.agents.filter((a) => a.status === "retired"),
    [data.agents],
  );
  const ceoAgent = useMemo(
    () => activeAgents.find((a) => a.agent_id === "ceo") ?? activeAgents[0] ?? null,
    [activeAgents],
  );
  const specialistAgents = useMemo(
    () => activeAgents.filter((a) => a.agent_id !== ceoAgent?.agent_id),
    [activeAgents, ceoAgent],
  );

  const handoffPairs = useMemo(() => {
    const map = new Map<string, { label: string; counterpartId: string | null; active: boolean }>();
    for (const ag of activeAgents) {
      const reviewItem = data.workItems.find(
        (w) => w.assignee_id === ag.agent_id && w.status === "in_review",
      );
      if (reviewItem) {
        map.set(ag.agent_id, {
          label: `Handed off → ${humanActorName(reviewItem.reviewer_id, data.agents)}`,
          counterpartId: reviewItem.reviewer_id?.startsWith("agent:")
            ? reviewItem.reviewer_id.slice(6)
            : null,
          active: true,
        });
        continue;
      }
      const activeItem = data.workItems.find(
        (w) =>
          w.assignee_id === ag.agent_id && (w.status === "in_progress" || w.status === "open"),
      );
      if (activeItem && ag.agent_id !== ceoAgent?.agent_id && ceoAgent) {
        map.set(ag.agent_id, {
          label: `Assigned ← ${agentDisplayName(ceoAgent)}`,
          counterpartId: ceoAgent.agent_id,
          active: false,
        });
      }
    }
    return map;
  }, [activeAgents, data.agents, data.workItems, ceoAgent]);

  const agentHealthMeta = (ag: AgentItem) => {
    const running = runningAgentIds.has(ag.agent_id);
    const agentPaused = isPaused || activePauses.has(`agent:${ag.agent_id}`);
    const latestShift = data.shifts.find((s) => s.agent_id === ag.agent_id);
    const latestFailed =
      !running && (latestShift?.status === "failed" || latestShift?.status === "timed_out");
    const hasBlocked = data.workItems.some(
      (w) => w.assignee_id === ag.agent_id && w.status === "blocked",
    );
    const hasBoardReview = data.workItems.some(
      (w) => w.assignee_id === ag.agent_id && isBoardEscalatedWork(w, data.agents),
    );
    const hasPeerReview = data.workItems.some(
      (w) => w.assignee_id === ag.agent_id && isInternalPeerReview(w, data.agents),
    );
    const presenceState = agentPaused
      ? "paused"
      : latestFailed || hasBlocked
        ? "danger"
        : running
          ? "working"
          : hasBoardReview
            ? "review"
            : "ready";
    const runtimeLabel = agentPaused
      ? "Paused"
      : latestFailed
        ? "Failed"
        : hasBlocked
          ? "Blocked"
          : running
            ? "Working"
            : "Ready";
    const runtimeTone = agentPaused
      ? ("neutral" as const)
      : latestFailed || hasBlocked
        ? ("danger" as const)
        : running
          ? ("brand" as const)
          : ("success" as const);
    return {
      running,
      latestFailed,
      hasBlocked,
      hasBoardReview,
      hasPeerReview,
      presenceState,
      runtimeLabel,
      runtimeTone,
    };
  };

  const renderOrgNode = (ag: AgentItem, tier: "executive" | "specialist", compact = false) => {
    const meta = agentHealthMeta(ag);
    const runningShift = meta.running
      ? data.shifts.find((s) => s.agent_id === ag.agent_id && s.status === "running")
      : undefined;
    const runningWork = runningShift?.work_id
      ? data.workItems.find((w) => w.work_id === runningShift.work_id)
      : undefined;
    const activeWork =
      runningWork ??
      data.workItems.find(
        (w) => w.assignee_id === ag.agent_id && isBoardEscalatedWork(w, data.agents),
      ) ??
      data.workItems.find((w) => w.assignee_id === ag.agent_id && w.status === "blocked") ??
      data.workItems.find((w) => w.assignee_id === ag.agent_id && w.status === "in_review") ??
      data.workItems.find((w) => w.assignee_id === ag.agent_id && w.status === "in_progress") ??
      data.workItems.find((w) => w.assignee_id === ag.agent_id && w.status === "open");
    const nextTimer = data.timers.find((t) => t.agent_id === ag.agent_id);
    const handoff = handoffPairs.get(ag.agent_id);
    const deliverables = (activeWork?.links ?? []).slice(0, 2);

    const isCrossHighlighted =
      hoveredAgentId !== null &&
      hoveredAgentId !== ag.agent_id &&
      (handoff?.counterpartId === hoveredAgentId ||
        handoffPairs.get(hoveredAgentId)?.counterpartId === ag.agent_id);

    const runningLabel = meta.running
      ? runningWork
        ? `Running · ${runningWork.title}`
        : runningShift?.session_scope
          ? `Running · ${runningShift.session_scope}`
          : "Running active shift"
      : null;

    const intentLine =
      runningLabel ??
      (activeWork
        ? activeWork.title
        : nextTimer
          ? `Scheduled · ${humanCron(nextTimer.cron_expr)}`
          : ag.mission);

    return (
      <button
        key={ag.agent_id}
        type="button"
        className="sd-org-node"
        data-tier={tier}
        data-highlighted={isCrossHighlighted ? "true" : "false"}
        onMouseEnter={() => setHoveredAgentId(ag.agent_id)}
        onMouseLeave={() => setHoveredAgentId(null)}
        onFocus={() => setHoveredAgentId(ag.agent_id)}
        onBlur={() => setHoveredAgentId(null)}
        onClick={() => openEmployeeDesk(ag.agent_id)}
      >
        <div className="sd-org-node-head">
          <div className="sd-org-identity">
            <span className="sd-avatar-wrap">
              <AgentAvatar
                {...avatarPropsForAgent(ag.agent_id, data.agents)}
                size={compact ? 28 : 34}
                state={meta.running ? "working" : meta.hasBoardReview ? "waiting" : "ready"}
              />
              <span
                className="sd-presence-dot"
                data-state={meta.presenceState}
                aria-hidden="true"
              />
            </span>
            <Stack gap={2}>
              <Text className="sd-label">{agentDisplayName(ag)}</Text>
              <Text variant="help">
                {agentRoleLabel(
                  ag,
                  tier === "executive" ? "Primary Executive" : "Autonomous Specialist",
                )}
              </Text>
            </Stack>
          </div>
          <Badge tone={meta.runtimeTone} dot={false}>
            {meta.runtimeLabel}
          </Badge>
        </div>

        <Text className="sd-org-intent">{intentLine}</Text>

        {!compact &&
          (meta.hasBoardReview || meta.hasPeerReview || handoff || deliverables.length > 0) && (
            <Inline gap={6} wrap>
              {meta.hasBoardReview && (
                <Badge tone="warning" dot={false}>
                  Awaiting Board approval
                </Badge>
              )}
              {!meta.hasBoardReview && meta.hasPeerReview && (
                <Badge tone="neutral" dot={false}>
                  Peer review
                </Badge>
              )}
              {handoff && (
                <span className="sd-handoff-chip" data-active={handoff.active ? "true" : "false"}>
                  {handoff.label}
                </span>
              )}
              {deliverables.map((link) => (
                <span key={link} className="sd-deliverable-chip" title={link}>
                  <Badge tone="neutral" dot={false}>
                    {formatDeliverableChip(link)}
                  </Badge>
                </span>
              ))}
            </Inline>
          )}
      </button>
    );
  };

  // Exception-first sorting for specialist org tier (Failed/Blocked -> Board review -> Working -> Ready)
  const totalSpecialists = specialistAgents.length;
  const sortedSpecialists = useMemo(() => {
    const score = (ag: AgentItem) => {
      const m = agentHealthMeta(ag);
      if (m.latestFailed || m.hasBlocked) return 0;
      if (m.hasBoardReview) return 1;
      if (m.running) return 2;
      return 3;
    };
    return [...specialistAgents].sort((a, b) => score(a) - score(b));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [specialistAgents, data.workItems, data.shifts, runningAgentIds, activePauses, isPaused]);

  const showGrowthBay = activeAgents.length < 4;
  const visibleSpecialistCards =
    totalSpecialists >= 10 ? sortedSpecialists.slice(0, 4) : sortedSpecialists;
  const gridSlotCount = visibleSpecialistCards.length + (showGrowthBay ? 1 : 0);
  // 2-column specialist grid aligns geometrically with the 55% Living Org split pane and row-1 stems
  const gridCols = gridSlotCount <= 1 ? 1 : 2;

  return (
    <section className="sd-org-column" aria-label="Living organization">
      <div className="sd-section-head">
        <span className="sd-kicker">Living Organization</span>
        <Text variant="help">Click any employee to inspect desk</Text>
      </div>

      <div className="sd-org-canvas">
        <div className="sd-org-tree">
          <div className="sd-org-board-pill">
            <Icon name="person" />
            <span>Board Chairman</span>
          </div>
          <div className="sd-org-stem" aria-hidden="true" />

          {ceoAgent ? (
            renderOrgNode(ceoAgent, "executive", false)
          ) : (
            <EmptyResult empty="No Executive Lead registered yet." />
          )}

          {(sortedSpecialists.length > 0 || showGrowthBay) && (
            <>
              <div className="sd-org-stem" aria-hidden="true" />
              <div className="sd-org-branch-bar" data-cols={String(gridCols)}>
                {totalSpecialists >= 10 && (
                  <div className="sd-org-health-bar">
                    <Text className="sd-label">
                      Autonomous Specialists ({totalSpecialists})
                    </Text>
                    <Inline gap={8}>
                      <Badge tone="brand" dot={false}>
                        {runningAgentIds.size} working
                      </Badge>
                      <Badge tone="warning" dot={false}>
                        {pendingApprovalsCount} decisions
                      </Badge>
                      {totalExceptions > 0 && (
                        <Badge tone="danger" dot={false}>
                          {totalExceptions} exceptions
                        </Badge>
                      )}
                    </Inline>
                  </div>
                )}

                <div className="sd-org-grid" data-cols={String(gridCols)}>
                  {visibleSpecialistCards.map((ag) =>
                    renderOrgNode(ag, "specialist", totalSpecialists >= 5),
                  )}

                  {showGrowthBay && (
                    <button
                      type="button"
                      className="sd-org-growth-bay"
                      onClick={() =>
                        openDirectCeo({
                          contextLabel: "Staffing & Organization",
                          initialText:
                            "Evaluate whether we need a new specialist role to deliver our Charter goals.",
                          createGoal: true,
                        })
                      }
                    >
                      <Inline gap={6} align="center">
                        <Icon name="plus" />
                        <Text className="sd-label">Expand team via Executive Lead</Text>
                      </Inline>
                      <Text variant="help">
                        Hiring and delegation run through your Executive Lead under company policy.
                      </Text>
                    </button>
                  )}
                </div>

                {totalSpecialists >= 10 && (
                  <div className="sd-specialist-chips">
                    {sortedSpecialists.slice(4).map((ag) => {
                      const m = agentHealthMeta(ag);
                      return (
                        <button
                          key={ag.agent_id}
                          type="button"
                          className="sd-specialist-chip"
                          onClick={() => openEmployeeDesk(ag.agent_id)}
                        >
                          <span
                            className="sd-chip-dot"
                            data-state={m.presenceState}
                            aria-hidden="true"
                          />
                          <span>{agentDisplayName(ag)}</span>
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>

      {retiredAgents.length > 0 && (
        <div style={{ marginTop: 12 }}>
          <DisclosureRow label={`Retired Employees Custody Ledger (${retiredAgents.length})`}>
            <Inline gap={6} wrap>
              {retiredAgents.map((ag) => (
                <Button
                  key={ag.agent_id}
                  size="compact"
                  emphasis="quiet"
                  onClick={() => openEmployeeDesk(ag.agent_id)}
                >
                  {agentDisplayName(ag)} (Retired)
                </Button>
              ))}
            </Inline>
          </DisclosureRow>
        </div>
      )}
    </section>
  );
}
