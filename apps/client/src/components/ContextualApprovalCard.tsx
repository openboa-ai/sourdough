import { useMemo, useState } from "react";
import { Badge, Button, Card, Inline, Stack, Text } from "@openboa/yogurt";
import {
  extractApprovalImpactRows,
  formatDeadlineNs,
  isHighImpactApproval,
  newCommandId,
} from "../lib/format";
import type { ApprovalQuestionItem } from "../api/types";
import { ControlledInlineConfirm } from "./ControlledInlineConfirm";
import {
  useApprovalsCache,
  useControlPlane,
  useOutbox,
  usePreferences,
  useRouter,
} from "../state/store";

export function usePendingApprovals(
  predicate: (item: ApprovalQuestionItem) => boolean
): ApprovalQuestionItem[] {
  const { pendingApprovals } = useApprovalsCache();
  return useMemo(() => pendingApprovals.filter(predicate), [pendingApprovals, predicate]);
}

export function ContextualApprovalCard({
  question,
}: {
  question: ApprovalQuestionItem;
}) {
  const { meta } = useControlPlane();
  const { canWrite, outbox, dispatchCommand } = useOutbox();
  const { navigate } = useRouter();
  const { pushToast } = usePreferences();
  const [expandedChoice, setExpandedChoice] = useState<string | null>(null);

  if (!meta) return null;

  const isSubmitting =
    (outbox.lifecycle === "submitting" || outbox.lifecycle === "accepted") &&
    outbox.intent?.command_type === "submit_decision_answer" &&
    outbox.intent?.preconditions?.question_id === question.question_id;

  const approveChoice = question.options.includes("approve")
    ? "approve"
    : question.options[0] ?? "approve";
  const declineChoice = question.options.includes("decline") ? "decline" : null;
  const confirmVerb = question.impact.confirm_verb ?? "Confirm Approval";

  const impactRows = extractApprovalImpactRows(
    question.impact as unknown as Record<string, unknown>
  );
  const highImpact = isHighImpactApproval(question);
  const whatChanges =
    impactRows.length > 0
      ? impactRows
      : [
          { label: "Decision", value: question.title },
          { label: "Kind", value: question.kind },
        ];
  const whatStaysUntouched = question.impact.what_stays_untouched ?? [
    { label: "Audit Trail", value: "Decision receipt sealed in command_receipt" },
    { label: "Other Systems", value: "Unrelated domains remain unaffected" },
  ];

  return (
    <Card
      variant="raised"
      density="compact"
      title={question.title}
      description={`${question.summary} · Requested by ${question.created_by_name}`}
      headerAction={
        <Inline gap={6} align="center" wrap>
          <Badge tone="brand" dot={false}>
            Approval Needed
          </Badge>
          {question.respond_by_ns ? (
            <Text variant="meta" className="sd-tabular">
              Due {formatDeadlineNs(question.respond_by_ns)}
            </Text>
          ) : null}
        </Inline>
      }
    >
      <Stack gap={8}>
        {impactRows.length > 0 ? (
          <div className="sd-ctx-impact-strip" aria-label="Proposed impact summary">
            {impactRows.map((row, idx) => (
              <span key={`${question.question_id}-ctx-${idx}`} className="sd-ctx-impact-item">
                <Text variant="meta" className="sd-tone-muted">
                  {row.label}:
                </Text>
                <Text variant="meta" className="sd-tabular">
                  {row.value}
                </Text>
              </span>
            ))}
          </div>
        ) : null}
        <Inline justify="between" align="center" gap={8} wrap>
          <Inline gap={8} align="center" wrap>
            <Button
              emphasis="filled"
              tone="brand"
              size="compact"
              shape="pill"
              disabled={!canWrite}
              onClick={() =>
                setExpandedChoice((cur) => (cur === approveChoice ? null : approveChoice))
              }
            >
              {expandedChoice === approveChoice ? "Close" : confirmVerb}
            </Button>
            {declineChoice ? (
              <Button
                emphasis="soft"
                tone="danger"
                size="compact"
                shape="pill"
                disabled={!canWrite}
                onClick={() =>
                  setExpandedChoice((cur) => (cur === declineChoice ? null : declineChoice))
                }
              >
                {expandedChoice === declineChoice ? "Close" : "Decline"}
              </Button>
            ) : null}
          </Inline>
          <Button
            emphasis="quiet"
            size="compact"
            shape="pill"
            onClick={() =>
              navigate(`/approvals/${encodeURIComponent(question.question_id)}`)
            }
          >
            Open in Approvals
          </Button>
        </Inline>

        {expandedChoice ? (
          <ControlledInlineConfirm
            open
            surface="inline"
            pending={isSubmitting}
            onCancel={() => setExpandedChoice(null)}
            decision={{
              id: `ctx-approval-${question.question_id}-${expandedChoice}`,
              revision: `${question.question_id}:${question.revision}:${question.payload_hash}`,
              title:
                expandedChoice === "decline"
                  ? `Decline: ${question.title}`
                  : `${confirmVerb}: ${question.title}`,
              consequence:
                question.impact.consequence_note ??
                "Applies this Board decision identically to approving in the unified Approvals queue.",
              confirmLabel:
                expandedChoice === "decline" ? "Confirm Decline" : confirmVerb,
              destructive: expandedChoice === "decline" || Boolean(question.impact.destructive),
              available: canWrite,
              requireReason: true,
              defaultReason: highImpact
                ? ""
                : expandedChoice === "decline"
                  ? `Board declined: ${question.title}`
                  : `Board approved: ${question.title}`,
              reasonPlaceholder: highImpact
                ? "Enter explicit Board rationale before confirming..."
                : undefined,
              whatChanges,
              whatStaysUntouched,
              technicalDetails: [
                { label: "command_type", value: "approval.decide" },
                { label: "approval_id", value: question.approval_id ?? question.question_id },
                { label: "decision", value: expandedChoice },
                { label: "expected_revision", value: String(question.revision) },
              ],
            }}
            onConfirm={async ({ reason }) => {
              const approvalId = question.approval_id ?? question.question_id;
              const lifecycle = await dispatchCommand({
                company_id: meta.company_id,
                command_id: newCommandId("apr-decide"),
                command_type: "approval.decide",
                contract_version: "1",
                preconditions: {
                  approval_id: approvalId,
                  expected_revision: question.revision,
                },
                payload: {
                  approval_id: approvalId,
                  expected_revision: question.revision,
                  decision: expandedChoice === "accept" ? "approve" : expandedChoice,
                  resolution: { reason },
                },
                label: `${expandedChoice === "decline" ? "Decline" : "Approve"}: ${question.title}`,
                sent_ns: Date.now() * 1_000_000,
              });
              if (lifecycle === "applied") {
                setExpandedChoice(null);
                pushToast(
                  expandedChoice === "decline"
                    ? `Declined "${question.title}".`
                    : `Approved "${question.title}".`
                );
              }
            }}
          />
        ) : null}
      </Stack>
    </Card>
  );
}

export function ContextualApprovalList({
  questions,
}: {
  questions: ApprovalQuestionItem[];
}) {
  if (questions.length === 0) return null;
  return (
    <Stack gap={12}>
      {questions.map((q) => (
        <ContextualApprovalCard key={q.question_id} question={q} />
      ))}
    </Stack>
  );
}
