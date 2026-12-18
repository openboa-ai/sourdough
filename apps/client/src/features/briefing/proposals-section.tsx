import {
  Badge,
  Button,
  ButtonGroup,
  Disclosure,
  EmptyResult,
  Heading,
  Notice,
  Stack,
  Text,
  Textarea,
} from "@openboa/yogurt";
import {
  ApprovalFolio,
  Receipt,
  type ReceiptRecord,
  type RiskTier,
} from "@openboa/yogurt/agent-kit";
import { useRef, useState } from "react";
import type { ProposalRecord, ResolveProposalInput, StopKind } from "../../api/types";
import { formatLosslessJson, formatShortTimestamp } from "../../shared/money";

interface ProposalsSectionProps {
  readonly proposals: readonly ProposalRecord[];
  readonly onResolve: (proposalId: string, input: ResolveProposalInput) => Promise<ProposalRecord>;
}

const STOP_LABELS: Record<StopKind, string> = {
  financial_threshold: "Financial threshold",
  authority_expansion: "Authority expansion",
  irreversible_external: "Irreversible external action",
  unresolvable_deadlock: "Unresolvable deadlock",
};

function riskTierForStop(stopKind: StopKind): RiskTier {
  return stopKind === "unresolvable_deadlock" ? "tier-2" : "tier-3";
}

function isIrreversibleStop(stopKind: StopKind): boolean {
  return stopKind === "financial_threshold" || stopKind === "irreversible_external";
}

function isUnknownReconcileProposal(proposal: ProposalRecord): boolean {
  if (proposal.action_kind !== "external_action") {
    return false;
  }
  try {
    const parsed: unknown = JSON.parse(proposal.payload_json);
    return (
      typeof parsed === "object" &&
      parsed !== null &&
      "reconcile_probe_status" in parsed &&
      parsed.reconcile_probe_status === "inconclusive"
    );
  } catch {
    return false;
  }
}

function receiptStateForProposal(updated: ProposalRecord): ReceiptRecord["state"] {
  if (updated.fulfillment_status === "failed") {
    return "failed";
  }
  if (updated.fulfillment_status === "pending") {
    return "pending";
  }
  return "confirmed";
}

interface ProposalItemProps {
  readonly proposal: ProposalRecord;
  readonly onResolve: (proposalId: string, input: ResolveProposalInput) => Promise<ProposalRecord>;
  readonly onReceipt: (receipt: ReceiptRecord) => void;
  readonly onOutcomeError: (proposalId: string, message: string) => void;
}

function ProposalItem({ proposal, onResolve, onReceipt, onOutcomeError }: ProposalItemProps) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const inFlightRef = useRef(false);

  const needsReconcile = isUnknownReconcileProposal(proposal);
  const shortSha = proposal.payload_sha256.slice(0, 12);

  async function executeResolution(input: ResolveProposalInput): Promise<void> {
    if (inFlightRef.current) {
      return;
    }
    inFlightRef.current = true;
    setBusy(true);
    setErrorText(null);
    try {
      const updated = await onResolve(proposal.proposal_id, input);
      onReceipt({
        id: updated.proposal_id,
        state: receiptStateForProposal(updated),
        description: `Recorded ${updated.status} on revision ${shortSha}.`,
        source: "Control Plane",
        asOf: formatShortTimestamp(updated.resolved_at),
        revision: shortSha,
        facts: [
          { id: "proposal", label: "Proposal", value: updated.proposal_id },
          { id: "status", label: "Status", value: updated.status },
          { id: "fulfillment", label: "Fulfillment", value: updated.fulfillment_status },
          { id: "sha", label: "Payload SHA", value: shortSha },
        ],
      });
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "Failed to resolve proposal.";
      onOutcomeError(proposal.proposal_id, message);
      throw err;
    } finally {
      inFlightRef.current = false;
      setBusy(false);
    }
  }

  async function submitSecondary(input: ResolveProposalInput): Promise<void> {
    try {
      await executeResolution(input);
    } catch (err: unknown) {
      setErrorText(err instanceof Error ? err.message : "Failed to resolve proposal.");
    }
  }

  const rejectProps = needsReconcile
    ? {}
    : {
        rejectLabel: "Reject",
        onReject: () => {
          void submitSecondary({
            action: "reject",
            expected_payload_sha256: proposal.payload_sha256,
            resolution_note: note,
          });
        },
      };

  return (
    <ApprovalFolio
      id={proposal.proposal_id}
      revision={shortSha}
      title={proposal.title}
      consequence={proposal.summary}
      reversibility={isIrreversibleStop(proposal.stop_kind) ? "irreversible" : "reversible"}
      riskTier={riskTierForStop(proposal.stop_kind)}
      source={STOP_LABELS[proposal.stop_kind]}
      asOf={formatShortTimestamp(proposal.created_at)}
      confirmLabel={needsReconcile ? "Confirm committed" : "Approve action"}
      pending={busy}
      onApprove={async () => {
        if (needsReconcile) {
          await executeResolution({
            action: "reconcile",
            expected_payload_sha256: proposal.payload_sha256,
            reconcile_outcome: "succeeded",
            resolution_note: note,
          });
          return;
        }
        await executeResolution({
          action: "approve",
          expected_payload_sha256: proposal.payload_sha256,
          resolution_note: note,
        });
      }}
      {...rejectProps}
    >
      <div className="sd-proposal-extras">
        <div className="sd-proposal-meta">
          <Badge tone="neutral">{proposal.action_kind}</Badge>
          <Text variant="meta">Work: {proposal.work_id ?? "Company-wide"}</Text>
          <Text variant="meta">CAS SHA: {shortSha}</Text>
        </div>
        {errorText !== null && (
          <Notice title="Resolution failed" tone="danger">
            {errorText}
          </Notice>
        )}
        <Textarea
          id={`note-${proposal.proposal_id}`}
          label={
            needsReconcile
              ? "Reconciliation note (optional)"
              : "Founder note (optional for approve/reject, required for steer)"
          }
          rows={2}
          value={note}
          onChange={(event) => {
            setNote(event.currentTarget.value);
          }}
        />
        <ButtonGroup label="Secondary proposal actions">
          {needsReconcile ? (
            <Button
              emphasis="quiet"
              size="compact"
              disabled={busy}
              onClick={() => {
                void submitSecondary({
                  action: "reconcile",
                  expected_payload_sha256: proposal.payload_sha256,
                  reconcile_outcome: "failed",
                  resolution_note: note,
                });
              }}
            >
              Reconcile as failed
            </Button>
          ) : (
            <Button
              emphasis="soft"
              size="compact"
              disabled={busy || note.trim() === ""}
              onClick={() => {
                void submitSecondary({
                  action: "steer",
                  expected_payload_sha256: proposal.payload_sha256,
                  resolution_note: note,
                });
              }}
            >
              Steer with note
            </Button>
          )}
        </ButtonGroup>
        <Disclosure label="Inspect exact CAS payload">
          <pre className="sd-payload-pre">{formatLosslessJson(proposal.payload_json)}</pre>
        </Disclosure>
      </div>
    </ApprovalFolio>
  );
}

/** Pending Founder Human Stops requiring explicit CAS approval, steering, or reconciliation. */
export function ProposalsSection({ proposals, onResolve }: ProposalsSectionProps) {
  const [lastReceipt, setLastReceipt] = useState<ReceiptRecord | null>(null);
  const [lastError, setLastError] = useState<{
    readonly proposalId: string;
    readonly message: string;
  } | null>(null);

  const showDetachedError =
    lastError !== null && !proposals.some((item) => item.proposal_id === lastError.proposalId);

  return (
    <Stack gap={16}>
      <div className="sd-proposal-meta">
        <Heading level={2}>Pending Human Stops</Heading>
        <Badge tone={proposals.length > 0 ? "warning" : "neutral"}>{proposals.length}</Badge>
      </div>
      {lastReceipt !== null && <Receipt record={lastReceipt} />}
      {showDetachedError && (
        <Notice title="Proposal resolution outcome" tone="danger">
          {lastError.message}
        </Notice>
      )}
      {proposals.length === 0 ? (
        <EmptyResult
          title="No decisions waiting on you"
          description="Autonomous operations continue inside charter boundaries. Any financial threshold, authority expansion, or irreversible external write appears here."
        />
      ) : (
        <Stack gap={16}>
          {proposals.map((proposal) => (
            <ProposalItem
              key={proposal.proposal_id}
              proposal={proposal}
              onResolve={onResolve}
              onReceipt={(receipt) => {
                setLastError(null);
                setLastReceipt(receipt);
              }}
              onOutcomeError={(proposalId, message) => {
                setLastError({ proposalId, message });
              }}
            />
          ))}
        </Stack>
      )}
    </Stack>
  );
}
