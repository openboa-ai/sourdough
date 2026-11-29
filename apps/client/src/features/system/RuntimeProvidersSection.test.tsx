import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AgentsGraphProjection,
  HostRuntimeProvidersSnapshot,
} from "../../api/types";
import { clearProjectionCache } from "../../api/useProjection";
import { ApprovalsCacheProvider } from "../../state/ApprovalsCacheContext";
import { ControlPlaneProvider } from "../../state/ControlPlaneContext";
import { OutboxProvider } from "../../state/OutboxContext";
import { PreferencesProvider } from "../../state/PreferencesContext";
import { RouterProvider } from "../../state/RouterContext";
import { RuntimeProvidersSection } from "./RuntimeProvidersSection";

const BASE_SNAPSHOT: HostRuntimeProvidersSnapshot = {
  isolation_policy: "sourdough_only_fresh_auth",
  runtime_root: "/Users/test/Library/Application Support/Sourdough/runtime",
  providers: [
    {
      provider: "codex_cli",
      label: "Codex CLI",
      kind: "local_cli",
      default_model: "gpt-6-luna",
      suggested_models: ["gpt-6-luna", "gpt-6.2-sol"],
      sandbox_backend: "codex-confinement",
      install_hint: "Install Codex CLI",
      updated_at_ns: null,
      isolated_home: "/Users/test/Library/Application Support/Sourdough/Codex",
      installed: true,
      executable_path: "/Applications/ChatGPT.app/.../codex",
      executable_override: null,
      detected_version: "codex-cli 0.171.0",
      auth_state: "signed_out",
      auth_detail: "Not signed in inside Sourdough isolated Codex home",
      login_challenge: null,
      credential_handle_ref: null,
      key_hint: null,
      ready: false,
    },
    {
      provider: "gemini_cli",
      label: "Google Gemini CLI",
      kind: "local_cli",
      default_model: "gemini-2.5-flash",
      suggested_models: ["gemini-2.5-flash", "gemini-2.5-pro"],
      sandbox_backend: "gemini-isolated-home",
      install_hint: "Install Google Gemini CLI",
      updated_at_ns: null,
      isolated_home: "/Users/test/Library/Application Support/Sourdough/Gemini",
      installed: false,
      executable_path: null,
      executable_override: null,
      detected_version: null,
      auth_state: "not_installed",
      auth_detail: "Install Google Gemini CLI",
      login_challenge: null,
      credential_handle_ref: null,
      key_hint: null,
      ready: false,
    },
    {
      provider: "openai",
      label: "OpenAI API",
      kind: "remote_api",
      default_model: "gpt-6-luna",
      suggested_models: ["gpt-6-luna", "gpt-6.2-sol"],
      sandbox_backend: "https-broker",
      install_hint: "Store key in Keychain",
      updated_at_ns: null,
      isolated_home: null,
      installed: true,
      executable_path: null,
      executable_override: null,
      detected_version: null,
      auth_state: "unconfigured",
      auth_detail: "No API key stored in host Keychain",
      login_challenge: null,
      credential_handle_ref: "keychain:ai.openboa.sourdough.provider/openai",
      key_hint: null,
      ready: false,
    },
  ],
};

const AGENTS_GRAPH: AgentsGraphProjection = {
  projection: "agents-graph",
  company_id: "co-rp-1",
  as_of_ns: 1_000,
  event_seq: 5,
  default_view_mode: "graph",
  nodes: [
    {
      agent_id: "ag-founder",
      display_name: "Founder",
      role_label: "CEO",
      is_ceo: true,
      avatar_variant: "wide-oval-top",
      avatar_state: "ready",
      live_status: "idle",
      archived: false,
      current_task: "Standing watch",
      active_run: null,
      monthly_budget_minor: 50_000,
      private_draft_count: 0,
      published_count: 0,
      grant_scope: "manage-company",
      runtime_binding: { provider: "codex_cli", model: "gpt-6-luna" },
    },
  ],
  edges: [],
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

describe("RuntimeProvidersSection", () => {
  beforeEach(() => {
    clearProjectionCache();
    if (typeof globalThis.ResizeObserver === "undefined") {
      globalThis.ResizeObserver = class {
        observe() {}
        unobserve() {}
        disconnect() {}
      } as unknown as typeof ResizeObserver;
    }
    if (!Element.prototype.getAnimations) {
      Element.prototype.getAnimations = () => [];
    }
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("starts isolated fresh Codex CLI sign-in and saves OpenAI API key into host Keychain", async () => {
    let currentSnapshot = structuredClone(BASE_SNAPSHOT);
    const calls: Array<{ method: string; url: string; body?: string }> = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.toString()
            : input.url;
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({
        method,
        url,
        body: typeof init?.body === "string" ? init.body : undefined,
      });

      if (url.startsWith("/api/v1/meta")) {
        return new Response(
          JSON.stringify({
            company_id: "co-rp-1",
            company_name: "Sourdough Capital",
            charter_revision: "charter-v1",
            store_key: "store-1",
            service_incarnation_id: "inc-1",
            event_seq: 5,
            active_domains: ["core", "trading"],
            supported_commands: {
              update_agent_runtime_binding: ["runtime-binding-command-v1"],
            },
            board_access: {
              bootstrap_locked: false,
              principal_id: "board-owner",
              role: "board_control",
              binding_revision: 1,
            },
          }),
          { status: 200 }
        );
      }
      if (url.startsWith("/api/v1/events")) {
        return await new Promise<Response>((_res, rej) => {
          init?.signal?.addEventListener("abort", () =>
            rej(new DOMException("Aborted", "AbortError"))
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
        return new Response(JSON.stringify(AGENTS_GRAPH), { status: 200 });
      }
      if (url === "/api/host-runtime/providers" && method === "GET") {
        return new Response(JSON.stringify(currentSnapshot), { status: 200 });
      }
      if (url === "/api/host-runtime/providers/codex_cli/login" && method === "POST") {
        currentSnapshot = {
          ...currentSnapshot,
          providers: currentSnapshot.providers.map((p) =>
            p.provider === "codex_cli"
              ? {
                  ...p,
                  auth_state: "login_pending",
                  login_challenge: {
                    verification_url: "https://auth.openai.com/codex/device",
                    user_code: "ZXCV-9876",
                    started_at_ns: 1000,
                    status_text: "Waiting for verification",
                  },
                }
              : p
          ),
        };
        return new Response(JSON.stringify(currentSnapshot), { status: 200 });
      }
      if (url === "/api/host-runtime/providers/openai" && method === "PUT") {
        currentSnapshot = {
          ...currentSnapshot,
          providers: currentSnapshot.providers.map((p) =>
            p.provider === "openai"
              ? {
                  ...p,
                  auth_state: "configured",
                  key_hint: "••••5566",
                  ready: true,
                }
              : p
          ),
        };
        return new Response(JSON.stringify(currentSnapshot), { status: 200 });
      }
      return new Response("Not found", { status: 404 });
    });

    render(
      <Providers>
        <RuntimeProvidersSection />
      </Providers>
    );

    await waitFor(() => {
      expect(screen.getByText("Codex CLI")).toBeTruthy();
      expect(screen.getByText("Google Gemini CLI")).toBeTruthy();
      expect(screen.getByText("OpenAI API")).toBeTruthy();
      const signInButtons = screen.getAllByRole("button", {
        name: "Sign In (Fresh)",
      });
      expect((signInButtons[0] as HTMLButtonElement).disabled).toBe(false);
    });

    // Click fresh sign-in on Codex CLI
    const signInButtons = screen.getAllByRole("button", { name: "Sign In (Fresh)" });
    fireEvent.click(signInButtons[0]);

    await waitFor(() => {
      expect(screen.getByText("ZXCV-9876")).toBeTruthy();
      expect(
        screen.getByText("https://auth.openai.com/codex/device")
      ).toBeTruthy();
    });

    // Enter OpenAI API key and click Save Key
    const keyInput = screen.getByLabelText("OpenAI API Key");
    fireEvent.change(keyInput, { target: { value: "sk-test-12345566" } });
    fireEvent.click(screen.getByRole("button", { name: "Save Key" }));

    await waitFor(() => {
      expect(screen.getByText("Key ••••5566")).toBeTruthy();
    });
    expect(
      calls.some(
        (c) =>
          c.method === "PUT" &&
          c.url === "/api/host-runtime/providers/openai" &&
          c.body?.includes("sk-test-12345566")
      )
    ).toBe(true);
  });

  it("disables mutating provider and binding controls fail-closed for board_viewer", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.toString()
            : input.url;
      if (url.startsWith("/api/v1/meta")) {
        return new Response(
          JSON.stringify({
            company_id: "co-rp-1",
            company_name: "Sourdough Capital",
            charter_revision: "charter-v1",
            store_key: "store-1",
            service_incarnation_id: "inc-1",
            event_seq: 5,
            active_domains: ["core", "trading"],
            supported_commands: {
              update_agent_runtime_binding: ["runtime-binding-command-v1"],
            },
            board_access: {
              bootstrap_locked: false,
              principal_id: "board-viewer",
              role: "board_viewer",
              binding_revision: 1,
            },
          }),
          { status: 200 }
        );
      }
      if (url.startsWith("/api/v1/events")) {
        return await new Promise<Response>((_res, rej) => {
          init?.signal?.addEventListener("abort", () =>
            rej(new DOMException("Aborted", "AbortError"))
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
        return new Response(JSON.stringify(AGENTS_GRAPH), { status: 200 });
      }
      if (url === "/api/host-runtime/providers") {
        return new Response(JSON.stringify(BASE_SNAPSHOT), { status: 200 });
      }
      return new Response("Not found", { status: 404 });
    });

    render(
      <Providers>
        <RuntimeProvidersSection />
      </Providers>
    );

    await waitFor(() => {
      expect(screen.getByText("Codex CLI")).toBeTruthy();
      expect(screen.getByRole("button", { name: "Apply" })).toBeTruthy();
    });
    for (const btn of screen.getAllByRole("button", { name: "Sign In (Fresh)" })) {
      expect((btn as HTMLButtonElement).disabled).toBe(true);
    }
    expect(
      (screen.getByRole("button", { name: "Save Key" }) as HTMLButtonElement)
        .disabled
    ).toBe(true);
    expect(
      (screen.getByRole("button", { name: "Apply" }) as HTMLButtonElement)
        .disabled
    ).toBe(true);
  });
});
