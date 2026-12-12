import { Button, Yogurt } from "@openboa/yogurt";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { describe, expect, it, vi } from "vitest";
import { SovereignApiClient } from "../api/client";
import {
  type DeviceKeyIdentity,
  encodeSpkiToCoseKeyB64u,
  getOrCreateDeviceIdentity,
  resetCachedDeviceIdentity,
} from "../api/crypto";
import type { BriefingResponse, CompanySummary, ProposalItem } from "../api/types";
import { ProposalDecisionCard } from "../components/ProposalDecisionCard";
import { SovereignShell } from "../components/SovereignShell";
import { buildSurfaceHref, parseLocationPath } from "../router/routes";
import {
  formatMicrosUsd,
  formatPercentOrDash,
  formatRateOrDash,
  presenceLabel,
} from "../state/format";
import {
  createSourdoughQueryClient,
  SovereignNodeProvider,
  useSovereignNode,
} from "../state/nodeStore";
import { AuditWorkspace } from "../workspaces/AuditWorkspace";
import { BriefingWorkspace } from "../workspaces/BriefingWorkspace";

function sampleCompany(slug: string, id: string, name: string): CompanySummary {
  return {
    company_id: id,
    slug,
    name,
    status: "active",
    paused: false,
    node_public_key_ed25519: "ed25519_pub_demo",
    node_id: `node_${slug}_123456`,
    relay_url: null,
    presence: "waiting_on_you",
    presence_reasons: ["pending_proposal:prop_01"],
    version: 1,
    created_at: "2026-04-12T00:00:00Z",
    updated_at: "2026-04-12T00:00:00Z",
  };
}

function sampleBriefing(): BriefingResponse {
  return {
    presence: "waiting_on_you",
    presence_reasons: ["pending_proposal:prop_01"],
    sovereign_queue: [
      {
        kind: "proposal",
        id: "prop_01",
        summary: "Approve domain renewal ($14.00)",
        stop_kind: "financial_threshold",
        action_kind: "external_action",
        required_role: "operator",
        expires_at: "2026-04-15T00:00:00Z",
      },
    ],
    since: "2026-04-11T00:00:00Z",
    as_of: "2026-04-12T00:00:00Z",
    last_visited_at: "2026-04-11T00:00:00Z",
    check_verified_merges: [
      {
        task_id: "tsk_01",
        title: "Ship weekly metrics summary",
        rollback_ref: "abc123",
        reverted_at: null,
        checks_executed: 2,
        checks_passed: 2,
        completed_at: "2026-04-12T00:00:00Z",
      },
    ],
    unchecked_merges: [],
    zero_diff_completions: [],
    learning_merges: [],
    open_findings: [],
    budget: {
      utc_date: "2026-04-12",
      utc_month: "2026-04",
      daily_budget_micros: 50_000_000,
      daily_spent_micros: 1_250_000,
      daily_reserved_micros: 0,
      monthly_budget_micros: null,
      monthly_spent_micros: 1_250_000,
      monthly_reserved_micros: 0,
      daily_financial_limit_micros: 0,
      daily_autonomous_financial_spent_micros: 0,
      monthly_financial_limit_micros: null,
      monthly_autonomous_financial_spent_micros: 0,
      daily_approved_financial_spent_micros: 0,
    },
    vital_signs: {
      window_start_at: "2026-04-05T00:00:00Z",
      window_end_at: "2026-04-12T00:00:00Z",
      coverage_complete: true,
      autonomous_completion_rate: { value: null, sample_size: 0 },
      human_interrupt_rate: { value: null, sample_size: 0 },
      stability_rate: { value: 1.0, sample_size: 1 },
      verified_outcomes_per_usd: { value: null, sample_size: 0 },
    },
  };
}

function sampleProposal(overrides: Partial<ProposalItem> = {}): ProposalItem {
  return {
    proposal_id: "prop_01",
    task_id: "tsk_01",
    session_id: "ses_01",
    stop_kind: "financial_threshold",
    action_kind: "external_action",
    required_role: "operator",
    summary: "Approve domain renewal ($14.00)",
    proposed_action: { connector: "registrar", amount_micros: 14_000_000 },
    payload_sha256: "a".repeat(64),
    status: "pending",
    fulfillment_status: null,
    resolution_note: null,
    expires_at: "2026-04-15T00:00:00Z",
    resolved_at: null,
    created_at: "2026-04-12T00:00:00Z",
    ...overrides,
  };
}

function StrictBootstrapCompanyProbe() {
  const { companies } = useSovereignNode();
  return <div data-testid="strict-companies">{companies.map((c) => c.slug).join(",")}</div>;
}

function SseReconnectProbe() {
  const { connectionStatus } = useSovereignNode();
  return <div data-testid="sse-status">{connectionStatus}</div>;
}

describe("Calm 99%-Absence formatters and 5-surface router", () => {
  it("formats exact integer USD micros and renders honest dashes for null vital signs", () => {
    expect(formatMicrosUsd(0)).toBe("$0.00");
    expect(formatMicrosUsd(14_250_000)).toBe("$14.25");
    expect(formatMicrosUsd(null)).toBe("—");
    expect(formatPercentOrDash(null, 0)).toBe("—");
    expect(formatPercentOrDash(0.95, 20)).toBe("95%");
    expect(formatRateOrDash(null, 0)).toBe("—");
    expect(formatRateOrDash(0.05, 20)).toBe("0.05");
    expect(presenceLabel("waiting_on_you")).toBe("Waiting on you");
    expect(presenceLabel("working")).toBe("Working");
    expect(presenceLabel("quiet")).toBe("Quiet");
  });

  it("parses and builds canonical paths for all 5 surfaces", () => {
    expect(parseLocationPath("/acme")).toEqual({ slug: "acme", surface: "briefing" });
    expect(parseLocationPath("/acme/company")).toEqual({ slug: "acme", surface: "company" });
    expect(parseLocationPath("/acme/work")).toEqual({ slug: "acme", surface: "work" });
    expect(parseLocationPath("/acme/audit")).toEqual({ slug: "acme", surface: "audit" });
    expect(parseLocationPath("/acme/settings")).toEqual({ slug: "acme", surface: "settings" });
    expect(buildSurfaceHref("acme", "briefing")).toBe("/acme");
    expect(buildSurfaceHref("acme", "audit")).toBe("/acme/audit");
  });
});

describe("ProposalDecisionCard 4-stop safety invariants", () => {
  it("disables Approve and Steer while company is paused but keeps Reject enabled", () => {
    const onResolve = vi.fn(async () => {});
    render(
      <Yogurt appearance="light" material="neutral">
        <ProposalDecisionCard
          proposal={sampleProposal()}
          companyPaused
          disconnected={false}
          onResolve={onResolve}
        />
      </Yogurt>,
    );
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Steer" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
  });

  it("renders only Reconcile Action for deadlock_reconcile proposals", () => {
    const onNavigate = vi.fn();
    render(
      <Yogurt appearance="light" material="neutral">
        <ProposalDecisionCard
          proposal={sampleProposal({
            stop_kind: "unresolvable_deadlock",
            action_kind: "deadlock_reconcile",
          })}
          companyPaused={false}
          disconnected={false}
          onResolve={vi.fn(async () => {})}
          onNavigateReconcile={onNavigate}
        />
      </Yogurt>,
    );
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Steer" })).toBeNull();
    const reconcileBtn = screen.getByRole("button", { name: "Reconcile Action" });
    fireEvent.click(reconcileBtn);
    expect(onNavigate).toHaveBeenCalledOnce();
  });

  it("hides Approve for deadlock_retry proposals so founders Steer or Reject", () => {
    render(
      <Yogurt appearance="light" material="neutral">
        <ProposalDecisionCard
          proposal={sampleProposal({
            stop_kind: "unresolvable_deadlock",
            action_kind: "deadlock_retry",
          })}
          companyPaused={false}
          disconnected={false}
          onResolve={vi.fn(async () => {})}
        />
      </Yogurt>,
    );
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.getByRole("button", { name: "Steer" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
  });
});

function SwitchTrigger({ target }: { readonly target: CompanySummary }) {
  const { selectCompany } = useSovereignNode();
  return (
    <Button emphasis="quiet" size="compact" onClick={() => selectCompany(target)}>
      Switch to {target.slug}
    </Button>
  );
}

describe("SovereignShell & BriefingWorkspace end-to-end calm flow", () => {
  it("renders 5 surfaces, honest null vital signs, and synchronously purges cache & SSE on company switch", async () => {
    const client = new SovereignApiClient({ baseUrl: "http://127.0.0.1:4310" });
    const acme = sampleCompany("acme", "cmp_acme", "Acme Ops");
    const beta = sampleCompany("beta", "cmp_beta", "Beta Labs");
    vi.spyOn(client, "listCompanies").mockResolvedValue({
      items: [acme, beta],
      next_cursor: null,
      has_more: false,
    });
    vi.spyOn(client, "getBriefing").mockResolvedValue(sampleBriefing());
    vi.spyOn(client, "listProposalsPage").mockResolvedValue({
      items: [sampleProposal()],
      next_cursor: null,
      has_more: false,
    });
    vi.spyOn(client, "listPendingProposals").mockResolvedValue({
      items: [sampleProposal()],
      next_cursor: null,
      has_more: false,
    });
    const abortedSignals: boolean[] = [];
    vi.spyOn(client, "openEventStream").mockImplementation(async (_id, handlers, signal) => {
      handlers.onConnected();
      signal.addEventListener("abort", () => {
        abortedSignals.push(true);
      });
    });

    const queryClient = createSourdoughQueryClient();
    const clearSpy = vi.spyOn(queryClient, "clear");

    render(
      <SovereignNodeProvider clientOverride={client} queryClientOverride={queryClient}>
        <SovereignShell>
          <SwitchTrigger target={beta} />
          <BriefingWorkspace />
        </SovereignShell>
      </SovereignNodeProvider>,
    );

    await waitFor(() => {
      expect(screen.getByText("Acme Ops")).toBeInTheDocument();
      expect(screen.getByText("Ship weekly metrics summary")).toBeInTheDocument();
    });

    // Verify all 5 calm surface links exist and honest "—" renders for zero-sample vitals
    expect(screen.getByText("Briefing")).toBeInTheDocument();
    expect(screen.getByText("Company")).toBeInTheDocument();
    expect(screen.getByText("Work")).toBeInTheDocument();
    expect(screen.getByText("Audit")).toBeInTheDocument();
    expect(screen.getByText("Settings")).toBeInTheDocument();
    expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(2);
    expect(clearSpy).not.toHaveBeenCalled();

    // Perform an actual company switch Acme -> Beta and verify synchronous purge & SSE abort
    fireEvent.click(screen.getByRole("button", { name: "Switch to beta" }));
    expect(clearSpy).toHaveBeenCalledTimes(1);
    expect(abortedSignals.length).toBeGreaterThanOrEqual(1);
    await waitFor(() => {
      expect(screen.getByText("Beta Labs")).toBeInTheDocument();
    });

    // Simulate browser Back navigating URL back to Acme: route must take precedence over stale selection!
    act(() => {
      window.history.replaceState({}, "", "/acme");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(clearSpy).toHaveBeenCalledTimes(2);
    await waitFor(() => {
      expect(screen.getByText("Acme Ops")).toBeInTheDocument();
    });

    // Unresolved company slugs must NEVER fall through to another company's data!
    act(() => {
      window.history.replaceState({}, "", "/missing-company");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await waitFor(() => {
      expect(screen.getByText("Company Not Found")).toBeInTheDocument();
    });
    expect(screen.queryByText("Acme Ops")).toBeNull();
    expect(screen.queryByText("Beta Labs")).toBeNull();
  });

  it("negotiates step-up challenge & retries automatically on 403 step_up_required", async () => {
    const fakeIdentity: DeviceKeyIdentity = {
      publicKeyB64u: "pub_demo",
      fingerprintSha256: "f".repeat(64),
      signBytes: async () => "sig_demo",
    };
    const stepUpProvider = vi.fn(async ({ canonicalDigestSha256 }) => {
      return JSON.stringify({
        authenticatorData: "authdata",
        clientDataJSON: canonicalDigestSha256,
        signature: "uv_sig",
      });
    });
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error: {
              code: "step_up_required",
              message: "Owner step-up required.",
              retryable: false,
              remediation: "Complete WebAuthn UV",
              trace_id: "trc_1",
            },
          }),
          { status: 403, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            challenge_id: "chg_123",
            canonical_digest_sha256: "d".repeat(64),
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify(sampleCompany("acme", "cmp_acme", "Acme Ops")), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    try {
      const client = new SovereignApiClient({
        baseUrl: "http://127.0.0.1:4310",
        identity: fakeIdentity,
        stepUpProvider,
      });
      const resumed = await client.resumeCompany("cmp_acme", "Ready");
      expect(resumed.company_id).toBe("cmp_acme");
      expect(stepUpProvider).toHaveBeenCalledOnce();
      expect(fetchMock).toHaveBeenCalledTimes(3);
      const thirdCallInit = fetchMock.mock.calls[2]?.[1];
      const hdrs = thirdCallInit?.headers;
      const challengeHdr =
        hdrs && !(hdrs instanceof Headers) && !Array.isArray(hdrs)
          ? hdrs["X-Sourdough-Step-Up-Challenge"]
          : undefined;
      expect(challengeHdr).toBe("chg_123");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("emits onDisconnect when SSE stream terminates cleanly at EOF without abort", async () => {
    const fakeIdentity: DeviceKeyIdentity = {
      publicKeyB64u: "pub_demo",
      fingerprintSha256: "f".repeat(64),
      signBytes: async () => "sig_demo",
    };
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("event: task.created\ndata: {}\n\n"));
        controller.close();
      },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(stream, { status: 200 })),
    );
    try {
      const client = new SovereignApiClient({
        baseUrl: "http://127.0.0.1:4310",
        identity: fakeIdentity,
      });
      const onConnected = vi.fn();
      const onEvent = vi.fn();
      const onDisconnect = vi.fn();
      const controller = new AbortController();
      await client.openEventStream(
        "cmp_acme",
        { onConnected, onEvent, onDisconnect },
        controller.signal,
      );
      expect(onConnected).toHaveBeenCalledOnce();
      expect(onEvent).toHaveBeenCalledWith("task.created");
      expect(onDisconnect).toHaveBeenCalledOnce();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("never stores private key material in localStorage when generating device identity", async () => {
    resetCachedDeviceIdentity();
    localStorage.setItem("sourdough.device.pkcs8.v2", "legacy-secret-must-be-purged");
    const ident = await getOrCreateDeviceIdentity();
    expect(ident.publicKeyB64u.length).toBeGreaterThan(10);
    expect(localStorage.getItem("sourdough.device.pkcs8.v2")).toBeNull();
    expect(localStorage.getItem("sourdough.device.pub.v2")).toBeNull();
  });

  it("enrolls distinct step-up credentials during bootstrap pairing & company creation and encodes COSE keys", async () => {
    // Verify Ed25519 (-8) and ES256 (-7) SPKI -> CBOR COSE_Key encoding!
    const edSpki = new Uint8Array(44);
    edSpki.fill(0xaa, 12);
    const edCose = encodeSpkiToCoseKeyB64u(edSpki, -8);
    expect(edCose).not.toBeNull();
    expect(edCose?.length).toBeGreaterThan(40);

    const esSpki = new Uint8Array(91);
    esSpki[26] = 0x04;
    esSpki.fill(0xbb, 27, 59);
    esSpki.fill(0xcc, 59, 91);
    const esCose = encodeSpkiToCoseKeyB64u(esSpki, -7);
    expect(esCose).not.toBeNull();
    expect(esCose?.length).toBeGreaterThan(80);

    const fakeIdentity: DeviceKeyIdentity = {
      publicKeyB64u: "pub_transport_demo",
      fingerprintSha256: "f".repeat(64),
      signBytes: async () => "sig_demo",
    };
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ enrolled_company_ids: [] }), { status: 200 }),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            company: sampleCompany("acme", "cmp_acme", "Acme Ops"),
            owner_recovery_private_key_ed25519: "rec_priv_demo",
          }),
          { status: 201 },
        ),
      );
    vi.stubGlobal("fetch", fetchMock);
    try {
      const client = new SovereignApiClient({
        baseUrl: "http://127.0.0.1:4310",
        identity: fakeIdentity,
        stepUpEnrollmentProvider: async () => ({
          kind: "webauthn_uv",
          credentialId: "cred_webauthn_1",
          publicKeyCoseB64u: esCose,
        }),
      });
      await client.redeemBootstrapToken("boot_tok_1");
      const pairBody = JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body)) as Record<
        string,
        unknown
      >;
      expect(pairBody.step_up_credential_kind).toBe("webauthn_uv");
      expect(pairBody.step_up_credential_id).toBe("cred_webauthn_1");
      expect(pairBody.step_up_public_key_cose).toBe(esCose);

      await client.createCompany({ slug: "acme", name: "Acme Ops", ownerDisplayName: "Founder" });
      const createBody = JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body)) as Record<
        string,
        unknown
      >;
      expect(createBody.step_up_credential_kind).toBe("webauthn_uv");
      expect(createBody.step_up_credential_id).toBe("cred_webauthn_1");
      expect(createBody.step_up_public_key_cose).toBe(esCose);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("preserves single in-flight bootstrap redemption across StrictMode effect replay", async () => {
    window.history.replaceState(null, "", "/#bootstrap-token=strict_boot_tok_99");
    let resolveRedeem: (() => void) | null = null;
    const redeemSpy = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveRedeem = resolve;
        }),
    );
    const listCompaniesSpy = vi.fn(async () => ({
      items: [sampleCompany("acme", "cmp_acme", "Acme Ops")],
      next_cursor: null,
      has_more: false,
    }));
    const fakeClient = {
      redeemBootstrapToken: redeemSpy,
      listCompanies: listCompaniesSpy,
      getBriefing: vi.fn(async () => sampleBriefing()),
      openEventStream: vi.fn(async () => {}),
    } as unknown as SovereignApiClient;

    const qc = createSourdoughQueryClient();
    render(
      <StrictMode>
        <SovereignNodeProvider
          baseUrl="http://127.0.0.1:4310"
          clientOverride={fakeClient}
          queryClientOverride={qc}
        >
          <StrictBootstrapCompanyProbe />
        </SovereignNodeProvider>
      </StrictMode>,
    );

    // Even after StrictMode effect replay, bootstrap is redeemed ONCE and discovery waits!
    await waitFor(() => expect(redeemSpy).toHaveBeenCalledTimes(1));
    expect(redeemSpy).toHaveBeenCalledWith("strict_boot_tok_99");
    expect(listCompaniesSpy).not.toHaveBeenCalled();

    await act(async () => {
      resolveRedeem?.();
    });

    await waitFor(() => expect(screen.getByTestId("strict-companies").textContent).toBe("acme"));
    expect(listCompaniesSpy).toHaveBeenCalledTimes(1);
    window.history.replaceState(null, "", "/");
  });

  it("reconnects SSE event stream with bounded backoff after transient disconnection and stops on unmount", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      window.history.replaceState(null, "", "/acme");
      const signals: AbortSignal[] = [];
      let streamAttempt = 0;
      let triggerDisconnect: (() => void) | null = null;
      const openEventStreamSpy = vi.fn(
        async (
          _companyId: string,
          handlers: {
            readonly onConnected: () => void;
            readonly onEvent: (eventName: string) => void;
            readonly onDisconnect: () => void;
          },
          signal: AbortSignal,
        ) => {
          signals.push(signal);
          streamAttempt += 1;
          if (streamAttempt === 1) {
            handlers.onConnected();
            await new Promise<void>((resolve) => {
              triggerDisconnect = () => {
                handlers.onDisconnect();
                resolve();
              };
            });
            return;
          }
          handlers.onConnected();
          await new Promise<void>((resolve) => {
            if (signal.aborted) {
              resolve();
              return;
            }
            signal.addEventListener("abort", () => resolve(), { once: true });
          });
        },
      );
      const getBriefingSpy = vi.fn(async () => sampleBriefing());
      const fakeClient = {
        listCompanies: vi.fn(async () => ({
          items: [sampleCompany("acme", "cmp_acme", "Acme Ops")],
          next_cursor: null,
          has_more: false,
        })),
        getBriefing: getBriefingSpy,
        openEventStream: openEventStreamSpy,
      } as unknown as SovereignApiClient;

      const qc = createSourdoughQueryClient();
      const { unmount } = render(
        <SovereignNodeProvider
          baseUrl="http://127.0.0.1:4310"
          clientOverride={fakeClient}
          queryClientOverride={qc}
        >
          <SseReconnectProbe />
        </SovereignNodeProvider>,
      );

      await waitFor(() => expect(openEventStreamSpy).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(screen.getByTestId("sse-status").textContent).toBe("live"));
      await waitFor(() => expect(getBriefingSpy).toHaveBeenCalledTimes(1));

      // Trigger a transient disconnect; manual query refresh must NOT mask disconnected SSE!
      await act(async () => {
        triggerDisconnect?.();
      });
      await waitFor(() =>
        expect(screen.getByTestId("sse-status").textContent).toBe("disconnected"),
      );
      await act(async () => {
        await qc.invalidateQueries({ queryKey: ["briefing", "cmp_acme"] });
      });
      await waitFor(() => expect(getBriefingSpy.mock.calls.length).toBeGreaterThanOrEqual(2));
      expect(screen.getByTestId("sse-status").textContent).toBe("disconnected");

      // After bounded backoff, SSE reconnects with fresh stream and restores live status!
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_100);
      });

      await waitFor(() => expect(openEventStreamSpy).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(screen.getByTestId("sse-status").textContent).toBe("live"));
      expect(getBriefingSpy.mock.calls.length).toBeGreaterThanOrEqual(3);

      unmount();
      expect(signals[1]?.aborted).toBe(true);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(20_000);
      });
      expect(openEventStreamSpy).toHaveBeenCalledTimes(2);
      window.history.replaceState(null, "", "/");
    } finally {
      vi.useRealTimers();
    }
  });

  it("paginates server-filtered pending proposals and shows explicit partial coverage in AuditWorkspace", async () => {
    const fakeIdentity: DeviceKeyIdentity = {
      publicKeyB64u: "pub_demo",
      fingerprintSha256: "f".repeat(64),
      signBytes: async () => "sig_demo",
    };
    const p1 = sampleProposal({ proposal_id: "prp_page1", summary: "Recent pending stop" });
    const p2 = sampleProposal({
      proposal_id: "prp_page2",
      summary: "Older pending stop beyond 50",
    });
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ items: [p1], has_more: true, next_cursor: "cur_p2" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ items: [p2], has_more: false, next_cursor: null }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    try {
      const api = new SovereignApiClient({
        baseUrl: "http://127.0.0.1:4310",
        identity: fakeIdentity,
      });
      const pending = await api.listPendingProposals("cmp_acme");
      expect(pending.items.map((p) => p.proposal_id)).toEqual(["prp_page1", "prp_page2"]);
      expect(pending.has_more).toBe(false);
      expect(String(fetchMock.mock.calls[0]?.[0])).toContain("status=pending&limit=200");
      expect(String(fetchMock.mock.calls[1]?.[0])).toContain(
        "status=pending&cursor=cur_p2&limit=200",
      );
    } finally {
      vi.unstubAllGlobals();
    }

    // Verify AuditWorkspace retains pagination & surfaces explicit partial coverage!
    window.history.replaceState(null, "", "/acme/audit");
    const listProposalsPageSpy = vi
      .fn()
      .mockResolvedValueOnce({ items: [p1], has_more: true, next_cursor: "cur_audit_2" })
      .mockResolvedValueOnce({ items: [p2], has_more: false, next_cursor: null });
    const fakeClient = {
      listCompanies: vi.fn(async () => ({
        items: [sampleCompany("acme", "cmp_acme", "Acme Ops")],
        next_cursor: null,
        has_more: false,
      })),
      getBriefing: vi.fn(async () => sampleBriefing()),
      openEventStream: vi.fn(async () => {}),
      listProposalsPage: listProposalsPageSpy,
      listExternalActions: vi.fn(async () => ({ items: [], next_cursor: null, has_more: false })),
      listAudit: vi.fn(async () => ({ items: [], next_cursor: null, has_more: false })),
    } as unknown as SovereignApiClient;

    const qc = createSourdoughQueryClient();
    render(
      <Yogurt appearance="light" material="neutral">
        <SovereignNodeProvider
          baseUrl="http://127.0.0.1:4310"
          clientOverride={fakeClient}
          queryClientOverride={qc}
        >
          <AuditWorkspace />
        </SovereignNodeProvider>
      </Yogurt>,
    );

    await waitFor(() => expect(screen.getByText("Load older precedents")).toBeInTheDocument());
    expect(screen.getByText(/Older precedents not loaded/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load older precedents" }));
    await waitFor(() => expect(listProposalsPageSpy).toHaveBeenCalledTimes(2));
    expect(listProposalsPageSpy).toHaveBeenLastCalledWith(
      "cmp_acme",
      expect.objectContaining({ cursor: "cur_audit_2", limit: 50 }),
    );
    await waitFor(() =>
      expect(screen.getAllByText("Older pending stop beyond 50").length).toBeGreaterThanOrEqual(1),
    );
    window.history.replaceState(null, "", "/");
  });
});
