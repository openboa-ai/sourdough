import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AgentDetailProjection } from "../../../api/types";
import { clearProjectionCache } from "../../../api/useProjection";
import { ControlPlaneProvider } from "../../../state/ControlPlaneContext";
import { OutboxProvider } from "../../../state/OutboxContext";
import { PreferencesProvider } from "../../../state/PreferencesContext";
import { RouterProvider } from "../../../state/RouterContext";
import { AgentDeskAuthoritySection } from "./AgentDeskAuthoritySection";
import { AgentMethodsTab } from "./AgentMethodsTab";
import { AgentWorkTab } from "./AgentWorkTab";

function Providers({ children }: { children: ReactNode }) {
  return (
    <PreferencesProvider>
      <RouterProvider>
        <ControlPlaneProvider onClearCache={clearProjectionCache}>
          <OutboxProvider>{children}</OutboxProvider>
        </ControlPlaneProvider>
      </RouterProvider>
    </PreferencesProvider>
  );
}

const CANARY_PRIVATE_METHOD_BODY = "CANARY_SECRET_ONE_AGENT_METHOD_BODY_99182";
const CANARY_DECISION_RATIONALE = "CANARY_SECRET_DECISION_RATIONALE_77412";
const CANARY_EPISODE_NARRATIVE = "CANARY_SECRET_EPISODE_NARRATIVE_55309";
const CANARY_PRIVATE_DRAFT_NAME = "canary-private-alpha-notes.md";

const SAMPLE_DETAIL: AgentDetailProjection = {
  projection: "agent-detail-v1",
  company_id: "co-p1",
  as_of_ns: 1_700_000_100_000_000_000,
  event_seq: 42,
  profile: {
    agent_id: "agent-quant",
    display_name: "Quant Lead",
    role_label: "Quant Researcher",
    avatar_variant: "wide-oval-top",
    avatar_state: "ready",
    live_status: "ready",
    current_task: "Reviewing risk posture",
    last_event_seq: 42,
    published_count: 1,
    is_ceo: false,
    archived: false,
    grant_scope: "assessment",
    monthly_budget_minor: 500_000,
    memory_summary: {
      file_count: 2,
      total_bytes: 1024,
      memory_md_lines: 14,
      memory_md_bytes: 420,
      last_episode_date: "2026-12-01",
      last_dream_at_ns: null,
      notice:
        "Operational memory stays isolated inside the employee Desk; only published Artifacts and Messages are shared.",
    },
    active_run: null,
    execution_profile: "profile-hash-1",
    grant_id: "grant-1",
    archive_reason: null,
    allocated_turns: 20,
  },
  runtime_binding: {
    provider: "openai",
    model: "gpt-6-luna",
    revision: "rev-1",
    sandbox_backend: "seatbelt",
    profile_id: "profile-hash-1",
    updated_at_ns: 1_700_000_000_000_000_000,
  },
  active_snapshot_id: "snap_abcdef1234567890",
  active_methods: [
    {
      delta_id: "private_method:0123456789abcdef:rev111111111111",
      method_id: "private_method:0123456789abcdef",
      method_id_redacted: true,
      revision_sha256: "rev111111111111aaaa",
      item_kind: "work_method",
      audience_scope: "one_agent",
      activation_seq: 7,
      // Adversarial canary: even if a buggy server sent body_text, client MUST NOT render it!
      body_text: CANARY_PRIVATE_METHOD_BODY,
      body_redacted: true,
      body_digest: "deadbeef00112233445566778899aabb",
    },
    {
      delta_id: "shared-risk-checklist:rev222222222222",
      method_id: "shared-risk-checklist",
      method_id_redacted: false,
      revision_sha256: "rev222222222222bbbb",
      item_kind: "work_method",
      audience_scope: "company",
      activation_seq: 8,
      body_text: "Always verify gross exposure ceiling.",
      body_redacted: false,
    },
  ],
  responsibilities: [
    {
      responsibility_id: "resp-1",
      duty_kind: "work.discovery_review",
      remit: "Monitor daily market anomalies",
      status: "active",
      consecutive_noops: 1,
      cooldown_until_ns: 0,
      window_started_ns: 1_700_000_000_000_000_000,
      window_wakes: 2,
      updated_at_ns: 1_700_000_050_000_000_000,
    },
  ],
  inbox: [
    {
      item_id: "inb-1",
      agent_id: "agent-quant",
      event_id: "ev-1",
      topic: "timer:due",
      priority_tier: 1,
      state: "queued",
      resource_ref: "timer:tmr-1",
      attempt_count: 1,
      next_attempt_at_ns: 1_700_000_500_000_000_000,
      created_at_ns: 1_700_000_040_000_000_000,
      updated_at_ns: 1_700_000_050_000_000_000,
    },
  ],
  timers: [
    {
      timer_id: "tmr-1",
      owner_id: "agent-quant",
      timer_kind: "schedule",
      label: "operating",
      status: "active",
      due_at_ns: 1_700_000_500_000_000_000,
      interval_ns: 900_000_000_000,
      fire_count: 3,
    },
    {
      timer_id: "tmr-2",
      owner_id: "agent-quant",
      timer_kind: "follow_up",
      label: "check-fill",
      status: "active",
      due_at_ns: 1_700_000_200_000_000_000,
      interval_ns: null,
      payload: { note: "Verify execution receipt" },
      fire_count: 0,
    },
  ],
  subscriptions: [
    {
      subscription_id: "sub-1",
      agent_id: "agent-quant",
      label: "fills",
      enabled: 1,
      topic_pattern: "trading:order_filled",
    },
  ],
  desk_workspace: {
    execution_profile: "profile-hash-1",
    runtime_binding: {
      provider: "openai",
      model: "gpt-6-luna",
      revision: "rev-1",
      sandbox_backend: "seatbelt",
      profile_id: "profile-hash-1",
      updated_at_ns: 1_700_000_000_000_000_000,
    },
    desk_manifest_revision: "manifest-rev-2",
    memory_summary: {
      file_count: 2,
      total_bytes: 1024,
      memory_md_lines: 14,
      memory_md_bytes: 420,
      last_episode_date: "2026-12-01",
      last_dream_at_ns: null,
      notice:
        "Operational memory stays isolated inside the employee Desk; only published Artifacts and Messages are shared.",
    },
    published_count: 1,
    work_run_count: 4,
  },
  authority_budget: {
    grant_id: "grant-1",
    grant_scope: "assessment",
    can_hire: false,
    hiring_slots: null,
    hiring_turns: null,
    monthly_budget_minor: 500_000,
    allocated_turns: 20,
    prohibitions: ["Cannot read another Agent's private Desk drafts"],
  },
  tabs: {
    inbox_items: [],
    timers: [],
    subscriptions: [],
    approvals: [],
    work_decisions: [
      {
        decision_id: "dec-1",
        work_item_id: "wi-retry-1",
        run_id: "run-1",
        action_id: "action:aabbccdd11223344",
        action_id_redacted: true,
        action_kind: "proceed",
        action_kind_redacted: false,
        evidence_refs: [{ kind: "work_run", id: "run-1" }],
        evidence_digest: "evdigest1234567890",
        rationale: CANARY_DECISION_RATIONALE,
        rationale_redacted: true,
        rationale_digest: "ratdigest9988776655",
        next_condition_id: "rtn-1",
        active_snapshot_id: "snap_abcdef1234567890",
        decision_at_ns: 1_700_000_060_000_000_000,
      },
    ],
    agent_episodes: [
      {
        episode_id: "ep-1",
        work_item_id: "wi-retry-1",
        run_id: "run-1",
        duty_kind: "timer:due",
        outcome_status: "completed",
        active_snapshot_id: "snap_abcdef1234567890",
        summary_text: CANARY_EPISODE_NARRATIVE,
        summary_redacted: true,
        summary_digest: "epdigest1122334455",
        tool_calls_count: 4,
        input_tokens: 1200,
        output_tokens: 300,
        cost_minor_units: 125,
        recorded_at_ns: 1_700_000_070_000_000_000,
      },
    ],
    interactions_and_talks: [],
    published_reports: [],
  },
};

describe("Agent Detail P1 UI rendering and DOM privacy redaction boundaries", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    clearProjectionCache();
  });

  it("renders Always-On runtime binding, Inbox, Timers, Subscriptions, and skills while blocking all private canaries from DOM", () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(
      () => new Promise(() => undefined)
    );

    const { container } = render(
      <Providers>
        <AgentDeskAuthoritySection data={SAMPLE_DETAIL} />
        <AgentMethodsTab
          activeMethods={SAMPLE_DETAIL.active_methods ?? []}
          activeSnapshotId={SAMPLE_DETAIL.active_snapshot_id ?? null}
        />
        <AgentWorkTab
          agentId={SAMPLE_DETAIL.profile.agent_id}
          inboxItems={SAMPLE_DETAIL.inbox ?? []}
          timers={SAMPLE_DETAIL.timers ?? []}
          subscriptions={SAMPLE_DETAIL.subscriptions ?? []}
        />
      </Providers>
    );

    const domText = container.textContent ?? "";

    // Positive read-only Inbox, Timer, Subscription & privacy boundary assertions
    expect(domText).toContain("openai · gpt-6-luna (seatbelt)");
    expect(domText).toContain("snap_abcdef1234567890");
    expect(domText).toContain("one_agent · redacted");
    expect(domText).toContain("shared-risk-checklist");
    expect(domText).toContain("Agent Inbox");
    expect(domText).toContain("Timers");
    expect(domText).toContain("Follow-up · check-fill");
    expect(domText).toContain("Schedule · operating");
    expect(domText).toContain("Subscriptions");
    expect(domText).toContain("trading:order_filled");
    expect(domText).toContain("2 memory files · 14L index");
    expect(domText).toContain(
      "Operational memory stays isolated inside the employee Desk; only published Artifacts and Messages are shared."
    );
    expect(screen.getByText(/1 active \(2 window wakes\)/)).toBeInTheDocument();

    // ZERO per-agent manual Wake/Pause/Resume/Cancel buttons
    expect(domText).not.toContain("Cancel Work Item");
    expect(domText).not.toContain("Stop Current Task");

    // Strict DOM privacy redaction assertions — ZERO canary leakage allowed
    expect(domText).not.toContain(CANARY_PRIVATE_METHOD_BODY);
    expect(domText).not.toContain(CANARY_DECISION_RATIONALE);
    expect(domText).not.toContain(CANARY_EPISODE_NARRATIVE);
    expect(domText).not.toContain(CANARY_PRIVATE_DRAFT_NAME);
  });
});
