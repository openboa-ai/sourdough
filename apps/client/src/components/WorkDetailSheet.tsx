import { useEffect, useState, type FormEvent } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  ButtonGroup,
  EmptyResult,
  Inline,
  List,
  ListRow,
  Select,
  Sheet,
  Stack,
  Surface,
  Text,
  TextField,
  Textarea,
} from "@openboa/yogurt";
import type { WorkItem } from "../api/types";
import { useCompany } from "../state/companyStore";
import {
  avatarPropsForAgent,
  formatMinorAmount,
  formatNsDateTime,
  formatTokenCount,
  humanActorName,
  humanOutcomeStatus,
  humanWorkHealth,
  humanWorkStatus,
} from "../state/format";

export function WorkDetailSheet({
  workId,
  onClose,
}: {
  workId: string | null;
  onClose: () => void;
}) {
  const { client, data, refreshAll, pushToast, openDiffReview } = useCompany();
  const [details, setDetails] = useState<WorkItem | null>(null);
  const [loading, setLoading] = useState(false);
  const [commentBody, setCommentBody] = useState("");
  const [posting, setPosting] = useState(false);

  // Outcome recording form
  const [outcomeOpen, setOutcomeOpen] = useState(false);
  const [verdict, setVerdict] = useState<"exceeded" | "met" | "missed" | "mixed">("met");
  const [summary, setSummary] = useState("");
  const [followUpTitle, setFollowUpTitle] = useState("");
  const [recordingOutcome, setRecordingOutcome] = useState(false);

  const loadDetails = async (id: string) => {
    if (!client) return;
    setLoading(true);
    try {
      const res = await client.callAction<WorkItem>("work.get", {
        work_id: id,
        entries_limit: 50,
      });
      setDetails(res);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not load work details.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (!workId) {
      setDetails(null);
      setOutcomeOpen(false);
      return;
    }
    void loadDetails(workId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workId]);

  const handleComment = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !details || !commentBody.trim()) return;
    setPosting(true);
    try {
      const openBoardEl = (details.open_elicitations ?? []).find((el) => {
        const tgt = String(el.meta?.target_id ?? "");
        return tgt === "board" || tgt.startsWith("board:");
      });
      await client.callAction("work.comment", {
        work_id: details.work_id,
        body: commentBody.trim(),
        ...(openBoardEl ? { reply_to_entry_id: openBoardEl.entry_id } : {}),
      });
      setCommentBody("");
      pushToast(openBoardEl ? "Answered open question and resumed work." : "Posted comment.");
      await loadDetails(details.work_id);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not post comment.");
    } finally {
      setPosting(false);
    }
  };

  const handleRecordOutcome = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !details || !summary.trim()) return;
    setRecordingOutcome(true);
    try {
      const followUps = followUpTitle.trim()
        ? [{ title: followUpTitle.trim(), assignee_id: details.assignee_id ?? "ceo" }]
        : [];
      await client.callAction("work.record_outcome", {
        work_id: details.work_id,
        verdict,
        summary: summary.trim(),
        ...(followUps.length > 0 ? { follow_ups: followUps } : {}),
      });
      setSummary("");
      setFollowUpTitle("");
      setOutcomeOpen(false);
      pushToast(`Recorded outcome (${verdict}) for "${details.title}".`);
      await loadDetails(details.work_id);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not record outcome.");
    } finally {
      setRecordingOutcome(false);
    }
  };

  const st = details ? humanWorkStatus(details.status) : null;
  const health = details ? humanWorkHealth(details.health) : null;
  const outcome = details ? humanOutcomeStatus(details.outcome_status) : null;
  const stats = details?.execution_stats;
  const canRecordOutcome = details?.status === "done" || details?.status === "cancelled";

  return (
    <Sheet
      open={workId !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={details?.title ?? "Work Details"}
      description={
        details
          ? `${details.kind === "initiative" ? "Initiative" : "Work"} · ${humanActorName(details.assignee_id, data.agents)}${details.parent_title ? ` · Under ${details.parent_title}` : ""}`
          : "Loading work thread, relations, and execution economics..."
      }
    >
      {loading && !details ? (
        <EmptyResult empty="Loading work item details..." />
      ) : details ? (
        <Stack gap={16}>
          <Inline gap={8} align="center" wrap>
            {st && (
              <Badge tone={st.tone} dot={false}>
                {st.label}
              </Badge>
            )}
            {health && (
              <Badge tone={health.tone} dot={false}>
                {health.label}
              </Badge>
            )}
            {outcome && (
              <Badge tone={outcome.tone} dot={false}>
                {outcome.label}
              </Badge>
            )}
            {(details.links ?? []).some((l) => l.replace(/^branch:/, "").startsWith("work/")) && (
              <Button
                size="compact"
                emphasis="quiet"
                onClick={() => openDiffReview(details.work_id)}
              >
                Review diff
              </Button>
            )}
          </Inline>

          {details.description && <Text>{details.description}</Text>}

          {(details.expected_outcome || details.outcome_summary) && (
            <Surface variant="surface" density="compact">
              <Stack gap={6}>
                {details.expected_outcome && (
                  <Text variant="help">
                    <strong>Expected outcome:</strong> {details.expected_outcome}
                  </Text>
                )}
                {details.outcome_summary && (
                  <Text variant="help">
                    <strong>Observed outcome:</strong> {details.outcome_summary}
                  </Text>
                )}
              </Stack>
            </Surface>
          )}

          {stats && stats.shift_count > 0 && (
            <Surface variant="surface" density="compact">
              <Inline justify="between" align="center" gap={12} wrap>
                <Text variant="help">
                  <strong>{stats.shift_count}</strong> shift(s)
                </Text>
                <Text variant="help" className="sd-tabular">
                  {formatTokenCount(stats.total_input_tokens + stats.total_output_tokens)} tokens (
                  {formatTokenCount(stats.total_cached_tokens)} cached)
                </Text>
                {stats.total_api_cost_minor > 0 && (
                  <Text variant="help" className="sd-tabular">
                    {formatMinorAmount(stats.total_api_cost_minor)}
                  </Text>
                )}
              </Inline>
            </Surface>
          )}

          {canRecordOutcome && (
            <Stack gap={8}>
              <Inline justify="between" align="center">
                <Text variant="cap">Post-Completion Outcome</Text>
                <Button
                  size="compact"
                  emphasis="soft"
                  onClick={() => setOutcomeOpen((prev) => !prev)}
                >
                  {outcomeOpen ? "Close" : "Record outcome"}
                </Button>
              </Inline>
              {outcomeOpen && (
                <Surface variant="surface" density="compact">
                  <form onSubmit={(e) => void handleRecordOutcome(e)}>
                    <Stack gap={12}>
                      <Select
                        label="Observed verdict"
                        value={verdict}
                        onValueChange={(v) =>
                          setVerdict(v as "exceeded" | "met" | "missed" | "mixed")
                        }
                        options={[
                          { id: "exceeded", label: "Exceeded target" },
                          { id: "met", label: "Met target" },
                          { id: "mixed", label: "Mixed results" },
                          { id: "missed", label: "Missed target" },
                        ]}
                      />
                      <Textarea
                        label="Observed business outcome"
                        placeholder="Summarize the actual measured result..."
                        rows={3}
                        value={summary}
                        onChange={(e) => setSummary(e.target.value)}
                        required
                      />
                      <TextField
                        label="Optional follow-up work title"
                        placeholder="Leave blank if no corrective follow-up is needed"
                        value={followUpTitle}
                        onChange={(e) => setFollowUpTitle(e.target.value)}
                      />
                      <ButtonGroup label="Record outcome actions" justify="end">
                        <Button
                          size="compact"
                          emphasis="filled"
                          tone="brand"
                          type="submit"
                          pending={recordingOutcome}
                          disabled={!summary.trim()}
                        >
                          Save outcome
                        </Button>
                      </ButtonGroup>
                    </Stack>
                  </form>
                </Surface>
              )}
            </Stack>
          )}

          <Stack gap={8}>
            <Text variant="cap">Work Thread ({details.entries?.length ?? 0})</Text>
            {(details.entries ?? []).length === 0 ? (
              <EmptyResult empty="No comments, elicitations, or receipts recorded yet." />
            ) : (
              <List label="Work entries" divided>
                {(details.entries ?? []).map((entry) => {
                  const aid = entry.author_id.startsWith("agent:")
                    ? entry.author_id.slice(6)
                    : null;
                  return (
                    <ListRow
                      key={entry.entry_id}
                      title={`${humanActorName(entry.author_id, data.agents)} · ${entry.kind.replace(/_/g, " ")}`}
                      description={entry.body}
                      leading={
                        aid ? (
                          <AgentAvatar
                            {...avatarPropsForAgent(aid, data.agents)}
                            size={22}
                            state="ready"
                          />
                        ) : undefined
                      }
                      trailing={
                        <Text variant="help" className="sd-tabular">
                          {formatNsDateTime(entry.created_at_ns)}
                        </Text>
                      }
                    />
                  );
                })}
              </List>
            )}
          </Stack>

          <form className="sd-inline-comment-form" onSubmit={(e) => void handleComment(e)}>
            <TextField
              label="Post comment on work item"
              hiddenLabel
              size="compact"
              placeholder="Add comment or answer open question..."
              value={commentBody}
              onChange={(e) => setCommentBody(e.target.value)}
            />
            <Button
              size="compact"
              emphasis="filled"
              tone="brand"
              type="submit"
              pending={posting}
              disabled={!commentBody.trim()}
            >
              Send
            </Button>
          </form>
        </Stack>
      ) : (
        <EmptyResult empty="Work item not found." />
      )}
    </Sheet>
  );
}
