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
import { WorkDetailSheet } from "../components/WorkDetailSheet";
import { approveWorkProposal, useCompany } from "../state/companyStore";
import {
  activeAgentsOnly,
  agentDisplayName,
  avatarPropsForAgent,
  hasBoardOpenElicitation,
  humanActorName,
  humanCron,
  humanOutcomeStatus,
  humanWorkHealth,
  humanWorkStatus,
  isBoardEscalatedWork,
  isInternalPeerReview,
} from "../state/format";

type WorkTab = "decisions" | "triage" | "active" | "done" | "schedules";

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
  const decisionItems = useMemo(
    () =>
      data.workItems.filter(
        (w) => isBoardEscalatedWork(w, data.agents) || hasBoardOpenElicitation(w),
      ),
    [data.workItems, data.agents],
  );
  const triageItems = useMemo(
    () => data.workItems.filter((w) => w.status === "triage"),
    [data.workItems],
  );
  const activeItems = useMemo(
    () =>
      data.workItems.filter(
        (w) =>
          w.status === "open" ||
          w.status === "in_progress" ||
          w.status === "blocked" ||
          (w.status === "needs_input" && !hasBoardOpenElicitation(w)) ||
          isInternalPeerReview(w, data.agents),
      ),
    [data.workItems, data.agents],
  );
  const doneItems = useMemo(
    () => data.workItems.filter((w) => w.status === "done" || w.status === "cancelled"),
    [data.workItems],
  );

  const [tab, setTab] = useState<WorkTab>(() =>
    decisionItems.length > 0 ? "decisions" : triageItems.length > 0 ? "triage" : "active",
  );
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [expectedOutcome, setExpectedOutcome] = useState("");
  const [kind, setKind] = useState<"initiative" | "work">("initiative");
  const [assigneeId, setAssigneeId] = useState("ceo");
  const [creating, setCreating] = useState(false);
  const [updatingId, setUpdatingId] = useState<string | null>(null);
  const [feedbackId, setFeedbackId] = useState<string | null>(null);
  const [feedbackText, setFeedbackText] = useState("");
  const [pendingApproveItem, setPendingApproveItem] = useState<WorkItem | null>(null);
  const [inspectedWorkId, setInspectedWorkId] = useState<string | null>(null);

  const visibleWork =
    tab === "decisions"
      ? decisionItems
      : tab === "triage"
        ? triageItems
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
        kind,
        title: title.trim(),
        description: description.trim() || undefined,
        expected_outcome: expectedOutcome.trim() || undefined,
        assignee_id: assigneeId || "ceo",
        reviewer_id: "board:owner",
        priority: 1,
      });
      setTitle("");
      setDescription("");
      setExpectedOutcome("");
      setKind("initiative");
      setAssigneeId("ceo");
      onCreateOpenChange(false);
      pushToast(`Delegated ${kind} to ${humanActorName(assigneeId || "ceo", data.agents)}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not create work item.");
    } finally {
      setCreating(false);
    }
  };

  const handleTriageDecision = async (item: WorkItem, nextStatus: "open" | "cancelled") => {
    if (!client) return;
    setUpdatingId(item.work_id);
    try {
      await client.callAction("work.update", {
        work_id: item.work_id,
        expected_version: item.version,
        status: nextStatus,
      });
      pushToast(
        nextStatus === "open"
          ? `Accepted "${item.title}" into active work.`
          : `Declined "${item.title}".`,
      );
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update triage item.");
    } finally {
      setUpdatingId(null);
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
              { id: "decisions", label: `Needs Decision (${decisionItems.length})` },
              { id: "triage", label: `Triage (${triageItems.length})` },
              { id: "active", label: `Initiatives & Active (${activeItems.length})` },
              { id: "done", label: `Outcomes & Done (${doneItems.length})` },
              { id: "schedules", label: `Routines (${data.timers.length})` },
            ]}
          />
        </Inline>

        {tab === "schedules" ? (
          <Card
            title="Recurring Routines"
            description="Exception-based schedules executed autonomously without generating routine tickets."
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
              tab === "decisions"
                ? "Awaiting Board Decision"
                : tab === "triage"
                  ? "Triage Intake"
                  : tab === "done"
                    ? "Completed Work & Outcomes"
                    : "Initiatives & Active Work"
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
                    const isBoardElicit = hasBoardOpenElicitation(item);
                    const healthBadge = humanWorkHealth(item.health);
                    const outcomeBadge = humanOutcomeStatus(item.outcome_status);
                    const st = isBoardElicit
                      ? { label: "Question for Board", tone: "warning" as const }
                      : isPeerReview
                        ? { label: "Peer review", tone: "neutral" as const }
                        : tab === "done" && outcomeBadge
                          ? outcomeBadge
                          : item.kind === "initiative" && healthBadge
                            ? healthBadge
                            : humanWorkStatus(item.status);
                    const assigneeName = humanActorName(item.assignee_id, data.agents);
                    const reviewerName = item.reviewer_id
                      ? humanActorName(item.reviewer_id, data.agents)
                      : null;
                    const parentTitle =
                      item.parent_title ??
                      (item.parent_id ? workById.get(item.parent_id)?.title ?? item.parent_id : null);
                    const blockersCount = item.blocked_by_count ?? item.blocked_by?.length ?? 0;
                    const depsCount = item.dependents?.length ?? 0;
                    const children = item.children ?? [];
                    const doneChildren = children.filter((c) => c.status === "done").length;
                    const dagParts: string[] = [];
                    if (item.kind === "initiative") dagParts.push("Initiative");
                    if (parentTitle) dagParts.push(`Under ${parentTitle}`);
                    if (children.length > 0) dagParts.push(`${doneChildren}/${children.length} done`);
                    if (blockersCount > 0) dagParts.push(`Blocked by ${blockersCount}`);
                    if (depsCount > 0) dagParts.push(`Unblocks ${depsCount}`);
                    if ((item.follows_up ?? []).length > 0) dagParts.push("Follow-up");
                    const dagSuffix = dagParts.length > 0 ? ` · ${dagParts.join(" · ")}` : "";

                    return (
                      <div key={item.work_id}>
                        <ListRow
                          title={item.title}
                          description={
                            (item.outcome_summary
                              ? `${assigneeName} · ${item.outcome_summary}`
                              : isPeerReview && reviewerName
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
                          onActivate={() => setInspectedWorkId(item.work_id)}
                          actions={
                            item.status === "triage" ? (
                              <Inline gap={6}>
                                <Button
                                  size="compact"
                                  emphasis="quiet"
                                  disabled={updatingId === item.work_id}
                                  onClick={() => void handleTriageDecision(item, "cancelled")}
                                >
                                  Decline
                                </Button>
                                <Button
                                  size="compact"
                                  emphasis="filled"
                                  tone="brand"
                                  pending={updatingId === item.work_id}
                                  onClick={() => void handleTriageDecision(item, "open")}
                                >
                                  Accept
                                </Button>
                              </Inline>
                            ) : isBoardReview ? (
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
                            ) : (
                              <Button
                                size="compact"
                                emphasis="quiet"
                                onClick={() => setInspectedWorkId(item.work_id)}
                              >
                                {isBoardElicit ? "Answer" : tab === "done" ? "Outcome" : "Inspect"}
                              </Button>
                            )
                          }
                        />
                        {feedbackId === item.work_id && (
                          <div
                            className="sd-inline-comment-form"
                            style={{ padding: "8px 16px 12px" }}
                          >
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

      <WorkDetailSheet workId={inspectedWorkId} onClose={() => setInspectedWorkId(null)} />

      <Sheet
        open={createOpen}
        onOpenChange={onCreateOpenChange}
        title="Delegate company initiative"
        description="Assign an objective with a measurable expected outcome to your Executive Lead, who decomposes it across autonomous specialists."
      >
        <form onSubmit={(e) => void handleCreate(e)}>
          <Stack gap={16}>
            <Select
              label="Work type"
              value={kind}
              onValueChange={(v) => setKind(v as "initiative" | "work")}
              options={[
                { id: "initiative", label: "Initiative (multi-step goal)" },
                { id: "work", label: "Work item (single deliverable)" },
              ]}
            />
            <TextField
              label="Title"
              placeholder="e.g. Prepare quarterly Board operating review"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              required
            />
            <Textarea
              label="Context and acceptance criteria"
              placeholder="Describe what done looks like..."
              rows={3}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
            <TextField
              label="Expected business outcome (optional)"
              placeholder="e.g. Verified trial balance and >= 95% reconciliation coverage"
              value={expectedOutcome}
              onChange={(e) => setExpectedOutcome(e.target.value)}
            />
            <div className="sd-override-box">
              <DisclosureRow label="Emergency Board override (assign directly to a specialist)">
                <Stack gap={8}>
                  <Text variant="help">
                    By default, new goals are owned by your Executive Lead (`ceo`). Expand only to
                    route a task directly to a specialist.
                  </Text>
                  <Select
                    label="Direct owner override"
                    value={assigneeId}
                    onValueChange={setAssigneeId}
                    options={activeAgents.map((ag) => ({
                      id: ag.agent_id,
                      label: agentDisplayName(ag),
                    }))}
                  />
                </Stack>
              </DisclosureRow>
            </div>
            <ButtonGroup label="Create work actions" justify="end">
              <Button emphasis="quiet" type="button" onClick={() => onCreateOpenChange(false)}>
                Cancel
              </Button>
              <Button
                emphasis="filled"
                tone="brand"
                type="submit"
                pending={creating}
                disabled={!title.trim()}
              >
                {assigneeId === "ceo" ? "Delegate to CEO" : "Create override task"}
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
