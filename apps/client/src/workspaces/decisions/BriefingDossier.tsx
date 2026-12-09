import { Button, Icon, TextField } from "@openboa/yogurt";
import { MarkdownView } from "@openboa/yogurt/agent-kit";
import type { FormEvent } from "react";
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

export interface BriefingDossierProps {
  briefing: BriefingItem;
  agents: AgentItem[];
  workItems: WorkItem[];
  shifts: ShiftItem[];
  activePauses: string[];
  busy: boolean;
  replyDraft: string;
  onReplyDraftChange: (v: string) => void;
  onSubmitReply: (e: FormEvent, workId: string, replyToEntryId: number, successMsg: string) => void;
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
  const replies = briefing.replies ?? [];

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
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={() => onOpenWorkDetail(briefing.work_id)}
              >
                Open work
              </Button>
            </div>
            <h1 className="sd-dossier-title">{briefing.work_title}</h1>
          </header>

          <MarkdownView content={cleanBriefingCopy(briefing.body)} />

          {repoPaths.length > 0 && (
            <div className="sd-file-chip-row">
              {repoPaths.map((path) => (
                <Button
                  key={path}
                  type="button"
                  emphasis="quiet"
                  size="compact"
                  className="sd-file-chip"
                  onClick={() => onOpenRepoFile(path)}
                >
                  <Icon name="file" size={14} />
                  <span>{path}</span>
                </Button>
              ))}
            </div>
          )}

          {replies.length > 0 && (
            <div className="sd-dossier-reply-box">
              <span className="sd-coord-cap">Thread ({replies.length})</span>
              {replies.map((rep) => (
                <div
                  key={rep.entry_id}
                  style={{ display: "flex", flexDirection: "column", gap: 3 }}
                >
                  <div className="sd-attention-top">
                    <span className="sd-label">{humanActorName(rep.author_id, agents)}</span>
                    <span className="sd-muted-small sd-tabular">
                      {formatRelativeNs(rep.created_at_ns)}
                    </span>
                  </div>
                  <MarkdownView content={rep.body} compact />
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
          <TextField
            label="Reply on briefing"
            hiddenLabel
            size="compact"
            placeholder="Reply in thread (queues cleanly for next cycle)…"
            value={replyDraft}
            onChange={(e) => onReplyDraftChange(e.target.value)}
          />
          <Button
            type="submit"
            emphasis="filled"
            size="compact"
            disabled={busy || !replyDraft.trim()}
          >
            Reply
          </Button>
        </div>
      </form>
    </>
  );
}
