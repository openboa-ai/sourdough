import { Badge, Button, Icon, IconButton, Progress, Status } from "@openboa/yogurt";
import { type ReactNode, useState } from "react";
import type { AgentItem, ShiftItem, WorkItem } from "../../api/types";
import {
  extractWorkBranch,
  extractWorkFiles,
  formatCompactTokens,
  hasBoardOpenElicitation,
  humanActorName,
  humanOutcomeStatus,
  humanWorkHealth,
  humanWorkStatus,
  isBoardEscalatedWork,
  isInternalPeerReview,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";

export interface WorkGroup {
  id: string;
  label: string;
  tone: "warning" | "danger" | "brand" | "success";
  items: WorkItem[];
}

export interface WorkListViewProps {
  groups: WorkGroup[];
  workById: Map<string, WorkItem>;
  childrenMap: Map<string, WorkItem[]>;
  filteredIds: Set<string>;
  agents: AgentItem[];
  allWork: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  updatingId: string | null;
  hasMore: boolean;
  onOpenWorkDetail: (id: string) => void;
  onOpenDiffReview: (id: string) => void;
  onOpenEmployeeDesk: (agentId: string) => void;
  onTriageDecision: (item: WorkItem, nextStatus: "open" | "cancelled") => void;
  onRequestApprove: (item: WorkItem) => void;
  onLoadMore: () => void;
}

export function WorkListView({
  groups,
  workById,
  childrenMap,
  filteredIds,
  agents,
  allWork,
  shifts,
  activePauses,
  updatingId,
  hasMore,
  onOpenWorkDetail,
  onOpenDiffReview,
  onOpenEmployeeDesk,
  onTriageDecision,
  onRequestApprove,
  onLoadMore,
}: WorkListViewProps) {
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});
  const [collapsedParents, setCollapsedParents] = useState<Record<string, boolean>>({});

  const renderRowAndChildren = (
    item: WorkItem,
    depth: 0 | 1 | 2,
    visited: Set<string>,
    groupIds: Set<string>,
  ): ReactNode => {
    if (visited.has(item.work_id)) return null;
    visited.add(item.work_id);

    const statusInfo = hasBoardOpenElicitation(item)
      ? { label: "Needs input", tone: "warning" as const }
      : isInternalPeerReview(item, agents)
        ? { label: "Peer review", tone: "neutral" as const }
        : humanWorkStatus(item.status);
    const healthInfo = humanWorkHealth(item.health);
    const outcomeInfo = humanOutcomeStatus(item.outcome_status);
    const branch = extractWorkBranch(item);
    const deliverableFiles = extractWorkFiles(item);
    const verificationCount = (item.entries ?? []).filter((e) => e.kind === "verification").length;
    const isBoardApproval = isBoardEscalatedWork(item, agents);
    const ownerId = normalizeAgentId(item.assignee_id);
    const ownerName = humanActorName(item.assignee_id, agents);
    const reviewerName = item.reviewer_id ? humanActorName(item.reviewer_id, agents) : null;
    const parent = item.parent_id ? workById.get(item.parent_id) : null;
    const allKids = childrenMap.get(item.work_id) ?? [];
    const visibleKids = allKids.filter(
      (k) => filteredIds.has(k.work_id) && groupIds.has(k.work_id),
    );
    const hasKids = visibleKids.length > 0 && depth < 2;
    const isExpanded = !(collapsedParents[item.work_id] ?? false);
    const doneKids = allKids.filter((k) => k.status === "done").length;
    const childPct = allKids.length > 0 ? Math.round((doneKids / allKids.length) * 100) : null;
    const totalTokens =
      (item.execution_stats?.total_input_tokens ?? 0) +
      (item.execution_stats?.total_output_tokens ?? 0);
    const blockedCount = item.blocked_by_count ?? item.blocked_by?.length ?? 0;

    return (
      <div key={item.work_id}>
        <div
          className="sd-work-row"
          data-depth={depth}
          role="button"
          tabIndex={0}
          onClick={() => onOpenWorkDetail(item.work_id)}
          onKeyDown={(e) => {
            if (e.target !== e.currentTarget) return;
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              onOpenWorkDetail(item.work_id);
            }
          }}
        >
          <div className="sd-work-row-left">
            {hasKids ? (
              <IconButton
                icon={isExpanded ? "down" : "next"}
                size="compact"
                emphasis="quiet"
                className="sd-work-expand-btn"
                aria-expanded={isExpanded}
                label={
                  isExpanded
                    ? `Collapse sub-items of ${item.title}`
                    : `Expand sub-items of ${item.title}`
                }
                onClick={(e) => {
                  e.stopPropagation();
                  setCollapsedParents((prev) => ({
                    ...prev,
                    [item.work_id]: isExpanded,
                  }));
                }}
              />
            ) : (
              <span className="sd-work-expand-spacer" aria-hidden="true" />
            )}

            {isBoardApproval || hasBoardOpenElicitation(item) ? (
              <span className="sd-signal-pip" aria-hidden="true" />
            ) : (
              <Status tone={statusInfo.tone} />
            )}

            <Badge tone={item.priority === 1 ? "danger" : "neutral"} dot={false}>
              P{item.priority}
            </Badge>

            <div className="sd-work-row-text">
              <span className="sd-work-row-title">{item.title}</span>
              <div className="sd-work-row-sub">
                <span>{item.kind === "initiative" ? "Initiative" : statusInfo.label}</span>
                {isInternalPeerReview(item, agents) && reviewerName && (
                  <span>
                    {" "}
                    · {ownerName} → {reviewerName} (peer review)
                  </span>
                )}
                {parent && depth === 0 && <span> · Under {parent.title}</span>}
                {blockedCount > 0 && (
                  <span>
                    {" "}
                    · <Status tone="danger" label={`Blocked by ${blockedCount}`} />
                  </span>
                )}
                {(item.dependents?.length ?? 0) > 0 && (
                  <Badge dot={false}>unblocks {item.dependents!.length}</Badge>
                )}
                {branch && !isBoardApproval && (
                  <span className="sd-muted-small sd-mono"> · {branch}</span>
                )}
                {deliverableFiles.length > 0 && (
                  <span className="sd-muted-small">
                    {" "}
                    · {deliverableFiles.length} deliverable
                    {deliverableFiles.length === 1 ? "" : "s"}
                  </span>
                )}
                {verificationCount > 0 && (
                  <span className="sd-muted-small">
                    {" "}
                    · {verificationCount} verification{verificationCount === 1 ? "" : "s"}
                  </span>
                )}
              </div>
              {item.status === "in_progress" && (
                <div
                  className="sd-scan-rail"
                  style={{ maxInlineSize: 160, marginTop: 4 }}
                  aria-hidden="true"
                >
                  <span className="sd-scan-rail-bar" />
                </div>
              )}
            </div>
          </div>

          <div className="sd-work-row-right">
            {childPct !== null && (
              <div className="sd-seg-inline sd-seg-compact">
                <div className="sd-seg-inline-bar">
                  <Progress
                    label={`Sub-items ${doneKids}/${allKids.length}`}
                    presentation="segmented"
                    segments={8}
                    value={childPct}
                    max={100}
                  />
                </div>
                <span className="sd-muted-small sd-mono sd-tabular">
                  {doneKids}/{allKids.length}
                </span>
              </div>
            )}
            {healthInfo && <Status tone={healthInfo.tone} label={healthInfo.label} />}
            {outcomeInfo && <Status tone={outcomeInfo.tone} label={outcomeInfo.label} />}
            {totalTokens > 0 && (
              <span className="sd-muted-small sd-tabular">
                {formatCompactTokens(totalTokens)} tok
              </span>
            )}
            {ownerId && (
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                title={`Open ${ownerName}'s desk`}
                onClick={(e) => {
                  e.stopPropagation();
                  onOpenEmployeeDesk(ownerId);
                }}
              >
                <AgentGlyph
                  agentId={ownerId}
                  agents={agents}
                  state={deriveAvatarStateForAgent(ownerId, allWork, shifts, activePauses, agents)}
                  size={20}
                  showOrbit={false}
                />
                <span>{ownerName}</span>
              </Button>
            )}
            {item.status === "triage" && (
              <>
                <Button
                  type="button"
                  emphasis="filled"
                  size="compact"
                  disabled={updatingId === item.work_id}
                  onClick={(e) => {
                    e.stopPropagation();
                    onTriageDecision(item, "open");
                  }}
                >
                  Accept
                </Button>
                <Button
                  type="button"
                  emphasis="quiet"
                  size="compact"
                  disabled={updatingId === item.work_id}
                  onClick={(e) => {
                    e.stopPropagation();
                    onTriageDecision(item, "cancelled");
                  }}
                >
                  Decline
                </Button>
              </>
            )}
            {isBoardApproval && (
              <>
                {branch && (
                  <Button
                    type="button"
                    emphasis="quiet"
                    size="compact"
                    onClick={(e) => {
                      e.stopPropagation();
                      onOpenDiffReview(item.work_id);
                    }}
                  >
                    Review diff
                  </Button>
                )}
                <Button
                  type="button"
                  emphasis="filled"
                  size="compact"
                  disabled={updatingId === item.work_id}
                  onClick={(e) => {
                    e.stopPropagation();
                    onRequestApprove(item);
                  }}
                >
                  {branch ? "Merge & Approve" : "Approve"}
                </Button>
              </>
            )}
          </div>
        </div>

        {hasKids &&
          isExpanded &&
          visibleKids.map((child) =>
            renderRowAndChildren(child, (depth + 1) as 1 | 2, visited, groupIds),
          )}
      </div>
    );
  };

  return (
    <>
      {groups.map((group) => {
        const isCollapsed = collapsedGroups[group.id] ?? false;
        const groupIds = new Set(group.items.map((i) => i.work_id));
        const roots = group.items.filter(
          (item) => !item.parent_id || !groupIds.has(item.parent_id),
        );
        const visited = new Set<string>();
        return (
          <section key={group.id} className="sd-work-group">
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              className="sd-work-group-head"
              aria-expanded={!isCollapsed}
              onClick={() => setCollapsedGroups((prev) => ({ ...prev, [group.id]: !isCollapsed }))}
            >
              <span className="sd-work-group-title">
                <Icon name={isCollapsed ? "next" : "down"} size={14} />
                {group.id === "decision" ? (
                  <span className="sd-signal-pip" aria-hidden="true" />
                ) : (
                  <Status tone={group.tone} />
                )}
                <span>{group.label}</span>
                <span className="sd-utab-count sd-tabular">{group.items.length}</span>
              </span>
            </Button>
            {!isCollapsed && roots.map((item) => renderRowAndChildren(item, 0, visited, groupIds))}
          </section>
        );
      })}
      {hasMore && (
        <div style={{ padding: "12px 6px" }}>
          <Button type="button" emphasis="quiet" size="compact" onClick={onLoadMore}>
            Load more work
          </Button>
        </div>
      )}
    </>
  );
}
