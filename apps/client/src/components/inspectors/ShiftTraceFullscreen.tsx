import {
  Badge,
  Button,
  CodeBlock,
  EmptyResult,
  List,
  ListRow,
  Notice,
  Progress,
  Status,
  Tabs,
} from "@openboa/yogurt";
import { DiffViewer } from "@openboa/yogurt/agent-kit";
import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { isAbortError, type SourdoughAdminClient } from "../../api/client";
import type { AgentItem, ShiftTranscript } from "../../api/types";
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
import { SHIFT_TRACE_QUERY_ROOT } from "../../state/queryKeys";
import { AgentGlyph } from "../../ui/AgentGlyph";
import styles from "./ShiftTraceFullscreen.module.css";

type SpanFilter = "all" | "mutating" | "flagged";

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

interface ShiftTracePayload {
  transcript: ShiftTranscript;
  diffText: string | null;
}

function isSpanFilter(value: string): value is SpanFilter {
  return value === "all" || value === "mutating" || value === "flagged";
}

async function loadShiftTrace(
  client: SourdoughAdminClient,
  shiftId: string,
  signal?: AbortSignal,
): Promise<ShiftTracePayload> {
  const reqOpts = signal ? { signal } : undefined;
  const transcript = await client.getShiftTranscript(shiftId, reqOpts);
  const before = transcript.shift.repo_before_sha;
  const after = transcript.shift.repo_after_sha;
  if (!before || !after || before === after) {
    return { transcript, diffText: null };
  }
  const diffRes = await client
    .diffRepo(before, after, "", reqOpts)
    .catch(() => ({ diff: "", truncated: false }));
  return { transcript, diffText: diffRes.diff };
}

function buildTraceSpans(transcript: ShiftTranscript): SpanRow[] {
  const receipt = transcript.receipt ?? transcript.shift.receipt ?? null;
  const list: SpanRow[] = [];
  const receiptActions = receipt?.actions ?? [];
  receiptActions.forEach((act, idx) => {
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
}

function computeUsageTotals(transcript: ShiftTranscript | null) {
  const receipt = transcript?.receipt ?? transcript?.shift.receipt ?? null;
  const rows = transcript?.usage ?? [];
  const input = receipt?.input_tokens ?? rows.reduce((sum, u) => sum + u.input_tokens, 0);
  const output = receipt?.output_tokens ?? rows.reduce((sum, u) => sum + u.output_tokens, 0);
  const cached = receipt?.cached_tokens ?? rows.reduce((sum, u) => sum + (u.cached_tokens ?? 0), 0);
  const peakContext =
    receipt?.peak_context_tokens ??
    rows.reduce((mx, u) => Math.max(mx, u.peak_context_tokens ?? 0), 0);
  const requests =
    receipt?.llm_requests ?? rows.reduce((sum, u) => sum + (u.request_count ?? 1), 0);
  const apiCost = rows.reduce(
    (sum, u) => sum + (u.billing_mode === "api_usage" ? (u.cost_minor ?? 0) : 0),
    0,
  );
  return { requests, input, output, cached, peakContext, apiCost };
}

function TraceSpanInspector({
  spans,
  filteredSpans,
  spanFilter,
  activeSpan,
  onFilterChange,
  onSelectSpan,
}: {
  spans: readonly SpanRow[];
  filteredSpans: readonly SpanRow[];
  spanFilter: SpanFilter;
  activeSpan: SpanRow | null;
  onFilterChange: (next: SpanFilter) => void;
  onSelectSpan: (id: string) => void;
}) {
  return (
    <section className="sd-stack-8">
      <div>
        <Tabs
          label="Span filter"
          presentation="pill"
          value={spanFilter}
          onValueChange={(next) => {
            if (isSpanFilter(next)) onFilterChange(next);
          }}
          items={[
            { id: "all", label: "All steps", count: spans.length },
            {
              id: "mutating",
              label: "Mutating",
              count: spans.filter((s) => s.mutating).length,
            },
            {
              id: "flagged",
              label: "Flagged",
              count: spans.filter((s) => s.flagged).length,
            },
          ]}
        />
      </div>

      {filteredSpans.length === 0 ? (
        <div className="sd-card-block sd-p-24">
          <EmptyResult empty="No execution spans recorded in this filter." />
        </div>
      ) : (
        <div className={styles.spanGrid}>
          <div className={styles.spanListRail}>
            <List label="Execution spans">
              {filteredSpans.map((sp) => (
                <ListRow
                  key={sp.id}
                  title={sp.title}
                  description={sp.resource}
                  current={activeSpan?.id === sp.id}
                  leading={
                    <Status
                      tone={sp.flagged ? "danger" : sp.mutating ? "brand" : "success"}
                      dotOnly
                      label={sp.outcome}
                    />
                  }
                  trailing={<span className="sd-mono sd-muted-small">{sp.time}</span>}
                  onActivate={() => onSelectSpan(sp.id)}
                />
              ))}
            </List>
          </div>

          <div className="sd-card-block sd-min-w-0">
            {activeSpan ? (
              <div className="sd-stack-10">
                <div className="sd-attention-top">
                  <span className="sd-label sd-mono">{activeSpan.title}</span>
                  <Status tone={activeSpan.flagged ? "danger" : "success"}>
                    {activeSpan.outcome}
                  </Status>
                </div>
                <dl className="sd-impact-dl">
                  <dt>Resource</dt>
                  <dd className="sd-mono">{activeSpan.resource}</dd>
                  <dt>Mutating</dt>
                  <dd>{activeSpan.mutating ? "Yes" : "Read-only"}</dd>
                </dl>
                <CodeBlock language="json" code={JSON.stringify(activeSpan.payload, null, 2)} />
              </div>
            ) : null}
          </div>
        </div>
      )}
    </section>
  );
}

function ShiftTraceHero({
  transcript,
  agents,
  onOpenEmployeeDesk,
}: {
  transcript: ShiftTranscript;
  agents: readonly AgentItem[];
  onOpenEmployeeDesk: (agentId: string) => void;
}) {
  const receipt = transcript.receipt ?? transcript.shift.receipt ?? null;
  const st = humanShiftStatus(transcript.shift.status);
  const agentId = normalizeAgentId(transcript.shift.agent_id) ?? transcript.shift.agent_id;
  const actorName = humanActorName(transcript.shift.agent_id, agents);

  return (
    <div className="sd-identity-hero">
      <div className="sd-agent-identity sd-gap-12">
        <AgentGlyph
          agentId={agentId}
          agents={agents}
          size={44}
          state={transcript.shift.status === "running" ? "working" : "ready"}
        />
        <div className="sd-stack-4 sd-min-w-0">
          <div className="sd-section-actions">
            <h1 className="sd-page-headline sd-m-0">{actorName} · Flight Recorder</h1>
            <Status tone={st.tone} pulse={transcript.shift.status === "running"}>
              {st.label}
            </Status>
            {receipt?.no_op && (
              <Badge tone="neutral" dot={false}>
                NO_OP
              </Badge>
            )}
            {transcript.shift.repo_before_sha && transcript.shift.repo_after_sha && (
              <Badge tone="neutral" dot={false}>
                {transcript.shift.repo_before_sha.slice(0, 7)} →{" "}
                {transcript.shift.repo_after_sha.slice(0, 7)}
              </Badge>
            )}
          </div>
          <div className="sd-muted-small sd-tabular">
            Started {formatNsDateTime(transcript.shift.started_at_ns)}
            {transcript.shift.finished_at_ns
              ? ` · Finished ${formatNsDateTime(transcript.shift.finished_at_ns)}`
              : " · In progress"}
            {receipt ? ` · ${receipt.session_scope}` : ""}
          </div>
        </div>
      </div>

      <Button size="compact" emphasis="soft" onClick={() => onOpenEmployeeDesk(agentId)}>
        Open {actorName}&apos;s desk
      </Button>
    </div>
  );
}

export function ShiftTraceFullscreen({ shiftId }: { shiftId: string }) {
  const { baseUrl, client, data, openEmployeeDesk, pushToast } = useCompany();
  const [spanFilter, setSpanFilter] = useState<SpanFilter>("all");
  const [selectedSpanId, setSelectedSpanId] = useState<string | null>(null);
  const instanceId = data.status?.instance_id ?? "";

  const traceQuery = useQuery({
    queryKey: [...SHIFT_TRACE_QUERY_ROOT, baseUrl, instanceId, shiftId] as const,
    queryFn: async ({ signal }) => {
      if (!client) throw new Error("Client unavailable");
      try {
        return await loadShiftTrace(client, shiftId, signal);
      } catch (err) {
        if (!isAbortError(err)) {
          pushToast(err instanceof Error ? err.message : "Could not load execution trace.");
        }
        throw err;
      }
    },
    enabled: Boolean(client),
    staleTime: 0,
  });

  const transcript = traceQuery.data?.transcript ?? null;
  const diffText = traceQuery.data?.diffText ?? null;
  const receipt = transcript?.receipt ?? transcript?.shift.receipt ?? null;

  const usageTotals = useMemo(() => computeUsageTotals(transcript), [transcript]);
  const spans = useMemo(() => (transcript ? buildTraceSpans(transcript) : []), [transcript]);

  const filteredSpans = useMemo(
    () =>
      spans.filter((sp) => {
        if (spanFilter === "mutating") return sp.mutating;
        if (spanFilter === "flagged") return sp.flagged;
        return true;
      }),
    [spanFilter, spans],
  );

  const activeSpan = filteredSpans.find((s) => s.id === selectedSpanId) ?? filteredSpans[0] ?? null;

  if (traceQuery.isPending) {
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

  const cachePct =
    usageTotals.input > 0 ? Math.round((usageTotals.cached / usageTotals.input) * 100) : 0;

  return (
    <div className="sd-stage-inner">
      <ShiftTraceHero
        transcript={transcript}
        agents={data.agents}
        onOpenEmployeeDesk={openEmployeeDesk}
      />

      {receipt?.outcome_summary && (
        <div className="sd-card-block sd-pad-card">
          <span className="sd-section-title">Cycle outcome summary</span>
          <p className="sd-muted-small sd-m-0 sd-mt-6 sd-text-primary">{receipt.outcome_summary}</p>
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
          <div className="sd-seg-compact sd-mt-4">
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

      <TraceSpanInspector
        spans={spans}
        filteredSpans={filteredSpans}
        spanFilter={spanFilter}
        activeSpan={activeSpan}
        onFilterChange={setSpanFilter}
        onSelectSpan={setSelectedSpanId}
      />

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
