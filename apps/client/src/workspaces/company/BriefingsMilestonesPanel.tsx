import { useMemo, useState } from "react";
import { EmptyResult, Icon } from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";
import {
  cleanBriefingCopy,
  formatCompactTokens,
  formatRelativeNs,
  humanActorName,
  humanWorkHealth,
  normalizeAgentId,
} from "../../state/format";
import { deriveAvatarStateForAgent } from "../../state/graph";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { StatusDot } from "../../ui/StatusDot";

type ActivityFilter = "all" | "briefings" | "milestones";

interface FeedRow {
  id: string;
  kind: "briefing" | "shift" | "ledger" | "commit";
  agentId: string;
  author: string;
  title: string;
  meta: string;
  tone?: "success" | "warning" | "danger" | "neutral";
  atNs: number;
  onClick: () => void;
}

export function BriefingsMilestonesPanel() {
  const {
    data,
    pushRoute,
    openShiftTrace,
    setWorkspace,
  } = useCompany();
  const [filter, setFilter] = useState<ActivityFilter>("all");
  const activePauses = data.status?.active_pauses ?? [];

  const rows = useMemo<FeedRow[]>(() => {
    const list: FeedRow[] = [];

    for (const b of data.briefings) {
      const aid = normalizeAgentId(b.author_id) ?? "ceo";
      const health = humanWorkHealth(b.health);
      list.push({
        id: `briefing-${b.entry_id}`,
        kind: "briefing",
        agentId: aid,
        author: humanActorName(b.author_id, data.agents),
        title: `${b.work_title} — ${cleanBriefingCopy(b.body)}`,
        meta: health ? health.label : b.entry_kind.replace(/_/g, " "),
        tone: health?.tone ?? "neutral",
        atNs: b.created_at_ns,
        onClick: () => pushRoute({ kind: "briefings", selectedId: `briefing:${b.entry_id}` }),
      });
    }

    for (const s of data.shifts.slice(0, 6)) {
      const aid = normalizeAgentId(s.agent_id) ?? "ceo";
      const tokens = (s.receipt?.input_tokens ?? 0) + (s.receipt?.output_tokens ?? 0);
      list.push({
        id: `shift-${s.shift_id}`,
        kind: "shift",
        agentId: aid,
        author: humanActorName(s.agent_id, data.agents),
        title:
          s.receipt?.outcome_summary ||
          `Completed autonomous cycle (${s.session_scope ?? "standard"})`,
        meta: tokens > 0 ? `${formatCompactTokens(tokens)} tok` : s.status,
        tone: s.status === "failed" ? "danger" : s.status === "succeeded" ? "success" : "neutral",
        atNs: s.finished_at_ns ?? s.started_at_ns,
        onClick: () => openShiftTrace(s.shift_id, aid),
      });
    }

    for (const tx of data.transactions.slice(0, 4)) {
      const aid = normalizeAgentId(tx.actor_id) ?? "finance";
      list.push({
        id: `tx-${tx.tx_id}`,
        kind: "ledger",
        agentId: aid,
        author: humanActorName(tx.actor_id, data.agents),
        title: tx.description,
        meta: "Ledger posted",
        tone: "neutral",
        atNs: tx.posted_at_ns ?? tx.created_at_ns ?? 0,
        onClick: () => setWorkspace("finance"),
      });
    }

    return list
      .filter((r) => {
        if (filter === "briefings") return r.kind === "briefing";
        if (filter === "milestones") return r.kind !== "briefing";
        return true;
      })
      .sort((a, b) => b.atNs - a.atNs)
      .slice(0, 6);
  }, [data.agents, data.briefings, data.shifts, data.transactions, filter, openShiftTrace, pushRoute, setWorkspace]);

  return (
    <section className="sd-briefings-section" aria-label="Recent activity and executive briefings">
      <div className="sd-section-head">
        <span className="sd-coord-cap">RECENT BRIEFINGS &amp; MILESTONES</span>
        <div className="sd-section-actions">
          <div className="sd-soft-switch" role="group" aria-label="Activity filter">
            {(["all", "briefings", "milestones"] as const).map((key) => (
              <button
                key={key}
                type="button"
                className="sd-soft-switch-btn"
                data-active={filter === key ? "true" : "false"}
                onClick={() => setFilter(key)}
              >
                {key === "all" ? "All" : key === "briefings" ? "Briefings" : "Milestones"}
              </button>
            ))}
          </div>
          <button
            type="button"
            className="sd-link-btn"
            onClick={() => setWorkspace("briefings")}
          >
            <span>All briefings</span>
            <Icon name="next" />
          </button>
        </div>
      </div>

      {rows.length === 0 ? (
        <EmptyResult empty="No recent briefings or completed milestones yet." />
      ) : (
        <div className="sd-feed-list">
          {rows.map((row) => (
            <button
              key={row.id}
              type="button"
              className="sd-feed-row"
              onClick={row.onClick}
            >
              <div className="sd-feed-row-main">
                <AgentGlyph
                  agentId={row.agentId}
                  agents={data.agents}
                  state={deriveAvatarStateForAgent(
                    row.agentId,
                    data.workItems,
                    data.shifts,
                    activePauses,
                    data.agents,
                  )}
                  size={26}
                  showOrbit={false}
                />
                <div className="sd-feed-text">
                  <span className="sd-feed-author">{row.author}</span>
                  <span className="sd-feed-summary">{row.title}</span>
                </div>
              </div>
              <div className="sd-section-actions">
                <StatusDot tone={row.tone ?? "neutral"} label={row.meta} />
                <span className="sd-feed-time sd-tabular">{formatRelativeNs(row.atNs)}</span>
              </div>
            </button>
          ))}
        </div>
      )}
    </section>
  );
}
