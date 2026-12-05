import { useEffect, useMemo, useState, type FormEvent } from "react";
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
  Notice,
  SegmentedControl,
  Stack,
  Text,
  TextField,
} from "@openboa/yogurt";
import { AdminApiError } from "../api/client";
import type { AgentItem, BriefingItem, WorkEntryItem, WorkItem } from "../api/types";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  agentRoleLabel,
  avatarPropsForAgent,
  cleanBriefingCopy,
  countBoardDecisions,
  extractRepoPaths,
  formatDeliverableChip,
  formatNsTime,
  formatRelativeNs,
  formatTokenCount,
  getBoardOpenElicitations,
  humanActorName,
  humanCron,
  humanWorkHealth,
  isBoardEscalatedWork,
  isInternalPeerReview,
} from "../state/format";

type ActivityFilter = "all" | "milestones" | "handoffs" | "finance";

interface MilestoneRow {
  id: string;
  category: "milestones" | "handoffs" | "finance";
  actorId: string | null;
  shiftId?: string;
  text: string;
  timeLabel: string;
  sortKey: number;
}

interface PinnedAppMetric {
  connectorName: string;
  viewId: string;
  label: string;
  value: string;
}

export function CompanyWorkspace() {
  const {
    client,
    data,
    digestAcknowledged,
    acknowledgeDigest,
    openDirectCeo,
    openEmployeeDesk,
    openDiffReview,
    openShiftTrace,
    openCharterAuthority,
    openRepoFile,
    openAppView,
    setWorkspace,
    refreshAll,
    pushToast,
  } = useCompany();

  const [hoveredAgentId, setHoveredAgentId] = useState<string | null>(null);
  const [activityFilter, setActivityFilter] = useState<ActivityFilter>("all");
  const [inlineDrafts, setInlineDrafts] = useState<Record<string, string>>({});
  const [elicitDrafts, setElicitDrafts] = useState<Record<string, string>>({});
  const [feedbackDrafts, setFeedbackDrafts] = useState<Record<string, string>>({});
  const [feedbackOpenId, setFeedbackOpenId] = useState<string | null>(null);
  const [conflictByWorkId, setConflictByWorkId] = useState<Record<string, string>>({});
  const [sendingCardId, setSendingCardId] = useState<string | null>(null);
  const [busyDecisionId, setBusyDecisionId] = useState<string | null>(null);
  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [busyInboxId, setBusyInboxId] = useState<string | null>(null);
  const [pinnedMetrics, setPinnedMetrics] = useState<PinnedAppMetric[]>([]);

  // Fetch up to 2 optional pinned metrics from connected metrics-layout Apps (Q1)
  useEffect(() => {
    if (!client) return;
    const metricSources = data.connectors
      .flatMap((c) =>
        c.views
          .filter((v) => v.layout === "metrics")
          .map((v) => ({ connectorName: c.name, viewId: v.view_id })),
      )
      .slice(0, 2);
    if (metricSources.length === 0) {
      setPinnedMetrics([]);
      return;
    }
    let cancelled = false;
    void Promise.all(
      metricSources.map(async (src) => {
        try {
          const res = await client.fetchConnectorView(src.connectorName, src.viewId, false);
          const payload = res.data as {
            items?: Array<{ label?: string; value?: unknown; unit?: string }>;
            metrics?: Array<{ label?: string; value?: unknown; unit?: string }>;
          };
          const list = Array.isArray(payload.items)
            ? payload.items
            : Array.isArray(payload.metrics)
              ? payload.metrics
              : null;
          if (list && list.length > 0 && list[0].label) {
            const unit = list[0].unit ? ` ${list[0].unit}` : "";
            return {
              connectorName: src.connectorName,
              viewId: src.viewId,
              label: String(list[0].label),
              value: `${String(list[0].value ?? "—")}${unit}`,
            };
          }
          const flatEntry = Object.entries(res.data).find(
            ([, v]) => typeof v === "string" || typeof v === "number",
          );
          if (flatEntry) {
            return {
              connectorName: src.connectorName,
              viewId: src.viewId,
              label: flatEntry[0],
              value: String(flatEntry[1]),
            };
          }
        } catch {
          // Optional enhancement — never block Home render.
        }
        return null;
      }),
    ).then((items) => {
      if (!cancelled) {
        setPinnedMetrics(items.filter((x): x is PinnedAppMetric => x !== null));
      }
    });
    return () => {
      cancelled = true;
    };
  }, [client, data.connectors]);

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

  const pendingApprovals = useMemo(
    () => data.workItems.filter((w) => isBoardEscalatedWork(w, data.agents)),
    [data.workItems, data.agents],
  );
  const boardElicitations = useMemo(
    () =>
      data.workItems.flatMap((w) =>
        getBoardOpenElicitations(w).map((entry) => ({ work: w, entry })),
      ),
    [data.workItems],
  );
  const unknownOutbox = useMemo(
    () => data.outbox.filter((o) => o.state === "outcome_unknown"),
    [data.outbox],
  );
  const blockedWork = useMemo(
    () => data.workItems.filter((w) => w.status === "blocked"),
    [data.workItems],
  );
  const deadLetterItems = useMemo(
    () => data.inboxItems.filter((i) => i.state === "dead_letter"),
    [data.inboxItems],
  );
  const escalationBranches = useMemo(
    () => data.repoBranches.filter((b) => b.kind === "consolidation" || b.kind === "conflict"),
    [data.repoBranches],
  );
  const failedShifts = useMemo(
    () =>
      data.shifts
        .filter((s) => s.status === "failed" || s.status === "timed_out")
        .slice(0, 3),
    [data.shifts],
  );

  // Server-backed executive briefings capped to 2 on Home so 2-3 Milestones sit above the fold (Q1)
  const briefingCards = useMemo(() => data.briefings.slice(0, 2), [data.briefings]);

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
          label: `Assigned ← ${ceoAgent.display_name}`,
          counterpartId: ceoAgent.agent_id,
          active: false,
        });
      }
    }
    return map;
  }, [activeAgents, data.agents, data.workItems, ceoAgent]);

  // Plain-language Company Milestones (zero raw "Shift" jargon in executive copy)
  const milestones = useMemo<MilestoneRow[]>(() => {
    const rows: MilestoneRow[] = [];

    for (const tx of data.transactions.slice(0, 5)) {
      rows.push({
        id: `tx-${tx.tx_id}`,
        category: "finance",
        actorId: tx.actor_id.startsWith("agent:") ? tx.actor_id.slice(6) : null,
        text: `${humanActorName(tx.actor_id, data.agents)} recorded "${tx.description}"`,
        timeLabel: formatRelativeNs(tx.posted_at_ns ?? tx.created_at_ns),
        sortKey: tx.posted_at_ns ?? tx.created_at_ns ?? 0,
      });
    }

    for (const sh of data.shifts.slice(0, 6)) {
      const usage = data.usageRecords.filter((u) => u.shift_id === sh.shift_id);
      const totalTok = usage.reduce((acc, u) => acc + u.input_tokens + u.output_tokens, 0);
      const tokenSuffix = totalTok > 0 ? ` · ${formatTokenCount(totalTok)} tok` : "";
      rows.push({
        id: `sh-${sh.shift_id}`,
        category: "milestones",
        actorId: sh.agent_id,
        shiftId: sh.shift_id,
        text:
          sh.status === "running"
            ? `${humanActorName(sh.agent_id, data.agents)} is executing an autonomous cycle`
            : sh.status === "failed" || sh.status === "timed_out"
              ? `${humanActorName(sh.agent_id, data.agents)} work cycle ended with ${sh.error_code ?? sh.status}`
              : sh.repo_after_sha
                ? `${humanActorName(sh.agent_id, data.agents)} published update (${sh.repo_after_sha.slice(0, 7)})${tokenSuffix}`
                : `${humanActorName(sh.agent_id, data.agents)} completed work cycle${tokenSuffix}`,
        timeLabel: formatRelativeNs(sh.finished_at_ns ?? sh.started_at_ns),
        sortKey: sh.finished_at_ns ?? sh.started_at_ns,
      });
    }

    for (const item of pendingApprovals) {
      rows.push({
        id: `ho-${item.work_id}`,
        category: "handoffs",
        actorId: item.assignee_id,
        text: `${humanActorName(item.assignee_id, data.agents)} escalated "${item.title}" for Board approval`,
        timeLabel: "Awaiting decision",
        sortKey: item.updated_at_ns ?? Date.now() * 1_000_000,
      });
    }

    for (const ev of data.pulseEvents.slice(0, 5)) {
      rows.push({
        id: `ev-${ev.event_id}`,
        category: ev.event_type.includes("ledger") ? "finance" : "milestones",
        actorId: ev.actor_id?.startsWith("agent:") ? ev.actor_id.slice(6) : null,
        text: `${humanActorName(ev.actor_id, data.agents)} · ${ev.event_type.replace(/[._]/g, " ")}`,
        timeLabel: ev.occurred_at_ns ? formatNsTime(ev.occurred_at_ns) : "Just now",
        sortKey: ev.occurred_at_ns ?? Date.now() * 1_000_000,
      });
    }

    return rows.sort((a, b) => b.sortKey - a.sortKey);
  }, [
    data.transactions,
    data.shifts,
    data.usageRecords,
    pendingApprovals,
    data.pulseEvents,
    data.agents,
  ]);

  const filteredMilestones = useMemo(
    () =>
      activityFilter === "all"
        ? milestones.slice(0, 6)
        : milestones.filter((m) => m.category === activityFilter).slice(0, 6),
    [milestones, activityFilter],
  );

  const handleApprove = async (item: WorkItem) => {
    if (!client) return;
    setBusyDecisionId(item.work_id);
    setConflictByWorkId((prev) => {
      const next = { ...prev };
      delete next[item.work_id];
      return next;
    });
    try {
      const { publishedBranch } = await approveWorkProposal(client, item);
      pushToast(
        publishedBranch
          ? `Merged ${publishedBranch} and approved "${item.title}".`
          : `Approved "${item.title}".`,
      );
      await refreshAll();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        const owner = humanActorName(item.assignee_id, data.agents);
        setConflictByWorkId((prev) => ({
          ...prev,
          [item.work_id]:
            err.hint ?? `Merge conflict detected. Send back to ${owner} to rebase onto main.`,
        }));
      } else {
        pushToast(err instanceof Error ? err.message : "Could not approve deliverable.");
      }
    } finally {
      setBusyDecisionId(null);
    }
  };

  const handleRequestChanges = async (item: WorkItem, explicitReason?: string) => {
    if (!client) return;
    const reason = (explicitReason ?? feedbackDrafts[item.work_id] ?? "").trim();
    if (!reason) {
      setFeedbackOpenId(item.work_id);
      return;
    }
    setBusyDecisionId(item.work_id);
    try {
      await client.callAction("work.update", {
        work_id: item.work_id,
        expected_version: item.version,
        status: "open",
        review_feedback: reason,
      });
      setFeedbackDrafts((prev) => ({ ...prev, [item.work_id]: "" }));
      setFeedbackOpenId(null);
      setConflictByWorkId((prev) => {
        const next = { ...prev };
        delete next[item.work_id];
        return next;
      });
      pushToast(`Sent revision feedback to ${humanActorName(item.assignee_id, data.agents)}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not request changes.");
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

  const handleResolveOutbox = async (outboxId: string, outcome: "succeeded" | "failed") => {
    if (!client) return;
    setReconcilingKey(outboxId);
    try {
      await client.resolveOutbox(outboxId, outcome, "Resolved from Board Home triage");
      pushToast(`Marked external action ${outcome}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not resolve outbox item.");
    } finally {
      setReconcilingKey(null);
    }
  };

  const handleInboxAction = async (itemId: string, op: "retry" | "cancel") => {
    if (!client) return;
    setBusyInboxId(itemId);
    try {
      if (op === "retry") {
        await client.retryInbox(itemId);
        pushToast("Re-queued failed wake item.");
      } else {
        await client.cancelInbox(itemId);
        pushToast("Cancelled dead-letter item.");
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update inbox item.");
    } finally {
      setBusyInboxId(null);
    }
  };

  const handleAnswerElicitation = async (
    e: FormEvent,
    work: WorkItem,
    entry: WorkEntryItem,
  ) => {
    e.preventDefault();
    const key = String(entry.entry_id);
    const body = (elicitDrafts[key] ?? "").trim();
    if (!client || !body) return;
    setSendingCardId(`elicit-${key}`);
    try {
      await client.callAction("work.comment", {
        work_id: work.work_id,
        reply_to_entry_id: entry.entry_id,
        body,
      });
      setElicitDrafts((prev) => ({ ...prev, [key]: "" }));
      pushToast(`Answered question on "${work.title}" and resumed work.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not submit answer.");
    } finally {
      setSendingCardId(null);
    }
  };

  const handleBriefingReply = async (e: FormEvent, card: BriefingItem) => {
    e.preventDefault();
    const cardId = String(card.entry_id);
    const text = (inlineDrafts[cardId] ?? "").trim();
    if (!client || !text) return;
    setSendingCardId(cardId);
    try {
      await client.callAction("work.comment", {
        work_id: card.work_id,
        reply_to_entry_id: card.entry_id,
        body: text,
      });
      setInlineDrafts((prev) => ({ ...prev, [cardId]: "" }));
      pushToast(`Replied on "${card.work_title}".`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not post reply.");
    } finally {
      setSendingCardId(null);
    }
  };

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

        {!compact && (meta.hasBoardReview || meta.hasPeerReview || handoff || deliverables.length > 0) && (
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

  const totalDecisions = countBoardDecisions({
    workItems: data.workItems,
    agents: data.agents,
    outbox: data.outbox,
    repoBranches: data.repoBranches,
  });
  const totalExceptions = blockedWork.length + deadLetterItems.length + failedShifts.length;

  const digest = data.digest;
  const overview = data.overview;

  return (
    <div className="sd-stage-inner">
      {/* ── Q1 Top Continuity + Autonomy Health & Key Outcomes Strip ── */}
      <section className="sd-continuity-strip" aria-label="Since last visit and autonomy health">
        <div className="sd-continuity-metrics">
          <Badge tone={totalExceptions > 0 ? "danger" : totalDecisions > 0 ? "warning" : "success"} dot={false}>
            {digest?.ack_at_ns
              ? `Since ${formatRelativeNs(digest.ack_at_ns)}`
              : "Autonomy Health"}
          </Badge>
          <span className="sd-metric-pill">
            <strong>{digest?.work_completed ?? 0}</strong> shipped
          </span>
          <span className="sd-verdict-sep" aria-hidden="true">
            ·
          </span>
          <span className="sd-metric-pill">
            <strong>{digest?.shifts_completed ?? data.shifts.filter((s) => s.status === "succeeded").length}</strong>{" "}
            cycles ok
          </span>
          <span className="sd-verdict-sep" aria-hidden="true">
            ·
          </span>
          <span className="sd-metric-pill">
            Last run {formatRelativeNs(digest?.last_run_at_ns ?? data.shifts[0]?.started_at_ns)}
          </span>
          {overview?.next_scheduled_wake_ns && (
            <>
              <span className="sd-verdict-sep" aria-hidden="true">
                ·
              </span>
              <span className="sd-metric-pill">
                Next wake {formatNsTime(overview.next_scheduled_wake_ns)}
              </span>
            </>
          )}
          {pinnedMetrics.map((m) => (
            <button
              key={`${m.connectorName}:${m.viewId}`}
              type="button"
              className="sd-outcome-pill"
              onClick={() => openAppView(m.connectorName, m.viewId)}
            >
              <span>{m.label}</span>
              <strong>{m.value}</strong>
            </button>
          ))}
        </div>

        <Inline gap={8} align="center" wrap={false}>
          <Button size="compact" emphasis="quiet" onClick={() => openCharterAuthority()}>
            Charter &amp; Boundaries
          </Button>
          {!digestAcknowledged && (
            <Button size="compact" emphasis="soft" onClick={() => void acknowledgeDigest()}>
              Acknowledge
            </Button>
          )}
        </Inline>
      </section>

      <div className="sd-company-split">
        {/* ── LEFT PANE (Desktop 55%, Mobile order 2): Living Org & Workflow Hierarchy ── */}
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
                            {pendingApprovals.length} decisions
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
                              <span>{ag.display_name}</span>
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
                      {ag.display_name} (Retired)
                    </Button>
                  ))}
                </Inline>
              </DisclosureRow>
            </div>
          )}
        </section>

        {/* ── RIGHT PANE (Desktop 45%, Mobile order 1): Decisions & Exceptions, Briefings, Milestones ── */}
        <section
          className="sd-feed-stack sd-feed-column"
          aria-label="Exceptions, decisions, and executive briefings"
        >
          {/* 1. Pinned Decisions & Exceptions */}
          {(totalDecisions > 0 || totalExceptions > 0) && (
            <Stack gap={12}>
              <div className="sd-section-head">
                <span className="sd-kicker">
                  Exceptions &amp; Needs Your Decision ({totalDecisions + totalExceptions})
                </span>
                <Button size="compact" emphasis="quiet" onClick={() => setWorkspace("work")}>
                  Open work queue
                </Button>
              </div>

              {boardElicitations.map(({ work, entry }) => {
                const requester = humanActorName(entry.author_id, data.agents);
                const draftKey = String(entry.entry_id);
                return (
                  <article
                    key={`elicit-${entry.entry_id}`}
                    className="sd-decision-panel yg-decision-card"
                  >
                    <Inline justify="between" align="center" gap={8}>
                      <Badge tone="warning" dot={false}>
                        Question awaiting input
                      </Badge>
                      <Text variant="help">Asked by {requester}</Text>
                    </Inline>
                    <Heading level={4}>{work.title}</Heading>
                    <Text variant="help">{cleanBriefingCopy(entry.body)}</Text>
                    <form
                      className="sd-inline-comment-form"
                      onSubmit={(e) => void handleAnswerElicitation(e, work, entry)}
                    >
                      <TextField
                        label="Answer question"
                        hiddenLabel
                        size="compact"
                        placeholder={`Answer ${requester} to resume work...`}
                        value={elicitDrafts[draftKey] ?? ""}
                        onChange={(e) =>
                          setElicitDrafts((prev) => ({ ...prev, [draftKey]: e.target.value }))
                        }
                      />
                      <Button
                        size="compact"
                        emphasis="filled"
                        tone="brand"
                        type="submit"
                        pending={sendingCardId === `elicit-${draftKey}`}
                        disabled={!(elicitDrafts[draftKey] ?? "").trim()}
                      >
                        Answer
                      </Button>
                    </form>
                  </article>
                );
              })}

              {pendingApprovals.map((item) => {
                const paths = extractRepoPaths(`${item.title} ${item.description ?? ""}`);
                const branch = (item.links ?? [])
                  .map((l) => l.replace(/^branch:/, ""))
                  .find((l) => l.startsWith("work/"));
                const proposer = humanActorName(item.assignee_id, data.agents);
                const conflict = conflictByWorkId[item.work_id];
                const depCount = item.dependents?.length ?? 0;

                return (
                  <article key={item.work_id} className="sd-decision-panel yg-decision-card">
                    <Inline justify="between" align="center" gap={8}>
                      <Inline gap={6} align="center">
                        <Badge tone="warning" dot={false}>
                          Needs approval
                        </Badge>
                        {branch && (
                          <Badge tone="neutral" dot={false}>
                            {branch}
                          </Badge>
                        )}
                      </Inline>
                      <Text variant="help">Proposed by {proposer}</Text>
                    </Inline>
                    <Heading level={4}>{item.title}</Heading>
                    {item.description && <Text variant="help">{item.description}</Text>}

                    {conflict && (
                      <Notice
                        tone="danger"
                        title="Merge conflict with main"
                        action={
                          <Button
                            size="compact"
                            emphasis="filled"
                            tone="danger"
                            pending={busyDecisionId === item.work_id}
                            onClick={() =>
                              void handleRequestChanges(
                                item,
                                `Rebase ${branch ?? "your branch"} onto main to resolve conflicts and resubmit.`,
                              )
                            }
                          >
                            Send back to {proposer} to rebase
                          </Button>
                        }
                      >
                        {conflict}
                      </Notice>
                    )}

                    <dl className="sd-impact-dl">
                      <dt>Impact</dt>
                      <dd>
                        {branch
                          ? `Atomically merges ${branch} into main before marking complete.`
                          : "Marks this deliverable approved."}
                        {depCount > 0 ? ` Unblocks ${depCount} dependent task(s).` : ""}
                      </dd>
                      <dt>Untouched</dt>
                      <dd>Charter, policies, and unrelated employee work continue as-is.</dd>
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

                    {feedbackOpenId === item.work_id && (
                      <div className="sd-inline-comment-form">
                        <TextField
                          label="Revision feedback"
                          hiddenLabel
                          size="compact"
                          placeholder={`What should ${proposer} revise?`}
                          value={feedbackDrafts[item.work_id] ?? ""}
                          onChange={(e) =>
                            setFeedbackDrafts((prev) => ({
                              ...prev,
                              [item.work_id]: e.target.value,
                            }))
                          }
                        />
                        <Button
                          size="compact"
                          emphasis="filled"
                          tone="brand"
                          pending={busyDecisionId === item.work_id}
                          disabled={!(feedbackDrafts[item.work_id] ?? "").trim()}
                          onClick={() => void handleRequestChanges(item)}
                        >
                          Send
                        </Button>
                      </div>
                    )}

                    <ButtonGroup label="Decision actions" justify="end">
                      <Button
                        size="compact"
                        emphasis="quiet"
                        onClick={() => openDiffReview(item.work_id)}
                      >
                        Review diff
                      </Button>
                      <Button
                        size="compact"
                        emphasis="soft"
                        disabled={busyDecisionId === item.work_id}
                        onClick={() =>
                          setFeedbackOpenId((cur) => (cur === item.work_id ? null : item.work_id))
                        }
                      >
                        Request changes
                      </Button>
                      <Button
                        size="compact"
                        emphasis="filled"
                        tone="brand"
                        pending={busyDecisionId === item.work_id}
                        onClick={() => void handleApprove(item)}
                      >
                        {branch ? "Merge & Approve" : "Approve"}
                      </Button>
                    </ButtonGroup>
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
                      External confirmation timed out. Query status safely first, or record terminal outcome if the vendor has no lookup API.
                    </Text>
                    <ButtonGroup label="Outbox actions" justify="end">
                      <Button
                        size="compact"
                        emphasis="quiet"
                        disabled={reconcilingKey === ob.outbox_id}
                        onClick={() => void handleResolveOutbox(ob.outbox_id, "failed")}
                      >
                        Mark failed
                      </Button>
                      <Button
                        size="compact"
                        emphasis="soft"
                        disabled={reconcilingKey === ob.outbox_id}
                        onClick={() => void handleResolveOutbox(ob.outbox_id, "succeeded")}
                      >
                        Mark succeeded
                      </Button>
                      <Button
                        size="compact"
                        emphasis="filled"
                        tone="brand"
                        pending={reconcilingKey === ob.idempotency_key}
                        onClick={() =>
                          void handleReconcileOutbox(ob.connector_id, ob.idempotency_key)
                        }
                      >
                        Reconcile
                      </Button>
                    </ButtonGroup>
                  </article>
                );
              })}

              {escalationBranches.map((br) => (
                <article key={br.name} className="sd-decision-panel">
                  <Inline justify="between" align="center" gap={8}>
                    <Badge tone="danger" dot={false}>
                      {br.kind === "conflict" ? "Sync conflict branch" : "Consolidation review"}
                    </Badge>
                    <Text variant="help" className="sd-tabular">
                      {br.sha.slice(0, 7)}
                    </Text>
                  </Inline>
                  <Heading level={4}>{br.name}</Heading>
                  <Text variant="help">{br.subject}</Text>
                  <Inline justify="end">
                    <Button
                      size="compact"
                      emphasis="soft"
                      onClick={() => setWorkspace("repository")}
                    >
                      Inspect in Repository
                    </Button>
                  </Inline>
                </article>
              ))}

              {deadLetterItems.slice(0, 2).map((it) => (
                <article key={it.item_id} className="sd-decision-panel">
                  <Inline justify="between" align="center" gap={8}>
                    <Badge tone="danger" dot={false}>
                      Failed wake (dead letter)
                    </Badge>
                    <Text variant="help">{humanActorName(it.agent_id, data.agents)}</Text>
                  </Inline>
                  <Text className="sd-label">
                    {it.topic} · {it.attempt_count} attempts
                  </Text>
                  {it.last_error && <Text variant="help">Error: {it.last_error}</Text>}
                  <ButtonGroup label="Dead letter actions" justify="end">
                    <Button
                      size="compact"
                      emphasis="quiet"
                      tone="danger"
                      pending={busyInboxId === it.item_id}
                      onClick={() => void handleInboxAction(it.item_id, "cancel")}
                    >
                      Dismiss
                    </Button>
                    <Button
                      size="compact"
                      emphasis="filled"
                      tone="brand"
                      pending={busyInboxId === it.item_id}
                      onClick={() => void handleInboxAction(it.item_id, "retry")}
                    >
                      Retry now
                    </Button>
                  </ButtonGroup>
                </article>
              ))}

              {blockedWork.slice(0, 2).map((bw) => (
                <article key={bw.work_id} className="sd-decision-panel">
                  <Inline justify="between" align="center" gap={8}>
                    <Badge tone="danger" dot={false}>
                      Blocked work
                    </Badge>
                    <Text variant="help">{humanActorName(bw.assignee_id, data.agents)}</Text>
                  </Inline>
                  <Text className="sd-label">{bw.title}</Text>
                  <Text variant="help">
                    Waiting on {bw.blocked_by_count ?? bw.blocked_by?.length ?? 1} prerequisite deliverable(s).
                  </Text>
                </article>
              ))}
            </Stack>
          )}

          {/* 2. Executive Briefings (Capped to 2 on Home for 860px Milestone visibility) */}
          <Stack gap={12}>
            <div className="sd-section-head">
              <span className="sd-kicker">Executive Briefings</span>
              <Button size="compact" emphasis="quiet" onClick={() => setWorkspace("briefings")}>
                All briefings
              </Button>
            </div>

            {briefingCards.length === 0 ? (
              <div className="sd-briefing-card">
                <EmptyResult empty="No executive briefings posted yet. Direct your Executive Lead to kick off work." />
              </div>
            ) : (
              briefingCards.map((card) => {
                const authorName = humanActorName(card.author_id, data.agents);
                const authorId = card.author_id.startsWith("agent:")
                  ? card.author_id.slice(6)
                  : "ceo";
                const cleanText = cleanBriefingCopy(card.body);
                const artifacts = extractRepoPaths(`${card.body} ${(card.links ?? []).join(" ")}`);
                const healthBadge = humanWorkHealth(card.health);
                return (
                  <article key={card.entry_id} className="sd-briefing-card">
                    <div className="sd-briefing-head">
                      <Inline gap={8} align="center">
                        <AgentAvatar
                          {...avatarPropsForAgent(authorId, data.agents)}
                          size={24}
                          state={runningAgentIds.has(authorId) ? "working" : "ready"}
                        />
                        <Text className="sd-label">{card.work_title}</Text>
                        <Text variant="help">{authorName}</Text>
                      </Inline>
                      <Inline gap={6} align="center">
                        {healthBadge && (
                          <Badge tone={healthBadge.tone} dot={false}>
                            {healthBadge.label}
                          </Badge>
                        )}
                        <Text variant="help" className="sd-tabular">
                          {formatNsTime(card.created_at_ns)}
                        </Text>
                      </Inline>
                    </div>

                    <Text className="sd-briefing-body">{cleanText}</Text>

                    {artifacts.length > 0 && (
                      <div className="sd-artifact-chips">
                        {artifacts.map((path) => (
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

                    {card.replies.slice(-1).map((reply) => (
                      <div key={reply.entry_id} className="sd-inline-directive-reply">
                        <Stack gap={2}>
                          <Inline justify="between" align="center" gap={6}>
                            <Text variant="cap">
                              {humanActorName(reply.author_id, data.agents)}
                            </Text>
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
                      onSubmit={(e) => void handleBriefingReply(e, card)}
                    >
                      <TextField
                        label="Reply in work thread"
                        hiddenLabel
                        size="compact"
                        placeholder="Reply on this update..."
                        value={inlineDrafts[String(card.entry_id)] ?? ""}
                        onChange={(e) =>
                          setInlineDrafts((prev) => ({
                            ...prev,
                            [String(card.entry_id)]: e.target.value,
                          }))
                        }
                      />
                      <Button
                        size="compact"
                        emphasis="soft"
                        type="submit"
                        pending={sendingCardId === String(card.entry_id)}
                        disabled={!(inlineDrafts[String(card.entry_id)] ?? "").trim()}
                      >
                        Reply
                      </Button>
                    </form>
                  </article>
                );
              })
            )}
          </Stack>

          {/* 3. Company Milestones (2-3 rows visible above 860px fold; zero Shift jargon) */}
          <Stack gap={8}>
            <div className="sd-section-head">
              <span className="sd-kicker">Company Milestones</span>
              <SegmentedControl
                label="Filter milestones"
                value={activityFilter}
                onValueChange={(v) => setActivityFilter(v as ActivityFilter)}
                options={[
                  { id: "all", label: "All" },
                  { id: "milestones", label: "Outcomes" },
                  { id: "handoffs", label: "Handoffs" },
                  { id: "finance", label: "Finance" },
                ]}
              />
            </div>

            {filteredMilestones.length === 0 ? (
              <div className="sd-briefing-card">
                <EmptyResult empty="No company milestones recorded in this category yet." />
              </div>
            ) : (
              <div className="sd-milestone-list">
                {filteredMilestones.map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    className="sd-milestone-row"
                    onClick={() => {
                      if (m.shiftId) openShiftTrace(m.shiftId, m.actorId ?? undefined);
                      else if (m.actorId) openEmployeeDesk(m.actorId);
                    }}
                  >
                    <Text>{m.text}</Text>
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
