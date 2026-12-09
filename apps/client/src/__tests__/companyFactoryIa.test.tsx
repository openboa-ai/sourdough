import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { slicesForSseTopics } from "../state/queryKeys";
import type { CompanyDataState } from "../state/snapshotStore";
import {
  normalizeWorkspaceRoute,
  resolveInitialRouteStack,
  routeToParentWorkspace,
} from "../state/uiStateStore";
import { computeCompanyReadiness } from "../workspaces/company/readinessModel";

function jsonResp(body: unknown, status = 200): Response {
  const payload = JSON.stringify(body);
  return new Response(payload, {
    status,
    headers: {
      "Content-Type": status >= 400 ? "application/problem+json" : "application/json",
    },
  });
}

interface MockControlPlaneOptions {
  workItems?: Array<Record<string, unknown>>;
  failWorkFetch?: boolean;
  failRepoFiles?: boolean;
  includeConflictBranch?: boolean;
}

const activeSseClosers: Array<() => void> = [];

function createControlPlaneFetchMock(opts: MockControlPlaneOptions = {}) {
  const encoder = new TextEncoder();
  let sseController: ReadableStreamDefaultController<Uint8Array> | null = null;

  const state = {
    workItems: opts.workItems ?? [
      {
        work_id: "wrk_1",
        title: "Stabilize weekly reporting",
        kind: "work",
        status: "in_progress",
        health: "on_track",
        assignee_id: "ceo",
        reviewer_id: "board:owner",
        parent_id: null,
        version: 1,
        priority: 1,
        links: [],
        open_elicitations: [],
        created_at_ns: 1_700_000_000_000_000_000,
        updated_at_ns: 1_700_000_000_000_000_000,
      },
    ],
    failWorkFetch: opts.failWorkFetch ?? false,
    failRepoFiles: opts.failRepoFiles ?? false,
    scorecardCalls: 0,
    viewRenderCalls: 0,
    reconcileCalls: [] as Array<{ connector: string; idempotencyKey: string }>,
    pushSseEvent(id: number, event: string, data: Record<string, unknown>) {
      if (!sseController) throw new Error("SSE stream has not connected yet");
      const frame = `id: ${id}\nevent: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
      sseController.enqueue(encoder.encode(frame));
    },
    closeSse() {
      try {
        sseController?.close();
      } catch {
        // stream already closed
      }
      sseController = null;
    },
  };
  activeSseClosers.push(() => state.closeSse());

  const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url =
      typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const pathname = new URL(url).pathname;
    const method = (init?.method ?? "GET").toUpperCase();
    const parsedBody =
      typeof init?.body === "string" && init.body.trim() ? JSON.parse(init.body) : {};

    if (pathname === "/healthz") {
      return jsonResp({ ok: true, service: "sourdough-server" });
    }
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
        instance_id: "acme-factory",
        agent_count: 2,
        active_pauses: [],
        repo_available: true,
        repo_backend: "local",
        repo_error: null,
      });
    }
    if (pathname === "/v1/admin/overview") {
      return jsonResp({
        instance_id: "acme-factory",
        company_name: "Acme Factory",
        agent_count: 2,
        retired_agent_count: 0,
        active_pauses: [],
        active_shifts: 0,
        board_decision_count: 0,
        board_elicitation_count: 0,
        triage_count: 0,
        pending_outcomes_count: 0,
        exception_count: 1,
        outcome_unknown_count: 1,
        dead_letter_count: 1,
        pending_branch_count: opts.includeConflictBranch ? 1 : 0,
        board_ack_at_ns: null,
        next_scheduled_wake_ns: null,
        active_alerts: [
          {
            kind: "connector_auth_expiring",
            severity: "warning",
            resource_ref: "connectors/github",
            summary: "GitHub OAuth token expires within 48 hours.",
          },
          {
            kind: "budget_soft_threshold",
            severity: "warning",
            resource_ref: "budget/company",
            summary: "Daily token budget exceeded 80% threshold.",
          },
          {
            kind: "llm_auth_relogin_required",
            severity: "danger",
            resource_ref: "llm/primary",
            summary: "Primary LLM API credential requires rotation.",
          },
        ],
        budget_status: {
          enabled: true,
          day_start_ns: 1_700_000_000_000_000_000,
          resets_at_ns: 1_700_086_400_000_000_000,
          company: {
            tokens_used: 120_000,
            tokens_limit: 500_000,
            usd_used_minor: 4_500_000,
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
        until_ns: Date.now() * 1_000_000,
        work_completed: 1,
        shifts_completed: 2,
        commits_count: 1,
        highlights: [],
      });
    }
    if (pathname === "/v1/admin/config") {
      return jsonResp({
        base_hash: "cfg_v1",
        config: {
          company: { name: "Acme Factory", executive_agent_id: "ceo" },
          budgets: { enabled: true },
        },
        json_schema: { type: "object", properties: {} },
        env_overrides: {},
        backend_health: {},
      });
    }
    if (pathname === "/v1/admin/shifts") {
      return jsonResp({ shifts: [], next_cursor: null });
    }
    if (pathname === "/v1/admin/inbox") {
      return jsonResp({
        items: [
          {
            item_id: "inb_dead_1",
            agent_id: "ceo",
            topic: "webhook.event",
            state: "dead_letter",
            last_error: "Exceeded max retry attempts.",
            created_at_ns: 1_700_000_000_000_000_000,
            attempts: 3,
          },
        ],
      });
    }
    if (pathname === "/v1/admin/briefings") {
      return jsonResp({ briefings: [], next_cursor: null });
    }
    if (pathname === "/v1/admin/repos/files") {
      if (state.failRepoFiles) {
        return jsonResp(
          {
            status: 503,
            code: "repo_unavailable",
            detail: "Repository storage temporarily unavailable",
            retryable: true,
            retry_class: "transient",
          },
          503,
        );
      }
      return jsonResp({
        ref: "main",
        prefix: "",
        files: [
          { path: "CHARTER.md", kind: "file", size_bytes: 220 },
          { path: "agents/ceo/AGENTS.md", kind: "file", size_bytes: 180 },
          { path: "company/widgets/ops.view.json", kind: "file", size_bytes: 320 },
          { path: "notes/roadmap.md", kind: "file", size_bytes: 140 },
        ],
      });
    }
    if (pathname === "/v1/admin/repos/file") {
      const requested = new URL(url).searchParams.get("path") ?? "CHARTER.md";
      return jsonResp({
        path: requested,
        ref: "main",
        content: `# ${requested}\nOperate reliably.`,
        size_bytes: 34,
        blob_sha: "abc1234",
      });
    }
    if (pathname === "/v1/admin/repos/branches") {
      return jsonResp({
        prefix: "",
        branches: opts.includeConflictBranch
          ? [
              {
                name: "conflict/eng-sync",
                kind: "conflict",
                sha: "deadbeef",
                subject: "Rebase required on shared contract",
                timestamp_ns: 1_700_000_000_000_000_000,
                merged: false,
              },
            ]
          : [],
      });
    }
    if (pathname === "/v1/admin/repos/log") {
      return jsonResp({ commits: [] });
    }
    if (pathname === "/v1/admin/connectors") {
      return jsonResp({
        connectors: [
          {
            connector_id: "conn_github",
            name: "github",
            adapter_type: "github",
            auth_kind: "oauth2",
            inbound_mode: "webhook",
            actions: ["create_issue"],
            status: "active",
            ledger_authority: "none",
            target_binding: { account_label: "acme-org" },
            views: [
              {
                view_id: "prs",
                title: "Open Pull Requests",
                layout: "table",
                description: "Active repository PRs",
              },
            ],
            config: { owner: "acme" },
            call_policy: {},
            secret_present: true,
            webhook_secret_present: false,
          },
        ],
      });
    }
    if (pathname === "/v1/admin/connectors/catalog") {
      return jsonResp({ adapters: [], presets: [] });
    }
    if (pathname === "/v1/admin/connectors/github/reconcile" && method === "POST") {
      state.reconcileCalls.push({
        connector: "github",
        idempotencyKey: String(parsedBody.idempotency_key ?? ""),
      });
      return jsonResp({
        connector: "github",
        idempotency_key: parsedBody.idempotency_key,
        outcome: "confirmed_succeeded",
        external_ref_id: "gh_42",
      });
    }
    if (pathname === "/v1/admin/views") {
      return jsonResp({
        branch: "main",
        views: [
          {
            id: "ops-overview",
            path: "company/widgets/ops.view.json",
            title: "Operations Pulse",
            description: "Company operational KPIs from AppViewRegistry",
            refresh_seconds: 60,
            blocks: [{ id: "kpi", title: "Throughput", layout: "metrics" }],
            parse_error: null,
          },
        ],
      });
    }
    if (pathname === "/v1/admin/views/ops-overview/render") {
      state.viewRenderCalls += 1;
      return jsonResp({
        id: "ops-overview",
        path: "company/widgets/ops.view.json",
        title: "Operations Pulse",
        description: "Company operational KPIs from AppViewRegistry",
        rendered_at_ns: 1_700_000_000_000_000_000,
        blocks: [
          {
            id: "kpi",
            title: "Throughput",
            layout: "metrics",
            source_kind: "core_metric",
            source_label: "core:throughput",
            cached_at_ns: 1_700_000_000_000_000_000,
            stale: false,
            data: { completed_today: 7, open_missions: 1 },
            error: null,
          },
        ],
      });
    }
    if (pathname === "/v1/admin/actions/call" && method === "POST") {
      const action = parsedBody.action as string;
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
                mission: "Maintain repository and checks.",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "default",
                status: "active",
              },
            ],
          },
        });
      }
      if (action === "work.list") {
        if (state.failWorkFetch) {
          return jsonResp(
            {
              status: 503,
              code: "runtime_unavailable",
              detail: "Temporary work store outage",
              retryable: true,
              retry_class: "transient",
            },
            503,
          );
        }
        return jsonResp({ ok: true, action, data: { items: state.workItems, next_cursor: null } });
      }
      if (action === "company.scorecard") {
        state.scorecardCalls += 1;
        return jsonResp({
          ok: true,
          action,
          data: {
            window_days: parsedBody.args?.window_days ?? 7,
            since_ns: 0,
            until_ns: 1_700_000_000_000_000_000,
            scope: "company",
            company_totals: {
              shifts_total: 10,
              shifts_succeeded: 9,
              shift_success_rate: 0.9,
              error_counts_by_code: {},
              noop_shifts: 1,
              noop_ratio: 0.1,
              total_llm_requests: 20,
              avg_llm_requests_per_shift: 2,
              total_input_tokens: 90_000,
              total_output_tokens: 30_000,
              total_cached_tokens: 54_000,
              cache_hit_ratio: 0.6,
              api_cost_minor: 4_500_000,
              direct_work_tokens: 100_000,
              all_in_tokens_per_completed_work: 30_000,
              policy_denials: 1,
              thrashing_count: 0,
              works_completed: 4,
              first_pass_review_rate: 0.75,
              avg_review_rounds: 1.25,
              escalation_rate: 0.1,
              outcome_verdicts: { met: 4 },
              reviews_completed: 4,
              changes_requested_rate: 0.25,
              post_merge_miss_rate: 0,
              elicitation_turnaround_s: 12,
            },
            by_agent: [
              {
                agent_id: "ceo",
                name: "Chief Executive",
                role: "ceo",
                status: "active",
                shifts_total: 6,
                shifts_succeeded: 6,
                shift_success_rate: 1.0,
                error_counts_by_code: {},
                noop_shifts: 0,
                noop_ratio: 0.0,
                total_llm_requests: 12,
                avg_llm_requests_per_shift: 2,
                total_input_tokens: 50_000,
                total_output_tokens: 20_000,
                total_cached_tokens: 35_000,
                cache_hit_ratio: 0.7,
                api_cost_minor: 2_500_000,
                direct_work_tokens: 60_000,
                all_in_tokens_per_completed_work: 35_000,
                policy_denials: 0,
                thrashing_count: 0,
                works_completed: 2,
                first_pass_review_rate: 1.0,
                avg_review_rounds: 1,
                escalation_rate: 0,
                outcome_verdicts: { met: 2 },
                reviews_completed: 2,
                changes_requested_rate: 0,
                post_merge_miss_rate: 0,
                elicitation_turnaround_s: 10,
              },
            ],
          },
        });
      }
      if (action === "outbox.list") {
        return jsonResp({
          ok: true,
          action,
          data: {
            outbox: [
              {
                outbox_id: "ob_1",
                idempotency_key: "gh-issue-42",
                connector_id: "conn_github",
                action_name: "create_issue",
                actor_id: "eng",
                state: "outcome_unknown",
                external_ref_id: null,
                error_code: "timeout",
              },
              {
                outbox_id: "ob_2",
                idempotency_key: "gh-comment-43",
                connector_id: "conn_github",
                action_name: "post_comment",
                actor_id: "ceo",
                state: "pending",
                external_ref_id: null,
                error_code: null,
              },
              {
                outbox_id: "ob_3",
                idempotency_key: "gh-label-44",
                connector_id: "conn_github",
                action_name: "add_label",
                actor_id: "eng",
                state: "failed",
                external_ref_id: null,
                error_code: "http_422",
              },
            ],
          },
        });
      }
      if (action === "audit.list") {
        return jsonResp({ ok: true, action, data: { entries: [], next_cursor: null } });
      }
      if (action === "ledger.accounts") {
        return jsonResp({ ok: true, action, data: { accounts: [] } });
      }
      if (action === "ledger.transactions") {
        return jsonResp({ ok: true, action, data: { transactions: [], next_cursor: null } });
      }
      if (action === "ledger.report") {
        return jsonResp({
          ok: true,
          action,
          data:
            parsedBody.args?.kind === "income_statement"
              ? { kind: "income_statement", by_currency: {} }
              : { kind: "trial_balance", rows: [], totals_by_currency: {}, balanced: true },
        });
      }
      if (action === "usage.report") {
        return jsonResp({
          ok: true,
          action,
          data:
            parsedBody.args?.mode === "raw"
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

  return { fetchMock, state };
}

describe("Six-Workspace Company Factory IA, Legacy Redirects & React Query SSE", () => {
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

  it("enforces strictly 6 primary sidebar nav items plus System in the sidebar footer", async () => {
    const { fetchMock } = createControlPlaneFetchMock();
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    const primaryNav = await screen.findByRole("navigation", { name: "Workspace navigation" });
    const primaryButtons = within(primaryNav).getAllByRole("button");
    expect(primaryButtons).toHaveLength(6);
    expect(
      primaryButtons.map((el) => el.querySelector(".yg-sidebar-label")?.textContent?.trim()),
    ).toEqual(["Company", "Decisions", "Missions", "Apps", "Finance", "Repo"]);

    // System MUST live in footer utility, never as a 7th primary nav item
    expect(within(primaryNav).queryByRole("button", { name: /^System$/i })).toBeNull();
    const systemButtons = screen.getAllByRole("button", { name: /^System$/i });
    expect(systemButtons.length).toBeGreaterThanOrEqual(1);
    for (const btn of systemButtons) {
      expect(btn.closest("nav[aria-label='Workspace navigation']")).toBeNull();
    }
  });

  it("supports Company [Desks | Effectiveness | Readiness] tabs, exact signal counts, non-NaN scorecard, and Back-preserving Assign Readiness Fix", async () => {
    // Pure model check: canonical .sourdough/protected_paths.json satisfies Contracts check
    const minimalData = {
      status: {
        instance_id: "acme",
        agent_count: 1,
        active_pauses: [],
        repo_backend: "local",
        repo_available: true,
        repo_error: null,
      },
      overview: { company_name: "Acme", budget_status: { enabled: true }, active_alerts: [] },
      agents: [
        {
          agent_id: "ceo",
          name: "CEO",
          agent_dir: "agents/ceo/",
          mission: "Lead",
          adapter: "acp",
          provider: "openai_codex",
          execution_profile_ref: "default",
          status: "active",
        },
      ],
      policies: [{ policy_id: "p1", name: "default", description: "", version: 1 }],
      policyBindings: [],
      timers: [
        {
          timer_id: "t1",
          agent_id: "ceo",
          kind: "cron",
          label: "Daily",
          due_at_ns: 1,
          cron_expr: "0 9 * * *",
          status: "active",
        },
      ],
      shifts: [],
      inboxItems: [],
      outbox: [],
      connectors: [],
      repoBranches: [],
      repoWidgets: [],
      repoFiles: [
        { path: "CHARTER.md", kind: "file", size_bytes: 10 },
        { path: "agents/ceo/AGENTS.md", kind: "file", size_bytes: 10 },
        { path: ".sourdough/protected_paths.json", kind: "file", size_bytes: 10 },
      ],
      configSnapshot: null,
    } as unknown as CompanyDataState;
    const readyReport = computeCompanyReadiness(minimalData);
    expect(readyReport.level).toBe("L5");
    expect(readyReport.failingChecks).toHaveLength(0);

    // Unused root-level protected_paths.json alone MUST NOT satisfy the verification contract check.
    const rootOnlyReport = computeCompanyReadiness({
      ...minimalData,
      repoFiles: [
        { path: "CHARTER.md", kind: "file", size_bytes: 10 },
        { path: "agents/ceo/AGENTS.md", kind: "file", size_bytes: 10 },
        { path: "protected_paths.json", kind: "file", size_bytes: 10 },
      ],
    });
    expect(rootOnlyReport.failingChecks.map((c) => c.id)).toContain("contracts.checks");

    // Overview unresolved totals fail readiness even when recent-100 outbox/inbox arrays are empty.
    const overviewBlockedReport = computeCompanyReadiness({
      ...minimalData,
      overview: {
        ...minimalData.overview!,
        outcome_unknown_count: 2,
        dead_letter_count: 1,
      },
    });
    expect(overviewBlockedReport.level).not.toBe("L5");
    expect(overviewBlockedReport.failingChecks.map((c) => c.id)).toEqual(
      expect.arrayContaining(["connectors.views", "hygiene.clean"]),
    );

    const { fetchMock, state } = createControlPlaneFetchMock({ includeConflictBranch: true });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    // Default Company tab = Desks; Effectiveness tab badge matches all 6 operational signals
    // (3 active alerts + 1 unknown outbox + 1 dead letter + 1 conflict branch).
    const desksTab = await screen.findByRole("tab", { name: "Desks" });
    expect(desksTab).toHaveAttribute("aria-selected", "true");
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: /Effectiveness/i }).textContent).toContain("6");
    });

    // Switch to Effectiveness -> loads company.scorecard via React Query (zero NaN) + shows ALL 6 signals
    fireEvent.click(screen.getByRole("tab", { name: /Effectiveness/i }));
    await waitFor(() => {
      expect(state.scorecardCalls).toBeGreaterThanOrEqual(1);
      const effView = within(
        screen.getByLabelText("Company effectiveness and operational signals"),
      );
      expect(effView.getByText("Effectiveness & Signals")).toBeInTheDocument();
      expect(effView.getByText(/6 ACTIVE SIGNALS/i)).toBeInTheDocument();
      expect(effView.getByText(/120\.0k tok/i)).toBeInTheDocument();
      expect(effView.getByText(/USD 4\.50/)).toBeInTheDocument();
      expect(effView.queryByText(/NaN/)).toBeNull();
      expect(
        effView.getByText(/Primary LLM API credential requires rotation/i),
      ).toBeInTheDocument();
      expect(effView.getByText(/GitHub OAuth token expires within 48 hours/i)).toBeInTheDocument();
      expect(effView.getByText(/Daily token budget exceeded 80% threshold/i)).toBeInTheDocument();
      expect(effView.getByText(/Exceeded max retry attempts/i)).toBeInTheDocument();
      expect(effView.getByText(/Rebase required on shared contract/i)).toBeInTheDocument();
      expect(effView.getByRole("button", { name: "Open Finance" })).toBeInTheDocument();
    });

    // Switch to Readiness -> renders 8-pillar gauge L1-L5 & failing checks (missing eng AGENTS.md, checks.json, etc.)
    fireEvent.click(screen.getByRole("tab", { name: /Readiness/i }));
    await waitFor(() => {
      expect(screen.getByText("Company Readiness")).toBeInTheDocument();
      expect(screen.getByLabelText("Readiness pillars")).toBeInTheDocument();
      // Missing files must NOT expose dead-end "Inspect file" buttons, whereas company/widgets/ exposes "Browse folder"
      expect(screen.queryByRole("button", { name: "Inspect file" })).toBeNull();
      expect(screen.getByRole("button", { name: "Browse folder" })).toBeInTheDocument();
    });

    // One-click Assign Readiness Fix prefills Direct CEO, and Cancel returns to Readiness tab (NOT Desks)
    const fixButtons = await screen.findAllByRole("button", { name: "Assign Readiness Fix" });
    expect(fixButtons.length).toBeGreaterThanOrEqual(1);
    fireEvent.click(fixButtons[0]!);

    await waitFor(() => {
      expect(screen.getByDisplayValue(/Readiness fix/i)).toBeInTheDocument();
      expect(screen.getByDisplayValue(/Fix Company Readiness check/i)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: /Readiness/i })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(screen.getByText("Company Readiness")).toBeInTheDocument();
    });
  });

  it("warns in Company > Readiness when repoFiles fails with 503 while keeping other slices intact", async () => {
    const { fetchMock } = createControlPlaneFetchMock({ failRepoFiles: true });
    vi.stubGlobal("fetch", fetchMock);

    window.history.replaceState(null, "", "/?ws=company&tab=readiness");
    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Company Readiness")).toBeInTheDocument();
      expect(screen.getByText("Readiness computed from partial snapshot")).toBeInTheDocument();
    });
  });

  it("promotes Apps as a root route (Views | Connectors | Outbox & Streams), preserves tab on Back from app_settings, and reconciles mixed outbox rows", async () => {
    expect(routeToParentWorkspace({ kind: "app_settings", connectorName: "github" }, [])).toBe(
      "apps",
    );
    expect(normalizeWorkspaceRoute("app")).toEqual({ kind: "apps" });

    const { fetchMock, state } = createControlPlaneFetchMock();
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    const primaryNav = await screen.findByRole("navigation", { name: "Workspace navigation" });
    fireEvent.click(within(primaryNav).getByRole("button", { name: /^Apps/i }));

    // Views tab lists Plane 1 AppViewRegistry views and renders embedded CompanyWidgetView without duplicate <h1>
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: /Views/i })).toHaveAttribute("aria-selected", "true");
      expect(screen.getAllByText("Operations Pulse").length).toBeGreaterThanOrEqual(1);
      expect(state.viewRenderCalls).toBeGreaterThanOrEqual(1);
      expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
    });

    // Connectors tab shows 3-channel connector and Configure keeps active parent = Apps
    fireEvent.click(screen.getByRole("tab", { name: /Connectors/i }));
    await waitFor(() => {
      expect(screen.getAllByText("github").length).toBeGreaterThanOrEqual(1);
      expect(
        screen.getByText(/Out: 1 action\(s\) · In: webhook · Views: 1 view\(s\)/i),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /^Configure$/i }));
    await waitFor(() => {
      const breadcrumb = within(screen.getByRole("navigation", { name: "Breadcrumb" }));
      expect(breadcrumb.getByRole("button", { name: "Apps" })).toBeInTheDocument();
      expect(breadcrumb.getByText("Configure github")).toBeInTheDocument();
    });

    // Returning via Breadcrumb parent MUST preserve the Connectors tab (not bounce back to Views!)
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "Breadcrumb" })).getByRole("button", {
        name: "Apps",
      }),
    );
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: /Connectors/i })).toHaveAttribute(
        "aria-selected",
        "true",
      );
    });

    // Outbox & Streams renders mixed pending/outcome_unknown/failed rows and reconciles outcome_unknown
    fireEvent.click(screen.getByRole("tab", { name: /Outbox & Streams/i }));
    await waitFor(() => {
      expect(screen.getByText(/gh-issue-42/i)).toBeInTheDocument();
      expect(screen.getByText(/gh-comment-43/i)).toBeInTheDocument();
      expect(screen.getByText(/gh-label-44/i)).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /^Reconcile$/i }));
    await waitFor(() => {
      expect(state.reconcileCalls).toEqual([
        { connector: "github", idempotencyKey: "gh-issue-42" },
      ]);
    });
  });

  it("filters files via Repo Company Contracts quick-jump buttons and renders System 4-tab footer utility", async () => {
    const { fetchMock } = createControlPlaneFetchMock();
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    const primaryNav = await screen.findByRole("navigation", { name: "Workspace navigation" });
    fireEvent.click(within(primaryNav).getByRole("button", { name: /^Repo$/i }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: ".sourdough/checks.json" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "protected_paths.json" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "company/widgets/" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "CHARTER.md" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "AGENTS.md" })).toBeInTheDocument();
      expect(screen.getByText("roadmap.md")).toBeInTheDocument();
    });

    // Clicking "Contracts" hides non-contract files like notes/roadmap.md while keeping contract files
    fireEvent.click(screen.getByRole("button", { name: "Contracts" }));
    await waitFor(() => {
      expect(screen.queryByText("roadmap.md")).toBeNull();
      expect(screen.getAllByText("CHARTER.md").length).toBeGreaterThanOrEqual(1);
      expect(screen.getByText("ops.view.json")).toBeInTheDocument();
    });

    // Clicking "company/widgets/" narrows strictly to widget manifests
    fireEvent.click(screen.getByRole("button", { name: "company/widgets/" }));
    await waitFor(() => {
      expect(screen.getByText("ops.view.json")).toBeInTheDocument();
      expect(screen.queryByText("roadmap.md")).toBeNull();
    });

    // Open System from footer -> strictly 4 tabs, zero "Apps & Outbox"
    const systemButtons = screen.getAllByRole("button", { name: /^System$/i });
    fireEvent.click(systemButtons[0]!);
    await waitFor(() => {
      const sysNav = within(screen.getByRole("navigation", { name: "System settings sections" }));
      const sectionBtns = sysNav.getAllByRole("button");
      expect(sectionBtns).toHaveLength(4);
      expect(sysNav.getByRole("button", { name: /^General & Runtime$/i })).toBeInTheDocument();
      expect(sysNav.getByRole("button", { name: /^Policies & Recovery/i })).toBeInTheDocument();
      expect(sysNav.getByRole("button", { name: /^Audit Log$/i })).toBeInTheDocument();
      expect(sysNav.getByRole("button", { name: /^Backup & Export$/i })).toBeInTheDocument();
      expect(sysNav.queryByRole("button", { name: /Apps & Outbox/i })).toBeNull();
    });

    // Backup & Export separates Portable Template Export vs. Operational Backup
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "System settings sections" })).getByRole(
        "button",
        { name: /^Backup & Export$/i },
      ),
    );
    await waitFor(() => {
      expect(screen.getByText("Portable Template Export")).toBeInTheDocument();
      expect(screen.getByText("Operational Backup")).toBeInTheDocument();
    });
  });

  it("deterministically redirects all 5 legacy URL query params both in router and mounted App", async () => {
    // Pure route resolver verification for all 5 legacy query params + deep-link stacks
    expect(resolveInitialRouteStack("?ws=briefings")).toEqual([
      { kind: "decisions", mode: undefined },
    ]);
    expect(resolveInitialRouteStack("?ws=flow")).toEqual([{ kind: "missions", view: "dag" }]);
    expect(resolveInitialRouteStack("?ws=work")).toEqual([{ kind: "missions", view: undefined }]);
    expect(resolveInitialRouteStack("?ws=app")).toEqual([{ kind: "apps", tab: undefined }]);
    expect(resolveInitialRouteStack("?ws=system&section=apps")).toEqual([
      { kind: "apps", tab: "connectors" },
    ]);
    expect(resolveInitialRouteStack("?ws=system&section=apps&tab=outbox")).toEqual([
      { kind: "apps", tab: "outbox" },
    ]);
    expect(resolveInitialRouteStack("?widget=company/widgets/ops.view.json")).toEqual([
      { kind: "apps", tab: "views" },
      { kind: "company_widget", widgetPath: "company/widgets/ops.view.json" },
    ]);

    const mountedCases: Array<{
      query: string;
      expectedActiveNav: string;
      assertExtra?: () => Promise<void>;
    }> = [
      { query: "?ws=briefings", expectedActiveNav: "Decisions" },
      {
        query: "?ws=flow",
        expectedActiveNav: "Missions",
        assertExtra: async () => {
          expect(await screen.findByRole("tab", { name: "DAG" })).toHaveAttribute(
            "aria-selected",
            "true",
          );
        },
      },
      { query: "?ws=work", expectedActiveNav: "Missions" },
      { query: "?ws=app", expectedActiveNav: "Apps" },
      {
        query: "?ws=system&section=apps",
        expectedActiveNav: "Apps",
        assertExtra: async () => {
          expect(await screen.findByRole("tab", { name: /Connectors/i })).toHaveAttribute(
            "aria-selected",
            "true",
          );
        },
      },
    ];

    for (const tc of mountedCases) {
      cleanup();
      while (activeSseClosers.length > 0) {
        activeSseClosers.pop()?.();
      }
      const { fetchMock } = createControlPlaneFetchMock();
      vi.stubGlobal("fetch", fetchMock);
      window.history.replaceState(null, "", `/${tc.query}`);
      render(<App />);
      const nav = await screen.findByRole("navigation", { name: "Workspace navigation" });
      const activeBtn = within(nav).getByRole("button", {
        name: new RegExp(`^${tc.expectedActiveNav}`, "i"),
      });
      await waitFor(() => {
        expect(
          activeBtn.getAttribute("aria-current") === "page" ||
            activeBtn.hasAttribute("data-active"),
        ).toBe(true);
      });
      if (tc.assertExtra) {
        await tc.assertExtra();
      }
    }
  });

  it("invalidates targeted TanStack Query slices on SSE events while preserving last-known-good data on transient 5xx", async () => {
    // Verify topic-to-slice query-key mapping
    expect(slicesForSseTopics(["work.updated"])).toContain("work");
    expect(slicesForSseTopics(["connector.updated"])).toEqual(
      expect.arrayContaining(["connectors", "outbox"]),
    );
    expect(slicesForSseTopics(["outbox.held"])).toContain("outbox");
    expect(slicesForSseTopics(["company.published"])).toContain("appViews");
    expect(slicesForSseTopics(["company.charter_updated"])).toEqual(
      expect.arrayContaining(["repoFiles", "repoCommits"]),
    );
    expect(slicesForSseTopics(["timer.updated"])).toContain("timers");

    const { fetchMock, state } = createControlPlaneFetchMock();
    vi.stubGlobal("fetch", fetchMock);

    window.history.replaceState(null, "", "/?ws=missions");
    render(<App />);

    // Initial work item renders via TanStack Query
    await waitFor(() => {
      expect(screen.getAllByText("Stabilize weekly reporting").length).toBeGreaterThanOrEqual(1);
    });

    // Wait for SSE stream to subscribe
    await waitFor(() => {
      const sseCalls = fetchMock.mock.calls.filter(([u]) => String(u).includes("/v1/admin/events"));
      expect(sseCalls.length).toBeGreaterThanOrEqual(1);
    });

    // Trigger transient 503 during SSE invalidation -> last-known-good mission MUST remain visible
    state.failWorkFetch = true;
    act(() => {
      state.pushSseEvent(1, "work.updated", {
        event_id: "evt_1",
        event_type: "work.updated",
        payload: { work_id: "wrk_1" },
      });
    });

    await waitFor(() => {
      expect(screen.getByText(/Showing last verified snapshot/i)).toBeInTheDocument();
      expect(screen.getByText(/failed to refresh work/i)).toBeInTheDocument();
    });
    expect(screen.getAllByText("Stabilize weekly reporting").length).toBeGreaterThanOrEqual(1);

    // Recover and push a new work item via SSE invalidation -> banner clears and updated item renders
    state.failWorkFetch = false;
    state.workItems = [
      ...state.workItems,
      {
        work_id: "wrk_2",
        title: "Audit Q4 quarterly filings",
        kind: "work",
        status: "open",
        health: "on_track",
        assignee_id: "ceo",
        reviewer_id: "board:owner",
        parent_id: null,
        version: 1,
        priority: 2,
        links: [],
        open_elicitations: [],
        created_at_ns: 1_700_000_000_000_000_000,
        updated_at_ns: 1_700_000_000_000_000_000,
      },
    ];

    act(() => {
      state.pushSseEvent(2, "work.created", {
        event_id: "evt_2",
        event_type: "work.created",
        payload: { work_id: "wrk_2" },
      });
    });

    await waitFor(() => {
      expect(screen.getAllByText("Audit Q4 quarterly filings").length).toBeGreaterThanOrEqual(1);
      expect(screen.queryByText(/Showing last verified snapshot/i)).toBeNull();
    });
  });
});
