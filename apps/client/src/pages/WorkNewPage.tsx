import { useMemo, useState, type FormEvent } from "react";
import { DisclosureRow } from "@openboa/yogurt";
import { useCompany } from "../state/companyStore";
import { activeAgentsOnly, agentDisplayName, humanActorName } from "../state/format";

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
        className="sd-card-block"
        onSubmit={(e) => void handleSubmit(e)}
        style={{ gap: 16 }}
      >
        <div className="sd-radio-cards">
          <button
            type="button"
            className="sd-radio-card"
            data-selected={kind === "initiative" ? "true" : "false"}
            onClick={() => setKind("initiative")}
          >
            <span className="sd-label">Company Initiative</span>
            <span className="sd-muted-small">
              Top-level strategic goal with child work items and health tracking.
            </span>
          </button>
          <button
            type="button"
            className="sd-radio-card"
            data-selected={kind === "work" ? "true" : "false"}
            onClick={() => setKind("work")}
          >
            <span className="sd-label">Scoped Deliverable</span>
            <span className="sd-muted-small">
              Focused work unit, optionally linked under a parent initiative.
            </span>
          </button>
        </div>

        <div>
          <label className="sd-settings-label" htmlFor="work-new-title">
            Title
          </label>
          <input
            id="work-new-title"
            type="text"
            className="sd-native-input"
            placeholder="e.g. Automate weekly treasury reconciliation and variance alerts"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            required
            style={{ marginBlockStart: 6 }}
          />
        </div>

        <div>
          <label className="sd-settings-label" htmlFor="work-new-outcome">
            Expected measurable outcome
          </label>
          <input
            id="work-new-outcome"
            type="text"
            className="sd-native-input"
            placeholder="e.g. Weekly trial balance verified with zero unposted variance by Friday 17:00"
            value={expectedOutcome}
            onChange={(e) => setExpectedOutcome(e.target.value)}
            style={{ marginBlockStart: 6 }}
          />
        </div>

        <div>
          <label className="sd-settings-label" htmlFor="work-new-desc">
            Context &amp; constraints (Markdown)
          </label>
          <textarea
            id="work-new-desc"
            className="sd-native-textarea"
            rows={5}
            placeholder="Describe scope, guardrails, target repository paths, or policy limits…"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            style={{ marginBlockStart: 6 }}
          />
        </div>

        <div className="sd-radio-cards">
          <div>
            <label className="sd-settings-label" htmlFor="work-new-priority">
              Priority
            </label>
            <select
              id="work-new-priority"
              className="sd-native-select"
              value={priority}
              onChange={(e) => setPriority(Number(e.target.value))}
              style={{ marginBlockStart: 6 }}
            >
              <option value={1}>P1 — Critical</option>
              <option value={2}>P2 — Standard</option>
              <option value={3}>P3 — Low</option>
            </select>
          </div>
          <div>
            <label className="sd-settings-label" htmlFor="work-new-parent">
              Parent initiative (optional)
            </label>
            <select
              id="work-new-parent"
              className="sd-native-select"
              value={parentId}
              onChange={(e) => setParentId(e.target.value)}
              style={{ marginBlockStart: 6 }}
            >
              <option value="">None (standalone)</option>
              {initiatives.map((init) => (
                <option key={init.work_id} value={init.work_id}>
                  {init.title}
                </option>
              ))}
            </select>
          </div>
        </div>

        <DisclosureRow label="Emergency Board override: assign specialist directly">
          <div style={{ paddingBlockStart: 8 }}>
            <label className="sd-muted-small" htmlFor="work-new-assignee">
              By default, strategic work routes through your Executive Lead. Override owner only
              for direct intervention:
            </label>
            <select
              id="work-new-assignee"
              className="sd-native-select"
              value={assigneeId}
              onChange={(e) => setAssigneeId(e.target.value)}
              style={{ marginBlockStart: 6 }}
            >
              {activeAgents.map((a) => (
                <option key={a.agent_id} value={a.agent_id}>
                  {agentDisplayName(a)} ({a.role || a.agent_id})
                </option>
              ))}
            </select>
          </div>
        </DisclosureRow>

        <div className="sd-attention-foot">
          <button type="button" className="sd-mini-btn" onClick={goBack}>
            Cancel
          </button>
          <button
            type="submit"
            className="sd-mini-btn"
            data-tone="brand"
            disabled={creating || !title.trim()}
          >
            {creating ? "Delegating…" : "Delegate to Executive Lead"}
          </button>
        </div>
      </form>
    </div>
  );
}
