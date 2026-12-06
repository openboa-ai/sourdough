import { useEffect, useMemo, useState } from "react";
import { EmptyResult, Notice, Progress } from "@openboa/yogurt";
import { AdminApiError } from "../../api/client";
import type { WorkItem } from "../../api/types";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import { extractWorkBranch, humanActorName } from "../../state/format";
import {
  DiffViewer,
  parseUnifiedDiff,
  summarizeDiff,
  type DiffDisplayMode,
} from "../../ui/DiffViewer";
import { MarkdownRenderer } from "../../ui/MarkdownRenderer";
import { StatusDot } from "../../ui/StatusDot";
import { ConsequenceConfirmDialog } from "../ConsequenceConfirmDialog";

export function DiffReviewFullscreen({ workId }: { workId: string }) {
  const {
    client,
    data,
    goBack,
    openDirectCeo,
    openWorkDetail,
    openRepoFile,
    refreshAll,
    pushToast,
  } = useCompany();

  const [item, setItem] = useState<WorkItem | null>(
    () => data.workItems.find((w) => w.work_id === workId) ?? null,
  );
  const [diffText, setDiffText] = useState<string | null>(null);
  const [renderedMap, setRenderedMap] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [mode, setMode] = useState<DiffDisplayMode>("unified");
  const [activeFilePath, setActiveFilePath] = useState<string | null>(null);
  const [viewedFiles, setViewedFiles] = useState<Set<string>>(() => new Set());
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [busy, setBusy] = useState(false);
  const [conflictHint, setConflictHint] = useState<string | null>(null);
  const [confirmApproveOpen, setConfirmApproveOpen] = useState(false);

  const branchName = useMemo(() => (item ? extractWorkBranch(item) : null), [item]);

  useEffect(() => {
    if (!client) return;
    let cancelled = false;
    setLoading(true);
    setConflictHint(null);
    setRenderedMap({});
    void (async () => {
      try {
        const full = await client.callAction<WorkItem>("work.get", { work_id: workId });
        if (cancelled) return;
        setItem(full);
        const branch = extractWorkBranch(full);
        if (branch) {
          let resolved = branch;
          if (
            full.assignee_id &&
            data.repoBranches.length > 0 &&
            !data.repoBranches.some((b) => b.name === branch)
          ) {
            const cleanAid = full.assignee_id.replace(/^agent:/, "");
            const scoped = `work/${cleanAid}/${branch.replace(/^work\//, "")}`;
            if (data.repoBranches.some((b) => b.name === scoped)) {
              resolved = scoped;
            }
          }
          let diffStr = "";
          try {
            const res = await client.diffRepo("main", resolved);
            diffStr = res.diff;
          } catch (diffErr) {
            if (full.assignee_id && resolved === branch) {
              const cleanAid = full.assignee_id.replace(/^agent:/, "");
              const scoped = `work/${cleanAid}/${branch.replace(/^work\//, "")}`;
              const res = await client.diffRepo("main", scoped);
              resolved = scoped;
              diffStr = res.diff;
            } else {
              throw diffErr;
            }
          }
          if (!cancelled) {
            setDiffText(diffStr);
            const parsed = parseUnifiedDiff(diffStr);
            // Best-effort fetch of updated markdown files for Rendered Diff mode
            const mdFiles = parsed
              .filter((f) => f.status !== "deleted" && /\.(?:md|markdown)$/i.test(f.displayPath))
              .slice(0, 6);
            if (mdFiles.length > 0) {
              const entries = await Promise.all(
                mdFiles.map(async (f) => {
                  try {
                    const fc = await client.readRepoFile(f.displayPath, resolved);
                    return [f.displayPath, fc.content] as const;
                  } catch {
                    return null;
                  }
                }),
              );
              if (!cancelled) {
                const map: Record<string, string> = {};
                for (const e of entries) {
                  if (e) map[e[0]] = e[1];
                }
                setRenderedMap(map);
              }
            }
          }
        } else if (!cancelled) {
          setDiffText("");
        }
      } catch (err) {
        if (!cancelled) {
          pushToast(err instanceof Error ? err.message : "Could not load proposal diff.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [client, data.repoBranches, pushToast, workId]);

  const parsedFiles = useMemo(() => parseUnifiedDiff(diffText ?? ""), [diffText]);
  const stats = useMemo(() => summarizeDiff(diffText ?? ""), [diffText]);
  const ownerName = humanActorName(item?.assignee_id, data.agents);
  const dependents = (item?.dependents ?? []).map((depId) => ({
    id: depId,
    title: data.workItems.find((w) => w.work_id === depId)?.title ?? depId,
  }));

  const handleToggleViewed = (path: string) => {
    setViewedFiles((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });
  };

  const handleJumpToFile = (path: string) => {
    setActiveFilePath(path);
    const el = document.getElementById(`diff-file-${encodeURIComponent(path)}`);
    if (el && typeof el.scrollIntoView === "function") {
      el.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  };

  const handleApproveConfirmed = async () => {
    if (!client || !item) return;
    setBusy(true);
    setConflictHint(null);
    try {
      const res = await approveWorkProposal(client, item);
      pushToast(
        res.publishedBranch
          ? `Merged ${res.publishedBranch} and approved "${item.title}".`
          : `Approved "${item.title}".`,
      );
      await refreshAll();
      goBack();
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        setConflictHint(
          err.hint ??
            `Branch conflicts with main. Send this back to ${ownerName} to rebase onto main before approving.`,
        );
      } else {
        pushToast(err instanceof Error ? err.message : "Approval failed.");
      }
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

  return (
    <div className="sd-diff-layout">
      {/* Left 264px Changed Files Tree */}
      <aside className="sd-diff-tree-col" aria-label="Changed files">
        <div className="sd-diff-tree-head">
          <span>Changed files ({parsedFiles.length})</span>
          <span className="sd-diff-stat sd-tabular">
            <span className="sd-diff-stat-add">+{stats.added}</span>
            <span className="sd-diff-stat-del">-{stats.removed}</span>
          </span>
        </div>
        <div className="sd-diff-tree-list">
          {parsedFiles.length === 0 ? (
            <span className="sd-muted-small" style={{ padding: 10 }}>
              {loading ? "Loading files…" : "No file changes"}
            </span>
          ) : (
            parsedFiles.map((file) => {
              const isViewed = viewedFiles.has(file.displayPath);
              return (
                <button
                  key={file.id}
                  type="button"
                  className="sd-diff-tree-item"
                  data-active={activeFilePath === file.displayPath ? "true" : "false"}
                  onClick={() => handleJumpToFile(file.displayPath)}
                >
                  <span style={{ display: "inline-flex", alignItems: "center", gap: 6, minWidth: 0 }}>
                    <span className="sd-diff-status-tag" data-status={file.status}>
                      {isViewed
                        ? "✓"
                        : file.status === "added"
                          ? "A"
                          : file.status === "deleted"
                            ? "D"
                            : "M"}
                    </span>
                    <span className="sd-tree-name sd-mono">{file.displayPath}</span>
                  </span>
                  <span className="sd-diff-stat sd-tabular">
                    {file.added > 0 && <span className="sd-diff-stat-add">+{file.added}</span>}
                    {file.removed > 0 && <span className="sd-diff-stat-del">-{file.removed}</span>}
                  </span>
                </button>
              );
            })
          )}
        </div>
      </aside>

      {/* Right Diff Review Stage */}
      <section className="sd-diff-stage" aria-label="Proposal diff review">
        <div style={{ display: "flex", flexDirection: "column", gap: 10, paddingBottom: 16, borderBottom: "1px solid var(--yg-border-subtle)" }}>
          <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 16, flexWrap: "wrap" }}>
            <div style={{ display: "flex", flexDirection: "column", gap: 6, minWidth: 0, flex: 1 }}>
              <div className="sd-section-actions">
                <StatusDot tone="warning" label="Board approval review" />
              </div>
              <h1 className="sd-md-h1" style={{ margin: 0 }}>
                {item?.title ?? "Loading proposal…"}
              </h1>
            </div>

            <div className="sd-section-actions" style={{ flexShrink: 0 }}>
              <button
                type="button"
                className="sd-link-btn"
                onClick={() =>
                  openDirectCeo({
                    contextLabel: `Review: ${item?.title ?? workId}`,
                    initialText: "Walk me through the risks and alternatives on this proposal.",
                  })
                }
              >
                Discuss with CEO
              </button>
              <button
                type="button"
                className="sd-mini-btn"
                disabled={!item || busy}
                onClick={() => setFeedbackOpen((v) => !v)}
              >
                Request changes
              </button>
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="brand"
                disabled={!item || loading || busy}
                onClick={() => setConfirmApproveOpen(true)}
              >
                {branchName ? "Merge & Approve" : "Approve"}
              </button>
            </div>
          </div>

          <div className="sd-section-actions" style={{ gap: 10, flexWrap: "wrap" }}>
            {branchName && <span className="sd-file-chip sd-mono">{branchName}</span>}
            <span className="sd-muted-small sd-tabular">
              Proposed by {ownerName}
              {item?.version ? ` · v${item.version}` : ""}
              {stats.files > 0
                ? ` · ${stats.files} file${stats.files === 1 ? "" : "s"}, +${stats.added} / -${stats.removed} lines`
                : ""}
            </span>
          </div>
        </div>

        {conflictHint && (
          <Notice
            tone="danger"
            title="Merge conflict with main"
            action={
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="danger"
                disabled={busy}
                onClick={() =>
                  void handleRequestChanges(
                    `Rebase ${branchName ?? "your branch"} onto latest main to resolve merge conflicts and resubmit for approval.`,
                  )
                }
              >
                Send back to {ownerName} to rebase
              </button>
            }
          >
            {conflictHint}
          </Notice>
        )}

        {feedbackOpen && (
          <div className="sd-card-block">
            <label className="sd-settings-label" htmlFor="diff-feedback-input">
              Request revisions from {ownerName}
            </label>
            <textarea
              id="diff-feedback-input"
              className="sd-native-textarea"
              rows={3}
              placeholder="Explain specifically what needs to be revised before merging…"
              value={feedback}
              onChange={(e) => setFeedback(e.target.value)}
            />
            <div className="sd-section-actions">
              <button
                type="button"
                className="sd-mini-btn"
                onClick={() => setFeedbackOpen(false)}
              >
                Cancel
              </button>
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="brand"
                disabled={busy || !feedback.trim()}
                onClick={() => void handleRequestChanges()}
              >
                Send revision feedback
              </button>
            </div>
          </div>
        )}

        {(item?.description || item?.expected_outcome) && (
          <div className="sd-card-block" style={{ padding: "12px 16px" }}>
            <span className="sd-section-title">Proposal summary</span>
            {item?.description && <MarkdownRenderer content={item.description} compact />}
            {item?.expected_outcome && (
              <div style={{ marginTop: 10, paddingTop: 10, borderTop: "1px solid var(--yg-border-subtle)" }}>
                <span className="sd-coord-cap">EXPECTED OUTCOME</span>
                <p style={{ margin: "4px 0 0", fontSize: 13, color: "var(--yg-text)" }}>
                  {item.expected_outcome}
                </p>
              </div>
            )}
          </div>
        )}

        {dependents.length > 0 && (
          <div className="sd-card-block" style={{ padding: "12px 16px" }}>
            <span className="sd-section-title">
              Downstream impact ({dependents.length} dependent item{dependents.length === 1 ? "" : "s"})
            </span>
            <div className="sd-file-chip-row">
              {dependents.map((d) => (
                <button
                  key={d.id}
                  type="button"
                  className="sd-file-chip"
                  onClick={() => openWorkDetail(d.id)}
                >
                  {d.title}
                </button>
              ))}
            </div>
          </div>
        )}

        {/* Diff Toolbar */}
        <div className="sd-section-head" style={{ marginBlockEnd: 0, flexWrap: "wrap", gap: 12 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 14, flexWrap: "wrap" }}>
            <span className="sd-section-title">
              {branchName ? `Git diff · main .. ${branchName}` : "Linked repository diff"}
            </span>
            {parsedFiles.length > 0 && (
              <div className="sd-seg-inline sd-seg-compact">
                <div className="sd-seg-inline-bar">
                  <Progress
                    label={`Reviewed ${viewedFiles.size} of ${parsedFiles.length} files`}
                    presentation="segmented"
                    segments={Math.min(12, Math.max(4, parsedFiles.length * 2))}
                    value={Math.round((viewedFiles.size / parsedFiles.length) * 100)}
                    max={100}
                  />
                </div>
                <span className="sd-muted-small sd-mono sd-tabular">
                  {viewedFiles.size}/{parsedFiles.length} reviewed
                </span>
              </div>
            )}
          </div>
          <div className="sd-seg-group" role="tablist" aria-label="Diff view mode">
            <button
              type="button"
              role="tab"
              aria-selected={mode === "unified"}
              className="sd-seg-btn"
              onClick={() => setMode("unified")}
            >
              Unified
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "split"}
              className="sd-seg-btn"
              onClick={() => setMode("split")}
            >
              Split
            </button>
            {hasMarkdownChanges && (
              <button
                type="button"
                role="tab"
                aria-selected={mode === "rendered"}
                className="sd-seg-btn"
                onClick={() => setMode("rendered")}
              >
                Rendered
              </button>
            )}
          </div>
        </div>

        {loading ? (
          <span className="sd-muted-small">Loading diff from repository…</span>
        ) : diffText ? (
          <DiffViewer
            diff={diffText}
            mode={mode}
            activeFilePath={activeFilePath}
            viewedFiles={viewedFiles}
            onToggleViewed={handleToggleViewed}
            onOpenFile={(p) => openRepoFile(p)}
            renderedPreviewMap={renderedMap}
          />
        ) : (
          <EmptyResult empty="This deliverable has no linked feature branch; approving marks it complete and unblocks dependents." />
        )}

        {item && !loading && (
          <div className="sd-armed-rail" role="region" aria-label="Review decision bar">
            <div style={{ display: "inline-flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
              <span className="sd-coord-cap">VERIFICATION BENCH</span>
              <span className="sd-mono sd-muted-small">
                {parsedFiles.length > 0
                  ? `${viewedFiles.size}/${parsedFiles.length} reviewed · +${stats.added} / -${stats.removed}`
                  : "No branch diff"}
              </span>
              {dependents.length > 0 && (
                <span className="sd-runtime-chip">unblocks {dependents.length}</span>
              )}
            </div>
            <div className="sd-section-actions">
              <button
                type="button"
                className="sd-mini-btn"
                disabled={busy}
                onClick={() => setFeedbackOpen((v) => !v)}
              >
                Request changes
              </button>
              <button
                type="button"
                className="sd-mini-btn"
                data-tone="inverse"
                disabled={busy}
                onClick={() => setConfirmApproveOpen(true)}
              >
                {branchName ? "Merge & Approve" : "Approve"}
              </button>
            </div>
          </div>
        )}
      </section>

      {item && (
        <ConsequenceConfirmDialog
          open={confirmApproveOpen}
          onOpenChange={setConfirmApproveOpen}
          title={branchName ? `Merge & approve "${item.title}"?` : `Approve "${item.title}"?`}
          whatChanges={
            branchName
              ? `Atomically merges ${branchName} (${stats.files} file(s), +${stats.added}/-${stats.removed}) into main and marks work complete.`
              : `Marks "${item.title}" complete and unblocks dependent items.`
          }
          whatStaysUntouched="Unrelated branches, company charter policies, and financial ledger entries remain untouched."
          confirmLabel={branchName ? "Merge & Approve" : "Approve"}
          tone="brand"
          onConfirm={handleApproveConfirmed}
        />
      )}
    </div>
  );
}
