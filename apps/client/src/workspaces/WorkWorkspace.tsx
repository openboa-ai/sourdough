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
import { useInfiniteQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import type { CursorPage } from "../api/client";
import type { SessionEventItem, SessionItem, TaskItem, TriggerItem } from "../api/types";
import { formatMicrosUsd, formatUtcShort } from "../state/format";
import { useSovereignNode } from "../state/nodeStore";

interface WorkCursorList<T> {
  readonly items: readonly T[];
  readonly isPending: boolean;
  readonly isError: boolean;
  readonly error: Error | null;
  readonly hasMore: boolean;
  readonly loadingMore: boolean;
  readonly refetch: () => void;
  readonly loadMore: () => void;
}

const INITIAL_CURSOR: string | null = null;
const EMPTY_PAGE = { items: [], next_cursor: null, has_more: false } as const;

function useWorkCursorList<T>(
  companyId: string | null,
  queryKey: readonly unknown[],
  enabled: boolean,
  fetcher: (
    cid: string,
    opts: { cursor: string | null; limit: number; signal: AbortSignal },
  ) => Promise<CursorPage<T>>,
): WorkCursorList<T> {
  const query = useInfiniteQuery({
    queryKey,
    enabled: enabled && companyId !== null,
    initialPageParam: INITIAL_CURSOR,
    queryFn: ({ pageParam, signal }) =>
      companyId
        ? fetcher(companyId, { cursor: pageParam, limit: 50, signal })
        : Promise.resolve(EMPTY_PAGE),
    getNextPageParam: (pg) => (pg.has_more ? pg.next_cursor : undefined),
  });
  return {
    items: (query.data?.pages ?? []).flatMap((pg) => pg.items),
    isPending: query.isPending,
    isError: query.isError,
    error: query.error,
    hasMore: query.hasNextPage,
    loadingMore: query.isFetchingNextPage,
    refetch: () => void query.refetch(),
    loadMore: () => void query.fetchNextPage(),
  };
}

function WorkQueryGate<T>(p: {
  readonly query: WorkCursorList<T>;
  readonly label: string;
  readonly children: ReactNode;
}) {
  if (p.query.isError) {
    return (
      <Notice
        title={`Unable to load ${p.label}`}
        tone="danger"
        action={
          <Button emphasis="quiet" size="compact" onClick={p.query.refetch}>
            Retry
          </Button>
        }
      >
        {p.query.error?.message ?? `Failed to load ${p.label} from Sovereign Node.`}
      </Notice>
    );
  }
  if (p.query.isPending) {
    return (
      <Surface variant="raised" className="sd-panel">
        <Text variant="meta">{`Loading ${p.label}…`}</Text>
      </Surface>
    );
  }
  return <>{p.children}</>;
}

function WorkPaginationFooter<T>(p: { readonly query: WorkCursorList<T>; readonly label: string }) {
  if (!p.query.hasMore) return null;
  return (
    <Inline justify="between" align="center" wrap gap={8}>
      <Text variant="meta">{`Partial coverage: more ${p.label} available.`}</Text>
      <Button
        emphasis="quiet"
        size="compact"
        pending={p.query.loadingMore}
        onClick={p.query.loadMore}
      >
        {`Load more ${p.label}`}
      </Button>
    </Inline>
  );
}

function taskTone(status: string): "success" | "warning" | "danger" | "neutral" {
  if (status === "done") return "success";
  if (status === "waiting_human" || status === "blocked") return "warning";
  if (status === "cancelled") return "danger";
  return "neutral";
}

function TasksTab(p: {
  readonly tasksQ: WorkCursorList<TaskItem>;
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly onSteer: (taskId: string, message: string) => Promise<boolean>;
  readonly onCancel: (taskId: string) => void;
  readonly onUndo: (taskId: string) => void;
}) {
  const [steerTaskId, setSteerTaskId] = useState<string | null>(null);
  const [steerText, setSteerText] = useState("");
  const [steerBusy, setSteerBusy] = useState(false);

  const submitSteer = async () => {
    if (steerBusy || !steerTaskId || !steerText.trim()) return;
    setSteerBusy(true);
    try {
      if (await p.onSteer(steerTaskId, steerText.trim())) {
        setSteerText("");
        setSteerTaskId(null);
      }
    } finally {
      setSteerBusy(false);
    }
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
              disabled={p.isPaused || p.isDisconnected || steerBusy}
              pending={steerBusy}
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
        {p.tasksQ.items.length === 0 ? (
          <EmptyResult
            title="No tasks recorded"
            description="Launch a goal from Briefing or schedule a Trigger."
          />
        ) : (
          <Stack gap={12}>
            <List label="Company tasks" divided>
              {p.tasksQ.items.map((t) => (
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
                            disabled={p.isPaused || p.isDisconnected}
                            onClick={() => setSteerTaskId(t.task_id)}
                          >
                            Steer
                          </Button>
                          <Button
                            emphasis="quiet"
                            size="compact"
                            tone="danger"
                            disabled={p.isDisconnected}
                            onClick={() => p.onCancel(t.task_id)}
                          >
                            Cancel
                          </Button>
                        </>
                      ) : t.rollback_ref !== null && t.reverted_at === null ? (
                        <Button
                          emphasis="quiet"
                          size="compact"
                          tone="danger"
                          disabled={p.isDisconnected}
                          onClick={() => p.onUndo(t.task_id)}
                        >
                          Undo
                        </Button>
                      ) : null}
                    </ButtonGroup>
                  }
                />
              ))}
            </List>
            <WorkPaginationFooter query={p.tasksQ} label="tasks" />
          </Stack>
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
  sessionsQ,
  selectedSessionId,
  eventsQ,
  onSelectSession,
}: {
  readonly sessionsQ: WorkCursorList<SessionItem>;
  readonly selectedSessionId: string | null;
  readonly eventsQ: WorkCursorList<SessionEventItem>;
  readonly onSelectSession: (id: string) => void;
}) {
  return (
    <div className="sd-split-pane">
      <Surface variant="raised" className="sd-panel">
        {sessionsQ.items.length === 0 ? (
          <EmptyResult title="No sessions" description="Sessions spawn when tasks run." />
        ) : (
          <Stack gap={12}>
            <List label="Durable sessions" divided>
              {sessionsQ.items.map((s) => (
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
            <WorkPaginationFooter query={sessionsQ} label="sessions" />
          </Stack>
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
            <WorkQueryGate query={eventsQ} label="session events">
              <List label="Session events" divided>
                {eventsQ.items.map((ev) => (
                  <ListRow
                    key={`${ev.session_id}:${String(ev.event_seq)}`}
                    title={`#${String(ev.event_seq)} ${ev.event_type}`}
                    description={`${ev.provenance} · ${formatMicrosUsd(ev.cost_micros)} · ${formatUtcShort(ev.created_at)}`}
                  />
                ))}
              </List>
              <WorkPaginationFooter query={eventsQ} label="session events" />
            </WorkQueryGate>
          )}
        </Stack>
      </Surface>
    </div>
  );
}

function TriggersTab({
  triggersQ,
  isPaused,
  isDisconnected,
  onTriggerAction,
}: {
  readonly triggersQ: WorkCursorList<TriggerItem>;
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly onTriggerAction: (triggerId: string, action: "fire" | "pause" | "resume") => void;
}) {
  return (
    <Surface variant="raised" className="sd-panel">
      {triggersQ.items.length === 0 ? (
        <EmptyResult
          title="No triggers configured"
          description="Default P3 learning triggers are provisioned automatically with each Agent."
        />
      ) : (
        <Stack gap={12}>
          <List label="Scheduled triggers" divided>
            {triggersQ.items.map((tr) => (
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
          <WorkPaginationFooter query={triggersQ} label="triggers" />
        </Stack>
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

  const tasksQ = useWorkCursorList<TaskItem>(
    companyId,
    ["company", companyId, "tasks"],
    true,
    (c, o) => client.listTasks(c, o),
  );
  const sessionsQ = useWorkCursorList<SessionItem>(
    companyId,
    ["company", companyId, "sessions"],
    true,
    (c, o) => client.listSessions(c, o),
  );
  const eventsQ = useWorkCursorList<SessionEventItem>(
    companyId,
    ["company", companyId, "session-events", selectedSessionId],
    selectedSessionId !== null,
    (c, o) =>
      selectedSessionId
        ? client.listSessionEvents(c, selectedSessionId, o)
        : Promise.resolve(EMPTY_PAGE),
  );
  const triggersQ = useWorkCursorList<TriggerItem>(
    companyId,
    ["company", companyId, "triggers"],
    true,
    (c, o) => client.listTriggers(c, o),
  );

  if (!activeCompany) {
    return <EmptyResult title="No active company" description="Select a company to view work." />;
  }

  const runWorkAction = (promise: Promise<unknown>, fallback: string) =>
    void promise
      .then(() => refreshAll())
      .catch((err: unknown) => setWorkNotice(err instanceof Error ? err.message : fallback));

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
            count: tasksQ.items.length,
            panel: (
              <WorkQueryGate query={tasksQ} label="tasks">
                <TasksTab
                  tasksQ={tasksQ}
                  isPaused={isPaused}
                  isDisconnected={isDisconnected}
                  onSteer={async (taskId, message) => {
                    setWorkNotice(null);
                    try {
                      await client.steerTask(activeCompany.company_id, taskId, message);
                      await refreshAll();
                      return true;
                    } catch (err: unknown) {
                      setWorkNotice(err instanceof Error ? err.message : "Steer failed.");
                      return false;
                    }
                  }}
                  onCancel={(id) =>
                    runWorkAction(client.cancelTask(activeCompany.company_id, id), "Cancel failed.")
                  }
                  onUndo={(id) =>
                    runWorkAction(
                      client.undoTask(activeCompany.company_id, id, null),
                      "Undo failed.",
                    )
                  }
                />
              </WorkQueryGate>
            ),
          },
          {
            id: "sessions",
            label: "Sessions",
            count: sessionsQ.items.length,
            panel: (
              <WorkQueryGate query={sessionsQ} label="sessions">
                <SessionsTab
                  sessionsQ={sessionsQ}
                  selectedSessionId={selectedSessionId}
                  eventsQ={eventsQ}
                  onSelectSession={setSelectedSessionId}
                />
              </WorkQueryGate>
            ),
          },
          {
            id: "triggers",
            label: "Triggers",
            count: triggersQ.items.length,
            panel: (
              <WorkQueryGate query={triggersQ} label="triggers">
                <TriggersTab
                  triggersQ={triggersQ}
                  isPaused={isPaused}
                  isDisconnected={isDisconnected}
                  onTriggerAction={(id, action) =>
                    runWorkAction(
                      client.triggerAction(activeCompany.company_id, id, action),
                      "Trigger action failed.",
                    )
                  }
                />
              </WorkQueryGate>
            ),
          },
        ]}
      />
    </Stack>
  );
}
