import { useMemo, useState, type FormEvent } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  EmptyResult,
  Icon,
  Inline,
  SegmentedControl,
  Stack,
  Text,
  TextField,
} from "@openboa/yogurt";
import type { BriefingItem, WorkItem } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  avatarPropsForAgent,
  cleanBriefingCopy,
  extractRepoPaths,
  formatNsTime,
  formatRelativeNs,
  formatTokenCount,
  humanActorName,
  humanWorkHealth,
} from "../../state/format";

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

export interface BriefingsMilestonesPanelProps {
  runningAgentIds: Set<string>;
  pendingApprovals: WorkItem[];
}

export function BriefingsMilestonesPanel({
  runningAgentIds,
  pendingApprovals,
}: BriefingsMilestonesPanelProps) {
  const {
    client,
    data,
    openEmployeeDesk,
    openShiftTrace,
    openRepoFile,
    setWorkspace,
    refreshAll,
    pushToast,
  } = useCompany();

  const [activityFilter, setActivityFilter] = useState<ActivityFilter>("all");
  const [inlineDrafts, setInlineDrafts] = useState<Record<string, string>>({});
  const [sendingCardId, setSendingCardId] = useState<string | null>(null);

  // Server-backed executive briefings capped to 2 on Home so 2-3 Milestones sit above the fold (Q1)
  const briefingCards = useMemo(() => data.briefings.slice(0, 2), [data.briefings]);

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

  return (
    <>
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
    </>
  );
}
