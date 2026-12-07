import { Button, CodeBlock, EmptyResult, Icon, List, ListRow } from "@openboa/yogurt";
import { MarkdownView } from "@openboa/yogurt/agent-kit";
import type { RepoFileContent, RepoFileEntry } from "../../api/types";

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
          gap: 4,
        }}
      >
        <List label="Employee desk files">
          {visibleAgentFiles.map((f) => {
            const short = f.path.replace(`agents/${agentId}/`, "");
            return (
              <ListRow
                key={f.path}
                title={short}
                leading={<Icon name="file" size={14} />}
                current={selectedFile?.path === f.path}
                onActivate={() => onSelectFile(f.path)}
              />
            );
          })}
        </List>
        {allAgentFiles.length > visibleAgentFiles.length && (
          <Button
            type="button"
            emphasis="quiet"
            size="compact"
            style={{ marginBlockStart: 4, alignSelf: "flex-start" }}
            onClick={onToggleHidden}
          >
            {showHidden
              ? "Hide .gitkeep"
              : `Show hidden (${allAgentFiles.length - visibleAgentFiles.length})`}
          </Button>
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
                <Button type="button" emphasis="quiet" size="compact" onClick={onToggleRaw}>
                  {rawMarkdown ? "Rendered" : "Raw"}
                </Button>
                <Button
                  type="button"
                  emphasis="quiet"
                  size="compact"
                  onClick={() => onOpenRepoFile(selectedFile.path)}
                >
                  Open in Repository
                </Button>
              </div>
            </div>
            {rawMarkdown ? (
              <CodeBlock code={selectedFile.content} language="markdown" />
            ) : (
              <MarkdownView content={selectedFile.content} />
            )}
          </>
        ) : (
          <EmptyResult empty="Select a desk file to inspect." />
        )}
      </div>
    </div>
  );
}
