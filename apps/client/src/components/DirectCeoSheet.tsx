import { useEffect, useMemo, useState, type FormEvent } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  ButtonGroup,
  Inline,
  List,
  ListRow,
  Notice,
  Sheet,
  Stack,
  Surface,
  Switch,
  Text,
  TextField,
  Textarea,
} from "@openboa/yogurt";
import { useCompany } from "../state/companyStore";
import { agentDisplayName, avatarPropsForAgent, formatRelativeNs } from "../state/format";
import { ConsequenceConfirmDialog } from "./ConsequenceConfirmDialog";

export function DirectCeoSheet() {
  const {
    client,
    data,
    directCeoOpen,
    directCeoPrefill,
    closeDirectCeo,
    refreshAll,
    pushToast,
  } = useCompany();

  const [goalTitle, setGoalTitle] = useState("");
  const [message, setMessage] = useState("");
  const [createGoal, setCreateGoal] = useState(false);
  const [urgentInterrupt, setUrgentInterrupt] = useState(false);
  const [confirmInterruptOpen, setConfirmInterruptOpen] = useState(false);
  const [sending, setSending] = useState(false);

  const ceoAgent = data.agents.find((a) => a.agent_id === "ceo") ?? data.agents[0];
  const ceoId = ceoAgent?.agent_id ?? "ceo";
  const ceoRunning = data.shifts.some((s) => s.agent_id === ceoId && s.status === "running");
  const companyPaused = (data.status?.active_pauses ?? []).some(
    (p) => p === "company:all" || p === `agent:${ceoId}`,
  );

  // Closed-loop directive execution status (Queued -> Working -> Done / Failed)
  const recentDirectives = useMemo(() => {
    return data.inboxItems
      .filter(
        (i) =>
          i.agent_id === ceoId &&
          (i.topic === "board.steer" || i.topic === "work.assigned" || i.topic === "work.created"),
      )
      .slice(0, 4);
  }, [data.inboxItems, ceoId]);

  useEffect(() => {
    if (!directCeoOpen) return;
    setMessage(directCeoPrefill?.initialText ?? "");
    setGoalTitle(directCeoPrefill?.contextLabel ?? "");
    setCreateGoal(Boolean(directCeoPrefill?.createGoal));
    setUrgentInterrupt(Boolean(directCeoPrefill?.urgent));
  }, [directCeoOpen, directCeoPrefill]);

  const executeDirective = async () => {
    const trimmed = message.trim();
    if (!client || !trimmed) return;
    const body =
      !createGoal && directCeoPrefill?.contextLabel
        ? `[${directCeoPrefill.contextLabel}] ${trimmed}`
        : trimmed;

    setSending(true);
    try {
      // Single-wake invariant (Q2): either create durable CEO initiative (work.assigned wakes CEO once)
      // OR send board.steer — never double-waking!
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
        pushToast(`Delegated initiative "${title}" to ${ceoAgent ? agentDisplayName(ceoAgent) : "Executive Lead"}.`);
      } else {
        const mode = urgentInterrupt ? "interrupt_redirect" : "follow_up";
        const res = await client.steerAgent(ceoId, mode, body);
        if (res.paused) {
          pushToast(
            `Directive queued for ${ceoAgent ? agentDisplayName(ceoAgent) : "Executive Lead"} (will execute once pause is lifted).`,
          );
        } else {
          pushToast(
            res.interrupted_shift_id
              ? `Interrupted active run and redirected ${ceoAgent ? agentDisplayName(ceoAgent) : "Executive Lead"}.`
              : `Directive queued for ${ceoAgent ? agentDisplayName(ceoAgent) : "Executive Lead"}.`,
          );
        }
      }
      setMessage("");
      setGoalTitle("");
      closeDirectCeo();
      await refreshAll();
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
    <>
      <Sheet
        open={directCeoOpen}
        onOpenChange={(open) => {
          if (!open) closeDirectCeo();
        }}
        title={`Direct ${ceoAgent ? agentDisplayName(ceoAgent) : "Executive Lead"}`}
        description="Your single strategic contact. Issue an outcome or priority shift — your Executive Lead delegates and coordinates the team autonomously."
      >
        <form onSubmit={handleSubmit}>
          <Stack gap={16}>
            <Surface variant="surface" density="compact">
              <Inline justify="between" align="center" gap={8}>
                <Inline gap={8} align="center">
                  <AgentAvatar
                    {...avatarPropsForAgent(ceoId, data.agents)}
                    size={28}
                    state={ceoRunning ? "working" : "ready"}
                  />
                  <Stack gap={2}>
                    <Text className="sd-label">
                      {ceoAgent ? agentDisplayName(ceoAgent) : "Executive Lead"}
                    </Text>
                    <Text variant="help">
                      {companyPaused
                        ? "Operations paused — directives queue until resume"
                        : ceoRunning
                          ? "Currently executing an autonomous cycle"
                          : "Ready for your next directive"}
                    </Text>
                  </Stack>
                </Inline>
                <Badge tone={companyPaused ? "danger" : ceoRunning ? "brand" : "success"} dot={false}>
                  {companyPaused ? "Paused" : ceoRunning ? "Working" : "Ready"}
                </Badge>
              </Inline>
            </Surface>

            {companyPaused && (
              <Notice tone="warning" title="Company is currently paused">
                You can queue this directive now; it will start automatically once you resume operations.
              </Notice>
            )}

            <Surface variant="surface" density="compact">
              <Stack gap={8}>
                <Switch
                  label="Track as durable company goal on Work board"
                  checked={createGoal && !urgentInterrupt}
                  disabled={urgentInterrupt}
                  onCheckedChange={setCreateGoal}
                />
                <Text variant="help">
                  Creates a top-level objective owned by {ceoAgent ? agentDisplayName(ceoAgent) : "CEO"} so sub-tasks and deliverables link back automatically.
                </Text>
              </Stack>
            </Surface>

            {createGoal && !urgentInterrupt && (
              <TextField
                label="Goal title"
                placeholder="e.g. Deliver Q3 customer onboarding playbook"
                value={goalTitle}
                onChange={(e) => setGoalTitle(e.target.value)}
              />
            )}

            <Textarea
              label={createGoal && !urgentInterrupt ? "Outcome & constraints" : "Directive"}
              placeholder="Describe the outcome you want, policy constraint, or strategic decision..."
              rows={4}
              value={message}
              onChange={(e) => setMessage(e.target.value)}
              required
            />

            <Surface variant="surface" density="compact">
              <Stack gap={6}>
                <Switch
                  label="Interrupt current work immediately"
                  checked={urgentInterrupt}
                  onCheckedChange={(checked) => {
                    setUrgentInterrupt(checked);
                    if (checked) setCreateGoal(false);
                  }}
                />
                <Text variant="help">
                  {urgentInterrupt
                    ? "Stops any active Executive cycle right away and redirects immediately to this directive."
                    : "Default: queues as top-priority follow-up without disrupting in-flight work."}
                </Text>
              </Stack>
            </Surface>

            {recentDirectives.length > 0 && (
              <Stack gap={6}>
                <Text variant="cap">Recent Directive Status</Text>
                <List label="Recent directive delivery" divided>
                  {recentDirectives.map((it) => {
                    const st = statusForInbox(it.state);
                    return (
                      <ListRow
                        key={it.item_id}
                        title={
                          it.topic === "work.assigned" || it.topic === "work.created"
                            ? "Delegated initiative"
                            : "Executive directive"
                        }
                        description={
                          it.last_error
                            ? `Error: ${it.last_error}`
                            : `Updated ${formatRelativeNs(it.updated_at_ns)}`
                        }
                        trailing={
                          <Badge tone={st.tone} dot={false}>
                            {st.label}
                          </Badge>
                        }
                      />
                    );
                  })}
                </List>
              </Stack>
            )}

            <ButtonGroup label="Directive actions" justify="end">
              <Button emphasis="quiet" type="button" onClick={closeDirectCeo}>
                Cancel
              </Button>
              <Button
                emphasis="filled"
                tone={urgentInterrupt ? "danger" : "brand"}
                type="submit"
                pending={sending}
                disabled={!message.trim()}
              >
                {urgentInterrupt
                  ? "Interrupt & redirect"
                  : createGoal
                    ? "Delegate goal to CEO"
                    : "Send directive"}
              </Button>
            </ButtonGroup>
          </Stack>
        </form>
      </Sheet>

      <ConsequenceConfirmDialog
        open={confirmInterruptOpen}
        onOpenChange={setConfirmInterruptOpen}
        title={`Interrupt ${ceoAgent ? agentDisplayName(ceoAgent) : "Executive Lead"}'s active work?`}
        whatChanges="Revokes the active execution token immediately and starts a fresh cycle with your new directive."
        whatStaysUntouched="Already committed /repo changes, posted ledger entries, and other employees remain untouched."
        confirmLabel="Interrupt & redirect"
        tone="danger"
        onConfirm={executeDirective}
      />
    </>
  );
}
