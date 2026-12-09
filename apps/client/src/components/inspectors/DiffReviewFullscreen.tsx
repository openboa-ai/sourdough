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
import { useEffect, useMemo, useState } from "react";
import { AdminApiError } from "../../api/client";
import type { WorkItem } from "../../api/types";
import { approveWorkProposal, useCompany } from "../../state/companyStore";
import { extractWorkBranch, humanActorName, summarizeDiff } from "../../state/format";
import { ConsequenceConfirmDialog } from "../ConsequenceConfirmDialog";

type DiffDisplayMode = "unified" | "split" | "rendered";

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
  const stats = useMemo(() => summarizeDiff(parsedFiles), [parsedFiles]);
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
            <span className="sd-muted-small" style={{ padding: 10 }}>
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
                      <Badge
                        tone={
                          isViewed
                            ? "success"
                            : file.status === "deleted"
                              ? "danger"
                              : file.status === "added"
                                ? "success"
                                : "neutral"
                        }
                        dot={false}
                      >
                        {isViewed
                          ? "✓"
                          : file.status === "added"
                            ? "A"
                            : file.status === "deleted"
                              ? "D"
                              : "M"}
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
                    onActivate={() => {
                      setActiveFilePath(file.displayPath);
                      handleToggleViewed(file.displayPath);
                    }}
                  />
                );
              })}
            </List>
          )}
        </div>
      </aside>

      <section className="sd-diff-stage" aria-label="Proposal diff review">
        <div style={{ display: "flex", flexDirection: "column", gap: 10, paddingBottom: 16 }}>
          <div
            style={{
              display: "flex",
              alignItems: "flex-start",
              justifyContent: "space-between",
              gap: 16,
              flexWrap: "wrap",
            }}
          >
            <div style={{ display: "flex", flexDirection: "column", gap: 6, minWidth: 0, flex: 1 }}>
              <div className="sd-section-actions">
                <Status tone="warning">Board approval review</Status>
              </div>
              <h1 className="sd-page-headline" style={{ margin: 0 }}>
                {item?.title ?? "Loading proposal…"}
              </h1>
            </div>

            <div className="sd-section-actions" style={{ flexShrink: 0 }}>
              <Button
                size="compact"
                emphasis="quiet"
                onClick={() =>
                  openDirectCeo({
                    contextLabel: `Review: ${item?.title ?? workId}`,
                    initialText: "Walk me through the risks and alternatives on this proposal.",
                  })
                }
              >
                Discuss with CEO
              </Button>
              <Button
                size="compact"
                emphasis="soft"
                disabled={!item || busy}
                onClick={() => setFeedbackOpen((v) => !v)}
              >
                Request changes
              </Button>
              <Button
                size="compact"
                emphasis="filled"
                tone="brand"
                disabled={!item || loading || busy}
                onClick={() => setConfirmApproveOpen(true)}
              >
                {branchName ? "Merge & Approve" : "Approve"}
              </Button>
            </div>
          </div>

          <div className="sd-section-actions" style={{ gap: 10, flexWrap: "wrap" }}>
            {branchName && (
              <Badge tone="neutral" dot={false}>
                {branchName}
              </Badge>
            )}
            <span className="sd-muted-small sd-tabular">
              Proposed by {ownerName}
              {item?.version ? ` · v${item.version}` : ""}
              {stats.fileCount > 0
                ? ` · ${stats.fileCount} file${stats.fileCount === 1 ? "" : "s"}, +${stats.added} / −${stats.removed} lines`
                : ""}
            </span>
          </div>
        </div>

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

        {(item?.description || item?.expected_outcome) && (
          <div className="sd-card-block" style={{ padding: "12px 16px" }}>
            <span className="sd-section-title">Proposal summary</span>
            {item?.description && <MarkdownView content={item.description} compact />}
            {item?.expected_outcome && (
              <div style={{ marginTop: 12, paddingTop: 10 }}>
                <span className="sd-coord-cap">EXPECTED OUTCOME</span>
                <p style={{ margin: "4px 0 0", color: "var(--yg-text)" }}>
                  {item.expected_outcome}
                </p>
              </div>
            )}
          </div>
        )}

        {dependents.length > 0 && (
          <div className="sd-card-block" style={{ padding: "12px 16px" }}>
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
                  onClick={() => openWorkDetail(d.id)}
                >
                  {d.title}
                </Button>
              ))}
            </div>
          </div>
        )}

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
          <Tabs
            label="Diff view mode"
            presentation="pill"
            value={mode}
            onValueChange={(next) => setMode(next as DiffDisplayMode)}
            items={[
              { id: "unified", label: "Unified" },
              { id: "split", label: "Split" },
              ...(hasMarkdownChanges ? [{ id: "rendered", label: "Rendered" }] : []),
            ]}
          />
        </div>

        {loading ? (
          <span className="sd-muted-small">Loading diff from repository…</span>
        ) : diffText ? (
          <div role="region" aria-label="Git diff">
            {mode === "rendered" ? (
              <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                {parsedFiles.map((file) => (
                  <div key={file.id} className="sd-card-block" style={{ padding: "12px 16px" }}>
                    <div className="sd-section-head">
                      <span className="sd-label sd-mono">{file.displayPath}</span>
                      <Button
                        size="compact"
                        emphasis="quiet"
                        onClick={() => openRepoFile(file.displayPath)}
                      >
                        Open in Repo
                      </Button>
                    </div>
                    {renderedMap[file.displayPath] ? (
                      <MarkdownView content={renderedMap[file.displayPath]} />
                    ) : (
                      <DiffViewer diff={diffText} hideToolbar />
                    )}
                  </div>
                ))}
              </div>
            ) : (
              <DiffViewer
                diff={diffText}
                mode={mode === "split" ? "split" : "unified"}
                onModeChange={(next) => setMode(next)}
                hideToolbar
              />
            )}
          </div>
        ) : (
          <EmptyResult empty="This deliverable has no linked feature branch; approving marks it complete and unblocks dependents." />
        )}

        {item && !loading && (
          <div className="sd-armed-rail" role="region" aria-label="Review decision bar">
            <div
              style={{ display: "inline-flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}
            >
              <span className="sd-coord-cap">VERIFICATION BENCH</span>
              <span className="sd-mono sd-muted-small">
                {parsedFiles.length > 0
                  ? `${viewedFiles.size}/${parsedFiles.length} reviewed · +${stats.added} / −${stats.removed}`
                  : "No branch diff"}
              </span>
              {dependents.length > 0 && (
                <Badge tone="neutral" dot={false}>
                  unblocks {dependents.length}
                </Badge>
              )}
            </div>
            <div className="sd-section-actions">
              <Button
                size="compact"
                emphasis="soft"
                disabled={busy}
                onClick={() => setFeedbackOpen((v) => !v)}
              >
                Request changes
              </Button>
              <Button
                size="compact"
                emphasis="filled"
                tone="brand"
                disabled={busy}
                onClick={() => setConfirmApproveOpen(true)}
              >
                {branchName ? "Merge & Approve" : "Approve"}
              </Button>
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
              ? `Atomically merges ${branchName} (${stats.fileCount} file(s), +${stats.added}/−${stats.removed}) into main and marks work complete.`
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
