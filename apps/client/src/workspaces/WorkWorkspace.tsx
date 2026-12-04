import { useMemo, useState } from "react";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { Card } from "@openboa/yogurt/card";
import { CodeBlock } from "@openboa/yogurt/code-block";
import { EmptyResult } from "@openboa/yogurt/empty-result";
import { FilterBar } from "@openboa/yogurt/filter-bar";
import { Inline } from "@openboa/yogurt/inline";
import { List } from "@openboa/yogurt/list";
import { ListRow } from "@openboa/yogurt/list-row";
import { Notice } from "@openboa/yogurt/notice";
import { RecordFacts } from "@openboa/yogurt/record-facts";
import { Select } from "@openboa/yogurt/select";
import { Stack } from "@openboa/yogurt/stack";
import { Text } from "@openboa/yogurt/text";
import { PageHeader } from "@openboa/yogurt/top";
import type { WorkItem } from "../api/types";
import { useCompany } from "../state/companyStore";

const STATUS_ORDER: readonly WorkItem["status"][] = [
  "in_review",
  "in_progress",
  "blocked",
  "open",
  "done",
  "cancelled",
];

function toneForStatus(
  status: WorkItem["status"],
): "neutral" | "brand" | "success" | "warning" | "danger" {
  switch (status) {
    case "in_review":
      return "warning";
    case "in_progress":
      return "brand";
    case "blocked":
      return "danger";
    case "done":
      return "success";
    default:
      return "neutral";
  }
}

export function WorkWorkspace() {
  const { client, data, refreshAll, pushToast } = useCompany();
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<WorkItem | null>(null);
  const [branchDiff, setBranchDiff] = useState<string | null>(null);
  const [confirmMerge, setConfirmMerge] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return data.workItems.filter((item) => {
      if (statusFilter !== "all" && item.status !== statusFilter) return false;
      if (!q) return true;
      return (
        item.title.toLowerCase().includes(q) ||
        item.work_id.toLowerCase().includes(q) ||
        (item.assignee_id ?? "").toLowerCase().includes(q)
      );
    });
  }, [data.workItems, query, statusFilter]);

  const openDetail = async (item: WorkItem) => {
    setSelectedId(item.work_id);
    setConfirmMerge(false);
    setBranchDiff(null);
    if (!client) {
      setDetail(item);
      return;
    }
    try {
      const full = await client.callAction<WorkItem>("work.get", { work_id: item.work_id });
      setDetail(full);
      const branchLink = (full.links ?? []).find((l) => l.startsWith("work/"));
      if (branchLink) {
        const diffRes = await client.diffRepo("main", branchLink).catch(() => null);
        if (diffRes) setBranchDiff(diffRes.diff || "(empty diff)");
      }
    } catch {
      setDetail(item);
    }
  };

  const branchName = (detail?.links ?? []).find((l) => l.startsWith("work/")) ?? null;

  const handleBoardApprove = async () => {
    if (!client || !detail) return;
    setActionBusy(true);
    try {
      if (branchName) {
        await client.callAction("company.publish", {
          mode: "merge",
          branch: branchName,
          work_id: detail.work_id,
          title: `Board merge: ${detail.title}`,
        });
      }
      await client.callAction("work.update", {
        work_id: detail.work_id,
        expected_version: detail.version,
        status: "done",
      });
      pushToast(`Approved and closed work item ${detail.work_id}.`);
      setConfirmMerge(false);
      await refreshAll();
      setDetail((prev) => (prev ? { ...prev, status: "done", version: prev.version + 1 } : null));
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Work approval failed.");
    } finally {
      setActionBusy(false);
    }
  };

  return (
    <Stack gap={24}>
      <div className="sd-page-head">
        <PageHeader
          eyebrow="Autonomous Delivery Board"
          title="Work"
          detail="Inspect task ownership, DAG blocker edges, and review diffs before approving Tier-3 or escalated work."
        />
        <Button size="compact" emphasis="soft" onClick={() => void refreshAll()}>
          Refresh
        </Button>
      </div>

      <FilterBar
        label="Filter work items"
        placeholder="Search by title, work ID, or assignee..."
        query={query}
        onQueryChange={setQuery}
      >
        <Select
          label="Status"
          hiddenLabel
          value={statusFilter}
          onValueChange={setStatusFilter}
          options={[
            { id: "all", label: "All statuses" },
            ...STATUS_ORDER.map((st) => ({ id: st, label: st.replace("_", " ") })),
          ]}
        />
      </FilterBar>

      <div className="sd-grid-two">
        <Stack gap={16}>
          {STATUS_ORDER.map((status) => {
            const items = filtered.filter((w) => w.status === status);
            if (statusFilter !== "all" && status !== statusFilter) return null;
            if (items.length === 0 && statusFilter === "all") return null;
            return (
              <Card
                key={status}
                title={status.replace("_", " ").toUpperCase()}
                density="compact"
                headerAction={
                  <Badge tone={toneForStatus(status)} dot={false}>
                    {items.length}
                  </Badge>
                }
              >
                {items.length === 0 ? (
                  <EmptyResult empty={`No ${status.replace("_", " ")} items.`} />
                ) : (
                  <List label={`${status} work items`} divided>
                    {items.map((w) => (
                      <ListRow
                        key={w.work_id}
                        title={w.title}
                        description={`${w.work_id} · P${w.priority} · Assignee: ${w.assignee_id ?? "unassigned"}`}
                        current={selectedId === w.work_id}
                        trailing={<Badge tone={toneForStatus(w.status)}>{w.status}</Badge>}
                        onActivate={() => void openDetail(w)}
                      />
                    ))}
                  </List>
                )}
              </Card>
            );
          })}
          {filtered.length === 0 && (
            <Card title="Work Backlog">
              <EmptyResult
                query={query || undefined}
                onClear={query ? () => setQuery("") : undefined}
                empty="No work items recorded yet. Delegate objectives to @ceo from Overview."
              />
            </Card>
          )}
        </Stack>

        <Card
          title={detail ? detail.title : "Work Inspector"}
          description={detail ? `${detail.work_id} · CAS version ${detail.version}` : "Select any work item to inspect blockers, links, and diffs."}
          headerAction={
            detail && <Badge tone={toneForStatus(detail.status)}>{detail.status}</Badge>
          }
        >
          {!detail ? (
            <EmptyResult empty="Choose a work item on the left to view full details." />
          ) : (
            <Stack gap={16}>
              <RecordFacts
                source="work_items"
                asOf={`v${detail.version}`}
                facts={[
                  { id: "assignee", label: "Assignee", value: detail.assignee_id ?? "Unassigned" },
                  { id: "reviewer", label: "Reviewer", value: detail.reviewer_id ?? "None" },
                  { id: "priority", label: "Priority", value: `P${detail.priority}` },
                  {
                    id: "blockers",
                    label: "Blocked by",
                    value:
                      detail.blocked_by && detail.blocked_by.length > 0
                        ? detail.blocked_by.join(", ")
                        : "None",
                  },
                ]}
              />

              {detail.description && (
                <Text as="p" variant="body">
                  {detail.description}
                </Text>
              )}

              {branchDiff !== null && (
                <Stack gap={6}>
                  <Text variant="cap">Branch Diff ({branchName})</Text>
                  <CodeBlock code={branchDiff} language="diff" />
                </Stack>
              )}

              {detail.status === "in_review" && (
                <div className="sd-decision-well">
                  <Text variant="cap">Board Review Governance</Text>
                  {!confirmMerge ? (
                    <Inline justify="between" align="center" wrap gap={8}>
                      <Text variant="help">
                        {branchName
                          ? `Approve and merge ${branchName} into main.`
                          : "Approve review and mark this work item done."}
                      </Text>
                      <Button tone="brand" size="compact" onClick={() => setConfirmMerge(true)}>
                        Approve &amp; close
                      </Button>
                    </Inline>
                  ) : (
                    <Stack gap={12}>
                      <Notice tone="warning" title="Confirm Board merge & completion">
                        This records an immutable Board approval and advances the item to done.
                      </Notice>
                      <Inline justify="end" gap={8}>
                        <Button size="compact" emphasis="soft" onClick={() => setConfirmMerge(false)}>
                          Cancel
                        </Button>
                        <Button
                          size="compact"
                          tone="brand"
                          pending={actionBusy}
                          pendingLabel="Approving"
                          onClick={() => void handleBoardApprove()}
                        >
                          Confirm approval
                        </Button>
                      </Inline>
                    </Stack>
                  )}
                </div>
              )}
            </Stack>
          )}
        </Card>
      </div>
    </Stack>
  );
}
