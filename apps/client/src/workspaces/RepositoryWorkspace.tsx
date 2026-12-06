import { useEffect, useMemo, useState } from "react";
import { EmptyResult, Icon } from "@openboa/yogurt";
import type { RepoBranchItem, RepoCommitItem, RepoFileContent, RepoTabMode } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import { agentDisplayName, formatNsDateTime, formatRelativeNs } from "../state/format";
import { DiffViewer, type DiffDisplayMode } from "../ui/DiffViewer";
import { extractMarkdownToc, MarkdownRenderer } from "../ui/MarkdownRenderer";
import { SegmentedTabs } from "../ui/SegmentedTabs";
import { StatusDot } from "../ui/StatusDot";

interface TreeNode {
  name: string;
  path: string;
  isDir: boolean;
  children: TreeNode[];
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
    activeRoute.kind === "repository" && activeRoute.mode ? activeRoute.mode : "files";
  const [tab, setTab] = useState<RepoTabMode>(initialMode);
  const [filterQuery, setFilterQuery] = useState("");
  const [showHidden, setShowHidden] = useState(false);
  const [collapsedDirs, setCollapsedDirs] = useState<Record<string, boolean>>({});
  const [selectedPath, setSelectedPath] = useState<string | null>(
    inspectedRepoPath ?? (activeRoute.kind === "repository" ? activeRoute.path ?? null : null),
  );
  const [fileContent, setFileContent] = useState<RepoFileContent | null>(null);
  const [fileLatestCommit, setFileLatestCommit] = useState<RepoCommitItem | null>(null);
  const [rawMode, setRawMode] = useState(false);
  const [copiedPath, setCopiedPath] = useState(false);
  const [loadingFile, setLoadingFile] = useState(false);

  const [selectedBranch, setSelectedBranch] = useState<RepoBranchItem | null>(null);
  const [branchDiff, setBranchDiff] = useState<string | null>(null);
  const [selectedCommit, setSelectedCommit] = useState<RepoCommitItem | null>(null);
  const [commitDiff, setCommitDiff] = useState<string | null>(null);
  const [diffMode, setDiffMode] = useState<DiffDisplayMode>("unified");
  const [rollbackTarget, setRollbackTarget] = useState<{ agentId: string; sha: string } | null>(
    null,
  );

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
      if (q && !f.path.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [allFiles, filterQuery, showHidden]);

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

  // Auto-select CHARTER.md or first visible file
  useEffect(() => {
    if (inspectedRepoPath) {
      setSelectedPath(inspectedRepoPath);
      setTab("files");
      clearInspectedRepoPath();
      return;
    }
    if (!selectedPath && visibleFiles.length > 0) {
      const preferred =
        visibleFiles.find((f) => f.path === "CHARTER.md") ?? visibleFiles[0];
      if (preferred) setSelectedPath(preferred.path);
    }
  }, [clearInspectedRepoPath, inspectedRepoPath, selectedPath, visibleFiles]);

  // Fetch file content + latest file provenance commit on demand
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

  // Auto-select first branch when switching to Branches tab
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

  // Auto-select first commit when switching to History tab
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

  const isMarkdown = Boolean(selectedPath && /\.(?:md|markdown)$/i.test(selectedPath));
  const toc = useMemo(
    () => (fileContent && isMarkdown && !rawMode ? extractMarkdownToc(fileContent.content) : []),
    [fileContent, isMarkdown, rawMode],
  );

  const selectedPathAgentId = useMemo(() => {
    if (!selectedPath || !selectedPath.startsWith("agents/")) return null;
    return selectedPath.split("/")[1] ?? null;
  }, [selectedPath]);

  const handleCopyPath = () => {
    if (!selectedPath || typeof navigator === "undefined" || !navigator.clipboard) return;
    void navigator.clipboard.writeText(selectedPath);
    setCopiedPath(true);
    window.setTimeout(() => setCopiedPath(false), 1500);
  };

  const handleConfirmRollback = async () => {
    if (!client || !rollbackTarget) return;
    await client.rollbackAgentRepo(
      rollbackTarget.agentId,
      rollbackTarget.sha,
      "Board Chairman scoped workspace restore from Repository",
    );
    pushToast(`Restored /repo/agents/${rollbackTarget.agentId}/ to ${rollbackTarget.sha.slice(0, 8)}.`);
    await refreshAll();
  };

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
          onClick={() => setSelectedPath(node.path)}
        >
          <span className="sd-tree-name">{node.name}</span>
        </button>
      );
    });

  return (
    <div className="sd-repo-layout">
      {/* Left 296px Explorer Rail */}
      <aside className="sd-repo-rail" aria-label="Repository explorer">
        <div className="sd-repo-rail-head">
          <SegmentedTabs
            label="Repository views"
            size="compact"
            value={tab}
            onChange={setTab}
            options={[
              { value: "files", label: "Files", count: visibleFiles.length },
              { value: "branches", label: "Branches", count: data.repoBranches.length },
              { value: "history", label: "History", count: data.repoCommits.length },
            ]}
          />
        </div>

        {tab === "files" && (
          <>
            <div className="sd-repo-filter-box">
              <label className="sd-search-inline" style={{ inlineSize: "100%", minInlineSize: 0 }}>
                <Icon name="search" />
                <input
                  type="search"
                  aria-label="Filter repository files"
                  placeholder="Filter files…"
                  value={filterQuery}
                  onChange={(e) => setFilterQuery(e.target.value)}
                />
              </label>
            </div>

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
              {visibleFiles.length === 0 && (
                <span className="sd-muted-small" style={{ display: "block", padding: 12 }}>
                  No matching files.
                </span>
              )}
            </div>

            {hiddenCount > 0 && (
              <div className="sd-repo-rail-foot">
                <span>{hiddenCount} placeholder file(s)</span>
                <button
                  type="button"
                  className="sd-link-btn"
                  onClick={() => setShowHidden((v) => !v)}
                >
                  {showHidden ? "Hide .gitkeep" : "Show hidden"}
                </button>
              </div>
            )}
          </>
        )}

        {tab === "branches" && (
          <div className="sd-split-list-scroll">
            {data.repoBranches.length === 0 ? (
              <div style={{ padding: 20 }}>
                <EmptyResult empty="No pending work or escalation branches." />
              </div>
            ) : (
              data.repoBranches.map((br) => (
                <button
                  key={br.name}
                  type="button"
                  className="sd-inbox-item"
                  data-selected={selectedBranch?.name === br.name ? "true" : "false"}
                  onClick={() => setSelectedBranch(br)}
                >
                  <div className="sd-inbox-item-top">
                    <StatusDot
                      tone={br.kind === "conflict" ? "danger" : br.kind === "consolidation" ? "warning" : "brand"}
                      label={br.kind}
                    />
                    <span className="sd-mono">{br.sha.slice(0, 7)}</span>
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
            {data.repoCommits.length === 0 ? (
              <div style={{ padding: 20 }}>
                <EmptyResult empty="No commits recorded yet." />
              </div>
            ) : (
              data.repoCommits.map((c) => (
                <button
                  key={c.sha}
                  type="button"
                  className="sd-inbox-item"
                  data-selected={selectedCommit?.sha === c.sha ? "true" : "false"}
                  onClick={() => setSelectedCommit(c)}
                >
                  <div className="sd-inbox-item-top">
                    <span className="sd-mono">{c.sha.slice(0, 7)}</span>
                    <span className="sd-tabular">{formatRelativeNs(c.timestamp_ns)}</span>
                  </div>
                  <span className="sd-inbox-item-title">{c.subject}</span>
                  <span className="sd-inbox-item-sub">{c.author_name}</span>
                </button>
              ))
            )}
          </div>
        )}
      </aside>

      {/* Right Open-Canvas Reader / Diff Stage */}
      <section className="sd-repo-reader" aria-label="Repository content viewer">
        {tab === "files" ? (
          loadingFile ? (
            <span className="sd-muted-small">Loading file…</span>
          ) : fileContent ? (
            <>
              <header className="sd-repo-doc-head">
                <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                  <div style={{ display: "inline-flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                    <span className="sd-label sd-mono">{fileContent.path}</span>
                    {fileLatestCommit && (
                      <span className="sd-runtime-chip">
                        {fileLatestCommit.sha.slice(0, 7)} · {fileLatestCommit.author_name}
                      </span>
                    )}
                  </div>
                  <span className="sd-muted-small sd-tabular" style={{ display: "block" }}>
                    {fileContent.size_bytes.toLocaleString()} bytes on {fileContent.ref}
                    {fileLatestCommit
                      ? ` · Updated ${formatRelativeNs(fileLatestCommit.timestamp_ns)}`
                      : ""}
                  </span>
                </div>
                <div className="sd-section-actions">
                  {fileLatestCommit?.shift_id && (
                    <button
                      type="button"
                      className="sd-mini-btn"
                      onClick={() => openShiftTrace(fileLatestCommit.shift_id!)}
                    >
                      Origin trace
                    </button>
                  )}
                  {isMarkdown && (
                    <div className="sd-seg-group" role="tablist" aria-label="Document view mode">
                      <button
                        type="button"
                        role="tab"
                        aria-selected={!rawMode}
                        className="sd-seg-btn"
                        onClick={() => setRawMode(false)}
                      >
                        Rendered
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={rawMode}
                        className="sd-seg-btn"
                        onClick={() => setRawMode(true)}
                      >
                        Raw
                      </button>
                    </div>
                  )}
                  <button type="button" className="sd-mini-btn" onClick={handleCopyPath}>
                    <Icon name={copiedPath ? "check" : "copy"} />
                    <span>{copiedPath ? "Copied" : "Copy path"}</span>
                  </button>
                  {selectedPathAgentId && data.repoCommits.length > 0 && (
                    <button
                      type="button"
                      className="sd-mini-btn"
                      data-tone="danger"
                      onClick={() =>
                        setRollbackTarget({
                          agentId: selectedPathAgentId,
                          sha: data.repoCommits[0].sha,
                        })
                      }
                    >
                      Restore workspace
                    </button>
                  )}
                </div>
              </header>

              {isMarkdown && !rawMode ? (
                <div className="sd-repo-doc-grid" data-toc={toc.length > 1 ? "true" : "false"}>
                  <MarkdownRenderer content={fileContent.content} />
                  {toc.length > 1 && (
                    <nav className="sd-doc-toc" aria-label="Document outline">
                      <span className="sd-doc-toc-title">Outline</span>
                      {toc.map((h) => (
                        <a
                          key={h.id}
                          href={`#${h.id}`}
                          className="sd-doc-toc-link"
                          data-level={h.level}
                        >
                          {h.text}
                        </a>
                      ))}
                    </nav>
                  )}
                </div>
              ) : (
                <pre className="sd-code-pre" style={{ borderRadius: 12, background: "var(--yg-surface)" }}>
                  {fileContent.content}
                </pre>
              )}
            </>
          ) : (
            <EmptyResult empty="Select a file from the tree to inspect." />
          )
        ) : tab === "branches" ? (
          selectedBranch ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
              <header className="sd-repo-doc-head">
                <div>
                  <span className="sd-label sd-mono">{selectedBranch.name}</span>
                  <span className="sd-muted-small" style={{ display: "block" }}>
                    {selectedBranch.subject} · {selectedBranch.sha.slice(0, 8)}
                  </span>
                </div>
                <div className="sd-pill-switch">
                  <button
                    type="button"
                    className="sd-pill-switch-btn"
                    data-active={diffMode === "unified" ? "true" : "false"}
                    onClick={() => setDiffMode("unified")}
                  >
                    Unified
                  </button>
                  <button
                    type="button"
                    className="sd-pill-switch-btn"
                    data-active={diffMode === "split" ? "true" : "false"}
                    onClick={() => setDiffMode("split")}
                  >
                    Split
                  </button>
                </div>
              </header>
              {branchDiff === null ? (
                <span className="sd-muted-small">Loading branch diff…</span>
              ) : (
                <DiffViewer diff={branchDiff} mode={diffMode} />
              )}
            </div>
          ) : (
            <EmptyResult empty="Select a pending branch to inspect its diff." />
          )
        ) : selectedCommit ? (
          <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            <header className="sd-repo-doc-head">
              <div>
                <span className="sd-label">{selectedCommit.subject}</span>
                <span className="sd-muted-small sd-tabular" style={{ display: "block" }}>
                  {selectedCommit.author_name} ·{" "}
                  <span className="sd-mono">{selectedCommit.sha.slice(0, 8)}</span> ·{" "}
                  {formatNsDateTime(selectedCommit.timestamp_ns)}
                </span>
              </div>
              <div className="sd-section-actions">
                <div className="sd-seg-group" role="tablist" aria-label="Commit diff mode">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={diffMode === "unified"}
                    className="sd-seg-btn"
                    onClick={() => setDiffMode("unified")}
                  >
                    Unified
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={diffMode === "split"}
                    className="sd-seg-btn"
                    onClick={() => setDiffMode("split")}
                  >
                    Split
                  </button>
                </div>
                {selectedCommit.shift_id && (
                  <button
                    type="button"
                    className="sd-mini-btn"
                    onClick={() => openShiftTrace(selectedCommit.shift_id!)}
                  >
                    Cycle trace
                  </button>
                )}
                {selectedCommit.agent_id && (
                  <button
                    type="button"
                    className="sd-mini-btn"
                    data-tone="danger"
                    onClick={() =>
                      setRollbackTarget({
                        agentId: selectedCommit.agent_id!,
                        sha: selectedCommit.sha,
                      })
                    }
                  >
                    Restore employee workspace
                  </button>
                )}
              </div>
            </header>
            {commitDiff === null ? (
              <span className="sd-muted-small">Loading commit diff…</span>
            ) : (
              <DiffViewer diff={commitDiff} mode={diffMode} />
            )}
          </div>
        ) : (
          <EmptyResult empty="Select a commit to inspect changes." />
        )}
      </section>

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
