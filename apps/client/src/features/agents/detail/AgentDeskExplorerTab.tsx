import { useEffect, useMemo, useState } from "react";
import {
  Badge,
  Button,
  Card,
  EmptyResult,
  Inline,
  Result,
  Skeleton,
  Stack,
  Text,
} from "@openboa/yogurt";
import type {
  AgentDeskCommitItem,
  AgentDeskProjection,
} from "../../../api/types";
import { useProjection } from "../../../api/useProjection";
import {
  ControlledInlineConfirm,
  type InlineConfirmDecision,
} from "../../../components/ControlledInlineConfirm";
import { newCommandId } from "../../../lib/format";
import { useControlPlane, useOutbox } from "../../../state/store";

function kindBadgeLabel(kind: string): string {
  switch (kind) {
    case "memory_index":
      return "Index";
    case "memory":
      return "Memory";
    case "episode":
      return "Daily Log";
    case "instruction":
      return "Harness";
    case "skill":
      return "Skill";
    default:
      return kind;
  }
}

export function AgentDeskExplorerTab({
  agentId,
  agentDisplayName,
  eventSeq,
  shiftRunning,
  archived,
  active = true,
  onAfterRollback,
}: {
  agentId: string;
  agentDisplayName: string;
  eventSeq: number;
  shiftRunning: boolean;
  archived: boolean;
  active?: boolean;
  onAfterRollback?: () => void;
}) {
  const { meta } = useControlPlane();
  const { outbox, dispatchCommand, controlsLocked, canWrite } = useOutbox();

  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [selectedCommitSha, setSelectedCommitSha] = useState<string | null>(null);
  const [rollbackTarget, setRollbackTarget] = useState<AgentDeskCommitItem | null>(null);

  const projectionPath = useMemo(() => {
    const params = new URLSearchParams();
    if (selectedPath) params.set("path", selectedPath);
    if (selectedCommitSha) params.set("commit", selectedCommitSha);
    const qs = params.toString();
    const base = `agent-desk/${encodeURIComponent(agentId)}`;
    return qs ? `${base}?${qs}` : base;
  }, [agentId, selectedPath, selectedCommitSha]);

  const { data, loading, error, refetch } =
    useProjection<AgentDeskProjection>(projectionPath, { enabled: active });

  useEffect(() => {
    if (error && (selectedPath !== null || selectedCommitSha !== null)) {
      setSelectedPath(null);
      setSelectedCommitSha(null);
    }
  }, [error, selectedPath, selectedCommitSha]);

  const rollbackDecision = useMemo<InlineConfirmDecision | null>(() => {
    if (!rollbackTarget) return null;
    const canExecute =
      canWrite && !controlsLocked && !shiftRunning && !archived && Boolean(meta?.company_id);
    return {
      id: rollbackTarget.sha,
      revision: String(data?.event_seq ?? eventSeq),
      title: `Roll back ${agentDisplayName}'s curated memory to ${rollbackTarget.short_sha}?`,
      consequence:
        "Restores MEMORY.md and company-scoped memory/{topics,tasks,procedures}/ to this Git commit, records a rollback commit, and rebuilds FTS5 search.",
      confirmLabel: "Confirm Git Rollback",
      destructive: true,
      available: canExecute,
      unavailableNotice: shiftRunning
        ? "Cannot roll back Desk memory while an employee shift is actively running."
        : archived
          ? "Archived employee desks cannot be rolled back."
          : undefined,
      whatChanges: [
        { label: "Employee", value: agentDisplayName },
        { label: "Target Commit", value: `${rollbackTarget.short_sha} (${rollbackTarget.subject})` },
      ],
      whatStaysUntouched: [
        { label: "Daily Logs", value: "Append-only daily episodic logs stay untouched" },
        { label: "Restricted Notes", value: "Members-only channel notes are preserved" },
      ],
      technicalDetails: [
        { label: "Command", value: "desk.rollback_memory" },
        { label: "Agent ID", value: agentId },
        { label: "Git Commit", value: rollbackTarget.sha },
      ],
      requireReason: true,
      reasonPlaceholder: "Reason for rolling back Desk memory to this commit...",
    };
  }, [
    agentDisplayName,
    agentId,
    archived,
    canWrite,
    controlsLocked,
    data?.event_seq,
    eventSeq,
    meta?.company_id,
    rollbackTarget,
    shiftRunning,
  ]);

  if (loading && !data) {
    return <Skeleton label="Loading employee Desk files and Git history" lines={6} />;
  }

  if (error && !data) {
    return (
      <Result
        title="Desk Explorer unavailable"
        action={
          <Button emphasis="soft" shape="pill" onClick={refetch}>
            Retry
          </Button>
        }
      >
        {error}
      </Result>
    );
  }

  const files = data?.files ?? [];
  const activeFile = data?.selected_file ?? null;
  const commits = data?.commits ?? [];
  const activeDiff = data?.selected_commit ?? null;

  return (
    <Stack gap={12}>
      <Card
        variant="raised"
        density="compact"
        title="Desk Files"
        description="Read-only view of MEMORY.md, company-scoped memory notes, AGENTS.md, and skills. Restricted channel notes and .harness/.git internals are never exposed."
        headerAction={
          <Badge tone="neutral" variant="soft" dot={false}>
            {files.length} {files.length === 1 ? "file" : "files"}
          </Badge>
        }
      >
        {files.length === 0 ? (
          <EmptyResult empty="No Desk files yet. Files appear once the employee Desk is projected or memory notes are saved." />
        ) : (
          <Stack gap={12}>
            <Inline gap={6} wrap>
              {files.map((file) => {
                const isSelected = activeFile?.path === file.path;
                return (
                  <Button
                    key={file.path}
                    emphasis={isSelected ? "filled" : "soft"}
                    size="compact"
                    shape="pill"
                    onClick={() => setSelectedPath(file.path)}
                  >
                    {file.path}
                  </Button>
                );
              })}
            </Inline>

            {activeFile ? (
              <Stack gap={6}>
                <Inline justify="between" align="center" gap={8} wrap>
                  <Inline gap={6} align="center" wrap>
                    <Text className="sd-mono">{activeFile.path}</Text>
                    <Badge tone="neutral" variant="soft" dot={false}>
                      {kindBadgeLabel(activeFile.kind)}
                    </Badge>
                  </Inline>
                  <Text variant="meta" className="sd-tabular">
                    {activeFile.line_count} lines · {activeFile.bytes} bytes
                    {activeFile.truncated ? " · truncated" : ""}
                  </Text>
                </Inline>
                {activeFile.content.trim().length > 0 ? (
                  <Text as="p" className="sd-mono sd-agent-pre">
                    {activeFile.content}
                  </Text>
                ) : (
                  <Text variant="help">(empty file)</Text>
                )}
              </Stack>
            ) : null}
          </Stack>
        )}
      </Card>

      <Card
        variant="raised"
        density="compact"
        title="Desk Git History"
        description="Every shift, memory write, Dream consolidation, and rollback is versioned automatically in the employee's private Git repository."
        headerAction={
          <Badge tone="neutral" variant="soft" dot={false}>
            {commits.length} {commits.length === 1 ? "commit" : "commits"}
          </Badge>
        }
      >
        {commits.length === 0 ? (
          <EmptyResult empty="No Desk commits yet. Commits are recorded automatically when the employee updates memory or completes a shift." />
        ) : (
          <Stack gap={8}>
            {commits.map((commit) => {
              const isInspecting = selectedCommitSha === commit.sha;
              const isRollingBack = rollbackTarget?.sha === commit.sha;
              return (
                <Card key={commit.sha} variant="outlined" density="compact">
                  <Stack gap={8}>
                    <Inline justify="between" align="center" gap={8} wrap>
                      <Stack gap={2}>
                        <Inline gap={6} align="center" wrap>
                          <Badge tone="brand" variant="soft" dot={false}>
                            {commit.short_sha}
                          </Badge>
                          <Text>{commit.subject}</Text>
                          {commit.refs.map((ref) => (
                            <Badge key={ref} tone="neutral" variant="soft" dot={false}>
                              {ref}
                            </Badge>
                          ))}
                        </Inline>
                        <Text variant="help" className="sd-mono">
                          {commit.author_name} &lt;{commit.author_email}&gt; · {commit.committed_at}
                        </Text>
                      </Stack>
                      <Inline gap={6} align="center" wrap>
                        <Button
                          emphasis={isInspecting ? "filled" : "soft"}
                          size="compact"
                          shape="pill"
                          onClick={() =>
                            setSelectedCommitSha((prev) =>
                              prev === commit.sha ? null : commit.sha
                            )
                          }
                        >
                          {isInspecting ? "Hide Diff" : "View Diff"}
                        </Button>
                        {canWrite && !archived ? (
                          <Button
                            emphasis="soft"
                            size="compact"
                            shape="pill"
                            disabled={controlsLocked || shiftRunning}
                            onClick={() =>
                              setRollbackTarget((prev) =>
                                prev?.sha === commit.sha ? null : commit
                              )
                            }
                          >
                            {isRollingBack ? "Cancel Rollback" : "Roll Back Here"}
                          </Button>
                        ) : null}
                      </Inline>
                    </Inline>

                    {isInspecting && activeDiff && activeDiff.sha === commit.sha ? (
                      <Stack gap={6}>
                        <Text variant="meta">
                          Changed files:{" "}
                          {activeDiff.changed_files.length > 0
                            ? activeDiff.changed_files.join(", ")
                            : "(none visible in company scope)"}
                        </Text>
                        {activeDiff.diff.trim().length > 0 ? (
                          <Text as="p" className="sd-mono sd-agent-pre">
                            {activeDiff.diff}
                          </Text>
                        ) : (
                          <Text variant="help">No visible diff in company scope.</Text>
                        )}
                      </Stack>
                    ) : null}

                    {isRollingBack && rollbackDecision ? (
                      <ControlledInlineConfirm
                        key={commit.sha}
                        open
                        decision={rollbackDecision}
                        pending={outbox.lifecycle === "submitting"}
                        onCancel={() => setRollbackTarget(null)}
                        onConfirm={async ({ id, reason }) => {
                          if (!meta?.company_id) return;
                          const lifecycle = await dispatchCommand({
                            company_id: meta.company_id,
                            command_id: newCommandId("desk-rb-git"),
                            command_type: "desk.rollback_memory",
                            contract_version: "1",
                            preconditions: {},
                            payload: {
                              agent_id: agentId,
                              version_id: id,
                              reason,
                            },
                            label: `Roll back ${agentDisplayName} memory to ${commit.short_sha}`,
                            sent_ns: Date.now() * 1_000_000,
                          });
                          if (
                            lifecycle === "applied" ||
                            lifecycle === "accepted" ||
                            lifecycle === "unknown"
                          ) {
                            const hadSelection =
                              selectedPath !== null || selectedCommitSha !== null;
                            setRollbackTarget(null);
                            setSelectedPath(null);
                            setSelectedCommitSha(null);
                            if (!hadSelection) {
                              refetch();
                            }
                            onAfterRollback?.();
                          }
                        }}
                      />
                    ) : null}
                  </Stack>
                </Card>
              );
            })}
          </Stack>
        )}
      </Card>
    </Stack>
  );
}
