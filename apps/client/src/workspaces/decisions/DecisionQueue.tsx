import { Badge, Button, EmptyResult, Status, Tabs } from "@openboa/yogurt";
import type { ReactNode } from "react";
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

interface QueueItemPresentation {
  indicator: ReactNode;
  meta: ReactNode;
  title: string;
  titleMono?: boolean;
  subtitle: string;
}

function isDecisionsMode(value: string): value is DecisionsMode {
  return value === "action" || value === "updates";
}

function describeQueueEntry(entry: InboxEntry, agents: AgentItem[]): QueueItemPresentation {
  switch (entry.kind) {
    case "approval": {
      const owner = humanActorName(entry.work.assignee_id, agents);
      const branch = extractWorkBranch(entry.work);
      return {
        indicator: <Badge tone="warning">Sign-off</Badge>,
        meta: <span className="sd-muted-small">{owner}</span>,
        title: entry.work.title,
        subtitle: branch ? branch : `v${entry.work.version} · Ready for review`,
      };
    }
    case "approval_request": {
      const req = entry.approval;
      const requester = humanActorName(req.requester_id, agents);
      return {
        indicator: (
          <Badge tone="warning" dot={false}>
            Approval
          </Badge>
        ),
        meta: <span className="sd-muted-small">{requester}</span>,
        title: req.action,
        titleMono: true,
        subtitle: req.resource,
      };
    }
    case "elicitation": {
      const author = humanActorName(entry.entry.author_id, agents);
      return {
        indicator: <Badge tone="warning">Question</Badge>,
        meta: <span className="sd-muted-small">{author}</span>,
        title: entry.work.title,
        subtitle: cleanBriefingCopy(entry.entry.body),
      };
    }
    case "outbox":
      return {
        indicator: <Status tone="danger" label="External hold" />,
        meta: <span className="sd-muted-small sd-tabular">{formatRelativeNs(entry.atNs)}</span>,
        title: entry.outbox.action_name,
        subtitle: "Outcome unknown — reconcile required",
      };
    case "branch":
      return {
        indicator: <Status tone="danger" label="Branch conflict" />,
        meta: <span className="sd-muted-small sd-tabular">{formatRelativeNs(entry.atNs)}</span>,
        title: entry.branch.name,
        titleMono: true,
        subtitle: entry.branch.subject,
      };
    case "briefing": {
      const b = entry.briefing;
      const author = humanActorName(b.author_id, agents);
      const health = humanWorkHealth(b.health);
      const outcome = b.entry_kind === "outcome" ? humanOutcomeStatus(b.outcome_status) : null;
      return {
        indicator: (
          <Status
            tone={outcome?.tone ?? health?.tone ?? "neutral"}
            label={outcome?.label ?? health?.label ?? "Briefing"}
          />
        ),
        meta: (
          <span className="sd-muted-small sd-tabular">{formatRelativeNs(b.created_at_ns)}</span>
        ),
        title: b.work_title,
        subtitle: `${author} · ${cleanBriefingCopy(b.body)}`,
      };
    }
  }
}

function DecisionQueueItem({
  entry,
  selected,
  agents,
  onSelect,
}: {
  entry: InboxEntry;
  selected: boolean;
  agents: AgentItem[];
  onSelect: (id: string) => void;
}) {
  const item = describeQueueEntry(entry, agents);
  return (
    <Button
      type="button"
      emphasis="quiet"
      className="sd-inbox-item"
      data-selected={selected ? "true" : "false"}
      aria-current={selected ? "true" : undefined}
      onClick={() => onSelect(entry.id)}
    >
      <div className="sd-inbox-item-top">
        {item.indicator}
        {item.meta}
      </div>
      <span className={item.titleMono ? "sd-inbox-item-title sd-mono" : "sd-inbox-item-title"}>
        {item.title}
      </span>
      <span className="sd-inbox-item-sub">{item.subtitle}</span>
    </Button>
  );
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
  const queueHeadline =
    mode === "action"
      ? actionCount === 0
        ? "Sign-off queue clear"
        : `${actionCount} awaiting Board`
      : `${updatesCount} executive update${updatesCount === 1 ? "" : "s"}`;

  return (
    <aside className="sd-split-list-col" aria-label="Decisions and briefings queue">
      <div className="sd-split-list-head">
        <div className="sd-split-list-head-top">
          <span className="sd-coord-cap">{queueHeadline}</span>
        </div>

        <Tabs
          label="Decisions inbox mode"
          presentation="pill"
          value={mode}
          onValueChange={(next) => {
            if (isDecisionsMode(next)) onModeChange(next);
          }}
          items={[
            { id: "action", label: "Action Required", count: actionCount },
            { id: "updates", label: "Updates", count: updatesCount },
          ]}
        />
      </div>

      <div className="sd-split-list-scroll">
        {entries.length === 0 ? (
          <div className="sd-p-20">
            <EmptyResult
              empty={
                mode === "action"
                  ? "No Board decisions pending — your company is running autonomously."
                  : "No executive briefings or outcomes recorded yet."
              }
            />
          </div>
        ) : (
          entries.map((entry) => (
            <DecisionQueueItem
              key={entry.id}
              entry={entry}
              selected={activeId === entry.id}
              agents={agents}
              onSelect={onSelect}
            />
          ))
        )}

        {mode === "updates" && hasMoreBriefings && (
          <div className="sd-pad-list-foot">
            <Button type="button" emphasis="quiet" size="compact" onClick={onLoadMoreBriefings}>
              Load older updates
            </Button>
          </div>
        )}
      </div>
    </aside>
  );
}
