import { Button, DisclosureRow, RadioGroup, Select, Textarea, TextField } from "@openboa/yogurt";
import { type FormEvent, useMemo, useState } from "react";
import { useCompany } from "../state/companyStore";
import { activeAgentsOnly, agentDisplayName, humanActorName } from "../state/format";
import styles from "./Pages.module.css";

const PRIORITY_OPTIONS = [
  { id: "1", label: "P1 — Critical" },
  { id: "2", label: "P2 — Standard" },
  { id: "3", label: "P3 — Low" },
];

export function WorkNewPage({ initialParentId }: { initialParentId?: string }) {
  const { client, data, goBack, refreshAll, pushToast } = useCompany();
  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const initiatives = useMemo(
    () => data.workItems.filter((w) => w.kind === "initiative" && w.status !== "cancelled"),
    [data.workItems],
  );

  const [kind, setKind] = useState<"initiative" | "work">(initialParentId ? "work" : "initiative");
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [expectedOutcome, setExpectedOutcome] = useState("");
  const [parentId, setParentId] = useState(initialParentId ?? "");
  const [priority, setPriority] = useState<number>(1);
  const [assigneeId, setAssigneeId] = useState("ceo");
  const [creating, setCreating] = useState(false);

  const parentOptions = useMemo(
    () => [
      { id: "", label: "None (standalone)" },
      ...initiatives.map((init) => ({ id: init.work_id, label: init.title })),
    ],
    [initiatives],
  );

  const agentOptions = useMemo(
    () =>
      activeAgents.map((a) => ({
        id: a.agent_id,
        label: `${agentDisplayName(a)} (${a.role || a.agent_id})`,
      })),
    [activeAgents],
  );

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!client || !title.trim()) return;
    setCreating(true);
    try {
      await client.callAction("work.create", {
        kind,
        title: title.trim(),
        description: description.trim() || undefined,
        expected_outcome: expectedOutcome.trim() || undefined,
        parent_id: parentId || undefined,
        assignee_id: assigneeId || "ceo",
        reviewer_id: "board:owner",
        priority,
      });
      pushToast(`Delegated ${kind} to ${humanActorName(assigneeId || "ceo", data.agents)}.`);
      await refreshAll();
      goBack();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not create work item.");
    } finally {
      setCreating(false);
    }
  };

  return (
    <div className="sd-stage-narrow">
      <div>
        <h1 className="sd-md-h1">Delegate new initiative</h1>
        <p className="sd-muted-small">
          Define an outcome-oriented goal for your Executive Lead. Sourdough tracks sub-items,
          deliverable branches, and post-completion results automatically.
        </p>
      </div>

      <form
        className={`sd-card-block ${styles.spaciousCard}`}
        onSubmit={(e) => void handleSubmit(e)}
      >
        <RadioGroup
          label="Work scope"
          presentation="cards"
          value={kind}
          onValueChange={(next) => {
            if (next === "initiative" || next === "work") setKind(next);
          }}
          options={[
            {
              id: "initiative",
              label: "Company Initiative",
              description: "Top-level strategic goal with child work items and health tracking.",
            },
            {
              id: "work",
              label: "Scoped Deliverable",
              description: "Focused work unit, optionally linked under a parent initiative.",
            },
          ]}
        />

        <TextField
          id="work-new-title"
          label="Title"
          placeholder="e.g. Automate weekly treasury reconciliation and variance alerts"
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          required
        />

        <TextField
          id="work-new-outcome"
          label="Expected measurable outcome"
          placeholder="e.g. Weekly trial balance verified with zero unposted variance by Friday 17:00"
          value={expectedOutcome}
          onChange={(e) => setExpectedOutcome(e.target.value)}
        />

        <Textarea
          id="work-new-desc"
          label="Context & constraints (Markdown)"
          rows={5}
          placeholder="Describe scope, guardrails, target repository paths, or policy limits…"
          value={description}
          onChange={(e) => setDescription(e.target.value)}
        />

        <div className="sd-radio-cards">
          <Select
            id="work-new-priority"
            label="Priority"
            options={PRIORITY_OPTIONS}
            value={String(priority)}
            onValueChange={(next) => setPriority(Number(next))}
          />
          <Select
            id="work-new-parent"
            label="Parent initiative (optional)"
            options={parentOptions}
            value={parentId}
            onValueChange={setParentId}
          />
        </div>

        <DisclosureRow label="Emergency Board override: assign specialist directly">
          <div className="sd-pt-8">
            <Select
              id="work-new-assignee"
              label="Direct owner override"
              help="By default, strategic work routes through your Executive Lead. Override owner only for direct intervention."
              options={agentOptions}
              value={assigneeId}
              onValueChange={setAssigneeId}
            />
          </div>
        </DisclosureRow>

        <div className="sd-attention-foot">
          <Button type="button" emphasis="quiet" size="compact" onClick={goBack}>
            Cancel
          </Button>
          <Button
            type="submit"
            emphasis="filled"
            size="compact"
            disabled={creating || !title.trim()}
          >
            {creating ? "Delegating…" : "Delegate to Executive Lead"}
          </Button>
        </div>
      </form>
    </div>
  );
}
