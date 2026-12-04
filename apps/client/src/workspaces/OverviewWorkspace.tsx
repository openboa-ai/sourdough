import { useCallback, useEffect, useMemo, useState } from "react";
import { AgentAvatar } from "@openboa/yogurt/agent-avatar";
import { AgentRow } from "@openboa/yogurt/agent-row";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { Card } from "@openboa/yogurt/card";
import { Composer } from "@openboa/yogurt/composer";
import { EmptyResult } from "@openboa/yogurt/empty-result";
import { List } from "@openboa/yogurt/list";
import { ListRow } from "@openboa/yogurt/list-row";
import { Message } from "@openboa/yogurt/message";
import { Notice } from "@openboa/yogurt/notice";
import { SegmentedControl } from "@openboa/yogurt/segmented-control";
import { Stack } from "@openboa/yogurt/stack";
import { Text } from "@openboa/yogurt/text";
import { PageHeader } from "@openboa/yogurt/top";
import { Transcript } from "@openboa/yogurt/transcript";
import { WorkEvent } from "@openboa/yogurt/work-event";
import type { MessageItem } from "../api/types";
import { useCompany } from "../state/companyStore";
import { avatarForAgent, formatMinorAmount, formatNsTime } from "../state/format";

type ExecutiveDispatchMode = "channel" | "follow_up" | "interrupt_redirect";

export function OverviewWorkspace() {
  const { client, data, refreshAll, setWorkspace, pushToast } = useCompany();
  const [execMessages, setExecMessages] = useState<MessageItem[]>([]);
  const [draft, setDraft] = useState("");
  const [mode, setMode] = useState<ExecutiveDispatchMode>("channel");
  const [sending, setSending] = useState(false);
  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);

  const ceoAgent = useMemo(
    () => data.agents.find((a) => a.agent_id === "ceo") ?? data.agents[0] ?? null,
    [data.agents],
  );
  const primaryChannel = useMemo(
    () =>
      data.channels.find((c) => c.name === "general") ??
      data.channels[0] ??
      null,
    [data.channels],
  );

  const loadExecutiveThread = useCallback(async () => {
    if (!client || !primaryChannel) return;
    try {
      const res = await client.callAction<{ messages: MessageItem[] }>("collab.read", {
        channel_id: primaryChannel.channel_id,
        mode: "history",
        limit: 40,
      });
      setExecMessages(res.messages ?? []);
    } catch {
      // Keep last known thread.
    }
  }, [client, primaryChannel]);

  useEffect(() => {
    void loadExecutiveThread();
  }, [loadExecutiveThread, data.pulseEvents.length]);

  const handleSendToExecutive = async ({ text }: { text: string; attachmentIds: string[] }) => {
    const clean = text.trim();
    if (!clean || !client || !ceoAgent) return;
    setSending(true);
    try {
      if (mode === "channel" && primaryChannel) {
        const mention = clean.includes(`@${ceoAgent.agent_id}`) ? clean : `@${ceoAgent.agent_id} ${clean}`;
        await client.callAction("collab.post", {
          channel_id: primaryChannel.channel_id,
          body: mention,
          mentions: [ceoAgent.agent_id],
        });
        pushToast(`Directive posted to #${primaryChannel.name} targeting @${ceoAgent.agent_id}.`);
        await loadExecutiveThread();
      } else {
        const steerMode = mode === "interrupt_redirect" ? "interrupt_redirect" : "follow_up";
        const res = await client.steerAgent(ceoAgent.agent_id, steerMode, clean);
        pushToast(
          steerMode === "interrupt_redirect"
            ? res.interrupted_shift_id
              ? `Interrupted ${res.interrupted_shift_id} and redirected @${ceoAgent.agent_id}.`
              : `Queued priority-0 redirect for @${ceoAgent.agent_id}.`
            : `Queued priority-0 follow-up directive for @${ceoAgent.agent_id}.`,
        );
      }
      setDraft("");
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Failed to dispatch executive directive.");
    } finally {
      setSending(false);
    }
  };

  const handleReconcile = async (connectorId: string, idempotencyKey: string) => {
    if (!client) return;
    const conn = data.connectors.find((c) => c.connector_id === connectorId);
    if (!conn) {
      pushToast("Connector record not found for outbox item.");
      return;
    }
    setReconcilingKey(idempotencyKey);
    try {
      const res = await client.reconcileConnector(conn.name, idempotencyKey);
      pushToast(`Reconciled ${conn.name}: ${res.outcome} (${res.state}).`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Reconciliation failed.");
    } finally {
      setReconcilingKey(null);
    }
  };

  const reviewItems = data.workItems.filter((w) => w.status === "in_review");
  const unknownOutbox = data.outbox.filter((o) => o.state === "outcome_unknown");
  const runningShiftByAgent = new Map(
    data.shifts.filter((s) => s.status === "running").map((s) => [s.agent_id, s]),
  );

  return (
    <Stack gap={24}>
      <div className="sd-page-head">
        <PageHeader
          eyebrow="Chairman · Executive Desk"
          title="Overview"
          detail="Communicate directly with your Executive Lead while internal channels, tasks, and ledger operations run autonomously."
        />
        <Button size="compact" emphasis="soft" onClick={() => void refreshAll()}>
          Refresh
        </Button>
      </div>

      <div className="sd-kpi-grid">
        <div className="sd-kpi-card">
          <Text variant="meta">Active Employees</Text>
          <span className="sd-kpi-value">{data.agents.filter((a) => a.status === "active").length}</span>
          <Text variant="meta">{runningShiftByAgent.size} active Shift(s)</Text>
        </div>
        <div className="sd-kpi-card">
          <Text variant="meta">Escalations &amp; Reviews</Text>
          <span className="sd-kpi-value">{reviewItems.length + unknownOutbox.length}</span>
          <Text variant="meta">
            {reviewItems.length} in review · {unknownOutbox.length} unknown outbox
          </Text>
        </div>
        <div className="sd-kpi-card">
          <Text variant="meta">Work Backlog</Text>
          <span className="sd-kpi-value">
            {data.workItems.filter((w) => w.status !== "done" && w.status !== "cancelled").length}
          </span>
          <Text variant="meta">{data.workItems.filter((w) => w.status === "done").length} completed</Text>
        </div>
        <div className="sd-kpi-card">
          <Text variant="meta">Variable API Spend</Text>
          <span className="sd-kpi-value">
            {formatMinorAmount(data.usageSummary?.total_api_cost_minor ?? 0, "USD", 6)}
          </span>
          <Text variant="meta">
            {((data.usageSummary?.total_input_tokens ?? 0) + (data.usageSummary?.total_output_tokens ?? 0)).toLocaleString()} tokens
          </Text>
        </div>
      </div>

      <div className="sd-grid-two">
        <Card
          title={ceoAgent ? `Executive Direct Line · ${ceoAgent.display_name} (@${ceoAgent.agent_id})` : "Executive Direct Line"}
          description="Your primary human-to-company channel. Delegate goals here and let your Executive coordinate specialists."
          headerAction={
            ceoAgent && (
              <Badge tone={runningShiftByAgent.has(ceoAgent.agent_id) ? "brand" : "success"} dot>
                {runningShiftByAgent.has(ceoAgent.agent_id) ? "In Shift" : "Ready"}
              </Badge>
            )
          }
        >
          <Stack gap={16}>
            <div className="sd-scroll-panel">
              {execMessages.length === 0 ? (
                <EmptyResult empty="No executive messages yet. Send your first directive below." />
              ) : (
                <Transcript label="Executive thread" revision={execMessages.length}>
                  {execMessages.map((msg) => {
                    const isBoard = msg.sender_id.startsWith("board:");
                    const senderAgent = msg.sender_id.replace(/^agent:/, "");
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

            <Stack gap={8}>
              <SegmentedControl
                label="Executive delivery mode"
                value={mode}
                onValueChange={(v) => setMode(v as ExecutiveDispatchMode)}
                options={[
                  { id: "channel", label: "Message @ceo" },
                  { id: "follow_up", label: "Priority Follow-up" },
                  { id: "interrupt_redirect", label: "Interrupt & Redirect" },
                ]}
              />

              {mode === "interrupt_redirect" && (
                <Notice tone="warning" title="Interrupt & Redirect revokes active CEO ShiftToken">
                  Any in-flight CEO Shift will be cancelled cooperatively and resumed immediately on your new directive.
                </Notice>
              )}

              <Composer
                label="Directive to Executive"
                placeholder={
                  mode === "channel"
                    ? "Assign an outcome or ask @ceo for status..."
                    : "Enter priority-0 Board steer directive for @ceo..."
                }
                value={draft}
                onValueChange={setDraft}
                onSend={(msg) => void handleSendToExecutive(msg)}
                pending={sending}
                sendTone={mode === "interrupt_redirect" ? "brand" : "neutral"}
                shortcutHint="Enter to send"
              />
            </Stack>
          </Stack>
        </Card>

        <Stack gap={16}>
          <Card
            title="Escalation & Approval Queue"
            description="Items requiring Board review, merge sign-off, or external reconciliation."
            headerAction={
              <Badge tone={reviewItems.length + unknownOutbox.length > 0 ? "warning" : "success"} dot={false}>
                {reviewItems.length + unknownOutbox.length} open
              </Badge>
            }
          >
            {reviewItems.length === 0 && unknownOutbox.length === 0 ? (
              <EmptyResult empty="All clear — no pending Board approvals or unresolved external calls." />
            ) : (
              <List label="Escalations" divided>
                {unknownOutbox.map((ob) => (
                  <ListRow
                    key={ob.outbox_id}
                    title={`Unresolved external action: ${ob.action_name}`}
                    description={`Key: ${ob.idempotency_key} · Actor: ${ob.actor_id}`}
                    trailing={<Badge tone="danger">outcome_unknown</Badge>}
                    actions={
                      <Button
                        size="compact"
                        tone="brand"
                        pending={reconcilingKey === ob.idempotency_key}
                        pendingLabel="Reconciling"
                        onClick={() => void handleReconcile(ob.connector_id, ob.idempotency_key)}
                      >
                        Reconcile
                      </Button>
                    }
                  />
                ))}
                {reviewItems.map((item) => (
                  <ListRow
                    key={item.work_id}
                    title={item.title}
                    description={`Assignee: ${item.assignee_id ?? "unassigned"} · Reviewer: ${item.reviewer_id ?? "Board"}`}
                    trailing={<Badge tone="warning">in_review</Badge>}
                    actions={
                      <Button size="compact" emphasis="soft" onClick={() => setWorkspace("work")}>
                        Review
                      </Button>
                    }
                  />
                ))}
              </List>
            )}
          </Card>

          <Card
            title="Autonomous Team Roster"
            description="Live presence from Control Plane Shifts."
            headerAction={
              <Button size="compact" emphasis="quiet" onClick={() => setWorkspace("team")}>
                Inspect team
              </Button>
            }
          >
            {data.agents.length === 0 ? (
              <EmptyResult empty="No employees registered." />
            ) : (
              <List label="Employees" divided>
                {data.agents.map((ag) => {
                  const isWorking = runningShiftByAgent.has(ag.agent_id);
                  return (
                    <AgentRow
                      key={ag.agent_id}
                      agent={{
                        id: ag.agent_id,
                        name: ag.display_name,
                        role: `@${ag.agent_id} · ${ag.provider}`,
                        state: ag.status !== "active" ? "blocked" : isWorking ? "working" : "ready",
                        art: avatarForAgent(ag.agent_id),
                        preview: ag.mission,
                      }}
                      onSelect={() => setWorkspace("team")}
                    />
                  );
                })}
              </List>
            )}
          </Card>

          <Card
            title="Live Company Pulse"
            description="Real-time scrubbed events from Port 5 SSE stream."
          >
            {data.pulseEvents.length === 0 ? (
              <EmptyResult empty="Listening for live company events..." />
            ) : (
              <List label="Live pulse events" divided>
                {data.pulseEvents.slice(0, 8).map((ev) => (
                  <WorkEvent
                    key={ev.event_id}
                    event={{
                      id: ev.event_id,
                      kind: ev.event_type.startsWith("work.")
                        ? "task"
                        : ev.event_type.startsWith("timer.")
                          ? "routine"
                          : "handoff",
                      title: ev.event_type,
                      detail: `${ev.actor_id ?? ev.source ?? "system"} · ${ev.resource_ref ?? ""}`,
                      time: formatNsTime(ev.occurred_at_ns),
                      state: ev.event_type.includes("unknown") ? "waiting" : "done",
                    }}
                  />
                ))}
              </List>
            )}
          </Card>
        </Stack>
      </div>
    </Stack>
  );
}
