import { EmptyResult, Icon } from "@openboa/yogurt";
import type { RepoFileContent, RepoFileEntry } from "../../api/types";
import { MarkdownRenderer } from "../../ui/MarkdownRenderer";

export interface EmployeeFilesTabProps {
  agentId: string;
  allAgentFiles: RepoFileEntry[];
  visibleAgentFiles: RepoFileEntry[];
  showHidden: boolean;
  onToggleHidden: () => void;
  selectedFile: RepoFileContent | null;
  loadingFile: boolean;
  rawMarkdown: boolean;
  onToggleRaw: () => void;
  onSelectFile: (path: string) => void;
  onOpenRepoFile: (path: string) => void;
}

/**
 * Borderless Z-axis desk file browser: carved -Z list beside raised +Z reader.
 */
export function EmployeeFilesTab({
  agentId,
  allAgentFiles,
  visibleAgentFiles,
  showHidden,
  onToggleHidden,
  selectedFile,
  loadingFile,
  rawMarkdown,
  onToggleRaw,
  onSelectFile,
  onOpenRepoFile,
}: EmployeeFilesTabProps) {
  return (
    <div style={{ display: "grid", gridTemplateColumns: "212px minmax(0, 1fr)", gap: 8 }}>
      <div
        style={{
          borderRadius: "var(--yg-radius-panel)",
          background: "var(--yg-z-recessed)",
          padding: 8,
          display: "flex",
          flexDirection: "column",
          gap: 2,
        }}
      >
        {visibleAgentFiles.map((f) => {
          const short = f.path.replace(`agents/${agentId}/`, "");
          return (
            <button
              key={f.path}
              type="button"
              className="sd-tree-row"
              data-active={selectedFile?.path === f.path ? "true" : "false"}
              onClick={() => onSelectFile(f.path)}
            >
              <Icon name="folder" />
              <span className="sd-tree-name">{short}</span>
            </button>
          );
        })}
        {allAgentFiles.length > visibleAgentFiles.length && (
          <button
            type="button"
            className="sd-link-btn"
            style={{ marginBlockStart: 6, paddingInline: 8 }}
            onClick={onToggleHidden}
          >
            {showHidden
              ? "Hide .gitkeep"
              : `Show hidden (${allAgentFiles.length - visibleAgentFiles.length})`}
          </button>
        )}
      </div>

      <div className="sd-card-block" style={{ minWidth: 0 }}>
        {loadingFile ? (
          <span className="sd-muted-small">Loading file…</span>
        ) : selectedFile ? (
          <>
            <div className="sd-section-head">
              <span className="sd-mono sd-muted-small">{selectedFile.path}</span>
              <div className="sd-section-actions">
                <button type="button" className="sd-mini-btn" onClick={onToggleRaw}>
                  {rawMarkdown ? "Rendered" : "Raw"}
                </button>
                <button
                  type="button"
                  className="sd-link-btn"
                  onClick={() => onOpenRepoFile(selectedFile.path)}
                >
                  Open in Repository
                </button>
              </div>
            </div>
            {rawMarkdown ? (
              <div className="sd-code-card">
                <pre className="sd-code-pre">{selectedFile.content}</pre>
              </div>
            ) : (
              <MarkdownRenderer content={selectedFile.content} />
            )}
          </>
        ) : (
          <EmptyResult empty="Select a desk file to inspect." />
        )}
      </div>
    </div>
  );
}
