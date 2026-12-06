import { useMemo, useState, type FormEvent } from "react";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import { activeAgentsOnly, agentDisplayName } from "../state/format";
import { deriveAvatarStateForAgent } from "../state/graph";
import { AgentGlyph } from "./AgentGlyph";

type CommandMode = "directive" | "initiative" | "interrupt";

const MODES: ReadonlyArray<{ id: CommandMode; label: string; danger?: boolean }> = [
  { id: "directive", label: "Directive" },
  { id: "initiative", label: "Initiative" },
  { id: "interrupt", label: "Interrupt", danger: true },
];

export interface CommandDockProps {
  onOpenPalette?: () => void;
}

/**
 * Carved -Z executive command well aligned strictly with Sourdough's spatial Z-axis physics.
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
  const canSubmit =
    connected && Boolean(client) && Boolean(ceo) && text.trim().length > 0 && !submitting;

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

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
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
      <form className="sd-cmd-well" onSubmit={handleSubmit}>
        {ceo && (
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
              size={28}
              showOrbit={false}
            />
          </button>
        )}

        <input
          type="text"
          className="sd-cmd-input"
          aria-label={`Direct ${ceoName}`}
          placeholder={placeholder}
          disabled={!connected || submitting}
          value={text}
          onChange={(e) => {
            setText(e.target.value);
            if (receipt) setReceipt(null);
          }}
        />

        {receipt && <span className="sd-cmd-receipt">{receipt}</span>}

        <div className="sd-cmd-modes" role="group" aria-label="Directive mode">
          {MODES.map((m) => (
            <button
              key={m.id}
              type="button"
              className="sd-cmd-mode-btn"
              data-active={mode === m.id ? "true" : "false"}
              data-danger={m.danger ? "true" : "false"}
              aria-pressed={mode === m.id}
              onClick={() => setMode(m.id)}
            >
              {m.label}
            </button>
          ))}
        </div>

        <button
          type="submit"
          className="sd-cmd-send"
          data-danger={mode === "interrupt" ? "true" : "false"}
          aria-label={mode === "interrupt" ? "Interrupt & redirect" : "Send directive"}
          disabled={!canSubmit}
        >
          {mode === "interrupt" ? "Interrupt & redirect" : "↵"}
        </button>

        {onOpenPalette && (
          <button
            type="button"
            className="sd-cmd-kbd"
            aria-label="Open command palette"
            onClick={onOpenPalette}
          >
            ⌘K
          </button>
        )}
      </form>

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
