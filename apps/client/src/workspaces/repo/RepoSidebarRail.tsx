import { useState } from "react";
import { EmptyResult, Icon } from "@openboa/yogurt";
import type { RepoBranchItem, RepoCommitItem, RepoTabMode } from "../../api/types";
import { formatRelativeNs } from "../../state/format";
import { SegmentedTabs } from "../../ui/SegmentedTabs";
import { StatusDot } from "../../ui/StatusDot";

export interface TreeNode {
  name: string;
  path: string;
  isDir: boolean;
  children: TreeNode[];
}

export interface EmployeeTreeGroup {
  agentId: string;
  label: string;
  count: number;
  tree: TreeNode[];
}

export interface RepoSidebarRailProps {
  tab: RepoTabMode;
  onTabChange: (tab: RepoTabMode) => void;
  visibleFileCount: number;
  hiddenCount: number;
  showHidden: boolean;
  onToggleHidden: () => void;
  filterQuery: string;
  onFilterQueryChange: (q: string) => void;
  companyTree: TreeNode[];
  employeeTrees: EmployeeTreeGroup[];
  selectedPath: string | null;
  onSelectPath: (path: string) => void;
  branches: RepoBranchItem[];
  selectedBranch: RepoBranchItem | null;
  onSelectBranch: (br: RepoBranchItem) => void;
  commits: RepoCommitItem[];
  selectedCommit: RepoCommitItem | null;
  onSelectCommit: (c: RepoCommitItem) => void;
}

export function RepoSidebarRail({
  tab,
  onTabChange,
  visibleFileCount,
  hiddenCount,
  showHidden,
  onToggleHidden,
  filterQuery,
  onFilterQueryChange,
  companyTree,
  employeeTrees,
  selectedPath,
  onSelectPath,
  branches,
  selectedBranch,
  onSelectBranch,
  commits,
  selectedCommit,
  onSelectCommit,
}: RepoSidebarRailProps) {
  const [collapsedDirs, setCollapsedDirs] = useState<Record<string, boolean>>({});

  const renderTreeNodes = (nodes: TreeNode[], depth = 0) =>
    nodes.map((node) => {
      if (node.isDir) {
        const isClosed = collapsedDirs[node.path] ?? false;
        return (
          <div key={node.path}>
            <button
              type="button"
              className="sd-tree-row"
              style={{ paddingInlineStart: 8 + depth * 14 }}
              onClick={() =>
                setCollapsedDirs((prev) => ({ ...prev, [node.path]: !isClosed }))
              }
            >
              <Icon name={isClosed ? "next" : "down"} />
              <Icon name="folder" />
              <span className="sd-tree-name">{node.name}</span>
            </button>
            {!isClosed && renderTreeNodes(node.children, depth + 1)}
          </div>
        );
      }
      return (
        <button
          key={node.path}
          type="button"
          className="sd-tree-row"
          data-active={selectedPath === node.path ? "true" : "false"}
          style={{ paddingInlineStart: 22 + depth * 14 }}
          onClick={() => onSelectPath(node.path)}
        >
          <span className="sd-tree-name">{node.name}</span>
        </button>
      );
    });

  return (
    <aside className="sd-repo-rail" aria-label="Repository explorer">
      <div className="sd-repo-rail-head">
        <SegmentedTabs
          label="Repository views"
          size="compact"
          value={tab}
          onChange={onTabChange}
          options={[
            { value: "files", label: "Files", count: visibleFileCount },
            { value: "branches", label: "Branches", count: branches.length },
            { value: "history", label: "History", count: commits.length },
          ]}
        />

        {tab === "files" && (
          <label
            className="sd-search-inline"
            style={{ inlineSize: "100%", minInlineSize: 0, background: "var(--yg-z-ground)" }}
          >
            <Icon name="search" />
            <input
              type="search"
              aria-label="Filter repository files"
              placeholder="Filter files…"
              value={filterQuery}
              onChange={(e) => onFilterQueryChange(e.target.value)}
            />
          </label>
        )}
      </div>

      {tab === "files" && (
        <>
          <div className="sd-repo-tree-scroll">
            {companyTree.length > 0 && (
              <>
                <div className="sd-tree-section-label">Company</div>
                {renderTreeNodes(companyTree)}
              </>
            )}
            {employeeTrees.map((emp) => (
              <div key={emp.agentId}>
                <div className="sd-tree-section-label">
                  {emp.label} ({emp.count})
                </div>
                {renderTreeNodes(emp.tree)}
              </div>
            ))}
            {visibleFileCount === 0 && (
              <span className="sd-muted-small" style={{ display: "block", padding: 12 }}>
                No matching files.
              </span>
            )}
          </div>

          {hiddenCount > 0 && (
            <div
              className="sd-repo-rail-foot"
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 8,
              }}
            >
              <span className="sd-muted-small">{hiddenCount} hidden</span>
              <button type="button" className="sd-link-btn" onClick={onToggleHidden}>
                {showHidden ? "Hide .gitkeep" : "Show hidden"}
              </button>
            </div>
          )}
        </>
      )}

      {tab === "branches" && (
        <div className="sd-split-list-scroll">
          {branches.length === 0 ? (
            <div style={{ padding: 20 }}>
              <EmptyResult empty="No pending work or escalation branches." />
            </div>
          ) : (
            branches.map((br) => (
              <button
                key={br.name}
                type="button"
                className="sd-inbox-item"
                data-selected={selectedBranch?.name === br.name ? "true" : "false"}
                onClick={() => onSelectBranch(br)}
              >
                <div className="sd-inbox-item-top">
                  <StatusDot
                    tone={
                      br.kind === "conflict"
                        ? "danger"
                        : br.kind === "consolidation"
                          ? "warning"
                          : "brand"
                    }
                    label={br.kind}
                  />
                  <span className="sd-mono sd-muted-small">{br.sha.slice(0, 7)}</span>
                </div>
                <span className="sd-inbox-item-title sd-mono">{br.name}</span>
                <span className="sd-inbox-item-sub">{br.subject}</span>
              </button>
            ))
          )}
        </div>
      )}

      {tab === "history" && (
        <div className="sd-split-list-scroll">
          {commits.length === 0 ? (
            <div style={{ padding: 20 }}>
              <EmptyResult empty="No commits recorded yet." />
            </div>
          ) : (
            commits.map((c) => (
              <button
                key={c.sha}
                type="button"
                className="sd-inbox-item"
                data-selected={selectedCommit?.sha === c.sha ? "true" : "false"}
                onClick={() => onSelectCommit(c)}
              >
                <div className="sd-inbox-item-top">
                  <span className="sd-mono sd-muted-small">{c.sha.slice(0, 7)}</span>
                  <span className="sd-tabular sd-muted-small">
                    {formatRelativeNs(c.timestamp_ns)}
                  </span>
                </div>
                <span className="sd-inbox-item-title">{c.subject}</span>
                <span className="sd-inbox-item-sub">{c.author_name}</span>
              </button>
            ))
          )}
        </div>
      )}
    </aside>
  );
}
