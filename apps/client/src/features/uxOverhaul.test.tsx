import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AgentsGraphProjection,
  ApprovalsProjection,
  SystemEvalsProjection,
  TradingDeskBookSummary,
  TradingDeskProjection,
} from "../api/types";
import { clearProjectionCache } from "../api/useProjection";
import { TRADING_DOMAIN_MODULE } from "../domains/registry";
import { ApprovalsCacheProvider } from "../state/ApprovalsCacheContext";
import { ControlPlaneProvider } from "../state/ControlPlaneContext";
import { OutboxProvider } from "../state/OutboxContext";
import { PreferencesProvider } from "../state/PreferencesContext";
import { RouterProvider } from "../state/RouterContext";
import { ApprovalsView } from "../views/ApprovalsView";
import { AgentsActivityView } from "./agents/graph/AgentsActivityView";
import { SystemEvalsView } from "./system/SystemEvalsView";
import { BookOverviewStrip } from "./trading/desk/BookOverviewStrip";

const MOCK_META = {
  company_id: "co-ux-1",
  company_name: "Sourdough Capital",
  charter_revision: "charter-v1",
  store_key: "store-1",
  service_incarnation_id: "inc-1",
  event_seq: 12,
  active_domains: ["core", "trading"],
  board_access: {
    bootstrap_locked: false,
    principal_id: "owner",
    role: "board_control" as const,
    binding_revision: 1,
  },
};

function Providers({ children }: { children: ReactNode }) {
  return (
    <PreferencesProvider>
      <RouterProvider>
        <ControlPlaneProvider onClearCache={clearProjectionCache}>
          <OutboxProvider>
            <ApprovalsCacheProvider>{children}</ApprovalsCacheProvider>
          </OutboxProvider>
        </ControlPlaneProvider>
      </RouterProvider>
    </PreferencesProvider>
  );
}

function mockControlPlaneFetch(routes: Record<string, unknown> = {}) {
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url =
      typeof input === "string"
        ? input
        : input instanceof URL
          ? input.toString()
          : input.url;
    if (url.startsWith("/api/v1/meta")) {
      return new Response(JSON.stringify(MOCK_META), { status: 200 });
    }
    if (url.startsWith("/api/v1/events")) {
      return await new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () =>
          reject(new DOMException("Aborted", "AbortError"))
        );
      });
    }
    if (url === "/api/local/pending") {
      return new Response(JSON.stringify({ pending: null }), { status: 200 });
    }
    if (url === "/api/local/preferences") {
      return new Response(JSON.stringify({ preferences: {} }), { status: 200 });
    }
    for (const [prefix, payload] of Object.entries(routes)) {
      if (url.startsWith(prefix)) {
        return new Response(JSON.stringify(payload), { status: 200 });
      }
    }
    return new Response("Not found", { status: 404 });
  });
}

describe("UX/UI overhaul regression contracts", () => {
  beforeEach(() => {
    clearProjectionCache();
    window.history.replaceState({}, "", "/");
    vi.restoreAllMocks();
    if (typeof window.matchMedia !== "function") {
      Object.defineProperty(window, "matchMedia", {
        writable: true,
        configurable: true,
        value: (query: string) => ({
          matches: false,
          media: query,
          onchange: null,
          addListener: () => {},
          removeListener: () => {},
          addEventListener: () => {},
          removeEventListener: () => {},
          dispatchEvent: () => false,
        }),
      });
    }
    if (typeof globalThis.ResizeObserver !== "function") {
      globalThis.ResizeObserver = class {
        observe() {}
        unobserve() {}
        disconnect() {}
      } as unknown as typeof ResizeObserver;
    }
  });

  afterEach(() => {
    vi.restoreAllMocks();
    clearProjectionCache();
  });

  it("matches /orders/:id routes to Live Trading or Paper Trading based on ?env", () => {
    const liveNav = TRADING_DOMAIN_MODULE.navItems.find((n) => n.id === "trading-live")!;
    const paperNav = TRADING_DOMAIN_MODULE.navItems.find((n) => n.id === "trading-paper")!;

    expect(liveNav.matches("/orders/ord-1", new URLSearchParams("env=live"))).toBe(true);
    expect(paperNav.matches("/orders/ord-1", new URLSearchParams("env=live"))).toBe(false);

    expect(liveNav.matches("/orders/ord-1", new URLSearchParams("env=paper"))).toBe(false);
    expect(paperNav.matches("/orders/ord-1", new URLSearchParams("env=paper"))).toBe(true);

    expect(liveNav.matches("/orders/ord-1", new URLSearchParams())).toBe(false);
    expect(paperNav.matches("/orders/ord-1", new URLSearchParams())).toBe(true);
  });

  it("renders fail-closed Unavailable Company Net P&L and Unavailable Opex in BookOverviewStrip", async () => {
    mockControlPlaneFetch();

    const book: TradingDeskBookSummary = {
      binding_id: "book-1",
      account_id: "acct-paper-1",
      book_name: "Paper Desk",
      environment: "paper",
      tier: "company_paper",
      destination_id: "dest-1",
      connector_revision: "paper-v1",
      strategy_release_id: null,
      role: "active",
      status: "active",
      shadow_of_live_binding_id: null,
      nominated_question_id: null,
      currency: "USD",
      starting_minor_units: 10_000_000,
      exposure_limit_minor_units: 2_500_000,
      fee_bps: 5,
      slippage_bps: 3,
      quote_source: "live_read_only",
      nav_minor_units: 10_150_000,
      pnl_minor_units: 150_000,
      return_pct: 1.5,
      cash_minor_units: 8_000_000,
      gross_exposure_minor_units: 2_150_000,
      realized_pnl_minor_units: 100_000,
      unrealized_pnl_minor_units: 50_000,
      total_fees_minor_units: 1_500,
      fill_count: 2,
      open_positions_count: 1,
      open_orders_count: 0,
      soak_ready: false,
    };

    const deskData: TradingDeskProjection = {
      projection: "trading_desk",
      company_id: "co-ux-1",
      charter_revision: "charter-v1",
      as_of_ns: 1_700_000_000_000_000_000,
      event_seq: 12,
      active_domains: ["core", "trading"],
      trading_enabled: true,
      environment: "paper",
      selected_book_id: "book-1",
      selected_book: book,
      books: [book],
      kpis: {
        portfolio_value: {
          value_minor: 10_150_000,
          return_pct: 1.5,
          currency: "USD",
          status: "available",
          source: "book_valuation",
        },
        trading_pnl: {
          value_minor: 150_000,
          realized_minor: 100_000,
          unrealized_minor: 50_000,
          fees_minor: 1_500,
          currency: "USD",
          status: "available",
          source: "book_valuation",
        },
        agent_llm_opex: {
          value_minor: null,
          currency: "USD",
          status: "unavailable",
          source: "accounting_ledger",
        },
        company_net_pnl: {
          value_minor: null,
          currency: "USD",
          status: "unavailable",
          source: "accounting_close",
          blocked_by_close_issues: true,
          open_close_issues_count: 1,
        },
      },
      cumulative_return_series: [],
      shadow_benchmark: null,
      open_positions: [],
      execution_tape: [],
      pnl_reconciliation_bridge: [],
      exposure_cap: {
        used_minor_units: 2_150_000,
        limit_minor_units: 2_500_000,
        currency: "USD",
      },
      close_count: 1,
      open_close_issues: [
        {
          request_id: "close-1",
          scope: "monthly",
          assessed_ns: 1_700_000_000_000_000_000,
          status: "incomplete",
          issues: [{ code: "missing_llm_invoice" }],
        },
      ],
      risk_gate: {
        suspended: false,
        effective_revision: 1,
        active_restriction_count: 0,
        active_restrictions: [],
      },
      governance: {
        company_live: null,
        live_candidates: [],
        qualification_receipts: [],
        promotion_history: [],
        migration_history: [],
        paper_soak_ready: false,
        paper_books_count: 1,
        soak_ready_books_count: 0,
        current_core_digest: "digest-1",
      },
    };

    render(
      <Providers>
        <BookOverviewStrip
          mode="paper"
          data={deskData}
          currency="USD"
          charterRevision="charter-v1"
          asOfLabel="just now"
          selectedBook={book}
          onSelectBook={() => {}}
          newBookOpen={false}
          onToggleNewBook={() => {}}
        />
      </Providers>
    );

    expect(screen.getByText(/Company Net P&L/i)).toBeTruthy();
    expect(screen.getByText("Agent LLM & Compute Opex")).toBeTruthy();
    expect(screen.getAllByText("Unavailable").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText(/1 open close issue/i)).toBeTruthy();
  });

  it("renders approval impact diff rows on card, keeps confirm drawer closed by default, and requires blank rationale for high-impact proposals", async () => {
    const approvalsPayload: ApprovalsProjection = {
      projection: "approvals",
      company_id: "co-ux-1",
      charter_revision: "charter-v1",
      as_of_ns: 1_700_000_000_000_000_000,
      event_seq: 12,
      pending_count: 1,
      pending: [
        {
          question_id: "q-cap-1",
          kind: "capital_limit_increase",
          title: "Raise Paper Book Exposure Limit",
          summary: "Increase max gross exposure from $25,000 to $50,000.",
          impact: {
            currency: "USD",
            current_exposure_limit_minor_units: 2_500_000,
            proposed_exposure_limit_minor_units: 5_000_000,
            confirm_verb: "Approve Exposure Limit",
          },
          options: ["approve", "defer", "decline"],
          revision: 1,
          payload_hash: "hash-cap-1",
          state: "open",
          respond_by_ns: null,
          created_by_agent_id: "agent-ceo",
          created_by_name: "Aria Chen",
          created_by_role: "CEO",
          created_at_ns: 1_700_000_000_000_000_000,
          resolved_at_ns: null,
          resolved_command_id: null,
          resolution_choice: null,
          resolution_reason: null,
          application_status: "pending",
          delivery_status: "delivered",
        },
      ],
      history: [],
      promote_candidates: [],
    };

    mockControlPlaneFetch({
      "/api/v1/projections/approvals": approvalsPayload,
    });

    render(
      <Providers>
        <ApprovalsView />
      </Providers>
    );

    await waitFor(() => {
      expect(screen.getByText("Raise Paper Book Exposure Limit")).toBeTruthy();
    });

    // Structured impact diff rendered directly on card without opening confirm drawer.
    expect(screen.getByText("Exposure Limit")).toBeTruthy();
    expect(screen.getByText("$25,000.00 → $50,000.00")).toBeTruthy();

    // Confirm drawer must stay closed by default even when pending.length === 1.
    expect(screen.queryByPlaceholderText(/Board rationale/i)).toBeNull();

    // Clicking Review & Decide opens confirm drawer with a BLANK rationale field for high-impact proposals.
    fireEvent.click(screen.getByRole("button", { name: "Review & Decide" }));
    const reasonInput = (await screen.findByPlaceholderText(
      /Board rationale/i
    )) as HTMLInputElement;
    expect(reasonInput.value).toBe("");
  });

  it("auto-selects the first non-empty tab in Learning & Evals when Method Learning has data", async () => {
    const evalsPayload: SystemEvalsProjection = {
      projection: "system_evals",
      company_id: "co-ux-1",
      as_of_ns: 1_700_000_000_000_000_000,
      event_seq: 12,
      qualifications: [],
      activations: [],
      method_deltas: [
        {
          delta_id: "delta-1",
          method_id: "risk-check-v2",
          method_id_redacted: false,
          revision_sha256: "abcdef1234567890",
          delta_kind: "create",
          item_kind: "work_method",
          audience_scope: "company",
          audience_target_id: null,
          author_agent_id: "agent-ceo",
          parent_method_ids: [],
          active_snapshot_id: null,
          superseded_revision: null,
          redaction_passed: true,
          status: "proposed",
          created_at_ns: 1_700_000_000_000_000_000,
        },
      ],
      method_activations: [],
      rsi_transfer_summaries: [],
      offline_evaluator: {
        connected: false,
        isolated_notice: "Offline evaluator runs separately.",
        suites: [],
      },
    };

    mockControlPlaneFetch({
      "/api/v1/projections/system-evals": evalsPayload,
    });

    window.history.replaceState({}, "", "/evals");
    render(
      <Providers>
        <SystemEvalsView />
      </Providers>
    );

    await waitFor(() => {
      expect(screen.getByText(/risk-check-v2/i)).toBeTruthy();
    });
  });

  it("renders AgentsActivityView across cold loading -> populated transition without hook-order errors", async () => {
    let resolveGraph!: (res: Response) => void;
    const graphPromise = new Promise<Response>((resolve) => {
      resolveGraph = resolve;
    });

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.toString()
            : input.url;
      if (url.startsWith("/api/v1/meta")) {
        return new Response(JSON.stringify(MOCK_META), { status: 200 });
      }
      if (url.startsWith("/api/v1/events")) {
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError"))
          );
        });
      }
      if (url === "/api/local/pending") {
        return new Response(JSON.stringify({ pending: null }), { status: 200 });
      }
      if (url === "/api/local/preferences") {
        return new Response(JSON.stringify({ preferences: {} }), { status: 200 });
      }
      if (url.startsWith("/api/v1/projections/agents-graph")) {
        return await graphPromise;
      }
      return new Response("Not found", { status: 404 });
    });

    window.history.replaceState({}, "", "/agents");
    render(
      <Providers>
        <AgentsActivityView />
      </Providers>
    );

    // Cold render hits loading skeleton first.
    await waitFor(() => {
      expect(screen.getByText(/Loading live team roster/i)).toBeTruthy();
    });

    const graphPayload: AgentsGraphProjection = {
      projection: "agents_graph",
      company_id: "co-ux-1",
      as_of_ns: 1_700_000_000_000_000_000,
      event_seq: 12,
      default_view_mode: "graph",
      nodes: [
        {
          agent_id: "agent-ceo",
          display_name: "Aria Chen",
          role_label: "CEO",
          is_ceo: true,
          avatar_variant: "wide-oval-top",
          avatar_state: "working",
          live_status: "working",
          archived: false,
          current_task: "Reviewing paper risk posture",
          active_run: null,
          monthly_budget_minor: 120_000,
          memory_summary: {
            file_count: 0,
            total_bytes: 0,
            memory_md_lines: 0,
            memory_md_bytes: 0,
            last_episode_date: null,
            last_dream_at_ns: null,
            notice:
              "Operational memory stays isolated inside the employee Desk; only published Artifacts and Messages are shared.",
          },
          published_count: 1,
          grant_scope: "executive.all",
        },
      ],
      edges: [],
    };

    resolveGraph(new Response(JSON.stringify(graphPayload), { status: 200 }));

    await waitFor(() => {
      expect(screen.getByText("Aria Chen")).toBeTruthy();
      expect(screen.getByText("All (1)")).toBeTruthy();
    });
  });
});
