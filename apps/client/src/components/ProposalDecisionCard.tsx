import {
  Badge,
  Button,
  ButtonGroup,
  CausalShutter,
  Disclosure,
  Inline,
  KineticGlyph,
  Stack,
  Surface,
  Text,
  Textarea,
} from "@openboa/yogurt";
import { useState } from "react";
import type { ProposalItem } from "../api/types";
import { formatUtcShort } from "../state/format";

interface ProposalDecisionCardProps {
  readonly proposal: ProposalItem;
  readonly companyPaused: boolean;
  readonly disconnected: boolean;
  readonly onResolve: (input: {
    readonly proposalId: string;
    readonly decision: "approve" | "steer" | "reject";
    readonly payloadSha256: string;
    readonly resolutionNote: string | null;
  }) => Promise<void>;
  readonly onNavigateReconcile?: () => void;
}

function stopReasonLabel(stopKind: string): string {
  if (stopKind === "financial_threshold") return "Financial Threshold";
  if (stopKind === "authority_expansion") return "Authority Expansion";
  if (stopKind === "irreversible_external") return "Irreversible External Action";
  return "Unresolvable Deadlock";
}

export function ProposalDecisionCard({
  proposal,
  companyPaused,
  disconnected,
  onResolve,
  onNavigateReconcile,
}: ProposalDecisionCardProps) {
  const [note, setNote] = useState("");
  const [pending, setPending] = useState(false);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  const isDeadlockReconcile = proposal.action_kind === "deadlock_reconcile";
  const isDeadlockRetry = proposal.action_kind === "deadlock_retry";
  const rawFinancialAmount = proposal.proposed_action.amount_micros;
  const isUnknownFinancialAmount =
    proposal.action_kind === "external_action" &&
    proposal.proposed_action.action_risk === "financial" &&
    (typeof rawFinancialAmount !== "number" ||
      !Number.isFinite(rawFinancialAmount) ||
      rawFinancialAmount < 0);
  const execBlocked = companyPaused || disconnected || pending;

  const submitDecision = async (decision: "approve" | "steer" | "reject") => {
    setPending(true);
    setErrMsg(null);
    try {
      await onResolve({
        proposalId: proposal.proposal_id,
        decision,
        payloadSha256: proposal.payload_sha256,
        resolutionNote: note.trim().length > 0 ? note.trim() : null,
      });
    } catch (err: unknown) {
      setErrMsg(err instanceof Error ? err.message : "Resolution failed.");
    } finally {
      setPending(false);
    }
  };

  return (
    <CausalShutter mode="optical" triggerKey={proposal.proposal_id}>
      <Surface variant="raised" className="sd-decision-card">
        <Stack gap={12}>
          <Inline justify="between" align="center" wrap gap={8}>
            <Inline gap={8} align="center">
              <KineticGlyph variant="asterisk" tone="warning" size={14} label="" />
              <Badge tone="warning">{stopReasonLabel(proposal.stop_kind)}</Badge>
              <Badge tone="neutral">{proposal.required_role}</Badge>
              <Text variant="meta" mono>
                {proposal.action_kind}
              </Text>
            </Inline>
            <Text variant="meta" tabular>
              Expires {formatUtcShort(proposal.expires_at)}
            </Text>
          </Inline>

          <Text as="p" variant="reading">
            {proposal.summary}
          </Text>

          {isUnknownFinancialAmount ? (
            <Text as="p" variant="help">
              Financial amount is unspecified; approval is disabled. Steer the agent to quote an
              exact amount or reject this proposal.
            </Text>
          ) : null}

          {errMsg ? (
            <Text as="p" variant="help" className="sd-text-danger">
              {errMsg}
            </Text>
          ) : null}

          {!isDeadlockReconcile ? (
            <Textarea
              label="Guidance or precedent note"
              help="Saved permanently as institutional taste precedent."
              value={note}
              onChange={(e) => setNote(e.target.value)}
              rows={2}
              placeholder="Optional steering note or rejection rationale"
            />
          ) : null}

          <ButtonGroup label="Proposal resolution controls">
            {isDeadlockReconcile ? (
              <Button
                emphasis="filled"
                tone="brand"
                disabled={disconnected}
                onClick={onNavigateReconcile}
              >
                Reconcile Action
              </Button>
            ) : (
              <>
                {!isDeadlockRetry ? (
                  <Button
                    emphasis="filled"
                    tone="brand"
                    disabled={execBlocked || isUnknownFinancialAmount}
                    pending={pending}
                    onClick={() => void submitDecision("approve")}
                  >
                    Approve
                  </Button>
                ) : null}
                <Button
                  emphasis="soft"
                  disabled={execBlocked}
                  onClick={() => void submitDecision("steer")}
                >
                  Steer
                </Button>
                <Button
                  emphasis="quiet"
                  tone="danger"
                  disabled={disconnected || pending}
                  onClick={() => void submitDecision("reject")}
                >
                  Reject
                </Button>
              </>
            )}
          </ButtonGroup>

          <Disclosure label="Technical details">
            <Stack gap={6} className="sd-mono-block">
              <Text as="p" variant="meta" mono>
                proposal_id: {proposal.proposal_id}
              </Text>
              <Text as="p" variant="meta" mono>
                task_id: {proposal.task_id}
              </Text>
              <Text as="p" variant="meta" mono>
                payload_sha256: {proposal.payload_sha256}
              </Text>
              <Text as="code" variant="meta" mono>
                {JSON.stringify(proposal.proposed_action, null, 2)}
              </Text>
            </Stack>
          </Disclosure>
        </Stack>
      </Surface>
    </CausalShutter>
  );
}
