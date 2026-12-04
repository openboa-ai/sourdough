import { useMemo, useState, type FormEvent } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  ButtonGroup,
  DisclosureRow,
  EmptyResult,
  Heading,
  Icon,
  Inline,
  SegmentedControl,
  Stack,
  Text,
  TextField,
} from "@openboa/yogurt";
import { IconButton } from "@openboa/yogurt/icon-button";
import type { AgentItem, MessageItem, WorkItem } from "../api/types";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  activeAgentsOnly,
  avatarForAgent,
  cleanBriefingCopy,
  extractRepoPaths,
  formatMinorAmount,
  formatNsTime,
  formatRelativeMs,
  formatRelativeNs,
  formatTokenCount,
  humanActorName,
  humanCron,
  isBoardActor,
  isBoardEscalatedWork,
  isInternalPeerReview,
} from "../state/format";

type ActivityFilter = "all" | "milestones" | "handoffs" | "finance";

interface MilestoneRow {
  id: string;
  category: "milestones" | "handoffs" | "finance";
  actorId: string | null;
  text: string;
  timeLabel: string;
  sortKey: number;
  tone: "success" | "brand" | "warning" | "neutral";
}

export function CompanyWorkspace() {
  const {
    client,
    data,
    lastVisitAt,
    digestDismissed,
    dismissDigest,
    openDirectCeo,
    openEmployeeDesk,
    openRepoFile,
    setWorkspace,
    refreshAll,
    pushToast,
  } = useCompany();

  const [hoveredAgentId, setHoveredAgentId] = useState<string | null>(null);
  const [activityFilter, setActivityFilter] = useState<ActivityFilter>("all");
  const [inlineDrafts, setInlineDrafts] = useState<Record<string, string>>({});
  const [sendingCardId, setSendingCardId] = useState<string | null>(null);
  const [busyDecisionId, setBusyDecisionId] = useState<string | null>(null);
  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);

  const isPaused = (data.status?.active_pauses ?? []).includes("company:all");
  const activePauses = useMemo(
    () => new Set(data.status?.active_pauses ?? []),
    [data.status?.active_pauses],
  );
  const runningAgentIds = useMemo(
    () => new Set(data.shifts.filter((s) => s.status === "running").map((s) => s.agent_id)),
    [data.shifts],
  );
  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);

  const ceoAgent = useMemo(
    () => activeAgents.find((a) => a.agent_id === "ceo") ?? activeAgents[0] ?? null,
    [activeAgents],
  );
  const specialistAgents = useMemo(
    () => activeAgents.filter((a) => a.agent_id !== ceoAgent?.agent_id),
    [activeAgents, ceoAgent],
  );

  const pendingApprovals = useMemo(
    () => data.workItems.filter((w) => isBoardEscalatedWork(w, data.agents)),
    [data.workItems, data.agents],
  );
  const unknownOutbox = useMemo(
    () => data.outbox.filter((o) => o.state === "outcome_unknown"),
    [data.outbox],
  );

  // Extract CEO briefings + follow-up Board directives from #general
  const generalChannel = useMemo(
    () => data.channels.find((c) => c.name === "general") ?? data.channels[0] ?? null,
    [data.channels],
  );

  const briefingCards = useMemo(() => {
    const msgs: MessageItem[] = generalChannel
      ? data.channelMessages[generalChannel.channel_id] ?? []
      : [];
    const cards: Array<{
      id: string;
      briefing: MessageItem;
      replies: MessageItem[];
      artifacts: string[];
    }> = [];

    for (const msg of msgs) {
      if (!isBoardActor(msg.sender_id)) {
        cards.push({
          id: `msg-${msg.message_id}`,
          briefing: msg,
          replies: [],
          artifacts: extractRepoPaths(msg.body),
        });
      } else if (cards.length > 0) {
        cards[cards.length - 1].replies.push(msg);
      }
    }
    return cards.reverse().slice(0, 4);
  }, [generalChannel, data.channelMessages]);

  // Determine handoff links between employees (for hover cross-highlighting)
  const handoffPairs = useMemo(() => {
    const map = new Map<string, { label: string; counterpartId: string | null; active: boolean }>();
    for (const ag of data.agents) {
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
        (w) => w.assignee_id === ag.agent_id && (w.status === "in_progress" || w.status === "open"),
      );
      if (activeItem && ag.agent_id !== ceoAgent?.agent_id && ceoAgent) {
        map.set(ag.agent_id, {
          label: `Assigned ← ${ceoAgent.display_name}`,
          counterpartId: ceoAgent.agent_id,
          active: false,
        });
      }
    }
    return map;
  }, [data.agents, data.workItems, ceoAgent]);

  // 3-Tier Anti-Noise Activity Milestones
  const milestones = useMemo<MilestoneRow[]>(() => {
    const rows: MilestoneRow[] = [];

    for (const tx of data.transactions.slice(0, 6)) {
      rows.push({
        id: `tx-${tx.tx_id}`,
        category: "finance",
        actorId: tx.actor_id.startsWith("agent:") ? tx.actor_id.slice(6) : null,
        text: `${humanActorName(tx.actor_id, data.agents)} recorded "${tx.description}"`,
        timeLabel: formatRelativeNs(tx.posted_at_ns ?? tx.created_at_ns),
        sortKey: tx.posted_at_ns ?? tx.created_at_ns ?? 0,
        tone: "success",
      });
    }

    for (const sh of data.shifts.slice(0, 8)) {
      const usage = data.usageRecords.find((u) => u.shift_id === sh.shift_id);
      const tokenSuffix = usage
        ? ` · ${formatTokenCount(usage.input_tokens + usage.output_tokens)} tok`
        : "";
      rows.push({
        id: `sh-${sh.shift_id}`,
        category: "milestones",
        actorId: sh.agent_id,
        text:
          sh.status === "running"
            ? `${humanActorName(sh.agent_id, data.agents)} is running an active Shift`
            : `${humanActorName(sh.agent_id, data.agents)} completed Shift${tokenSuffix}`,
        timeLabel: formatRelativeNs(sh.finished_at_ns ?? sh.started_at_ns),
        sortKey: sh.finished_at_ns ?? sh.started_at_ns,
        tone: sh.status === "running" ? "brand" : sh.status === "succeeded" ? "success" : "warning",
      });
    }

    for (const item of data.workItems.filter((w) => w.status === "in_review")) {
      rows.push({
        id: `ho-${item.work_id}`,
        category: "handoffs",
        actorId: item.assignee_id,
        text: `${humanActorName(item.assignee_id, data.agents)} handed off "${item.title}" for Board approval`,
        timeLabel: "Awaiting review",
        sortKey: Date.now() * 1_000_000,
        tone: "warning",
      });
    }

    for (const ev of data.pulseEvents.slice(0, 8)) {
      rows.push({
        id: `ev-${ev.event_id}`,
        category: ev.event_type.includes("ledger") ? "finance" : "milestones",
        actorId: ev.actor_id?.startsWith("agent:") ? ev.actor_id.slice(6) : null,
        text: `${humanActorName(ev.actor_id, data.agents)} · ${ev.event_type.replace(/[._]/g, " ")}`,
        timeLabel: ev.occurred_at_ns ? formatNsTime(ev.occurred_at_ns) : "Just now",
        sortKey: ev.occurred_at_ns ?? Date.now() * 1_000_000,
        tone: "neutral",
      });
    }

    return rows.sort((a, b) => b.sortKey - a.sortKey);
  }, [data.transactions, data.shifts, data.usageRecords, data.workItems, data.pulseEvents, data.agents]);

  const filteredMilestones = useMemo(
    () =>
      activityFilter === "all"
        ? milestones.slice(0, 8)
        : milestones.filter((m) => m.category === activityFilter).slice(0, 8),
    [milestones, activityFilter],
  );

  const handleWorkDecision = async (item: WorkItem, nextStatus: "done" | "open") => {
    if (!client) return;
    setBusyDecisionId(item.work_id);
    try {
      if (nextStatus === "done") {
        const { publishedBranch } = await approveWorkProposal(client, item);
        pushToast(
          publishedBranch
            ? `Published ${publishedBranch} and approved "${item.title}".`
            : `Approved "${item.title}".`,
        );
      } else {
        await client.callAction("work.update", {
          work_id: item.work_id,
          expected_version: item.version,
          status: nextStatus,
        });
        pushToast(`Requested changes on "${item.title}".`);
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update approval.");
    } finally {
      setBusyDecisionId(null);
    }
  };

  const handleReconcileOutbox = async (connectorId: string, idempotencyKey: string) => {
    if (!client) return;
    const conn = data.connectors.find((c) => c.connector_id === connectorId);
    if (!conn) return;
    setReconcilingKey(idempotencyKey);
    try {
      const res = await client.reconcileConnector(conn.name, idempotencyKey);
      pushToast(`Reconciled ${conn.name}: ${res.outcome.replace(/_/g, " ")}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Reconciliation failed.");
    } finally {
      setReconcilingKey(null);
    }
  };

  const handleInlineDirective = async (e: FormEvent, cardId: string, contextHeadline: string) => {
    e.preventDefault();
    const text = (inlineDrafts[cardId] ?? "").trim();
    if (!client || !text) return;
    setSendingCardId(cardId);
    try {
      const targetId = ceoAgent?.agent_id ?? "ceo";
      await client.steerAgent(targetId, "follow_up", `Re: ${contextHeadline.slice(0, 60)} — ${text}`);
      setInlineDrafts((prev) => ({ ...prev, [cardId]: "" }));
      pushToast(`Sent follow-up directive to ${ceoAgent?.display_name ?? "Executive Lead"}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not send directive.");
    } finally {
      setSendingCardId(null);
    }
  };

  const renderOrgNode = (ag: AgentItem, tier: "executive" | "specialist", compact = false) => {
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
    const activeWork =
      data.workItems.find((w) => w.assignee_id === ag.agent_id && isBoardEscalatedWork(w, data.agents)) ??
      data.workItems.find((w) => w.assignee_id === ag.agent_id && w.status === "blocked") ??
      data.workItems.find((w) => w.assignee_id === ag.agent_id && w.status === "in_review") ??
      data.workItems.find((w) => w.assignee_id === ag.agent_id && w.status === "in_progress") ??
      data.workItems.find((w) => w.assignee_id === ag.agent_id && w.status === "open");
    const nextTimer = data.timers.find((t) => t.agent_id === ag.agent_id);
    const handoff = handoffPairs.get(ag.agent_id);
    const agentFiles = data.repoFiles
      .filter((f) => f.kind === "file" && f.path.startsWith(`agents/${ag.agent_id}/`))
      .slice(0, 2);

    const presenceState = agentPaused
      ? "paused"
      : latestFailed || hasBlocked
        ? "review"
        : running
          ? "working"
          : hasBoardReview
            ? "review"
            : "ready";
    const statusLabel = agentPaused
      ? "Paused"
      : latestFailed
        ? "Failed"
        : hasBlocked
          ? "Blocked"
          : running
            ? "Working"
            : hasBoardReview
              ? "Awaiting review"
              : hasPeerReview
                ? "Peer review"
                : "Ready";
    const statusTone = agentPaused
      ? "neutral"
      : latestFailed || hasBlocked
        ? "danger"
        : running
          ? "brand"
          : hasBoardReview
            ? "warning"
            : hasPeerReview
              ? "neutral"
              : "success";
    const hasReview = hasBoardReview;

    const isCrossHighlighted =
      hoveredAgentId !== null &&
      hoveredAgentId !== ag.agent_id &&
      (handoff?.counterpartId === hoveredAgentId ||
        handoffPairs.get(hoveredAgentId)?.counterpartId === ag.agent_id);

    const intentLine = activeWork
      ? activeWork.title
      : nextTimer
        ? `Scheduled · ${humanCron(nextTimer.cron_expr)}`
        : ag.mission;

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
                agent={avatarForAgent(ag.agent_id)}
                size={compact ? 28 : 34}
                state={running ? "working" : hasReview ? "waiting" : "ready"}
              />
              <span className="sd-presence-dot" data-state={presenceState} aria-hidden="true" />
            </span>
            <Stack gap={2}>
              <Text className="sd-label">{ag.display_name}</Text>
              <Text variant="help">
                {tier === "executive" ? "Primary Executive" : "Autonomous Specialist"}
              </Text>
            </Stack>
          </div>
          <Badge tone={statusTone} dot={false}>
            {statusLabel}
          </Badge>
        </div>

        <Text className="sd-org-intent">{intentLine}</Text>

        {!compact && (handoff || agentFiles.length > 0) && (
          <Inline gap={6} wrap>
            {handoff && (
              <span className="sd-handoff-chip" data-active={handoff.active ? "true" : "false"}>
                {handoff.label}
              </span>
            )}
            {agentFiles.map((f) => (
              <Badge key={f.path} tone="neutral" dot={false}>
                {f.path.split("/").pop()}
              </Badge>
            ))}
          </Inline>
        )}
      </button>
    );
  };

  // 3-tier semantic density scaling for specialist org tier
  const totalSpecialists = specialistAgents.length;
  const sortedSpecialists = useMemo(() => {
    const score = (ag: AgentItem) => {
      if (data.workItems.some((w) => w.assignee_id === ag.agent_id && w.status === "in_review"))
        return 0;
      if (runningAgentIds.has(ag.agent_id)) return 1;
      return 2;
    };
    return [...specialistAgents].sort((a, b) => score(a) - score(b));
  }, [specialistAgents, data.workItems, runningAgentIds]);

  const showDigest =
    !digestDismissed &&
    (pendingApprovals.length > 0 || unknownOutbox.length > 0 || milestones.length > 0);

  return (
    <div className="sd-stage-inner">
      {showDigest && (
        <div className="sd-digest-bar" role="region" aria-label="Since last visit">
          <div className="sd-digest-items">
            <Badge tone="neutral" dot={false}>
              Since {lastVisitAt ? formatRelativeMs(lastVisitAt) : "startup"}
            </Badge>
            <Text variant="help">
              {pendingApprovals.length + unknownOutbox.length > 0
                ? `${pendingApprovals.length + unknownOutbox.length} ${
                    pendingApprovals.length + unknownOutbox.length === 1 ? "decision" : "decisions"
                  } awaiting you`
                : "All approvals clear"}
            </Text>
            <span className="sd-verdict-sep" aria-hidden="true">·</span>
            <Text variant="help">
              {data.shifts.length} {data.shifts.length === 1 ? "shift" : "shifts"} recorded
            </Text>
            <span className="sd-verdict-sep" aria-hidden="true">·</span>
            <Text variant="help">
              {data.usageSummary
                ? `AI spend ${formatMinorAmount(data.usageSummary.total_api_cost_minor, "USD", 6)}`
                : "Ledger ready"}
            </Text>
          </div>
          <IconButton
            icon="close"
            size="compact"
            emphasis="quiet"
            label="Dismiss digest"
            onClick={dismissDigest}
          />
        </div>
      )}

      <div className="sd-company-split">
        {/* ── LEFT PANE (55%): Living Org & Workflow Hierarchy ── */}
        <section aria-label="Living organization">
          <div className="sd-section-head">
            <span className="sd-kicker">Living Organization</span>
            <Text variant="help">Click any employee to inspect</Text>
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

              {(sortedSpecialists.length > 0 || data.agents.length < 4) && (
                <>
                  <div className="sd-org-stem" aria-hidden="true" />
                  <div className="sd-org-branch-bar">
                    {totalSpecialists >= 10 && (
                      <div className="sd-org-health-bar">
                        <Text className="sd-label">Specialist Teams ({totalSpecialists})</Text>
                        <Inline gap={8}>
                          <Badge tone="brand" dot={false}>
                            {runningAgentIds.size} working
                          </Badge>
                          <Badge tone="warning" dot={false}>
                            {pendingApprovals.length} in review
                          </Badge>
                        </Inline>
                      </div>
                    )}

                    <div className="sd-org-grid">
                      {(totalSpecialists >= 10
                        ? sortedSpecialists.slice(0, 4)
                        : sortedSpecialists
                      ).map((ag) => renderOrgNode(ag, "specialist", totalSpecialists >= 5))}

                      {data.agents.length < 4 && (
                        <button
                          type="button"
                          className="sd-org-growth-bay"
                          onClick={() =>
                            openDirectCeo({
                              contextLabel: "Staffing & Organization",
                              initialText:
                                "Evaluate whether we need a new specialist role to deliver our Charter goals.",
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
                      <Inline gap={6} wrap style={{ marginTop: 12 }}>
                        {sortedSpecialists.slice(4).map((ag) => (
                          <Button
                            key={ag.agent_id}
                            size="compact"
                            emphasis="soft"
                            onClick={() => openEmployeeDesk(ag.agent_id)}
                          >
                            {ag.display_name}
                          </Button>
                        ))}
                      </Inline>
                    )}
                  </div>
                </>
              )}
            </div>
          </div>
        </section>

        {/* ── RIGHT PANE (45%): Integrated Decisions, CEO Briefings & Activity Milestones ── */}
        <section aria-label="Executive briefings and decisions" className="sd-feed-stack">
          {/* 1. Pinned Decisions (Needs Approval / Unknown Outbox) */}
          {(pendingApprovals.length > 0 || unknownOutbox.length > 0) && (
            <Stack gap={12}>
              <div className="sd-section-head">
                <span className="sd-kicker">
                  Needs Your Decision ({pendingApprovals.length + unknownOutbox.length})
                </span>
                <Button size="compact" emphasis="quiet" onClick={() => setWorkspace("briefings")}>
                  Open inbox
                </Button>
              </div>

              {pendingApprovals.map((item) => {
                const paths = extractRepoPaths(`${item.title} ${item.description ?? ""}`);
                const proposer = humanActorName(item.assignee_id, data.agents);
                return (
                  <article key={item.work_id} className="sd-decision-panel yg-decision-card">
                    <Inline justify="between" align="center" gap={8}>
                      <Badge tone="warning" dot={false}>
                        Needs approval
                      </Badge>
                      <Text variant="help">Proposed by {proposer}</Text>
                    </Inline>
                    <Heading level={4}>{item.title}</Heading>
                    {item.description && <Text variant="help">{item.description}</Text>}
                    <dl className="sd-impact-dl">
                      <dt>What changes</dt>
                      <dd>Marks this deliverable approved and clears it for company execution.</dd>
                      <dt>Stays untouched</dt>
                      <dd>Company Charter, policies, and unrelated employee work continue as-is.</dd>
                    </dl>
                    {paths.length > 0 && (
                      <div className="sd-artifact-chips">
                        {paths.map((p) => (
                          <Button
                            key={p}
                            size="compact"
                            emphasis="soft"
                            onClick={() => openRepoFile(p)}
                          >
                            <Icon name="folder" /> {p}
                          </Button>
                        ))}
                      </div>
                    )}
                    <ButtonGroup label="Decision actions" justify="end">
                      <Button
                        size="compact"
                        emphasis="quiet"
                        onClick={() =>
                          openDirectCeo({
                            contextLabel: `Approval: ${item.title}`,
                            initialText: "Before I sign off, walk me through the trade-offs on this deliverable.",
                          })
                        }
                      >
                        Discuss with CEO
                      </Button>
                      <Button
                        size="compact"
                        emphasis="soft"
                        disabled={busyDecisionId === item.work_id}
                        onClick={() => void handleWorkDecision(item, "open")}
                      >
                        Request changes
                      </Button>
                      <Button
                        size="compact"
                        emphasis="filled"
                        tone="brand"
                        pending={busyDecisionId === item.work_id}
                        onClick={() => void handleWorkDecision(item, "done")}
                      >
                        Approve
                      </Button>
                    </ButtonGroup>
                    <DisclosureRow label="Technical details">
                      <dl className="sd-impact-dl">
                        <dt>Work ID</dt>
                        <dd className="sd-tabular">{item.work_id}</dd>
                        <dt>Version</dt>
                        <dd className="sd-tabular">v{item.version}</dd>
                      </dl>
                    </DisclosureRow>
                  </article>
                );
              })}

              {unknownOutbox.map((ob) => {
                const conn = data.connectors.find((c) => c.connector_id === ob.connector_id);
                return (
                  <article key={ob.outbox_id} className="sd-decision-panel yg-decision-card">
                    <Inline justify="between" align="center" gap={8}>
                      <Badge tone="danger" dot={false}>
                        Reconciliation needed
                      </Badge>
                      <Text variant="help">{conn?.name ?? ob.connector_id}</Text>
                    </Inline>
                    <Heading level={4}>{ob.action_name}</Heading>
                    <Text variant="help">
                      The external service did not confirm whether this action completed. Reconciling checks the original request safely without running it twice.
                    </Text>
                    <ButtonGroup label="Outbox actions" justify="end">
                      <Button
                        size="compact"
                        emphasis="filled"
                        tone="brand"
                        pending={reconcilingKey === ob.idempotency_key}
                        onClick={() =>
                          void handleReconcileOutbox(ob.connector_id, ob.idempotency_key)
                        }
                      >
                        Reconcile status
                      </Button>
                    </ButtonGroup>
                    <DisclosureRow label="Technical details">
                      <dl className="sd-impact-dl">
                        <dt>Outbox ID</dt>
                        <dd className="sd-tabular">{ob.outbox_id}</dd>
                        <dt>Idempotency key</dt>
                        <dd className="sd-tabular">{ob.idempotency_key}</dd>
                      </dl>
                    </DisclosureRow>
                  </article>
                );
              })}
            </Stack>
          )}

          {/* 2. Executive Briefings (Structured Async Feed, Not Chat Bubbles) */}
          <Stack gap={12}>
            <div className="sd-section-head">
              <span className="sd-kicker">Executive Briefings</span>
              <Button size="compact" emphasis="quiet" onClick={() => setWorkspace("briefings")}>
                All briefings
              </Button>
            </div>

            {briefingCards.length === 0 ? (
              <div className="sd-briefing-card">
                <EmptyResult empty="No executive briefings posted yet. Issue a directive to kick off work." />
              </div>
            ) : (
              briefingCards.map((card) => {
                const senderName = humanActorName(card.briefing.sender_id, data.agents);
                const senderId = card.briefing.sender_id.startsWith("agent:")
                  ? card.briefing.sender_id.slice(6)
                  : "ceo";
                const cleanText = cleanBriefingCopy(card.briefing.body);
                return (
                  <article key={card.id} className="sd-briefing-card">
                    <div className="sd-briefing-head">
                      <Inline gap={8} align="center">
                        <AgentAvatar
                          agent={avatarForAgent(senderId)}
                          size={24}
                          state={runningAgentIds.has(senderId) ? "working" : "ready"}
                        />
                        <Text className="sd-label">{senderName}</Text>
                        <Badge tone="neutral" dot={false}>
                          Briefing
                        </Badge>
                      </Inline>
                      <Text variant="help" className="sd-tabular">
                        {formatNsTime(card.briefing.created_at_ns)}
                      </Text>
                    </div>

                    <Text className="sd-briefing-body">{cleanText}</Text>

                    {card.artifacts.length > 0 && (
                      <div className="sd-artifact-chips">
                        {card.artifacts.map((path) => (
                          <Button
                            key={path}
                            size="compact"
                            emphasis="soft"
                            onClick={() => openRepoFile(path)}
                          >
                            <Icon name="folder" /> {path}
                          </Button>
                        ))}
                      </div>
                    )}

                    {card.replies.map((reply) => (
                      <div key={reply.message_id} className="sd-inline-directive-reply">
                        <Stack gap={4}>
                          <Inline justify="between" align="center" gap={6}>
                            <Text variant="cap">Board Directive</Text>
                            <Text variant="help" className="sd-tabular">
                              {formatNsTime(reply.created_at_ns)}
                            </Text>
                          </Inline>
                          <Text variant="help">{cleanBriefingCopy(reply.body)}</Text>
                        </Stack>
                      </div>
                    ))}

                    <form
                      className="sd-inline-comment-form"
                      onSubmit={(e) => void handleInlineDirective(e, card.id, cleanText)}
                    >
                      <TextField
                        label="Reply or direct Executive Lead"
                        hiddenLabel
                        size="compact"
                        placeholder="Add a comment or direction on this briefing..."
                        value={inlineDrafts[card.id] ?? ""}
                        onChange={(e) =>
                          setInlineDrafts((prev) => ({ ...prev, [card.id]: e.target.value }))
                        }
                      />
                      <Button
                        size="compact"
                        emphasis="soft"
                        type="submit"
                        pending={sendingCardId === card.id}
                        disabled={!(inlineDrafts[card.id] ?? "").trim()}
                      >
                        Direct
                      </Button>
                    </form>
                  </article>
                );
              })
            )}
          </Stack>

          {/* 3. Company Activity Milestones (3-Tier Anti-Noise Feed) */}
          <Stack gap={8}>
            <div className="sd-section-head">
              <span className="sd-kicker">Activity Milestones</span>
              <SegmentedControl
                label="Filter activity milestones"
                value={activityFilter}
                onValueChange={(v) => setActivityFilter(v as ActivityFilter)}
                options={[
                  { id: "all", label: "All" },
                  { id: "milestones", label: "Shifts" },
                  { id: "handoffs", label: "Handoffs" },
                  { id: "finance", label: "Finance" },
                ]}
              />
            </div>

            {filteredMilestones.length === 0 ? (
              <div className="sd-briefing-card">
                <EmptyResult empty="No activity milestones matching this filter yet." />
              </div>
            ) : (
              <div className="sd-milestone-list">
                {filteredMilestones.map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    className="sd-milestone-row"
                    onClick={() => {
                      if (m.actorId) openEmployeeDesk(m.actorId);
                      else if (m.category === "finance") setWorkspace("finance");
                    }}
                  >
                    <Inline gap={8} align="center">
                      <span
                        className="sd-live-dot"
                        data-state={
                          m.tone === "warning"
                            ? "warning"
                            : m.tone === "success"
                              ? "live"
                              : "muted"
                        }
                        aria-hidden="true"
                      />
                      <Text variant="help">{m.text}</Text>
                    </Inline>
                    <span className="sd-milestone-time">{m.timeLabel}</span>
                  </button>
                ))}
              </div>
            )}
          </Stack>
        </section>
      </div>
    </div>
  );
}
