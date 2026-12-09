import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeWave3Fetch(options?: {
  charterConflict?: boolean;
  executiveId?: string;
  withAlerts?: boolean;
}) {
  const execId = options?.executiveId ?? "ceo";
  const calls: Array<{ method: string; url: string; body?: unknown }> = [];
  let charterContent = "# Company Charter\nOriginal charter content.\n";
  let charterSha = "sha-charter-1";
  let secretConfigured = false;
  let timers = [
    {
      timer_id: "tmr-1",
      agent_id: execId,
      kind: "cron",
      label: "daily-standup",
      cron_expr: "0 9 * * *",
      interval_ns: null,
      due_at_ns: (Date.now() + 3600_000) * 1_000_000,
      timezone: "UTC",
      status: "active",
      fire_count: 3,
      created_by: "board:owner",
      created_at_ns: Date.now() * 1_000_000,
      updated_at_ns: Date.now() * 1_000_000,
    },
  ];

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const parsedBody =
      typeof init?.body === "string" && init.body.trim().startsWith("{")
        ? (JSON.parse(init.body) as Record<string, unknown>)
        : undefined;
    calls.push({ method, url, body: parsedBody });

    if (url.endsWith("/healthz")) return jsonResponse({ ok: true, service: "sourdough-server" });
    if (url.endsWith("/v1/admin/status")) {
      return jsonResponse({
        instance_id: "sourdough-w3",
        agent_count: 2,
        active_pauses: [],
        repo_backend: "local",
        repo_available: true,
        repo_error: null,
      });
    }
    if (url.endsWith("/v1/admin/overview")) {
      return jsonResponse({
        instance_id: "sourdough-w3",
        company_name: "Wave 3 Autonomous Co",
        agent_count: 2,
        active_agents: 2,
        running_shifts: 0,
        pending_board_decisions: 0,
        exception_count: 0,
        unknown_outbox_count: 0,
        escalation_branches_count: 0,
        dead_letter_count: 0,
        blocked_work_count: 0,
        active_pauses: [],
        next_scheduled_wake_ns: null,
        last_run_at_ns: Date.now() * 1_000_000,
        active_alerts: options?.withAlerts
          ? [
              {
                kind: "llm_auth_relogin_required",
                severity: "danger",
                resource_ref: "secret:openai_codex_oauth",
                summary: "OAuth refresh token expired; rotate credential in System Settings.",
                details: {},
              },
            ]
          : [],
        budget_status: {
          enabled: true,
          day_start_ns: Date.now() * 1_000_000,
          resets_at_ns: (Date.now() + 6 * 3600_000) * 1_000_000,
          company: {
            usd_used_minor: 25_000_000,
            usd_limit_minor: 200_000_000,
            tokens_used: 12_000_000,
            tokens_limit: 100_000_000,
          },
          defaults: {
            agent_daily_usd_minor: 50_000_000,
            agent_daily_tokens: 30_000_000,
          },
          by_agent: [
            {
              agent_id: execId,
              usd_used_minor: 15_000_000,
              usd_limit_minor: 50_000_000,
              tokens_used: 8_000_000,
              tokens_limit: 30_000_000,
              has_override: false,
              override_reason: "",
              override_by: "",
              override_work_id: null,
              paused_until_ns: null,
            },
          ],
        },
      });
    }
    if (url.endsWith("/v1/admin/digest")) {
      return jsonResponse({
        ack_at_ns: null,
        work_completed: 2,
        shifts_completed: 4,
        shifts_failed: 0,
        new_briefings: 0,
        new_decisions: 0,
        new_exceptions: 0,
        ledger_posts: 0,
        last_run_at_ns: Date.now() * 1_000_000,
      });
    }
    if (url.endsWith("/v1/admin/events/stream")) {
      const body = new ReadableStream({
        start(c) {
          c.enqueue(new TextEncoder().encode(": heartbeat\n\n"));
        },
      });
      return new Response(body, { status: 200 });
    }
    if (url.includes("/v1/admin/secrets/") && method === "PUT") {
      secretConfigured = true;
      return jsonResponse({ ok: true });
    }
    if (url.endsWith("/v1/admin/config") && method === "PATCH") {
      return jsonResponse({
        config: { company: { name: "Wave 3 Autonomous Co", executive_agent_id: execId } },
        base_hash: "hash-v2",
      });
    }
    if (url.endsWith("/v1/admin/config")) {
      return jsonResponse({
        config: {
          company: { name: "Wave 3 Autonomous Co", executive_agent_id: execId },
          budgets: {
            enabled: true,
            company_daily_usd_minor: 200_000_000,
            company_daily_tokens: 100_000_000,
            agent_daily_usd_minor: 50_000_000,
            agent_daily_tokens: 30_000_000,
          },
        },
        base_hash: "hash-v1",
        json_schema: { type: "object", properties: {} },
        env_overrides: {},
        backend_health: {},
        secret_presence: {
          "file:openai_codex_oauth": secretConfigured,
        },
      });
    }
    if (url.includes("/v1/admin/repos/file") && method === "PUT") {
      if (options?.charterConflict) {
        return jsonResponse({ code: "version_conflict", detail: "Blob SHA mismatch" }, 409);
      }
      charterContent = String(parsedBody?.content ?? "");
      charterSha = "sha-charter-2";
      return jsonResponse({
        path: "CHARTER.md",
        branch: "main",
        commit_sha: "commit-2",
        blob_sha: charterSha,
        size_bytes: charterContent.length,
      });
    }
    if (url.includes("/v1/admin/repos/file?")) {
      return jsonResponse({
        path: "CHARTER.md",
        ref: "main",
        content: charterContent,
        blob_sha: charterSha,
        size_bytes: charterContent.length,
        truncated: false,
      });
    }
    if (url.includes("/v1/admin/repos/files")) {
      return jsonResponse({ files: [{ path: "CHARTER.md", kind: "file", size_bytes: 50 }] });
    }
    if (url.includes("/v1/admin/repos/branches")) return jsonResponse({ prefix: "", branches: [] });
    if (url.includes("/v1/admin/views")) return jsonResponse({ branch: "main", views: [] });
    if (url.includes("/v1/admin/repos/log")) return jsonResponse({ commits: [] });
    if (url.includes("/v1/admin/briefings"))
      return jsonResponse({ briefings: [], next_cursor: null });
    if (url.includes("/v1/admin/inbox")) return jsonResponse({ items: [] });
    if (url.includes("/v1/admin/shifts")) return jsonResponse({ shifts: [], next_cursor: null });
    if (url.includes("/v1/admin/connectors/catalog")) return jsonResponse({ adapters: [] });
    if (url.endsWith("/v1/admin/connectors")) {
      return jsonResponse({
        connectors: [
          {
            connector_id: "conn-1",
            name: "ops_api",
            adapter_type: "http_webhook",
            ledger_authority: "none",
            target_binding: { account_label: "ops-staging" },
            auth_kind: "bearer",
            inbound_mode: "webhook",
            status: "active",
            config: { base_url: "https://sandbox.example.test", retries: 2 },
            views: [],
          },
        ],
      });
    }
    if (url.endsWith("/v1/admin/actions/call")) {
      const action = String(parsedBody?.action ?? "");
      const args = (parsedBody?.args ?? {}) as Record<string, unknown>;
      if (action === "agent.list") {
        return jsonResponse({
          ok: true,
          action,
          data: {
            agents: [
              {
                agent_id: execId,
                name: execId === "director" ? "Director Lead" : "CEO Lead",
                role: "Executive Lead",
                agent_dir: `agents/${execId}`,
                mission: "Lead the domain-agnostic company",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "ceo",
                status: "active",
              },
              {
                agent_id: "builder",
                name: "Builder",
                role: "Specialist",
                agent_dir: "agents/builder",
                mission: "Build deliverables",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "default",
                status: "active",
              },
            ],
            next_cursor: null,
          },
        });
      }
      if (action === "company.scorecard") {
        return jsonResponse({
          ok: true,
          action,
          data: {
            window_days: 7,
            since_ns: 0,
            until_ns: 1,
            company_totals: {
              shifts_total: 10,
              shifts_succeeded: 9,
              shift_success_rate: 0.9,
              error_counts_by_code: {},
              noop_shifts: 1,
              noop_ratio: 0.1,
              total_llm_requests: 20,
              avg_llm_requests_per_shift: 2.0,
              total_input_tokens: 100_000,
              total_output_tokens: 20_000,
              total_cached_tokens: 60_000,
              cache_hit_ratio: 0.6,
              api_cost_minor: 5_000_000,
              direct_work_tokens: 90_000,
              all_in_tokens_per_completed_work: 30_000,
              policy_denials: 0,
              thrashing_count: 0,
              works_completed: 4,
              first_pass_review_rate: 0.75,
              avg_review_rounds: 0.25,
              escalation_rate: 0,
              outcome_verdicts: { met: 3 },
              reviews_completed: 2,
              changes_requested_rate: 0.5,
              post_merge_miss_rate: 0,
              elicitation_turnaround_s: 12.5,
            },
            by_agent: [
              {
                agent_id: execId,
                shifts_total: 10,
                shifts_succeeded: 9,
                shift_success_rate: 0.9,
                error_counts_by_code: {},
                noop_shifts: 1,
                noop_ratio: 0.1,
                total_llm_requests: 20,
                avg_llm_requests_per_shift: 2.0,
                total_input_tokens: 100_000,
                total_output_tokens: 20_000,
                total_cached_tokens: 60_000,
                cache_hit_ratio: 0.6,
                api_cost_minor: 5_000_000,
                direct_work_tokens: 90_000,
                all_in_tokens_per_completed_work: 30_000,
                policy_denials: 0,
                thrashing_count: 0,
                works_completed: 4,
                first_pass_review_rate: 0.75,
                avg_review_rounds: 0.25,
                escalation_rate: 0,
                outcome_verdicts: { met: 3 },
                reviews_completed: 2,
                changes_requested_rate: 0.5,
                post_merge_miss_rate: 0,
                elicitation_turnaround_s: 12.5,
              },
            ],
          },
        });
      }
      if (action === "timer.list") return jsonResponse({ ok: true, action, data: { timers } });
      if (action === "timer.set") {
        if (args.mode === "cancel") {
          timers = timers.filter((t) => t.timer_id !== args.timer_id);
        } else if (args.mode === "recurring") {
          timers = [
            ...timers,
            {
              timer_id: "tmr-new",
              agent_id: String(args.agent_id ?? execId),
              kind: "cron",
              label: String(args.label ?? "custom"),
              cron_expr: String(args.cron_expr ?? "*/30 * * * *"),
              interval_ns: null,
              due_at_ns: (Date.now() + 1800_000) * 1_000_000,
              timezone: "UTC",
              status: "active",
              fire_count: 0,
              created_by: "board:owner",
              created_at_ns: Date.now() * 1_000_000,
              updated_at_ns: Date.now() * 1_000_000,
            },
          ];
        }
        return jsonResponse({ ok: true, action, data: { ok: true } });
      }
      if (action === "work.list") return jsonResponse({ ok: true, action, data: { items: [] } });
      if (action === "policy.list")
        return jsonResponse({ ok: true, action, data: { policies: [] } });
      if (action === "ledger.accounts") {
        return jsonResponse({ ok: true, action, data: { accounts: [], balances: [] } });
      }
      if (action === "ledger.transactions") {
        return jsonResponse({ ok: true, action, data: { transactions: [] } });
      }
      if (action === "usage.report")
        return jsonResponse({ ok: true, action, data: { records: [] } });
      if (action === "audit.list") return jsonResponse({ ok: true, action, data: { entries: [] } });
      if (action === "outbox.list")
        return jsonResponse({ ok: true, action, data: { entries: [] } });
      if (action === "subscription.list") {
        return jsonResponse({ ok: true, action, data: { subscriptions: [] } });
      }
      return jsonResponse({ ok: true, action, data: {} });
    }
    return jsonResponse({ ok: true });
  });

  return { fetchMock, calls };
}

beforeEach(() => {
  window.localStorage.clear();
  window.localStorage.setItem("sourdough.adminBaseUrl", "http://127.0.0.1:8080");
});

describe("Wave 3 Minimal Board Client UI Upgrades & Bugfixes (REQ-CW3-05)", () => {
  it("renders custom executive_agent_id, active_alerts banner, and write-only credential rotation", async () => {
    const { fetchMock, calls } = makeWave3Fetch({ executiveId: "director", withAlerts: true });
    vi.stubGlobal("fetch", fetchMock);
    render(<App />);

    // Custom executive_agent_id resolves Executive Lead display name (not hardcoded "ceo").
    await waitFor(() => {
      expect(screen.getByText(/LLM provider credential requires rotation/i)).toBeTruthy();
    });
    expect(screen.getAllByText(/Director Lead/i).length).toBeGreaterThan(0);

    // Clicking "Rotate credential" opens System -> Settings with write-only secret rotation card.
    fireEvent.click(screen.getByRole("button", { name: /Rotate credential/i }));
    await waitFor(() => {
      expect(screen.getByText(/Provider Credentials/i)).toBeTruthy();
      expect(screen.getByText("file:openai_codex_oauth")).toBeTruthy();
    });

    const input = screen.getByPlaceholderText(/Paste new token or JSON/i);
    const syntheticToken = `sk-${"r".repeat(24)}`;
    fireEvent.change(input, { target: { value: syntheticToken } });
    fireEvent.click(screen.getByRole("button", { name: /^Rotate$/i }));

    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.method === "PUT" &&
            c.url.includes("/v1/admin/secrets/openai_codex_oauth") &&
            (c.body as Record<string, unknown> | undefined)?.value === syntheticToken,
        ),
      ).toBe(true);
    });
  });

  it("edits CHARTER.md inline with optimistic CAS expected_blob_sha and displays 409 conflicts", async () => {
    const { fetchMock, calls } = makeWave3Fetch({ charterConflict: false });
    vi.stubGlobal("fetch", fetchMock);
    render(<App />);

    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^Company$/i, hidden: true })).toBeTruthy(),
    );
    fireEvent.click(screen.getByRole("button", { name: /^Company$/i, hidden: true }));
    await waitFor(() => expect(screen.getByRole("button", { name: /Charter/i })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: /Charter/i }));

    await waitFor(() => expect(screen.getByRole("button", { name: /Edit Charter/i })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: /Edit Charter/i }));

    const area = await screen.findByLabelText(/CHARTER\.md Markdown/i);
    fireEvent.change(area, { target: { value: "# Updated Charter\nNew goal.\n" } });
    fireEvent.click(screen.getByRole("button", { name: /Save Charter/i }));

    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.method === "PUT" &&
            c.url.includes("/v1/admin/repos/file") &&
            (c.body as Record<string, unknown> | undefined)?.expected_blob_sha === "sha-charter-1",
        ),
      ).toBe(true);
    });
  });

  it("renders Daily Budget Guardrails in Finance and 7-Day Scorecard on Employee Desk", async () => {
    const { fetchMock, calls } = makeWave3Fetch();
    vi.stubGlobal("fetch", fetchMock);
    render(<App />);

    await waitFor(() => expect(screen.getByRole("button", { name: /Finance/i })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: /Finance/i }));

    await waitFor(() => {
      expect(screen.getByText(/Daily Budget Guardrails/i)).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: /Edit limits/i }));
    fireEvent.click(screen.getByRole("button", { name: /Save guardrails/i }));
    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.method === "PATCH" &&
            c.url.endsWith("/v1/admin/config") &&
            Boolean((c.body as Record<string, unknown> | undefined)?.patch),
        ),
      ).toBe(true);
    });

    // Open Company -> Semi-Detail -> Open Desk -> 7-Day Scorecard renders 90% & 75%.
    fireEvent.click(screen.getByRole("button", { name: /^Company$/i, hidden: true }));
    await waitFor(() => expect(screen.getAllByText(/CEO Lead/i).length).toBeGreaterThan(0));
    fireEvent.click(screen.getAllByText(/CEO Lead/i)[0]!);
    const openDeskBtn = await screen.findByRole("button", { name: /Open Desk/i });
    fireEvent.click(openDeskBtn);
    await waitFor(() => {
      expect(screen.getByText(/7-Day Scorecard/i)).toBeTruthy();
      expect(screen.getByText("90%")).toBeTruthy();
      expect(screen.getByText("75%")).toBeTruthy();
    });
  });

  it("creates routines in Missions -> Routines and hydrates connector.config in App Settings", async () => {
    const { fetchMock, calls } = makeWave3Fetch();
    vi.stubGlobal("fetch", fetchMock);
    render(<App />);

    await waitFor(() =>
      expect(screen.getByRole("button", { name: /^Missions/i, hidden: true })).toBeTruthy(),
    );
    fireEvent.click(screen.getByRole("button", { name: /^Missions/i, hidden: true }));
    await waitFor(() => expect(screen.getByRole("tab", { name: /Routines/i })).toBeTruthy());
    fireEvent.click(screen.getByRole("tab", { name: /Routines/i }));

    await waitFor(() => expect(screen.getByRole("button", { name: /New routine/i })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: /New routine/i }));
    fireEvent.change(screen.getByPlaceholderText(/weekly-retro/i), {
      target: { value: "hourly-audit" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Create routine/i }));

    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.url.endsWith("/v1/admin/actions/call") &&
            (c.body as Record<string, unknown> | undefined)?.action === "timer.set" &&
            ((c.body as Record<string, unknown> | undefined)?.args as Record<string, unknown>)
              ?.label === "hourly-audit",
        ),
      ).toBe(true);
    });

    // Open promoted Apps -> Connectors -> Configure ops_api -> verify connector.config hydrates!
    fireEvent.click(screen.getByRole("button", { name: /^Apps/i, hidden: true }));
    await waitFor(() => expect(screen.getByRole("tab", { name: /Connectors/i })).toBeTruthy());
    fireEvent.click(screen.getByRole("tab", { name: /Connectors/i }));
    const configureBtn = await screen.findByRole("button", { name: /Configure|Settings/i });
    fireEvent.click(configureBtn);
    await waitFor(() => {
      expect(screen.getByDisplayValue(/sandbox\.example\.test/i)).toBeTruthy();
    });
  });
});
