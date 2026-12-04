import { useCallback, useEffect, useState } from "react";
import { AgentAvatar } from "@openboa/yogurt/agent-avatar";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { Card } from "@openboa/yogurt/card";
import { Composer } from "@openboa/yogurt/composer";
import { EmptyResult } from "@openboa/yogurt/empty-result";
import { Inline } from "@openboa/yogurt/inline";
import { List } from "@openboa/yogurt/list";
import { ListRow } from "@openboa/yogurt/list-row";
import { Message } from "@openboa/yogurt/message";
import { Notice } from "@openboa/yogurt/notice";
import { Sheet } from "@openboa/yogurt/sheet";
import { Stack } from "@openboa/yogurt/stack";
import { Switch } from "@openboa/yogurt/switch";
import { Text } from "@openboa/yogurt/text";
import { PageHeader } from "@openboa/yogurt/top";
import { Transcript } from "@openboa/yogurt/transcript";
import type { MessageItem } from "../api/types";
import { useCompany } from "../state/companyStore";
import { avatarForAgent, formatNsTime } from "../state/format";

export function ChannelsWorkspace() {
  const { client, data, pushToast } = useCompany();
  const [selectedChannelId, setSelectedChannelId] = useState<string>("");
  const [messages, setMessages] = useState<MessageItem[]>([]);
  const [loadingMsgs, setLoadingMsgs] = useState(false);
  const [boardOverride, setBoardOverride] = useState(false);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [threadRootId, setThreadRootId] = useState<number | null>(null);
  const [threadMessages, setThreadMessages] = useState<MessageItem[]>([]);

  const activeChannel =
    data.channels.find((c) => c.channel_id === selectedChannelId) ?? data.channels[0] ?? null;

  const loadMessages = useCallback(async () => {
    if (!client || !activeChannel) return;
    setLoadingMsgs(true);
    try {
      const res = await client.callAction<{ messages: MessageItem[] }>("collab.read", {
        channel_id: activeChannel.channel_id,
        mode: "history",
        limit: 80,
      });
      setMessages(res.messages ?? []);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Failed to load channel messages.");
    } finally {
      setLoadingMsgs(false);
    }
  }, [client, activeChannel, pushToast]);

  useEffect(() => {
    void loadMessages();
  }, [loadMessages, data.pulseEvents.length]);

  const openThread = async (rootId: number) => {
    if (!client) return;
    setThreadRootId(rootId);
    try {
      const res = await client.callAction<{ messages: MessageItem[] }>("collab.read", {
        mode: "thread",
        thread_root_id: rootId,
        limit: 50,
      });
      setThreadMessages(res.messages ?? []);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Failed to load thread.");
    }
  };

  const handleBoardPost = async ({ text }: { text: string; attachmentIds: string[] }) => {
    const clean = text.trim();
    if (!clean || !client || !activeChannel) return;
    setSending(true);
    try {
      await client.callAction("collab.post", {
        channel_id: activeChannel.channel_id,
        body: clean,
      });
      setDraft("");
      pushToast(`Board override message posted to #${activeChannel.name}.`);
      await loadMessages();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Failed to post message.");
    } finally {
      setSending(false);
    }
  };

  const rootMessages = messages.filter((m) => m.thread_root_id === null);
  const replyCountByRoot = new Map<number, number>();
  for (const m of messages) {
    if (m.thread_root_id !== null) {
      replyCountByRoot.set(m.thread_root_id, (replyCountByRoot.get(m.thread_root_id) ?? 0) + 1);
    }
  }

  return (
    <Stack gap={24}>
      <div className="sd-page-head">
        <PageHeader
          eyebrow="Autonomous Observability"
          title="Channels"
          detail="Transparent read-only observation of internal employee conversations. Enable Board Override only when direct intervention is required."
        />
        <Switch
          label="Board Override: Post directly"
          checked={boardOverride}
          onCheckedChange={setBoardOverride}
        />
      </div>

      <div className="sd-grid-split">
        <Card title="Company Channels" density="compact">
          {data.channels.length === 0 ? (
            <EmptyResult empty="No channels created yet." />
          ) : (
            <List label="Channels" divided>
              {data.channels.map((ch) => (
                <ListRow
                  key={ch.channel_id}
                  title={`#${ch.name}`}
                  description={ch.topic || ch.kind}
                  current={activeChannel?.channel_id === ch.channel_id}
                  trailing={<Badge tone="neutral" dot={false}>{ch.kind}</Badge>}
                  onActivate={() => setSelectedChannelId(ch.channel_id)}
                />
              ))}
            </List>
          )}
        </Card>

        <Card
          title={activeChannel ? `#${activeChannel.name}` : "Select a channel"}
          description={activeChannel?.topic || "Internal autonomous team channel."}
          headerAction={
            <Inline gap={8} align="center">
              <Badge tone={boardOverride ? "warning" : "neutral"} dot={false}>
                {boardOverride ? "Board write enabled" : "Read-only observer"}
              </Badge>
              <Button size="compact" emphasis="soft" onClick={() => void loadMessages()}>
                Refresh
              </Button>
            </Inline>
          }
        >
          <Stack gap={16}>
            {boardOverride && (
              <Notice tone="warning" title="Direct Board channel override active">
                Normal directives belong in Overview (@ceo). Direct channel posts target mentioned employees immediately.
              </Notice>
            )}

            <div className="sd-scroll-panel">
              {loadingMsgs && messages.length === 0 ? (
                <Text variant="help">Loading messages...</Text>
              ) : rootMessages.length === 0 ? (
                <EmptyResult empty="No messages recorded in this channel yet." />
              ) : (
                <Transcript label="Channel transcript" revision={messages.length}>
                  {rootMessages.map((msg) => {
                    const isBoard = msg.sender_id.startsWith("board:");
                    const senderAgent = msg.sender_id.replace(/^agent:/, "");
                    const replies = replyCountByRoot.get(msg.message_id) ?? 0;
                    return (
                      <Message
                        key={msg.message_id}
                        speaker={isBoard ? "Board Chairman" : msg.sender_id}
                        variant={isBoard ? "sent" : "received"}
                        time={formatNsTime(msg.created_at_ns)}
                        avatar={
                          !isBoard ? (
                            <AgentAvatar
                              agent={avatarForAgent(senderAgent)}
                              state="ready"
                              size={28}
                              animated={false}
                            />
                          ) : undefined
                        }
                        actions={
                          replies > 0 ? (
                            <Button
                              size="compact"
                              emphasis="quiet"
                              onClick={() => void openThread(msg.message_id)}
                            >
                              View {replies} {replies === 1 ? "reply" : "replies"}
                            </Button>
                          ) : undefined
                        }
                      >
                        <Text as="p" variant="body">
                          {msg.body}
                        </Text>
                      </Message>
                    );
                  })}
                </Transcript>
              )}
            </div>

            {boardOverride && activeChannel && (
              <Composer
                label={`Post to #${activeChannel.name}`}
                placeholder={`Post directly into #${activeChannel.name}...`}
                value={draft}
                onValueChange={setDraft}
                onSend={(m) => void handleBoardPost(m)}
                pending={sending}
              />
            )}
          </Stack>
        </Card>
      </div>

      <Sheet
        open={threadRootId !== null}
        onOpenChange={(open) => {
          if (!open) setThreadRootId(null);
        }}
        title={threadRootId ? `Thread #${threadRootId}` : "Thread"}
        description="Single-level thread history."
      >
        <Stack gap={12}>
          {threadMessages.length === 0 ? (
            <EmptyResult empty="No replies in this thread." />
          ) : (
            <Transcript label="Thread replies" revision={threadMessages.length}>
              {threadMessages.map((msg) => (
                <Message
                  key={msg.message_id}
                  speaker={msg.sender_id}
                  variant={msg.sender_id.startsWith("board:") ? "sent" : "received"}
                  time={formatNsTime(msg.created_at_ns)}
                >
                  <Text as="p" variant="body">
                    {msg.body}
                  </Text>
                </Message>
              ))}
            </Transcript>
          )}
        </Stack>
      </Sheet>
    </Stack>
  );
}
