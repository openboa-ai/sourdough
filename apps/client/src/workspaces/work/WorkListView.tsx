import { Badge, Button, Icon, IconButton, Progress, Status } from "@openboa/yogurt";
import { type KeyboardEvent, type ReactNode, useState } from "react";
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
import styles from "./work.module.css";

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

function resolveWorkRowStatus(item: WorkItem, agents: AgentItem[]) {
  if (hasBoardOpenElicitation(item)) {
    return { label: "Needs input", tone: "warning" as const };
  }
  if (isInternalPeerReview(item, agents)) {
    return { label: "Peer review", tone: "neutral" as const };
  }
  return humanWorkStatus(item.status);
}

function nextTreeDepth(depth: 0 | 1 | 2): 1 | 2 | null {
  if (depth === 0) return 1;
  if (depth === 1) return 2;
  return null;
}

function formatCountLabel(count: number, singular: string): string {
  return `${count} ${singular}${count === 1 ? "" : "s"}`;
}

function WorkRowMeta({
  item,
  depth,
  agents,
  statusLabel,
  ownerName,
  parent,
  isBoardApproval,
  branch,
}: {
  item: WorkItem;
  depth: 0 | 1 | 2;
  agents: AgentItem[];
  statusLabel: string;
  ownerName: string;
  parent: WorkItem | null | undefined;
  isBoardApproval: boolean;
  branch: string | null;
}) {
  const reviewerName = item.reviewer_id ? humanActorName(item.reviewer_id, agents) : null;
  const deliverableCount = extractWorkFiles(item).length;
  const verificationCount = (item.entries ?? []).filter((e) => e.kind === "verification").length;
  const blockedCount = item.blocked_by_count ?? item.blocked_by?.length ?? 0;
  const dependentsCount = item.dependents?.length ?? 0;
  const peerReviewing = isInternalPeerReview(item, agents) && Boolean(reviewerName);
  const showBranch = Boolean(branch && !isBoardApproval);

  return (
    <div className="sd-work-row-text">
      <span className="sd-work-row-title">{item.title}</span>
      <div className="sd-work-row-sub">
        <span>{item.kind === "initiative" ? "Initiative" : statusLabel}</span>
        {peerReviewing && (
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
        {dependentsCount > 0 && <Badge dot={false}>unblocks {dependentsCount}</Badge>}
        {showBranch && <span className="sd-muted-small sd-mono"> · {branch}</span>}
        {deliverableCount > 0 && (
          <span className="sd-muted-small">
            {" "}
            · {formatCountLabel(deliverableCount, "deliverable")}
          </span>
        )}
        {verificationCount > 0 && (
          <span className="sd-muted-small">
            {" "}
            · {formatCountLabel(verificationCount, "verification")}
          </span>
        )}
      </div>
      {item.status === "in_progress" && (
        <div className={`sd-scan-rail sd-mt-4 ${styles.scanRailCompact}`} aria-hidden="true">
          <span className="sd-scan-rail-bar" />
        </div>
      )}
    </div>
  );
}

function WorkRowActions({
  item,
  allKids,
  agents,
  allWork,
  shifts,
  activePauses,
  ownerId,
  ownerName,
  isBoardApproval,
  branch,
  updatingId,
  onOpenDiffReview,
  onOpenEmployeeDesk,
  onTriageDecision,
  onRequestApprove,
}: {
  item: WorkItem;
  allKids: WorkItem[];
  agents: AgentItem[];
  allWork: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  ownerId: string | null;
  ownerName: string;
  isBoardApproval: boolean;
  branch: string | null;
  updatingId: string | null;
  onOpenDiffReview: (id: string) => void;
  onOpenEmployeeDesk: (agentId: string) => void;
  onTriageDecision: (item: WorkItem, nextStatus: "open" | "cancelled") => void;
  onRequestApprove: (item: WorkItem) => void;
}) {
  const healthInfo = humanWorkHealth(item.health);
  const outcomeInfo = humanOutcomeStatus(item.outcome_status);
  const doneKids = allKids.filter((k) => k.status === "done").length;
  const childPct = allKids.length > 0 ? Math.round((doneKids / allKids.length) * 100) : null;
  const totalTokens =
    (item.execution_stats?.total_input_tokens ?? 0) +
    (item.execution_stats?.total_output_tokens ?? 0);
  const isUpdating = updatingId === item.work_id;

  return (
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
        <span className="sd-muted-small sd-tabular">{formatCompactTokens(totalTokens)} tok</span>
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
            disabled={isUpdating}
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
            disabled={isUpdating}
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
            disabled={isUpdating}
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
  );
}

function WorkRowExpandControl({
  hasKids,
  isExpanded,
  title,
  onToggle,
}: {
  hasKids: boolean;
  isExpanded: boolean;
  title: string;
  onToggle: () => void;
}) {
  if (!hasKids) {
    return <span className="sd-work-expand-spacer" aria-hidden="true" />;
  }
  return (
    <IconButton
      icon={isExpanded ? "down" : "next"}
      size="compact"
      emphasis="quiet"
      className="sd-work-expand-btn"
      aria-expanded={isExpanded}
      label={isExpanded ? `Collapse sub-items of ${title}` : `Expand sub-items of ${title}`}
      onClick={(e) => {
        e.stopPropagation();
        onToggle();
      }}
    />
  );
}

function handleWorkRowKeyDown(
  e: KeyboardEvent<HTMLDivElement>,
  workId: string,
  onOpenWorkDetail: (id: string) => void,
) {
  if (e.target !== e.currentTarget) return;
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    onOpenWorkDetail(workId);
  }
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

  const toggleParent = (workId: string, currentlyExpanded: boolean) => {
    setCollapsedParents((prev) => ({ ...prev, [workId]: currentlyExpanded }));
  };

  const renderRowAndChildren = (
    item: WorkItem,
    depth: 0 | 1 | 2,
    visited: Set<string>,
    groupIds: Set<string>,
  ): ReactNode => {
    if (visited.has(item.work_id)) return null;
    visited.add(item.work_id);

    const statusInfo = resolveWorkRowStatus(item, agents);
    const branch = extractWorkBranch(item);
    const isBoardApproval = isBoardEscalatedWork(item, agents);
    const needsSignalPip = isBoardApproval || hasBoardOpenElicitation(item);
    const ownerId = normalizeAgentId(item.assignee_id);
    const ownerName = humanActorName(item.assignee_id, agents);
    const parent = item.parent_id ? workById.get(item.parent_id) : null;
    const allKids = childrenMap.get(item.work_id) ?? [];
    const visibleKids = allKids.filter(
      (k) => filteredIds.has(k.work_id) && groupIds.has(k.work_id),
    );
    const childDepth = nextTreeDepth(depth);
    const hasKids = visibleKids.length > 0 && childDepth !== null;
    const isExpanded = !(collapsedParents[item.work_id] ?? false);

    return (
      <div key={item.work_id}>
        <div
          className="sd-work-row"
          data-depth={depth}
          role="treeitem"
          aria-level={depth + 1}
          {...(hasKids ? { "aria-expanded": isExpanded } : {})}
          tabIndex={0}
          onClick={() => onOpenWorkDetail(item.work_id)}
          onKeyDown={(e) => handleWorkRowKeyDown(e, item.work_id, onOpenWorkDetail)}
        >
          <div className="sd-work-row-left">
            <WorkRowExpandControl
              hasKids={hasKids}
              isExpanded={isExpanded}
              title={item.title}
              onToggle={() => toggleParent(item.work_id, isExpanded)}
            />

            {needsSignalPip ? (
              <span className="sd-signal-pip" aria-hidden="true" />
            ) : (
              <Status tone={statusInfo.tone} />
            )}

            <Badge tone={item.priority === 1 ? "danger" : "neutral"} dot={false}>
              P{item.priority}
            </Badge>

            <WorkRowMeta
              item={item}
              depth={depth}
              agents={agents}
              statusLabel={statusInfo.label}
              ownerName={ownerName}
              parent={parent}
              isBoardApproval={isBoardApproval}
              branch={branch}
            />
          </div>

          <WorkRowActions
            item={item}
            allKids={allKids}
            agents={agents}
            allWork={allWork}
            shifts={shifts}
            activePauses={activePauses}
            ownerId={ownerId}
            ownerName={ownerName}
            isBoardApproval={isBoardApproval}
            branch={branch}
            updatingId={updatingId}
            onOpenDiffReview={onOpenDiffReview}
            onOpenEmployeeDesk={onOpenEmployeeDesk}
            onTriageDecision={onTriageDecision}
            onRequestApprove={onRequestApprove}
          />
        </div>

        {hasKids &&
          isExpanded &&
          visibleKids.map((child) => renderRowAndChildren(child, childDepth, visited, groupIds))}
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
            {!isCollapsed && (
              <div role="tree" aria-label={group.label}>
                {roots.map((item) => renderRowAndChildren(item, 0, visited, groupIds))}
              </div>
            )}
          </section>
        );
      })}
      {hasMore && (
        <div className={styles.loadMoreBar}>
          <Button type="button" emphasis="quiet" size="compact" onClick={onLoadMore}>
            Load more work
          </Button>
        </div>
      )}
    </>
  );
}
