import { useMemo, useState } from "react";
import {
  Badge,
  Button,
  CodeBlock,
  EmptyResult,
  Icon,
  SegmentedControl,
} from "@openboa/yogurt";
import {
  DiffViewer,
  extractMarkdownToc,
  MarkdownView,
} from "@openboa/yogurt/agent-kit";
import type {
  RepoBranchItem,
  RepoCommitItem,
  RepoFileContent,
  RepoTabMode,
} from "../../api/types";
import { formatNsDateTime, formatRelativeNs } from "../../state/format";

const DOC_MODE_OPTIONS = [
  { id: "rendered", label: "Rendered" },
  { id: "raw", label: "Raw" },
];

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
                    <Badge dot={false}>
                      {fileLatestCommit.sha.slice(0, 7)} · {fileLatestCommit.author_name}
                    </Badge>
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
                  <Button
                    type="button"
                    emphasis="quiet"
                    size="compact"
                    onClick={() => onOpenShiftTrace(fileLatestCommit.shift_id!)}
                  >
                    Origin trace
                  </Button>
                )}
                {isMarkdown && (
                  <SegmentedControl
                    label="Document view mode"
                    size="compact"
                    options={DOC_MODE_OPTIONS}
                    value={rawMode ? "raw" : "rendered"}
                    onValueChange={(next) => setRawMode(next === "raw")}
                  />
                )}
                <Button type="button" emphasis="quiet" size="compact" onClick={handleCopyPath}>
                  <Icon name={copiedPath ? "check" : "copy"} size={14} />
                  <span>{copiedPath ? "Copied" : "Copy path"}</span>
                </Button>
                {selectedPathAgentId && latestRepoCommitSha && (
                  <Button
                    type="button"
                    emphasis="quiet"
                    tone="danger"
                    size="compact"
                    onClick={() =>
                      onRequestRollback({
                        agentId: selectedPathAgentId,
                        sha: latestRepoCommitSha,
                      })
                    }
                  >
                    Restore workspace
                  </Button>
                )}
              </div>
            </header>

            {isMarkdown && !rawMode ? (
              <div className="sd-repo-doc-grid" data-toc={toc.length > 1 ? "true" : "false"}>
                <MarkdownView content={fileContent.content} />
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
              <CodeBlock code={fileContent.content} language={isMarkdown ? "markdown" : "text"} />
            )}
          </>
        ) : selectedPath ? (
          <EmptyResult empty={`File '${selectedPath}' was not found on main.`} />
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
            </header>
            {branchDiff === null ? (
              <span className="sd-muted-small">Loading branch diff…</span>
            ) : (
              <DiffViewer diff={branchDiff} defaultMode="unified" />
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
              {selectedCommit.shift_id && (
                <Button
                  type="button"
                  emphasis="quiet"
                  size="compact"
                  onClick={() => onOpenShiftTrace(selectedCommit.shift_id!)}
                >
                  Cycle trace
                </Button>
              )}
              {selectedCommit.agent_id && (
                <Button
                  type="button"
                  emphasis="quiet"
                  tone="danger"
                  size="compact"
                  onClick={() =>
                    onRequestRollback({
                      agentId: selectedCommit.agent_id!,
                      sha: selectedCommit.sha,
                    })
                  }
                >
                  Restore employee workspace
                </Button>
              )}
            </div>
          </header>
          {commitDiff === null ? (
            <span className="sd-muted-small">Loading commit diff…</span>
          ) : (
            <DiffViewer diff={commitDiff} defaultMode="unified" />
          )}
        </div>
      ) : (
        <EmptyResult empty="Select a commit to inspect changes." />
      )}
    </section>
  );
}
