import { useEffect, useState, type FormEvent } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  ButtonGroup,
  Inline,
  Sheet,
  Stack,
  Surface,
  Switch,
  Text,
  Textarea,
} from "@openboa/yogurt";
import { useCompany } from "../state/companyStore";
import { avatarForAgent } from "../state/format";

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

  const [message, setMessage] = useState("");
  const [urgentInterrupt, setUrgentInterrupt] = useState(false);
  const [sending, setSending] = useState(false);

  const ceoAgent = data.agents.find((a) => a.agent_id === "ceo") ?? data.agents[0];
  const ceoRunning = data.shifts.some(
    (s) => s.agent_id === (ceoAgent?.agent_id ?? "ceo") && s.status === "running",
  );

  useEffect(() => {
    if (!directCeoOpen) return;
    setMessage(directCeoPrefill?.initialText ?? "");
    setUrgentInterrupt(Boolean(directCeoPrefill?.urgent));
  }, [directCeoOpen, directCeoPrefill]);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const trimmed = message.trim();
    if (!client || !trimmed) return;
    const targetId = ceoAgent?.agent_id ?? "ceo";
    const body = directCeoPrefill?.contextLabel
      ? `[${directCeoPrefill.contextLabel}] ${trimmed}`
      : trimmed;

    setSending(true);
    try {
      const mode = urgentInterrupt ? "interrupt_redirect" : "follow_up";
      const res = await client.steerAgent(targetId, mode, body);
      pushToast(
        res.interrupted_shift_id
          ? `Interrupted active work and redirected ${ceoAgent?.display_name ?? "Executive Lead"}.`
          : `Directive queued for ${ceoAgent?.display_name ?? "Executive Lead"}.`,
      );
      setMessage("");
      closeDirectCeo();
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not send directive.");
    } finally {
      setSending(false);
    }
  };

  return (
    <Sheet
      open={directCeoOpen}
      onOpenChange={(open) => {
        if (!open) closeDirectCeo();
      }}
      title={`Direct ${ceoAgent?.display_name ?? "Executive Lead"}`}
      description="Issue a goal, priority shift, or strategic question. Your Executive Lead coordinates the team autonomously."
    >
      <form onSubmit={(e) => void handleSubmit(e)}>
        <Stack gap={16}>
          <Surface variant="surface" density="compact">
            <Inline justify="between" align="center" gap={8}>
              <Inline gap={8} align="center">
                <AgentAvatar
                  agent={avatarForAgent(ceoAgent?.agent_id ?? "ceo")}
                  size={28}
                  state={ceoRunning ? "working" : "ready"}
                />
                <Stack gap={2}>
                  <Text className="sd-label">{ceoAgent?.display_name ?? "Executive Lead"}</Text>
                  <Text variant="help">
                    {ceoRunning ? "Currently executing a Shift" : "Ready for your next directive"}
                  </Text>
                </Stack>
              </Inline>
              <Badge tone={ceoRunning ? "brand" : "success"} dot={false}>
                {ceoRunning ? "Working" : "Ready"}
              </Badge>
            </Inline>
          </Surface>

          {directCeoPrefill?.contextLabel && (
            <Surface variant="outlined" density="compact">
              <Stack gap={2}>
                <Text variant="cap">Attached Context</Text>
                <Text className="sd-label">{directCeoPrefill.contextLabel}</Text>
              </Stack>
            </Surface>
          )}

          <Textarea
            label="Directive"
            placeholder="Describe the outcome you want, policy constraint, or strategic decision..."
            rows={5}
            value={message}
            onChange={(e) => setMessage(e.target.value)}
            required
          />

          <Surface variant="surface" density="compact">
            <Stack gap={6}>
              <Switch
                label="Interrupt current work immediately"
                checked={urgentInterrupt}
                onCheckedChange={setUrgentInterrupt}
              />
              <Text variant="help">
                {urgentInterrupt
                  ? "Stops any active Executive Shift right away and redirects immediately to this directive."
                  : "Default: queues as top-priority follow-up without disrupting an in-flight Shift."}
              </Text>
            </Stack>
          </Surface>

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
              {urgentInterrupt ? "Interrupt & redirect" : "Send directive"}
            </Button>
          </ButtonGroup>
        </Stack>
      </form>
    </Sheet>
  );
}
