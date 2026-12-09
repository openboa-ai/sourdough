import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import type {
  ApprovalItem,
  BriefingItem,
  CompanyReadinessReportDto,
  CompanyScorecardResponse,
  OperationalSignalItem,
} from "../api/types";

function jsonResp(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": status >= 400 ? "application/problem+json" : "application/json",
    },
  });
}

function makeLiveReadinessReport(): CompanyReadinessReportDto {
  return {
    level: "L4",
    level_label: "Optimized",
    overall_score: 0.85,
    live_gate_ready: false,
    evaluated_at_ns: 1_700_000_000_000_000_000,
    pillars: [
      {
        pillar_id: "charter_authority",
        title: "Charter, Authority & Protected Boundaries",
        passed: 3,
        failed: 0,
        skipped: 0,
        score: 1,
      },
      {
        pillar_id: "verification_review",
        title: "Verification & Independent Review Gates",
        passed: 2,
        failed: 1,
        skipped: 1,
        score: 0.67,
      },
      {
        pillar_id: "connector_egress",
        title: "Connector & Egress Hygiene",
        passed: 2,
        failed: 0,
        skipped: 0,
        score: 1,
      },
      {
        pillar_id: "observability_health",
        title: "Observability, Health & Alerting",
        passed: 2,
        failed: 0,
        skipped: 0,
        score: 1,
      },
      {
        pillar_id: "economics_budgets",
        title: "Economics, Budgets & External Pace Controls",
        passed: 2,
        failed: 0,
        skipped: 0,
        score: 1,
      },
      {
        pillar_id: "memory_skills",
        title: "Institutional Memory & Skill Hygiene",
        passed: 2,
        failed: 0,
        skipped: 0,
        score: 1,
      },
      {
        pillar_id: "work_discipline",
        title: "Work Discovery, Decomposition & Validation Discipline",
        passed: 2,
        failed: 0,
        skipped: 0,
        score: 1,
      },
      {
        pillar_id: "runtime_portability",
        title: "Runtime & Portability Sovereignty",
        passed: 2,
        failed: 0,
        skipped: 0,
        score: 1,
      },
    ],
    levels: [
      {
        level: "L1",
        label: "Bootstrapped",
        passed: 4,
        failed: 0,
        skipped: 0,
        danger_failures: 0,
        score: 1,
        unlocked: true,
      },
      {
        level: "L2",
        label: "Sandboxed",
        passed: 4,
        failed: 0,
        skipped: 0,
        danger_failures: 0,
        score: 1,
        unlocked: true,
      },
      {
        level: "L3",
        label: "Standardized",
        passed: 4,
        failed: 0,
        skipped: 0,
        danger_failures: 0,
        score: 1,
        unlocked: true,
      },
      {
        level: "L4",
        label: "Optimized",
        passed: 4,
        failed: 0,
        skipped: 0,
        danger_failures: 0,
        score: 1,
        unlocked: true,
      },
      {
        level: "L5",
        label: "Live-Ready",
        passed: 1,
        failed: 1,
        skipped: 1,
        danger_failures: 1,
        score: 0.5,
        unlocked: false,
      },
    ],
    checks: [
      {
        check_id: "charter_present",
        pillar_id: "charter_authority",
        level: "L1",
        scope: "company",
        mode: "deterministic",
        status: "passed",
        severity: "danger",
        title: "Company CHARTER.md authored",
        detail: "CHARTER.md present (280 chars).",
        target_path: "CHARTER.md",
        remediation_prompt: "",
      },
      {
        check_id: "l5_checks_manifest",
        pillar_id: "verification_review",
        level: "L5",
        scope: "company",
        mode: "deterministic",
        status: "failed",
        severity: "danger",
        title: "Production merge checks manifest defined",
        detail: "Missing .sourdough/checks.json verification gate on main.",
        target_path: ".sourdough/checks.json",
        remediation_prompt: "Create .sourdough/checks.json on main.",
      },
      {
        check_id: "l5_semantic_review_quality",
        pillar_id: "verification_review",
        level: "L5",
        scope: "company",
        mode: "semantic",
        status: "skipped",
        severity: "warning",
        title: "Semantic review rubric calibrated",
        detail: "Semantic grader disabled in offline check mode.",
        target_path: "",
        remediation_prompt: "",
      },
    ],
    custom_criteria: [
      {
        check_id: "custom:runbook_present",
        pillar_id: "custom",
        level: "L5",
        scope: "company",
        mode: "deterministic",
        status: "failed",
        severity: "warning",
        title: "Board incident runbook documented",
        detail: "docs/runbook.md not yet published.",
        target_path: "docs/runbook.md",
        remediation_prompt: "Publish incident runbook.",
      },
    ],
    custom_summary: {
      total: 1,
      passed: 0,
      failed: 1,
      skipped: 0,
      score: 0,
    },
    coverage: { status: "complete", reasons: [], omitted_counts: {} },
  };
}

function makeEffectivenessV2Scorecard(options?: {
  partialCoverage?: boolean;
  emptyThroughput?: boolean;
}): CompanyScorecardResponse {
  return {
    window_days: 7,
    since_ns: 1_699_400_000_000_000_000,
    until_ns: 1_700_000_000_000_000_000,
    scope: "company",
    coverage: options?.emptyThroughput
      ? { status: "unknown", reasons: ["no_observations"], omitted_counts: {} }
      : options?.partialCoverage
        ? {
            status: "partial",
            reasons: ["shifts_limit_reached:5000"],
            omitted_counts: { shelf_life_followups: 4 },
          }
        : { status: "complete", reasons: [], omitted_counts: {} },
    company_totals: {
      shifts_total: 12,
      shifts_succeeded: 11,
      shift_success_rate: 0.9167,
      error_counts_by_code: {},
      noop_shifts: 1,
      noop_ratio: 0.0833,
      total_llm_requests: 36,
      avg_llm_requests_per_shift: 3,
      total_input_tokens: 180_000,
      total_output_tokens: 40_000,
      total_cached_tokens: 126_000,
      cache_hit_ratio: 0.7,
      api_cost_minor: 6_400_000,
      direct_work_tokens: 190_000,
      all_in_tokens_per_completed_work: 55_000,
      policy_denials: 1,
      thrashing_count: 0,
      works_completed: 4,
      first_pass_review_rate: 0.75,
      avg_review_rounds: 1.25,
      escalation_rate: 0.08,
      outcome_verdicts: { met: 3, exceeded: 1 },
      reviews_completed: 4,
      changes_requested_rate: 0.25,
      post_merge_miss_rate: 0,
      elicitation_turnaround_s: 45,
    },
    by_agent: [],
    throughput: options?.emptyThroughput
      ? {
          cycle_time_p50_s: null,
          cycle_time_p90_s: null,
          autonomy_ratio: null,
          board_elicitations: 0,
          verified_outcomes: 0,
          cost_per_verified_outcome_minor: null,
          deliverable_shelf_life_days: null,
        }
      : {
          cycle_time_p50_s: 1800,
          cycle_time_p90_s: 7200,
          autonomy_ratio: 5.5,
          board_elicitations: 2,
          verified_outcomes: 4,
          cost_per_verified_outcome_minor: 1_600_000,
          deliverable_shelf_life_days: 6.2,
        },
    strategic_output: {
      by_intent: {
        core_value_delivery: { count: 6, share: 0.5, tokens: 110_000, api_cost_minor: 3_200_000 },
        research_and_experimentation: {
          count: 1,
          share: 0.0833,
          tokens: 20_000,
          api_cost_minor: 600_000,
        },
        quality_and_verification: {
          count: 2,
          share: 0.1667,
          tokens: 35_000,
          api_cost_minor: 1_000_000,
        },
        ops_and_maintenance: { count: 1, share: 0.0833, tokens: 15_000, api_cost_minor: 400_000 },
        org_and_tooling: { count: 1, share: 0.0833, tokens: 20_000, api_cost_minor: 600_000 },
        incident_recovery: { count: 0, share: 0, tokens: 0, api_cost_minor: 0 },
        governance_and_compliance: { count: 0, share: 0, tokens: 0, api_cost_minor: 0 },
        noise_or_thrash: { count: 1, share: 0.0833, tokens: 20_000, api_cost_minor: 600_000 },
      },
      noise_ratio: 0.0833,
      charter_alignment_note:
        "Core + research share=58%, noise=8%; 4/4 completed deliverable(s) align with CHARTER.md terms.",
    },
    attribution: {
      daily_cash_spend_minor: 6_400_000,
      daily_spend_by_day: [{ day: "2026-12-09", api_cost_minor: 6_400_000, tokens_total: 220_000 }],
      initiatives: [
        {
          work_id: "wrk_init_1",
          title: "Automate Quarterly Close",
          unique_shift_count: 7,
          tokens_total: 145_000,
          api_cost_minor: 4_200_000,
          outcome_status: "met",
          children_done: 3,
          children_total: 4,
        },
      ],
      outcome_attribution: {
        met: {
          work_count: 3,
          unique_shift_count: 8,
          tokens_total: 160_000,
          api_cost_minor: 4_800_000,
        },
      },
    },
    router_and_cache: {
      cache_hit_ratio: 0.72,
      total_cached_tokens: 129_600,
      total_input_tokens: 180_000,
      by_router_reason: {
        high_reasoning_planning: {
          records: 5,
          requests: 15,
          input_tokens: 100_000,
          output_tokens: 25_000,
          cached_tokens: 75_000,
          api_cost_minor: 4_000_000,
          cache_hit_ratio: 0.75,
        },
      },
    },
  };
}

interface MockServerOptions {
  readinessStatus?: number;
  readinessReport?: CompanyReadinessReportDto;
  assignFixDeduplicated?: boolean;
  assignFixStatus?: number;
  scorecard?: CompanyScorecardResponse;
  signalsStatus?: number;
  signals?: OperationalSignalItem[];
  signalsCoverage?: Record<string, unknown>;
  ackSignalStatus?: number;
  approvals?: ApprovalItem[];
  decideExecutionError?: string | null;
  decideStatus?: number;
  briefings?: BriefingItem[];
  repoFiles?: Array<{ path: string; kind: string; size_bytes: number }>;
}

const activeSseClosers: Array<() => void> = [];

function createIntelligenceFetchMock(opts: MockServerOptions = {}) {
  const encoder = new TextEncoder();
  let sseController: ReadableStreamDefaultController<Uint8Array> | null = null;
  let signals: OperationalSignalItem[] = [...(opts.signals ?? [])];
  let approvals: ApprovalItem[] = [...(opts.approvals ?? [])];
  const assignFixCalls: Array<{ check_id: string; assignee_id?: string | null }> = [];
  const signalQueryStatuses: Array<string | null> = [];
  const ackCalls: string[] = [];
  const resolveCalls: Array<{ signalId: string; note: string }> = [];
  const decideCalls: Array<{ approvalId: string; decision: string; note: string }> = [];
  let readinessFetches = 0;
  let signalsFetches = 0;
  let approvalsFetches = 0;

  const pushSseEvent = (id: number, event: string, data: Record<string, unknown>) => {
    if (!sseController) throw new Error("SSE stream has not connected yet");
    sseController.enqueue(
      encoder.encode(`id: ${id}\nevent: ${event}\ndata: ${JSON.stringify(data)}\n\n`),
    );
  };
  const closeSse = () => {
    try {
      sseController?.close();
    } catch {
      // stream already closed
    }
    sseController = null;
  };
  activeSseClosers.push(closeSse);

  const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url =
      typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const parsed = new URL(url);
    const pathname = parsed.pathname;
    const method = (init?.method ?? "GET").toUpperCase();
    const parsedBody =
      typeof init?.body === "string" && init.body.trim()
        ? (JSON.parse(init.body) as Record<string, unknown>)
        : {};

    if (pathname === "/healthz") return jsonResp({ ok: true, service: "sourdough-server" });
    if (pathname === "/v1/admin/events/stream") {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          sseController = controller;
          controller.enqueue(encoder.encode(": connected\n\n"));
        },
        cancel() {
          sseController = null;
        },
      });
      return new Response(stream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      });
    }
    if (pathname === "/v1/admin/status") {
      return jsonResp({
        instance_id: "acme-live",
        agent_count: 2,
        active_pauses: [],
        repo_available: true,
        repo_backend: "local",
        repo_error: null,
      });
    }
    if (pathname === "/v1/admin/overview") {
      return jsonResp({
        instance_id: "acme-live",
        company_name: "Acme Autonomous Co",
        agent_count: 2,
        active_agents: 2,
        active_pauses: [],
        running_shifts: 0,
        pending_board_decisions: 0,
        exception_count: 0,
        unknown_outbox_count: 0,
        escalation_branches_count: 0,
        dead_letter_count: 0,
        blocked_work_count: 0,
        active_alerts: [],
        budget_status: {
          enabled: true,
          day_start_ns: 1_700_000_000_000_000_000,
          resets_at_ns: 1_700_086_400_000_000_000,
          company: {
            tokens_used: 180_000,
            tokens_limit: 500_000,
            usd_used_minor: 6_400_000,
            usd_limit_minor: 20_000_000,
          },
          defaults: {
            daily_token_limit: 250_000,
            daily_usd_limit_minor: 10_000_000,
          },
          by_agent: [],
        },
      });
    }
    if (pathname === "/v1/admin/digest") {
      return jsonResp({
        since_ns: 0,
        until_ns: 1_700_000_000_000_000_000,
        work_completed: 4,
        shifts_completed: 12,
        commits_count: 4,
        highlights: [],
      });
    }
    if (pathname === "/v1/admin/config") {
      return jsonResp({
        base_hash: "cfg_v1",
        config: {
          company: { name: "Acme Autonomous Co", executive_agent_id: "ceo" },
          budgets: { enabled: true },
        },
        json_schema: { type: "object", properties: {} },
        env_overrides: {},
        backend_health: {},
      });
    }
    if (pathname === "/v1/admin/readiness" && method === "GET") {
      readinessFetches += 1;
      if (opts.readinessStatus && opts.readinessStatus >= 400) {
        return jsonResp(
          {
            status: opts.readinessStatus,
            code: "readiness_unavailable",
            detail: "Readiness offline",
          },
          opts.readinessStatus,
        );
      }
      return jsonResp(opts.readinessReport ?? makeLiveReadinessReport());
    }
    if (pathname === "/v1/admin/readiness/assign-fix" && method === "POST") {
      const checkId = String(parsedBody.check_id ?? "");
      assignFixCalls.push({
        check_id: checkId,
        assignee_id: (parsedBody.assignee_id as string | null | undefined) ?? null,
      });
      if (opts.assignFixStatus && opts.assignFixStatus >= 400) {
        return jsonResp(
          {
            status: opts.assignFixStatus,
            code: "precondition_failed",
            detail: `Readiness check '${checkId}' is no longer failing.`,
          },
          opts.assignFixStatus,
        );
      }
      return jsonResp({
        check_id: checkId,
        work_id: checkId.startsWith("custom:") ? "wrk_custom_1" : "wrk_fix_99",
        title: checkId.startsWith("custom:")
          ? "Board incident runbook documented"
          : "Production merge checks manifest defined",
        status: "open",
        assignee_id: "ceo",
        deduplicated: Boolean(opts.assignFixDeduplicated),
      });
    }
    if (pathname === "/v1/admin/signals" && method === "GET") {
      signalsFetches += 1;
      const wantedStatus = parsed.searchParams.get("status");
      signalQueryStatuses.push(wantedStatus);
      if (opts.signalsStatus && opts.signalsStatus >= 400) {
        return jsonResp(
          {
            status: opts.signalsStatus,
            code: "signals_unavailable",
            detail: "Signal store unavailable",
          },
          opts.signalsStatus,
        );
      }
      const filtered = wantedStatus ? signals.filter((s) => s.status === wantedStatus) : signals;
      return jsonResp({
        items: filtered,
        coverage: opts.signalsCoverage ?? { status: "complete", reasons: [], omitted_counts: {} },
      });
    }
    const ackMatch = pathname.match(/^\/v1\/admin\/signals\/([^/]+)\/ack$/);
    if (ackMatch && method === "POST") {
      const signalId = decodeURIComponent(ackMatch[1]!);
      ackCalls.push(signalId);
      if (opts.ackSignalStatus && opts.ackSignalStatus >= 400) {
        signals = signals.filter((s) => s.signal_id !== signalId);
        return jsonResp(
          {
            status: opts.ackSignalStatus,
            code: "precondition_failed",
            detail: `Operational signal '${signalId}' is already resolved.`,
          },
          opts.ackSignalStatus,
        );
      }
      signals = signals.map((s) =>
        s.signal_id === signalId ? { ...s, status: "acked", acked_by: "board:owner" } : s,
      );
      const updated = signals.find((s) => s.signal_id === signalId);
      return jsonResp(updated ?? {});
    }
    const resolveMatch = pathname.match(/^\/v1\/admin\/signals\/([^/]+)\/resolve$/);
    if (resolveMatch && method === "POST") {
      const signalId = decodeURIComponent(resolveMatch[1]!);
      resolveCalls.push({ signalId, note: String(parsedBody.note ?? "") });
      signals = signals.map((s) =>
        s.signal_id === signalId
          ? { ...s, status: "resolved", resolved_at_ns: 1_700_000_005_000_000_000 }
          : s,
      );
      const updated = signals.find((s) => s.signal_id === signalId);
      return jsonResp(updated ?? {});
    }
    if (pathname === "/v1/admin/approvals" && method === "GET") {
      approvalsFetches += 1;
      const wantedStatus = parsed.searchParams.get("status");
      const filtered = wantedStatus
        ? approvals.filter((a) => a.status === wantedStatus)
        : approvals;
      return jsonResp({ items: filtered });
    }
    const decideMatch = pathname.match(/^\/v1\/admin\/approvals\/([^/]+)\/decide$/);
    if (decideMatch && method === "POST") {
      const approvalId = decodeURIComponent(decideMatch[1]!);
      const decision = String(parsedBody.decision ?? "approve");
      const note = String(parsedBody.note ?? "");
      decideCalls.push({ approvalId, decision, note });
      if (opts.decideStatus && opts.decideStatus >= 400) {
        approvals = approvals.filter((a) => a.approval_id !== approvalId);
        return jsonResp(
          {
            status: opts.decideStatus,
            code: "precondition_failed",
            detail: `Approval request '${approvalId}' has expired.`,
          },
          opts.decideStatus,
        );
      }
      const nextStatus = opts.decideExecutionError
        ? "failed"
        : decision === "approve"
          ? "approved"
          : "rejected";
      approvals = approvals.map((a) =>
        a.approval_id === approvalId
          ? { ...a, status: nextStatus, decided_by: "board:owner", decision_note: note }
          : a,
      );
      const updated = approvals.find((a) => a.approval_id === approvalId);
      return jsonResp({
        approval: updated,
        execution_result:
          decision === "approve" && !opts.decideExecutionError ? { executed: true } : null,
        execution_error: opts.decideExecutionError ?? null,
      });
    }
    if (pathname === "/v1/admin/shifts") return jsonResp({ shifts: [], next_cursor: null });
    if (pathname === "/v1/admin/inbox") return jsonResp({ items: [] });
    if (pathname === "/v1/admin/briefings") {
      return jsonResp({ briefings: opts.briefings ?? [], next_cursor: null });
    }
    if (pathname === "/v1/admin/repos/files") {
      return jsonResp({
        ref: "main",
        prefix: "",
        files: opts.repoFiles ?? [
          { path: "CHARTER.md", kind: "file", size_bytes: 280 },
          { path: "agents/ceo/AGENTS.md", kind: "file", size_bytes: 180 },
        ],
      });
    }
    if (pathname === "/v1/admin/repos/file") {
      const requested = parsed.searchParams.get("path") ?? "CHARTER.md";
      return jsonResp({
        path: requested,
        ref: "main",
        content: `# ${requested}\n`,
        size_bytes: requested.length + 3,
        blob_sha: "sha_file_1",
      });
    }
    if (pathname === "/v1/admin/repos/branches") return jsonResp({ prefix: "", branches: [] });
    if (pathname === "/v1/admin/repos/log") return jsonResp({ commits: [] });
    if (pathname === "/v1/admin/connectors") return jsonResp({ connectors: [] });
    if (pathname === "/v1/admin/connectors/catalog") return jsonResp({ adapters: [], presets: [] });
    if (pathname === "/v1/admin/views") return jsonResp({ branch: "main", views: [] });
    if (pathname === "/v1/admin/actions/call" && method === "POST") {
      const action = String(parsedBody.action ?? "");
      const args = (parsedBody.args ?? {}) as Record<string, unknown>;
      if (action === "agent.list") {
        return jsonResp({
          ok: true,
          action,
          data: {
            agents: [
              {
                agent_id: "ceo",
                name: "Chief Executive",
                role: "ceo",
                agent_dir: "agents/ceo",
                mission: "Lead company operations.",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "default",
                status: "active",
              },
              {
                agent_id: "eng",
                name: "Lead Engineer",
                role: "engineer",
                agent_dir: "agents/eng",
                mission: "Maintain checks and reliability.",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "default",
                status: "active",
              },
            ],
          },
        });
      }
      if (action === "company.scorecard") {
        return jsonResp({
          ok: true,
          action,
          data: opts.scorecard ?? makeEffectivenessV2Scorecard({ partialCoverage: true }),
        });
      }
      if (action === "work.list") {
        return jsonResp({ ok: true, action, data: { items: [], next_cursor: null } });
      }
      if (action === "outbox.list") return jsonResp({ ok: true, action, data: { outbox: [] } });
      if (action === "audit.list") return jsonResp({ ok: true, action, data: { entries: [] } });
      if (action === "ledger.accounts")
        return jsonResp({ ok: true, action, data: { accounts: [] } });
      if (action === "ledger.transactions") {
        return jsonResp({ ok: true, action, data: { transactions: [] } });
      }
      if (action === "ledger.report") {
        return jsonResp({
          ok: true,
          action,
          data:
            args.kind === "income_statement"
              ? { kind: "income_statement", by_currency: {} }
              : { kind: "trial_balance", rows: [], totals_by_currency: {}, balanced: true },
        });
      }
      if (action === "usage.report") {
        return jsonResp({
          ok: true,
          action,
          data:
            args.mode === "raw"
              ? { records: [] }
              : {
                  total_records: 0,
                  total_input_tokens: 0,
                  total_output_tokens: 0,
                  total_api_cost_minor: 0,
                },
        });
      }
      if (action === "policy.list" || action === "timer.list") {
        return jsonResp({ ok: true, action, data: { policies: [], bindings: [], timers: [] } });
      }
      return jsonResp({ ok: true, action, data: {} });
    }
    return jsonResp({ ok: true });
  });

  return {
    fetchMock,
    assignFixCalls,
    signalQueryStatuses,
    ackCalls,
    resolveCalls,
    decideCalls,
    pushSseEvent,
    setApprovals: (next: ApprovalItem[]) => {
      approvals = [...next];
    },
    setSignals: (next: OperationalSignalItem[]) => {
      signals = [...next];
    },
    getReadinessFetches: () => readinessFetches,
    getSignalsFetches: () => signalsFetches,
    getApprovalsFetches: () => approvalsFetches,
  };
}

describe("Live Readiness, Effectiveness v2, Durable Operational Signals & Dual-Control Approvals", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem("sourdough.link.baseUrl", "http://127.0.0.1:8080");
    localStorage.setItem("sourdough.sidebar.collapsed", "false");
    window.history.replaceState(null, "", "/");
  });

  afterEach(() => {
    cleanup();
    while (activeSseClosers.length > 0) {
      activeSseClosers.pop()?.();
    }
    window.history.replaceState(null, "", "/");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("renders live Plane 1 CompanyReadinessView (L4 gate locked, 8 pillars, Custom Board Criteria) and assigns fix via POST /v1/admin/readiness/assign-fix", async () => {
    const mock = createIntelligenceFetchMock();
    vi.stubGlobal("fetch", mock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company&tab=readiness");

    render(<App />);

    const view = await screen.findByLabelText("Company readiness maturity");
    await waitFor(() => {
      expect(within(view).getByText("L4 · 85%")).toBeInTheDocument();
      expect(within(view).getByText("L5 Gate Locked")).toBeInTheDocument();
    });

    // 5 gated levels render unlock state and percentage
    const ladder = within(view).getByLabelText("Gated maturity levels");
    expect(within(ladder).getByText("L1")).toBeInTheDocument();
    expect(within(ladder).getByText("L5")).toBeInTheDocument();
    expect(within(ladder).getByText("50%")).toBeInTheDocument();
    expect(within(ladder).getByText("Locked")).toBeInTheDocument();

    // 8 domain-neutral pillars display passed / failed / skipped counts
    const pillarsSection = within(view).getByLabelText("Readiness pillars");
    expect(
      within(pillarsSection).getByText("Verification & Independent Review Gates"),
    ).toBeInTheDocument();
    expect(within(pillarsSection).getByText("2 passed · 1 failed · 1 skipped")).toBeInTheDocument();

    // Skipped semantic check must NOT appear in failing checks list
    const failingSection = within(view).getByLabelText("Failing readiness checks");
    expect(
      within(failingSection).getByText("Production merge checks manifest defined"),
    ).toBeInTheDocument();
    expect(within(failingSection).queryByText("Semantic review rubric calibrated")).toBeNull();

    // Custom Board Criteria renders separately from core L1-L5
    const customSection = within(view).getByLabelText("Custom Board criteria");
    expect(
      within(customSection).getByText("Board incident runbook documented"),
    ).toBeInTheDocument();
    expect(within(customSection).getByText(/Separate from core L1–L5 gate/i)).toBeInTheDocument();

    const fetchesBeforeFix = mock.getReadinessFetches();
    fireEvent.click(within(failingSection).getByRole("button", { name: "Assign Readiness Fix" }));

    await waitFor(() => {
      expect(mock.assignFixCalls).toEqual([{ check_id: "l5_checks_manifest", assignee_id: null }]);
      expect(
        within(failingSection).getByRole("button", { name: "Open wrk_fix_99" }),
      ).toBeInTheDocument();
      expect(mock.getReadinessFetches()).toBeGreaterThan(fetchesBeforeFix);
    });
  });

  it("falls back cleanly with a Notice when GET /v1/admin/readiness is unavailable", async () => {
    const mock = createIntelligenceFetchMock({ readinessStatus: 503 });
    vi.stubGlobal("fetch", mock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company&tab=readiness");

    render(<App />);

    const view = await screen.findByLabelText("Company readiness maturity");
    await waitFor(() => {
      expect(within(view).getByText("Using local readiness projection")).toBeInTheDocument();
      expect(within(view).getByRole("button", { name: "Retry" })).toBeInTheDocument();
    });
  });

  it("renders Effectiveness v2 KPIs, partial coverage notice, 8-intent strategic output, deduplicated initiatives, and durable signals Ack & Resolve", async () => {
    const initialSignals: OperationalSignalItem[] = [
      {
        signal_id: "sig_friction_1",
        category: "friction",
        severity: "warning",
        dedupe_key: "friction:retry_loop",
        resource_ref: "agent:eng",
        status: "open",
        summary: "Repeated merge verification retry loop on eng desk",
        details: {},
        detected_at_ns: 1_700_000_000_000_000_000,
        updated_at_ns: 1_700_000_000_000_000_000,
        acked_by: null,
        resolved_at_ns: null,
      },
      {
        signal_id: "sig_budget_2",
        category: "budget",
        severity: "danger",
        dedupe_key: "budget:daily_cap",
        resource_ref: "budget:company",
        status: "acked",
        summary: "Company daily token budget crossed 90%",
        details: {},
        detected_at_ns: 1_700_000_000_000_000_000,
        updated_at_ns: 1_700_000_000_000_000_000,
        acked_by: "board:owner",
        resolved_at_ns: null,
      },
      {
        signal_id: "sig_resolved_3",
        category: "alert",
        severity: "warning",
        dedupe_key: "alert:old",
        resource_ref: "connectors/old",
        status: "resolved",
        summary: "Already resolved connector warning",
        details: {},
        detected_at_ns: 1_700_000_000_000_000_000,
        updated_at_ns: 1_700_000_000_000_000_000,
        acked_by: "board:owner",
        resolved_at_ns: 1_700_000_001_000_000_000,
      },
    ];

    const mock = createIntelligenceFetchMock({
      scorecard: makeEffectivenessV2Scorecard({ partialCoverage: true }),
      signals: initialSignals,
    });
    vi.stubGlobal("fetch", mock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company&tab=effectiveness");

    render(<App />);

    const eff = await screen.findByLabelText("Company effectiveness and operational signals");
    await waitFor(() => {
      expect(within(eff).getByText("Coverage: partial")).toBeInTheDocument();
      expect(within(eff).getByText("Partial telemetry coverage")).toBeInTheDocument();
      expect(within(eff).getByText("30.0m / 2.0h")).toBeInTheDocument();
      expect(within(eff).getByText("5.5×")).toBeInTheDocument();
      expect(within(eff).getByText("USD 1.60")).toBeInTheDocument();
      expect(within(eff).getByText("6.2d")).toBeInTheDocument();
    });

    // 8-intent strategic output distribution + noise badge
    const strategic = within(eff).getByLabelText("Strategic output distribution");
    expect(within(strategic).getByText("Noise 8%")).toBeInTheDocument();
    expect(within(strategic).getByText("Core value delivery")).toBeInTheDocument();
    expect(within(strategic).getByText("Quality & verification")).toBeInTheDocument();

    // Double-count-free initiative attribution
    const attribution = within(eff).getByLabelText("Initiative attribution");
    expect(within(attribution).getByText("Automate Quarterly Close")).toBeInTheDocument();
    expect(within(attribution).getByText("3/4")).toBeInTheDocument();
    expect(within(attribution).getByText("USD 4.20")).toBeInTheDocument();

    // Router & prompt cache efficiency
    const cacheSec = within(eff).getByLabelText("Prompt cache and router efficiency");
    expect(within(cacheSec).getByText(/PROMPT CACHE HIT 72%/i)).toBeInTheDocument();
    expect(within(cacheSec).getByText("high_reasoning_planning")).toBeInTheDocument();

    // Durable operational signals inbox (open & acked surfaced, resolved filtered out)
    const signalsInbox = within(eff).getByLabelText("Operational signals inbox");
    expect(
      within(signalsInbox).getByText("Repeated merge verification retry loop on eng desk"),
    ).toBeInTheDocument();
    expect(
      within(signalsInbox).getByText("Company daily token budget crossed 90%"),
    ).toBeInTheDocument();
    expect(within(signalsInbox).queryByText("Already resolved connector warning")).toBeNull();
    expect(within(eff).queryByText(/NaN/)).toBeNull();

    // Ack open friction signal -> POST /v1/admin/signals/sig_friction_1/ack
    const ackBtn = within(signalsInbox).getByRole("button", { name: "Ack" });
    fireEvent.click(ackBtn);
    await waitFor(() => {
      expect(mock.ackCalls).toEqual(["sig_friction_1"]);
      expect(within(signalsInbox).queryByRole("button", { name: "Ack" })).toBeNull();
    });

    // Resolve friction signal -> POST /v1/admin/signals/sig_friction_1/resolve
    const resolveButtons = within(signalsInbox).getAllByRole("button", { name: "Resolve" });
    fireEvent.click(resolveButtons[0]!);
    await waitFor(() => {
      expect(mock.resolveCalls).toEqual([{ signalId: "sig_friction_1", note: "" }]);
      expect(
        within(signalsInbox).queryByText("Repeated merge verification retry loop on eng desk"),
      ).toBeNull();
    });
  });

  it("handles null Effectiveness v2 metrics and failed signals query without NaN or crashes", async () => {
    const mock = createIntelligenceFetchMock({
      scorecard: makeEffectivenessV2Scorecard({ emptyThroughput: true }),
      signalsStatus: 503,
    });
    vi.stubGlobal("fetch", mock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company&tab=effectiveness");

    render(<App />);

    const eff = await screen.findByLabelText("Company effectiveness and operational signals");
    await waitFor(() => {
      expect(within(eff).getByText("Coverage: unknown")).toBeInTheDocument();
      expect(
        within(eff).getByText("Could not load durable operational signals"),
      ).toBeInTheDocument();
    });
    expect(within(eff).queryByText(/NaN/)).toBeNull();
  });

  it("surfaces pending dual-control approval_requests in DecisionsWorkspace and supports Approve and Reject with decision note", async () => {
    const futureExpiryNs = (Date.now() + 3_600_000) * 1_000_000;
    const initialApprovals: ApprovalItem[] = [
      {
        approval_id: "apr_live_1",
        requester_id: "agent:ceo",
        action: "connector.call",
        resource: "connector:broker/live",
        args_hash: "sha256:9f86d081",
        args_redacted: { symbol: "ACME", qty: 5 },
        preview: { side: "buy", notional_usd: 250 },
        required_approver: "board",
        status: "pending",
        decision_note: "",
        has_local_payload: true,
        work_id: "wrk_trade_1",
        created_at_ns: (Date.now() - 120_000) * 1_000_000,
        expires_at_ns: futureExpiryNs,
      },
      {
        approval_id: "apr_budget_2",
        requester_id: "agent:eng",
        action: "budget.override",
        resource: "budget:eng",
        args_hash: "sha256:4e074085",
        args_redacted: { extra_usd: 50 },
        preview: { reason: "Temporary load test burst" },
        required_approver: "board",
        status: "pending",
        decision_note: "",
        has_local_payload: true,
        work_id: null,
        created_at_ns: (Date.now() - 60_000) * 1_000_000,
        expires_at_ns: null,
      },
    ];

    const mock = createIntelligenceFetchMock({ approvals: initialApprovals });
    vi.stubGlobal("fetch", mock.fetchMock);
    window.history.replaceState(null, "", "/?ws=decisions");

    render(<App />);

    const decisions = await screen.findByLabelText(
      "Exceptions and decisions requiring your attention",
    );

    const queue = within(decisions).getByLabelText("Decisions and briefings queue");
    const dossier = within(decisions).getByLabelText("Selected briefing or decision");

    // Auto-selects Action Required tab with pending dual-control approval count = 2
    await waitFor(() => {
      expect(within(queue).getByRole("tab", { name: /Action Required/i })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(within(queue).getByText("connector:broker/live")).toBeInTheDocument();
      expect(within(queue).getByText("budget:eng")).toBeInTheDocument();
      expect(within(dossier).getByText("connector:broker/live")).toBeInTheDocument();
      expect(within(dossier).getByText(/"notional_usd": 250/)).toBeInTheDocument();
    });

    // Record note and approve apr_live_1
    const noteInput = within(dossier).getByLabelText("Decision note (optional)");
    fireEvent.change(noteInput, { target: { value: "Verified sizing and risk cap" } });
    fireEvent.click(within(dossier).getByRole("button", { name: "Approve" }));

    await waitFor(() => {
      expect(mock.decideCalls).toEqual([
        {
          approvalId: "apr_live_1",
          decision: "approve",
          note: "Verified sizing and risk cap",
        },
      ]);
      expect(within(queue).queryByText("connector:broker/live")).toBeNull();
    });

    // Remaining approval apr_budget_2 becomes active -> reject with note
    await waitFor(() => {
      expect(within(dossier).getByText("budget:eng")).toBeInTheDocument();
      expect(within(dossier).getByText(/"Temporary load test burst"/)).toBeInTheDocument();
    });

    const rejectNoteInput = within(dossier).getByLabelText("Decision note (optional)");
    fireEvent.change(rejectNoteInput, { target: { value: "Outside weekly budget envelope" } });
    fireEvent.click(within(dossier).getByRole("button", { name: "Reject" }));

    await waitFor(() => {
      expect(mock.decideCalls).toEqual([
        {
          approvalId: "apr_live_1",
          decision: "approve",
          note: "Verified sizing and risk cap",
        },
        {
          approvalId: "apr_budget_2",
          decision: "reject",
          note: "Outside weekly budget envelope",
        },
      ]);
      expect(within(queue).queryByText("budget:eng")).toBeNull();
    });
  });

  it("reconciles live Readiness tab pill, evaluated check counts with skipped checks, deduplicated & custom fix assignment, and 409 refresh", async () => {
    const mock = createIntelligenceFetchMock({
      assignFixDeduplicated: true,
      repoFiles: [
        { path: "CHARTER.md", kind: "file", size_bytes: 280 },
        { path: ".sourdough/checks.json", kind: "file", size_bytes: 90 },
      ],
    });
    vi.stubGlobal("fetch", mock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company&tab=readiness");

    render(<App />);

    const view = await screen.findByLabelText("Company readiness maturity");
    await waitFor(() => {
      // Evaluated check count excludes skipped semantic check (1/2 passing · 1 skipped)
      expect(within(view).getByText(/1\/2 CHECKS PASSING · 1 SKIPPED/i)).toBeInTheDocument();
      // Readiness tab pill syncs to live Plane 1 failing count (1)
      expect(screen.getByRole("tab", { name: /Readiness/i }).textContent).toContain("1");
      // Existing target_path exposes Inspect file button
      expect(within(view).getByRole("button", { name: "Inspect file" })).toBeInTheDocument();
    });

    // Deduplicated fix assignment shows accurate "already open" toast
    const failingSection = within(view).getByLabelText("Failing readiness checks");
    fireEvent.click(within(failingSection).getByRole("button", { name: "Assign Readiness Fix" }));
    await waitFor(() => {
      expect(screen.getByText(/Readiness fix already open \(wrk_fix_99\)/i)).toBeInTheDocument();
    });

    // Failing Custom Board Criterion also supports Assign Fix
    const customSection = within(view).getByLabelText("Custom Board criteria");
    fireEvent.click(within(customSection).getByRole("button", { name: "Assign Fix" }));
    await waitFor(() => {
      expect(mock.assignFixCalls).toContainEqual({
        check_id: "custom:runbook_present",
        assignee_id: null,
      });
      expect(
        within(customSection).getByRole("button", { name: "Open wrk_custom_1" }),
      ).toBeInTheDocument();
    });

    // 409 precondition failure (check already passed on server) triggers readiness refresh
    cleanup();
    const conflictMock = createIntelligenceFetchMock({ assignFixStatus: 409 });
    vi.stubGlobal("fetch", conflictMock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company&tab=readiness");
    render(<App />);
    const conflictView = await screen.findByLabelText("Company readiness maturity");
    await waitFor(() => {
      expect(within(conflictView).getByText("L4 · 85%")).toBeInTheDocument();
    });
    const fetchesBefore409 = conflictMock.getReadinessFetches();
    const conflictFailing = within(conflictView).getByLabelText("Failing readiness checks");
    fireEvent.click(within(conflictFailing).getByRole("button", { name: "Assign Readiness Fix" }));
    await waitFor(() => {
      expect(screen.getByText(/no longer failing/i)).toBeInTheDocument();
      expect(conflictMock.getReadinessFetches()).toBeGreaterThan(fetchesBefore409);
    });
  });

  it("queries open & acked signals separately, shows partial signal coverage, handles empty resource_ref, and reconciles 409 ack conflicts", async () => {
    const signals: OperationalSignalItem[] = [
      {
        signal_id: "sig_empty_ref",
        category: "friction",
        severity: "warning",
        dedupe_key: "friction:blank_ref",
        resource_ref: "",
        status: "open",
        summary: "Friction cluster without explicit resource ref",
        details: { remediation_work_id: "wrk_rsi_7" },
        detected_at_ns: 1_700_000_000_000_000_000,
        updated_at_ns: 1_700_000_002_000_000_000,
        acked_by: null,
        resolved_at_ns: null,
      },
      {
        signal_id: "sig_acked_only",
        category: "delight",
        severity: "info",
        dedupe_key: "delight:clean_run",
        resource_ref: "agent:ceo",
        status: "acked",
        summary: "Clean autonomous shift candidate for skill crystallization",
        details: {},
        detected_at_ns: 1_700_000_000_000_000_000,
        updated_at_ns: 1_700_000_001_000_000_000,
        acked_by: "board:owner",
        resolved_at_ns: null,
      },
    ];

    const mock = createIntelligenceFetchMock({
      signals,
      signalsCoverage: {
        status: "partial",
        reasons: ["operational_signals_limit_reached:100"],
        omitted_counts: {},
      },
    });
    vi.stubGlobal("fetch", mock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company&tab=effectiveness");

    render(<App />);

    const eff = await screen.findByLabelText("Company effectiveness and operational signals");
    await waitFor(() => {
      // Queries open and acked statuses explicitly so resolved history never crowds out active rows
      expect(mock.signalQueryStatuses).toContain("open");
      expect(mock.signalQueryStatuses).toContain("acked");
      expect(within(eff).getByText("Partial durable signals coverage")).toBeInTheDocument();
      expect(within(eff).getByText(/7D API SPEND/i)).toBeInTheDocument();
      // Effectiveness tab pill syncs to active durable signals count (2)
      expect(screen.getByRole("tab", { name: /Effectiveness/i }).textContent).toContain("2");
      // Remediation work link from RSI friction cluster is actionable
      expect(within(eff).getByRole("button", { name: "Open wrk_rsi_7" })).toBeInTheDocument();
    });

    // Acking a signal with empty resource_ref must NOT render empty "()"
    const signalsInbox = within(eff).getByLabelText("Operational signals inbox");
    fireEvent.click(within(signalsInbox).getByRole("button", { name: "Ack" }));
    await waitFor(() => {
      expect(screen.getByText("Acknowledged friction signal.")).toBeInTheDocument();
      expect(screen.queryByText(/\(\)/)).toBeNull();
    });

    // Simulate 409 conflict on already-resolved signal during Ack -> reconciles & clears item
    cleanup();
    const conflictMock = createIntelligenceFetchMock({
      signals: [signals[0]!],
      ackSignalStatus: 409,
    });
    vi.stubGlobal("fetch", conflictMock.fetchMock);
    render(<App />);
    const eff2 = await screen.findByLabelText("Company effectiveness and operational signals");
    const inbox2 = within(eff2).getByLabelText("Operational signals inbox");
    const ackBtn2 = await within(inbox2).findByRole("button", { name: "Ack" });
    fireEvent.click(ackBtn2);
    await waitFor(() => {
      expect(
        within(inbox2).queryByText("Friction cluster without explicit resource ref"),
      ).toBeNull();
    });
  });

  it("handles expired approval guard, execution_error toast, 409 conflict reconciliation, truthful keyboard legend, and non-disruptive SSE arrival", async () => {
    const expiredNs = (Date.now() - 60_000) * 1_000_000;
    const futureNs = (Date.now() + 3_600_000) * 1_000_000;

    // 1. Expired approval disables Approve and shows warning Notice; keyboard legend omits work-only A/R
    const expiredMock = createIntelligenceFetchMock({
      approvals: [
        {
          approval_id: "apr_expired",
          requester_id: "agent:ceo",
          action: "config.stage_patch",
          resource: "config:runtime",
          args_hash: "sha256:exp",
          args_redacted: { patch: {} },
          preview: { change: "timeout" },
          required_approver: "board",
          status: "pending",
          decision_note: "",
          has_local_payload: true,
          created_at_ns: expiredNs - 60_000 * 1_000_000,
          expires_at_ns: expiredNs,
        },
      ],
    });
    vi.stubGlobal("fetch", expiredMock.fetchMock);
    window.history.replaceState(null, "", "/?ws=decisions");
    render(<App />);

    const decisions = await screen.findByLabelText(
      "Exceptions and decisions requiring your attention",
    );
    await waitFor(() => {
      expect(within(decisions).getByText("Approval request expired")).toBeInTheDocument();
      expect(within(decisions).getByRole("button", { name: "Approve" })).toBeDisabled();
      // Sidebar Decisions nav badge syncs to live pending approval count (1)
      const primaryNav = screen.getByRole("navigation", { name: "Workspace navigation" });
      expect(within(primaryNav).getByRole("button", { name: /Decisions/i }).textContent).toContain(
        "1",
      );
    });
    const legend = within(decisions).getByLabelText("Keyboard shortcuts");
    expect(within(legend).queryByText("Request changes")).toBeNull();

    // 2. Non-null execution_error displays explicit failure toast
    cleanup();
    const execErrMock = createIntelligenceFetchMock({
      approvals: [
        {
          approval_id: "apr_exec_err",
          requester_id: "agent:ceo",
          action: "config.stage_patch",
          resource: "config:runtime",
          args_hash: "sha256:err",
          args_redacted: {},
          preview: { patch: { max_turns: 4 } },
          required_approver: "board",
          status: "pending",
          decision_note: "",
          has_local_payload: true,
          created_at_ns: (Date.now() - 10_000) * 1_000_000,
          expires_at_ns: futureNs,
        },
      ],
      decideExecutionError: "CAS base_hash mismatch",
    });
    vi.stubGlobal("fetch", execErrMock.fetchMock);
    window.history.replaceState(null, "", "/?ws=decisions");
    render(<App />);
    const approveBtn = await screen.findByRole("button", { name: "Approve" });
    fireEvent.click(approveBtn);
    await waitFor(() => {
      expect(screen.getByText(/execution failed: CAS base_hash mismatch/i)).toBeInTheDocument();
    });

    // 3. 409 conflict during decision clears stale approval from queue
    cleanup();
    const conflictMock = createIntelligenceFetchMock({
      approvals: [
        {
          approval_id: "apr_stale_409",
          requester_id: "agent:ceo",
          action: "connector.call",
          resource: "connector:live",
          args_hash: "sha256:stale",
          args_redacted: {},
          preview: {},
          required_approver: "board",
          status: "pending",
          decision_note: "",
          has_local_payload: true,
          created_at_ns: (Date.now() - 10_000) * 1_000_000,
          expires_at_ns: futureNs,
        },
      ],
      decideStatus: 409,
    });
    vi.stubGlobal("fetch", conflictMock.fetchMock);
    window.history.replaceState(null, "", "/?ws=decisions");
    render(<App />);
    const approveStale = await screen.findByRole("button", { name: "Approve" });
    fireEvent.click(approveStale);
    await waitFor(() => {
      expect(screen.queryByText("connector:live")).toBeNull();
    });

    // 4. Mid-session SSE approval.requested updates Action Required count WITHOUT hijacking Updates reply draft
    cleanup();
    const sseMock = createIntelligenceFetchMock({
      approvals: [],
      briefings: [
        {
          entry_id: 42,
          work_id: "wrk_brief_1",
          work_title: "Weekly Ops Update",
          work_kind: "work",
          work_status: "done",
          reply_count: 0,
          author_id: "agent:ceo",
          entry_kind: "status_update",
          body: "All autonomous routines succeeded.",
          health: "on_track",
          outcome_status: "none",
          created_at_ns: (Date.now() - 30_000) * 1_000_000,
        },
      ],
    });
    vi.stubGlobal("fetch", sseMock.fetchMock);
    window.history.replaceState(null, "", "/?ws=decisions");
    render(<App />);

    const replyInput = await screen.findByLabelText("Reply on briefing");
    fireEvent.change(replyInput, { target: { value: "Keep up the cadence" } });

    const approvalsBeforeSse = sseMock.getApprovalsFetches();
    sseMock.setApprovals([
      {
        approval_id: "apr_sse_new",
        requester_id: "agent:eng",
        action: "budget.override",
        resource: "budget:eng",
        args_hash: "sha256:sse",
        args_redacted: {},
        preview: { delta_usd: 25 },
        required_approver: "board",
        status: "pending",
        decision_note: "",
        has_local_payload: true,
        created_at_ns: Date.now() * 1_000_000,
        expires_at_ns: futureNs,
      },
    ]);
    await act(async () => {
      sseMock.pushSseEvent(1, "approval.requested", {
        event_id: "ev_apr_1",
        topic: "approval.requested",
        resource_ref: "approval:apr_sse_new",
      });
    });

    await waitFor(() => {
      expect(sseMock.getApprovalsFetches()).toBeGreaterThan(approvalsBeforeSse);
      expect(screen.getByRole("tab", { name: /Action Required/i }).textContent).toContain("1");
    });
    // User remains on Updates tab with their unsent draft intact!
    expect(screen.getByRole("tab", { name: /Updates/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByDisplayValue("Keep up the cadence")).toBeInTheDocument();
  });

  it("invalidates live readiness and signals queries on targeted SSE events", async () => {
    const readinessMock = createIntelligenceFetchMock();
    vi.stubGlobal("fetch", readinessMock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company&tab=readiness");
    render(<App />);

    await screen.findByText("L4 · 85%");
    const readinessBefore = readinessMock.getReadinessFetches();
    await act(async () => {
      readinessMock.pushSseEvent(10, "company.charter_updated", {
        event_id: "ev_charter_1",
        topic: "company.charter_updated",
      });
    });
    await waitFor(() => {
      expect(readinessMock.getReadinessFetches()).toBeGreaterThan(readinessBefore);
    });
    const readinessAfterCharter = readinessMock.getReadinessFetches();
    await act(async () => {
      readinessMock.pushSseEvent(11, "signal.friction_cluster", {
        event_id: "ev_sig_cl_1",
        topic: "signal.friction_cluster",
      });
    });
    await waitFor(() => {
      expect(readinessMock.getReadinessFetches()).toBeGreaterThan(readinessAfterCharter);
    });
    const readinessAfterSignal = readinessMock.getReadinessFetches();
    await act(async () => {
      readinessMock.pushSseEvent(12, "shift.finished", {
        event_id: "ev_sh_readiness_1",
        topic: "shift.finished",
      });
    });
    await waitFor(() => {
      expect(readinessMock.getReadinessFetches()).toBeGreaterThan(readinessAfterSignal);
    });

    cleanup();
    const signalsMock = createIntelligenceFetchMock();
    vi.stubGlobal("fetch", signalsMock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company&tab=effectiveness");
    render(<App />);

    await screen.findByLabelText("Company effectiveness and operational signals");
    await waitFor(() => {
      expect(signalsMock.getSignalsFetches()).toBeGreaterThan(0);
    });
    const signalsBefore = signalsMock.getSignalsFetches();
    await act(async () => {
      signalsMock.pushSseEvent(11, "shift.finished", {
        event_id: "ev_shift_1",
        topic: "shift.finished",
      });
    });
    await waitFor(() => {
      expect(signalsMock.getSignalsFetches()).toBeGreaterThan(signalsBefore);
    });
  });

  it("actively fetches pending approvals and updates the Decisions badge outside Decisions workspace", async () => {
    const futureNs = (Date.now() + 3600_000) * 1_000_000;
    const shellMock = createIntelligenceFetchMock({
      approvals: [
        {
          approval_id: "apr_shell_1",
          requester_id: "agent:ceo",
          action: "connector.live_promote",
          resource: "connector:billing",
          args_hash: "sha256:shell1",
          args_redacted: {},
          preview: { environment: "live" },
          required_approver: "board",
          status: "pending",
          decision_note: "",
          has_local_payload: true,
          created_at_ns: Date.now() * 1_000_000,
          expires_at_ns: futureNs,
        },
      ],
    });
    vi.stubGlobal("fetch", shellMock.fetchMock);
    window.history.replaceState(null, "", "/?ws=company");
    render(<App />);

    await waitFor(() => {
      expect(shellMock.getApprovalsFetches()).toBeGreaterThan(0);
      const decisionsBtn = screen.getByRole("button", { name: /Decisions/i });
      expect(decisionsBtn.textContent).toContain("1");
    });

    const fetchesBefore = shellMock.getApprovalsFetches();
    shellMock.setApprovals([
      {
        approval_id: "apr_shell_1",
        requester_id: "agent:ceo",
        action: "connector.live_promote",
        resource: "connector:billing",
        args_hash: "sha256:shell1",
        args_redacted: {},
        preview: { environment: "live" },
        required_approver: "board",
        status: "pending",
        decision_note: "",
        has_local_payload: true,
        created_at_ns: Date.now() * 1_000_000,
        expires_at_ns: futureNs,
      },
      {
        approval_id: "apr_shell_2",
        requester_id: "agent:eng",
        action: "budget.override",
        resource: "budget:eng",
        args_hash: "sha256:shell2",
        args_redacted: {},
        preview: { delta_usd: 50 },
        required_approver: "board",
        status: "pending",
        decision_note: "",
        has_local_payload: true,
        created_at_ns: Date.now() * 1_000_000,
        expires_at_ns: futureNs,
      },
    ]);
    await act(async () => {
      shellMock.pushSseEvent(20, "approval.requested", {
        event_id: "ev_apr_shell_2",
        topic: "approval.requested",
        resource_ref: "approval:apr_shell_2",
      });
    });

    await waitFor(() => {
      expect(shellMock.getApprovalsFetches()).toBeGreaterThan(fetchesBefore);
      const decisionsBtn = screen.getByRole("button", { name: /Decisions/i });
      expect(decisionsBtn.textContent).toContain("2");
    });
  });
});
