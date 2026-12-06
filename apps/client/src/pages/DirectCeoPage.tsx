import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Notice } from "@openboa/yogurt";
import type { DirectCeoPrefill } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import {
  agentDisplayName,
  formatRelativeNs,
  normalizeAgentId,
} from "../state/format";
import { OpticalAvatarFrame } from "../ui/OpticalAvatarFrame";
import { StatusDot } from "../ui/StatusDot";

export function DirectCeoPage({ prefill }: { prefill?: DirectCeoPrefill | null }) {
  const { client, data, goBack, openWorkDetail, refreshAll, pushToast } = useCompany();

  const [goalTitle, setGoalTitle] = useState(prefill?.contextLabel ?? "");
  const [message, setMessage] = useState(prefill?.initialText ?? "");
  const [createGoal, setCreateGoal] = useState(Boolean(prefill?.createGoal));
  const [urgentInterrupt, setUrgentInterrupt] = useState(Boolean(prefill?.urgent));
  const [confirmInterruptOpen, setConfirmInterruptOpen] = useState(false);
  const [sending, setSending] = useState(false);

  const ceoAgent = data.agents.find((a) => a.agent_id === "ceo") ?? data.agents[0];
  const ceoId = ceoAgent?.agent_id ?? "ceo";
  const ceoName = ceoAgent ? agentDisplayName(ceoAgent) : "Executive Lead";
  const ceoRunning = data.shifts.some(
    (s) => normalizeAgentId(s.agent_id) === ceoId && s.status === "running",
  );
  const companyPaused = (data.status?.active_pauses ?? []).some(
    (p) => p === "company:all" || p === `agent:${ceoId}`,
  );

  const recentDirectives = useMemo(
    () =>
      data.inboxItems
        .filter(
          (i) =>
            normalizeAgentId(i.agent_id) === ceoId &&
            (i.topic === "board.steer" ||
              i.topic === "work.assigned" ||
              i.topic === "work.created"),
        )
        .slice(0, 5),
    [data.inboxItems, ceoId],
  );

  const ceoInitiatives = useMemo(
    () =>
      data.workItems
        .filter(
          (w) =>
            normalizeAgentId(w.assignee_id) === ceoId &&
            w.status !== "done" &&
            w.status !== "cancelled",
        )
        .slice(0, 5),
    [data.workItems, ceoId],
  );

  useEffect(() => {
    setMessage(prefill?.initialText ?? "");
    setGoalTitle(prefill?.contextLabel ?? "");
    setCreateGoal(Boolean(prefill?.createGoal));
    setUrgentInterrupt(Boolean(prefill?.urgent));
  }, [prefill]);

  const executeDirective = async () => {
    const trimmed = message.trim();
    if (!client || !trimmed) return;
    const body =
      !createGoal && prefill?.contextLabel ? `[${prefill.contextLabel}] ${trimmed}` : trimmed;

    setSending(true);
    try {
      // Single-wake invariant: work.create XOR steerAgent
      if (createGoal && !urgentInterrupt) {
        const title = goalTitle.trim() || trimmed.slice(0, 72);
        await client.callAction("work.create", {
          kind: "initiative",
          title,
          description: trimmed,
          assignee_id: ceoId,
          reviewer_id: "board:owner",
          priority: 1,
        });
        pushToast(`Delegated initiative "${title}" to ${ceoName}.`);
      } else {
        const mode = urgentInterrupt ? "interrupt_redirect" : "follow_up";
        const res = await client.steerAgent(ceoId, mode, body);
        if (res.paused) {
          pushToast(`Directive queued for ${ceoName} (will execute once pause is lifted).`);
        } else {
          pushToast(
            res.interrupted_shift_id
              ? `Interrupted active run and redirected ${ceoName}.`
              : `Directive queued for ${ceoName}.`,
          );
        }
      }
      setMessage("");
      setGoalTitle("");
      await refreshAll();
      goBack();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not send directive.");
    } finally {
      setSending(false);
    }
  };

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!message.trim()) return;
    if (urgentInterrupt && ceoRunning) {
      setConfirmInterruptOpen(true);
      return;
    }
    void executeDirective();
  };

  const statusForInbox = (state: string) => {
    if (state === "running") return { label: "Working", tone: "brand" as const };
    if (state === "done") return { label: "Done", tone: "success" as const };
    if (state === "dead_letter") return { label: "Failed", tone: "danger" as const };
    if (state === "cancelled") return { label: "Cancelled", tone: "neutral" as const };
    return { label: "Queued", tone: "warning" as const };
  };

  return (
    <div className="sd-record-layout">
      {/* Main Composer (68%) */}
      <form className="sd-record-main" onSubmit={handleSubmit}>
        <div>
          <h1 className="sd-md-h1">Direct {ceoName}</h1>
          <p className="sd-muted-small">
            Your single strategic line. Issue a priority shift or company initiative — {ceoName}{" "}
            delegates and coordinates specialists autonomously.
          </p>
        </div>

        {companyPaused && (
          <Notice tone="warning" title="Company is currently paused">
            You can queue this directive now; it will start automatically once operations resume.
          </Notice>
        )}

        <div className="sd-radio-cards">
          <button
            type="button"
            className="sd-radio-card"
            data-selected={!createGoal ? "true" : "false"}
            onClick={() => setCreateGoal(false)}
          >
            <span className="sd-label">Executive directive</span>
            <span className="sd-muted-small">
              Priority guidance delivered straight to {ceoName}&apos;s inbox.
            </span>
          </button>
          <button
            type="button"
            className="sd-radio-card"
            data-selected={createGoal && !urgentInterrupt ? "true" : "false"}
            onClick={() => {
              setCreateGoal(true);
              setUrgentInterrupt(false);
            }}
          >
            <span className="sd-label">Track as Company Initiative</span>
            <span className="sd-muted-small">
              Creates a durable Work initiative so sub-tasks and deliverables link back.
            </span>
          </button>
        </div>

        {createGoal && !urgentInterrupt && (
          <div>
            <label className="sd-settings-label" htmlFor="direct-goal-title">
              Initiative title
            </label>
            <input
              id="direct-goal-title"
              type="text"
              className="sd-native-input"
              placeholder="e.g. Deliver Q2 enterprise onboarding playbook"
              value={goalTitle}
              onChange={(e) => setGoalTitle(e.target.value)}
              style={{ marginBlockStart: 6 }}
            />
          </div>
        )}

        <div>
          <label className="sd-settings-label" htmlFor="direct-message">
            Directive or outcome
          </label>
          <textarea
            id="direct-message"
            className="sd-native-textarea"
            rows={6}
            placeholder="Describe the strategic outcome, constraints, or decision context…"
            value={message}
            onChange={(e) => setMessage(e.target.value)}
            required
            style={{ marginBlockStart: 6 }}
          />
        </div>

        {!createGoal && (
          <div className="sd-radio-cards">
            <button
              type="button"
              className="sd-radio-card"
              data-selected={!urgentInterrupt ? "true" : "false"}
              onClick={() => setUrgentInterrupt(false)}
            >
              <span className="sd-label">Queue for next cycle</span>
              <span className="sd-muted-small">
                Cleanly prioritizes at the start of the next run without interrupting current work.
              </span>
            </button>
            <button
              type="button"
              className="sd-radio-card"
              data-selected={urgentInterrupt ? "true" : "false"}
              onClick={() => setUrgentInterrupt(true)}
            >
              <span className="sd-label">Interrupt &amp; redirect</span>
              <span className="sd-muted-small">
                Revokes any running cycle immediately and pivots {ceoName} onto this directive.
              </span>
            </button>
          </div>
        )}

        <div className="sd-attention-foot">
          <button type="button" className="sd-mini-btn" onClick={goBack}>
            Cancel
          </button>
          <button
            type="submit"
            className="sd-mini-btn"
            data-tone="brand"
            disabled={sending || !message.trim()}
          >
            {sending
              ? "Sending…"
              : createGoal && !urgentInterrupt
                ? `Delegate initiative to ${ceoName}`
                : urgentInterrupt
                  ? `Interrupt & redirect ${ceoName}`
                  : `Send directive to ${ceoName}`}
          </button>
        </div>
      </form>

      {/* Right Context Rail (308px) */}
      <aside className="sd-record-rail" aria-label="Executive Lead status and recent directives">
        <div className="sd-card-block" style={{ padding: 14 }}>
          <div className="sd-agent-identity">
            <OpticalAvatarFrame
              agentId={ceoId}
              agents={data.agents}
              size={34}
              frameSize="md"
              state={ceoRunning ? "working" : "ready"}
            />
            <div className="sd-agent-title-block">
              <div style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                <span className="sd-label">{ceoName}</span>
                {ceoAgent?.provider && (
                  <span className="sd-runtime-chip">{ceoAgent.provider}</span>
                )}
              </div>
              <StatusDot
                tone={companyPaused ? "danger" : ceoRunning ? "brand" : "success"}
                label={companyPaused ? "Paused" : ceoRunning ? "Working" : "Ready"}
                pulse={ceoRunning && !companyPaused}
              />
            </div>
          </div>
        </div>

        <div>
          <span className="sd-section-title">Recent directive status</span>
          {recentDirectives.length === 0 ? (
            <p className="sd-muted-small" style={{ marginTop: 8 }}>
              No recent directives in inbox.
            </p>
          ) : (
            <div className="sd-feed-list" style={{ marginTop: 8 }}>
              {recentDirectives.map((item) => {
                const st = statusForInbox(item.state);
                return (
                  <div key={item.item_id} className="sd-feed-row" style={{ cursor: "default" }}>
                    <StatusDot tone={st.tone} label={st.label} />
                    <span className="sd-muted-small sd-tabular">
                      {formatRelativeNs(item.created_at_ns)}
                    </span>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        <div>
          <span className="sd-section-title">Active {ceoName} work ({ceoInitiatives.length})</span>
          {ceoInitiatives.length === 0 ? (
            <p className="sd-muted-small" style={{ marginTop: 8 }}>
              No active items assigned.
            </p>
          ) : (
            <div className="sd-feed-list" style={{ marginTop: 8 }}>
              {ceoInitiatives.map((w) => (
                <button
                  key={w.work_id}
                  type="button"
                  className="sd-feed-row"
                  onClick={() => openWorkDetail(w.work_id)}
                >
                  <span className="sd-feed-summary" style={{ color: "var(--yg-text)" }}>
                    {w.title}
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>
      </aside>

      <ConsequenceConfirmDialog
        open={confirmInterruptOpen}
        onOpenChange={setConfirmInterruptOpen}
        title={`Interrupt ${ceoName}'s active cycle?`}
        whatChanges={`Cancels ${ceoName}'s current cycle immediately and launches a new cycle focused on your directive.`}
        whatStaysUntouched="Committed /repo history, ledger books, and other active specialists remain untouched."
        confirmLabel={`Interrupt & redirect ${ceoName}`}
        tone="danger"
        onConfirm={executeDirective}
      />
    </div>
  );
}
