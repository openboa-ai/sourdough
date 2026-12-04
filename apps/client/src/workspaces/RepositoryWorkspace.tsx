import { useCallback, useEffect, useRef, useState } from "react";
import {
  Badge,
  Button,
  CodeBlock,
  EmptyResult,
  Heading,
  Inline,
  List,
  ListRow,
  SegmentedControl,
  Select,
  Stack,
  Text,
  TextField,
} from "@openboa/yogurt";
import type { RepoCommitItem, RepoFileContent } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { useCompany } from "../state/companyStore";
import { formatNsDateTime, humanActorName } from "../state/format";

export function RepositoryWorkspace() {
  const { client, data, inspectedRepoPath, clearInspectedRepoPath, refreshAll, pushToast } =
    useCompany();

  const [mode, setMode] = useState<"files" | "commits">("files");
  const [selectedFile, setSelectedFile] = useState<RepoFileContent | null>(null);
  const [loadingFile, setLoadingFile] = useState(false);
  const initializedDefaultRef = useRef(false);
  const fileReqSeqRef = useRef(0);

  const [selectedCommit, setSelectedCommit] = useState<RepoCommitItem | null>(null);
  const [selectedDiff, setSelectedDiff] = useState<string | null>(null);
  const [loadingDiff, setLoadingDiff] = useState(false);

  // Scoped restore state
  const [restoreOpen, setRestoreOpen] = useState(false);
  const [restoreAgentId, setRestoreAgentId] = useState("ceo");
  const [restoreSha, setRestoreSha] = useState("");
  const [restoreReason, setRestoreReason] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);

  const files = data.repoFiles.filter((f) => f.kind === "file");

  const handleOpenFile = useCallback(
    async (path: string) => {
      if (!client) return;
      const seq = ++fileReqSeqRef.current;
      setMode("files");
      setSelectedCommit(null);
      setSelectedDiff(null);
      setLoadingFile(true);
      try {
        const res = await client.readRepoFile(path, "main");
        if (fileReqSeqRef.current !== seq) return;
        setSelectedFile(res);
      } catch (err) {
        if (fileReqSeqRef.current !== seq) return;
        pushToast(err instanceof Error ? err.message : "Could not read file.");
      } finally {
        if (fileReqSeqRef.current === seq) {
          setLoadingFile(false);
        }
      }
    },
    [client, pushToast],
  );

  // Consume deep-linked file path once so subsequent file picks are never overridden
  useEffect(() => {
    if (!inspectedRepoPath) return;
    const targetPath = inspectedRepoPath;
    initializedDefaultRef.current = true;
    clearInspectedRepoPath();
    void handleOpenFile(targetPath);
  }, [inspectedRepoPath, clearInspectedRepoPath, handleOpenFile]);

  // Initialize default CHARTER.md preview once when no deep link was requested
  useEffect(() => {
    if (initializedDefaultRef.current || inspectedRepoPath || files.length === 0) return;
    const charter = files.find((f) => f.path === "CHARTER.md") ?? files[0];
    if (charter) {
      initializedDefaultRef.current = true;
      void handleOpenFile(charter.path);
    }
  }, [files, inspectedRepoPath, handleOpenFile]);

  const handleViewDiff = async (commit: RepoCommitItem, idx: number) => {
    if (!client) return;
    setSelectedCommit(commit);
    const prev = data.repoCommits[idx + 1];
    if (!prev) {
      setSelectedDiff(`Initial company commit (${commit.sha.slice(0, 8)}): ${commit.subject}`);
      return;
    }
    setLoadingDiff(true);
    try {
      const res = await client.diffRepo(prev.sha, commit.sha);
      setSelectedDiff(res.diff || "(empty diff)");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not load commit diff.");
    } finally {
      setLoadingDiff(false);
    }
  };

  const handleConfirmRestore = async () => {
    if (!client || !restoreAgentId || !restoreSha.trim()) return;
    try {
      const res = await client.rollbackAgentRepo(
        restoreAgentId,
        restoreSha.trim(),
        restoreReason.trim() || "Board scoped workspace restore",
      );
      pushToast(
        `Restored ${humanActorName(restoreAgentId, data.agents)} workspace (${res.commit_sha.slice(0, 8)}).`,
      );
      setRestoreOpen(false);
      setRestoreReason("");
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not restore employee workspace.");
    }
  };

  return (
    <div className="sd-full-split">
      <aside className="sd-full-split-list" aria-label="Repository browser">
        <Stack gap={12}>
          <SegmentedControl
            label="Repository view"
            value={mode}
            onValueChange={(v) => setMode(v as "files" | "commits")}
            options={[
              { id: "files", label: `Files (${files.length})` },
              { id: "commits", label: `History (${data.repoCommits.length})` },
            ]}
          />

          {mode === "files" ? (
            files.length === 0 ? (
              <EmptyResult empty="No files in /repo yet." />
            ) : (
              <List label="Repository files" divided>
                {files.map((f) => (
                  <ListRow
                    key={f.path}
                    title={f.path}
                    description={`${f.size_bytes.toLocaleString()} bytes`}
                    current={selectedFile?.path === f.path}
                    onActivate={() => void handleOpenFile(f.path)}
                  />
                ))}
              </List>
            )
          ) : data.repoCommits.length === 0 ? (
            <EmptyResult empty="No commits recorded yet." />
          ) : (
            <List label="Commit history" divided>
              {data.repoCommits.map((c, idx) => (
                <ListRow
                  key={c.sha}
                  title={c.subject}
                  description={`${c.sha.slice(0, 8)} · ${formatNsDateTime(c.timestamp_ns)}`}
                  current={selectedCommit?.sha === c.sha}
                  onActivate={() => void handleViewDiff(c, idx)}
                />
              ))}
            </List>
          )}
        </Stack>
      </aside>

      <section className="sd-full-split-detail" aria-label="Repository viewer">
        <Stack gap={16}>
          <Inline justify="between" align="center" gap={12} wrap>
            <Stack gap={2}>
              <Heading level={3}>
                {mode === "commits" && selectedCommit
                  ? selectedCommit.subject
                  : selectedFile?.path ?? "Company Repository"}
              </Heading>
              <Text variant="help">
                {mode === "commits" && selectedCommit
                  ? `${selectedCommit.sha.slice(0, 8)} · ${selectedCommit.author_name} · ${formatNsDateTime(selectedCommit.timestamp_ns)}`
                  : selectedFile
                    ? `${selectedFile.size_bytes.toLocaleString()} bytes on ${selectedFile.ref}${selectedFile.truncated ? " · truncated at 256 KiB" : ""}`
                    : "Published company charter, documents, and employee workspaces."}
              </Text>
            </Stack>
            <Inline gap={8}>
              {selectedCommit && (
                <Button
                  size="compact"
                  emphasis="soft"
                  onClick={() => {
                    setRestoreSha(selectedCommit.sha);
                    setRestoreOpen(true);
                  }}
                >
                  Restore employee to this commit
                </Button>
              )}
              {!selectedCommit && (
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() => setRestoreOpen((prev) => !prev)}
                >
                  {restoreOpen ? "Hide restore" : "Restore employee workspace"}
                </Button>
              )}
            </Inline>
          </Inline>

          {restoreOpen && (
            <div className="sd-decision-panel">
              <Inline justify="between" align="center">
                <Text className="sd-label">Scoped Employee Workspace Restore</Text>
                <Badge tone="warning" dot={false}>
                  Audited
                </Badge>
              </Inline>
              <Text variant="help">
                Restores only the selected employee&apos;s published files to a prior commit without touching company charter or ledger records.
              </Text>
              <div className="sd-grid-two">
                <Select
                  label="Employee workspace"
                  value={restoreAgentId}
                  onValueChange={setRestoreAgentId}
                  options={data.agents.map((ag) => ({
                    id: ag.agent_id,
                    label: ag.display_name,
                  }))}
                />
                <TextField
                  label="Target commit SHA"
                  placeholder="Select from History or paste SHA"
                  value={restoreSha}
                  onChange={(e) => setRestoreSha(e.target.value)}
                />
              </div>
              <TextField
                label="Audit reason"
                placeholder="Why are we restoring this employee workspace?"
                value={restoreReason}
                onChange={(e) => setRestoreReason(e.target.value)}
              />
              <Inline justify="end" gap={8}>
                <Button size="compact" emphasis="quiet" onClick={() => setRestoreOpen(false)}>
                  Cancel
                </Button>
                <Button
                  size="compact"
                  emphasis="filled"
                  tone="danger"
                  disabled={!restoreSha.trim()}
                  onClick={() => setConfirmOpen(true)}
                >
                  Review restore
                </Button>
              </Inline>
            </div>
          )}

          {mode === "commits" ? (
            loadingDiff ? (
              <Text variant="help">Computing commit diff...</Text>
            ) : selectedDiff ? (
              <CodeBlock code={selectedDiff} language="diff" />
            ) : (
              <EmptyResult empty="Choose a commit on the left to inspect its diff." />
            )
          ) : loadingFile ? (
            <Text variant="help">Loading file...</Text>
          ) : selectedFile ? (
            <CodeBlock
              code={selectedFile.content}
              language={selectedFile.path.endsWith(".json") ? "json" : "markdown"}
            />
          ) : (
            <EmptyResult empty="Choose a file on the left to read." />
          )}
        </Stack>
      </section>

      <ConsequenceConfirmDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={`Restore ${humanActorName(restoreAgentId, data.agents)} workspace?`}
        whatChanges={`Reverts files under /repo/agents/${restoreAgentId}/ to commit ${restoreSha.slice(0, 8)} and records an audit entry.`}
        whatStaysUntouched="CHARTER.md, shared company files, Finance ledger books, and all other employees remain completely untouched."
        technicalDetails={[
          { label: "Target path", value: `agents/${restoreAgentId}/` },
          { label: "Commit SHA", value: restoreSha.trim() },
        ]}
        confirmLabel="Restore workspace"
        tone="danger"
        onConfirm={handleConfirmRestore}
      />
    </div>
  );
}
