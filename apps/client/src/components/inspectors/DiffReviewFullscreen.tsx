import { useEffect, useMemo, useState } from "react";
import {
  Badge,
  Button,
  ButtonGroup,
  Heading,
  Inline,
  Notice,
  Stack,
  Surface,
  Text,
  Textarea,
} from "@openboa/yogurt";
import { AdminApiError } from "../../api/client";
import type { WorkItem } from "../../api/types";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import { humanActorName } from "../../state/format";
import { MarkdownView } from "../MarkdownView";
import { UnifiedDiffViewer, summarizeDiff } from "./UnifiedDiffViewer";

export function DiffReviewFullscreen({ workId }: { workId: string }) {
  const { client, data, closeFullscreenInspector, openDirectCeo, refreshAll, pushToast } =
    useCompany();
  const [item, setItem] = useState<WorkItem | null>(
    () => data.workItems.find((w) => w.work_id === workId) ?? null,
  );
  const [diffText, setDiffText] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [feedback, setFeedback] = useState("");
  const [busy, setBusy] = useState(false);
  const [conflictHint, setConflictHint] = useState<string | null>(null);

  const branchName = useMemo(() => {
    const links = item?.links ?? [];
    for (const raw of links) {
      const clean = raw.replace(/^branch:/, "");
      if (clean.startsWith("work/")) return clean;
    }
    return null;
  }, [item]);

  useEffect(() => {
    if (!client) return;
    let cancelled = false;
    setLoading(true);
    setConflictHint(null);
    void (async () => {
      try {
        const full = await client.callAction<WorkItem>("work.get", { work_id: workId });
        if (cancelled) return;
        setItem(full);
        const branch = (full.links ?? [])
          .map((l) => l.replace(/^branch:/, ""))
          .find((l) => l.startsWith("work/"));
        if (branch) {
          let resolved = branch;
          if (
            full.assignee_id &&
            data.repoBranches.length > 0 &&
            !data.repoBranches.some((b) => b.name === branch)
          ) {
            const cleanAid = full.assignee_id.replace(/^agent:/, "");
            const scoped = `work/${cleanAid}/${branch.replace(/^work\//, "")}`;
            if (data.repoBranches.some((b) => b.name === scoped)) {
              resolved = scoped;
            }
          }
          try {
            const res = await client.diffRepo("main", resolved);
            if (!cancelled) setDiffText(res.diff);
          } catch (diffErr) {
            if (full.assignee_id && resolved === branch) {
              const cleanAid = full.assignee_id.replace(/^agent:/, "");
              const scoped = `work/${cleanAid}/${branch.replace(/^work\//, "")}`;
              const res = await client.diffRepo("main", scoped);
              if (!cancelled) setDiffText(res.diff);
            } else {
              throw diffErr;
            }
          }
        } else if (!cancelled) {
          setDiffText("");
        }
      } catch (err) {
        if (!cancelled) {
          pushToast(err instanceof Error ? err.message : "Could not load proposal diff.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [client, workId, pushToast]);

  const stats = useMemo(() => summarizeDiff(diffText ?? ""), [diffText]);
  const ownerName = humanActorName(item?.assignee_id, data.agents);
  const dependents = (item?.dependents ?? []).map(
    (depId) => data.workItems.find((w) => w.work_id === depId)?.title ?? depId,
  );

  const handleApprove = async () => {
    if (!client || !item) return;
    setBusy(true);
    setConflictHint(null);
    try {
      const res = await approveWorkProposal(client, item);
      pushToast(
        res.publishedBranch
          ? `Merged ${res.publishedBranch} and approved "${item.title}".`
          : `Approved "${item.title}".`,
      );
      await refreshAll();
      closeFullscreenInspector();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        setConflictHint(
          err.hint ??
            `Branch conflicts with main. Send this back to ${ownerName} to rebase onto main before approving.`,
        );
      } else {
        pushToast(err instanceof Error ? err.message : "Approval failed.");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleRequestChanges = async (customReason?: string) => {
    if (!client || !item) return;
    const reason = (customReason ?? feedback).trim();
    if (!reason) {
      pushToast("Enter review feedback so the employee knows what to revise.");
      return;
    }
    setBusy(true);
    try {
      await client.callAction("work.update", {
        work_id: item.work_id,
        expected_version: item.version,
        status: "open",
        review_feedback: reason,
      });
      pushToast(`Sent revision feedback to ${ownerName}.`);
      await refreshAll();
      closeFullscreenInspector();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not request changes.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Stack gap={16}>
      <Inline justify="between" align="center" gap={12} wrap>
        <Stack gap={4}>
          <Inline gap={8} align="center">
            <Badge tone="warning" dot={false}>
              Board Approval Review
            </Badge>
            {branchName && (
              <Badge tone="neutral" dot={false}>
                {branchName}
              </Badge>
            )}
          </Inline>
          <Heading level={2}>{item?.title ?? "Loading proposal..."}</Heading>
          <Text variant="help">
            Proposed by {ownerName}
            {item?.version ? ` · v${item.version}` : ""}
            {stats.files > 0
              ? ` · ${stats.files} file(s), +${stats.added} / -${stats.removed} lines`
              : ""}
          </Text>
        </Stack>

        <ButtonGroup label="Proposal actions">
          <Button
            emphasis="quiet"
            onClick={() =>
              openDirectCeo({
                contextLabel: `Review: ${item?.title ?? workId}`,
                initialText: "Walk me through the risks and alternatives on this proposal.",
              })
            }
          >
            Discuss with CEO
          </Button>
          <Button
            emphasis="filled"
            tone="brand"
            pending={busy}
            disabled={!item || loading}
            onClick={() => void handleApprove()}
          >
            {branchName ? "Merge & Approve" : "Approve"}
          </Button>
        </ButtonGroup>
      </Inline>

      {conflictHint && (
        <Notice
          tone="danger"
          title="Merge conflict with main"
          action={
            <Button
              size="compact"
              emphasis="filled"
              tone="danger"
              pending={busy}
              onClick={() =>
                void handleRequestChanges(
                  `Rebase ${branchName ?? "your branch"} onto latest main to resolve merge conflicts and resubmit for approval.`,
                )
              }
            >
              Send back to {ownerName} to rebase
            </Button>
          }
        >
          {conflictHint}
        </Notice>
      )}

      {item?.description && (
        <Surface variant="surface" density="compact">
          <Stack gap={6}>
            <Text variant="cap">Proposal Summary</Text>
            <MarkdownView content={item.description} />
          </Stack>
        </Surface>
      )}

      {dependents.length > 0 && (
        <Surface variant="outlined" density="compact">
          <Stack gap={4}>
            <Text variant="cap">Downstream Impact ({dependents.length} dependent item(s))</Text>
            <Text variant="help">
              Approving this deliverable will automatically unblock: {dependents.join(", ")}.
            </Text>
          </Stack>
        </Surface>
      )}

      <Stack gap={8}>
        <Text variant="cap">
          {branchName ? `Git Diff (main .. ${branchName})` : "Linked Repository Diff"}
        </Text>
        {loading ? (
          <Text variant="help">Loading diff from repository...</Text>
        ) : diffText ? (
          <UnifiedDiffViewer diff={diffText} />
        ) : (
          <Surface variant="surface" density="compact">
            <Text variant="help">
              This deliverable has no linked feature branch; approving marks the work item complete and unblocks dependents.
            </Text>
          </Surface>
        )}
      </Stack>

      <Surface variant="outlined" density="compact">
        <Stack gap={12}>
          <Text variant="cap">Request Revisions</Text>
          <Textarea
            label="Feedback for employee"
            placeholder={`Explain what ${ownerName} should revise before resubmitting...`}
            rows={3}
            value={feedback}
            onChange={(e) => setFeedback(e.target.value)}
          />
          <Inline justify="end">
            <Button
              size="compact"
              emphasis="soft"
              pending={busy}
              disabled={!feedback.trim()}
              onClick={() => void handleRequestChanges()}
            >
              Send revision feedback
            </Button>
          </Inline>
        </Stack>
      </Surface>
    </Stack>
  );
}
