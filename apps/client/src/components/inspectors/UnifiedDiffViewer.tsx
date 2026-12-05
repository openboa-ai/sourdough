import { EmptyResult } from "@openboa/yogurt";

export function summarizeDiff(diff: string): { added: number; removed: number; files: number } {
  let added = 0;
  let removed = 0;
  let files = 0;
  for (const line of diff.split("\n")) {
    if (line.startsWith("diff --git ")) files += 1;
    else if (line.startsWith("+") && !line.startsWith("+++")) added += 1;
    else if (line.startsWith("-") && !line.startsWith("---")) removed += 1;
  }
  return { added, removed, files };
}

export function UnifiedDiffViewer({ diff }: { diff: string }) {
  if (!diff.trim()) {
    return <EmptyResult empty="No line changes in this diff." />;
  }
  const lines = diff.split("\n");
  return (
    <div className="sd-diff-box" role="region" aria-label="Unified Git diff">
      {lines.map((line, idx) => {
        const kind =
          line.startsWith("+") && !line.startsWith("+++")
            ? "add"
            : line.startsWith("-") && !line.startsWith("---")
              ? "del"
              : line.startsWith("@@") || line.startsWith("diff ")
                ? "hunk"
                : "ctx";
        return (
          <div key={idx} className="sd-diff-line" data-kind={kind}>
            <span className="sd-diff-num">{idx + 1}</span>
            <span className="sd-diff-code">{line || " "}</span>
          </div>
        );
      })}
    </div>
  );
}
