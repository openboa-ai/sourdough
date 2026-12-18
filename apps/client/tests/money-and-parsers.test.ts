import assert from "node:assert/strict";
import test from "node:test";
import {
  parseAgentList,
  parseBriefingSnapshot,
  parseEventEnvelope,
  parseWorkList,
} from "../src/api/types.ts";
import { formatLosslessJson, formatMicrosUsd, formatShortTimestamp } from "../src/shared/money.ts";

test("formatMicrosUsd uses exact integer micro-USD formatting without float drift", () => {
  assert.equal(formatMicrosUsd(0), "$0.00");
  assert.equal(formatMicrosUsd(1), "$0.000001");
  assert.equal(formatMicrosUsd(7_080), "$0.00708");
  assert.equal(formatMicrosUsd(42_500), "$0.04");
  assert.equal(formatMicrosUsd(45_000), "$0.05");
  assert.equal(formatMicrosUsd(3_567_100), "$3.57");
  assert.equal(formatMicrosUsd(1_234_567_890_000), "$1,234,567.89");
  assert.equal(formatMicrosUsd(-250_000), "\u2212$0.25");
  assert.equal(formatMicrosUsd(Number.NaN), "Unavailable");
  assert.equal(formatMicrosUsd(1.5), "Unavailable");
});

test("formatShortTimestamp formats valid ISO timestamps and preserves fallback", () => {
  assert.equal(formatShortTimestamp(null), "\u2014");
  assert.equal(formatShortTimestamp("2026-12-18T16:32:40Z"), "2026-12-18 16:32 UTC");
});

test("formatLosslessJson preserves integers above Number.MAX_SAFE_INTEGER verbatim", () => {
  const formatted = formatLosslessJson('{"amount_micros":9007199254740993,"note":"a:b,c"}');
  assert.match(formatted, /9007199254740993/);
  assert.match(formatted, /"a:b,c"/);
});

test("boundary parsers validate canonical Briefing snapshots including nullable proposal work_id", () => {
  const briefing = parseBriefingSnapshot({
    company_id: "cmp_01",
    company_name: "Acme Autonomous",
    status: "active",
    pause_reason: null,
    presence: "waiting_on_you",
    pending_proposals: [
      {
        proposal_id: "prp_01",
        work_id: "wrk_01",
        run_id: "run_01",
        agent_id: "agt_01",
        external_action_id: "act_01",
        dedup_key: null,
        stop_kind: "financial_threshold",
        action_kind: "external_action",
        title: "Approve vendor wire",
        summary: "Transfer $250.00 to vendor",
        payload_json: '{"amount_micros":250000000}',
        payload_sha256: "a".repeat(64),
        status: "pending",
        resolution_note: null,
        fulfillment_status: "none",
        created_at: "2026-12-18T16:00:00Z",
        resolved_at: null,
      },
      {
        proposal_id: "prp_02",
        work_id: null,
        run_id: null,
        agent_id: null,
        external_action_id: null,
        dedup_key: null,
        stop_kind: "authority_expansion",
        action_kind: "decision",
        title: "Raise monthly financial cap",
        summary: "Company-level proposal without an attached work item",
        payload_json: '{"cap_micros":500000000}',
        payload_sha256: "b".repeat(64),
        status: "pending",
        resolution_note: null,
        fulfillment_status: "none",
        created_at: "2026-12-18T16:05:00Z",
        resolved_at: null,
      },
    ],
    completed_work: [
      {
        work_id: "wrk_00",
        title: "Daily close check",
        completed_at: "2026-12-18T15:00:00Z",
      },
    ],
    counts: { running: 1, waiting: 2, open_board: 0 },
    spend: {
      day_key: "2026-12-18",
      month_key: "2026-12",
      daily_spent_micros: 1_500_000,
      monthly_spent_micros: 12_340_000,
      financial_committed_micros: 250_000_000,
    },
  });
  assert.equal(briefing.company_name, "Acme Autonomous");
  assert.equal(briefing.pending_proposals.length, 2);
  assert.equal(briefing.pending_proposals[1]?.work_id, null);
  assert.equal(briefing.spend.daily_spent_micros, 1_500_000);

  assert.throws(() => parseBriefingSnapshot({ company_id: "cmp_01" }), /Briefing arrays missing/);
});

test("work, agent, and SSE boundary parsers validate canonical server envelopes", () => {
  const works = parseWorkList({
    items: [
      {
        work_id: "wrk_01",
        title: "Daily reconciliation",
        status: "running",
        agent_id: "agt_01",
        priority: 2,
        updated_at: "2026-12-18T16:10:00Z",
        completed_at: null,
      },
    ],
  });
  assert.equal(works.length, 1);
  assert.equal(works[0]?.priority, 2);

  const agents = parseAgentList({
    items: [
      {
        agent_id: "agt_01",
        slug: "analyst",
        name: "Analyst",
        status: "active",
        harness: "codex",
        model: "gpt-6-luna",
      },
    ],
  });
  assert.equal(agents[0]?.slug, "analyst");

  const ev = parseEventEnvelope(
    "42",
    JSON.stringify({
      event_type: "proposal.created",
      occurred_at: "2026-12-18T16:01:00Z",
      payload: { proposal_id: "prp_01", meta: { count: 2 } },
    }),
  );
  assert.equal(ev?.event_id, "42");
  assert.equal(ev?.cursor_id, "42");
  assert.equal(ev?.event_type, "proposal.created");
  assert.match(ev?.summary ?? "", /meta=\{"count":2\}/);

  const synthetic = parseEventEnvelope(
    "",
    JSON.stringify({ event_type: "heartbeat", occurred_at: "2026-12-18T16:02:00Z", payload: {} }),
  );
  assert.equal(synthetic?.cursor_id, null);
  assert.equal(parseEventEnvelope("43", "not-json"), null);
});
