import type { AdminOverview } from "./types";

export const DESKTOP_KEYCHAIN_SERVICE = "ai.openboa.sourdough.desktop";

interface NativeZeroBridge {
  invoke?: (command: string, payload?: unknown) => Promise<unknown>;
  on?: (name: string, callback: (detail: unknown) => void) => () => void;
  os?: {
    openUrl?: (value: string | { url: string }) => Promise<boolean>;
  };
  credentials?: {
    get?: (options: { service: string; account: string }) => Promise<string | null>;
    set?: (options: { service: string; account: string; secret: string }) => Promise<boolean>;
    delete?: (options: { service: string; account: string }) => Promise<boolean>;
  };
}

function getZero(): NativeZeroBridge | null {
  if (typeof window === "undefined") return null;
  const candidate = (window as unknown as { zero?: NativeZeroBridge }).zero;
  return candidate && typeof candidate === "object" ? candidate : null;
}

export function hasDesktopBridge(): boolean {
  return getZero() !== null;
}

export async function readDesktopToken(instanceId: string): Promise<string | null> {
  const zero = getZero();
  if (!zero?.credentials?.get || !instanceId) return null;
  try {
    return await zero.credentials.get({
      service: DESKTOP_KEYCHAIN_SERVICE,
      account: instanceId,
    });
  } catch {
    return null;
  }
}

export async function saveDesktopToken(instanceId: string, secret: string): Promise<void> {
  const zero = getZero();
  if (!zero?.credentials?.set || !instanceId || !secret) return;
  try {
    await zero.credentials.set({
      service: DESKTOP_KEYCHAIN_SERVICE,
      account: instanceId,
      secret,
    });
  } catch {
    // Non-fatal fallback: keep token in process memory only.
  }
}

export async function deleteDesktopToken(instanceId: string): Promise<void> {
  const zero = getZero();
  if (!zero?.credentials?.delete || !instanceId) return;
  try {
    await zero.credentials.delete({
      service: DESKTOP_KEYCHAIN_SERVICE,
      account: instanceId,
    });
  } catch {
    // Best-effort cleanup.
  }
}

export async function notifyDesktopWatchTarget(
  baseUrl: string,
  instanceId: string,
  companyName: string,
): Promise<void> {
  const zero = getZero();
  if (!zero?.invoke) return;
  try {
    await zero.invoke("sourdough.desktop.setWatchTarget", {
      base_url: baseUrl,
      instance_id: instanceId,
      company_name: companyName,
    });
  } catch {
    // Browser or older shell without custom bridge.
  }
}

export async function reportDesktopOverview(overview: AdminOverview): Promise<void> {
  const zero = getZero();
  if (!zero?.invoke) return;
  try {
    await zero.invoke("sourdough.desktop.syncTray", overview);
  } catch {
    // Best-effort tray update.
  }
}

export async function openExternalUrl(url: string): Promise<void> {
  const zero = getZero();
  if (zero?.os?.openUrl) {
    try {
      await zero.os.openUrl({ url });
      return;
    } catch {
      // Fall through to standard browser window open.
    }
  }
  window.open(url, "_blank", "noopener,noreferrer");
}

export function subscribeDesktopEvents(handlers: {
  onSync: () => void;
  onSwitchCompany: () => void;
}): () => void {
  const zero = getZero();
  if (!zero?.on) return () => {};
  const unsubSync = zero.on("sourdough:sync", () => handlers.onSync());
  const unsubSwitch = zero.on("sourdough:switch_company", () => handlers.onSwitchCompany());
  return () => {
    unsubSync();
    unsubSwitch();
  };
}
