import { Badge, Button, EmptyResult, Status, Tabs } from "@openboa/yogurt";
import type { AgentItem, DecisionsMode } from "../../api/types";
import {
  cleanBriefingCopy,
  extractWorkBranch,
  formatRelativeNs,
  humanActorName,
  humanOutcomeStatus,
  humanWorkHealth,
} from "../../state/format";
import type { InboxEntry } from "./types";

export interface DecisionQueueProps {
  mode: DecisionsMode;
  onModeChange: (mode: DecisionsMode) => void;
  actionCount: number;
  updatesCount: number;
  entries: InboxEntry[];
  activeId: string | null;
  onSelect: (id: string) => void;
  agents: AgentItem[];
  hasMoreBriefings: boolean;
  onLoadMoreBriefings: () => void;
}

export function DecisionQueue({
  mode,
  onModeChange,
  actionCount,
  updatesCount,
  entries,
  activeId,
  onSelect,
  agents,
  hasMoreBriefings,
  onLoadMoreBriefings,
}: DecisionQueueProps) {
  return (
    <aside className="sd-split-list-col" aria-label="Decisions and briefings queue">
      <div className="sd-split-list-head">
        <div className="sd-split-list-head-top">
          <span className="sd-coord-cap">
            {mode === "action"
              ? actionCount === 0
                ? "Sign-off queue clear"
                : `${actionCount} awaiting Board`
              : `${updatesCount} executive update${updatesCount === 1 ? "" : "s"}`}
          </span>
        </div>

        <Tabs
          label="Decisions inbox mode"
          presentation="pill"
          value={mode}
          onValueChange={(next) => onModeChange(next as DecisionsMode)}
          items={[
            { id: "action", label: "Action Required", count: actionCount },
            { id: "updates", label: "Updates", count: updatesCount },
          ]}
        />
      </div>

      <div className="sd-split-list-scroll">
        {entries.length === 0 ? (
          <div style={{ padding: 20 }}>
            <EmptyResult
              empty={
                mode === "action"
                  ? "No Board decisions pending — your company is running autonomously."
                  : "No executive briefings or outcomes recorded yet."
              }
            />
          </div>
        ) : (
          entries.map((entry) => {
            const selected = activeId === entry.id;
            if (entry.kind === "approval") {
              const owner = humanActorName(entry.work.assignee_id, agents);
              const branch = extractWorkBranch(entry.work);
              return (
                <Button
                  key={entry.id}
                  type="button"
                  emphasis="quiet"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  aria-current={selected ? "true" : undefined}
                  onClick={() => onSelect(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <Badge tone="warning">Sign-off</Badge>
                    <span className="sd-muted-small">{owner}</span>
                  </div>
                  <span className="sd-inbox-item-title">{entry.work.title}</span>
                  <span className="sd-inbox-item-sub">
                    {branch ? branch : `v${entry.work.version} · Ready for review`}
                  </span>
                </Button>
              );
            }
            if (entry.kind === "approval_request") {
              const req = entry.approval;
              const requester = humanActorName(req.requester_id, agents);
              return (
                <Button
                  key={entry.id}
                  type="button"
                  emphasis="quiet"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  aria-current={selected ? "true" : undefined}
                  onClick={() => onSelect(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <Badge tone="warning" dot={false}>
                      Approval
                    </Badge>
                    <span className="sd-muted-small">{requester}</span>
                  </div>
                  <span className="sd-inbox-item-title sd-mono">{req.action}</span>
                  <span className="sd-inbox-item-sub">{req.resource}</span>
                </Button>
              );
            }
            if (entry.kind === "elicitation") {
              const author = humanActorName(entry.entry.author_id, agents);
              return (
                <Button
                  key={entry.id}
                  type="button"
                  emphasis="quiet"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  aria-current={selected ? "true" : undefined}
                  onClick={() => onSelect(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <Badge tone="warning">Question</Badge>
                    <span className="sd-muted-small">{author}</span>
                  </div>
                  <span className="sd-inbox-item-title">{entry.work.title}</span>
                  <span className="sd-inbox-item-sub">
                    {cleanBriefingCopy(entry.entry.body)}
                  </span>
                </Button>
              );
            }
            if (entry.kind === "outbox") {
              return (
                <Button
                  key={entry.id}
                  type="button"
                  emphasis="quiet"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  aria-current={selected ? "true" : undefined}
                  onClick={() => onSelect(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <Status tone="danger" label="External hold" />
                    <span className="sd-muted-small sd-tabular">
                      {formatRelativeNs(entry.atNs)}
                    </span>
                  </div>
                  <span className="sd-inbox-item-title">{entry.outbox.action_name}</span>
                  <span className="sd-inbox-item-sub">Outcome unknown — reconcile required</span>
                </Button>
              );
            }
            if (entry.kind === "branch") {
              return (
                <Button
                  key={entry.id}
                  type="button"
                  emphasis="quiet"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  aria-current={selected ? "true" : undefined}
                  onClick={() => onSelect(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <Status tone="danger" label="Branch conflict" />
                    <span className="sd-muted-small sd-tabular">
                      {formatRelativeNs(entry.atNs)}
                    </span>
                  </div>
                  <span className="sd-inbox-item-title sd-mono">{entry.branch.name}</span>
                  <span className="sd-inbox-item-sub">{entry.branch.subject}</span>
                </Button>
              );
            }
            const b = entry.briefing;
            const author = humanActorName(b.author_id, agents);
            const health = humanWorkHealth(b.health);
            const outcome =
              b.entry_kind === "outcome" ? humanOutcomeStatus(b.outcome_status) : null;
            return (
              <Button
                key={entry.id}
                type="button"
                emphasis="quiet"
                className="sd-inbox-item"
                data-selected={selected ? "true" : "false"}
                aria-current={selected ? "true" : undefined}
                onClick={() => onSelect(entry.id)}
              >
                <div className="sd-inbox-item-top">
                  <Status
                    tone={outcome?.tone ?? health?.tone ?? "neutral"}
                    label={outcome?.label ?? health?.label ?? "Briefing"}
                  />
                  <span className="sd-muted-small sd-tabular">
                    {formatRelativeNs(b.created_at_ns)}
                  </span>
                </div>
                <span className="sd-inbox-item-title">{b.work_title}</span>
                <span className="sd-inbox-item-sub">
                  {author} · {cleanBriefingCopy(b.body)}
                </span>
              </Button>
            );
          })
        )}

        {mode === "updates" && hasMoreBriefings && (
          <div style={{ padding: "8px 6px" }}>
            <Button type="button" emphasis="quiet" size="compact" onClick={onLoadMoreBriefings}>
              Load older updates
            </Button>
          </div>
        )}
      </div>
    </aside>
  );
}
