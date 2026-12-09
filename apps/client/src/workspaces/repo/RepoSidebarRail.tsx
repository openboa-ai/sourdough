import {
  Button,
  EmptyResult,
  List,
  ListRow,
  SearchField,
  Status,
  Tabs,
  Tree,
  type TreeNode as YogurtTreeNode,
} from "@openboa/yogurt";
import { useMemo } from "react";
import type { RepoBranchItem, RepoCommitItem, RepoTabMode } from "../../api/types";
import { formatRelativeNs } from "../../state/format";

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

export interface ContractQuickFilter {
  id: string;
  label: string;
  query: string;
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
  contractFilters: readonly ContractQuickFilter[];
  activeContractFilterId: string | null;
  onSelectContractFilter: (filter: ContractQuickFilter) => void;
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

function isRepoTabMode(value: string): value is RepoTabMode {
  return value === "files" || value === "branches" || value === "history";
}

function toYogurtNodes(nodes: readonly TreeNode[], dirIds: string[]): YogurtTreeNode[] {
  return nodes.map((node) => {
    if (node.isDir) {
      const id = `dir:${node.path}`;
      dirIds.push(id);
      return {
        id,
        label: node.name,
        icon: "folder",
        children: toYogurtNodes(node.children, dirIds),
      };
    }
    return {
      id: node.path,
      label: node.name,
      icon: node.name.endsWith(".md") ? "file" : "file-code",
    };
  });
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
  contractFilters,
  activeContractFilterId,
  onSelectContractFilter,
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
  const { treeItems, defaultExpanded, filePathSet } = useMemo(() => {
    const dirIds: string[] = [];
    const items: YogurtTreeNode[] = [];
    const paths = new Set<string>();

    const collectFiles = (nodes: readonly TreeNode[]) => {
      for (const n of nodes) {
        if (n.isDir) collectFiles(n.children);
        else paths.add(n.path);
      }
    };

    if (companyTree.length > 0) {
      collectFiles(companyTree);
      dirIds.push("group:company");
      items.push({
        id: "group:company",
        label: "Company",
        icon: "folder",
        children: toYogurtNodes(companyTree, dirIds),
      });
    }

    for (const emp of employeeTrees) {
      collectFiles(emp.tree);
      const groupId = `group:emp:${emp.agentId}`;
      dirIds.push(groupId);
      items.push({
        id: groupId,
        label: emp.label,
        icon: "folder",
        badge: <span className="sd-muted-small sd-tabular">{emp.count}</span>,
        children: toYogurtNodes(emp.tree, dirIds),
      });
    }

    return { treeItems: items, defaultExpanded: dirIds, filePathSet: paths };
  }, [companyTree, employeeTrees]);

  return (
    <aside className="sd-repo-rail" aria-label="Repository explorer">
      <div className="sd-repo-rail-head">
        <Tabs
          label="Repository views"
          presentation="pill"
          value={tab}
          onValueChange={(next) => {
            if (isRepoTabMode(next)) onTabChange(next);
          }}
          items={[
            { id: "files", label: "Files", count: visibleFileCount },
            { id: "branches", label: "Branches", count: branches.length },
            { id: "history", label: "History", count: commits.length },
          ]}
        />

        {tab === "files" && (
          <>
            <SearchField
              label="Filter repository files"
              hiddenLabel
              size="compact"
              placeholder="Filter files…"
              value={filterQuery}
              onValueChange={onFilterQueryChange}
            />

            <fieldset
              className="yg-fieldset sd-contract-chips"
              aria-label="Company contracts quick-jump"
            >
              {contractFilters.map((filter) => {
                const active = activeContractFilterId === filter.id;
                return (
                  <Button
                    key={filter.id}
                    type="button"
                    size="compact"
                    emphasis={active ? "soft" : "quiet"}
                    aria-pressed={active}
                    className="sd-contract-chip"
                    onClick={() => onSelectContractFilter(filter)}
                  >
                    {filter.label}
                  </Button>
                );
              })}
            </fieldset>
          </>
        )}
      </div>

      {tab === "files" && (
        <>
          <div className="sd-repo-tree-scroll">
            {visibleFileCount > 0 ? (
              <Tree
                key={defaultExpanded.join("|")}
                label="Repository files"
                items={treeItems}
                value={selectedPath}
                defaultExpanded={defaultExpanded}
                onValueChange={(next) => {
                  if (next && filePathSet.has(next)) {
                    onSelectPath(next);
                  }
                }}
              />
            ) : (
              <span className="sd-muted-small sd-block sd-p-12">No matching files.</span>
            )}
          </div>

          {hiddenCount > 0 && (
            <div className="sd-repo-rail-foot">
              <span className="sd-muted-small">{hiddenCount} hidden</span>
              <Button size="compact" emphasis="quiet" onClick={onToggleHidden}>
                {showHidden ? "Hide .gitkeep" : "Show hidden"}
              </Button>
            </div>
          )}
        </>
      )}

      {tab === "branches" && (
        <div className="sd-split-list-scroll">
          {branches.length === 0 ? (
            <div className="sd-p-20">
              <EmptyResult empty="No pending work or escalation branches." />
            </div>
          ) : (
            <List label="Repository branches">
              {branches.map((br) => (
                <ListRow
                  key={br.name}
                  title={br.name}
                  description={br.subject}
                  current={selectedBranch?.name === br.name}
                  leading={
                    <Status
                      tone={
                        br.kind === "conflict"
                          ? "danger"
                          : br.kind === "consolidation"
                            ? "warning"
                            : "brand"
                      }
                      dotOnly
                      label={br.kind}
                    />
                  }
                  trailing={<span className="sd-mono sd-muted-small">{br.sha.slice(0, 7)}</span>}
                  onActivate={() => onSelectBranch(br)}
                />
              ))}
            </List>
          )}
        </div>
      )}

      {tab === "history" && (
        <div className="sd-split-list-scroll">
          {commits.length === 0 ? (
            <div className="sd-p-20">
              <EmptyResult empty="No commits recorded yet." />
            </div>
          ) : (
            <List label="Commit history">
              {commits.map((c) => (
                <ListRow
                  key={c.sha}
                  title={c.subject}
                  description={`${c.author_name} · ${c.sha.slice(0, 7)}`}
                  current={selectedCommit?.sha === c.sha}
                  trailing={
                    <span className="sd-tabular sd-muted-small">
                      {formatRelativeNs(c.timestamp_ns)}
                    </span>
                  }
                  onActivate={() => onSelectCommit(c)}
                />
              ))}
            </List>
          )}
        </div>
      )}
    </aside>
  );
}
