import { useMemo, useState } from "react";
import { EmptyResult, Icon } from "@openboa/yogurt";
import type {
  RepoBranchItem,
  RepoCommitItem,
  RepoFileContent,
  RepoTabMode,
} from "../../api/types";
import { formatNsDateTime, formatRelativeNs } from "../../state/format";
import { DiffViewer, type DiffDisplayMode } from "../../ui/DiffViewer";
import { extractMarkdownToc, MarkdownRenderer } from "../../ui/MarkdownRenderer";

export interface RepoReaderPaneProps {
  tab: RepoTabMode;
  selectedPath: string | null;
  loadingFile: boolean;
  fileContent: RepoFileContent | null;
  fileLatestCommit: RepoCommitItem | null;
  latestRepoCommitSha: string | null;
  selectedBranch: RepoBranchItem | null;
  branchDiff: string | null;
  selectedCommit: RepoCommitItem | null;
  commitDiff: string | null;
  onOpenShiftTrace: (shiftId: string) => void;
  onRequestRollback: (target: { agentId: string; sha: string }) => void;
}

export function RepoReaderPane({
  tab,
  selectedPath,
  loadingFile,
  fileContent,
  fileLatestCommit,
  latestRepoCommitSha,
  selectedBranch,
  branchDiff,
  selectedCommit,
  commitDiff,
  onOpenShiftTrace,
  onRequestRollback,
}: RepoReaderPaneProps) {
  const [rawMode, setRawMode] = useState(false);
  const [copiedPath, setCopiedPath] = useState(false);
  const [diffMode, setDiffMode] = useState<DiffDisplayMode>("unified");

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

  return (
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
                    onClick={() => onOpenShiftTrace(fileLatestCommit.shift_id!)}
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
                {selectedPathAgentId && latestRepoCommitSha && (
                  <button
                    type="button"
                    className="sd-mini-btn"
                    data-tone="danger"
                    onClick={() =>
                      onRequestRollback({
                        agentId: selectedPathAgentId,
                        sha: latestRepoCommitSha,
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
              <div className="sd-code-card">
                <pre className="sd-code-pre">{fileContent.content}</pre>
              </div>
            )}
          </>
        ) : (
          <EmptyResult empty="Select a file from the tree to inspect." />
        )
      ) : tab === "branches" ? (
        selectedBranch ? (
          <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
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
        <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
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
                  onClick={() => onOpenShiftTrace(selectedCommit.shift_id!)}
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
                    onRequestRollback({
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
  );
}
