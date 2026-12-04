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
  List,
  ListRow,
  SegmentedControl,
  Stack,
  Surface,
  Text,
  TextField,
} from "@openboa/yogurt";
import type { MessageItem, WorkItem } from "../api/types";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  avatarForAgent,
  cleanBriefingCopy,
  extractRepoPaths,
  formatNsTime,
  humanActorName,
  isBoardActor,
  isBoardEscalatedWork,
} from "../state/format";

type BriefingsFilter = "all" | "decisions" | "resolved" | "channels";

export function BriefingsWorkspace() {
  const {
    client,
    data,
    openDirectCeo,
    openEmployeeDesk,
    openRepoFile,
    loadChannelMessages,
    refreshAll,
    pushToast,
  } = useCompany();

  const [filter, setFilter] = useState<BriefingsFilter>("all");
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [inlineDrafts, setInlineDrafts] = useState<Record<string, string>>({});
  const [sendingId, setSendingId] = useState<string | null>(null);
  const [busyDecisionId, setBusyDecisionId] = useState<string | null>(null);

  // Team Channels read-only observer state
  const [selectedChannelId, setSelectedChannelId] = useState<string>("");
  const [channelMsgs, setChannelMsgs] = useState<MessageItem[]>([]);
  const [boardPostOpen, setBoardPostOpen] = useState(false);
  const [channelDraft, setChannelDraft] = useState("");
  const [postingChannel, setPostingChannel] = useState(false);

  const ceoAgent = data.agents.find((a) => a.agent_id === "ceo") ?? data.agents[0];
  const pendingDecisions = useMemo(
    () => data.workItems.filter((w) => isBoardEscalatedWork(w, data.agents)),
    [data.workItems, data.agents],
  );
  const resolvedItems = useMemo(
    () => data.workItems.filter((w) => w.status === "done"),
    [data.workItems],
  );

  const generalChannel = useMemo(
    () => data.channels.find((c) => c.name === "general") ?? data.channels[0] ?? null,
    [data.channels],
  );

  const executiveBriefings = useMemo(() => {
    const msgs = generalChannel ? data.channelMessages[generalChannel.channel_id] ?? [] : [];
    const cards: Array<{
      id: string;
      briefing: MessageItem;
      replies: MessageItem[];
      artifacts: string[];
    }> = [];
    for (const msg of msgs) {
      if (!isBoardActor(msg.sender_id)) {
        cards.push({
          id: `br-${msg.message_id}`,
          briefing: msg,
          replies: [],
          artifacts: extractRepoPaths(msg.body),
        });
      } else if (cards.length > 0) {
        cards[cards.length - 1].replies.push(msg);
      }
    }
    return cards.reverse();
  }, [generalChannel, data.channelMessages]);

  useEffect(() => {
    if (!selectedChannelId && data.channels.length > 0) {
      setSelectedChannelId(data.channels[0].channel_id);
    }
  }, [selectedChannelId, data.channels]);

  useEffect(() => {
    if (!selectedChannelId) return;
    if (Object.prototype.hasOwnProperty.call(data.channelMessages, selectedChannelId)) {
      setChannelMsgs(data.channelMessages[selectedChannelId] ?? []);
      return;
    }
    let cancelled = false;
    setChannelMsgs([]);
    void loadChannelMessages(selectedChannelId).then((msgs) => {
      if (!cancelled) {
        setChannelMsgs(msgs);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [selectedChannelId, data.channelMessages, loadChannelMessages]);

  // Keyboard triage (j / k) when not typing
  useEffect(() => {
    if (filter === "channels") return;
    const total = pendingDecisions.length + executiveBriefings.length;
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
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [filter, pendingDecisions.length, executiveBriefings.length]);

  const handleDecision = async (item: WorkItem, nextStatus: "done" | "open") => {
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
      pushToast(err instanceof Error ? err.message : "Could not update item.");
    } finally {
      setBusyDecisionId(null);
    }
  };

  const handleInlineDirective = async (e: FormEvent, cardId: string, headline: string) => {
    e.preventDefault();
    const text = (inlineDrafts[cardId] ?? "").trim();
    if (!client || !text) return;
    setSendingId(cardId);
    try {
      await client.steerAgent(
        ceoAgent?.agent_id ?? "ceo",
        "follow_up",
        `Re: ${headline.slice(0, 60)} — ${text}`,
      );
      setInlineDrafts((prev) => ({ ...prev, [cardId]: "" }));
      pushToast(`Directive sent to ${ceoAgent?.display_name ?? "Executive Lead"}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not send directive.");
    } finally {
      setSendingId(null);
    }
  };

  const handleChannelPost = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !selectedChannelId || !channelDraft.trim()) return;
    setPostingChannel(true);
    try {
      await client.callAction("collab.post", {
        channel_id: selectedChannelId,
        body: channelDraft.trim(),
      });
      setChannelDraft("");
      pushToast("Posted Board note to team channel.");
      await loadChannelMessages(selectedChannelId);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not post note.");
    } finally {
      setPostingChannel(false);
    }
  };

  const activeChannel = data.channels.find((c) => c.channel_id === selectedChannelId);

  if (filter === "channels") {
    return (
      <div style={{ display: "flex", flexDirection: "column", blockSize: "100%", minBlockSize: 0 }}>
        <div
          style={{
            padding: "12px 24px",
            borderBlockEnd: "1px solid var(--yg-border-subtle)",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
          }}
        >
          <SegmentedControl
            label="Briefings view"
            value={filter}
            onValueChange={(v) => setFilter(v as BriefingsFilter)}
            options={[
              { id: "all", label: "All Briefings" },
              { id: "decisions", label: `Needs Decision (${pendingDecisions.length})` },
              { id: "resolved", label: "Resolved" },
              { id: "channels", label: "Team Channels" },
            ]}
          />
          <Text variant="help">Observing internal employee channels (read-only by default)</Text>
        </div>

        <div className="sd-full-split">
          <aside className="sd-full-split-list" aria-label="Company channels">
            <Stack gap={8}>
              <span className="sd-kicker">Internal Channels</span>
              {data.channels.length === 0 ? (
                <EmptyResult empty="No channels created yet." />
              ) : (
                <List label="Channels" divided>
                  {data.channels.map((ch) => (
                    <ListRow
                      key={ch.channel_id}
                      title={`#${ch.name}`}
                      description={ch.topic || "Internal coordination"}
                      current={ch.channel_id === selectedChannelId}
                      onActivate={() => setSelectedChannelId(ch.channel_id)}
                    />
                  ))}
                </List>
              )}
            </Stack>
          </aside>

          <section className="sd-full-split-detail" aria-label="Channel log">
            <Stack gap={16} style={{ flex: 1 }}>
              <Inline justify="between" align="center" gap={8}>
                <Stack gap={2}>
                  <Heading level={3}>
                    {activeChannel ? `#${activeChannel.name}` : "Select a channel"}
                  </Heading>
                  <Text variant="help">
                    {activeChannel?.topic || "Autonomous internal discussion observed transparently."}
                  </Text>
                </Stack>
                <Badge tone="neutral" dot={false}>
                  Observing
                </Badge>
              </Inline>

              {channelMsgs.length === 0 ? (
                <EmptyResult empty="No internal messages in this channel yet." />
              ) : (
                <Stack gap={12}>
                  {channelMsgs.map((msg) => {
                    const senderId = msg.sender_id.startsWith("agent:")
                      ? msg.sender_id.slice(6)
                      : null;
                    return (
                      <article key={msg.message_id} className="sd-briefing-card">
                        <div className="sd-briefing-head">
                          <Inline gap={8} align="center">
                            {senderId && (
                              <AgentAvatar agent={avatarForAgent(senderId)} size={22} state="ready" />
                            )}
                            <Button
                              size="compact"
                              emphasis="quiet"
                              onClick={() => {
                                if (senderId) openEmployeeDesk(senderId);
                              }}
                            >
                              {humanActorName(msg.sender_id, data.agents)}
                            </Button>
                          </Inline>
                          <Text variant="help" className="sd-tabular">
                            {formatNsTime(msg.created_at_ns)}
                          </Text>
                        </div>
                        <Text className="sd-briefing-body">{cleanBriefingCopy(msg.body)}</Text>
                      </article>
                    );
                  })}
                </Stack>
              )}

              <div style={{ marginTop: "auto", paddingTop: 12 }}>
                {!boardPostOpen ? (
                  <Inline justify="between" align="center" gap={8}>
                    <Text variant="help">
                      Normal direction flows through your Executive Lead.
                    </Text>
                    <Button
                      size="compact"
                      emphasis="quiet"
                      onClick={() => setBoardPostOpen(true)}
                    >
                      Post directly as Board
                    </Button>
                  </Inline>
                ) : (
                  <Surface variant="surface" density="compact">
                    <form onSubmit={(e) => void handleChannelPost(e)}>
                      <Stack gap={8}>
                        <Inline justify="between" align="center">
                          <Text variant="cap">Direct Board Note to #{activeChannel?.name}</Text>
                          <Button
                            size="compact"
                            emphasis="quiet"
                            type="button"
                            onClick={() => setBoardPostOpen(false)}
                          >
                            Cancel
                          </Button>
                        </Inline>
                        <Inline gap={8}>
                          <TextField
                            label="Board note"
                            hiddenLabel
                            placeholder={`Post as Board Chairman to #${activeChannel?.name ?? "channel"}...`}
                            value={channelDraft}
                            onChange={(e) => setChannelDraft(e.target.value)}
                          />
                          <Button
                            size="compact"
                            emphasis="filled"
                            tone="brand"
                            type="submit"
                            pending={postingChannel}
                            disabled={!channelDraft.trim()}
                          >
                            Post
                          </Button>
                        </Inline>
                      </Stack>
                    </form>
                  </Surface>
                )}
              </div>
            </Stack>
          </section>
        </div>
      </div>
    );
  }

  return (
    <div className="sd-reading-column">
      <Stack gap={16}>
        <Inline justify="between" align="center" gap={12} wrap>
          <SegmentedControl
            label="Briefings view"
            value={filter}
            onValueChange={(v) => setFilter(v as BriefingsFilter)}
            options={[
              { id: "all", label: "All Briefings" },
              { id: "decisions", label: `Needs Decision (${pendingDecisions.length})` },
              { id: "resolved", label: "Resolved" },
              { id: "channels", label: "Team Channels" },
            ]}
          />
          <Text variant="help">Use j / k to move · Click Direct CEO to set new goals</Text>
        </Inline>

        {(filter === "all" || filter === "decisions") && pendingDecisions.length > 0 && (
          <Stack gap={12}>
            <span className="sd-kicker">Pending Approvals ({pendingDecisions.length})</span>
            {pendingDecisions.map((item, idx) => {
              const paths = extractRepoPaths(`${item.title} ${item.description ?? ""}`);
              return (
                <article
                  key={item.work_id}
                  className="sd-decision-panel yg-decision-card"
                  style={
                    selectedIndex === idx ? { borderColor: "var(--yg-brand-ink)" } : undefined
                  }
                >
                  <Inline justify="between" align="center" gap={8}>
                    <Badge tone="warning" dot={false}>
                      Needs approval
                    </Badge>
                    <Text variant="help">
                      Proposed by {humanActorName(item.assignee_id, data.agents)}
                    </Text>
                  </Inline>
                  <Heading level={3}>{item.title}</Heading>
                  {item.description && <Text>{item.description}</Text>}
                  <dl className="sd-impact-dl">
                    <dt>What changes</dt>
                    <dd>Approves this deliverable and authorizes the team to proceed.</dd>
                    <dt>Stays untouched</dt>
                    <dd>Company Charter, policies, and unrelated employee work remain unchanged.</dd>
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
                      onClick={() => void handleDecision(item, "open")}
                    >
                      Request changes
                    </Button>
                    <Button
                      size="compact"
                      emphasis="filled"
                      tone="brand"
                      pending={busyDecisionId === item.work_id}
                      onClick={() => void handleDecision(item, "done")}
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
          </Stack>
        )}

        {filter === "decisions" && pendingDecisions.length === 0 && (
          <div className="sd-briefing-card">
            <EmptyResult empty="All clear — no decisions waiting for your approval." />
          </div>
        )}

        {filter === "all" && (
          <Stack gap={12}>
            <span className="sd-kicker">Executive Updates</span>
            {executiveBriefings.length === 0 ? (
              <div className="sd-briefing-card">
                <EmptyResult empty="No executive briefings yet." />
              </div>
            ) : (
              executiveBriefings.map((card, idx) => {
                const senderName = humanActorName(card.briefing.sender_id, data.agents);
                const senderId = card.briefing.sender_id.startsWith("agent:")
                  ? card.briefing.sender_id.slice(6)
                  : "ceo";
                const cleanText = cleanBriefingCopy(card.briefing.body);
                const focused = selectedIndex === pendingDecisions.length + idx;
                return (
                  <article
                    key={card.id}
                    className="sd-briefing-card"
                    style={focused ? { borderColor: "var(--yg-brand-ink)" } : undefined}
                  >
                    <div className="sd-briefing-head">
                      <Inline gap={8} align="center">
                        <AgentAvatar agent={avatarForAgent(senderId)} size={26} state="ready" />
                        <Text className="sd-label">{senderName}</Text>
                        <Badge tone="neutral" dot={false}>
                          Executive Briefing
                        </Badge>
                      </Inline>
                      <Text variant="help" className="sd-tabular">
                        {formatNsTime(card.briefing.created_at_ns)}
                      </Text>
                    </div>

                    <Text className="sd-briefing-body">{cleanText}</Text>

                    {card.artifacts.length > 0 && (
                      <div className="sd-artifact-chips">
                        {card.artifacts.map((p) => (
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

                    {card.replies.map((reply) => (
                      <div key={reply.message_id} className="sd-inline-directive-reply">
                        <Stack gap={4}>
                          <Inline justify="between" align="center">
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
                        placeholder="Comment or issue follow-up direction..."
                        value={inlineDrafts[card.id] ?? ""}
                        onChange={(e) =>
                          setInlineDrafts((prev) => ({ ...prev, [card.id]: e.target.value }))
                        }
                      />
                      <Button
                        size="compact"
                        emphasis="soft"
                        type="submit"
                        pending={sendingId === card.id}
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
                {resolvedItems.map((item) => (
                  <ListRow
                    key={item.work_id}
                    title={item.title}
                    description={`Completed by ${humanActorName(item.assignee_id, data.agents)}`}
                    trailing={
                      <Badge tone="success" dot={false}>
                        Approved
                      </Badge>
                    }
                  />
                ))}
              </List>
            )}
          </Stack>
        )}
      </Stack>
    </div>
  );
}
