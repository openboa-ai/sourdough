import type { FormEvent } from "react";
import { AgentAvatar } from "@openboa/yogurt";
import type { AgentItem, WorkEntryItem } from "../../api/types";
import {
  avatarPropsForAgent,
  formatRelativeNs,
  humanActorName,
  normalizeAgentId,
} from "../../state/format";
import { MarkdownRenderer } from "../../ui/MarkdownRenderer";

export interface WorkActivityThreadProps {
  entries: WorkEntryItem[];
  agents: AgentItem[];
  hasOpenBoardElicit: boolean;
  commentBody: string;
  posting: boolean;
  onCommentBodyChange: (v: string) => void;
  onSubmitComment: (e: FormEvent) => void;
}

export function WorkActivityThread({
  entries,
  agents,
  hasOpenBoardElicit,
  commentBody,
  posting,
  onCommentBodyChange,
  onSubmitComment,
}: WorkActivityThreadProps) {
  return (
    <section className="sd-card-block">
      <span className="sd-section-title">Work thread ({entries.length})</span>
      {entries.length === 0 ? (
        <span className="sd-muted-small">No comments, status updates, or feedback yet.</span>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          {entries.map((entry) => {
            const aid = normalizeAgentId(entry.author_id);
            return (
              <div
                key={entry.entry_id}
                className="sd-carved-well"
                style={{ display: "flex", alignItems: "flex-start", gap: 10, padding: "10px 12px" }}
              >
                {aid && (
                  <AgentAvatar {...avatarPropsForAgent(aid, agents)} size={24} label="" />
                )}
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div className="sd-attention-top">
                    <span className="sd-label">
                      {humanActorName(entry.author_id, agents)}{" "}
                      <span className="sd-muted-small">
                        · {entry.kind.replace(/_/g, " ")}
                      </span>
                    </span>
                    <span className="sd-muted-small sd-tabular">
                      {formatRelativeNs(entry.created_at_ns)}
                    </span>
                  </div>
                  <MarkdownRenderer content={entry.body} compact />
                </div>
              </div>
            );
          })}
        </div>
      )}

      <form className="sd-attention-reply-row" onSubmit={onSubmitComment}>
        <input
          type="text"
          className="sd-native-input"
          aria-label={hasOpenBoardElicit ? "Answer open question" : "Post work comment"}
          placeholder={
            hasOpenBoardElicit
              ? "Answer open question to resume work…"
              : "Post a comment or status note…"
          }
          value={commentBody}
          onChange={(e) => onCommentBodyChange(e.target.value)}
        />
        <button
          type="submit"
          className="sd-mini-btn"
          data-tone="inverse"
          disabled={posting || !commentBody.trim()}
        >
          {hasOpenBoardElicit ? "Answer & resume" : "Post"}
        </button>
      </form>
    </section>
  );
}
