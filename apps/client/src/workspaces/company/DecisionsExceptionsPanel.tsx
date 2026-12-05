import { useMemo, useState, type FormEvent } from "react";
import {
  Badge,
  Button,
  ButtonGroup,
  Heading,
  Icon,
  Inline,
  Notice,
  Stack,
  Text,
  TextField,
} from "@openboa/yogurt";
import { AdminApiError } from "../../api/client";
import type { InboxItem, WorkEntryItem, WorkItem } from "../../api/types";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import {
  cleanBriefingCopy,
  extractRepoPaths,
  getBoardOpenElicitations,
  humanActorName,
} from "../../state/format";

export interface DecisionsExceptionsPanelProps {
  pendingApprovals: WorkItem[];
  blockedWork: WorkItem[];
  deadLetterItems: InboxItem[];
  totalDecisions: number;
  totalExceptions: number;
}

export function DecisionsExceptionsPanel({
  pendingApprovals,
  blockedWork,
  deadLetterItems,
  totalDecisions,
  totalExceptions,
}: DecisionsExceptionsPanelProps) {
  const { client, data, openDiffReview, openRepoFile, setWorkspace, refreshAll, pushToast } =
    useCompany();

  const [elicitDrafts, setElicitDrafts] = useState<Record<string, string>>({});
  const [feedbackDrafts, setFeedbackDrafts] = useState<Record<string, string>>({});
  const [feedbackOpenId, setFeedbackOpenId] = useState<string | null>(null);
  const [conflictByWorkId, setConflictByWorkId] = useState<Record<string, string>>({});
  const [sendingCardId, setSendingCardId] = useState<string | null>(null);
  const [busyDecisionId, setBusyDecisionId] = useState<string | null>(null);
  const [reconcilingKey, setReconcilingKey] = useState<string | null>(null);
  const [busyInboxId, setBusyInboxId] = useState<string | null>(null);

  const boardElicitations = useMemo(
    () =>
      data.workItems.flatMap((w) =>
        getBoardOpenElicitations(w).map((entry) => ({ work: w, entry })),
      ),
    [data.workItems],
  );
  const unknownOutbox = useMemo(
    () => data.outbox.filter((o) => o.state === "outcome_unknown"),
    [data.outbox],
  );
  const escalationBranches = useMemo(
    () => data.repoBranches.filter((b) => b.kind === "consolidation" || b.kind === "conflict"),
    [data.repoBranches],
  );

  if (totalDecisions === 0 && totalExceptions === 0) {
    return null;
  }

  const handleApprove = async (item: WorkItem) => {
    if (!client) return;
    setBusyDecisionId(item.work_id);
    setConflictByWorkId((prev) => {
      const next = { ...prev };
      delete next[item.work_id];
      return next;
    });
    try {
      const { publishedBranch } = await approveWorkProposal(client, item);
      pushToast(
        publishedBranch
          ? `Merged ${publishedBranch} and approved "${item.title}".`
          : `Approved "${item.title}".`,
      );
      await refreshAll();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        const owner = humanActorName(item.assignee_id, data.agents);
        setConflictByWorkId((prev) => ({
          ...prev,
          [item.work_id]:
            err.hint ?? `Merge conflict detected. Send back to ${owner} to rebase onto main.`,
        }));
      } else {
        pushToast(err instanceof Error ? err.message : "Could not approve deliverable.");
      }
    } finally {
      setBusyDecisionId(null);
    }
  };

  const handleRequestChanges = async (item: WorkItem, explicitReason?: string) => {
    if (!client) return;
    const reason = (explicitReason ?? feedbackDrafts[item.work_id] ?? "").trim();
    if (!reason) {
      setFeedbackOpenId(item.work_id);
      return;
    }
    setBusyDecisionId(item.work_id);
    try {
      await client.callAction("work.update", {
        work_id: item.work_id,
        expected_version: item.version,
        status: "open",
        review_feedback: reason,
      });
      setFeedbackDrafts((prev) => ({ ...prev, [item.work_id]: "" }));
      setFeedbackOpenId(null);
      setConflictByWorkId((prev) => {
        const next = { ...prev };
        delete next[item.work_id];
        return next;
      });
      pushToast(`Sent revision feedback to ${humanActorName(item.assignee_id, data.agents)}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not request changes.");
    } finally {
      setBusyDecisionId(null);
    }
  };

  const handleReconcileOutbox = async (connectorId: string, idempotencyKey: string) => {
    if (!client) return;
    const conn = data.connectors.find((c) => c.connector_id === connectorId);
    if (!conn) return;
    setReconcilingKey(idempotencyKey);
    try {
      const res = await client.reconcileConnector(conn.name, idempotencyKey);
      pushToast(`Reconciled ${conn.name}: ${res.outcome.replace(/_/g, " ")}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Reconciliation failed.");
    } finally {
      setReconcilingKey(null);
    }
  };

  const handleResolveOutbox = async (outboxId: string, outcome: "succeeded" | "failed") => {
    if (!client) return;
    setReconcilingKey(outboxId);
    try {
      await client.resolveOutbox(outboxId, outcome, "Resolved from Board Home triage");
      pushToast(`Marked external action ${outcome}.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not resolve outbox item.");
    } finally {
      setReconcilingKey(null);
    }
  };

  const handleInboxAction = async (itemId: string, op: "retry" | "cancel") => {
    if (!client) return;
    setBusyInboxId(itemId);
    try {
      if (op === "retry") {
        await client.retryInbox(itemId);
        pushToast("Re-queued failed wake item.");
      } else {
        await client.cancelInbox(itemId);
        pushToast("Cancelled dead-letter item.");
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update inbox item.");
    } finally {
      setBusyInboxId(null);
    }
  };

  const handleAnswerElicitation = async (
    e: FormEvent,
    work: WorkItem,
    entry: WorkEntryItem,
  ) => {
    e.preventDefault();
    const key = String(entry.entry_id);
    const body = (elicitDrafts[key] ?? "").trim();
    if (!client || !body) return;
    setSendingCardId(`elicit-${key}`);
    try {
      await client.callAction("work.comment", {
        work_id: work.work_id,
        reply_to_entry_id: entry.entry_id,
        body,
      });
      setElicitDrafts((prev) => ({ ...prev, [key]: "" }));
      pushToast(`Answered question on "${work.title}" and resumed work.`);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not submit answer.");
    } finally {
      setSendingCardId(null);
    }
  };

  return (
    <Stack gap={12}>
      <div className="sd-section-head">
        <span className="sd-kicker">
          Exceptions &amp; Needs Your Decision ({totalDecisions + totalExceptions})
        </span>
        <Button size="compact" emphasis="quiet" onClick={() => setWorkspace("work")}>
          Open work queue
        </Button>
      </div>

      {boardElicitations.map(({ work, entry }) => {
        const requester = humanActorName(entry.author_id, data.agents);
        const draftKey = String(entry.entry_id);
        return (
          <article
            key={`elicit-${entry.entry_id}`}
            className="sd-decision-panel yg-decision-card"
          >
            <Inline justify="between" align="center" gap={8}>
              <Badge tone="warning" dot={false}>
                Question awaiting input
              </Badge>
              <Text variant="help">Asked by {requester}</Text>
            </Inline>
            <Heading level={4}>{work.title}</Heading>
            <Text variant="help">{cleanBriefingCopy(entry.body)}</Text>
            <form
              className="sd-inline-comment-form"
              onSubmit={(e) => void handleAnswerElicitation(e, work, entry)}
            >
              <TextField
                label="Answer question"
                hiddenLabel
                size="compact"
                placeholder={`Answer ${requester} to resume work...`}
                value={elicitDrafts[draftKey] ?? ""}
                onChange={(e) =>
                  setElicitDrafts((prev) => ({ ...prev, [draftKey]: e.target.value }))
                }
              />
              <Button
                size="compact"
                emphasis="filled"
                tone="brand"
                type="submit"
                pending={sendingCardId === `elicit-${draftKey}`}
                disabled={!(elicitDrafts[draftKey] ?? "").trim()}
              >
                Answer
              </Button>
            </form>
          </article>
        );
      })}

      {pendingApprovals.map((item) => {
        const paths = extractRepoPaths(`${item.title} ${item.description ?? ""}`);
        const branch = (item.links ?? [])
          .map((l) => l.replace(/^branch:/, ""))
          .find((l) => l.startsWith("work/"));
        const proposer = humanActorName(item.assignee_id, data.agents);
        const conflict = conflictByWorkId[item.work_id];
        const depCount = item.dependents?.length ?? 0;

        return (
          <article key={item.work_id} className="sd-decision-panel yg-decision-card">
            <Inline justify="between" align="center" gap={8}>
              <Inline gap={6} align="center">
                <Badge tone="warning" dot={false}>
                  Needs approval
                </Badge>
                {branch && (
                  <Badge tone="neutral" dot={false}>
                    {branch}
                  </Badge>
                )}
              </Inline>
              <Text variant="help">Proposed by {proposer}</Text>
            </Inline>
            <Heading level={4}>{item.title}</Heading>
            {item.description && <Text variant="help">{item.description}</Text>}

            {conflict && (
              <Notice
                tone="danger"
                title="Merge conflict with main"
                action={
                  <Button
                    size="compact"
                    emphasis="filled"
                    tone="danger"
                    pending={busyDecisionId === item.work_id}
                    onClick={() =>
                      void handleRequestChanges(
                        item,
                        `Rebase ${branch ?? "your branch"} onto main to resolve conflicts and resubmit.`,
                      )
                    }
                  >
                    Send back to {proposer} to rebase
                  </Button>
                }
              >
                {conflict}
              </Notice>
            )}

            <dl className="sd-impact-dl">
              <dt>Impact</dt>
              <dd>
                {branch
                  ? `Atomically merges ${branch} into main before marking complete.`
                  : "Marks this deliverable approved."}
                {depCount > 0 ? ` Unblocks ${depCount} dependent task(s).` : ""}
              </dd>
              <dt>Untouched</dt>
              <dd>Charter, policies, and unrelated employee work continue as-is.</dd>
            </dl>

            {paths.length > 0 && (
              <div className="sd-artifact-chips">
                {paths.map((p) => (
                  <Button
                    key={p}
                    size="compact"
                    emphasis="soft"
                    onClick={() => openRepoFile(p)}
                  >
                    <Icon name="folder" /> {p}
                  </Button>
                ))}
              </div>
            )}

            {feedbackOpenId === item.work_id && (
              <div className="sd-inline-comment-form">
                <TextField
                  label="Revision feedback"
                  hiddenLabel
                  size="compact"
                  placeholder={`What should ${proposer} revise?`}
                  value={feedbackDrafts[item.work_id] ?? ""}
                  onChange={(e) =>
                    setFeedbackDrafts((prev) => ({
                      ...prev,
                      [item.work_id]: e.target.value,
                    }))
                  }
                />
                <Button
                  size="compact"
                  emphasis="filled"
                  tone="brand"
                  pending={busyDecisionId === item.work_id}
                  disabled={!(feedbackDrafts[item.work_id] ?? "").trim()}
                  onClick={() => void handleRequestChanges(item)}
                >
                  Send
                </Button>
              </div>
            )}

            <ButtonGroup label="Decision actions" justify="end">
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
                disabled={busyDecisionId === item.work_id}
                onClick={() =>
                  setFeedbackOpenId((cur) => (cur === item.work_id ? null : item.work_id))
                }
              >
                Request changes
              </Button>
              <Button
                size="compact"
                emphasis="filled"
                tone="brand"
                pending={busyDecisionId === item.work_id}
                onClick={() => void handleApprove(item)}
              >
                {branch ? "Merge & Approve" : "Approve"}
              </Button>
            </ButtonGroup>
          </article>
        );
      })}

      {unknownOutbox.map((ob) => {
        const conn = data.connectors.find((c) => c.connector_id === ob.connector_id);
        return (
          <article key={ob.outbox_id} className="sd-decision-panel yg-decision-card">
            <Inline justify="between" align="center" gap={8}>
              <Badge tone="danger" dot={false}>
                Reconciliation needed
              </Badge>
              <Text variant="help">{conn?.name ?? ob.connector_id}</Text>
            </Inline>
            <Heading level={4}>{ob.action_name}</Heading>
            <Text variant="help">
              External confirmation timed out. Query status safely first, or record terminal outcome if the vendor has no lookup API.
            </Text>
            <ButtonGroup label="Outbox actions" justify="end">
              <Button
                size="compact"
                emphasis="quiet"
                disabled={reconcilingKey === ob.outbox_id}
                onClick={() => void handleResolveOutbox(ob.outbox_id, "failed")}
              >
                Mark failed
              </Button>
              <Button
                size="compact"
                emphasis="soft"
                disabled={reconcilingKey === ob.outbox_id}
                onClick={() => void handleResolveOutbox(ob.outbox_id, "succeeded")}
              >
                Mark succeeded
              </Button>
              <Button
                size="compact"
                emphasis="filled"
                tone="brand"
                pending={reconcilingKey === ob.idempotency_key}
                onClick={() => void handleReconcileOutbox(ob.connector_id, ob.idempotency_key)}
              >
                Reconcile
              </Button>
            </ButtonGroup>
          </article>
        );
      })}

      {escalationBranches.map((br) => (
        <article key={br.name} className="sd-decision-panel">
          <Inline justify="between" align="center" gap={8}>
            <Badge tone="danger" dot={false}>
              {br.kind === "conflict" ? "Sync conflict branch" : "Consolidation review"}
            </Badge>
            <Text variant="help" className="sd-tabular">
              {br.sha.slice(0, 7)}
            </Text>
          </Inline>
          <Heading level={4}>{br.name}</Heading>
          <Text variant="help">{br.subject}</Text>
          <Inline justify="end">
            <Button size="compact" emphasis="soft" onClick={() => setWorkspace("repository")}>
              Inspect in Repository
            </Button>
          </Inline>
        </article>
      ))}

      {deadLetterItems.slice(0, 2).map((it) => (
        <article key={it.item_id} className="sd-decision-panel">
          <Inline justify="between" align="center" gap={8}>
            <Badge tone="danger" dot={false}>
              Failed wake (dead letter)
            </Badge>
            <Text variant="help">{humanActorName(it.agent_id, data.agents)}</Text>
          </Inline>
          <Text className="sd-label">
            {it.topic} · {it.attempt_count} attempts
          </Text>
          {it.last_error && <Text variant="help">Error: {it.last_error}</Text>}
          <ButtonGroup label="Dead letter actions" justify="end">
            <Button
              size="compact"
              emphasis="quiet"
              tone="danger"
              pending={busyInboxId === it.item_id}
              onClick={() => void handleInboxAction(it.item_id, "cancel")}
            >
              Dismiss
            </Button>
            <Button
              size="compact"
              emphasis="filled"
              tone="brand"
              pending={busyInboxId === it.item_id}
              onClick={() => void handleInboxAction(it.item_id, "retry")}
            >
              Retry now
            </Button>
          </ButtonGroup>
        </article>
      ))}

      {blockedWork.slice(0, 2).map((bw) => (
        <article key={bw.work_id} className="sd-decision-panel">
          <Inline justify="between" align="center" gap={8}>
            <Badge tone="danger" dot={false}>
              Blocked work
            </Badge>
            <Text variant="help">{humanActorName(bw.assignee_id, data.agents)}</Text>
          </Inline>
          <Text className="sd-label">{bw.title}</Text>
          <Text variant="help">
            Waiting on {bw.blocked_by_count ?? bw.blocked_by?.length ?? 1} prerequisite deliverable(s).
          </Text>
        </article>
      ))}
    </Stack>
  );
}
