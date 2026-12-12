import {
  Badge,
  Button,
  ButtonGroup,
  EmptyResult,
  Heading,
  Inline,
  List,
  ListRow,
  Notice,
  Stack,
  Surface,
  Tabs,
  Text,
  TextField,
} from "@openboa/yogurt";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { SessionEventItem, SessionItem, TaskItem, TriggerItem } from "../api/types";
import { formatMicrosUsd, formatUtcShort } from "../state/format";
import { useSovereignNode } from "../state/nodeStore";

function taskTone(status: string): "success" | "warning" | "danger" | "neutral" {
  if (status === "done") return "success";
  if (status === "waiting_human" || status === "blocked") return "warning";
  if (status === "cancelled") return "danger";
  return "neutral";
}

function TasksTab({
  tasks,
  isPaused,
  isDisconnected,
  onSteer,
  onCancel,
  onUndo,
}: {
  readonly tasks: readonly TaskItem[];
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly onSteer: (taskId: string, message: string) => Promise<void>;
  readonly onCancel: (taskId: string) => void;
  readonly onUndo: (taskId: string) => void;
}) {
  const [steerTaskId, setSteerTaskId] = useState<string | null>(null);
  const [steerText, setSteerText] = useState("");

  const submitSteer = async () => {
    if (!steerTaskId || !steerText.trim()) return;
    await onSteer(steerTaskId, steerText.trim());
    setSteerText("");
    setSteerTaskId(null);
  };

  return (
    <Stack gap={12}>
      {steerTaskId ? (
        <Surface variant="raised" className="sd-panel">
          <Inline gap={8} align="end" wrap>
            <div className="sd-grow">
              <TextField
                label={`Steer task ${steerTaskId}`}
                value={steerText}
                onChange={(e) => setSteerText(e.target.value)}
                placeholder="Direction for the owning agent..."
              />
            </div>
            <Button
              emphasis="filled"
              tone="brand"
              disabled={isPaused || isDisconnected}
              onClick={() => void submitSteer()}
            >
              Send Steer
            </Button>
            <Button emphasis="quiet" onClick={() => setSteerTaskId(null)}>
              Cancel
            </Button>
          </Inline>
        </Surface>
      ) : null}

      <Surface variant="raised" className="sd-panel">
        {tasks.length === 0 ? (
          <EmptyResult
            title="No tasks recorded"
            description="Launch a goal from Briefing or schedule a Trigger."
          />
        ) : (
          <List label="Company tasks" divided>
            {tasks.map((t) => (
              <ListRow
                key={t.task_id}
                title={t.title}
                description={`P${String(t.priority_lane)} · ${t.git_branch} · ${formatUtcShort(t.created_at)}`}
                inlineMeta={<Badge tone={taskTone(t.status)}>{t.status}</Badge>}
                actions={
                  <ButtonGroup label={`Task ${t.task_id} actions`}>
                    {t.status !== "done" && t.status !== "cancelled" ? (
                      <>
                        <Button
                          emphasis="soft"
                          size="compact"
                          disabled={isPaused || isDisconnected}
                          onClick={() => setSteerTaskId(t.task_id)}
                        >
                          Steer
                        </Button>
                        <Button
                          emphasis="quiet"
                          size="compact"
                          tone="danger"
                          disabled={isDisconnected}
                          onClick={() => onCancel(t.task_id)}
                        >
                          Cancel
                        </Button>
                      </>
                    ) : t.rollback_ref !== null && t.reverted_at === null ? (
                      <Button
                        emphasis="quiet"
                        size="compact"
                        tone="danger"
                        disabled={isDisconnected}
                        onClick={() => onUndo(t.task_id)}
                      >
                        Undo
                      </Button>
                    ) : null}
                  </ButtonGroup>
                }
              />
            ))}
          </List>
        )}
      </Surface>
    </Stack>
  );
}

function sessionTone(status: string): "success" | "warning" | "danger" | "neutral" {
  if (status === "completed") return "success";
  if (status === "waiting_proposal" || status === "waiting_async") return "warning";
  if (status === "failed" || status === "cancelled") return "danger";
  return "neutral";
}

function shortSessionLabel(sessionId: string): string {
  if (sessionId.length <= 16) return sessionId;
  return `${sessionId.slice(0, 8)}…${sessionId.slice(-6)}`;
}

function SessionsTab({
  sessions,
  selectedSessionId,
  events,
  onSelectSession,
}: {
  readonly sessions: readonly SessionItem[];
  readonly selectedSessionId: string | null;
  readonly events: readonly SessionEventItem[];
  readonly onSelectSession: (id: string) => void;
}) {
  return (
    <div className="sd-split-pane">
      <Surface variant="raised" className="sd-panel">
        {sessions.length === 0 ? (
          <EmptyResult title="No sessions" description="Sessions spawn when tasks run." />
        ) : (
          <List label="Durable sessions" divided>
            {sessions.map((s) => (
              <ListRow
                key={s.session_id}
                title={shortSessionLabel(s.session_id)}
                description={`${s.isolation_scope} · ${String(s.turn_count)} turns · ${formatMicrosUsd(s.cost_micros)}`}
                inlineMeta={<Badge tone={sessionTone(s.status)}>{s.status}</Badge>}
                current={s.session_id === selectedSessionId}
                onActivate={() => onSelectSession(s.session_id)}
              />
            ))}
          </List>
        )}
      </Surface>

      <Surface variant="raised" className="sd-panel">
        <Stack gap={8}>
          <Heading level={4}>
            {selectedSessionId ? `Journal: ${selectedSessionId}` : "Session Journal"}
          </Heading>
          {selectedSessionId === null ? (
            <Text variant="meta">
              Select a session to inspect append-only events (non-hijacking read order).
            </Text>
          ) : (
            <List label="Session events" divided>
              {events.map((ev) => (
                <ListRow
                  key={`${ev.session_id}:${String(ev.event_seq)}`}
                  title={`#${String(ev.event_seq)} ${ev.event_type}`}
                  description={`${ev.provenance} · ${formatMicrosUsd(ev.cost_micros)} · ${formatUtcShort(ev.created_at)}`}
                />
              ))}
            </List>
          )}
        </Stack>
      </Surface>
    </div>
  );
}

function TriggersTab({
  triggers,
  isPaused,
  isDisconnected,
  onTriggerAction,
}: {
  readonly triggers: readonly TriggerItem[];
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly onTriggerAction: (triggerId: string, action: "fire" | "pause" | "resume") => void;
}) {
  return (
    <Surface variant="raised" className="sd-panel">
      {triggers.length === 0 ? (
        <EmptyResult
          title="No triggers configured"
          description="Default P3 learning triggers are provisioned automatically with each Agent."
        />
      ) : (
        <List label="Scheduled triggers" divided>
          {triggers.map((tr) => (
            <ListRow
              key={tr.trigger_id}
              title={`${tr.kind} (P${String(tr.priority_lane)}) · ${tr.trigger_id.slice(0, 14)}`}
              description={`Fires today: ${String(tr.fires_today)} · Next: ${formatUtcShort(tr.next_fire_at)}${tr.paused_reason ? ` · ${tr.paused_reason}` : ""}`}
              inlineMeta={
                <Badge tone={tr.status === "active" ? "success" : "warning"}>{tr.status}</Badge>
              }
              actions={
                <ButtonGroup label={`Trigger ${tr.trigger_id} controls`}>
                  <Button
                    emphasis="soft"
                    size="compact"
                    disabled={isPaused || isDisconnected}
                    onClick={() => onTriggerAction(tr.trigger_id, "fire")}
                  >
                    Fire
                  </Button>
                  <Button
                    emphasis="quiet"
                    size="compact"
                    disabled={isDisconnected}
                    onClick={() =>
                      onTriggerAction(tr.trigger_id, tr.status === "active" ? "pause" : "resume")
                    }
                  >
                    {tr.status === "active" ? "Pause" : "Resume"}
                  </Button>
                </ButtonGroup>
              }
            />
          ))}
        </List>
      )}
    </Surface>
  );
}

export function WorkWorkspace() {
  const { client, activeCompany, connectionStatus, refreshAll } = useSovereignNode();
  const [tab, setTab] = useState("tasks");
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);
  const [workNotice, setWorkNotice] = useState<string | null>(null);

  const companyId = activeCompany?.company_id ?? null;
  const isPaused = activeCompany?.paused ?? false;
  const isDisconnected = connectionStatus === "disconnected";

  const tasksQuery = useQuery({
    queryKey: ["company", companyId, "tasks"],
    enabled: companyId !== null,
    queryFn: async ({ signal }) =>
      companyId ? (await client.listTasks(companyId, { signal })).items : [],
  });

  const sessionsQuery = useQuery({
    queryKey: ["company", companyId, "sessions"],
    enabled: companyId !== null,
    queryFn: async ({ signal }) =>
      companyId ? (await client.listSessions(companyId, { signal })).items : [],
  });

  const eventsQuery = useQuery({
    queryKey: ["company", companyId, "session-events", selectedSessionId],
    enabled: companyId !== null && selectedSessionId !== null,
    queryFn: async ({ signal }) =>
      companyId && selectedSessionId
        ? (await client.listSessionEvents(companyId, selectedSessionId, { signal })).items
        : [],
  });

  const triggersQuery = useQuery({
    queryKey: ["company", companyId, "triggers"],
    enabled: companyId !== null,
    queryFn: async ({ signal }) =>
      companyId ? (await client.listTriggers(companyId, { signal })).items : [],
  });

  if (!activeCompany) {
    return <EmptyResult title="No active company" description="Select a company to view work." />;
  }

  const tasks = tasksQuery.data ?? [];
  const sessions = sessionsQuery.data ?? [];
  const triggers = triggersQuery.data ?? [];

  return (
    <Stack gap={16} className="sd-surface-stack">
      {workNotice ? (
        <Notice title="Work Update" tone="danger">
          {workNotice}
        </Notice>
      ) : null}

      <Tabs
        label="Work views"
        value={tab}
        onValueChange={setTab}
        items={[
          {
            id: "tasks",
            label: "Tasks",
            count: tasks.length,
            panel: (
              <TasksTab
                tasks={tasks}
                isPaused={isPaused}
                isDisconnected={isDisconnected}
                onSteer={async (taskId, message) => {
                  setWorkNotice(null);
                  try {
                    await client.steerTask(activeCompany.company_id, taskId, message);
                    await refreshAll();
                  } catch (err: unknown) {
                    setWorkNotice(err instanceof Error ? err.message : "Steer failed.");
                  }
                }}
                onCancel={(taskId) =>
                  void client
                    .cancelTask(activeCompany.company_id, taskId)
                    .then(() => refreshAll())
                    .catch((err: unknown) =>
                      setWorkNotice(err instanceof Error ? err.message : "Cancel failed."),
                    )
                }
                onUndo={(taskId) =>
                  void client
                    .undoTask(activeCompany.company_id, taskId, null)
                    .then(() => refreshAll())
                    .catch((err: unknown) =>
                      setWorkNotice(err instanceof Error ? err.message : "Undo failed."),
                    )
                }
              />
            ),
          },
          {
            id: "sessions",
            label: "Sessions",
            count: sessions.length,
            panel: (
              <SessionsTab
                sessions={sessions}
                selectedSessionId={selectedSessionId}
                events={eventsQuery.data ?? []}
                onSelectSession={setSelectedSessionId}
              />
            ),
          },
          {
            id: "triggers",
            label: "Triggers",
            count: triggers.length,
            panel: (
              <TriggersTab
                triggers={triggers}
                isPaused={isPaused}
                isDisconnected={isDisconnected}
                onTriggerAction={(id, action) =>
                  void client
                    .triggerAction(activeCompany.company_id, id, action)
                    .then(() => refreshAll())
                    .catch((err: unknown) =>
                      setWorkNotice(err instanceof Error ? err.message : "Trigger action failed."),
                    )
                }
              />
            ),
          },
        ]}
      />
    </Stack>
  );
}
