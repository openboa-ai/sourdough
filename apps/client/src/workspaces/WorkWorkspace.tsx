import { useMemo, useState, type FormEvent } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  ButtonGroup,
  Card,
  DisclosureRow,
  EmptyResult,
  Inline,
  List,
  ListRow,
  SegmentedControl,
  Select,
  Sheet,
  Stack,
  Text,
  TextField,
  Textarea,
} from "@openboa/yogurt";
import type { WorkItem } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  activeAgentsOnly,
  avatarPropsForAgent,
  humanActorName,
  humanCron,
  humanWorkStatus,
  isBoardEscalatedWork,
  isInternalPeerReview,
} from "../state/format";

type WorkTab = "review" | "exceptions" | "active" | "done" | "schedules";

export function WorkWorkspace({
  createOpen,
  onCreateOpenChange,
}: {
  createOpen: boolean;
  onCreateOpenChange: (open: boolean) => void;
}) {
  const {
    client,
    data,
    openEmployeeDesk,
    openDiffReview,
    loadMoreWork,
    refreshAll,
    pushToast,
  } = useCompany();

  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const reviewItems = useMemo(
    () => data.workItems.filter((w) => isBoardEscalatedWork(w, data.agents)),
    [data.workItems, data.agents],
  );
  const exceptionItems = useMemo(
    () => data.workItems.filter((w) => w.status === "blocked"),
    [data.workItems],
  );
  const activeItems = useMemo(
    () =>
      data.workItems.filter(
        (w) =>
          w.status === "open" ||
          w.status === "in_progress" ||
          isInternalPeerReview(w, data.agents),
      ),
    [data.workItems, data.agents],
  );
  const doneItems = useMemo(
    () => data.workItems.filter((w) => w.status === "done" || w.status === "cancelled"),
    [data.workItems],
  );

  // Default to Needs Approval if escalations exist, else Exceptions if blocked, else Active (Q2)
  const [tab, setTab] = useState<WorkTab>(() =>
    reviewItems.length > 0 ? "review" : exceptionItems.length > 0 ? "exceptions" : "active",
  );
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [assigneeId, setAssigneeId] = useState("ceo");
  const [creating, setCreating] = useState(false);
  const [updatingId, setUpdatingId] = useState<string | null>(null);
  const [feedbackId, setFeedbackId] = useState<string | null>(null);
  const [feedbackText, setFeedbackText] = useState("");
  const [pendingApproveItem, setPendingApproveItem] = useState<WorkItem | null>(null);

  const visibleWork =
    tab === "review"
      ? reviewItems
      : tab === "exceptions"
        ? exceptionItems
        : tab === "done"
          ? doneItems
          : activeItems;

  const workById = useMemo(
    () => new Map(data.workItems.map((w) => [w.work_id, w])),
    [data.workItems],
  );

  const handleCreate = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !title.trim()) return;
    setCreating(true);
    try {
      await client.callAction("work.create", {
        title: title.trim(),
        description: description.trim() || undefined,
        assignee_id: assigneeId || "ceo",
        reviewer_id: "board:owner",
        priority: 1,
      });
      setTitle("");
      setDescription("");
      setAssigneeId("ceo");
      onCreateOpenChange(false);
      pushToast(`Delegated goal to ${humanActorName(assigneeId || "ceo", data.agents)}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not create work item.");
    } finally {
      setCreating(false);
    }
  };

  const handleApprove = async (item: WorkItem) => {
    if (!client) return;
    setUpdatingId(item.work_id);
    try {
      const { publishedBranch } = await approveWorkProposal(client, item);
      pushToast(
        publishedBranch
          ? `Merged ${publishedBranch} and approved "${item.title}".`
          : `Approved "${item.title}".`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not approve deliverable.");
    } finally {
      setUpdatingId(null);
    }
  };

  const handleRequestChanges = async (item: WorkItem) => {
    if (!client || !feedbackText.trim()) return;
    setUpdatingId(item.work_id);
    try {
      await client.callAction("work.update", {
        work_id: item.work_id,
        expected_version: item.version,
        status: "open",
        review_feedback: feedbackText.trim(),
      });
      setFeedbackId(null);
      setFeedbackText("");
      pushToast(`Sent revision feedback on "${item.title}".`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not send feedback.");
    } finally {
      setUpdatingId(null);
    }
  };

  return (
    <div className="sd-stage-inner">
      <Stack gap={16}>
        <Inline justify="between" align="center" gap={12} wrap>
          <SegmentedControl
            label="Work filter"
            value={tab}
            onValueChange={(v) => setTab(v as WorkTab)}
            options={[
              { id: "review", label: `Needs Approval (${reviewItems.length})` },
              { id: "exceptions", label: `Exceptions (${exceptionItems.length})` },
              { id: "active", label: `Active (${activeItems.length})` },
              { id: "done", label: `Completed (${doneItems.length})` },
              { id: "schedules", label: `Schedules (${data.timers.length})` },
            ]}
          />
        </Inline>

        {tab === "schedules" ? (
          <Card
            title="Recurring Routines"
            description="Autonomous schedules executed without manual intervention."
          >
            {data.timers.length === 0 ? (
              <EmptyResult empty="No scheduled routines configured yet." />
            ) : (
              <List label="Scheduled routines" divided>
                {data.timers.map((tm) => (
                  <ListRow
                    key={tm.timer_id}
                    title={tm.label.replace(/[-_]+/g, " ")}
                    description={`${humanActorName(tm.agent_id, data.agents)} · ${humanCron(tm.cron_expr)}`}
                    leading={
                      <AgentAvatar
                        {...avatarPropsForAgent(tm.agent_id, data.agents)}
                        size={24}
                        state="ready"
                      />
                    }
                    trailing={
                      <Badge tone="neutral" dot={false}>
                        {tm.status}
                      </Badge>
                    }
                    onActivate={() => openEmployeeDesk(tm.agent_id)}
                  />
                ))}
              </List>
            )}
          </Card>
        ) : (
          <Card
            title={
              tab === "review"
                ? "Awaiting Board Approval"
                : tab === "exceptions"
                  ? "Blocked & Exception Work"
                  : tab === "done"
                    ? "Completed Outcomes"
                    : "Active Company Initiatives"
            }
          >
            {visibleWork.length === 0 ? (
              <EmptyResult empty="No work items in this queue." />
            ) : (
              <Stack gap={12}>
                <List label="Work items" divided>
                  {visibleWork.map((item) => {
                    const isPeerReview = isInternalPeerReview(item, data.agents);
                    const isBoardReview = isBoardEscalatedWork(item, data.agents);
                    const st = isPeerReview
                      ? { label: "Peer review", tone: "neutral" as const }
                      : humanWorkStatus(item.status);
                    const assigneeName = humanActorName(item.assignee_id, data.agents);
                    const reviewerName = item.reviewer_id
                      ? humanActorName(item.reviewer_id, data.agents)
                      : null;
                    const parentTitle = item.parent_id
                      ? workById.get(item.parent_id)?.title ?? item.parent_id
                      : null;
                    const blockersCount = item.blocked_by_count ?? item.blocked_by?.length ?? 0;
                    const depsCount = item.dependents?.length ?? 0;
                    const dagParts: string[] = [];
                    if (parentTitle) dagParts.push(`Goal: ${parentTitle}`);
                    if (blockersCount > 0) dagParts.push(`Blocked by ${blockersCount}`);
                    if (depsCount > 0) dagParts.push(`Unblocks ${depsCount}`);
                    const dagSuffix = dagParts.length > 0 ? ` · ${dagParts.join(" · ")}` : "";

                    return (
                      <div key={item.work_id}>
                        <ListRow
                          title={item.title}
                          description={
                            (isPeerReview && reviewerName
                              ? `${assigneeName} → ${reviewerName} (autonomous peer review)`
                              : item.description
                                ? `${assigneeName} · ${item.description}`
                                : `Owned by ${assigneeName}`) + dagSuffix
                          }
                          leading={
                            item.assignee_id ? (
                              <AgentAvatar
                                {...avatarPropsForAgent(item.assignee_id, data.agents)}
                                size={24}
                                state={item.status === "in_progress" ? "working" : "ready"}
                              />
                            ) : undefined
                          }
                          trailing={
                            <Badge tone={st.tone} dot={false}>
                              {st.label}
                            </Badge>
                          }
                          actions={
                            isBoardReview ? (
                              <Inline gap={6}>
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
                                  disabled={updatingId === item.work_id}
                                  onClick={() => {
                                    setFeedbackId((cur) =>
                                      cur === item.work_id ? null : item.work_id,
                                    );
                                    setFeedbackText("");
                                  }}
                                >
                                  Request changes
                                </Button>
                                <Button
                                  size="compact"
                                  emphasis="filled"
                                  tone="brand"
                                  pending={updatingId === item.work_id}
                                  onClick={() => setPendingApproveItem(item)}
                                >
                                  Approve
                                </Button>
                              </Inline>
                            ) : item.assignee_id ? (
                              <Button
                                size="compact"
                                emphasis="quiet"
                                onClick={() => openEmployeeDesk(item.assignee_id!)}
                              >
                                Desk
                              </Button>
                            ) : undefined
                          }
                        />
                        {feedbackId === item.work_id && (
                          <div className="sd-inline-comment-form" style={{ padding: "8px 16px 12px" }}>
                            <TextField
                              label="Revision feedback"
                              hiddenLabel
                              size="compact"
                              placeholder={`Explain what ${assigneeName} should revise...`}
                              value={feedbackText}
                              onChange={(e) => setFeedbackText(e.target.value)}
                            />
                            <Button
                              size="compact"
                              emphasis="filled"
                              tone="brand"
                              pending={updatingId === item.work_id}
                              disabled={!feedbackText.trim()}
                              onClick={() => void handleRequestChanges(item)}
                            >
                              Send feedback
                            </Button>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </List>
                {data.workNextCursor && (
                  <Inline justify="center">
                    <Button size="compact" emphasis="soft" onClick={() => void loadMoreWork()}>
                      Load more work items
                    </Button>
                  </Inline>
                )}
              </Stack>
            )}
          </Card>
        )}
      </Stack>

      <Sheet
        open={createOpen}
        onOpenChange={onCreateOpenChange}
        title="Delegate company goal"
        description="Assign an objective to your Executive Lead, who breaks it into sub-tasks across your autonomous specialists."
      >
        <form onSubmit={(e) => void handleCreate(e)}>
          <Stack gap={16}>
            <TextField
              label="Outcome title"
              placeholder="e.g. Prepare quarterly Board operating review"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              required
            />
            <Textarea
              label="Context and acceptance criteria"
              placeholder="Describe what done looks like..."
              rows={4}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
            <div className="sd-override-box">
              <DisclosureRow label="Emergency Board override (assign directly to a specialist)">
                <Stack gap={8}>
                  <Text variant="help">
                    By default, new goals are owned by your Executive Lead (`ceo`). Expand only to route a task directly to a specialist.
                  </Text>
                  <Select
                    label="Direct owner override"
                    value={assigneeId}
                    onValueChange={setAssigneeId}
                    options={activeAgents.map((ag) => ({
                      id: ag.agent_id,
                      label: ag.display_name,
                    }))}
                  />
                </Stack>
              </DisclosureRow>
            </div>
            <ButtonGroup label="Create work actions" justify="end">
              <Button
                emphasis="quiet"
                type="button"
                onClick={() => onCreateOpenChange(false)}
              >
                Cancel
              </Button>
              <Button
                emphasis="filled"
                tone="brand"
                type="submit"
                pending={creating}
                disabled={!title.trim()}
              >
                {assigneeId === "ceo" ? "Delegate goal to CEO" : "Create override task"}
              </Button>
            </ButtonGroup>
          </Stack>
        </form>
      </Sheet>

      <ConsequenceConfirmDialog
        open={pendingApproveItem !== null}
        onOpenChange={(open) => {
          if (!open) setPendingApproveItem(null);
        }}
        title={pendingApproveItem ? `Approve "${pendingApproveItem.title}"?` : "Approve proposal?"}
        whatChanges={(() => {
          const branch = (pendingApproveItem?.links ?? [])
            .map((l) => l.replace(/^branch:/, ""))
            .find((l) => l.startsWith("work/"));
          return branch
            ? `Atomically merges branch ${branch} into main before marking this deliverable complete.`
            : "Marks this deliverable approved and unblocks dependent tasks.";
        })()}
        whatStaysUntouched="Company Charter, policies, and unrelated employee work remain unchanged."
        confirmLabel="Approve proposal"
        tone="brand"
        technicalDetails={
          pendingApproveItem
            ? [
                { label: "Work ID", value: pendingApproveItem.work_id },
                { label: "Version", value: String(pendingApproveItem.version) },
              ]
            : undefined
        }
        onConfirm={async () => {
          if (!pendingApproveItem) return;
          const target = pendingApproveItem;
          setPendingApproveItem(null);
          await handleApprove(target);
        }}
      />
    </div>
  );
}
