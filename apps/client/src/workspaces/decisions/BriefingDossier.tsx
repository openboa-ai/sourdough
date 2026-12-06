import type { FormEvent } from "react";
import { Icon } from "@openboa/yogurt";
import type { AgentItem, BriefingItem, ShiftItem, WorkItem } from "../../api/types";
import {
  cleanBriefingCopy,
  extractRepoPaths,
  formatRelativeNs,
  humanActorName,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { MarkdownRenderer } from "../../ui/MarkdownRenderer";

export interface BriefingDossierProps {
  briefing: BriefingItem;
  agents: AgentItem[];
  workItems: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  busy: boolean;
  replyDraft: string;
  onReplyDraftChange: (v: string) => void;
  onSubmitReply: (
    e: FormEvent,
    workId: string,
    replyToEntryId: number,
    successMsg: string,
  ) => void;
  onOpenWorkDetail: (workId: string) => void;
  onOpenRepoFile: (path: string) => void;
}

export function BriefingDossier({
  briefing,
  agents,
  workItems,
  shifts,
  activePauses,
  busy,
  replyDraft,
  onReplyDraftChange,
  onSubmitReply,
  onOpenWorkDetail,
  onOpenRepoFile,
}: BriefingDossierProps) {
  const repoPaths = extractRepoPaths(`${briefing.body} ${(briefing.links ?? []).join(" ")}`);

  return (
    <>
      <div className="sd-split-detail-scroll">
        <div className="sd-dossier-stack">
          <header className="sd-dossier-head">
            <div className="sd-dossier-kicker">
              <div className="sd-agent-identity">
                <AgentGlyph
                  agentId={normalizeAgentId(briefing.author_id) ?? "ceo"}
                  agents={agents}
                  state={deriveAvatarStateForAgent(
                    briefing.author_id,
                    workItems,
                    shifts,
                    activePauses,
                    agents,
                  )}
                  size={30}
                  showOrbit={false}
                />
                <div className="sd-agent-title-block">
                  <span className="sd-label">{humanActorName(briefing.author_id, agents)}</span>
                  <span className="sd-muted-small">
                    {briefing.entry_kind.replace(/_/g, " ")} ·{" "}
                    {formatRelativeNs(briefing.created_at_ns)}
                  </span>
                </div>
              </div>
              <button
                type="button"
                className="sd-link-btn"
                onClick={() => onOpenWorkDetail(briefing.work_id)}
              >
                Open work
              </button>
            </div>
            <h1 className="sd-dossier-title">{briefing.work_title}</h1>
          </header>

          <MarkdownRenderer content={cleanBriefingCopy(briefing.body)} />

          {repoPaths.length > 0 && (
            <div className="sd-file-chip-row">
              {repoPaths.map((path) => (
                <button
                  key={path}
                  type="button"
                  className="sd-file-chip"
                  onClick={() => onOpenRepoFile(path)}
                >
                  <Icon name="folder" />
                  <span>{path}</span>
                </button>
              ))}
            </div>
          )}

          {briefing.replies.length > 0 && (
            <div className="sd-dossier-reply-box">
              <span className="sd-coord-cap">Thread ({briefing.replies.length})</span>
              {briefing.replies.map((rep) => (
                <div key={rep.entry_id} style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                  <div className="sd-attention-top">
                    <span className="sd-label">{humanActorName(rep.author_id, agents)}</span>
                    <span className="sd-muted-small sd-tabular">
                      {formatRelativeNs(rep.created_at_ns)}
                    </span>
                  </div>
                  <MarkdownRenderer content={rep.body} compact />
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      <form
        className="sd-detail-composer"
        onSubmit={(e) =>
          onSubmitReply(
            e,
            briefing.work_id,
            briefing.entry_id,
            `Replied on "${briefing.work_title}".`,
          )
        }
      >
        <div className="sd-attention-reply-row">
          <input
            type="text"
            className="sd-native-input"
            aria-label="Reply on briefing"
            placeholder="Reply in thread (queues cleanly for next cycle)…"
            value={replyDraft}
            onChange={(e) => onReplyDraftChange(e.target.value)}
          />
          <button
            type="submit"
            className="sd-mini-btn"
            data-tone="inverse"
            disabled={busy || !replyDraft.trim()}
          >
            Reply
          </button>
        </div>
      </form>
    </>
  );
}
