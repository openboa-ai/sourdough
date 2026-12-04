import { useEffect, useMemo, useState, type FormEvent } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  ButtonGroup,
  EmptyResult,
  Heading,
  Icon,
  Inline,
  List,
  ListRow,
  SegmentedControl,
  Stack,
  Text,
  TextField,
} from "@openboa/yogurt";
import type { BriefingItem, WorkEntryItem, WorkItem } from "../api/types";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  avatarPropsForAgent,
  cleanBriefingCopy,
  extractRepoPaths,
  formatNsTime,
  getBoardOpenElicitations,
  humanActorName,
  humanOutcomeStatus,
  humanWorkHealth,
  isBoardEscalatedWork,
} from "../state/format";

type BriefingsFilter = "all" | "decisions" | "outcomes" | "resolved";

export function BriefingsWorkspace() {
  const {
    client,
    data,
    openDirectCeo,
    openDiffReview,
    openRepoFile,
    loadMoreBriefings,
    refreshAll,
    pushToast,
  } = useCompany();

  const [filter, setFilter] = useState<BriefingsFilter>("all");
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [inlineDrafts, setInlineDrafts] = useState<Record<string, string>>({});
  const [elicitDrafts, setElicitDrafts] = useState<Record<string, string>>({});
  const [feedbackDrafts, setFeedbackDrafts] = useState<Record<string, string>>({});
  const [feedbackOpenId, setFeedbackOpenId] = useState<string | null>(null);
  const [sendingId, setSendingId] = useState<string | null>(null);
  const [busyDecisionId, setBusyDecisionId] = useState<string | null>(null);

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
  const totalDecisionsCount = pendingApprovals.length + boardElicitations.length;

  const outcomeBriefings = useMemo(
    () => data.briefings.filter((b) => b.entry_kind === "outcome"),
    [data.briefings],
  );
  const resolvedItems = useMemo(
    () => data.workItems.filter((w) => w.status === "done"),
    [data.workItems],
  );
  const executiveBriefings = data.briefings;

  const handleApprove = async (item: WorkItem) => {
    if (!client) return;
    setBusyDecisionId(item.work_id);
    try {
      const { publishedBranch } = await approveWorkProposal(client, item);
      pushToast(
        publishedBranch
          ? `Merged ${publishedBranch} and approved "${item.title}".`
          : `Approved "${item.title}".`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not approve item.");
    } finally {
      setBusyDecisionId(null);
    }
  };

  const handleRequestChanges = async (item: WorkItem) => {
    if (!client) return;
    const reason = (feedbackDrafts[item.work_id] ?? "").trim();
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
      pushToast(`Sent revision feedback on "${item.title}".`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not request changes.");
    } finally {
      setBusyDecisionId(null);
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
    setSendingId(`elicit-${key}`);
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
      setSendingId(null);
    }
  };

  // Closed-loop briefing reply persisted directly as a work_entry in the same work thread (ADR-44)
  const handleBriefingReply = async (e: FormEvent, card: BriefingItem) => {
    e.preventDefault();
    const key = String(card.entry_id);
    const body = (inlineDrafts[key] ?? "").trim();
    if (!client || !body) return;
    setSendingId(key);
    try {
      await client.callAction("work.comment", {
        work_id: card.work_id,
        reply_to_entry_id: card.entry_id,
        body,
      });
      setInlineDrafts((prev) => ({ ...prev, [key]: "" }));
      pushToast(`Replied on "${card.work_title}".`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not post reply.");
    } finally {
      setSendingId(null);
    }
  };

  // Keyboard triage (j / k + Enter / a / r)
  useEffect(() => {
    if (filter === "resolved" || filter === "outcomes") return;
    const visibleDecisions = filter === "all" || filter === "decisions" ? pendingApprovals : [];
    const visibleBriefings = filter === "all" ? executiveBriefings : [];
    const total = visibleDecisions.length + visibleBriefings.length;
    if (total === 0) return;

    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.isContentEditable)
      ) {
        return;
      }
      if (e.key === "j") {
        setSelectedIndex((prev) => Math.min(total - 1, prev + 1));
      } else if (e.key === "k") {
        setSelectedIndex((prev) => Math.max(0, prev - 1));
      } else if (selectedIndex < visibleDecisions.length) {
        const selected = visibleDecisions[selectedIndex];
        if (!selected) return;
        if (e.key === "Enter") {
          e.preventDefault();
          openDiffReview(selected.work_id);
        } else if (e.key === "a") {
          e.preventDefault();
          void handleApprove(selected);
        } else if (e.key === "r") {
          e.preventDefault();
          setFeedbackOpenId(selected.work_id);
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filter, pendingApprovals, executiveBriefings, selectedIndex]);

  const renderBriefingCard = (card: BriefingItem, focused: boolean) => {
    const authorName = humanActorName(card.author_id, data.agents);
    const authorId = card.author_id.startsWith("agent:") ? card.author_id.slice(6) : "ceo";
    const cleanText = cleanBriefingCopy(card.body);
    const artifacts = extractRepoPaths(`${card.body} ${(card.links ?? []).join(" ")}`);
    const healthBadge = humanWorkHealth(card.health);
    const outcomeBadge =
      card.entry_kind === "outcome" ? humanOutcomeStatus(card.outcome_status) : null;
    const signalBadge =
      card.entry_kind === "escalation"
        ? { label: "Escalation", tone: "danger" as const }
        : outcomeBadge ?? healthBadge;

    return (
      <article
        key={card.entry_id}
        className="sd-briefing-card"
        data-selected={focused ? "true" : "false"}
      >
        <div className="sd-briefing-head">
          <Inline gap={8} align="center">
            <AgentAvatar
              {...avatarPropsForAgent(authorId, data.agents)}
              size={26}
              state="ready"
            />
            <Stack gap={2}>
              <Text className="sd-label">{card.work_title}</Text>
              <Text variant="help">
                {authorName} · {card.entry_kind.replace(/_/g, " ")}
              </Text>
            </Stack>
          </Inline>
          <Inline gap={8} align="center">
            {signalBadge && (
              <Badge tone={signalBadge.tone} dot={false}>
                {signalBadge.label}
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
            {artifacts.map((p) => (
              <Button key={p} size="compact" emphasis="soft" onClick={() => openRepoFile(p)}>
                <Icon name="folder" /> {p}
              </Button>
            ))}
          </div>
        )}

        {card.replies.map((reply) => (
          <div key={reply.entry_id} className="sd-inline-directive-reply">
            <Stack gap={4}>
              <Inline justify="between" align="center">
                <Text variant="cap">{humanActorName(reply.author_id, data.agents)}</Text>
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
            pending={sendingId === String(card.entry_id)}
            disabled={!(inlineDrafts[String(card.entry_id)] ?? "").trim()}
          >
            Reply
          </Button>
        </form>
      </article>
    );
  };

  return (
    <div className="sd-reading-column">
      <Stack gap={16}>
        <Inline justify="between" align="center" gap={12} wrap>
          <SegmentedControl
            label="Briefings view"
            value={filter}
            onValueChange={(v) => setFilter(v as BriefingsFilter)}
            options={[
              { id: "all", label: "All Updates" },
              { id: "decisions", label: `Needs Decision (${totalDecisionsCount})` },
              { id: "outcomes", label: `Outcomes (${outcomeBriefings.length})` },
              { id: "resolved", label: "Resolved" },
            ]}
          />
          <Text variant="help">j / k move · Enter diff · a approve · r feedback</Text>
        </Inline>

        {(filter === "all" || filter === "decisions") && totalDecisionsCount > 0 && (
          <Stack gap={12}>
            <span className="sd-kicker">Needs Your Decision ({totalDecisionsCount})</span>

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
                  <Heading level={3}>{work.title}</Heading>
                  <Text>{cleanBriefingCopy(entry.body)}</Text>
                  <form
                    className="sd-inline-comment-form"
                    onSubmit={(e) => void handleAnswerElicitation(e, work, entry)}
                  >
                    <TextField
                      label="Board answer"
                      hiddenLabel
                      size="compact"
                      placeholder={`Answer ${requester} to resume this work...`}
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
                      pending={sendingId === `elicit-${draftKey}`}
                      disabled={!(elicitDrafts[draftKey] ?? "").trim()}
                    >
                      Answer &amp; resume
                    </Button>
                  </form>
                </article>
              );
            })}

            {pendingApprovals.map((item, idx) => {
              const paths = extractRepoPaths(`${item.title} ${item.description ?? ""}`);
              const proposer = humanActorName(item.assignee_id, data.agents);
              return (
                <article
                  key={item.work_id}
                  className="sd-decision-panel yg-decision-card"
                  data-selected={selectedIndex === idx ? "true" : "false"}
                >
                  <Inline justify="between" align="center" gap={8}>
                    <Badge tone="warning" dot={false}>
                      Needs approval
                    </Badge>
                    <Text variant="help">Proposed by {proposer}</Text>
                  </Inline>
                  <Heading level={3}>{item.title}</Heading>
                  {item.description && <Text>{item.description}</Text>}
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
                        Send feedback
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
                      emphasis="quiet"
                      onClick={() =>
                        openDirectCeo({
                          contextLabel: `Approval: ${item.title}`,
                          initialText: "Clarify risks and assumptions before I approve.",
                        })
                      }
                    >
                      Discuss with CEO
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
                      Approve
                    </Button>
                  </ButtonGroup>
                </article>
              );
            })}
          </Stack>
        )}

        {filter === "decisions" && totalDecisionsCount === 0 && (
          <div className="sd-briefing-card">
            <EmptyResult empty="All clear — no approvals or questions waiting for your decision." />
          </div>
        )}

        {filter === "outcomes" && (
          <Stack gap={12}>
            <span className="sd-kicker">Observed Business Outcomes</span>
            {outcomeBriefings.length === 0 ? (
              <div className="sd-briefing-card">
                <EmptyResult empty="No post-completion business outcomes recorded yet." />
              </div>
            ) : (
              outcomeBriefings.map((card) => renderBriefingCard(card, false))
            )}
          </Stack>
        )}

        {filter === "all" && (
          <Stack gap={12}>
            <span className="sd-kicker">Executive Updates</span>
            {executiveBriefings.length === 0 ? (
              <div className="sd-briefing-card">
                <EmptyResult empty="No executive briefings yet." />
              </div>
            ) : (
              <>
                {executiveBriefings.map((card, idx) =>
                  renderBriefingCard(card, selectedIndex === pendingApprovals.length + idx),
                )}
                {data.briefingsNextCursor && (
                  <Inline justify="center">
                    <Button
                      size="compact"
                      emphasis="soft"
                      onClick={() => void loadMoreBriefings()}
                    >
                      Load older briefings
                    </Button>
                  </Inline>
                )}
              </>
            )}
          </Stack>
        )}

        {filter === "resolved" && (
          <Stack gap={12}>
            <span className="sd-kicker">Resolved Decisions &amp; Completed Work</span>
            {resolvedItems.length === 0 ? (
              <div className="sd-briefing-card">
                <EmptyResult empty="No resolved items recorded yet." />
              </div>
            ) : (
              <List label="Resolved items" divided>
                {resolvedItems.map((item) => {
                  const outcomeBadge = humanOutcomeStatus(item.outcome_status);
                  return (
                    <ListRow
                      key={item.work_id}
                      title={item.title}
                      description={
                        item.outcome_summary
                          ? item.outcome_summary
                          : `Completed by ${humanActorName(item.assignee_id, data.agents)}`
                      }
                      trailing={
                        <Badge tone={outcomeBadge?.tone ?? "success"} dot={false}>
                          {outcomeBadge?.label ?? "Completed"}
                        </Badge>
                      }
                    />
                  );
                })}
              </List>
            )}
          </Stack>
        )}
      </Stack>
    </div>
  );
}
