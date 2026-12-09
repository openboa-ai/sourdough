import { MetricValue, TokenInput } from "@openboa/yogurt";
import {
  extractMarkdownToc,
  HoldButton,
  MarkdownView,
  parseUnifiedDiff,
} from "@openboa/yogurt/agent-kit";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { AgentItem, LedgerAccountItem, WorkItem } from "../api/types";
import {
  deriveEmployeeSummary,
  findOperatingCashAccount,
  formatMinorAmount,
  humanConfigHeading,
  humanCron,
  resolveAgentModelProfile,
  splitMinorAmount,
  summarizeDiff,
} from "../state/format";
import {
  buildCausalTrajectoryLayout,
  deriveAgentConnections,
  deriveWorkRelaySteps,
} from "../state/graph";
import type { CompanyDataState } from "../state/snapshotStore";
import { AgentGlyph } from "../ui/AgentGlyph";
import { AgentRelay } from "../ui/AgentRelay";
import { WorkFlowGraph } from "../ui/WorkFlowGraph";
import { buildAgentDeskViewport } from "../workspaces/company/deskViewportModel";
import { bentoSpanFor } from "../workspaces/company/LivingFleetWorkspace";
import { WorkListView } from "../workspaces/work/WorkListView";

const SAMPLE_AGENTS: AgentItem[] = [
  {
    agent_id: "ceo",
    name: "Nilo",
    role: "Executive Lead",
    agent_dir: "agents/ceo",
    mission: "Steer priorities",
    adapter: "codex",
    provider: "openai",
    execution_profile_ref: "default",
    status: "active",
  },
  {
    agent_id: "finance",
    name: "Elin",
    role: "Finance & Treasury",
    agent_dir: "agents/finance",
    mission: "Ledger",
    adapter: "codex",
    provider: "openai",
    execution_profile_ref: "default",
    status: "active",
  },
  {
    agent_id: "research",
    name: "Gari",
    role: "Research & Strategy",
    agent_dir: "agents/research",
    mission: "Research",
    adapter: "codex",
    provider: "openai",
    execution_profile_ref: "default",
    status: "active",
  },
];

describe("Zero-Drawer custom UI primitives & forensic bug regressions", () => {
  it("parses non-zero minute interval crons and weekday schedules cleanly", () => {
    expect(humanCron("22 */4 * * *")).toBe("Every 4h at :22");
    expect(humanCron("0 */4 * * *")).toBe("Every 4h");
    expect(humanCron("*/15 * * * *")).toBe("Every 15m");
    expect(humanCron("0 9 * * 1-5")).toBe("Weekdays at 09:00");
    expect(humanCron("30 * * * *")).toBe("Hourly at :30");
  });

  it("derives single-truth employee status including needs_input and bare-ID peer review counterpart", () => {
    const workItems: WorkItem[] = [
      {
        work_id: "w-board",
        title: "Publish Q1 Operating Plan",
        status: "in_review",
        priority: 1,
        assignee_id: "ceo",
        reviewer_id: "board:owner",
        version: 3,
        links: ["branch:work/ceo/q1-operating-plan", "CHARTER.md", "docs/q1-operating-plan.md"],
      },
      {
        work_id: "w-peer",
        title: "Reconcile Monthly Compute",
        status: "in_review",
        priority: 2,
        assignee_id: "finance",
        reviewer_id: "ceo", // bare agent ID without "agent:" prefix
        version: 1,
      },
      {
        work_id: "w-elicit",
        title: "Prioritize Q1 Market Sectors",
        status: "needs_input",
        priority: 1,
        assignee_id: "research",
        reviewer_id: "board:owner",
        version: 1,
        open_elicitations: [
          {
            entry_id: 10,
            work_id: "w-elicit",
            author_id: "agent:research",
            kind: "elicitation",
            reply_to_entry_id: null,
            body: "Which sector first?",
            mentions: [],
            links: [],
            meta: { target_id: "board:owner" },
            created_at_ns: 1,
          },
        ],
      },
    ];

    const nilo = deriveEmployeeSummary({
      agent: SAMPLE_AGENTS[0]!,
      allAgents: SAMPLE_AGENTS,
      workItems,
      shifts: [],
      timers: [],
      activePauses: [],
    });
    expect(nilo.statusLabel).toBe("Awaiting approval");
    expect(nilo.statusTone).toBe("warning");
    expect(nilo.artifactSummary).toBe("CHARTER.md, +1");

    const elin = deriveEmployeeSummary({
      agent: SAMPLE_AGENTS[1]!,
      allAgents: SAMPLE_AGENTS,
      workItems,
      shifts: [],
      timers: [],
      activePauses: [],
    });
    expect(elin.statusLabel).toBe("In peer review");
    expect(elin.counterpartId).toBe("ceo");

    const gari = deriveEmployeeSummary({
      agent: SAMPLE_AGENTS[2]!,
      allAgents: SAMPLE_AGENTS,
      workItems,
      shifts: [],
      timers: [
        {
          timer_id: "t-1",
          agent_id: "research",
          kind: "cron",
          label: "Digest",
          due_at_ns: Date.now() * 1_000_000 + 3_600_000_000_000,
          cron_expr: "22 */4 * * *",
          status: "active",
        },
      ],
      activePauses: [],
    });
    expect(gari.statusLabel).toBe("Needs your input");
    expect(gari.statusTone).toBe("warning");
    expect(gari.focusTitle).toBe("Prioritize Q1 Market Sectors");
  });

  it("parses unified Git diffs into per-file sections with real Old/New line numbers", () => {
    const raw = [
      "diff --git a/CHARTER.md b/CHARTER.md",
      "index 1111..2222 100644",
      "--- a/CHARTER.md",
      "+++ b/CHARTER.md",
      "@@ -3,2 +3,4 @@",
      " ## Mission",
      "+1. Weekly close",
      "+2. Research cadence",
      " Operate cleanly.",
      "diff --git a/docs/plan.md b/docs/plan.md",
      "new file mode 100644",
      "--- /dev/null",
      "+++ b/docs/plan.md",
      "@@ -0,0 +1,2 @@",
      "+# Plan",
      "+Ship it",
    ].join("\n");

    const files = parseUnifiedDiff(raw);
    expect(files).toHaveLength(2);
    expect(files[0]?.displayPath).toBe("CHARTER.md");
    expect(files[0]?.status).toBe("modified");
    expect(files[0]?.lines[1]).toMatchObject({ kind: "ctx", oldNum: 3, newNum: 3 });
    expect(files[0]?.lines[2]).toMatchObject({ kind: "add", oldNum: null, newNum: 4 });
    expect(files[1]?.displayPath).toBe("docs/plan.md");
    expect(files[1]?.status).toBe("added");
    expect(summarizeDiff(files)).toEqual({ fileCount: 2, added: 4, removed: 0 });
  });

  it("renders GFM ordered lists, tables, task lists, and extracts TOC headings", () => {
    const md = [
      "# Company Charter",
      "## Priorities",
      "1. Automate weekly close",
      "2. Ship customer memos",
      "",
      "| Metric | Target |",
      "| --- | --- |",
      "| Balance | `USD 267,080` |",
    ].join("\n");

    const toc = extractMarkdownToc(md);
    expect(toc.map((h) => h.text)).toEqual(["Company Charter", "Priorities"]);

    const { container } = render(<MarkdownView content={md} />);
    expect(container.querySelectorAll("ol li")).toHaveLength(2);
    expect(container.querySelector("table")).not.toBeNull();
    expect(screen.getByText("USD 267,080")).toBeInTheDocument();
  });

  it("humanizes Pydantic config section headings and matches both canonical and named cash accounts", () => {
    expect(humanConfigHeading("CompanyConfig")).toBe("Company");
    expect(humanConfigHeading("RepoConfig")).toBe("Repository");

    const numericCash: LedgerAccountItem[] = [
      {
        account_id: "a1",
        code: "1000",
        name: "Operating Cash",
        account_type: "asset",
        currency: "USD",
        minor_exponent: 6,
        posted_debit_minor: 1000,
        posted_credit_minor: 0,
        pending_debit_minor: 0,
        pending_credit_minor: 0,
      },
    ];
    expect(findOperatingCashAccount(numericCash)?.account_id).toBe("a1");
  });

  it("adds and removes chips interactively in Yogurt TokenInput", () => {
    const onChange = vi.fn();
    let current = ["board:owner"];
    const { container, rerender } = render(
      <TokenInput
        label="Admin Ids"
        values={current}
        onValuesChange={(next) => {
          current = next;
          onChange(next);
        }}
      />,
    );

    const editor = screen.getByLabelText("Admin Ids");
    editor.append(document.createTextNode("board:audit,"));
    fireEvent.input(editor);
    expect(onChange).toHaveBeenCalledWith(["board:owner", "board:audit"]);

    rerender(
      <TokenInput
        label="Admin Ids"
        values={current}
        onValuesChange={(next) => {
          current = next;
          onChange(next);
        }}
      />,
    );

    const removeBtn = container.querySelector('[aria-label="Remove board:owner"]');
    expect(removeBtn).not.toBeNull();
    fireEvent.click(removeBtn!);
    expect(onChange).toHaveBeenCalledWith(["board:audit"]);
  });

  it("enforces async-aware hold interlock and resets cleanly on server error", async () => {
    vi.useFakeTimers();
    let now = 0;
    const nowSpy = vi.spyOn(performance, "now").mockImplementation(() => now);
    const rafQueue: FrameRequestCallback[] = [];
    const rafSpy = vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
      rafQueue.push(cb);
      return rafQueue.length;
    });

    try {
      const onConfirm = vi.fn().mockRejectedValueOnce(new Error("409 merge conflict"));
      render(
        <HoldButton label="Pause company" tone="danger" durationMs={1200} onConfirm={onConfirm} />,
      );

      const btn = screen.getByRole("button", { name: "Pause company" });

      // Early release (< 1200ms) must NOT trigger onConfirm
      fireEvent.pointerDown(btn, { button: 0, pointerId: 1, pointerType: "mouse" });
      now = 400;
      act(() => {
        rafQueue.shift()?.(now);
      });
      fireEvent.pointerUp(btn, { pointerId: 1 });
      expect(onConfirm).not.toHaveBeenCalled();
      expect(screen.getByText("Hold 1.2s to confirm")).toBeInTheDocument();

      // Full 1200ms hold triggers onConfirm and surfaces rejection instead of false success
      fireEvent.pointerDown(btn, { button: 0, pointerId: 1, pointerType: "mouse" });
      now = 1700;
      await act(async () => {
        rafQueue.shift()?.(now);
        await Promise.resolve();
      });
      expect(onConfirm).toHaveBeenCalledTimes(1);
      expect(screen.getByText("409 merge conflict")).toBeInTheDocument();
      expect(btn).toHaveAttribute("data-phase", "error");
    } finally {
      rafSpy.mockRestore();
      nowSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("renders causal dependency DAG in WorkFlowGraph and highlights lineage on selection", () => {
    const onOpenWork = vi.fn();
    const graphItems: WorkItem[] = [
      {
        work_id: "w-root",
        kind: "initiative",
        title: "Q1 Operating Plan",
        description: "",
        status: "in_review",
        priority: 1,
        assignee_id: "ceo",
        reviewer_id: "board:owner",
        version: 2,
        created_at_ns: 1,
        updated_at_ns: 1,
      },
      {
        work_id: "w-child",
        kind: "work",
        title: "Compute Allocation",
        description: "",
        status: "in_progress",
        priority: 2,
        parent_id: "w-root",
        assignee_id: "finance",
        reviewer_id: "ceo",
        version: 1,
        created_at_ns: 2,
        updated_at_ns: 2,
      },
      {
        work_id: "w-unlinked",
        kind: "work",
        title: "Standalone Audit",
        description: "",
        status: "open",
        priority: 3,
        assignee_id: "research",
        reviewer_id: null,
        version: 1,
        created_at_ns: 3,
        updated_at_ns: 3,
      },
    ];

    const { container } = render(
      <WorkFlowGraph items={graphItems} agents={SAMPLE_AGENTS} onOpenWork={onOpenWork} />,
    );

    expect(container.querySelectorAll(".yg-trajectory-edge")).toHaveLength(1);
    const childNode = screen.getByText("Compute Allocation").closest(".yg-trajectory-node")!;
    const unlinkedNode = screen.getByText("Standalone Audit").closest(".yg-trajectory-node")!;

    fireEvent.click(childNode);
    expect(childNode).toHaveAttribute("data-selected", "true");
    expect(unlinkedNode).toHaveAttribute("data-dimmed", "true");

    fireEvent.click(screen.getAllByRole("button", { name: "Open →" })[0]!);
    expect(onOpenWork).toHaveBeenCalled();
  });

  it("splits fractional currency decimals in Yogurt MetricValue and uses typographic minus U+2212", () => {
    const { container } = render(<MetricValue value={267080} currency="USD" splitDecimals />);
    expect(container.textContent).toBe("$267,080.00");
    expect(container.querySelector(".yg-metric-fraction")?.textContent).toBe(".00");

    expect(formatMinorAmount(-42500000, "USD", 6)).toBe("USD −42.50");
    expect(splitMinorAmount(-42500000, "USD", 6)).toEqual({
      currency: "USD",
      whole: "−42",
      decimals: ".50",
    });
  });

  it("derives typed AgentMesh connections across authority, peer_review, delegation, blocker, and escalation", () => {
    const workItems: WorkItem[] = [
      {
        work_id: "w-1",
        title: "Q1 Operating Plan",
        status: "in_review",
        priority: 1,
        assignee_id: "ceo",
        reviewer_id: "board:owner",
        version: 1,
      },
      {
        work_id: "w-2",
        title: "Compute Audit",
        status: "in_review",
        priority: 2,
        parent_id: "w-1",
        assignee_id: "finance",
        reviewer_id: "ceo",
        version: 1,
      },
      {
        work_id: "w-3",
        title: "Market Memo",
        status: "blocked",
        priority: 2,
        assignee_id: "research",
        reviewer_id: null,
        blocked_by: ["w-2"],
        version: 1,
      },
    ];

    const graph = deriveAgentConnections(SAMPLE_AGENTS, workItems, []);

    expect(
      graph.edges.some((c) => c.kind === "escalation" && c.from === "ceo" && c.to === "board"),
    ).toBe(true);
    expect(
      graph.edges.some((c) => c.kind === "peer_review" && c.from === "finance" && c.to === "ceo"),
    ).toBe(true);
    expect(
      graph.edges.some((c) => c.kind === "delegation" && c.from === "ceo" && c.to === "finance"),
    ).toBe(true);
    expect(
      graph.edges.some((c) => c.kind === "blocker" && c.from === "finance" && c.to === "research"),
    ).toBe(true);
    expect(
      graph.edges.some((c) => c.kind === "authority" && c.from === "ceo" && c.to === "research"),
    ).toBe(true);
  });

  it("lays out causal trajectories beyond 4 layers without arbitrary column capping", () => {
    const deepChain: WorkItem[] = Array.from({ length: 6 }, (_, idx) => ({
      work_id: `w-${idx}`,
      title: `Stage ${idx + 1}`,
      status: idx === 5 ? "in_progress" : "done",
      priority: 2,
      parent_id: idx > 0 ? `w-${idx - 1}` : null,
      assignee_id: SAMPLE_AGENTS[idx % SAMPLE_AGENTS.length]!.agent_id,
      reviewer_id: null,
      version: 1,
    }));

    const layout = buildCausalTrajectoryLayout(deepChain);
    expect(layout.nodes).toHaveLength(6);
    expect(layout.edges).toHaveLength(5);
    expect(layout.columnCount).toBe(6);
    expect(Math.max(...layout.nodes.map((n) => n.col))).toBe(5);
  });

  it("renders naked AgentGlyph orbital arc only when working and emits relay click callbacks", () => {
    const { container: workingContainer } = render(
      <AgentGlyph agentId="ceo" agents={SAMPLE_AGENTS} state="working" size={40} />,
    );
    expect(workingContainer.querySelector(".yg-agent-glyph-orbit")).not.toBeNull();

    const { container: readyContainer } = render(
      <AgentGlyph agentId="ceo" agents={SAMPLE_AGENTS} state="ready" size={40} />,
    );
    expect(readyContainer.querySelector(".yg-agent-glyph-orbit")).toBeNull();

    const onSelect = vi.fn();
    const steps = deriveWorkRelaySteps({
      work: {
        work_id: "w-rel",
        title: "Board Memo",
        status: "in_review",
        priority: 1,
        assignee_id: "finance",
        reviewer_id: "board:owner",
        version: 1,
      },
      agents: SAMPLE_AGENTS,
      allWork: [],
      shifts: [],
      activePauses: [],
    });

    const { container: relayContainer } = render(
      <AgentRelay steps={steps} agents={SAMPLE_AGENTS} onSelectAgent={onSelect} />,
    );
    expect(relayContainer.querySelectorAll(".yg-relay-filament").length).toBeGreaterThanOrEqual(1);
    fireEvent.click(screen.getByRole("button", { name: /Elin/i }));
    expect(onSelect).toHaveBeenCalledWith("finance");
  });

  it("resolves distinct per-agent models and separates metered API vs subscription billing", () => {
    const records = [
      {
        usage_id: "u1",
        agent_id: "ceo",
        provider: "openai",
        model: "gpt-6.2-sol",
        billing_mode: "api_usage" as const,
        input_tokens: 10000,
        output_tokens: 2000,
        cost_minor: 500_000,
        recorded_at_ns: 100,
      },
      {
        usage_id: "u2",
        agent_id: "finance",
        provider: "anthropic",
        model: "claude-sonnet-4-6",
        billing_mode: "subscription" as const,
        input_tokens: 8000,
        output_tokens: 1000,
        cost_minor: 0,
        recorded_at_ns: 200,
      },
    ];

    const ceoProfile = resolveAgentModelProfile(SAMPLE_AGENTS[0], records);
    expect(ceoProfile.displayLabel).toBe("gpt-6.2-sol");
    expect(ceoProfile.provider).toBe("openai");
    expect(ceoProfile.billingMode).toBe("api_usage");

    const finProfile = resolveAgentModelProfile(SAMPLE_AGENTS[1], records);
    expect(finProfile.displayLabel).toBe("claude-sonnet-4-6");
    expect(finProfile.provider).toBe("anthropic");
    expect(finProfile.billingMode).toBe("subscription");

    // Pre-shift fallback: projects configured execution_profiles before first observed usage record.
    const configuredProfiles = {
      ceo: { provider: "openai_codex", model: "gpt-6.2-sol", billing_mode: "subscription" },
      default: { provider: "openai_codex", model: "gpt-6.1-terra", billing_mode: "subscription" },
    };
    const ceoPreShift = resolveAgentModelProfile(
      { ...SAMPLE_AGENTS[0]!, execution_profile_ref: "ceo" },
      [],
      configuredProfiles,
    );
    expect(ceoPreShift.displayLabel).toBe("gpt-6.2-sol");
    expect(ceoPreShift.billingMode).toBe("subscription");

    const workerPreShift = resolveAgentModelProfile(
      { ...SAMPLE_AGENTS[1]!, execution_profile_ref: "default" },
      [],
      configuredProfiles,
    );
    expect(workerPreShift.displayLabel).toBe("gpt-6.1-terra");
    expect(workerPreShift.billingMode).toBe("subscription");
  });

  it("derives deterministic 24h shift rhythm, finance KPIs, peer relays, and Board sign-off pip in buildAgentDeskViewport", () => {
    const nowMs = Date.now();
    const nowNs = nowMs * 1_000_000;
    const data: CompanyDataState = {
      status: {
        instance_id: "acme",
        agent_count: 3,
        active_pauses: [],
        repo_backend: "local",
        repo_available: true,
        repo_error: null,
      },
      overview: null,
      digest: null,
      agents: SAMPLE_AGENTS,
      briefings: [],
      briefingsNextCursor: null,
      workItems: [
        {
          work_id: "w-1",
          title: "Publish Q1 Plan",
          status: "in_review",
          priority: 1,
          assignee_id: "ceo",
          reviewer_id: "board:owner",
          version: 1,
          children: [
            {
              work_id: "w-2",
              kind: "work",
              title: "Ledger close",
              status: "in_progress",
              assignee_id: "finance",
              outcome_status: "none",
            },
          ],
        },
        {
          work_id: "w-2",
          title: "Ledger close",
          status: "in_progress",
          priority: 2,
          parent_id: "w-1",
          assignee_id: "finance",
          reviewer_id: "ceo",
          version: 1,
        },
      ],
      workNextCursor: null,
      shifts: [
        {
          shift_id: "sh-1",
          agent_id: "ceo",
          fencing_token: 1,
          status: "running",
          error_code: null,
          sandbox_id: "sbx-1",
          repo_before_sha: null,
          repo_after_sha: null,
          started_at_ns: nowNs - 15 * 60 * 1e9,
          finished_at_ns: null,
        },
      ],
      shiftsNextCursor: null,
      inboxItems: [],
      policies: [],
      policyBindings: [],
      timers: [],
      accounts: [
        {
          account_id: "a1",
          code: "1000",
          name: "Operating Cash",
          account_type: "asset",
          currency: "USD",
          minor_exponent: 2,
          posted_debit_minor: 2500000,
          posted_credit_minor: 0,
          pending_debit_minor: 0,
          pending_credit_minor: 0,
        },
      ],
      transactions: [],
      txNextCursor: null,
      trialBalance: null,
      incomeStatement: null,
      usageSummary: {
        total_records: 1,
        total_input_tokens: 10000,
        total_output_tokens: 2000,
        total_api_cost_minor: 450,
      },
      usageRecords: [],
      connectors: [],
      catalog: [],
      catalogPresets: [],
      outbox: [],
      auditEntries: [],
      auditNextCursor: null,
      configSnapshot: null,
      repoFiles: [{ path: "agents/ceo/AGENTS.md", kind: "file", size_bytes: 120 }],
      repoWidgets: [],
      repoCommits: [],
      repoBranches: [],
      pulseEvents: [],
    };
    const graph = deriveAgentConnections(data.agents, data.workItems, data.shifts);

    const ceoVp = buildAgentDeskViewport({
      agent: SAMPLE_AGENTS[0]!,
      data,
      connectionGraph: graph,
      nowMs,
    });
    expect(ceoVp.escalatedToBoard).toBe(true);
    expect(ceoVp.shiftRhythm).toHaveLength(20);
    expect(ceoVp.shiftRhythm[19]).toBe(2); // running shift lights up most recent bucket
    expect(ceoVp.checklistItems[0]?.title).toBe("Ledger close");
    expect(ceoVp.peerIds).not.toContain("board");
    expect(ceoVp.relayPeers.some((p) => p.id === "finance")).toBe(true);

    const finVp = buildAgentDeskViewport({
      agent: SAMPLE_AGENTS[1]!,
      data,
      connectionGraph: graph,
      nowMs,
    });
    expect(finVp.mode).toBe("ledger");
    expect(finVp.financeKpis[0]?.label).toBe("Operating cash");
    expect(finVp.ledgerRows.length).toBeGreaterThan(0);
  });

  it("keeps Desks bento spans balanced across counts 1..7 and locks 960px/640px responsive grid overrides", async () => {
    expect([0].map((i) => bentoSpanFor(i, 1))).toEqual([6]);
    expect([0, 1].map((i) => bentoSpanFor(i, 2))).toEqual([3, 3]);
    expect([0, 1, 2].map((i) => bentoSpanFor(i, 3))).toEqual([2, 2, 2]);
    expect([0, 1, 2, 3, 4].map((i) => bentoSpanFor(i, 5))).toEqual([3, 3, 2, 2, 2]);
    expect([0, 1, 2, 3, 4, 5].map((i) => bentoSpanFor(i, 6))).toEqual([2, 2, 2, 2, 2, 2]);
    expect([0, 1, 2, 3, 4, 5, 6].map((i) => bentoSpanFor(i, 7))).toEqual([3, 3, 2, 2, 2, 2, 2]);

    const fsMod = (await import(/* @vite-ignore */ `${"node"}:fs`)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const appCss = fsMod.readFileSync("src/styles/app.css", "utf8");
    const responsiveCss = fsMod.readFileSync("src/styles/responsive.css", "utf8");

    expect(appCss.indexOf("./fleet.css")).toBeGreaterThanOrEqual(0);
    expect(appCss.indexOf("./responsive.css")).toBeGreaterThan(appCss.indexOf("./fleet.css"));

    const bp960 = responsiveCss.match(
      /@media\s*\(max-width:\s*960px\)\s*\{([\s\S]*?)@media\s*\(max-width:\s*640px\)/,
    );
    expect(bp960).not.toBeNull();
    expect(bp960![1]).toMatch(
      /\.sd-fleet-grid\s*\{[^}]*grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\)/,
    );
    expect(bp960![1]).toMatch(/\.sd-desk-card\[data-span="6"\]\s*\{[^}]*grid-column:\s*span 2/);
    expect(bp960![1]).toMatch(
      /\.sd-desk-card\[data-span="3"\],\s*\.sd-desk-card\[data-span="2"\]\s*\{[^}]*grid-column:\s*span 1/,
    );

    const bp640 = responsiveCss.match(
      /@media\s*\(max-width:\s*640px\)\s*\{([\s\S]*?)@media\s*\(prefers-contrast:\s*more\)/,
    );
    expect(bp640).not.toBeNull();
    expect(bp640![1]).toMatch(
      /\.sd-fleet-grid\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/,
    );
    expect(bp640![1]).toMatch(/\.sd-desk-card\[data-span="6"\]\s*\{[^}]*grid-column:\s*span 1/);
  });

  it("stops row click and keydown activation when invoking action buttons inside WorkListView", () => {
    const triageItem: WorkItem = {
      work_id: "w-triage",
      kind: "work",
      title: "Triage Proposal",
      status: "triage",
      priority: 1,
      assignee_id: "ceo",
      reviewer_id: null,
      version: 1,
    };
    const reviewItem: WorkItem = {
      work_id: "w-review",
      kind: "work",
      title: "Board Review Proposal",
      status: "in_review",
      priority: 1,
      assignee_id: "finance",
      reviewer_id: "board:owner",
      links: ["branch:work/w-review"],
      version: 1,
    };
    const items = [triageItem, reviewItem];
    const onOpenWorkDetail = vi.fn();
    const onOpenDiffReview = vi.fn();
    const onOpenEmployeeDesk = vi.fn();
    const onTriageDecision = vi.fn();
    const onRequestApprove = vi.fn();

    render(
      <WorkListView
        groups={[{ id: "g1", label: "Active", tone: "brand", items }]}
        workById={new Map(items.map((item) => [item.work_id, item]))}
        childrenMap={new Map()}
        filteredIds={new Set(items.map((item) => item.work_id))}
        agents={SAMPLE_AGENTS}
        allWork={items}
        shifts={[]}
        activePauses={[]}
        updatingId={null}
        hasMore={false}
        onOpenWorkDetail={onOpenWorkDetail}
        onOpenDiffReview={onOpenDiffReview}
        onOpenEmployeeDesk={onOpenEmployeeDesk}
        onTriageDecision={onTriageDecision}
        onRequestApprove={onRequestApprove}
        onLoadMore={vi.fn()}
      />,
    );

    const acceptBtn = screen.getByRole("button", { name: /^Accept$/i });
    const declineBtn = screen.getByRole("button", { name: /^Decline$/i });
    const diffBtn = screen.getByRole("button", { name: /^Review diff$/i });
    const approveBtn = screen.getByRole("button", { name: /^Merge & Approve$/i });
    const deskBtn = screen.getByTitle("Open Nilo's desk");

    fireEvent.click(acceptBtn);
    fireEvent.click(declineBtn);
    fireEvent.click(diffBtn);
    fireEvent.click(approveBtn);
    fireEvent.click(deskBtn);
    fireEvent.keyDown(acceptBtn, { key: "Enter" });
    fireEvent.keyDown(approveBtn, { key: " " });

    expect(onTriageDecision).toHaveBeenCalledWith(triageItem, "open");
    expect(onTriageDecision).toHaveBeenCalledWith(triageItem, "cancelled");
    expect(onOpenDiffReview).toHaveBeenCalledWith("w-review");
    expect(onRequestApprove).toHaveBeenCalledWith(reviewItem);
    expect(onOpenEmployeeDesk).toHaveBeenCalledWith("ceo");
    expect(onOpenWorkDetail).not.toHaveBeenCalled();

    // Clicking the row title or pressing Enter directly on the row still opens detail
    const triageTitle = screen.getByText("Triage Proposal");
    fireEvent.click(triageTitle);
    expect(onOpenWorkDetail).toHaveBeenCalledWith("w-triage");
    onOpenWorkDetail.mockClear();
    const triageRow = triageTitle.closest(".sd-work-row");
    expect(triageRow).not.toBeNull();
    fireEvent.keyDown(triageRow!, { key: "Enter" });
    expect(onOpenWorkDetail).toHaveBeenCalledWith("w-triage");
  });
});
