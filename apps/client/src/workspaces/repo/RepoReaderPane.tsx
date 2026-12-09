import { Badge, Button, CodeBlock, EmptyResult, Icon, SegmentedControl } from "@openboa/yogurt";
import { DiffViewer, extractMarkdownToc, MarkdownView } from "@openboa/yogurt/agent-kit";
import { useMemo, useState } from "react";
import type { RepoBranchItem, RepoCommitItem, RepoFileContent, RepoTabMode } from "../../api/types";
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

function FileViewerHeader({
  fileContent,
  fileLatestCommit,
  isMarkdown,
  rawMode,
  copiedPath,
  selectedPathAgentId,
  latestRepoCommitSha,
  onRawModeChange,
  onCopyPath,
  onOpenShiftTrace,
  onRequestRollback,
}: {
  fileContent: RepoFileContent;
  fileLatestCommit: RepoCommitItem | null;
  isMarkdown: boolean;
  rawMode: boolean;
  copiedPath: boolean;
  selectedPathAgentId: string | null;
  latestRepoCommitSha: string | null;
  onRawModeChange: (raw: boolean) => void;
  onCopyPath: () => void;
  onOpenShiftTrace: (shiftId: string) => void;
  onRequestRollback: (target: { agentId: string; sha: string }) => void;
}) {
  const originShiftId = fileLatestCommit?.shift_id ?? null;
  const updatedSuffix = fileLatestCommit
    ? ` · Updated ${formatRelativeNs(fileLatestCommit.timestamp_ns)}`
    : "";

  return (
    <header className="sd-repo-doc-head">
      <div className="sd-stack-3">
        <div className="sd-inline-8 sd-wrap">
          <span className="sd-label sd-mono">{fileContent.path}</span>
          {fileLatestCommit && (
            <Badge dot={false}>
              {fileLatestCommit.sha.slice(0, 7)} · {fileLatestCommit.author_name}
            </Badge>
          )}
        </div>
        <span className="sd-muted-small sd-tabular sd-block">
          {fileContent.size_bytes.toLocaleString()} bytes on {fileContent.ref}
          {updatedSuffix}
        </span>
      </div>
      <div className="sd-section-actions">
        {originShiftId && (
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            onClick={() => onOpenShiftTrace(originShiftId)}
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
            onValueChange={(next) => onRawModeChange(next === "raw")}
          />
        )}
        <Button type="button" emphasis="quiet" size="compact" onClick={onCopyPath}>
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
  );
}

function FileViewerPane({
  selectedPath,
  loadingFile,
  fileContent,
  fileLatestCommit,
  latestRepoCommitSha,
  onOpenShiftTrace,
  onRequestRollback,
}: {
  selectedPath: string | null;
  loadingFile: boolean;
  fileContent: RepoFileContent | null;
  fileLatestCommit: RepoCommitItem | null;
  latestRepoCommitSha: string | null;
  onOpenShiftTrace: (shiftId: string) => void;
  onRequestRollback: (target: { agentId: string; sha: string }) => void;
}) {
  const [rawMode, setRawMode] = useState(false);
  const [copiedPath, setCopiedPath] = useState(false);

  const isMarkdown = Boolean(selectedPath && /\.(?:md|markdown)$/i.test(selectedPath));
  const toc = useMemo(
    () => (fileContent && isMarkdown && !rawMode ? extractMarkdownToc(fileContent.content) : []),
    [fileContent, isMarkdown, rawMode],
  );
  const selectedPathAgentId = useMemo(() => {
    if (!selectedPath?.startsWith("agents/")) return null;
    return selectedPath.split("/")[1] ?? null;
  }, [selectedPath]);

  const handleCopyPath = () => {
    if (!selectedPath || typeof navigator === "undefined" || !navigator.clipboard) return;
    void navigator.clipboard.writeText(selectedPath);
    setCopiedPath(true);
    window.setTimeout(() => setCopiedPath(false), 1500);
  };

  if (loadingFile) {
    return <span className="sd-muted-small">Loading file…</span>;
  }
  if (!fileContent) {
    return (
      <EmptyResult
        empty={
          selectedPath
            ? `File '${selectedPath}' was not found on main.`
            : "Select a file from the tree to inspect."
        }
      />
    );
  }

  return (
    <>
      <FileViewerHeader
        fileContent={fileContent}
        fileLatestCommit={fileLatestCommit}
        isMarkdown={isMarkdown}
        rawMode={rawMode}
        copiedPath={copiedPath}
        selectedPathAgentId={selectedPathAgentId}
        latestRepoCommitSha={latestRepoCommitSha}
        onRawModeChange={setRawMode}
        onCopyPath={handleCopyPath}
        onOpenShiftTrace={onOpenShiftTrace}
        onRequestRollback={onRequestRollback}
      />
      {isMarkdown && !rawMode ? (
        <div className="sd-repo-doc-grid" data-toc={toc.length > 1 ? "true" : "false"}>
          <MarkdownView content={fileContent.content} />
          {toc.length > 1 && (
            <nav className="sd-doc-toc" aria-label="Document outline">
              <span className="sd-doc-toc-title">Outline</span>
              {toc.map((h) => (
                <a key={h.id} href={`#${h.id}`} className="sd-doc-toc-link" data-level={h.level}>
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
  );
}

function BranchViewerPane({
  selectedBranch,
  branchDiff,
}: {
  selectedBranch: RepoBranchItem | null;
  branchDiff: string | null;
}) {
  if (!selectedBranch) {
    return <EmptyResult empty="Select a pending branch to inspect its diff." />;
  }
  return (
    <div className="sd-stack-14">
      <header className="sd-repo-doc-head">
        <div>
          <span className="sd-label sd-mono">{selectedBranch.name}</span>
          <span className="sd-muted-small sd-block">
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
  );
}

function CommitViewerPane({
  selectedCommit,
  commitDiff,
  onOpenShiftTrace,
  onRequestRollback,
}: {
  selectedCommit: RepoCommitItem | null;
  commitDiff: string | null;
  onOpenShiftTrace: (shiftId: string) => void;
  onRequestRollback: (target: { agentId: string; sha: string }) => void;
}) {
  if (!selectedCommit) {
    return <EmptyResult empty="Select a commit to inspect changes." />;
  }
  const commitShiftId = selectedCommit.shift_id ?? null;
  const commitAgentId = selectedCommit.agent_id ?? null;

  return (
    <div className="sd-stack-14">
      <header className="sd-repo-doc-head">
        <div>
          <span className="sd-label">{selectedCommit.subject}</span>
          <span className="sd-muted-small sd-tabular sd-block">
            {selectedCommit.author_name} ·{" "}
            <span className="sd-mono">{selectedCommit.sha.slice(0, 8)}</span> ·{" "}
            {formatNsDateTime(selectedCommit.timestamp_ns)}
          </span>
        </div>
        <div className="sd-section-actions">
          {commitShiftId && (
            <Button
              type="button"
              emphasis="quiet"
              size="compact"
              onClick={() => onOpenShiftTrace(commitShiftId)}
            >
              Cycle trace
            </Button>
          )}
          {commitAgentId && (
            <Button
              type="button"
              emphasis="quiet"
              tone="danger"
              size="compact"
              onClick={() =>
                onRequestRollback({
                  agentId: commitAgentId,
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
  );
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
  return (
    <section className="sd-repo-reader" aria-label="Repository content viewer">
      {tab === "files" ? (
        <FileViewerPane
          selectedPath={selectedPath}
          loadingFile={loadingFile}
          fileContent={fileContent}
          fileLatestCommit={fileLatestCommit}
          latestRepoCommitSha={latestRepoCommitSha}
          onOpenShiftTrace={onOpenShiftTrace}
          onRequestRollback={onRequestRollback}
        />
      ) : tab === "branches" ? (
        <BranchViewerPane selectedBranch={selectedBranch} branchDiff={branchDiff} />
      ) : (
        <CommitViewerPane
          selectedCommit={selectedCommit}
          commitDiff={commitDiff}
          onOpenShiftTrace={onOpenShiftTrace}
          onRequestRollback={onRequestRollback}
        />
      )}
    </section>
  );
}
