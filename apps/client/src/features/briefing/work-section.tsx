import {
  Badge,
  Button,
  ButtonGroup,
  Card,
  Dialog,
  EmptyResult,
  Heading,
  List,
  ListRow,
  Notice,
  Stack,
  Text,
  Textarea,
  TextField,
  type Tone,
} from "@openboa/yogurt";
import { WorkEvent } from "@openboa/yogurt/agent-kit";
import { type FormEvent, useRef, useState } from "react";
import type {
  AgentSummaryItem,
  CompletedWorkSummary,
  ControlPlaneEvent,
  CreateWorkInput,
  WorkStatus,
  WorkSummary,
} from "../../api/types";
import { formatShortTimestamp } from "../../shared/money";

interface WorkSectionProps {
  readonly completedWork: readonly CompletedWorkSummary[];
  readonly workItems: readonly WorkSummary[];
  readonly workTruncated: boolean;
  readonly agents: readonly AgentSummaryItem[];
  readonly events: readonly ControlPlaneEvent[];
  readonly onCreateWork: (input: CreateWorkInput) => Promise<void>;
  readonly onSteerWork: (workId: string, note: string) => Promise<void>;
  readonly onCancelWork: (workId: string, reason: string) => Promise<void>;
}

const WORK_STATUS_TONE: Record<WorkStatus, Tone> = {
  queued: "neutral",
  running: "brand",
  waiting: "warning",
  blocked: "danger",
  done: "success",
  failed: "danger",
  cancelled: "neutral",
};

const ACTIVE_STATUSES = new Set<WorkStatus>(["queued", "running", "waiting", "blocked"]);

function eventStateFromType(t: string): "running" | "ready" | "waiting" | "failed" | "done" {
  if (/failed|blocked/.test(t)) {
    return "failed";
  }
  if (/resolved|completed|done|cancelled/.test(t)) {
    return "done";
  }
  return t.includes("resumed")
    ? "ready"
    : /proposal|waiting|paused/.test(t)
      ? "waiting"
      : "running";
}

/** Active work queue, recent verified completions, and live attributed Control Plane events. */
export function WorkSection({
  completedWork,
  workItems,
  workTruncated,
  agents,
  events,
  onCreateWork,
  onSteerWork,
  onCancelWork,
}: WorkSectionProps) {
  const [createOpen, setCreateOpen] = useState(false);
  const [title, setTitle] = useState("");
  const [instructions, setInstructions] = useState("");
  const [agentSlug, setAgentSlug] = useState("");
  const [steerTarget, setSteerTarget] = useState<WorkSummary | null>(null);
  const [steerNote, setSteerNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [boardError, setBoardError] = useState<string | null>(null);
  const [createError, setCreateError] = useState<string | null>(null);
  const [steerError, setSteerError] = useState<string | null>(null);
  const inFlightRef = useRef(false);

  const activeItems = workItems.filter((item) => ACTIVE_STATUSES.has(item.status));
  const agentNames = new Map(agents.map((ag) => [ag.agent_id, `${ag.name} (${ag.slug})`]));

  async function runAction(
    fn: () => Promise<void>,
    setError: (msg: string | null) => void,
    fallback: string,
  ): Promise<boolean> {
    if (inFlightRef.current) {
      return false;
    }
    inFlightRef.current = true;
    setBusy(true);
    setError(null);
    try {
      await fn();
      return true;
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : fallback);
      return false;
    } finally {
      inFlightRef.current = false;
      setBusy(false);
    }
  }

  async function handleCreateSubmit(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    const cleanTitle = title.trim();
    const cleanInst = instructions.trim();
    if (!cleanTitle || !cleanInst) {
      return;
    }
    const slug = agentSlug.trim();
    const payload: CreateWorkInput = {
      title: cleanTitle,
      instructions: cleanInst,
      ...(slug ? { agent_slug: slug } : {}),
    };
    if (await runAction(() => onCreateWork(payload), setCreateError, "Unable to create work.")) {
      setTitle("");
      setInstructions("");
      setAgentSlug("");
      setCreateOpen(false);
    }
  }

  async function handleSteerSubmit(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    const note = steerNote.trim();
    if (steerTarget === null || !note) {
      return;
    }
    const targetId = steerTarget.work_id;
    if (
      await runAction(() => onSteerWork(targetId, note), setSteerError, "Unable to steer work.")
    ) {
      setSteerNote("");
      setSteerTarget(null);
    }
  }

  return (
    <div className="sd-two-col">
      <Stack gap={16}>
        <Card
          title="Work Board"
          description="Active and recently completed work items."
          headerAction={
            <Button
              emphasis="soft"
              size="compact"
              onClick={() => {
                setCreateError(null);
                setCreateOpen(true);
              }}
            >
              Direct work
            </Button>
          }
        >
          <Stack gap={16}>
            {boardError !== null && (
              <Notice title="Work action failed" tone="danger">
                {boardError}
              </Notice>
            )}
            {workTruncated && (
              <Notice title="Active list truncated" tone="warning">
                Showing the first 200 items in at least one active status bucket.
              </Notice>
            )}
            <Heading level={3}>Active ({activeItems.length})</Heading>
            {activeItems.length === 0 ? (
              <EmptyResult
                title="No active work"
                description="Company workers are idle at $0 compute."
              />
            ) : (
              <List label="Active work items" divided>
                {activeItems.map((item) => {
                  const owner = item.agent_id
                    ? (agentNames.get(item.agent_id) ?? item.agent_id)
                    : "Unclaimed board";
                  return (
                    <ListRow
                      key={item.work_id}
                      title={item.title}
                      inlineMeta={<Badge tone={WORK_STATUS_TONE[item.status]}>{item.status}</Badge>}
                      description={`${owner} · ${item.work_id} · Updated ${formatShortTimestamp(item.updated_at)}`}
                      actions={
                        <ButtonGroup label={`Actions for ${item.title}`}>
                          <Button
                            emphasis="quiet"
                            size="compact"
                            disabled={busy}
                            onClick={() => {
                              setSteerError(null);
                              setSteerTarget(item);
                              setSteerNote("");
                            }}
                          >
                            Steer
                          </Button>
                          <Button
                            emphasis="quiet"
                            tone="danger"
                            size="compact"
                            disabled={busy}
                            onClick={() =>
                              void runAction(
                                () => onCancelWork(item.work_id, "Cancelled from Founder Briefing"),
                                setBoardError,
                                "Unable to cancel work item.",
                              )
                            }
                          >
                            Cancel
                          </Button>
                        </ButtonGroup>
                      }
                    />
                  );
                })}
              </List>
            )}

            <Heading level={3}>Recent verified completions ({completedWork.length})</Heading>
            {completedWork.length === 0 ? (
              <Text variant="meta">No completed work recorded yet.</Text>
            ) : (
              <List label="Completed work items" divided>
                {completedWork.map((item) => (
                  <ListRow
                    key={item.work_id}
                    title={item.title}
                    inlineMeta={<Badge tone="success">done</Badge>}
                    description={item.work_id}
                    trailing={<Text variant="meta">{formatShortTimestamp(item.completed_at)}</Text>}
                  />
                ))}
              </List>
            )}
          </Stack>
        </Card>
      </Stack>

      <Card
        title="Live Control Plane Log"
        description="Observed SQLite and runtime events streamed over authenticated SSE."
      >
        {events.length === 0 ? (
          <EmptyResult
            title="Quiet stream"
            description="New work transitions, proposals, and settlements appear here as they happen."
          />
        ) : (
          <Stack gap={8}>
            {events.map((ev) => {
              const uid = `${ev.event_id}|${ev.event_type}|${ev.occurred_at}|${ev.summary}`;
              return (
                <WorkEvent
                  key={uid}
                  variant="log"
                  event={{
                    id: uid,
                    kind: "routine",
                    title: ev.event_type,
                    detail: ev.summary,
                    time: formatShortTimestamp(ev.occurred_at || null),
                    ...(ev.occurred_at ? { dateTime: ev.occurred_at } : {}),
                    state: eventStateFromType(ev.event_type),
                  }}
                />
              );
            })}
          </Stack>
        )}
      </Card>

      <Dialog
        open={createOpen}
        onOpenChange={(open) => {
          setCreateOpen(open);
          if (!open) {
            setCreateError(null);
          }
        }}
        title="Direct new work"
        description="Create one founder-origin work item on the Work Board."
      >
        <form onSubmit={(event) => void handleCreateSubmit(event)}>
          <Stack gap={16}>
            {createError !== null && (
              <Notice title="Unable to create work" tone="danger">
                {createError}
              </Notice>
            )}
            <TextField
              id="sd-work-title"
              label="Title"
              value={title}
              onChange={(event) => setTitle(event.currentTarget.value)}
              placeholder="Short outcome summary"
            />
            <TextField
              id="sd-work-agent"
              label="Target agent slug (optional)"
              value={agentSlug}
              onChange={(event) => setAgentSlug(event.currentTarget.value)}
              placeholder={agents[0]?.slug ?? "Leave blank for unclaimed board"}
            />
            <Textarea
              id="sd-work-instructions"
              label="Instructions"
              rows={4}
              value={instructions}
              onChange={(event) => setInstructions(event.currentTarget.value)}
              placeholder="State objective, verification criteria, and boundaries."
            />
            <div className="sd-dialog-actions">
              <Button emphasis="quiet" type="button" onClick={() => setCreateOpen(false)}>
                Cancel
              </Button>
              <Button
                tone="brand"
                type="submit"
                pending={busy}
                disabled={title.trim() === "" || instructions.trim() === ""}
              >
                Create work
              </Button>
            </div>
          </Stack>
        </form>
      </Dialog>

      <Dialog
        open={steerTarget !== null}
        onOpenChange={(open) => {
          if (!open) {
            setSteerTarget(null);
            setSteerError(null);
          }
        }}
        title={steerTarget ? `Steer: ${steerTarget.title}` : "Steer work"}
        description="Append an authoritative founder steering note to the active work item."
      >
        <form onSubmit={(event) => void handleSteerSubmit(event)}>
          <Stack gap={16}>
            {steerError !== null && (
              <Notice title="Unable to steer work" tone="danger">
                {steerError}
              </Notice>
            )}
            <Textarea
              id="sd-steer-note"
              label="Steering note"
              rows={3}
              value={steerNote}
              onChange={(event) => setSteerNote(event.currentTarget.value)}
            />
            <div className="sd-dialog-actions">
              <Button emphasis="quiet" type="button" onClick={() => setSteerTarget(null)}>
                Cancel
              </Button>
              <Button tone="brand" type="submit" pending={busy} disabled={steerNote.trim() === ""}>
                Send steering note
              </Button>
            </div>
          </Stack>
        </form>
      </Dialog>
    </div>
  );
}
