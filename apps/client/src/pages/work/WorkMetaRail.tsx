import { Icon } from "@openboa/yogurt";
import type { AgentItem, WorkItem } from "../../api/types";
import {
  formatCompactTokens,
  formatMinorAmount,
  formatNsDateTime,
  humanActorName,
} from "../../state/format";
import { StatusDot } from "../../ui/StatusDot";

export interface WorkMetaRailProps {
  details: WorkItem;
  statusLabel: string;
  statusTone: "neutral" | "brand" | "success" | "warning" | "danger";
  ownerId: string | null;
  branch: string | null;
  files: string[];
  agents: AgentItem[];
  lookupTitle: (id: string) => string;
  onOpenEmployeeDesk: (agentId: string) => void;
  onOpenWorkDetail: (workId: string) => void;
  onOpenDiffReview: (workId: string) => void;
  onOpenRepoFile: (path: string) => void;
  onOpenShiftTrace: (shiftId: string, agentId?: string) => void;
}

export function WorkMetaRail({
  details,
  statusLabel,
  statusTone,
  ownerId,
  branch,
  files,
  agents,
  lookupTitle,
  onOpenEmployeeDesk,
  onOpenWorkDetail,
  onOpenDiffReview,
  onOpenRepoFile,
  onOpenShiftTrace,
}: WorkMetaRailProps) {
  const stats = details.execution_stats;

  return (
    <aside className="sd-record-rail" aria-label="Work properties and telemetry">
      <dl className="sd-prop-list">
        <span className="sd-coord-cap" style={{ marginBlockEnd: 2 }}>
          Properties
        </span>
        <div className="sd-prop-row">
          <dt>Status</dt>
          <dd>
            <StatusDot tone={statusTone} label={statusLabel} />
          </dd>
        </div>
        <div className="sd-prop-row">
          <dt>Owner</dt>
          <dd>
            {ownerId ? (
              <button
                type="button"
                className="sd-link-btn"
                onClick={() => onOpenEmployeeDesk(ownerId)}
              >
                {humanActorName(details.assignee_id, agents)}
              </button>
            ) : (
              "Unassigned"
            )}
          </dd>
        </div>
        <div className="sd-prop-row">
          <dt>Reviewer</dt>
          <dd>{humanActorName(details.reviewer_id, agents)}</dd>
        </div>
        {details.parent_id && (
          <div className="sd-prop-row">
            <dt>Parent</dt>
            <dd>
              <button
                type="button"
                className="sd-link-btn"
                onClick={() => onOpenWorkDetail(details.parent_id!)}
              >
                {details.parent_title ?? lookupTitle(details.parent_id)}
              </button>
            </dd>
          </div>
        )}
        {details.created_at_ns && (
          <div className="sd-prop-row">
            <dt>Created</dt>
            <dd className="sd-tabular">{formatNsDateTime(details.created_at_ns)}</dd>
          </div>
        )}
      </dl>

      {(branch || files.length > 0) && (
        <div className="sd-card-block" style={{ padding: 13 }}>
          <span className="sd-coord-cap">Deliverables</span>
          <div className="sd-file-chip-row">
            {branch && (
              <button
                type="button"
                className="sd-file-chip"
                onClick={() => onOpenDiffReview(details.work_id)}
              >
                <span>{branch}</span>
              </button>
            )}
            {files.map((p) => (
              <button
                key={p}
                type="button"
                className="sd-file-chip"
                onClick={() => onOpenRepoFile(p)}
              >
                <Icon name="folder" />
                <span>{p}</span>
              </button>
            ))}
          </div>
        </div>
      )}

      {stats && stats.shift_count > 0 && (
        <dl className="sd-prop-list">
          <span className="sd-coord-cap" style={{ marginBlockEnd: 2 }}>
            Execution economics
          </span>
          <div className="sd-prop-row">
            <dt>Cycles</dt>
            <dd className="sd-tabular">{stats.shift_count}</dd>
          </div>
          <div className="sd-prop-row">
            <dt>Tokens</dt>
            <dd className="sd-tabular">
              {formatCompactTokens(stats.total_input_tokens + stats.total_output_tokens)}
            </dd>
          </div>
          <div className="sd-prop-row">
            <dt>Cached</dt>
            <dd className="sd-tabular">{formatCompactTokens(stats.total_cached_tokens)}</dd>
          </div>
          <div className="sd-prop-row">
            <dt>Observed spend</dt>
            <dd className="sd-tabular">
              {formatMinorAmount(stats.total_api_cost_minor, "USD", 6)}
            </dd>
          </div>
          {stats.last_shift_id && (
            <div style={{ marginBlockStart: 4 }}>
              <button
                type="button"
                className="sd-mini-btn"
                onClick={() => onOpenShiftTrace(stats.last_shift_id!, ownerId ?? undefined)}
              >
                Inspect last cycle trace
              </button>
            </div>
          )}
        </dl>
      )}
    </aside>
  );
}
