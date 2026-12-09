import { Button } from "@openboa/yogurt";
import { CommandBar, type CommandBarMode } from "@openboa/yogurt/agent-kit";
import { useMemo, useState } from "react";
import type { SourdoughAdminClient } from "../../api/client";
import type { AgentItem } from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useCompany } from "../../state/companyStore";
import { activeAgentsOnly, agentDisplayName } from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";

type CommandMode = "directive" | "initiative" | "interrupt";

const MODES: ReadonlyArray<CommandBarMode> = [
  { id: "directive", label: "Directive" },
  { id: "initiative", label: "Initiative" },
  { id: "interrupt", label: "Interrupt", danger: true },
];

function isCommandMode(value: string): value is CommandMode {
  return value === "directive" || value === "initiative" || value === "interrupt";
}

async function sendExecutiveCommand(
  client: SourdoughAdminClient,
  ceo: AgentItem,
  ceoName: string,
  overrideMode: CommandMode,
  trimmed: string,
): Promise<{ receipt: string; toast: string }> {
  if (overrideMode === "initiative") {
    const titleLine = trimmed.split("\n")[0]?.slice(0, 120) ?? trimmed;
    await client.callAction("work.create", {
      title: titleLine,
      description: trimmed,
      kind: "initiative",
      priority: 2,
      assignee_id: ceo.agent_id,
      reviewer_id: "board:owner",
    });
    return {
      receipt: `Initiative assigned to ${ceoName}`,
      toast: `Tracked initiative for ${ceoName}.`,
    };
  }
  const isInterrupt = overrideMode === "interrupt";
  await client.steerAgent(ceo.agent_id, isInterrupt ? "interrupt_redirect" : "follow_up", trimmed);
  return {
    receipt: isInterrupt ? `Redirected ${ceoName} immediately` : `Queued directive for ${ceoName}`,
    toast: isInterrupt
      ? `Redirected ${ceoName}'s active cycle.`
      : `Queued directive for ${ceoName}.`,
  };
}

function commandPlaceholder(isPaused: boolean, mode: CommandMode, ceoName: string): string {
  if (isPaused) return "Company is paused — resume to dispatch directives…";
  if (mode === "initiative") return `Track a new company initiative with ${ceoName}…`;
  if (mode === "interrupt") return `Interrupt ${ceoName}'s active cycle and redirect…`;
  return `Direct ${ceoName} or delegate an initiative…`;
}

export interface ExecutiveCommandBarProps {
  onOpenPalette?: () => void;
}

export function ExecutiveCommandBar({ onOpenPalette }: ExecutiveCommandBarProps) {
  const { client, data, connected, openEmployeeDesk, refreshAll, pushToast } = useCompany();
  const [text, setText] = useState("");
  const [mode, setMode] = useState<CommandMode>("directive");
  const [submitting, setSubmitting] = useState(false);
  const [confirmInterrupt, setConfirmInterrupt] = useState(false);
  const [receipt, setReceipt] = useState<string | null>(null);

  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const ceo = useMemo(
    () => activeAgents.find((a) => a.agent_id === "ceo") ?? activeAgents[0] ?? null,
    [activeAgents],
  );
  const ceoName = ceo ? agentDisplayName(ceo) : "Executive Lead";
  const ceoState = useMemo(
    () =>
      deriveAvatarStateForAgent(
        ceo?.agent_id,
        data.workItems,
        data.shifts,
        data.status?.active_pauses ?? [],
        data.agents,
      ),
    [ceo?.agent_id, data.agents, data.shifts, data.status?.active_pauses, data.workItems],
  );

  const isPaused = (data.status?.active_pauses ?? []).includes("company:all");
  const canSubmit =
    connected && Boolean(client) && Boolean(ceo) && text.trim().length > 0 && !submitting;

  const dispatchNow = async (overrideMode: CommandMode) => {
    const trimmed = text.trim();
    if (!client || !ceo || !trimmed) return;
    setSubmitting(true);
    setReceipt(null);
    try {
      const outcome = await sendExecutiveCommand(client, ceo, ceoName, overrideMode, trimmed);
      setReceipt(outcome.receipt);
      pushToast(outcome.toast);
      setText("");
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Failed to dispatch directive");
    } finally {
      setSubmitting(false);
    }
  };

  const handleSubmit = () => {
    if (!canSubmit) return;
    if (mode === "interrupt") {
      setConfirmInterrupt(true);
      return;
    }
    void dispatchNow(mode);
  };

  const placeholder = commandPlaceholder(isPaused, mode, ceoName);

  return (
    <>
      <CommandBar
        {...(ceo
          ? {
              leading: (
                <Button
                  size="compact"
                  emphasis="quiet"
                  className="sd-dock-avatar-btn"
                  title={`Open ${ceoName}'s Desk`}
                  aria-label={`Open ${ceoName}'s Desk`}
                  onClick={() => openEmployeeDesk(ceo.agent_id)}
                >
                  <AgentGlyph
                    agentId={ceo.agent_id}
                    agents={data.agents}
                    state={ceoState}
                    size={28}
                    showOrbit={false}
                  />
                </Button>
              ),
            }
          : {})}
        value={text}
        onChange={(next) => {
          setText(next);
          if (receipt) setReceipt(null);
        }}
        onSubmit={handleSubmit}
        placeholder={placeholder}
        inputLabel={`Direct ${ceoName}`}
        disabled={!connected || submitting}
        canSubmit={canSubmit}
        submitLabel={mode === "interrupt" ? "Interrupt & redirect" : "Send directive"}
        modes={MODES}
        activeMode={mode}
        onModeChange={(id) => {
          if (isCommandMode(id)) setMode(id);
        }}
        {...(onOpenPalette ? { shortcutLabel: "⌘K", onShortcutClick: onOpenPalette } : {})}
        receipt={receipt}
      />

      <ConsequenceConfirmDialog
        open={confirmInterrupt}
        onOpenChange={setConfirmInterrupt}
        title={`Interrupt ${ceoName}'s active cycle?`}
        description="Revokes the active cycle token and immediately pivots to your directive."
        whatChanges={`${ceoName}'s running cycle (if active) is cancelled and restarted immediately with your priority-0 directive.`}
        whatStaysUntouched="Committed main branch state, other specialists' sandboxes, and financial ledger history remain untouched."
        confirmLabel="Interrupt & redirect"
        tone="danger"
        onConfirm={() => dispatchNow("interrupt")}
      />
    </>
  );
}
