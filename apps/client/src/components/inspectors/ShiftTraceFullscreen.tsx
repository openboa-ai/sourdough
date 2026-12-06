import { useEffect, useMemo, useState } from "react";
import { EmptyResult, Notice, Progress } from "@openboa/yogurt";
import type { ShiftTranscript } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  formatCompactTokens,
  formatMinorAmount,
  formatNsDateTime,
  formatNsTime,
  humanActorName,
  humanShiftStatus,
  normalizeAgentId,
} from "../../state/format";
import { DiffViewer } from "../../ui/DiffViewer";
import { AgentGlyph } from "../../ui/AgentGlyph";
import { SegmentedTabs } from "../../ui/SegmentedTabs";
import { StatusDot } from "../../ui/StatusDot";

interface SpanRow {
  id: string;
  time: string;
  title: string;
  resource: string;
  outcome: string;
  mutating: boolean;
  flagged: boolean;
  payload: unknown;
}

export function ShiftTraceFullscreen({ shiftId }: { shiftId: string }) {
  const { client, data, openEmployeeDesk, pushToast } = useCompany();
  const [transcript, setTranscript] = useState<ShiftTranscript | null>(null);
  const [diffText, setDiffText] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [spanFilter, setSpanFilter] = useState<"all" | "mutating" | "flagged">("all");
  const [selectedSpanId, setSelectedSpanId] = useState<string | null>(null);

  useEffect(() => {
    if (!client) return;
    let cancelled = false;
    setLoading(true);
    void (async () => {
      try {
        const tr = await client.getShiftTranscript(shiftId);
        if (cancelled) return;
        setTranscript(tr);
        if (
          tr.shift.repo_before_sha &&
          tr.shift.repo_after_sha &&
          tr.shift.repo_before_sha !== tr.shift.repo_after_sha
        ) {
          const d = await client
            .diffRepo(tr.shift.repo_before_sha, tr.shift.repo_after_sha)
            .catch(() => ({ diff: "", truncated: false }));
          if (!cancelled) setDiffText(d.diff);
        }
      } catch (err) {
        if (!cancelled) {
          pushToast(err instanceof Error ? err.message : "Could not load execution trace.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [client, shiftId, pushToast]);

  const receipt = transcript?.receipt ?? transcript?.shift.receipt ?? null;

  const usageTotals = useMemo(() => {
    const rows = transcript?.usage ?? [];
    const input = receipt?.input_tokens ?? rows.reduce((sum, u) => sum + u.input_tokens, 0);
    const output = receipt?.output_tokens ?? rows.reduce((sum, u) => sum + u.output_tokens, 0);
    const cached =
      receipt?.cached_tokens ?? rows.reduce((sum, u) => sum + (u.cached_tokens ?? 0), 0);
    const peakContext =
      receipt?.peak_context_tokens ??
      rows.reduce((mx, u) => Math.max(mx, u.peak_context_tokens ?? 0), 0);
    const requests =
      receipt?.llm_requests ?? rows.reduce((sum, u) => sum + (u.request_count ?? 1), 0);
    const apiCost = rows.reduce(
      (sum, u) => sum + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
      0,
    );
    return { requests, input, output, cached, peakContext, apiCost };
  }, [transcript, receipt]);

  const spans = useMemo<SpanRow[]>(() => {
    if (!transcript) return [];
    const list: SpanRow[] = [];
    if (receipt && receipt.actions.length > 0) {
      receipt.actions.forEach((act, idx) => {
        list.push({
          id: `rcp-${idx}`,
          time: `#${idx + 1}`,
          title: act.action,
          resource: act.resource || "*",
          outcome: act.outcome,
          mutating: act.mutating,
          flagged: act.outcome !== "allowed",
          payload: act,
        });
      });
    }
    // Always include session_entries so timestamped runtime events are never discarded
    transcript.session_entries.forEach((s, idx) => {
      const flagged = s.kind.includes("fail") || s.kind.includes("error");
      list.push({
        id: `sess-${idx}`,
        time: formatNsTime(s.occurred_at_ns),
        title: s.kind.replace(/_/g, " "),
        resource: s.agent_id,
        outcome: flagged ? "error" : "ok",
        mutating: false,
        flagged,
        payload: s.data,
      });
    });
    transcript.audit_entries.forEach((a) => {
      list.push({
        id: a.audit_id,
        time: formatNsTime(a.occurred_at_ns),
        title: a.action,
        resource: a.resource,
        outcome: a.outcome,
        mutating: true,
        flagged: a.outcome !== "allowed",
        payload: { reason_code: a.reason_code, actor: a.actor_id, resource: a.resource },
      });
    });
    return list;
  }, [receipt, transcript]);

  const filteredSpans = useMemo(
    () =>
      spans.filter((sp) => {
        if (spanFilter === "mutating") return sp.mutating;
        if (spanFilter === "flagged") return sp.flagged;
        return true;
      }),
    [spanFilter, spans],
  );

  const activeSpan =
    filteredSpans.find((s) => s.id === selectedSpanId) ?? filteredSpans[0] ?? null;

  if (loading) {
    return (
      <div className="sd-stage-inner">
        <span className="sd-muted-small">Loading work cycle trace…</span>
      </div>
    );
  }
  if (!transcript) {
    return (
      <div className="sd-stage-inner">
        <EmptyResult empty="Execution trace unavailable." />
      </div>
    );
  }

  const st = humanShiftStatus(transcript.shift.status);
  const agentId = normalizeAgentId(transcript.shift.agent_id) ?? transcript.shift.agent_id;
  const actorName = humanActorName(transcript.shift.agent_id, data.agents);
  const cachePct =
    usageTotals.input > 0 ? Math.round((usageTotals.cached / usageTotals.input) * 100) : 0;

  return (
    <div className="sd-stage-inner">
      <div className="sd-identity-hero">
        <div className="sd-agent-identity" style={{ gap: 12 }}>
          <AgentGlyph
            agentId={agentId}
            agents={data.agents}
            size={44}
            state={transcript.shift.status === "running" ? "working" : "ready"}
          />
          <div>
            <div className="sd-section-actions">
              <h1 className="sd-md-h1" style={{ margin: 0 }}>
                {actorName} · Flight Recorder
              </h1>
              <StatusDot
                tone={st.tone}
                label={st.label}
                pulse={transcript.shift.status === "running"}
              />
              {receipt?.no_op && <span className="sd-runtime-chip">NO_OP</span>}
              {transcript.shift.repo_before_sha && transcript.shift.repo_after_sha && (
                <span className="sd-runtime-chip">
                  {transcript.shift.repo_before_sha.slice(0, 7)} →{" "}
                  {transcript.shift.repo_after_sha.slice(0, 7)}
                </span>
              )}
            </div>
            <span className="sd-muted-small sd-tabular">
              Started {formatNsDateTime(transcript.shift.started_at_ns)}
              {transcript.shift.finished_at_ns
                ? ` · Finished ${formatNsDateTime(transcript.shift.finished_at_ns)}`
                : " · In progress"}
              {receipt ? ` · ${receipt.session_scope}` : ""}
            </span>
          </div>
        </div>

        <button
          type="button"
          className="sd-mini-btn"
          onClick={() => openEmployeeDesk(agentId)}
        >
          Open {actorName}&apos;s desk
        </button>
      </div>

      {receipt?.outcome_summary && (
        <div className="sd-card-block" style={{ padding: "12px 16px" }}>
          <span className="sd-section-title">Cycle outcome summary</span>
          <p className="sd-md-para">{receipt.outcome_summary}</p>
        </div>
      )}

      {transcript.shift.error_code && (
        <Notice tone="danger" title="Cycle ended with error">
          Error code: {transcript.shift.error_code}
        </Notice>
      )}

      <div className="sd-kpi-strip">
        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">LLM turns</span>
          <span className="sd-kpi-val sd-tabular">{usageTotals.requests}</span>
        </div>
        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Tokens (In / Out)</span>
          <span className="sd-kpi-val sd-tabular">
            {formatCompactTokens(usageTotals.input)} / {formatCompactTokens(usageTotals.output)}
          </span>
        </div>
        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Cache hit · Peak context</span>
          <span className="sd-kpi-val sd-tabular">
            {cachePct}% · {formatCompactTokens(usageTotals.peakContext)}
          </span>
          <div className="sd-seg-compact" style={{ marginTop: 4 }}>
            <Progress
              label={`Cache hit ${cachePct}%`}
              presentation="segmented"
              segments={10}
              value={cachePct}
              max={100}
            />
          </div>
        </div>
        <div className="sd-kpi-cell">
          <span className="sd-kpi-label">Observed spend</span>
          <span className="sd-kpi-val sd-tabular">
            {formatMinorAmount(usageTotals.apiCost, "USD", 6)}
          </span>
        </div>
      </div>

      {/* 2-Column Borderless Trace Explorer (-Z Span List | +Z Inspector) */}
      <section style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div>
          <SegmentedTabs
            label="Span filter"
            size="compact"
            value={spanFilter}
            onChange={setSpanFilter}
            options={[
              { value: "all", label: "All steps", count: spans.length },
              {
                value: "mutating",
                label: "Mutating",
                count: spans.filter((s) => s.mutating).length,
              },
              {
                value: "flagged",
                label: "Flagged",
                count: spans.filter((s) => s.flagged).length,
              },
            ]}
          />
        </div>

        {filteredSpans.length === 0 ? (
          <div className="sd-card-block" style={{ padding: 24 }}>
            <EmptyResult empty="No execution spans recorded in this filter." />
          </div>
        ) : (
          <div style={{ display: "grid", gridTemplateColumns: "312px minmax(0, 1fr)", gap: 8 }}>
            <div
              style={{
                borderRadius: "var(--yg-radius-panel)",
                background: "var(--yg-z-recessed)",
                padding: 8,
                maxBlockSize: 380,
                overflowY: "auto",
                display: "flex",
                flexDirection: "column",
                gap: 2,
              }}
            >
              {filteredSpans.map((sp) => (
                <button
                  key={sp.id}
                  type="button"
                  className="sd-inbox-item"
                  data-selected={activeSpan?.id === sp.id ? "true" : "false"}
                  onClick={() => setSelectedSpanId(sp.id)}
                >
                  <div className="sd-inbox-item-top">
                    <StatusDot
                      tone={sp.flagged ? "danger" : sp.mutating ? "brand" : "success"}
                      label={sp.outcome}
                    />
                    <span className="sd-mono sd-muted-small">{sp.time}</span>
                  </div>
                  <span className="sd-inbox-item-title sd-mono">{sp.title}</span>
                  <span className="sd-inbox-item-sub sd-mono">{sp.resource}</span>
                </button>
              ))}
            </div>

            <div className="sd-card-block" style={{ minWidth: 0 }}>
              {activeSpan ? (
                <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  <div className="sd-attention-top">
                    <span className="sd-label sd-mono">{activeSpan.title}</span>
                    <StatusDot
                      tone={activeSpan.flagged ? "danger" : "success"}
                      label={activeSpan.outcome}
                    />
                  </div>
                  <dl className="sd-impact-dl">
                    <dt>Resource</dt>
                    <dd className="sd-mono">{activeSpan.resource}</dd>
                    <dt>Mutating</dt>
                    <dd>{activeSpan.mutating ? "Yes" : "Read-only"}</dd>
                  </dl>
                  <div className="sd-code-card">
                    <pre className="sd-code-pre">
                      {JSON.stringify(activeSpan.payload, null, 2)}
                    </pre>
                  </div>
                </div>
              ) : null}
            </div>
          </div>
        )}
      </section>

      {diffText && (
        <section>
          <div className="sd-section-head">
            <span className="sd-section-title">Repository changes produced</span>
          </div>
          <DiffViewer diff={diffText} />
        </section>
      )}
    </div>
  );
}
