import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AgentAvatar, agentPresenceLabels } from "@openboa/yogurt";
import { normalizeAvatarState, normalizeAvatarVariant } from "./avatar";
import { AppErrorBoundary } from "../components/AppErrorBoundary";

describe("avatar normalization & render boundary", () => {
  beforeEach(() => {
    window.matchMedia = vi.fn().mockImplementation((q: string) => ({
      matches: false,
      media: q,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("maps legacy and invalid avatar states strictly into Yogurt GazeState keys", () => {
    const validKeys = new Set(Object.keys(agentPresenceLabels));
    for (const valid of validKeys) {
      expect(normalizeAvatarState(valid)).toBe(valid);
    }
    expect(normalizeAvatarState("idle")).toBe("ready");
    expect(normalizeAvatarState("IDLE")).toBe("ready");
    expect(normalizeAvatarState("sleeping")).toBe("blocked");
    expect(normalizeAvatarState("paused")).toBe("blocked");
    expect(normalizeAvatarState("archived")).toBe("done");
    expect(normalizeAvatarState("running")).toBe("working");
    expect(normalizeAvatarState("unknown_state")).toBe("ready");
    expect(normalizeAvatarState(null)).toBe("ready");
    expect(normalizeAvatarState(undefined)).toBe("ready");
  });

  it("renders AgentAvatar safely across legacy -> working -> legacy transitions", () => {
    const { rerender } = render(
      <AgentAvatar
        agent={normalizeAvatarVariant("amber")}
        state={normalizeAvatarState("idle")}
        size={34}
        label="Founder"
      />
    );
    rerender(
      <AgentAvatar
        agent={normalizeAvatarVariant("amber")}
        state={normalizeAvatarState("working")}
        size={34}
        label="Founder"
      />
    );
    rerender(
      <AgentAvatar
        agent={normalizeAvatarVariant("amber")}
        state={normalizeAvatarState("sleeping")}
        size={34}
        label="Founder"
      />
    );
    rerender(
      <AgentAvatar
        agent={normalizeAvatarVariant("amber")}
        state={normalizeAvatarState("idle")}
        size={34}
        label="Founder"
      />
    );
    expect(screen.getByLabelText("Founder")).toBeTruthy();
  });

  it("catches unexpected render errors in AppErrorBoundary and recovers on route change", () => {
    const errSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    function Boom({ shouldThrow }: { shouldThrow: boolean }) {
      if (shouldThrow) throw new Error("Simulated screen crash");
      return <div>Recovered screen</div>;
    }

    const { rerender } = render(
      <AppErrorBoundary resetKey="/messages">
        <Boom shouldThrow />
      </AppErrorBoundary>
    );
    expect(screen.getByText("Screen failed to render")).toBeTruthy();
    expect(screen.getByText("Simulated screen crash")).toBeTruthy();

    rerender(
      <AppErrorBoundary resetKey="/agents">
        <Boom shouldThrow={false} />
      </AppErrorBoundary>
    );
    expect(screen.getByText("Recovered screen")).toBeTruthy();
    expect(errSpy).toHaveBeenCalled();
  });
});
