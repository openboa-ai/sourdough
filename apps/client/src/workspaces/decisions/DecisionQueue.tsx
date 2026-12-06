import { EmptyResult } from "@openboa/yogurt";
import type { AgentItem, DecisionsMode } from "../../api/types";
import {
  cleanBriefingCopy,
  extractWorkBranch,
  formatRelativeNs,
  humanActorName,
  humanOutcomeStatus,
  humanWorkHealth,
} from "../../state/format";
import { StatusDot } from "../../ui/StatusDot";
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

        <div className="sd-seg-track" role="tablist" aria-label="Decisions inbox mode">
          <button
            type="button"
            role="tab"
            className="sd-seg-thumb"
            aria-selected={mode === "action"}
            data-active={mode === "action" ? "true" : "false"}
            onClick={() => onModeChange("action")}
            style={{ flex: 1, justifyContent: "center" }}
          >
            {actionCount > 0 && <span className="sd-signal-pip" aria-hidden="true" />}
            <span>Action Required</span>
            <span className="sd-utab-count sd-tabular">{actionCount}</span>
          </button>
          <button
            type="button"
            role="tab"
            className="sd-seg-thumb"
            aria-selected={mode === "updates"}
            data-active={mode === "updates" ? "true" : "false"}
            onClick={() => onModeChange("updates")}
            style={{ flex: 1, justifyContent: "center" }}
          >
            <span>Updates</span>
            <span className="sd-utab-count sd-tabular">{updatesCount}</span>
          </button>
        </div>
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
                <button
                  key={entry.id}
                  type="button"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  onClick={() => onSelect(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <span className="sd-signoff-tag">
                      <span className="sd-signal-pip" aria-hidden="true" />
                      <span>Sign-off</span>
                    </span>
                    <span className="sd-muted-small">{owner}</span>
                  </div>
                  <span className="sd-inbox-item-title">{entry.work.title}</span>
                  <span className="sd-inbox-item-sub">
                    {branch ? branch : `v${entry.work.version} · Ready for review`}
                  </span>
                </button>
              );
            }
            if (entry.kind === "elicitation") {
              const author = humanActorName(entry.entry.author_id, agents);
              return (
                <button
                  key={entry.id}
                  type="button"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  onClick={() => onSelect(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <span className="sd-signoff-tag">
                      <span className="sd-signal-pip" aria-hidden="true" />
                      <span>Question</span>
                    </span>
                    <span className="sd-muted-small">{author}</span>
                  </div>
                  <span className="sd-inbox-item-title">{entry.work.title}</span>
                  <span className="sd-inbox-item-sub">
                    {cleanBriefingCopy(entry.entry.body)}
                  </span>
                </button>
              );
            }
            if (entry.kind === "outbox") {
              return (
                <button
                  key={entry.id}
                  type="button"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  onClick={() => onSelect(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <StatusDot tone="danger" label="External hold" />
                    <span className="sd-muted-small sd-tabular">
                      {formatRelativeNs(entry.atNs)}
                    </span>
                  </div>
                  <span className="sd-inbox-item-title">{entry.outbox.action_name}</span>
                  <span className="sd-inbox-item-sub">Outcome unknown — reconcile required</span>
                </button>
              );
            }
            if (entry.kind === "branch") {
              return (
                <button
                  key={entry.id}
                  type="button"
                  className="sd-inbox-item"
                  data-selected={selected ? "true" : "false"}
                  onClick={() => onSelect(entry.id)}
                >
                  <div className="sd-inbox-item-top">
                    <StatusDot tone="danger" label="Branch conflict" />
                    <span className="sd-muted-small sd-tabular">
                      {formatRelativeNs(entry.atNs)}
                    </span>
                  </div>
                  <span className="sd-inbox-item-title sd-mono">{entry.branch.name}</span>
                  <span className="sd-inbox-item-sub">{entry.branch.subject}</span>
                </button>
              );
            }
            const b = entry.briefing;
            const author = humanActorName(b.author_id, agents);
            const health = humanWorkHealth(b.health);
            const outcome =
              b.entry_kind === "outcome" ? humanOutcomeStatus(b.outcome_status) : null;
            return (
              <button
                key={entry.id}
                type="button"
                className="sd-inbox-item"
                data-selected={selected ? "true" : "false"}
                onClick={() => onSelect(entry.id)}
              >
                <div className="sd-inbox-item-top">
                  <StatusDot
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
              </button>
            );
          })
        )}

        {mode === "updates" && hasMoreBriefings && (
          <div style={{ padding: "8px 6px" }}>
            <button type="button" className="sd-z-btn" onClick={onLoadMoreBriefings}>
              Load older updates
            </button>
          </div>
        )}
      </div>
    </aside>
  );
}
