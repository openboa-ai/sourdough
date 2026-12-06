import { useState } from "react";
import { Button, ButtonGroup, Dialog, DisclosureRow, Stack, Text } from "@openboa/yogurt";
import { HoldToCommitButton } from "../ui/HoldToCommitButton";

interface ConsequenceConfirmProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description?: string;
  whatChanges: string;
  whatStaysUntouched: string;
  consequenceNote?: string;
  technicalDetails?: Array<{ label: string; value: string }>;
  confirmLabel: string;
  tone?: "brand" | "danger";
  requireHold?: boolean;
  onConfirm: () => Promise<void> | void;
}

export function ConsequenceConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  whatChanges,
  whatStaysUntouched,
  consequenceNote,
  technicalDetails,
  confirmLabel,
  tone = "brand",
  requireHold,
  onConfirm,
}: ConsequenceConfirmProps) {
  const [submitting, setSubmitting] = useState(false);
  const useHoldInterlock = requireHold ?? tone === "danger";

  const handleConfirm = async () => {
    setSubmitting(true);
    try {
      await onConfirm();
      onOpenChange(false);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange} title={title} description={description}>
      <Stack gap={16}>
        <dl className="sd-impact-dl">
          <dt>What changes</dt>
          <dd>{whatChanges}</dd>
          <dt>Stays untouched</dt>
          <dd>{whatStaysUntouched}</dd>
        </dl>

        {consequenceNote && <Text variant="help">{consequenceNote}</Text>}

        {technicalDetails && technicalDetails.length > 0 && (
          <DisclosureRow label="Technical details">
            <dl className="sd-impact-dl">
              {technicalDetails.map((item) => (
                <div key={item.label} style={{ display: "contents" }}>
                  <dt>{item.label}</dt>
                  <dd className="sd-tabular sd-mono">{item.value}</dd>
                </div>
              ))}
            </dl>
          </DisclosureRow>
        )}

        <ButtonGroup label="Confirmation actions" justify="end">
          <Button emphasis="quiet" disabled={submitting} onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          {useHoldInterlock ? (
            <HoldToCommitButton
              label={confirmLabel}
              tone={tone === "danger" ? "danger" : "brand"}
              disabled={submitting}
              onCommit={handleConfirm}
            />
          ) : (
            <Button
              emphasis="filled"
              tone={tone === "danger" ? "danger" : "brand"}
              pending={submitting}
              onClick={() => void handleConfirm()}
            >
              {confirmLabel}
            </Button>
          )}
        </ButtonGroup>
      </Stack>
    </Dialog>
  );
}
