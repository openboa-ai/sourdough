import { useMemo, useState } from "react";
import { EmptyResult, Icon } from "@openboa/yogurt";
import { MarkdownRenderer } from "./MarkdownRenderer";

export type DiffLineKind = "ctx" | "add" | "del" | "hunk";

export interface ParsedDiffLine {
  kind: DiffLineKind;
  oldNum: number | null;
  newNum: number | null;
  text: string;
}

export interface ParsedDiffFile {
  id: string;
  oldPath: string;
  newPath: string;
  displayPath: string;
  status: "modified" | "added" | "deleted" | "renamed";
  added: number;
  removed: number;
  lines: ParsedDiffLine[];
}

export function parseUnifiedDiff(diff: string): ParsedDiffFile[] {
  if (!diff.trim()) return [];
  const rawLines = diff.replace(/\r\n/g, "\n").split("\n");
  const files: ParsedDiffFile[] = [];
  let current: ParsedDiffFile | null = null;
  let oldLine = 0;
  let newLine = 0;
  let oldRemaining = 0;
  let newRemaining = 0;

  const ensureFallbackFile = () => {
    if (!current) {
      current = {
        id: `file-${files.length}`,
        oldPath: "diff",
        newPath: "diff",
        displayPath: "Changes",
        status: "modified",
        added: 0,
        removed: 0,
        lines: [],
      };
      files.push(current);
    }
    return current;
  };

  for (const line of rawLines) {
    const inHunk = oldRemaining > 0 || newRemaining > 0;

    if (!inHunk && line.startsWith("diff --git ")) {
      const m = /^diff --git a\/(.+?) b\/(.+)$/.exec(line);
      const oldPath = m?.[1] ?? "unknown";
      const newPath = m?.[2] ?? oldPath;
      current = {
        id: `file-${files.length}-${newPath}`,
        oldPath,
        newPath,
        displayPath: newPath === "/dev/null" ? oldPath : newPath,
        status: oldPath !== newPath ? "renamed" : "modified",
        added: 0,
        removed: 0,
        lines: [],
      };
      files.push(current);
      continue;
    }

    if (!inHunk && line.startsWith("new file mode")) {
      if (current) current.status = "added";
      continue;
    }
    if (!inHunk && line.startsWith("deleted file mode")) {
      if (current) current.status = "deleted";
      continue;
    }
    if (
      !inHunk &&
      (line.startsWith("index ") ||
        line.startsWith("old mode ") ||
        line.startsWith("new mode ") ||
        line.startsWith("similarity index ") ||
        line.startsWith("rename from ") ||
        line.startsWith("rename to "))
    ) {
      continue;
    }
    if (!inHunk && line.startsWith("--- ")) {
      if (current && line.includes("/dev/null")) current.status = "added";
      continue;
    }
    if (!inHunk && line.startsWith("+++ ")) {
      if (current) {
        if (line.includes("/dev/null")) {
          current.status = "deleted";
        } else {
          const clean = line.slice(4).replace(/^b\//, "").trim();
          if (clean) {
            current.newPath = clean;
            current.displayPath = clean;
          }
        }
      }
      continue;
    }

    if (!inHunk && line.startsWith("@@")) {
      const target = ensureFallbackFile();
      const hunkMatch = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$/.exec(line);
      if (hunkMatch) {
        oldLine = Number(hunkMatch[1]);
        oldRemaining = hunkMatch[2] !== undefined ? Number(hunkMatch[2]) : 1;
        newLine = Number(hunkMatch[3]);
        newRemaining = hunkMatch[4] !== undefined ? Number(hunkMatch[4]) : 1;
      }
      target.lines.push({
        kind: "hunk",
        oldNum: null,
        newNum: null,
        text: line,
      });
      continue;
    }

    if (line.startsWith("\\ No newline at end of file")) {
      continue;
    }

    if (!current && !line.trim()) continue;
    const target = ensureFallbackFile();

    if (line.startsWith("+")) {
      target.added += 1;
      target.lines.push({
        kind: "add",
        oldNum: null,
        newNum: newLine || null,
        text: line.slice(1),
      });
      if (newLine > 0) newLine += 1;
      if (newRemaining > 0) newRemaining -= 1;
    } else if (line.startsWith("-")) {
      target.removed += 1;
      target.lines.push({
        kind: "del",
        oldNum: oldLine || null,
        newNum: null,
        text: line.slice(1),
      });
      if (oldLine > 0) oldLine += 1;
      if (oldRemaining > 0) oldRemaining -= 1;
    } else {
      const text = line.startsWith(" ") ? line.slice(1) : line;
      target.lines.push({
        kind: "ctx",
        oldNum: oldLine || null,
        newNum: newLine || null,
        text,
      });
      if (oldLine > 0) oldLine += 1;
      if (newLine > 0) newLine += 1;
      if (oldRemaining > 0) oldRemaining -= 1;
      if (newRemaining > 0) newRemaining -= 1;
    }
  }

  return files;
}

export function summarizeDiff(diff: string): { added: number; removed: number; files: number } {
  const parsed = parseUnifiedDiff(diff);
  return {
    files: parsed.length,
    added: parsed.reduce((acc, f) => acc + f.added, 0),
    removed: parsed.reduce((acc, f) => acc + f.removed, 0),
  };
}

interface SplitPair {
  left: ParsedDiffLine | null;
  right: ParsedDiffLine | null;
  hunk?: string;
}

function buildSplitPairs(lines: readonly ParsedDiffLine[]): SplitPair[] {
  const pairs: SplitPair[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.kind === "hunk") {
      pairs.push({ left: null, right: null, hunk: line.text });
      i += 1;
      continue;
    }
    if (line.kind === "ctx") {
      pairs.push({ left: line, right: line });
      i += 1;
      continue;
    }
    const dels: ParsedDiffLine[] = [];
    const adds: ParsedDiffLine[] = [];
    while (i < lines.length && lines[i].kind === "del") {
      dels.push(lines[i]);
      i += 1;
    }
    while (i < lines.length && lines[i].kind === "add") {
      adds.push(lines[i]);
      i += 1;
    }
    const maxLen = Math.max(dels.length, adds.length);
    for (let k = 0; k < maxLen; k += 1) {
      pairs.push({ left: dels[k] ?? null, right: adds[k] ?? null });
    }
  }
  return pairs;
}

function highlightInlineChange(a: string, b: string): {
  aPrefix: string;
  aMid: string;
  aSuffix: string;
  bPrefix: string;
  bMid: string;
  bSuffix: string;
} | null {
  if (!a || !b || a === b) return null;
  let prefix = 0;
  const minLen = Math.min(a.length, b.length);
  while (prefix < minLen && a[prefix] === b[prefix]) prefix += 1;
  let suffix = 0;
  while (
    suffix < minLen - prefix &&
    a[a.length - 1 - suffix] === b[b.length - 1 - suffix]
  ) {
    suffix += 1;
  }
  if (prefix === 0 && suffix === 0) return null;
  return {
    aPrefix: a.slice(0, prefix),
    aMid: a.slice(prefix, a.length - suffix),
    aSuffix: a.slice(a.length - suffix),
    bPrefix: b.slice(0, prefix),
    bMid: b.slice(prefix, b.length - suffix),
    bSuffix: b.slice(b.length - suffix),
  };
}

export type DiffDisplayMode = "unified" | "split" | "rendered";

export interface DiffViewerProps {
  diff: string;
  mode?: DiffDisplayMode;
  activeFilePath?: string | null;
  viewedFiles?: ReadonlySet<string>;
  onToggleViewed?: (path: string) => void;
  onOpenFile?: (path: string) => void;
  renderedPreviewMap?: Readonly<Record<string, string>>;
}

function statusLetter(status: ParsedDiffFile["status"]): string {
  if (status === "added") return "A";
  if (status === "deleted") return "D";
  if (status === "renamed") return "R";
  return "M";
}

export function DiffViewer({
  diff,
  mode = "unified",
  activeFilePath = null,
  viewedFiles,
  onToggleViewed,
  onOpenFile,
  renderedPreviewMap,
}: DiffViewerProps) {
  const files = useMemo(() => parseUnifiedDiff(diff), [diff]);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});

  if (files.length === 0) {
    return <EmptyResult empty="No line changes in this diff." />;
  }

  return (
    <div className="sd-diff-stack" role="region" aria-label="Git diff">
      {files.map((file) => {
        const isViewed = viewedFiles?.has(file.displayPath) ?? false;
        const isCollapsed = collapsed[file.id] ?? isViewed;
        const isFocused = activeFilePath === file.displayPath;
        const isMarkdown = /\.(?:md|markdown)$/i.test(file.displayPath);
        const renderedText = renderedPreviewMap?.[file.displayPath];
        const fallbackRendered = file.lines
          .filter((l) => l.kind === "add" || l.kind === "ctx")
          .map((l) => l.text)
          .join("\n");

        return (
          <section
            key={file.id}
            id={`diff-file-${encodeURIComponent(file.displayPath)}`}
            className="sd-diff-file"
            data-focused={isFocused ? "true" : "false"}
          >
            <header className="sd-diff-file-head">
              <div className="sd-diff-file-left">
                <button
                  type="button"
                  className="sd-diff-collapse-btn"
                  aria-expanded={!isCollapsed}
                  onClick={() =>
                    setCollapsed((prev) => ({ ...prev, [file.id]: !isCollapsed }))
                  }
                >
                  <Icon name={isCollapsed ? "next" : "down"} />
                </button>
                <span className="sd-diff-status-tag" data-status={file.status}>
                  {statusLetter(file.status)}
                </span>
                <span className="sd-diff-filepath sd-mono">{file.displayPath}</span>
                <span className="sd-diff-stat sd-tabular">
                  {file.added > 0 && <span className="sd-diff-stat-add">+{file.added}</span>}
                  {file.removed > 0 && <span className="sd-diff-stat-del">-{file.removed}</span>}
                </span>
              </div>

              <div className="sd-diff-file-actions">
                {onOpenFile && file.status !== "deleted" && (
                  <button
                    type="button"
                    className="sd-diff-head-btn"
                    onClick={() => onOpenFile(file.displayPath)}
                  >
                    Open file
                  </button>
                )}
                {onToggleViewed && (
                  <label className="sd-diff-viewed-toggle">
                    <input
                      type="checkbox"
                      checked={isViewed}
                      onChange={() => onToggleViewed(file.displayPath)}
                    />
                    <span>Viewed</span>
                  </label>
                )}
              </div>
            </header>

            {!isCollapsed && (
              <div className="sd-diff-file-body">
                {mode === "rendered" && isMarkdown ? (
                  <div className="sd-diff-rendered-pane">
                    <div className="sd-diff-rendered-banner">
                      Rendered preview of updated Markdown content
                    </div>
                    <MarkdownRenderer content={renderedText ?? fallbackRendered} />
                  </div>
                ) : mode === "split" ? (
                  <div className="sd-diff-split-table">
                    {buildSplitPairs(file.lines).map((pair, idx) => {
                      if (pair.hunk) {
                        return (
                          <div key={idx} className="sd-diff-split-hunk">
                            {pair.hunk}
                          </div>
                        );
                      }
                      const inline =
                        pair.left?.kind === "del" && pair.right?.kind === "add"
                          ? highlightInlineChange(pair.left.text, pair.right.text)
                          : null;
                      return (
                        <div key={idx} className="sd-diff-split-row">
                          <div
                            className="sd-diff-split-cell"
                            data-kind={pair.left?.kind ?? "empty"}
                          >
                            <span className="sd-diff-num sd-tabular">
                              {pair.left?.oldNum ?? ""}
                            </span>
                            <span className="sd-diff-sig">
                              {pair.left?.kind === "del" ? "-" : " "}
                            </span>
                            <span className="sd-diff-code">
                              {inline ? (
                                <>
                                  {inline.aPrefix}
                                  <mark className="sd-diff-mark-del">{inline.aMid}</mark>
                                  {inline.aSuffix}
                                </>
                              ) : (
                                pair.left?.text ?? ""
                              )}
                            </span>
                          </div>
                          <div
                            className="sd-diff-split-cell"
                            data-kind={pair.right?.kind ?? "empty"}
                          >
                            <span className="sd-diff-num sd-tabular">
                              {pair.right?.newNum ?? ""}
                            </span>
                            <span className="sd-diff-sig">
                              {pair.right?.kind === "add" ? "+" : " "}
                            </span>
                            <span className="sd-diff-code">
                              {inline ? (
                                <>
                                  {inline.bPrefix}
                                  <mark className="sd-diff-mark-add">{inline.bMid}</mark>
                                  {inline.bSuffix}
                                </>
                              ) : (
                                pair.right?.text ?? ""
                              )}
                            </span>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="sd-diff-unified-table">
                    {file.lines.map((line, idx) => {
                      const prev = file.lines[idx - 1];
                      const next = file.lines[idx + 1];
                      const inline =
                        line.kind === "del" && next?.kind === "add"
                          ? highlightInlineChange(line.text, next.text)
                          : line.kind === "add" && prev?.kind === "del"
                            ? highlightInlineChange(prev.text, line.text)
                            : null;
                      return (
                        <div key={idx} className="sd-diff-line" data-kind={line.kind}>
                          <span className="sd-diff-num sd-tabular">{line.oldNum ?? ""}</span>
                          <span className="sd-diff-num sd-tabular">{line.newNum ?? ""}</span>
                          <span className="sd-diff-sig" aria-hidden="true">
                            {line.kind === "add"
                              ? "+"
                              : line.kind === "del"
                                ? "-"
                                : line.kind === "hunk"
                                  ? "…"
                                  : " "}
                          </span>
                          <span className="sd-diff-code">
                            {inline && line.kind === "del" ? (
                              <>
                                {inline.aPrefix}
                                <mark className="sd-diff-mark-del">{inline.aMid}</mark>
                                {inline.aSuffix}
                              </>
                            ) : inline && line.kind === "add" ? (
                              <>
                                {inline.bPrefix}
                                <mark className="sd-diff-mark-add">{inline.bMid}</mark>
                                {inline.bSuffix}
                              </>
                            ) : (
                              line.text || " "
                            )}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}
