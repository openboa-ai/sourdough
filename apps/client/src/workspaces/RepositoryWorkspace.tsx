import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
  Surface,
  Text,
  TextField,
} from "@openboa/yogurt";
import type { RepoBranchItem, RepoCommitItem, RepoFileContent } from "../api/types";
import { ConsequenceConfirmDialog } from "../components/ConsequenceConfirmDialog";
import { MarkdownView } from "../components/MarkdownView";
import { useCompany } from "../state/companyStore";
import { agentDisplayName, formatNsDateTime, humanActorName } from "../state/format";

type RepoTab = "files" | "branches" | "commits";

export function RepositoryWorkspace() {
  const {
    client,
    data,
    inspectedRepoPath,
    clearInspectedRepoPath,
    openShiftTrace,
    refreshAll,
    pushToast,
  } = useCompany();

  const [mode, setMode] = useState<RepoTab>("files");
  const [selectedFile, setSelectedFile] = useState<RepoFileContent | null>(null);
  const [rawMarkdown, setRawMarkdown] = useState(false);
  const [loadingFile, setLoadingFile] = useState(false);
  const initializedDefaultRef = useRef(false);
  const fileReqSeqRef = useRef(0);

  const [selectedBranch, setSelectedBranch] = useState<RepoBranchItem | null>(null);
  const [branchDiff, setBranchDiff] = useState<string | null>(null);
  const [loadingBranchDiff, setLoadingBranchDiff] = useState(false);

  const [selectedCommit, setSelectedCommit] = useState<RepoCommitItem | null>(null);
  const [selectedDiff, setSelectedDiff] = useState<string | null>(null);
  const [loadingDiff, setLoadingDiff] = useState(false);

  // Scoped restore state (ONLY enabled on employee-scoped paths or commits)
  const [restoreOpen, setRestoreOpen] = useState(false);
  const [restoreAgentId, setRestoreAgentId] = useState("ceo");
  const [restoreSha, setRestoreSha] = useState("");
  const [restoreReason, setRestoreReason] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);

  const files = useMemo(
    () => data.repoFiles.filter((f) => f.kind === "file"),
    [data.repoFiles],
  );
  const companyFiles = useMemo(
    () => files.filter((f) => !f.path.startsWith("agents/")),
    [files],
  );
  const employeeFilesByAgent = useMemo(() => {
    const groups = new Map<string, typeof files>();
    for (const f of files) {
      if (!f.path.startsWith("agents/")) continue;
      const aid = f.path.split("/")[1] || "unknown";
      const list = groups.get(aid) ?? [];
      list.push(f);
      groups.set(aid, list);
    }
    return Array.from(groups.entries()).sort((a, b) => a[0].localeCompare(b[0]));
  }, [files]);

  const scopedFileAgentId = useMemo(() => {
    if (!selectedFile?.path.startsWith("agents/")) return null;
    return selectedFile.path.split("/")[1] ?? null;
  }, [selectedFile]);

  const handleOpenFile = useCallback(
    async (path: string) => {
      if (!client) return;
      const seq = ++fileReqSeqRef.current;
      setMode("files");
      setSelectedCommit(null);
      setSelectedBranch(null);
      setSelectedDiff(null);
      setRestoreOpen(false);
      setLoadingFile(true);
      try {
        const res = await client.readRepoFile(path, "main");
        if (fileReqSeqRef.current !== seq) return;
        setSelectedFile(res);
        setRawMarkdown(!res.path.endsWith(".md"));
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

  useEffect(() => {
    if (!inspectedRepoPath) return;
    const targetPath = inspectedRepoPath;
    initializedDefaultRef.current = true;
    clearInspectedRepoPath();
    void handleOpenFile(targetPath);
  }, [inspectedRepoPath, clearInspectedRepoPath, handleOpenFile]);

  useEffect(() => {
    if (initializedDefaultRef.current || inspectedRepoPath || files.length === 0) return;
    const charter = files.find((f) => f.path === "CHARTER.md") ?? files[0];
    if (charter) {
      initializedDefaultRef.current = true;
      void handleOpenFile(charter.path);
    }
  }, [files, inspectedRepoPath, handleOpenFile]);

  const handleInspectBranch = async (branch: RepoBranchItem) => {
    if (!client) return;
    setSelectedBranch(branch);
    setLoadingBranchDiff(true);
    try {
      const res = await client.diffRepo("main", branch.name);
      setBranchDiff(res.diff || "(no changes relative to main)");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not load branch diff.");
      setBranchDiff(null);
    } finally {
      setLoadingBranchDiff(false);
    }
  };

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

  const canShowScopedRestore = Boolean(
    (mode === "commits" && selectedCommit) || (mode === "files" && scopedFileAgentId),
  );

  return (
    <div className="sd-full-split">
      <aside className="sd-full-split-list" aria-label="Repository browser">
        <Stack gap={12}>
          <SegmentedControl
            label="Repository view"
            value={mode}
            onValueChange={(v) => setMode(v as RepoTab)}
            options={[
              { id: "files", label: `Files (${files.length})` },
              { id: "branches", label: `Branches (${data.repoBranches.length})` },
              { id: "commits", label: `History (${data.repoCommits.length})` },
            ]}
          />

          {mode === "files" && (
            files.length === 0 ? (
              <EmptyResult empty="No files in /repo yet." />
            ) : (
              <Stack gap={16}>
                {companyFiles.length > 0 && (
                  <Stack gap={6}>
                    <span className="sd-kicker">Company ({companyFiles.length})</span>
                    <List label="Company repository files" divided>
                      {companyFiles.map((f) => (
                        <ListRow
                          key={f.path}
                          title={f.path}
                          description={`${f.size_bytes.toLocaleString()} bytes`}
                          current={selectedFile?.path === f.path}
                          onActivate={() => void handleOpenFile(f.path)}
                        />
                      ))}
                    </List>
                  </Stack>
                )}

                {employeeFilesByAgent.map(([aid, list]) => (
                  <Stack key={aid} gap={6}>
                    <span className="sd-kicker">
                      {humanActorName(aid, data.agents)} ({list.length})
                    </span>
                    <List label={`${aid} workspace files`} divided>
                      {list.map((f) => (
                        <ListRow
                          key={f.path}
                          title={f.path.replace(`agents/${aid}/`, "")}
                          description={`${f.size_bytes.toLocaleString()} bytes`}
                          current={selectedFile?.path === f.path}
                          onActivate={() => void handleOpenFile(f.path)}
                        />
                      ))}
                    </List>
                  </Stack>
                ))}
              </Stack>
            )
          )}

          {mode === "branches" && (
            data.repoBranches.length === 0 ? (
              <EmptyResult empty="No pending work, consolidation, or conflict branches." />
            ) : (
              <List label="Pending branches" divided>
                {data.repoBranches.map((br) => (
                  <ListRow
                    key={br.name}
                    title={br.name}
                    description={`${br.sha.slice(0, 7)} · ${br.subject}`}
                    current={selectedBranch?.name === br.name}
                    trailing={
                      <Badge
                        tone={
                          br.kind === "conflict"
                            ? "danger"
                            : br.kind === "consolidation"
                              ? "warning"
                              : "brand"
                        }
                        dot={false}
                      >
                        {br.kind}
                      </Badge>
                    }
                    onActivate={() => void handleInspectBranch(br)}
                  />
                ))}
              </List>
            )
          )}

          {mode === "commits" && (
            data.repoCommits.length === 0 ? (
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
            )
          )}
        </Stack>
      </aside>

      <section className="sd-full-split-detail" aria-label="Repository viewer">
        <Stack gap={16}>
          <Inline justify="between" align="center" gap={12} wrap>
            <Stack gap={2}>
              <Heading level={3}>
                {mode === "commits"
                  ? selectedCommit?.subject ?? "Commit History"
                  : mode === "branches"
                    ? selectedBranch?.name ?? "Pending Branches"
                    : selectedFile?.path ?? "Company Repository"}
              </Heading>
              <Text variant="help">
                {mode === "commits"
                  ? selectedCommit
                    ? `${selectedCommit.sha.slice(0, 8)} · ${selectedCommit.author_name} · ${formatNsDateTime(selectedCommit.timestamp_ns)}`
                    : "Select a commit on the left to inspect its diff and execution cycle."
                  : mode === "branches"
                    ? selectedBranch
                      ? `${selectedBranch.sha.slice(0, 8)} · ${selectedBranch.subject}`
                      : "Select a work, consolidation, or conflict branch to compare changes against main."
                    : selectedFile
                      ? `${selectedFile.size_bytes.toLocaleString()} bytes on ${selectedFile.ref}${selectedFile.truncated ? " · truncated at 256 KiB" : ""}`
                      : "Published company charter, documents, pending branches, and employee workspaces."}
              </Text>
            </Stack>

            <Inline gap={8} align="center">
              {mode === "files" && selectedFile?.path.endsWith(".md") && (
                <SegmentedControl
                  label="Markdown view mode"
                  value={rawMarkdown ? "raw" : "rendered"}
                  onValueChange={(v) => setRawMarkdown(v === "raw")}
                  options={[
                    { id: "rendered", label: "Rendered" },
                    { id: "raw", label: "Raw" },
                  ]}
                />
              )}
              {mode === "commits" && selectedCommit?.shift_id && (
                <Button
                  size="compact"
                  emphasis="soft"
                  onClick={() =>
                    openShiftTrace(selectedCommit.shift_id!, selectedCommit.agent_id ?? undefined)
                  }
                >
                  Inspect cycle trace
                </Button>
              )}
              {canShowScopedRestore && (
                <Button
                  size="compact"
                  emphasis="soft"
                  onClick={() => {
                    if (selectedCommit) {
                      setRestoreSha(selectedCommit.sha);
                      if (selectedCommit.agent_id) setRestoreAgentId(selectedCommit.agent_id);
                    } else if (scopedFileAgentId) {
                      setRestoreAgentId(scopedFileAgentId);
                    }
                    setRestoreOpen((prev) => !prev);
                  }}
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
                  Audited · agents/{restoreAgentId}/ only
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
                    label: agentDisplayName(ag),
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
          ) : mode === "branches" ? (
            loadingBranchDiff ? (
              <Text variant="help">Computing diff against main...</Text>
            ) : branchDiff ? (
              <CodeBlock code={branchDiff} language="diff" />
            ) : (
              <EmptyResult empty="Choose a pending branch on the left to inspect its changes relative to main." />
            )
          ) : loadingFile ? (
            <Text variant="help">Loading file...</Text>
          ) : selectedFile ? (
            selectedFile.path.endsWith(".md") && !rawMarkdown ? (
              <Surface variant="surface" density="compact">
                <MarkdownView content={selectedFile.content} />
              </Surface>
            ) : (
              <CodeBlock
                code={selectedFile.content}
                language={selectedFile.path.endsWith(".json") ? "json" : "markdown"}
              />
            )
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
