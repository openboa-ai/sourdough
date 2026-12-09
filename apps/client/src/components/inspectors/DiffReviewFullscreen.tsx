import {
  Badge,
  Button,
  EmptyResult,
  List,
  ListRow,
  Notice,
  Progress,
  Status,
  Tabs,
  Textarea,
} from "@openboa/yogurt";
import { DiffViewer, MarkdownView, parseUnifiedDiff } from "@openboa/yogurt/agent-kit";
import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { AdminApiError, isAbortError, type SourdoughAdminClient } from "../../api/client";
import type { RepoBranchItem, WorkItem } from "../../api/types";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import { extractWorkBranch, humanActorName, summarizeDiff } from "../../state/format";
import { DIFF_REVIEW_QUERY_ROOT } from "../../state/queryKeys";
import { ConsequenceConfirmDialog } from "../ConsequenceConfirmDialog";

type DiffDisplayMode = "unified" | "split" | "rendered";
type ParsedDiffFile = ReturnType<typeof parseUnifiedDiff>[number];

interface ProposalDiffPayload {
  item: WorkItem;
  diffText: string;
  renderedMap: Record<string, string>;
}

const EMPTY_RENDERED_MAP: Readonly<Record<string, string>> = {};

function isDiffDisplayMode(value: string): value is DiffDisplayMode {
  return value === "unified" || value === "split" || value === "rendered";
}

function scopedBranchForAssignee(assigneeId: string, branch: string): string {
  const cleanAid = assigneeId.replace(/^agent:/, "");
  return `work/${cleanAid}/${branch.replace(/^work\//, "")}`;
}

function resolveInitialBranch(
  branch: string,
  assigneeId: string | null | undefined,
  repoBranches: readonly RepoBranchItem[],
): string {
  if (!assigneeId || repoBranches.length === 0) return branch;
  if (repoBranches.some((b) => b.name === branch)) return branch;
  const scoped = scopedBranchForAssignee(assigneeId, branch);
  return repoBranches.some((b) => b.name === scoped) ? scoped : branch;
}

async function fetchBranchDiff(
  client: SourdoughAdminClient,
  full: WorkItem,
  branch: string,
  repoBranches: readonly RepoBranchItem[],
  signal?: AbortSignal,
): Promise<{ resolvedBranch: string; diffText: string }> {
  const resolved = resolveInitialBranch(branch, full.assignee_id, repoBranches);
  const reqOpts = signal ? { signal } : undefined;
  try {
    const res = await client.diffRepo("main", resolved, "", reqOpts);
    return { resolvedBranch: resolved, diffText: res.diff };
  } catch (diffErr) {
    if (!full.assignee_id || resolved !== branch || isAbortError(diffErr)) {
      throw diffErr;
    }
    const scoped = scopedBranchForAssignee(full.assignee_id, branch);
    const res = await client.diffRepo("main", scoped, "", reqOpts);
    return { resolvedBranch: scoped, diffText: res.diff };
  }
}

async function fetchRenderedMarkdownMap(
  client: SourdoughAdminClient,
  diffText: string,
  ref: string,
  signal?: AbortSignal,
): Promise<Record<string, string>> {
  const mdFiles = parseUnifiedDiff(diffText)
    .filter((f) => f.status !== "deleted" && /\.(?:md|markdown)$/i.test(f.displayPath))
    .slice(0, 6);
  if (mdFiles.length === 0) return {};

  const reqOpts = signal ? { signal } : undefined;
  const entries = await Promise.all(
    mdFiles.map(async (f) => {
      try {
        const fc = await client.readRepoFile(f.displayPath, ref, reqOpts);
        return [f.displayPath, fc.content] as const;
      } catch {
        return null;
      }
    }),
  );

  const map: Record<string, string> = {};
  for (const entry of entries) {
    if (entry) map[entry[0]] = entry[1];
  }
  return map;
}

async function loadProposalDiff(
  client: SourdoughAdminClient,
  workId: string,
  repoBranches: readonly RepoBranchItem[],
  signal?: AbortSignal,
): Promise<ProposalDiffPayload> {
  const full = await client.callAction<WorkItem>(
    "work.get",
    { work_id: workId },
    signal ? { signal } : undefined,
  );
  const branch = extractWorkBranch(full);
  if (!branch) {
    return { item: full, diffText: "", renderedMap: {} };
  }
  const { resolvedBranch, diffText } = await fetchBranchDiff(
    client,
    full,
    branch,
    repoBranches,
    signal,
  );
  const renderedMap = await fetchRenderedMarkdownMap(client, diffText, resolvedBranch, signal);
  return { item: full, diffText, renderedMap };
}

function diffFileBadgeTone(
  isViewed: boolean,
  status: ParsedDiffFile["status"],
): "success" | "danger" | "neutral" {
  if (isViewed || status === "added") return "success";
  if (status === "deleted") return "danger";
  return "neutral";
}

function diffFileBadgeGlyph(isViewed: boolean, status: ParsedDiffFile["status"]): string {
  if (isViewed) return "✓";
  if (status === "added") return "A";
  if (status === "deleted") return "D";
  return "M";
}

function DiffChangedFilesSidebar({
  parsedFiles,
  stats,
  loading,
  activeFilePath,
  viewedFiles,
  onSelectFile,
}: {
  parsedFiles: readonly ParsedDiffFile[];
  stats: ReturnType<typeof summarizeDiff>;
  loading: boolean;
  activeFilePath: string | null;
  viewedFiles: ReadonlySet<string>;
  onSelectFile: (path: string) => void;
}) {
  return (
    <aside className="sd-diff-tree-col" aria-label="Changed files">
      <div className="sd-diff-tree-head">
        <span>Changed files ({parsedFiles.length})</span>
        <span className="sd-diff-stat sd-tabular">
          <span className="sd-diff-stat-add">+{stats.added}</span>
          <span className="sd-diff-stat-del">−{stats.removed}</span>
        </span>
      </div>
      <div className="sd-diff-tree-list">
        {parsedFiles.length === 0 ? (
          <span className="sd-muted-small sd-p-10">
            {loading ? "Loading files…" : "No file changes"}
          </span>
        ) : (
          <List label="Changed files list">
            {parsedFiles.map((file) => {
              const isViewed = viewedFiles.has(file.displayPath);
              return (
                <ListRow
                  key={file.id}
                  title={file.displayPath}
                  current={activeFilePath === file.displayPath}
                  leading={
                    <Badge tone={diffFileBadgeTone(isViewed, file.status)} dot={false}>
                      {diffFileBadgeGlyph(isViewed, file.status)}
                    </Badge>
                  }
                  trailing={
                    <span className="sd-diff-stat sd-tabular">
                      {file.added > 0 && <span className="sd-diff-stat-add">+{file.added}</span>}
                      {file.removed > 0 && (
                        <span className="sd-diff-stat-del">−{file.removed}</span>
                      )}
                    </span>
                  }
                  onActivate={() => onSelectFile(file.displayPath)}
                />
              );
            })}
          </List>
        )}
      </div>
    </aside>
  );
}

function DiffStageHeader({
  workId,
  item,
  branchName,
  ownerName,
  stats,
  loading,
  busy,
  onDiscussCeo,
  onToggleFeedback,
  onOpenApprove,
}: {
  workId: string;
  item: WorkItem | null;
  branchName: string | null;
  ownerName: string;
  stats: ReturnType<typeof summarizeDiff>;
  loading: boolean;
  busy: boolean;
  onDiscussCeo: (title: string) => void;
  onToggleFeedback: () => void;
  onOpenApprove: () => void;
}) {
  const fileLabel = stats.fileCount === 1 ? "" : "s";
  return (
    <div className="sd-stack-10 sd-pb-16">
      <div className="sd-between-start sd-gap-16 sd-wrap">
        <div className="sd-stack-6 sd-flex-1">
          <div className="sd-section-actions">
            <Status tone="warning">Board approval review</Status>
          </div>
          <h1 className="sd-page-headline sd-m-0">{item?.title ?? "Loading proposal…"}</h1>
        </div>

        <div className="sd-section-actions sd-shrink-0">
          <Button
            size="compact"
            emphasis="quiet"
            onClick={() => onDiscussCeo(item?.title ?? workId)}
          >
            Discuss with CEO
          </Button>
          <Button
            size="compact"
            emphasis="soft"
            disabled={!item || busy}
            onClick={onToggleFeedback}
          >
            Request changes
          </Button>
          <Button
            size="compact"
            emphasis="filled"
            tone="brand"
            disabled={!item || loading || busy}
            onClick={onOpenApprove}
          >
            {branchName ? "Merge & Approve" : "Approve"}
          </Button>
        </div>
      </div>

      <div className="sd-section-actions sd-gap-10 sd-wrap">
        {branchName && (
          <Badge tone="neutral" dot={false}>
            {branchName}
          </Badge>
        )}
        <span className="sd-muted-small sd-tabular">
          Proposed by {ownerName}
          {item?.version ? ` · v${item.version}` : ""}
          {stats.fileCount > 0
            ? ` · ${stats.fileCount} file${fileLabel}, +${stats.added} / −${stats.removed} lines`
            : ""}
        </span>
      </div>
    </div>
  );
}

function DiffContentRegion({
  loading,
  diffText,
  mode,
  parsedFiles,
  renderedMap,
  onModeChange,
  onOpenRepoFile,
}: {
  loading: boolean;
  diffText: string | null;
  mode: DiffDisplayMode;
  parsedFiles: readonly ParsedDiffFile[];
  renderedMap: Readonly<Record<string, string>>;
  onModeChange: (next: DiffDisplayMode) => void;
  onOpenRepoFile: (path: string) => void;
}) {
  if (loading) {
    return <span className="sd-muted-small">Loading diff from repository…</span>;
  }
  if (!diffText) {
    return (
      <EmptyResult empty="This deliverable has no linked feature branch; approving marks it complete and unblocks dependents." />
    );
  }
  return (
    <section aria-label="Git diff">
      {mode === "rendered" ? (
        <div className="sd-stack-12">
          {parsedFiles.map((file) => {
            const renderedContent = renderedMap[file.displayPath];
            return (
              <div key={file.id} className="sd-card-block sd-pad-card">
                <div className="sd-section-head">
                  <span className="sd-label sd-mono">{file.displayPath}</span>
                  <Button
                    size="compact"
                    emphasis="quiet"
                    onClick={() => onOpenRepoFile(file.displayPath)}
                  >
                    Open in Repo
                  </Button>
                </div>
                {renderedContent ? (
                  <MarkdownView content={renderedContent} />
                ) : (
                  <DiffViewer diff={diffText} hideToolbar />
                )}
              </div>
            );
          })}
        </div>
      ) : (
        <DiffViewer
          diff={diffText}
          mode={mode === "split" ? "split" : "unified"}
          onModeChange={(next) => onModeChange(next)}
          hideToolbar
        />
      )}
    </section>
  );
}

function classifyApproveError(
  err: unknown,
  ownerName: string,
): { conflict?: string; toast?: string } {
  if (err instanceof AdminApiError && err.status === 409) {
    return {
      conflict:
        err.hint ??
        `Branch conflicts with main. Send this back to ${ownerName} to rebase onto main before approving.`,
    };
  }
  return { toast: err instanceof Error ? err.message : "Approval failed." };
}

function DiffProposalCards({
  item,
  dependents,
  onOpenWorkDetail,
}: {
  item: WorkItem | null;
  dependents: ReadonlyArray<{ id: string; title: string }>;
  onOpenWorkDetail: (id: string) => void;
}) {
  return (
    <>
      {(item?.description || item?.expected_outcome) && (
        <div className="sd-card-block sd-pad-card">
          <span className="sd-section-title">Proposal summary</span>
          {item?.description && <MarkdownView content={item.description} compact />}
          {item?.expected_outcome && (
            <div className="sd-mt-12 sd-pt-10">
              <span className="sd-coord-cap">EXPECTED OUTCOME</span>
              <p className="sd-m-0 sd-mt-4 sd-text-primary">{item.expected_outcome}</p>
            </div>
          )}
        </div>
      )}

      {dependents.length > 0 && (
        <div className="sd-card-block sd-pad-card">
          <span className="sd-section-title">
            Downstream impact ({dependents.length} dependent item
            {dependents.length === 1 ? "" : "s"})
          </span>
          <div className="sd-file-chip-row">
            {dependents.map((d) => (
              <Button
                key={d.id}
                size="compact"
                emphasis="soft"
                onClick={() => onOpenWorkDetail(d.id)}
              >
                {d.title}
              </Button>
            ))}
          </div>
        </div>
      )}
    </>
  );
}

function DiffToolbarRow({
  branchName,
  parsedFileCount,
  viewedCount,
  mode,
  hasMarkdownChanges,
  onModeChange,
}: {
  branchName: string | null;
  parsedFileCount: number;
  viewedCount: number;
  mode: DiffDisplayMode;
  hasMarkdownChanges: boolean;
  onModeChange: (next: DiffDisplayMode) => void;
}) {
  return (
    <div className="sd-section-head sd-mb-0 sd-wrap sd-gap-12">
      <div className="sd-row-14 sd-wrap">
        <span className="sd-section-title">
          {branchName ? `Git diff · main .. ${branchName}` : "Linked repository diff"}
        </span>
        {parsedFileCount > 0 && (
          <div className="sd-seg-inline sd-seg-compact">
            <div className="sd-seg-inline-bar">
              <Progress
                label={`Reviewed ${viewedCount} of ${parsedFileCount} files`}
                presentation="segmented"
                segments={Math.min(12, Math.max(4, parsedFileCount * 2))}
                value={Math.round((viewedCount / parsedFileCount) * 100)}
                max={100}
              />
            </div>
            <span className="sd-muted-small sd-mono sd-tabular">
              {viewedCount}/{parsedFileCount} reviewed
            </span>
          </div>
        )}
      </div>
      <Tabs
        label="Diff view mode"
        presentation="pill"
        value={mode}
        onValueChange={(next) => {
          if (isDiffDisplayMode(next)) onModeChange(next);
        }}
        items={[
          { id: "unified", label: "Unified" },
          { id: "split", label: "Split" },
          ...(hasMarkdownChanges ? [{ id: "rendered", label: "Rendered" }] : []),
        ]}
      />
    </div>
  );
}

function DiffDecisionBar({
  parsedFileCount,
  viewedCount,
  stats,
  dependentsCount,
  branchName,
  busy,
  onToggleFeedback,
  onOpenApprove,
}: {
  parsedFileCount: number;
  viewedCount: number;
  stats: ReturnType<typeof summarizeDiff>;
  dependentsCount: number;
  branchName: string | null;
  busy: boolean;
  onToggleFeedback: () => void;
  onOpenApprove: () => void;
}) {
  return (
    <section className="sd-armed-rail" aria-label="Review decision bar">
      <div className="sd-inline-12 sd-wrap">
        <span className="sd-coord-cap">VERIFICATION BENCH</span>
        <span className="sd-mono sd-muted-small">
          {parsedFileCount > 0
            ? `${viewedCount}/${parsedFileCount} reviewed · +${stats.added} / −${stats.removed}`
            : "No branch diff"}
        </span>
        {dependentsCount > 0 && (
          <Badge tone="neutral" dot={false}>
            unblocks {dependentsCount}
          </Badge>
        )}
      </div>
      <div className="sd-section-actions">
        <Button size="compact" emphasis="soft" disabled={busy} onClick={onToggleFeedback}>
          Request changes
        </Button>
        <Button
          size="compact"
          emphasis="filled"
          tone="brand"
          disabled={busy}
          onClick={onOpenApprove}
        >
          {branchName ? "Merge & Approve" : "Approve"}
        </Button>
      </div>
    </section>
  );
}

export function DiffReviewFullscreen({ workId }: { workId: string }) {
  const {
    baseUrl,
    client,
    data,
    goBack,
    openDirectCeo,
    openWorkDetail,
    openRepoFile,
    refreshAll,
    pushToast,
  } = useCompany();

  const [mode, setMode] = useState<DiffDisplayMode>("unified");
  const [activeFilePath, setActiveFilePath] = useState<string | null>(null);
  const [viewedFiles, setViewedFiles] = useState<Set<string>>(() => new Set());
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [busy, setBusy] = useState(false);
  const [conflictHint, setConflictHint] = useState<string | null>(null);
  const [confirmApproveOpen, setConfirmApproveOpen] = useState(false);
  const instanceId = data.status?.instance_id ?? "";

  const branchSignature = useMemo(
    () => data.repoBranches.map((b) => b.name).join("\n"),
    [data.repoBranches],
  );

  const diffQuery = useQuery({
    queryKey: [...DIFF_REVIEW_QUERY_ROOT, baseUrl, instanceId, workId, branchSignature] as const,
    queryFn: async ({ signal }) => {
      if (!client) throw new Error("Client unavailable");
      try {
        return await loadProposalDiff(client, workId, data.repoBranches, signal);
      } catch (err) {
        if (!isAbortError(err)) {
          pushToast(err instanceof Error ? err.message : "Could not load proposal diff.");
        }
        throw err;
      }
    },
    enabled: Boolean(client),
    staleTime: 0,
  });

  const cachedItem = useMemo(
    () => data.workItems.find((w) => w.work_id === workId) ?? null,
    [data.workItems, workId],
  );
  const item = diffQuery.data?.item ?? cachedItem;
  const diffText = diffQuery.data?.diffText ?? null;
  const renderedMap = diffQuery.data?.renderedMap ?? EMPTY_RENDERED_MAP;
  const loading = diffQuery.isPending;

  const branchName = useMemo(() => (item ? extractWorkBranch(item) : null), [item]);
  const parsedFiles = useMemo(() => parseUnifiedDiff(diffText ?? ""), [diffText]);
  const stats = useMemo(() => summarizeDiff(parsedFiles), [parsedFiles]);
  const ownerName = humanActorName(item?.assignee_id, data.agents);
  const dependents = (item?.dependents ?? []).map((depId) => ({
    id: depId,
    title: data.workItems.find((w) => w.work_id === depId)?.title ?? depId,
  }));

  const handleSelectFile = (path: string) => {
    setActiveFilePath(path);
    setViewedFiles((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });
  };

  const handleApproveConfirmed = async () => {
    if (!client || !item) return;
    setBusy(true);
    setConflictHint(null);
    try {
      const res = await approveWorkProposal(client, item);
      const toastMsg = res.publishedBranch
        ? `Merged ${res.publishedBranch} and approved "${item.title}".`
        : `Approved "${item.title}".`;
      pushToast(toastMsg);
      await refreshAll();
      goBack();
    } catch (err) {
      const outcome = classifyApproveError(err, ownerName);
      if (outcome.conflict) setConflictHint(outcome.conflict);
      else if (outcome.toast) pushToast(outcome.toast);
    } finally {
      setBusy(false);
    }
  };

  const handleRequestChanges = async (customReason?: string) => {
    if (!client || !item) return;
    const reason = (customReason ?? feedback).trim();
    if (!reason) {
      setFeedbackOpen(true);
      return;
    }
    setBusy(true);
    try {
      await client.callAction("work.update", {
        work_id: item.work_id,
        expected_version: item.version,
        status: "open",
        review_feedback: reason,
      });
      pushToast(`Sent revision feedback to ${ownerName}.`);
      await refreshAll();
      goBack();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not request changes.");
    } finally {
      setBusy(false);
    }
  };

  const hasMarkdownChanges = parsedFiles.some((f) => /\.(?:md|markdown)$/i.test(f.displayPath));
  const approveLabel = branchName ? "Merge & Approve" : "Approve";

  return (
    <div className="sd-diff-layout">
      <DiffChangedFilesSidebar
        parsedFiles={parsedFiles}
        stats={stats}
        loading={loading}
        activeFilePath={activeFilePath}
        viewedFiles={viewedFiles}
        onSelectFile={handleSelectFile}
      />

      <section className="sd-diff-stage" aria-label="Proposal diff review">
        <DiffStageHeader
          workId={workId}
          item={item}
          branchName={branchName}
          ownerName={ownerName}
          stats={stats}
          loading={loading}
          busy={busy}
          onDiscussCeo={(title) =>
            openDirectCeo({
              contextLabel: `Review: ${title}`,
              initialText: "Walk me through the risks and alternatives on this proposal.",
            })
          }
          onToggleFeedback={() => setFeedbackOpen((v) => !v)}
          onOpenApprove={() => setConfirmApproveOpen(true)}
        />

        {conflictHint && (
          <Notice
            tone="danger"
            title="Merge conflict with main"
            action={
              <Button
                size="compact"
                emphasis="filled"
                tone="danger"
                disabled={busy}
                onClick={() =>
                  void handleRequestChanges(
                    `Rebase ${branchName ?? "your branch"} onto latest main to resolve merge conflicts and resubmit for approval.`,
                  )
                }
              >
                Send back to {ownerName} to rebase
              </Button>
            }
          >
            {conflictHint}
          </Notice>
        )}

        {feedbackOpen && (
          <div className="sd-card-block">
            <Textarea
              id="diff-feedback-input"
              label={`Request revisions from ${ownerName}`}
              rows={3}
              placeholder="Explain specifically what needs to be revised before merging…"
              value={feedback}
              onChange={(e) => setFeedback(e.target.value)}
            />
            <div className="sd-section-actions">
              <Button size="compact" emphasis="quiet" onClick={() => setFeedbackOpen(false)}>
                Cancel
              </Button>
              <Button
                size="compact"
                emphasis="filled"
                tone="brand"
                disabled={busy || !feedback.trim()}
                onClick={() => void handleRequestChanges()}
              >
                Send revision feedback
              </Button>
            </div>
          </div>
        )}

        <DiffProposalCards item={item} dependents={dependents} onOpenWorkDetail={openWorkDetail} />

        <DiffToolbarRow
          branchName={branchName}
          parsedFileCount={parsedFiles.length}
          viewedCount={viewedFiles.size}
          mode={mode}
          hasMarkdownChanges={hasMarkdownChanges}
          onModeChange={setMode}
        />

        <DiffContentRegion
          loading={loading}
          diffText={diffText}
          mode={mode}
          parsedFiles={parsedFiles}
          renderedMap={renderedMap}
          onModeChange={setMode}
          onOpenRepoFile={openRepoFile}
        />

        {item && !loading && (
          <DiffDecisionBar
            parsedFileCount={parsedFiles.length}
            viewedCount={viewedFiles.size}
            stats={stats}
            dependentsCount={dependents.length}
            branchName={branchName}
            busy={busy}
            onToggleFeedback={() => setFeedbackOpen((v) => !v)}
            onOpenApprove={() => setConfirmApproveOpen(true)}
          />
        )}
      </section>

      {item && (
        <ConsequenceConfirmDialog
          open={confirmApproveOpen}
          onOpenChange={setConfirmApproveOpen}
          title={branchName ? `Merge & approve "${item.title}"?` : `Approve "${item.title}"?`}
          whatChanges={
            branchName
              ? `Atomically merges ${branchName} (${stats.fileCount} file(s), +${stats.added}/−${stats.removed}) into main and marks work complete.`
              : `Marks "${item.title}" complete and unblocks dependent items.`
          }
          whatStaysUntouched="Unrelated branches, company charter policies, and financial ledger entries remain untouched."
          confirmLabel={approveLabel}
          tone="brand"
          onConfirm={handleApproveConfirmed}
        />
      )}
    </div>
  );
}
