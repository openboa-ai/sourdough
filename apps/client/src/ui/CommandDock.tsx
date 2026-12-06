import { useMemo, useState } from "react";
import { CommandBar, type CommandBarMode } from "@openboa/yogurt";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import { activeAgentsOnly, agentDisplayName } from "../state/format";
import { deriveAvatarStateForAgent } from "../state/graph";
import { AgentGlyph } from "./AgentGlyph";

type CommandMode = "directive" | "initiative" | "interrupt";

const MODES: readonly CommandBarMode[] = [
  { id: "directive", label: "Directive" },
  { id: "initiative", label: "Initiative" },
  { id: "interrupt", label: "Interrupt", danger: true },
];

export interface CommandDockProps {
  onOpenPalette?: () => void;
}

/**
 * Sourdough executive command dock built directly on @openboa/yogurt's SSOT <CommandBar />.
 * Enforces single-wake safety: Directive (`steer:follow_up`) XOR Initiative (`work.create`)
 * XOR Interrupt (`ConsequenceConfirmDialog` -> `steer:interrupt_redirect`).
 */
export function CommandDock({ onOpenPalette }: CommandDockProps) {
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
  const canSubmit = connected && Boolean(client) && Boolean(ceo) && text.trim().length > 0 && !submitting;

  const dispatchNow = async (overrideMode: CommandMode) => {
    const trimmed = text.trim();
    if (!client || !ceo || !trimmed) return;
    setSubmitting(true);
    setReceipt(null);
    try {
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
        setReceipt(`Initiative assigned to ${ceoName}`);
        pushToast(`Tracked initiative for ${ceoName}.`);
      } else {
        await client.steerAgent(
          ceo.agent_id,
          overrideMode === "interrupt" ? "interrupt_redirect" : "follow_up",
          trimmed,
        );
        setReceipt(
          overrideMode === "interrupt"
            ? `Redirected ${ceoName} immediately`
            : `Queued directive for ${ceoName}`,
        );
        pushToast(
          overrideMode === "interrupt"
            ? `Redirected ${ceoName}'s active cycle.`
            : `Queued directive for ${ceoName}.`,
        );
      }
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

  const placeholder = isPaused
    ? "Company is paused — resume to dispatch directives…"
    : mode === "initiative"
      ? `Track a new company initiative with ${ceoName}…`
      : mode === "interrupt"
        ? `Interrupt ${ceoName}'s active cycle and redirect…`
        : `Direct ${ceoName} or delegate an initiative…`;

  return (
    <>
      <CommandBar
        leading={
          ceo ? (
            <button
              type="button"
              className="sd-dock-avatar-btn"
              title={`Open ${ceoName}'s Desk`}
              aria-label={`Open ${ceoName}'s Desk`}
              onClick={() => openEmployeeDesk(ceo.agent_id)}
            >
              <AgentGlyph
                agentId={ceo.agent_id}
                agents={data.agents}
                state={ceoState}
                size={30}
                showOrbit={false}
              />
            </button>
          ) : undefined
        }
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
        onModeChange={(id) => setMode(id as CommandMode)}
        shortcutLabel={onOpenPalette ? "⌘K" : undefined}
        onShortcutClick={onOpenPalette}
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
