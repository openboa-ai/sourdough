import {
  Badge,
  Button,
  List,
  ListRow,
  Notice,
  RadioGroup,
  Status,
  Textarea,
  TextField,
} from "@openboa/yogurt";
import { type FormEvent, useMemo, useState } from "react";
import type { SourdoughAdminClient } from "../api/client";
import type { AgentItem, DirectCeoPrefill, InboxItem, WorkItem } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import { agentDisplayName, formatRelativeNs, normalizeAgentId } from "../state/format";
import { AgentGlyph } from "../ui/AgentGlyph";
import styles from "./Pages.module.css";

function statusForInbox(state: string): {
  label: string;
  tone: "brand" | "success" | "danger" | "neutral" | "warning";
} {
  if (state === "running") return { label: "Working", tone: "brand" };
  if (state === "done") return { label: "Done", tone: "success" };
  if (state === "dead_letter") return { label: "Failed", tone: "danger" };
  if (state === "cancelled") return { label: "Cancelled", tone: "neutral" };
  return { label: "Queued", tone: "warning" };
}

function buildPrefillKey(prefill: DirectCeoPrefill | null | undefined): string {
  if (!prefill) return "";
  return JSON.stringify([
    prefill.contextLabel ?? "",
    prefill.initialText ?? "",
    Boolean(prefill.createGoal),
    Boolean(prefill.urgent),
  ]);
}

function resolveSubmitButtonLabel(params: {
  sending: boolean;
  createGoal: boolean;
  urgentInterrupt: boolean;
  ceoName: string;
}): string {
  if (params.sending) return "Sending…";
  if (params.createGoal && !params.urgentInterrupt) {
    return `Delegate initiative to ${params.ceoName}`;
  }
  if (params.urgentInterrupt) return `Interrupt & redirect ${params.ceoName}`;
  return `Send directive to ${params.ceoName}`;
}

async function submitDirectiveAction(params: {
  client: SourdoughAdminClient;
  ceoId: string;
  ceoName: string;
  trimmed: string;
  goalTitle: string;
  createGoal: boolean;
  urgentInterrupt: boolean;
  contextLabel: string | undefined;
}): Promise<string> {
  const { client, ceoId, ceoName, trimmed, goalTitle, createGoal, urgentInterrupt, contextLabel } =
    params;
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
    return `Delegated initiative "${title}" to ${ceoName}.`;
  }
  const body = !createGoal && contextLabel ? `[${contextLabel}] ${trimmed}` : trimmed;
  const mode = urgentInterrupt ? "interrupt_redirect" : "follow_up";
  const res = await client.steerAgent(ceoId, mode, body);
  if (res.paused) {
    return `Directive queued for ${ceoName} (will execute once pause is lifted).`;
  }
  return res.interrupted_shift_id
    ? `Interrupted active run and redirected ${ceoName}.`
    : `Directive queued for ${ceoName}.`;
}

function DirectCeoContextRail({
  ceoId,
  ceoName,
  ceoAgent,
  ceoRunning,
  companyPaused,
  agents,
  recentDirectives,
  ceoInitiatives,
  onOpenWorkDetail,
}: {
  ceoId: string;
  ceoName: string;
  ceoAgent: AgentItem | undefined;
  ceoRunning: boolean;
  companyPaused: boolean;
  agents: AgentItem[];
  recentDirectives: readonly InboxItem[];
  ceoInitiatives: readonly WorkItem[];
  onOpenWorkDetail: (workId: string) => void;
}) {
  const statusTone = companyPaused ? "danger" : ceoRunning ? "brand" : "success";
  const statusLabel = companyPaused ? "Paused" : ceoRunning ? "Working" : "Ready";

  return (
    <aside className="sd-record-rail" aria-label="Executive Lead status and recent directives">
      <div className={`sd-card-block ${styles.leadCard}`}>
        <div className="sd-agent-identity">
          <AgentGlyph
            agentId={ceoId}
            agents={agents}
            size={42}
            state={ceoRunning ? "working" : "ready"}
          />
          <div className="sd-agent-title-block">
            <div className="sd-inline-6">
              <span className="sd-label">{ceoName}</span>
              {ceoAgent?.provider && <Badge dot={false}>{ceoAgent.provider}</Badge>}
            </div>
            <Status tone={statusTone} label={statusLabel} />
          </div>
        </div>
      </div>

      <div>
        <span className="sd-section-title">Recent directive status</span>
        {recentDirectives.length === 0 ? (
          <p className="sd-muted-small sd-mt-8">No recent directives in inbox.</p>
        ) : (
          <div className="sd-feed-list sd-mt-8">
            {recentDirectives.map((item) => {
              const st = statusForInbox(item.state);
              return (
                <div key={item.item_id} className={`sd-feed-row ${styles.staticFeedRow}`}>
                  <Status tone={st.tone} label={st.label} />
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
        <span className="sd-section-title">
          Active {ceoName} work ({ceoInitiatives.length})
        </span>
        {ceoInitiatives.length === 0 ? (
          <p className="sd-muted-small sd-mt-8">No active items assigned.</p>
        ) : (
          <div className="sd-mt-8">
            <List label={`Active ${ceoName} work`}>
              {ceoInitiatives.map((w) => (
                <ListRow
                  key={w.work_id}
                  title={w.title}
                  onActivate={() => onOpenWorkDetail(w.work_id)}
                />
              ))}
            </List>
          </div>
        )}
      </div>
    </aside>
  );
}

function DirectCeoComposer({
  prefill,
  ceoId,
  ceoName,
  ceoRunning,
  companyPaused,
}: {
  prefill?: DirectCeoPrefill | null;
  ceoId: string;
  ceoName: string;
  ceoRunning: boolean;
  companyPaused: boolean;
}) {
  const { client, goBack, refreshAll, pushToast } = useCompany();

  const [goalTitle, setGoalTitle] = useState(prefill?.contextLabel ?? "");
  const [message, setMessage] = useState(prefill?.initialText ?? "");
  const [createGoal, setCreateGoal] = useState(Boolean(prefill?.createGoal));
  const [urgentInterrupt, setUrgentInterrupt] = useState(Boolean(prefill?.urgent));
  const [confirmInterruptOpen, setConfirmInterruptOpen] = useState(false);
  const [sending, setSending] = useState(false);

  const executeDirective = async () => {
    const trimmed = message.trim();
    if (!client || !trimmed) return;
    setSending(true);
    try {
      const toastMsg = await submitDirectiveAction({
        client,
        ceoId,
        ceoName,
        trimmed,
        goalTitle,
        createGoal,
        urgentInterrupt,
        contextLabel: prefill?.contextLabel,
      });
      pushToast(toastMsg);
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

  const isInitiative = createGoal && !urgentInterrupt;

  return (
    <>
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

        <RadioGroup
          label="Directive type"
          presentation="cards"
          value={isInitiative ? "initiative" : "directive"}
          onValueChange={(next) => {
            if (next === "initiative") {
              setCreateGoal(true);
              setUrgentInterrupt(false);
            } else {
              setCreateGoal(false);
            }
          }}
          options={[
            {
              id: "directive",
              label: "Executive directive",
              description: `Priority guidance delivered straight to ${ceoName}'s inbox.`,
            },
            {
              id: "initiative",
              label: "Track as Company Initiative",
              description:
                "Creates a durable Work initiative so sub-tasks and deliverables link back.",
            },
          ]}
        />

        {isInitiative && (
          <TextField
            id="direct-goal-title"
            label="Initiative title"
            placeholder="e.g. Deliver Q2 enterprise onboarding playbook"
            value={goalTitle}
            onChange={(e) => setGoalTitle(e.target.value)}
          />
        )}

        <Textarea
          id="direct-message"
          label="Directive or outcome"
          rows={6}
          placeholder="Describe the strategic outcome, constraints, or decision context…"
          value={message}
          onChange={(e) => setMessage(e.target.value)}
          required
        />

        {!createGoal && (
          <RadioGroup
            label="Delivery timing"
            presentation="cards"
            value={urgentInterrupt ? "interrupt" : "queue"}
            onValueChange={(next) => setUrgentInterrupt(next === "interrupt")}
            options={[
              {
                id: "queue",
                label: "Queue for next cycle",
                description:
                  "Cleanly prioritizes at the start of the next run without interrupting current work.",
              },
              {
                id: "interrupt",
                label: "Interrupt & redirect",
                description: `Revokes any running cycle immediately and pivots ${ceoName} onto this directive.`,
              },
            ]}
          />
        )}

        <div className="sd-attention-foot">
          <Button type="button" emphasis="quiet" size="compact" onClick={goBack}>
            Cancel
          </Button>
          <Button
            type="submit"
            emphasis="filled"
            tone={urgentInterrupt ? "danger" : "brand"}
            size="compact"
            disabled={sending || !message.trim()}
          >
            {resolveSubmitButtonLabel({ sending, createGoal, urgentInterrupt, ceoName })}
          </Button>
        </div>
      </form>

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
    </>
  );
}

export function DirectCeoPage({ prefill }: { prefill?: DirectCeoPrefill | null }) {
  const { data, openWorkDetail } = useCompany();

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

  const prefillKey = buildPrefillKey(prefill);

  return (
    <div className="sd-record-layout">
      <DirectCeoComposer
        key={prefillKey}
        {...(prefill !== undefined ? { prefill } : {})}
        ceoId={ceoId}
        ceoName={ceoName}
        ceoRunning={ceoRunning}
        companyPaused={companyPaused}
      />

      <DirectCeoContextRail
        ceoId={ceoId}
        ceoName={ceoName}
        ceoAgent={ceoAgent}
        ceoRunning={ceoRunning}
        companyPaused={companyPaused}
        agents={data.agents}
        recentDirectives={recentDirectives}
        ceoInitiatives={ceoInitiatives}
        onOpenWorkDetail={openWorkDetail}
      />
    </div>
  );
}
