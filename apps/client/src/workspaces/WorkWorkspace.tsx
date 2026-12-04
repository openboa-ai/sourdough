import { useMemo, useState, type FormEvent } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  ButtonGroup,
  Card,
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
import { approveWorkProposal, useCompany } from "../state/companyStore";
import { avatarForAgent, humanActorName, humanCron, humanWorkStatus } from "../state/format";

type WorkTab = "review" | "active" | "done" | "schedules";

export function WorkWorkspace({
  createOpen,
  onCreateOpenChange,
}: {
  createOpen: boolean;
  onCreateOpenChange: (open: boolean) => void;
}) {
  const { client, data, openEmployeeDesk, refreshAll, pushToast } = useCompany();

  const [tab, setTab] = useState<WorkTab>("active");
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [assigneeId, setAssigneeId] = useState("ceo");
  const [creating, setCreating] = useState(false);
  const [updatingId, setUpdatingId] = useState<string | null>(null);

  const reviewItems = useMemo(
    () => data.workItems.filter((w) => w.status === "in_review"),
    [data.workItems],
  );
  const activeItems = useMemo(
    () =>
      data.workItems.filter(
        (w) => w.status === "open" || w.status === "in_progress" || w.status === "blocked",
      ),
    [data.workItems],
  );
  const doneItems = useMemo(
    () => data.workItems.filter((w) => w.status === "done" || w.status === "cancelled"),
    [data.workItems],
  );

  const visibleWork = tab === "review" ? reviewItems : tab === "done" ? doneItems : activeItems;

  const handleCreate = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !title.trim()) return;
    setCreating(true);
    try {
      await client.callAction("work.create", {
        title: title.trim(),
        description: description.trim() || undefined,
        assignee_id: assigneeId || undefined,
        priority: 1,
      });
      setTitle("");
      setDescription("");
      onCreateOpenChange(false);
      pushToast("Created work item and assigned to company backlog.");
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not create work item.");
    } finally {
      setCreating(false);
    }
  };

  const handleTransition = async (item: WorkItem, nextStatus: "done" | "open") => {
    if (!client) return;
    setUpdatingId(item.work_id);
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
        pushToast(`Reopened "${item.title}".`);
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update work item.");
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
              { id: "active", label: `Active (${activeItems.length})` },
              { id: "review", label: `Needs Approval (${reviewItems.length})` },
              { id: "done", label: `Completed (${doneItems.length})` },
              { id: "schedules", label: `Schedules (${data.timers.length})` },
            ]}
          />
          <Text variant="help">
            Autonomous work items and recurring routines tracked across the company.
          </Text>
        </Inline>

        {tab === "schedules" ? (
          <Card title="Recurring Routines" description="Autonomous schedules executed without manual intervention.">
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
                      <AgentAvatar agent={avatarForAgent(tm.agent_id)} size={24} state="ready" />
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
                : tab === "done"
                  ? "Completed Outcomes"
                  : "Active Company Initiatives"
            }
          >
            {visibleWork.length === 0 ? (
              <EmptyResult empty="No work items in this queue." />
            ) : (
              <List label="Work items" divided>
                {visibleWork.map((item) => {
                  const st = humanWorkStatus(item.status);
                  const assigneeName = humanActorName(item.assignee_id, data.agents);
                  return (
                    <ListRow
                      key={item.work_id}
                      title={item.title}
                      description={
                        item.description
                          ? `${assigneeName} · ${item.description}`
                          : `Assigned to ${assigneeName}`
                      }
                      leading={
                        item.assignee_id ? (
                          <AgentAvatar
                            agent={avatarForAgent(item.assignee_id)}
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
                        item.status === "in_review" ? (
                          <Inline gap={6}>
                            <Button
                              size="compact"
                              emphasis="soft"
                              disabled={updatingId === item.work_id}
                              onClick={() => void handleTransition(item, "open")}
                            >
                              Request changes
                            </Button>
                            <Button
                              size="compact"
                              emphasis="filled"
                              tone="brand"
                              pending={updatingId === item.work_id}
                              onClick={() => void handleTransition(item, "done")}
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
                  );
                })}
              </List>
            )}
          </Card>
        )}
      </Stack>

      <Sheet
        open={createOpen}
        onOpenChange={onCreateOpenChange}
        title="New work item"
        description="Assign an initiative to your Executive Lead or a specialist employee."
      >
        <form onSubmit={(e) => void handleCreate(e)}>
          <Stack gap={16}>
            <TextField
              label="Outcome title"
              placeholder="e.g. Prepare monthly Board summary"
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
            <Select
              label="Owner"
              value={assigneeId}
              onValueChange={setAssigneeId}
              options={data.agents.map((ag) => ({
                id: ag.agent_id,
                label: ag.display_name,
              }))}
            />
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
                Create work
              </Button>
            </ButtonGroup>
          </Stack>
        </form>
      </Sheet>
    </div>
  );
}
