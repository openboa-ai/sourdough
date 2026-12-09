import { describe, expect, it, vi } from "vitest";
import { validateControlPlaneUrl } from "../api/connection";
import {
  DESKTOP_KEYCHAIN_SERVICE,
  notifyDesktopWatchTarget,
  openExternalUrl,
  readDesktopToken,
  saveDesktopToken,
} from "../api/desktopBridge";
import { parseSseFrame, subscribeAdminEvents } from "../api/sse";

describe("REQ-UI-03 strict connection validation & SSE Bearer headers", () => {
  it("accepts loopback http://127.0.0.1:<port> and remote https://<host>", () => {
    expect(validateControlPlaneUrl("http://127.0.0.1:8080")).toEqual({
      ok: true,
      normalizedUrl: "http://127.0.0.1:8080",
      isLoopback: true,
    });
    expect(validateControlPlaneUrl("https://board.sourdough.example/")).toEqual({
      ok: true,
      normalizedUrl: "https://board.sourdough.example",
      isLoopback: false,
    });
    expect(validateControlPlaneUrl("https://cp.internal:8443")).toEqual({
      ok: true,
      normalizedUrl: "https://cp.internal:8443",
      isLoopback: false,
    });
  });

  it("rejects plaintext remote http://, userinfo, missing loopback port, and query strings", () => {
    expect(validateControlPlaneUrl("http://10.0.0.5:8080").ok).toBe(false);
    expect(validateControlPlaneUrl("http://remote.example.com:8080").ok).toBe(false);
    expect(validateControlPlaneUrl("http://127.0.0.1").ok).toBe(false);
    expect(validateControlPlaneUrl("https://user:pass@board.example.com").ok).toBe(false);
    expect(validateControlPlaneUrl("https://board.example.com?token=abc").ok).toBe(false);
    expect(validateControlPlaneUrl("javascript:alert(1)").ok).toBe(false);
    expect(validateControlPlaneUrl("http://127.0.0.1:8080/path with space").ok).toBe(false);
    expect(validateControlPlaneUrl("http://127.0.0.1:8080/\u0000").ok).toBe(false);
    expect(validateControlPlaneUrl("http://127.0.0.1:8080/\u001f").ok).toBe(false);
    expect(validateControlPlaneUrl("http://127.0.0.1:8080/\u007f").ok).toBe(false);
  });

  it("parses SSE frames and sends Authorization Bearer header without URL query tokens", async () => {
    const parsed = parseSseFrame(
      'id: ev-42\nevent: work.created\ndata: {"topic":"work.created","actor_id":"agent:ceo"}',
    );
    expect(parsed?.event_id).toBe("ev-42");
    expect(parsed?.event_type).toBe("work.created");
    expect(parsed?.actor_id).toBe("agent:ceo");

    let capturedUrl = "";
    let capturedHeaders: Record<string, string> = {};
    const events: string[] = [];

    const mockFetch: typeof fetch = vi.fn(async (input, init) => {
      capturedUrl = String(input);
      capturedHeaders = (init?.headers ?? {}) as Record<string, string>;
      const encoder = new TextEncoder();
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(
            encoder.encode(
              ': heartbeat\n\nid: ev-1\nevent: message.posted\ndata: {"actor_id":"agent:ceo"}\n\n',
            ),
          );
          controller.close();
        },
      });
      return new Response(body, { status: 200 });
    });

    const stop = subscribeAdminEvents({
      baseUrl: "https://board.example.com",
      token: "fixture-token",
      fetchImpl: mockFetch,
      onStateChange: () => undefined,
      onEvent: (ev) => {
        events.push(ev.event_id);
        stop();
      },
    });

    await vi.waitFor(() => {
      expect(events).toEqual(["ev-1"]);
    });
    expect(capturedUrl).toBe("https://board.example.com/v1/admin/events/stream");
    expect(capturedUrl).not.toContain("token=");
    expect(capturedHeaders.Authorization).toBe("Bearer fixture-token");
  });

  it("isolates OS Keychain credentials per instance_id and delegates system browser open via window.zero", async () => {
    const setMock = vi.fn(async () => true);
    const getMock = vi.fn(async ({ account }: { service: string; account: string }) =>
      account === "acme-prod" ? "secret-acme" : null,
    );
    const invokeMock = vi.fn(async () => ({ ok: true }));
    const openUrlMock = vi.fn(async () => true);

    (window as unknown as { zero?: unknown }).zero = {
      credentials: { set: setMock, get: getMock },
      invoke: invokeMock,
      os: { openUrl: openUrlMock },
    };

    try {
      await saveDesktopToken("acme-prod", "secret-acme");
      expect(setMock).toHaveBeenCalledWith({
        service: DESKTOP_KEYCHAIN_SERVICE,
        account: "acme-prod",
        secret: "secret-acme",
      });
      expect(await readDesktopToken("acme-prod")).toBe("secret-acme");
      expect(await readDesktopToken("other-co")).toBeNull();

      await notifyDesktopWatchTarget("http://127.0.0.1:8080", "acme-prod", "Acme Co");
      expect(invokeMock).toHaveBeenCalledWith("sourdough.desktop.setWatchTarget", {
        base_url: "http://127.0.0.1:8080",
        instance_id: "acme-prod",
        company_name: "Acme Co",
      });

      await openExternalUrl("https://openboa.ai/docs");
      expect(openUrlMock).toHaveBeenCalledWith({ url: "https://openboa.ai/docs" });
    } finally {
      delete (window as unknown as { zero?: unknown }).zero;
    }
  });
});
