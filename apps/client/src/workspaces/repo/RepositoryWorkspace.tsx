import { useEffect, useMemo, useState } from "react";
import type {
  RepoBranchItem,
  RepoCommitItem,
  RepoFileContent,
  RepoTabMode,
} from "../../api/types";
import { ConsequenceConfirmDialog } from "../../components/ConsequenceConfirmDialog";
import { useCompany } from "../../state/companyStore";
import { agentDisplayName } from "../../state/format";
import { RepoReaderPane } from "./RepoReaderPane";
import { RepoSidebarRail, type ContractQuickFilter, type TreeNode } from "./RepoSidebarRail";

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

function buildTree(paths: string[], stripPrefix = ""): TreeNode[] {
  const root: TreeNode[] = [];
  for (const fullPath of paths) {
    const rel = stripPrefix ? fullPath.slice(stripPrefix.length) : fullPath;
    const parts = rel.split("/").filter(Boolean);
    let level = root;
    let running = stripPrefix;
    parts.forEach((part, idx) => {
      const isLast = idx === parts.length - 1;
      running = running ? `${running}${part}${isLast ? "" : "/"}` : `${part}${isLast ? "" : "/"}`;
      let existing = level.find((n) => n.name === part && n.isDir === !isLast);
      if (!existing) {
        existing = { name: part, path: isLast ? fullPath : running, isDir: !isLast, children: [] };
        level.push(existing);
      }
      level = existing.children;
    });
  }
  const sortNodes = (nodes: TreeNode[]): TreeNode[] =>
    nodes
      .sort((a, b) => (a.isDir !== b.isDir ? (a.isDir ? -1 : 1) : a.name.localeCompare(b.name)))
      .map((n) => ({ ...n, children: sortNodes(n.children) }));
  return sortNodes(root);
}

export function RepositoryWorkspace() {
  const {
    client,
    data,
    activeRoute,
    inspectedRepoPath,
    clearInspectedRepoPath,
    openShiftTrace,
    refreshAll,
    pushToast,
  } = useCompany();

  const initialMode: RepoTabMode =
    activeRoute.kind === "repo" && activeRoute.mode ? activeRoute.mode : "files";
  const initialFilterRaw = activeRoute.kind === "repo" ? activeRoute.filter ?? "" : "";
  const initialContractsOnly = initialFilterRaw === "__contracts__";
  const initialFilter = initialContractsOnly ? "" : initialFilterRaw;

  const [tab, setTab] = useState<RepoTabMode>(initialMode);
  const [filterQuery, setFilterQuery] = useState(initialFilter);
  const [contractsOnly, setContractsOnly] = useState(initialContractsOnly);
  const [showHidden, setShowHidden] = useState(false);
  const [selectedPath, setSelectedPath] = useState<string | null>(
    inspectedRepoPath ?? (activeRoute.kind === "repo" ? activeRoute.path ?? null : null),
  );
  const [fileContent, setFileContent] = useState<RepoFileContent | null>(null);
  const [fileLatestCommit, setFileLatestCommit] = useState<RepoCommitItem | null>(null);
  const [loadingFile, setLoadingFile] = useState(false);

  const [selectedBranch, setSelectedBranch] = useState<RepoBranchItem | null>(null);
  const [branchDiff, setBranchDiff] = useState<string | null>(null);
  const [selectedCommit, setSelectedCommit] = useState<RepoCommitItem | null>(null);
  const [commitDiff, setCommitDiff] = useState<string | null>(null);
  const [rollbackTarget, setRollbackTarget] = useState<{ agentId: string; sha: string } | null>(
    null,
  );

  useEffect(() => {
    if (activeRoute.kind === "repo" && activeRoute.filter !== undefined) {
      if (activeRoute.filter === "__contracts__") {
        setContractsOnly(true);
        setFilterQuery("");
      } else {
        setContractsOnly(false);
        setFilterQuery(activeRoute.filter);
      }
      setTab("files");
    }
  }, [activeRoute]);

  const allFiles = useMemo(
    () => data.repoFiles.filter((f) => f.kind === "file"),
    [data.repoFiles],
  );
  const hiddenCount = useMemo(
    () => allFiles.filter((f) => f.path.endsWith("/.gitkeep") || f.path === ".gitkeep").length,
    [allFiles],
  );

  const visibleFiles = useMemo(() => {
    const q = filterQuery.trim().toLowerCase();
    return allFiles.filter((f) => {
      if (!showHidden && (f.path.endsWith("/.gitkeep") || f.path === ".gitkeep")) return false;
      if (contractsOnly && !isCompanyContractPath(f.path)) return false;
      if (q && !f.path.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [allFiles, contractsOnly, filterQuery, showHidden]);

  const activeContractFilterId = useMemo(() => {
    if (contractsOnly) return "contracts";
    const matched = COMPANY_CONTRACT_FILTERS.find(
      (f) => f.id !== "contracts" && f.query.toLowerCase() === filterQuery.trim().toLowerCase(),
    );
    return matched?.id ?? null;
  }, [contractsOnly, filterQuery]);

  const handleSelectContractFilter = (filter: ContractQuickFilter) => {
    if (filter.id === "all") {
      setContractsOnly(false);
      setFilterQuery("");
      return;
    }
    if (filter.id === "contracts") {
      setContractsOnly(true);
      setFilterQuery("");
      const firstContract = allFiles.find((f) => isCompanyContractPath(f.path));
      if (firstContract) setSelectedPath(firstContract.path);
      return;
    }
    setContractsOnly(false);
    setFilterQuery(filter.query);
    const exactMatch =
      allFiles.find((f) => f.path === filter.query) ??
      allFiles.find((f) => f.path.toLowerCase().includes(filter.query.toLowerCase()));
    if (exactMatch) {
      setSelectedPath(exactMatch.path);
    }
  };

  const companyTree = useMemo(
    () => buildTree(visibleFiles.filter((f) => !f.path.startsWith("agents/")).map((f) => f.path)),
    [visibleFiles],
  );

  const employeeTrees = useMemo(() => {
    const groups = new Map<string, string[]>();
    for (const f of visibleFiles) {
      if (!f.path.startsWith("agents/")) continue;
      const parts = f.path.split("/");
      const aid = parts[1];
      if (!aid) continue;
      const list = groups.get(aid) ?? [];
      list.push(f.path);
      groups.set(aid, list);
    }
    return Array.from(groups.entries()).map(([agentId, paths]) => {
      const ag = data.agents.find((a) => a.agent_id === agentId);
      return {
        agentId,
        label: ag ? agentDisplayName(ag) : agentId,
        count: paths.length,
        tree: buildTree(paths, `agents/${agentId}/`),
      };
    });
  }, [data.agents, visibleFiles]);

  useEffect(() => {
    if (inspectedRepoPath) {
      setSelectedPath(inspectedRepoPath);
      const requestedMode =
        activeRoute.kind === "repo" && activeRoute.mode ? activeRoute.mode : "files";
      setTab(requestedMode);
      clearInspectedRepoPath();
      return;
    }
    if (!selectedPath && visibleFiles.length > 0) {
      const preferred = visibleFiles.find((f) => f.path === "CHARTER.md") ?? visibleFiles[0];
      if (preferred) setSelectedPath(preferred.path);
    }
  }, [activeRoute, clearInspectedRepoPath, inspectedRepoPath, selectedPath, visibleFiles]);

  useEffect(() => {
    if (!client || !selectedPath || tab !== "files") return;
    let cancelled = false;
    setLoadingFile(true);
    setFileLatestCommit(null);
    void Promise.all([
      client.readRepoFile(selectedPath, "main").catch(() => null),
      client
        .listRepoLog(1, selectedPath, "main")
        .then((res) => res.commits?.[0] ?? null)
        .catch(() => null),
    ])
      .then(([content, latest]) => {
        if (!cancelled) {
          setFileContent(content);
          setFileLatestCommit(latest);
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingFile(false);
      });
    return () => {
      cancelled = true;
    };
  }, [client, selectedPath, tab]);

  useEffect(() => {
    if (tab === "branches" && !selectedBranch && data.repoBranches.length > 0) {
      setSelectedBranch(data.repoBranches[0]);
    }
  }, [data.repoBranches, selectedBranch, tab]);

  useEffect(() => {
    if (!client || tab !== "branches" || !selectedBranch) return;
    let cancelled = false;
    setBranchDiff(null);
    void client
      .diffRepo("main", selectedBranch.name)
      .then((res) => {
        if (!cancelled) setBranchDiff(res.diff);
      })
      .catch(() => {
        if (!cancelled) setBranchDiff("");
      });
    return () => {
      cancelled = true;
    };
  }, [client, selectedBranch, tab]);

  useEffect(() => {
    if (tab === "history" && !selectedCommit && data.repoCommits.length > 0) {
      setSelectedCommit(data.repoCommits[0]);
    }
  }, [data.repoCommits, selectedCommit, tab]);

  useEffect(() => {
    if (!client || tab !== "history" || !selectedCommit) return;
    let cancelled = false;
    setCommitDiff(null);
    const idx = data.repoCommits.findIndex((c) => c.sha === selectedCommit.sha);
    const parentSha = data.repoCommits[idx + 1]?.sha ?? `${selectedCommit.sha}~1`;
    void client
      .diffRepo(parentSha, selectedCommit.sha)
      .then((res) => {
        if (!cancelled) setCommitDiff(res.diff);
      })
      .catch(() => {
        if (!cancelled) setCommitDiff("");
      });
    return () => {
      cancelled = true;
    };
  }, [client, data.repoCommits, selectedCommit, tab]);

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
    await refreshAll();
  };

  return (
    <div className="sd-repo-layout">
      <RepoSidebarRail
        tab={tab}
        onTabChange={setTab}
        visibleFileCount={visibleFiles.length}
        hiddenCount={hiddenCount}
        showHidden={showHidden}
        onToggleHidden={() => setShowHidden((v) => !v)}
        filterQuery={filterQuery}
        onFilterQueryChange={(q) => {
          setContractsOnly(false);
          setFilterQuery(q);
        }}
        contractFilters={COMPANY_CONTRACT_FILTERS}
        activeContractFilterId={activeContractFilterId}
        onSelectContractFilter={handleSelectContractFilter}
        companyTree={companyTree}
        employeeTrees={employeeTrees}
        selectedPath={selectedPath}
        onSelectPath={setSelectedPath}
        branches={data.repoBranches}
        selectedBranch={selectedBranch}
        onSelectBranch={setSelectedBranch}
        commits={data.repoCommits}
        selectedCommit={selectedCommit}
        onSelectCommit={setSelectedCommit}
      />

      <RepoReaderPane
        tab={tab}
        selectedPath={selectedPath}
        loadingFile={loadingFile}
        fileContent={fileContent}
        fileLatestCommit={fileLatestCommit}
        latestRepoCommitSha={data.repoCommits[0]?.sha ?? null}
        selectedBranch={selectedBranch}
        branchDiff={branchDiff}
        selectedCommit={selectedCommit}
        commitDiff={commitDiff}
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
