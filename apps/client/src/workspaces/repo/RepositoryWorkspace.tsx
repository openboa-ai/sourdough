import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import type { SourdoughAdminClient } from "../../api/client";
import type {
  AgentItem,
  RepoBranchItem,
  RepoCommitItem,
  RepoFileContent,
  RepoFileEntry,
  RepoTabMode,
  Route,
} from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useCompany } from "../../state/companyStore";
import { agentDisplayName } from "../../state/format";
import { REPO_DETAIL_QUERY_ROOT } from "../../state/queryKeys";
import { RepoReaderPane } from "./RepoReaderPane";
import {
  type ContractQuickFilter,
  type EmployeeTreeGroup,
  RepoSidebarRail,
  type TreeNode,
} from "./RepoSidebarRail";

const COMPANY_CONTRACT_FILTERS: readonly ContractQuickFilter[] = [
  { id: "all", label: "All", query: "" },
  { id: "contracts", label: "Contracts", query: "__contracts__" },
  { id: "charter", label: "CHARTER.md", query: "CHARTER.md" },
  { id: "agents", label: "AGENTS.md", query: "AGENTS.md" },
  { id: "checks", label: ".sourdough/checks.json", query: ".sourdough/checks.json" },
  { id: "protected", label: "protected_paths.json", query: "protected_paths.json" },
  { id: "widgets", label: "company/widgets/", query: "company/widgets/" },
];

function isCompanyContractPath(path: string): boolean {
  return (
    path === "CHARTER.md" ||
    path === ".sourdough/checks.json" ||
    path === "protected_paths.json" ||
    path.endsWith("/protected_paths.json") ||
    path.endsWith("/AGENTS.md") ||
    path === "AGENTS.md" ||
    path.startsWith("company/widgets/") ||
    path.startsWith("validations/")
  );
}

function isHiddenKeepFile(path: string): boolean {
  return path.endsWith("/.gitkeep") || path === ".gitkeep";
}

function insertTreePath(root: TreeNode[], fullPath: string, stripPrefix: string): void {
  const rel = stripPrefix ? fullPath.slice(stripPrefix.length) : fullPath;
  const parts = rel.split("/").filter(Boolean);
  let level = root;
  let running = stripPrefix;

  for (let idx = 0; idx < parts.length; idx += 1) {
    const part = parts[idx];
    if (!part) continue;
    const isLast = idx === parts.length - 1;
    const segment = `${part}${isLast ? "" : "/"}`;
    running = running ? `${running}${segment}` : segment;
    let existing = level.find((n) => n.name === part && n.isDir === !isLast);
    if (!existing) {
      existing = { name: part, path: isLast ? fullPath : running, isDir: !isLast, children: [] };
      level.push(existing);
    }
    level = existing.children;
  }
}

function sortTreeNodes(nodes: TreeNode[]): TreeNode[] {
  return nodes
    .sort((a, b) => (a.isDir !== b.isDir ? (a.isDir ? -1 : 1) : a.name.localeCompare(b.name)))
    .map((n) => ({ ...n, children: sortTreeNodes(n.children) }));
}

function buildTree(paths: string[], stripPrefix = ""): TreeNode[] {
  const root: TreeNode[] = [];
  for (const fullPath of paths) {
    insertTreePath(root, fullPath, stripPrefix);
  }
  return sortTreeNodes(root);
}

function filterVisibleFiles(
  allFiles: RepoFileEntry[],
  showHidden: boolean,
  contractsOnly: boolean,
  filterQuery: string,
): RepoFileEntry[] {
  const q = filterQuery.trim().toLowerCase();
  return allFiles.filter((f) => {
    if (!showHidden && isHiddenKeepFile(f.path)) return false;
    if (contractsOnly && !isCompanyContractPath(f.path)) return false;
    return !q || f.path.toLowerCase().includes(q);
  });
}

function buildEmployeeTrees(
  visibleFiles: RepoFileEntry[],
  agents: AgentItem[],
): EmployeeTreeGroup[] {
  const groups = new Map<string, string[]>();
  for (const f of visibleFiles) {
    if (!f.path.startsWith("agents/")) continue;
    const aid = f.path.split("/")[1];
    if (!aid) continue;
    const list = groups.get(aid) ?? [];
    list.push(f.path);
    groups.set(aid, list);
  }
  return Array.from(groups.entries()).map(([agentId, paths]) => {
    const ag = agents.find((a) => a.agent_id === agentId);
    return {
      agentId,
      label: ag ? agentDisplayName(ag) : agentId,
      count: paths.length,
      tree: buildTree(paths, `agents/${agentId}/`),
    };
  });
}

function resolveInitialRepoState(route: Route, inspectedRepoPath: string | null) {
  const isRepo = route.kind === "repo";
  const tab: RepoTabMode = isRepo && route.mode ? route.mode : "files";
  const rawFilter = isRepo ? (route.filter ?? "") : "";
  const contractsOnly = rawFilter === "__contracts__";
  const filterQuery = contractsOnly ? "" : rawFilter;
  const selectedPath = (isRepo ? route.path : undefined) ?? inspectedRepoPath ?? null;
  return { tab, contractsOnly, filterQuery, selectedPath };
}

interface RepoRouteUpdate {
  tab?: RepoTabMode;
  contractsOnly?: boolean;
  filterQuery?: string;
  path?: string;
}

function deriveRepoRouteUpdate(route: Route): RepoRouteUpdate | null {
  if (route.kind !== "repo") return null;
  if (route.filter !== undefined) {
    const isContracts = route.filter === "__contracts__";
    return {
      contractsOnly: isContracts,
      filterQuery: isContracts ? "" : route.filter,
      tab: "files",
    };
  }
  if (route.path) {
    return { path: route.path, tab: route.mode ?? "files" };
  }
  return route.mode ? { tab: route.mode } : null;
}

function findMatchingContractPath(
  filter: ContractQuickFilter,
  allFiles: RepoFileEntry[],
): string | null {
  if (filter.id === "all") return null;
  if (filter.id === "contracts") {
    return allFiles.find((f) => isCompanyContractPath(f.path))?.path ?? null;
  }
  const needle = filter.query.toLowerCase();
  return (
    allFiles.find((f) => f.path === filter.query)?.path ??
    allFiles.find((f) => f.path.toLowerCase().includes(needle))?.path ??
    null
  );
}

function useRepositorySelection(
  activeRoute: Route,
  inspectedRepoPath: string | null,
  clearInspectedRepoPath: () => void,
  allFiles: RepoFileEntry[],
) {
  const initial = resolveInitialRepoState(activeRoute, inspectedRepoPath);
  const [tab, setTab] = useState<RepoTabMode>(initial.tab);
  const [filterQuery, setFilterQuery] = useState(initial.filterQuery);
  const [contractsOnly, setContractsOnly] = useState(initial.contractsOnly);
  const [showHidden, setShowHidden] = useState(false);
  const [selectedPath, setSelectedPath] = useState<string | null>(initial.selectedPath);
  const [selectedBranch, setSelectedBranch] = useState<RepoBranchItem | null>(null);
  const [selectedCommit, setSelectedCommit] = useState<RepoCommitItem | null>(null);

  const [prevRoute, setPrevRoute] = useState<Route>(activeRoute);
  const [prevInspectedPath, setPrevInspectedPath] = useState<string | null>(inspectedRepoPath);

  if (inspectedRepoPath !== prevInspectedPath) {
    setPrevInspectedPath(inspectedRepoPath);
    if (inspectedRepoPath) {
      setSelectedPath(inspectedRepoPath);
      setTab(initial.tab);
    }
  }

  if (activeRoute !== prevRoute) {
    setPrevRoute(activeRoute);
    const update = deriveRepoRouteUpdate(activeRoute);
    if (update?.contractsOnly !== undefined) setContractsOnly(update.contractsOnly);
    if (update?.filterQuery !== undefined) setFilterQuery(update.filterQuery);
    if (update?.path !== undefined) setSelectedPath(update.path);
    if (update?.tab !== undefined) setTab(update.tab);
  }

  const handleSelectPath = (path: string) => {
    setSelectedPath(path);
    if (inspectedRepoPath) clearInspectedRepoPath();
  };

  const handleSelectContractFilter = (filter: ContractQuickFilter) => {
    if (inspectedRepoPath) clearInspectedRepoPath();
    const isContracts = filter.id === "contracts";
    setContractsOnly(isContracts);
    setFilterQuery(filter.id === "all" || isContracts ? "" : filter.query);
    const matchPath = findMatchingContractPath(filter, allFiles);
    if (matchPath) setSelectedPath(matchPath);
  };

  const handleFilterQueryChange = (q: string) => {
    setContractsOnly(false);
    setFilterQuery(q);
  };

  return {
    tab,
    setTab,
    filterQuery,
    contractsOnly,
    showHidden,
    toggleHidden: () => setShowHidden((v) => !v),
    selectedPath,
    selectedBranch,
    setSelectedBranch,
    selectedCommit,
    setSelectedCommit,
    handleSelectPath,
    handleSelectContractFilter,
    handleFilterQueryChange,
  };
}

interface RepoFileQueryResult {
  content: RepoFileContent | null;
  latestCommit: RepoCommitItem | null;
}

function useRepositoryQueries({
  client,
  baseUrl,
  instanceId,
  tab,
  selectedPath,
  selectedBranch,
  selectedCommit,
  repoCommits,
}: {
  client: SourdoughAdminClient | null;
  baseUrl: string;
  instanceId: string;
  tab: RepoTabMode;
  selectedPath: string | null;
  selectedBranch: RepoBranchItem | null;
  selectedCommit: RepoCommitItem | null;
  repoCommits: RepoCommitItem[];
}) {
  const repoFileQuery = useQuery<RepoFileQueryResult>({
    queryKey: [...REPO_DETAIL_QUERY_ROOT, "file", baseUrl, instanceId, selectedPath],
    enabled: Boolean(client && selectedPath && tab === "files"),
    staleTime: 0,
    queryFn: async () => {
      if (!client || !selectedPath) {
        return { content: null, latestCommit: null };
      }
      const [content, latestCommit] = await Promise.all([
        client.readRepoFile(selectedPath, "main").catch(() => null),
        client
          .listRepoLog(1, selectedPath, "main")
          .then((res) => res.commits?.[0] ?? null)
          .catch(() => null),
      ]);
      return { content, latestCommit };
    },
  });

  const branchDiffQuery = useQuery<string>({
    queryKey: [
      ...REPO_DETAIL_QUERY_ROOT,
      "branchDiff",
      baseUrl,
      instanceId,
      selectedBranch?.name,
      selectedBranch?.sha,
    ],
    enabled: Boolean(client && tab === "branches" && selectedBranch),
    staleTime: 0,
    queryFn: async () => {
      if (!client || !selectedBranch) return "";
      return client
        .diffRepo("main", selectedBranch.name)
        .then((res) => res.diff)
        .catch(() => "");
    },
  });

  const commitParentSha = useMemo(() => {
    if (!selectedCommit) return null;
    const idx = repoCommits.findIndex((c) => c.sha === selectedCommit.sha);
    return (idx >= 0 ? repoCommits[idx + 1]?.sha : undefined) ?? `${selectedCommit.sha}~1`;
  }, [repoCommits, selectedCommit]);

  const commitDiffQuery = useQuery<string>({
    queryKey: [
      ...REPO_DETAIL_QUERY_ROOT,
      "commitDiff",
      baseUrl,
      instanceId,
      selectedCommit?.sha,
      commitParentSha,
    ],
    enabled: Boolean(client && tab === "history" && selectedCommit && commitParentSha),
    staleTime: 0,
    queryFn: async () => {
      if (!client || !selectedCommit || !commitParentSha) return "";
      return client
        .diffRepo(commitParentSha, selectedCommit.sha)
        .then((res) => res.diff)
        .catch(() => "");
    },
  });

  return { repoFileQuery, branchDiffQuery, commitDiffQuery };
}

export function RepositoryWorkspace() {
  const {
    baseUrl,
    client,
    data,
    activeRoute,
    inspectedRepoPath,
    clearInspectedRepoPath,
    openShiftTrace,
    refreshAll,
    pushToast,
  } = useCompany();
  const queryClient = useQueryClient();

  const allFiles = useMemo(() => data.repoFiles.filter((f) => f.kind === "file"), [data.repoFiles]);
  const selection = useRepositorySelection(
    activeRoute,
    inspectedRepoPath,
    clearInspectedRepoPath,
    allFiles,
  );
  const [rollbackTarget, setRollbackTarget] = useState<{ agentId: string; sha: string } | null>(
    null,
  );

  const hiddenCount = useMemo(
    () => allFiles.filter((f) => isHiddenKeepFile(f.path)).length,
    [allFiles],
  );
  const visibleFiles = useMemo(
    () =>
      filterVisibleFiles(
        allFiles,
        selection.showHidden,
        selection.contractsOnly,
        selection.filterQuery,
      ),
    [allFiles, selection.contractsOnly, selection.filterQuery, selection.showHidden],
  );

  const defaultFilePath = useMemo(() => {
    const preferred = visibleFiles.find((f) => f.path === "CHARTER.md") ?? visibleFiles[0];
    return preferred?.path ?? null;
  }, [visibleFiles]);

  const effectiveSelectedPath = selection.selectedPath ?? defaultFilePath;
  const effectiveBranch = selection.selectedBranch ?? data.repoBranches[0] ?? null;
  const effectiveCommit = selection.selectedCommit ?? data.repoCommits[0] ?? null;

  const activeContractFilterId = useMemo(() => {
    if (selection.contractsOnly) return "contracts";
    const normalized = selection.filterQuery.trim().toLowerCase();
    return (
      COMPANY_CONTRACT_FILTERS.find(
        (f) => f.id !== "contracts" && f.query.toLowerCase() === normalized,
      )?.id ?? null
    );
  }, [selection.contractsOnly, selection.filterQuery]);

  const companyTree = useMemo(
    () => buildTree(visibleFiles.filter((f) => !f.path.startsWith("agents/")).map((f) => f.path)),
    [visibleFiles],
  );
  const employeeTrees = useMemo(
    () => buildEmployeeTrees(visibleFiles, data.agents),
    [data.agents, visibleFiles],
  );

  const { repoFileQuery, branchDiffQuery, commitDiffQuery } = useRepositoryQueries({
    client,
    baseUrl,
    instanceId: data.status?.instance_id ?? "",
    tab: selection.tab,
    selectedPath: effectiveSelectedPath,
    selectedBranch: effectiveBranch,
    selectedCommit: effectiveCommit,
    repoCommits: data.repoCommits,
  });

  const handleConfirmRollback = async () => {
    if (!client || !rollbackTarget) return;
    await client.rollbackAgentRepo(
      rollbackTarget.agentId,
      rollbackTarget.sha,
      "Board Chairman scoped workspace restore from Repository",
    );
    pushToast(
      `Restored /repo/agents/${rollbackTarget.agentId}/ to ${rollbackTarget.sha.slice(0, 8)}.`,
    );
    await queryClient.invalidateQueries({ queryKey: REPO_DETAIL_QUERY_ROOT });
    await refreshAll();
  };

  return (
    <div className="sd-repo-layout">
      <RepoSidebarRail
        tab={selection.tab}
        onTabChange={selection.setTab}
        visibleFileCount={visibleFiles.length}
        hiddenCount={hiddenCount}
        showHidden={selection.showHidden}
        onToggleHidden={selection.toggleHidden}
        filterQuery={selection.filterQuery}
        onFilterQueryChange={selection.handleFilterQueryChange}
        contractFilters={COMPANY_CONTRACT_FILTERS}
        activeContractFilterId={activeContractFilterId}
        onSelectContractFilter={selection.handleSelectContractFilter}
        companyTree={companyTree}
        employeeTrees={employeeTrees}
        selectedPath={effectiveSelectedPath}
        onSelectPath={selection.handleSelectPath}
        branches={data.repoBranches}
        selectedBranch={effectiveBranch}
        onSelectBranch={selection.setSelectedBranch}
        commits={data.repoCommits}
        selectedCommit={effectiveCommit}
        onSelectCommit={selection.setSelectedCommit}
      />

      <RepoReaderPane
        tab={selection.tab}
        selectedPath={effectiveSelectedPath}
        loadingFile={repoFileQuery.isLoading}
        fileContent={repoFileQuery.data?.content ?? null}
        fileLatestCommit={repoFileQuery.data?.latestCommit ?? null}
        latestRepoCommitSha={data.repoCommits[0]?.sha ?? null}
        selectedBranch={effectiveBranch}
        branchDiff={branchDiffQuery.data ?? null}
        selectedCommit={effectiveCommit}
        commitDiff={commitDiffQuery.data ?? null}
        onOpenShiftTrace={openShiftTrace}
        onRequestRollback={setRollbackTarget}
      />

      {rollbackTarget && (
        <ConsequenceConfirmDialog
          open={Boolean(rollbackTarget)}
          onOpenChange={(open) => {
            if (!open) setRollbackTarget(null);
          }}
          title={`Restore /repo/agents/${rollbackTarget.agentId}/?`}
          whatChanges={`Creates a new commit restoring ONLY /repo/agents/${rollbackTarget.agentId}/ to revision ${rollbackTarget.sha.slice(0, 8)}.`}
          whatStaysUntouched="CHARTER.md, other employees' desks, git history, and ledger books remain completely untouched."
          confirmLabel="Restore employee workspace"
          tone="danger"
          onConfirm={handleConfirmRollback}
        />
      )}
    </div>
  );
}
