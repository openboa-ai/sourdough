import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeSeededFetch(options?: {
  bootstrapped?: boolean;
  configConflict?: boolean;
  approveConflict?: boolean;
  sseUnauthorized?: boolean;
  paused?: boolean;
  sseEvents?: Array<{ id: number; event: string; data: Record<string, unknown> }>;
}) {
  let bootstrapped = options?.bootstrapped ?? true;
  let ackAtNs: number | null = null;
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/healthz")) return jsonResponse({ ok: true, service: "sourdough-server" });
    if (url.endsWith("/v1/admin/status")) {
      return jsonResponse({
        instance_id: "sourdough-main",
        agent_count: bootstrapped ? 2 : 0,
        active_pauses: options?.paused ? ["company:all"] : [],
        repo_backend: "local",
        repo_available: true,
        repo_error: null,
      });
    }
    if (url.endsWith("/v1/admin/overview")) {
      return jsonResponse({
        instance_id: "sourdough-main",
        company_name: "Acme Autonomous Co",
        agent_count: bootstrapped ? 2 : 0,
        active_agents: bootstrapped ? 2 : 0,
        running_shifts: 0,
        pending_board_decisions: bootstrapped ? 1 : 0,
        exception_count: 0,
        unknown_outbox_count: 0,
        escalation_branches_count: 0,
        dead_letter_count: 0,
        blocked_work_count: 0,
        active_pauses: options?.paused ? ["company:all"] : [],
        next_scheduled_wake_ns: null,
        last_run_at_ns: Date.now() * 1_000_000,
      });
    }
    if (url.endsWith("/v1/admin/digest")) {
      return jsonResponse({
        ack_at_ns: ackAtNs,
        work_completed: 2,
        shifts_completed: 4,
        shifts_failed: 0,
        new_briefings: 1,
        new_decisions: 1,
        new_exceptions: 0,
        ledger_posts: 1,
        last_run_at_ns: Date.now() * 1_000_000,
      });
    }
    if (url.endsWith("/v1/admin/board/ack") && init?.method === "POST") {
      ackAtNs = Date.now() * 1_000_000;
      return jsonResponse({ ack_at_ns: ackAtNs });
    }
    if (url.includes("/v1/admin/work/") && url.endsWith("/approve") && init?.method === "POST") {
      if (options?.approveConflict) {
        return jsonResponse(
          {
            code: "merge_conflict",
            detail: "Branch work/q1-cadence conflicts with main.",
            hint: "Send back to Executive Lead to rebase onto main.",
          },
          409,
        );
      }
      return jsonResponse({
        work_id: "w-1",
        status: "done",
        merged_branch: "work/q1-cadence",
        unblocked_work_ids: ["w-2"],
      });
    }
    if (url.includes("/v1/admin/briefings")) {
      return jsonResponse({
        briefings: [
          {
            entry_id: 1,
            work_id: "w-1",
            work_title: "Publish Q1 operating cadence",
            work_kind: "initiative",
            work_status: "in_review",
            health: "on_track",
            outcome_status: "none",
            entry_kind: "status_update",
            author_id: "agent:ceo",
            body: "Charter reviewed and initial operating plan ready in CHARTER.md.",
            links: ["CHARTER.md"],
            meta: { health: "on_track", audience: "board" },
            created_at_ns: Date.now() * 1_000_000,
            reply_count: 0,
            replies: [],
          },
        ],
        next_cursor: null,
      });
    }
    if (url.includes("/v1/admin/inbox")) {
      return jsonResponse({ items: [] });
    }
    if (url.includes("/v1/admin/repos/branches")) {
      return jsonResponse({
        prefix: "",
        branches: [
          {
            name: "work/q1-cadence",
            kind: "work",
            sha: "abc1234def5678",
            subject: "Draft Q1 cadence",
            committed_at_ns: Date.now() * 1_000_000,
          },
        ],
      });
    }
    if (url.includes("/v1/admin/repos/diff")) {
      return jsonResponse({
        base: "main",
        head: "work/q1-cadence",
        diff: "diff --git a/CHARTER.md b/CHARTER.md\n@@ -1 +1,2 @@\n # Charter\n+Weekly executive cadence\n",
      });
    }
    if (url.endsWith("/v1/admin/bootstrap")) {
      bootstrapped = true;
      return jsonResponse({ agents_created: 2, accounts_created: 7 });
    }
    if (url.endsWith("/v1/admin/events/stream")) {
      if (options?.sseUnauthorized) {
        return jsonResponse({ detail: "Unauthorized" }, 401);
      }
      const events = options?.sseEvents ?? [];
      const body = new ReadableStream({
        start(c) {
          c.enqueue(new TextEncoder().encode(": heartbeat\n\n"));
          if (events.length > 0) {
            setTimeout(() => {
              for (const ev of events) {
                const payload = `id: ${ev.id}\nevent: ${ev.event}\ndata: ${JSON.stringify(ev.data)}\n\n`;
                c.enqueue(new TextEncoder().encode(payload));
              }
            }, 30);
          }
        },
      });
      return new Response(body, { status: 200 });
    }
    if (url.endsWith("/v1/admin/config") && init?.method === "PATCH") {
      if (options?.configConflict) {
        return jsonResponse(
          { code: "version_conflict", detail: "Configuration changed concurrently." },
          409,
        );
      }
      return jsonResponse({
        config: { company: { name: "sourdough-main", max_parallel_agents: 4 } },
        base_hash: "hash-v2",
      });
    }
    if (url.endsWith("/v1/admin/config")) {
      return jsonResponse({
        config: { company: { name: "sourdough-main", max_parallel_agents: 4 } },
        base_hash: "hash-v1",
        json_schema: {
          type: "object",
          $defs: {
            CompanySettings: {
              type: "object",
              properties: {
                name: { type: "string", title: "Company Name" },
                max_parallel_agents: { type: "integer", title: "Max Parallel Agents" },
              },
            },
          },
          properties: {
            company: { $ref: "#/$defs/CompanySettings", title: "Company" },
          },
        },
        env_overrides: {},
        backend_health: {
          repo_store: { ok: true, backend: "local", detail: null },
        },
      });
    }
    if (url.includes("/v1/admin/connectors/catalog")) {
      return jsonResponse({ adapters: [] });
    }
    if (url.endsWith("/v1/admin/connectors")) {
      return jsonResponse({
        connectors: [
          {
            connector_id: "conn-1",
            name: "deploy",
            adapter_type: "http_webhook",
            ledger_authority: "none",
            target_binding: { account_label: "deploy-prod" },
            auth_kind: "bearer",
            inbound_mode: "webhook",
            status: "active",
            views: [{ view_id: "releases", title: "Releases", layout: "metrics" }],
          },
        ],
      });
    }
    if (url.includes("/v1/connectors/deploy/views/releases")) {
      return jsonResponse({
        connector: "deploy",
        view_id: "releases",
        layout: "metrics",
        cached_at_ns: Date.now() * 1_000_000,
        stale: false,
        data: { items: [{ label: "Active Releases", value: "3" }] },
      });
    }
    if (url.includes("/v1/admin/repos/file?")) {
      const parsedUrl = new URL(url, "http://127.0.0.1:8080");
      const reqPath = parsedUrl.searchParams.get("path") ?? "CHARTER.md";
      return jsonResponse({
        path: reqPath,
        ref: "main",
        content: `# Contents of ${reqPath}`,
        size_bytes: 24,
        truncated: false,
      });
    }
    if (url.includes("/v1/admin/repos/files")) {
      return jsonResponse({
        files: [
          { path: "CHARTER.md", kind: "file", size_bytes: 83 },
          { path: "agents/ceo/AGENTS.md", kind: "file", size_bytes: 100 },
        ],
      });
    }
    if (url.includes("/v1/admin/repos/log")) {
      return jsonResponse({ commits: [] });
    }
    if (url.includes("/v1/admin/views")) {
      return jsonResponse({ branch: "main", views: [] });
    }
    if (url.includes("/v1/admin/shifts")) {
      return jsonResponse({ shifts: [], next_cursor: null });
    }
    if (url.endsWith("/v1/admin/actions/call")) {
      const parsed = JSON.parse(String(init?.body ?? "{}")) as {
        action: string;
        args?: Record<string, unknown>;
      };
      if (parsed.action === "agent.list") {
        return jsonResponse({
          ok: true,
          action: "agent.list",
          data: {
            agents: [
              {
                agent_id: "ceo",
                name: "Executive Lead",
                agent_dir: "agents/ceo",
                mission: "Deliver CHARTER.md objectives",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "default",
                status: "active",
              },
              {
                agent_id: "finance",
                name: "Finance & Accounting",
                agent_dir: "agents/finance",
                mission: "Maintain balanced general ledger",
                adapter: "acp",
                provider: "openai_codex",
                execution_profile_ref: "default",
                status: "active",
              },
            ],
          },
        });
      }
      if (parsed.action === "work.get") {
        return jsonResponse({
          ok: true,
          action: "work.get",
          data: {
            work_id: "w-1",
            kind: "initiative",
            title: "Publish Q1 operating cadence",
            status: "in_review",
            health: "on_track",
            priority: 1,
            assignee_id: "ceo",
            reviewer_id: "board:owner",
            version: 1,
            links: ["work/q1-cadence"],
            description: "Draft weekly executive review rhythm.",
            expected_outcome: "Weekly reviews run with zero missed milestones.",
            outcome_status: "none",
            dependents: ["w-2"],
            open_elicitations: [],
            entries: [
              {
                entry_id: 1,
                work_id: "w-1",
                author_id: "agent:ceo",
                kind: "status_update",
                reply_to_entry_id: null,
                body: "Charter reviewed and initial operating plan ready in CHARTER.md.",
                mentions: [],
                links: [],
                meta: { health: "on_track", audience: "board" },
                created_at_ns: Date.now() * 1_000_000,
              },
            ],
            execution_stats: {
              shift_count: 2,
              total_input_tokens: 3200,
              total_cached_tokens: 1800,
              total_output_tokens: 450,
              total_api_cost_minor: 2500,
              last_shift_id: "sh-1",
              last_shift_at_ns: Date.now() * 1_000_000,
            },
          },
        });
      }
      if (parsed.action === "work.list") {
        return jsonResponse({
          ok: true,
          action: "work.list",
          data: {
            items: [
              {
                work_id: "w-1",
                kind: "initiative",
                title: "Publish Q1 operating cadence",
                status: "in_review",
                health: "on_track",
                priority: 1,
                assignee_id: "ceo",
                reviewer_id: "board:owner",
                version: 1,
                links: ["work/q1-cadence"],
                description: "Draft weekly executive review rhythm.",
                dependents: ["w-2"],
                open_elicitations: [],
              },
              {
                work_id: "w-peer-bare",
                kind: "work",
                title: "Internal Finance peer check",
                status: "in_review",
                priority: 2,
                assignee_id: "finance",
                reviewer_id: "ceo",
                version: 1,
                description: "Internal review handled autonomously by Executive Lead.",
                open_elicitations: [],
              },
              {
                work_id: "w-peer-prefixed",
                kind: "work",
                title: "Internal prefixed peer check",
                status: "in_review",
                priority: 2,
                assignee_id: "finance",
                reviewer_id: "agent:ceo",
                version: 1,
                description: "Internal review with agent prefix.",
                open_elicitations: [],
              },
            ],
            next_cursor: null,
          },
        });
      }
      if (parsed.action === "policy.list") {
        if (parsed.args?.mode === "bindings") {
          return jsonResponse({
            ok: true,
            action: "policy.list",
            data: {
              bindings: [
                {
                  binding_id: "b-1",
                  subject_type: "agent",
                  subject_id: "ceo",
                  policy_id: "pol-exec",
                  policy_name: "executive-default",
                  effect: "grant",
                },
              ],
            },
          });
        }
        return jsonResponse({
          ok: true,
          action: "policy.list",
          data: {
            policies: [
              {
                policy_id: "pol-exec",
                name: "executive-default",
                effect: "grant",
                description: "Default executive authority",
                statements: [
                  {
                    action: "work.*",
                    resource: "*",
                    effect: "allow",
                  },
                ],
              },
            ],
          },
        });
      }
      return jsonResponse({ ok: true, action: parsed.action, data: {} });
    }
    return jsonResponse({});
  });
}

describe("Sourdough Board Client v3 production workflows", () => {
  it("renders Day-0 Founding Wizard when agent_count == 0 and lands on Living Organization", async () => {
    vi.stubGlobal("fetch", makeSeededFetch({ bootstrapped: false }));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Day-0 Founding Wizard")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Found company" }));

    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });
    expect(screen.queryByText("0ms Pause")).not.toBeInTheDocument();
    expect(screen.queryByText("agent:ceo")).not.toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it("displays pure Employee Living Fleet, separated Board Sign-off pill, Apps rail, and Pause confirmation", async () => {
    vi.stubGlobal("fetch", makeSeededFetch({ bootstrapped: true }));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    // Main screen is pure Employee Desks ONLY — separated Board Sign-off pill lives cleanly in Topbar
    const signOffPill = screen.getByRole("button", {
      name: /Board sign-off: Publish Q1 operating cadence/i,
    });
    expect(signOffPill).toBeInTheDocument();
    expect(screen.getAllByText(/Executive Lead/).length).toBeGreaterThan(0);

    // Clicking Topbar Board Sign-off pill opens separated Decisions & Briefings workspace
    fireEvent.click(signOffPill);
    await waitFor(() => {
      expect(
        screen.getByRole("heading", { name: "Publish Q1 operating cadence" }),
      ).toBeInTheDocument();
    });
    expect(screen.getAllByText(/Board/i).length).toBeGreaterThan(0);

    // Promoted Apps workspace exposes connected app read-through views cleanly
    fireEvent.click(screen.getByRole("button", { name: /^Apps/i, hidden: true }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Releases/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /Releases/i }));
    await waitFor(() => {
      expect(screen.getByText("Active Releases")).toBeInTheDocument();
    });

    // Pause opens consequence confirmation dialog with What changes / Stays untouched
    fireEvent.click(screen.getByRole("button", { name: "Pause", hidden: true }));
    await waitFor(() => {
      expect(screen.getByText("Pause all autonomous operations?")).toBeInTheDocument();
    });
    expect(screen.getAllByText("What changes").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("Stays untouched").length).toBeGreaterThanOrEqual(1);
    vi.unstubAllGlobals();
  });

  it("handles CAS 409 conflict cleanly on System Settings with recursive schema form", async () => {
    vi.stubGlobal("fetch", makeSeededFetch({ bootstrapped: true, configConflict: true }));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "System", hidden: true }));

    await waitFor(() => {
      expect(screen.getByLabelText("Company Name")).toBeInTheDocument();
    });
    // Edit a nested field rendered via recursive $defs/$ref resolution
    const companyNameInput = screen.getByLabelText("Company Name");
    fireEvent.change(companyNameInput, { target: { value: "Acme Renamed" } });

    // Sticky save bar appears once dirty
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Save settings" })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));

    await waitFor(() => {
      expect(screen.getByText(/Settings changed while editing/i)).toBeInTheDocument();
    });
    expect(screen.getByText(/Your unsaved draft/i)).toBeInTheDocument();
    expect(screen.getByText(/Server latest/i)).toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it("approves proposal atomically via POST /v1/admin/work/{id}/approve behind ConsequenceConfirmDialog", async () => {
    const fetchMock = makeSeededFetch({ bootstrapped: true });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Board sign-off:/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /Board sign-off:/i }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Merge & Approve/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /Merge & Approve/i }));

    // Symmetric consequence confirmation dialog gates merge
    await waitFor(() => {
      expect(
        screen.getByText(/Merge & approve "Publish Q1 operating cadence"/i),
      ).toBeInTheDocument();
    });
    const confirmBtns = screen.getAllByRole("button", { name: /Merge & Approve/i });
    fireEvent.click(confirmBtns[confirmBtns.length - 1]!);

    await waitFor(() => {
      const approveCalls = fetchMock.mock.calls.filter(
        ([url, init]) =>
          String(url).endsWith("/v1/admin/work/w-1/approve") && init?.method === "POST",
      );
      expect(approveCalls.length).toBe(1);
      const payload = JSON.parse(String(approveCalls[0]?.[1]?.body ?? "{}")) as Record<
        string,
        unknown
      >;
      expect(payload).toMatchObject({ expected_version: 1 });
    });
    vi.unstubAllGlobals();
  });

  it("surfaces 409 merge conflict recovery button to send branch back for rebase", async () => {
    const fetchMock = makeSeededFetch({ bootstrapped: true, approveConflict: true });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Board sign-off:/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /Board sign-off:/i }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Merge & Approve/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /Merge & Approve/i }));
    await waitFor(() => {
      expect(
        screen.getByText(/Merge & approve "Publish Q1 operating cadence"/i),
      ).toBeInTheDocument();
    });
    const confirmBtns = screen.getAllByRole("button", { name: /Merge & Approve/i });
    fireEvent.click(confirmBtns[confirmBtns.length - 1]!);

    await waitFor(() => {
      expect(screen.getByText("Merge conflict on main")).toBeInTheDocument();
    });

    const rebaseBtn = screen.getByRole("button", {
      name: /Send back to Executive Lead to rebase/i,
    });
    fireEvent.click(rebaseBtn);

    await waitFor(() => {
      const updateCalls = fetchMock.mock.calls
        .filter(([url]) => String(url).endsWith("/v1/admin/actions/call"))
        .map(
          ([, init]) =>
            JSON.parse(String(init?.body ?? "{}")) as {
              action: string;
              args?: Record<string, unknown>;
            },
        )
        .filter((c) => c.action === "work.update");
      expect(updateCalls.length).toBe(1);
      expect(updateCalls[0]?.args).toMatchObject({
        work_id: "w-1",
        status: "open",
      });
      expect(String(updateCalls[0]?.args?.review_feedback ?? "").toLowerCase()).toContain("rebase");
    });
    vi.unstubAllGlobals();
  });

  it("acknowledges digest only on explicit Board click (never auto-acking on load)", async () => {
    const fetchMock = makeSeededFetch({ bootstrapped: true });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Acknowledge" })).toBeInTheDocument();
    });

    // Must never auto-acknowledge on page load
    const ackCallsBefore = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith("/v1/admin/board/ack"),
    );
    expect(ackCallsBefore.length).toBe(0);

    fireEvent.click(screen.getByRole("button", { name: "Acknowledge" }));

    await waitFor(() => {
      const ackCallsAfter = fetchMock.mock.calls.filter(
        ([url, init]) => String(url).endsWith("/v1/admin/board/ack") && init?.method === "POST",
      );
      expect(ackCallsAfter.length).toBe(1);
    });
    vi.unstubAllGlobals();
  });

  it("opens full-width Proposal Diff Review and Charter & Authority views with integrated Breadcrumb return", async () => {
    vi.stubGlobal("fetch", makeSeededFetch({ bootstrapped: true }));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Board sign-off:/i })).toBeInTheDocument();
    });

    // Open Charter & Boundaries directly from Living Fleet header
    fireEvent.click(screen.getByRole("button", { name: "Charter & Boundaries" }));
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /Propose Charter amendment/i }),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Go back" }));
    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    // Open separated Board Sign-off -> Review full diff -> Go back
    fireEvent.click(screen.getByRole("button", { name: /Board sign-off:/i }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Review full diff/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /Review full diff/i }));

    await waitFor(() => {
      expect(screen.getByRole("region", { name: "Git diff" })).toBeInTheDocument();
    });
    expect(screen.getByText(/Weekly executive cadence/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Go back" }));
    await waitFor(() => {
      expect(
        screen.getByLabelText("Exceptions and decisions requiring your attention"),
      ).toBeInTheDocument();
    });
    vi.unstubAllGlobals();
  });

  it("consumes deep-linked repository file once without infinite refetch loop", async () => {
    const fetchMock = makeSeededFetch({ bootstrapped: true });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    // Open separated Decisions workspace -> switch to Updates mode -> briefing auto-selects with CHARTER.md chip
    fireEvent.click(screen.getByRole("button", { name: /^Decisions/i, hidden: true }));
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: /Updates/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("tab", { name: /Updates/i }));
    await waitFor(() => {
      expect(
        screen.getAllByText(/Charter reviewed and initial operating plan ready/).length,
      ).toBeGreaterThan(0);
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "CHARTER.md" })).toBeInTheDocument();
    });

    // Click artifact chip on briefing stage to deep-link into Repository
    fireEvent.click(screen.getByRole("button", { name: "CHARTER.md" }));

    await waitFor(() => {
      expect(screen.getByText("Contents of CHARTER.md")).toBeInTheDocument();
    });

    const initialReads = fetchMock.mock.calls.filter(([url]) =>
      String(url).includes("/v1/admin/repos/file?"),
    ).length;
    expect(initialReads).toBe(1);

    // Selecting a second file in the Yogurt WAI-ARIA Tree sticks and does not get overridden by the consumed deep link
    const repoTree = screen.getByRole("tree", { name: "Repository files" });
    expect(repoTree).toBeInTheDocument();
    const agentsItem = screen.getByRole("treeitem", { name: /AGENTS\.md/i });
    fireEvent.click(agentsItem);
    await waitFor(() => {
      expect(screen.getByText("Contents of agents/ceo/AGENTS.md")).toBeInTheDocument();
    });

    const readsAfterSwitch = fetchMock.mock.calls.filter(([url]) =>
      String(url).includes("/v1/admin/repos/file?"),
    ).length;
    expect(readsAfterSwitch).toBe(2);
    vi.unstubAllGlobals();
  });

  it("filters internal peer reviews out of Exceptions & Decisions and gates connector removal behind confirmation", async () => {
    const fetchMock = makeSeededFetch({ bootstrapped: true });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Board sign-off:/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /Board sign-off:/i }));

    await waitFor(() => {
      expect(
        screen.getByLabelText("Exceptions and decisions requiring your attention"),
      ).toBeInTheDocument();
    });
    const decisionsPane = screen.getByLabelText(
      "Exceptions and decisions requiring your attention",
    );
    expect(
      within(decisionsPane).queryByText("Internal Finance peer check"),
    ).not.toBeInTheDocument();
    expect(
      within(decisionsPane).queryByText("Internal prefixed peer check"),
    ).not.toBeInTheDocument();

    // Open promoted Apps -> Connectors -> Remove opens ConsequenceConfirmDialog first
    fireEvent.click(screen.getByRole("button", { name: /^Apps/i, hidden: true }));

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: /Connectors/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("tab", { name: /Connectors/i }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Remove" })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));

    await waitFor(() => {
      expect(screen.getByText('Remove "deploy" connector?')).toBeInTheDocument();
    });
    const deleteCalls = fetchMock.mock.calls.filter(
      ([url, init]) =>
        String(url).includes("/v1/admin/connectors/deploy") && init?.method === "DELETE",
    );
    expect(deleteCalls.length).toBe(0);
    vi.unstubAllGlobals();
  });

  it("gates non-CEO specialist steering behind Emergency Board override in Semi-Detail and Full-Screen Employee Desk", async () => {
    vi.stubGlobal("fetch", makeSeededFetch({ bootstrapped: true }));

    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    // Click Finance & Accounting desk card -> 1-click Semi-Detail Studio Deck
    const financeCard = screen.getByRole("button", { name: /^Finance & Accounting/i });
    fireEvent.click(financeCard);

    await waitFor(() => {
      expect(
        screen.getByLabelText(/Semi-detail inspector for Finance & Accounting/i),
      ).toBeInTheDocument();
    });
    // Non-CEO steering is gated inside Semi-Detail too!
    expect(screen.getByText(/Emergency Board override/i)).toBeInTheDocument();

    // Open full-screen Employee Desk from Semi-Detail -> Direct tab also enforces Emergency Board override
    fireEvent.click(screen.getByRole("button", { name: /Open Desk/i }));
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "Direct" })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("tab", { name: "Direct" }));
    await waitFor(() => {
      expect(screen.getByText(/Emergency Board override/i)).toBeInTheDocument();
    });
    vi.unstubAllGlobals();
  });

  it("performs topic-scoped SSE refresh without firing unrelated ledger or audit queries", async () => {
    const fetchMock = makeSeededFetch({
      bootstrapped: true,
      sseEvents: [
        {
          id: 42,
          event: "work.updated",
          data: {
            event_id: 42,
            event_type: "work.updated",
            actor_id: "agent:ceo",
            subject_id: "w-1",
            occurred_at_ns: Date.now() * 1_000_000,
          },
        },
      ],
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    const countAction = (name: string) =>
      fetchMock.mock.calls.filter(([url, init]) => {
        if (!String(url).endsWith("/v1/admin/actions/call")) return false;
        const body = JSON.parse(String(init?.body ?? "{}")) as { action?: string };
        return body.action === name;
      }).length;

    await waitFor(
      () => {
        // work.updated triggers a second work.list call via topic-scoped invalidation
        expect(countAction("work.list")).toBeGreaterThanOrEqual(2);
      },
      { timeout: 2000 },
    );

    // Unrelated domains must NOT be refetched by a work.updated SSE event
    expect(countAction("ledger.accounts")).toBe(1);
    expect(countAction("audit.list")).toBe(1);
    vi.unstubAllGlobals();
  });

  it("halts SSE retries on HTTP 401 and returns cleanly to ConnectionScreen", async () => {
    const fetchMock = makeSeededFetch({ bootstrapped: true, sseUnauthorized: true });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText(/HTTP 401/)).toBeInTheDocument();
    });
    expect(screen.getByText("Attach to Control Plane")).toBeInTheDocument();
    const sseCalls = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith("/v1/admin/events/stream"),
    );
    expect(sseCalls.length).toBe(1);
    vi.unstubAllGlobals();
  });

  it("posts closed-loop work.comment replies from 2-column Briefings Inbox and makes zero collab.* calls", async () => {
    const fetchMock = makeSeededFetch({ bootstrapped: true });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    // Open 2-column Decisions Inbox -> switch to Updates mode -> briefing auto-selects -> reply
    fireEvent.click(screen.getByRole("button", { name: /^Decisions/i, hidden: true }));
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: /Updates/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("tab", { name: /Updates/i }));
    await waitFor(() => {
      expect(
        screen.getAllByText(/Charter reviewed and initial operating plan ready/).length,
      ).toBeGreaterThan(0);
    });

    await waitFor(() => {
      expect(screen.getByLabelText("Reply on briefing")).toBeInTheDocument();
    });

    const replyInput = screen.getByLabelText("Reply on briefing");
    fireEvent.change(replyInput, { target: { value: "Looks solid — proceed with Q1 rollout." } });
    fireEvent.click(screen.getByRole("button", { name: "Reply" }));

    await waitFor(() => {
      const actionCalls = fetchMock.mock.calls
        .filter(([url]) => String(url).endsWith("/v1/admin/actions/call"))
        .map(
          ([, init]) =>
            JSON.parse(String(init?.body ?? "{}")) as {
              action: string;
              args?: Record<string, unknown>;
            },
        );
      expect(actionCalls.some((c) => c.action.startsWith("collab."))).toBe(false);
      const commentCall = actionCalls.find((c) => c.action === "work.comment");
      expect(commentCall).toBeDefined();
      expect(commentCall?.args).toMatchObject({
        work_id: "w-1",
        reply_to_entry_id: 1,
        body: "Looks solid — proceed with Q1 rollout.",
      });
    });
    vi.unstubAllGlobals();
  });

  it("answers Board elicitations inline, accepts Triage items, and records outcomes in Full-Screen Work Detail", async () => {
    const baseFetch = makeSeededFetch({ bootstrapped: true });
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/admin/actions/call")) {
        const parsed = JSON.parse(String(init?.body ?? "{}")) as {
          action: string;
          args?: Record<string, unknown>;
        };
        if (parsed.action === "work.list") {
          return jsonResponse({
            ok: true,
            action: "work.list",
            data: {
              items: [
                {
                  work_id: "w-elicit",
                  kind: "work",
                  title: "Approve vendor contract",
                  status: "needs_input",
                  priority: 1,
                  assignee_id: "ceo",
                  reviewer_id: "board:owner",
                  version: 2,
                  open_elicitations: [
                    {
                      entry_id: 99,
                      work_id: "w-elicit",
                      author_id: "agent:ceo",
                      kind: "elicitation",
                      reply_to_entry_id: null,
                      body: "Approve USD 5,000 annual vendor fee?",
                      mentions: [],
                      links: [],
                      meta: { target_id: "board:owner", await_input: true, resolved: false },
                      created_at_ns: Date.now() * 1_000_000,
                    },
                  ],
                },
                {
                  work_id: "w-triage",
                  kind: "work",
                  title: "Reconciliation variance spike",
                  status: "triage",
                  priority: 1,
                  assignee_id: "finance",
                  reviewer_id: "ceo",
                  version: 1,
                  open_elicitations: [],
                },
                {
                  work_id: "w-done",
                  kind: "work",
                  title: "Q1 outbound campaign",
                  status: "done",
                  priority: 2,
                  assignee_id: "ceo",
                  reviewer_id: "board:owner",
                  version: 3,
                  outcome_status: "pending",
                  expected_outcome: "50 qualified demos",
                  open_elicitations: [],
                },
              ],
              next_cursor: null,
            },
          });
        }
        if (parsed.action === "work.get" && parsed.args?.work_id === "w-done") {
          return jsonResponse({
            ok: true,
            action: "work.get",
            data: {
              work_id: "w-done",
              kind: "work",
              title: "Q1 outbound campaign",
              status: "done",
              priority: 2,
              assignee_id: "ceo",
              reviewer_id: "board:owner",
              version: 3,
              outcome_status: "pending",
              expected_outcome: "50 qualified demos",
              open_elicitations: [],
              entries: [],
              execution_stats: {
                shift_count: 3,
                total_input_tokens: 4000,
                total_cached_tokens: 2000,
                total_output_tokens: 500,
                total_api_cost_minor: 1500,
                last_shift_id: "sh-3",
                last_shift_at_ns: Date.now() * 1_000_000,
              },
            },
          });
        }
      }
      return baseFetch(input, init);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    // 1. Board elicitation surfaces via separated Board Sign-off pill -> Briefings -> Answer & resume
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /Board sign-off: Approve vendor contract/i }),
      ).toBeInTheDocument();
    });
    fireEvent.click(
      screen.getByRole("button", { name: /Board sign-off: Approve vendor contract/i }),
    );

    await waitFor(() => {
      expect(
        screen.getByText(/Question awaiting input · Asked by Executive Lead/i),
      ).toBeInTheDocument();
    });
    const ansInput = screen.getByPlaceholderText(/Answer Executive Lead to resume work/i);
    fireEvent.change(ansInput, { target: { value: "Approved up to USD 5,000." } });
    fireEvent.click(screen.getByRole("button", { name: /Answer & resume/i }));

    await waitFor(() => {
      const commentCall = fetchMock.mock.calls
        .filter(([url]) => String(url).endsWith("/v1/admin/actions/call"))
        .map(
          ([, init]) =>
            JSON.parse(String(init?.body ?? "{}")) as {
              action: string;
              args?: Record<string, unknown>;
            },
        )
        .find((c) => c.action === "work.comment" && c.args?.reply_to_entry_id === 99);
      expect(commentCall?.args).toMatchObject({
        work_id: "w-elicit",
        reply_to_entry_id: 99,
        body: "Approved up to USD 5,000.",
      });
    });

    // 2. Navigate to Missions -> full-bleed List shows Triage Accept immediately
    fireEvent.click(screen.getByRole("button", { name: /^Missions/i, hidden: true }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Accept" })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Accept" }));
    await waitFor(() => {
      const acceptCall = fetchMock.mock.calls
        .filter(([url]) => String(url).endsWith("/v1/admin/actions/call"))
        .map(
          ([, init]) =>
            JSON.parse(String(init?.body ?? "{}")) as {
              action: string;
              args?: Record<string, unknown>;
            },
        )
        .find((c) => c.action === "work.update" && c.args?.work_id === "w-triage");
      expect(acceptCall?.args).toMatchObject({ status: "open", expected_version: 1 });
    });

    // 3. Click completed work -> opens Full-Screen WorkDetailPage (Zero-Drawer!) -> Record outcome
    fireEvent.click(screen.getAllByText("Q1 outbound campaign")[0]!);
    await waitFor(() => {
      expect(screen.getByText("4.5k")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Record outcome" }));
    fireEvent.change(screen.getByLabelText("Observed business outcome"), {
      target: { value: "Delivered 62 qualified demos." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save outcome" }));
    await waitFor(() => {
      const outcomeCall = fetchMock.mock.calls
        .filter(([url]) => String(url).endsWith("/v1/admin/actions/call"))
        .map(
          ([, init]) =>
            JSON.parse(String(init?.body ?? "{}")) as {
              action: string;
              args?: Record<string, unknown>;
            },
        )
        .find((c) => c.action === "work.record_outcome");
      expect(outcomeCall?.args).toMatchObject({
        work_id: "w-done",
        verdict: "met",
        summary: "Delivered 62 qualified demos.",
      });
    });
    vi.unstubAllGlobals();
  });

  it("verifies 6-workspace Company Factory IA (Missions DAG + Company Floor, zero redundant Flow tab) and enforces CommandDock single-wake safety", async () => {
    const fetchMock = makeSeededFetch({ bootstrapped: true });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    // Confirm redundant Flow tab is removed in the 6-workspace Company Factory IA
    expect(screen.queryByRole("button", { name: /^Flow$/i })).not.toBeInTheDocument();

    // Carved -Z CommandDock renders bottom directive input and requires confirmation on Interrupt mode
    const input = screen.getByRole("textbox", { name: /Direct /i });
    fireEvent.change(input, { target: { value: "Review treasury allocation" } });
    fireEvent.click(screen.getByRole("button", { name: "Interrupt" }));
    fireEvent.click(screen.getByRole("button", { name: "Interrupt & redirect" }));

    await waitFor(() => {
      expect(screen.getByText(/Interrupt .* active cycle/i)).toBeInTheDocument();
    });
    // Cancel interrupt dialog
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    // Navigate to Missions workspace -> switch to DAG tab
    fireEvent.click(screen.getByRole("button", { name: /^Missions/i, hidden: true }));
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: /^DAG$/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("tab", { name: /^DAG$/i }));
    await waitFor(() => {
      expect(screen.getByText(/TRAJECTORY · /i)).toBeInTheDocument();
      expect(screen.getAllByText("Publish Q1 operating cadence").length).toBeGreaterThan(0);
    });

    // Verify unified "Sourdough" brand & collapsible 1-line rail sidebar default + toggle
    expect(screen.getByRole("button", { name: "Sourdough" })).toBeInTheDocument();
    const layout = document.querySelector(".yg-sidebar-layout");
    expect(layout?.getAttribute("data-panel")).toBe("rail");
    fireEvent.click(screen.getByRole("button", { name: "Expand sidebar" }));
    expect(layout?.getAttribute("data-panel")).toBe("full");
    fireEvent.click(screen.getByRole("button", { name: "Collapse sidebar" }));
    expect(layout?.getAttribute("data-panel")).toBe("rail");

    vi.unstubAllGlobals();
  });

  it("toggles Grid and Pure Employee Spatial Floor, opens 1-click Semi-Detail with Esc close, and consumes shift.progress without HTTP refetch storms", async () => {
    const fetchMock = makeSeededFetch({
      bootstrapped: true,
      sseEvents: [
        {
          id: 99,
          event: "shift.progress",
          data: {
            event_id: "progress:sh-1:1",
            topic: "shift.progress",
            actor_id: "agent:ceo",
            resource_ref: "CHARTER.md",
            occurred_at_ns: Date.now() * 1_000_000,
            payload: {
              shift_id: "sh-1",
              agent_id: "ceo",
              action: "repo.read",
              resource: "CHARTER.md",
              outcome: "allowed",
            },
          },
        },
      ],
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    // Zero fake Board card in Employee Grid
    const deskCards = Array.from(document.querySelectorAll(".sd-desk-card"));
    expect(deskCards.length).toBe(2);
    expect(deskCards.every((el) => !/Board Governance/i.test(el.textContent ?? ""))).toBe(true);

    // Toggle to Pure Employee Spatial Floor (Zero fake Board box on Floor)
    fireEvent.click(screen.getByRole("tab", { name: "Floor" }));
    await waitFor(() => {
      expect(screen.getByLabelText("Spatial organization floor")).toBeInTheDocument();
    });
    expect(document.querySelectorAll(".sd-floor-desk").length).toBe(2);

    // Click CEO Desk on Spatial Floor -> opens 1-click Semi-Detail Studio Deck
    const ceoFloorDesk = Array.from(document.querySelectorAll(".sd-floor-desk"))[0]!;
    fireEvent.click(ceoFloorDesk);
    await waitFor(() => {
      expect(
        screen.getByLabelText(/Semi-detail inspector for Executive Lead/i),
      ).toBeInTheDocument();
    });

    // Click Desk file chip in Semi-Detail -> loads real file preview via /v1/admin/repos/file
    fireEvent.click(screen.getByRole("button", { name: "AGENTS.md" }));
    await waitFor(() => {
      expect(screen.getByText(/Contents of agents\/ceo\/AGENTS\.md/)).toBeInTheDocument();
    });

    // Pressing Esc closes Semi-Detail cleanly back to Fleet
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByLabelText(/Semi-detail inspector/i)).not.toBeInTheDocument();
    });

    // Ephemeral shift.progress SSE must NOT trigger extra /v1/admin/shifts refetch storms
    const shiftFetches = fetchMock.mock.calls.filter(([url]) =>
      String(url).includes("/v1/admin/shifts?"),
    ).length;
    expect(shiftFetches).toBe(1);

    vi.unstubAllGlobals();
  });

  it("revalidates cached repository files when revisiting Repository after remote edits", async () => {
    let charterVersion = 1;
    const baseFetch = makeSeededFetch({ bootstrapped: true });
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url =
        typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/v1/admin/repos/file") && url.includes("CHARTER.md")) {
        return jsonResponse({
          path: "CHARTER.md",
          ref: "main",
          content: `# Company Charter Revision ${charterVersion}`,
          size_bytes: 32,
          blob_sha: `blob-charter-v${charterVersion}`,
        });
      }
      return baseFetch(input, init);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);
    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /^Repo$/i, hidden: true }));
    await waitFor(() => {
      expect(screen.getByText(/Company Charter Revision 1/)).toBeInTheDocument();
    });

    // Leave Repository, mutate CHARTER.md remotely, then revisit Repository
    fireEvent.click(screen.getByRole("button", { name: /^Company$/i, hidden: true }));
    await waitFor(() => {
      expect(screen.getByLabelText("Living organization")).toBeInTheDocument();
    });

    charterVersion = 2;
    fireEvent.click(screen.getByRole("button", { name: /^Repo$/i, hidden: true }));
    await waitFor(() => {
      expect(screen.getByText(/Company Charter Revision 2/)).toBeInTheDocument();
    });

    vi.unstubAllGlobals();
  });
});
