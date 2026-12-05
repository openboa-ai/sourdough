import { useEffect, useMemo, useState } from "react";
import {
  AgentAvatar,
  Badge,
  Button,
  DisclosureRow,
  EmptyResult,
  Heading,
  Inline,
  Notice,
  RecordFacts,
  Stack,
  Text,
  Trace,
  type TraceEvent,
} from "@openboa/yogurt";
import type { ShiftTranscript } from "../../api/types";
import { useCompany } from "../../state/companyStore";
import {
  avatarPropsForAgent,
  formatMinorAmount,
  formatNsDateTime,
  formatNsTime,
  formatTokenCount,
  humanActorName,
  humanShiftStatus,
} from "../../state/format";
import { UnifiedDiffViewer } from "./UnifiedDiffViewer";

export function ShiftTraceFullscreen({ shiftId }: { shiftId: string }) {
  const { client, data, openEmployeeDesk, pushToast } = useCompany();
  const [transcript, setTranscript] = useState<ShiftTranscript | null>(null);
  const [diffText, setDiffText] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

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

  // Aggregate ALL usage records across the Shift (REQ-UI-07, ADR-36)
  const receipt = transcript?.receipt ?? transcript?.shift.receipt ?? null;
  const usageTotals = useMemo(() => {
    const rows = transcript?.usage ?? [];
    const input = receipt?.input_tokens ?? rows.reduce((sum, u) => sum + u.input_tokens, 0);
    const output = receipt?.output_tokens ?? rows.reduce((sum, u) => sum + u.output_tokens, 0);
    const cached =
      receipt?.cached_tokens ?? rows.reduce((sum, u) => sum + (u.cached_tokens ?? 0), 0);
    const reasoning =
      receipt?.reasoning_tokens ?? rows.reduce((sum, u) => sum + (u.reasoning_tokens ?? 0), 0);
    const peakContext =
      receipt?.peak_context_tokens ??
      rows.reduce((mx, u) => Math.max(mx, u.peak_context_tokens ?? 0), 0);
    const requests =
      receipt?.llm_requests ?? rows.reduce((sum, u) => sum + (u.request_count ?? 1), 0);
    const apiCost = rows.reduce(
      (sum, u) => sum + (u.billing_mode === "api_usage" ? u.cost_minor ?? 0 : 0),
      0,
    );
    const models = Array.from(new Set(rows.map((u) => `${u.provider}/${u.model}`)));
    return {
      count: rows.length,
      requests,
      input,
      output,
      cached,
      reasoning,
      peakContext,
      apiCost,
      models,
    };
  }, [transcript, receipt]);

  const traceEvents: TraceEvent[] = useMemo(() => {
    if (!transcript) return [];
    const evs: TraceEvent[] = [];
    if (receipt && receipt.actions.length > 0) {
      receipt.actions.forEach((act, idx) => {
        evs.push({
          id: `rcp-act-${idx}`,
          index: `#${idx + 1}`,
          title: `${act.action}${act.mutating ? " (mutating)" : ""} · ${act.outcome}`,
          state: act.outcome === "allowed" ? "complete" : "flagged",
          detail: [act.resource || "*", act.error_code ? `error: ${act.error_code}` : ""]
            .filter(Boolean)
            .join(" · "),
        });
      });
    } else {
      transcript.session_entries.forEach((s, idx) => {
        evs.push({
          id: `sess-${idx}`,
          index: formatNsTime(s.occurred_at_ns),
          title: s.kind.replace(/_/g, " "),
          state: s.kind.includes("fail") || s.kind.includes("error") ? "flagged" : "complete",
          detail: JSON.stringify(s.data, null, 2),
        });
      });
    }
    transcript.audit_entries.forEach((a) => {
      evs.push({
        id: a.audit_id,
        index: formatNsTime(a.occurred_at_ns),
        title: `${a.action} · ${a.outcome}`,
        state: a.outcome === "allowed" ? "complete" : "flagged",
        detail: `${a.resource} (${a.reason_code})`,
      });
    });
    return evs;
  }, [transcript, receipt]);

  if (loading) return <Text variant="help">Loading work cycle trace...</Text>;
  if (!transcript) return <EmptyResult empty="Execution trace unavailable." />;

  const st = humanShiftStatus(transcript.shift.status);
  const actorName = humanActorName(transcript.shift.agent_id, data.agents);

  return (
    <Stack gap={16}>
      <Inline justify="between" align="center" gap={12} wrap>
        <Inline gap={12} align="center">
          <AgentAvatar
            {...avatarPropsForAgent(transcript.shift.agent_id, data.agents)}
            size={34}
            state={transcript.shift.status === "running" ? "working" : "ready"}
          />
          <Stack gap={2}>
            <Heading level={2}>{actorName} · Execution Trace</Heading>
            <Text variant="help" className="sd-tabular">
              Started {formatNsDateTime(transcript.shift.started_at_ns)}
              {transcript.shift.finished_at_ns
                ? ` · Finished ${formatNsDateTime(transcript.shift.finished_at_ns)}`
                : " · In progress"}
              {receipt ? ` · scope ${receipt.session_scope} (${receipt.shift_kind})` : ""}
            </Text>
          </Stack>
        </Inline>
        <Inline gap={8} align="center">
          {receipt?.no_op && (
            <Badge tone="neutral" dot={false}>
              NO_OP
            </Badge>
          )}
          <Badge tone={st.tone} dot={false}>
            {st.label}
          </Badge>
          <Button
            size="compact"
            emphasis="soft"
            onClick={() => openEmployeeDesk(transcript.shift.agent_id)}
          >
            Employee desk
          </Button>
        </Inline>
      </Inline>

      {receipt?.outcome_summary && (
        <Notice tone="neutral" title="Shift Receipt Summary">
          {receipt.outcome_summary}
        </Notice>
      )}

      {transcript.shift.error_code && (
        <Notice tone="danger" title="Cycle ended with error">
          Error code: {transcript.shift.error_code}
        </Notice>
      )}

      <RecordFacts
        source={usageTotals.models.join(", ") || "No metered LLM calls"}
        asOf={`${usageTotals.requests} LLM turn(s) · ${usageTotals.count} record(s)`}
        facts={[
          {
            id: "tokens",
            label: "Total Tokens (In / Out)",
            value: `${formatTokenCount(usageTotals.input)} / ${formatTokenCount(usageTotals.output)}`,
          },
          {
            id: "cached",
            label: "Cached / Peak Context",
            value: `${formatTokenCount(usageTotals.cached)} / ${formatTokenCount(usageTotals.peakContext)}`,
          },
          {
            id: "cost",
            label: "Observed AI Spend",
            value: formatMinorAmount(usageTotals.apiCost, "USD", 6),
          },
          {
            id: "commit",
            label: "Repository Commit / Branches",
            value:
              receipt && receipt.branches_pushed.length > 0
                ? receipt.branches_pushed.join(", ")
                : transcript.shift.repo_after_sha?.slice(0, 8) ?? "No commit",
          },
        ]}
      />

      {diffText && (
        <Stack gap={8}>
          <Text variant="cap">Repository Changes Produced</Text>
          <UnifiedDiffViewer diff={diffText} />
        </Stack>
      )}

      <Stack gap={8}>
        <Text variant="cap">Recorded Execution Steps &amp; Actions ({traceEvents.length})</Text>
        {traceEvents.length === 0 ? (
          <EmptyResult empty="No detailed session steps recorded for this cycle." />
        ) : (
          <Trace label="Execution trace" events={traceEvents} />
        )}
      </Stack>

      <DisclosureRow label="Technical provenance">
        <dl className="sd-impact-dl">
          <dt>Shift ID</dt>
          <dd className="sd-tabular">{transcript.shift.shift_id}</dd>
          <dt>Fencing token</dt>
          <dd className="sd-tabular">{transcript.shift.fencing_token}</dd>
          <dt>Before SHA</dt>
          <dd className="sd-tabular">{transcript.shift.repo_before_sha ?? "—"}</dd>
          <dt>After SHA</dt>
          <dd className="sd-tabular">{transcript.shift.repo_after_sha ?? "—"}</dd>
        </dl>
      </DisclosureRow>
    </Stack>
  );
}
