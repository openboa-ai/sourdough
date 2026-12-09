import type { AppearanceMode, SavedCompanyEntry } from "./types";

const URL_STORAGE_KEY = "sourdough.link.baseUrl";
const APPEARANCE_STORAGE_KEY = "sourdough.link.appearance";
const SAVED_COMPANIES_KEY = "sourdough.link.savedCompanies";
const DEFAULT_LOCAL_URL = "http://127.0.0.1:8080";

interface ValidationResult {
  ok: true;
  normalizedUrl: string;
  isLoopback: boolean;
}

interface ValidationFailure {
  ok: false;
  error: string;
}

function hasWhitespaceOrControlChar(value: string): boolean {
  if (/\s/.test(value)) return true;
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

function normalizePathname(pathname: string): string {
  return pathname === "/" ? "" : pathname.replace(/\/+$/, "");
}

function parseControlPlaneUrl(trimmed: string): URL | null {
  try {
    return new URL(trimmed);
  } catch {
    return null;
  }
}

function validateLoopbackHttpUrl(parsed: URL): ValidationResult | ValidationFailure {
  if (parsed.hostname !== "127.0.0.1") {
    return {
      ok: false,
      error:
        "Plaintext http:// is allowed ONLY for http://127.0.0.1:<port>. Use https:// for remote servers.",
    };
  }
  const portNum = Number(parsed.port);
  if (!parsed.port || !Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
    return {
      ok: false,
      error: "Loopback http://127.0.0.1 requires an explicit port (1-65535).",
    };
  }
  return {
    ok: true,
    normalizedUrl: `http://127.0.0.1:${portNum}${normalizePathname(parsed.pathname)}`,
    isLoopback: true,
  };
}

function validateHttpsUrl(parsed: URL): ValidationResult | ValidationFailure {
  if (!parsed.hostname) {
    return { ok: false, error: "HTTPS URL must include a valid hostname." };
  }
  const portSuffix = parsed.port ? `:${parsed.port}` : "";
  return {
    ok: true,
    normalizedUrl: `https://${parsed.hostname}${portSuffix}${normalizePathname(parsed.pathname)}`,
    isLoopback: parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost",
  };
}

export function validateControlPlaneUrl(raw: string): ValidationResult | ValidationFailure {
  const trimmed = raw.trim();
  if (!trimmed) {
    return {
      ok: false,
      error: "Enter a Control Plane URL (http://127.0.0.1:8080 or https://...).",
    };
  }
  if (hasWhitespaceOrControlChar(trimmed)) {
    return { ok: false, error: "URL must not contain whitespace or control characters." };
  }
  const parsed = parseControlPlaneUrl(trimmed);
  if (!parsed) {
    return {
      ok: false,
      error: "Enter a valid URL such as http://127.0.0.1:8080 or https://host.",
    };
  }
  if (parsed.username || parsed.password) {
    return {
      ok: false,
      error: "Embedded credentials (user@host) are forbidden; use the Bearer token field.",
    };
  }
  if (parsed.search || parsed.hash) {
    return { ok: false, error: "Base URL must not include query strings or URL fragments." };
  }
  if (parsed.protocol === "http:") return validateLoopbackHttpUrl(parsed);
  if (parsed.protocol === "https:") return validateHttpsUrl(parsed);
  return {
    ok: false,
    error: `Unsupported protocol '${parsed.protocol}'. Use http://127.0.0.1:<port> or https://<host>.`,
  };
}

export function detectDefaultBaseUrl(): string {
  if (typeof window !== "undefined") {
    const saved = window.localStorage.getItem(URL_STORAGE_KEY);
    if (saved) {
      const checked = validateControlPlaneUrl(saved);
      if (checked.ok) return checked.normalizedUrl;
    }
    const origin = window.location.origin;
    if (origin && !origin.startsWith("zero://")) {
      const checked = validateControlPlaneUrl(origin);
      if (checked.ok && origin !== "http://127.0.0.1:5173") {
        return checked.normalizedUrl;
      }
    }
  }
  return DEFAULT_LOCAL_URL;
}

export function saveBaseUrl(url: string): void {
  if (typeof window !== "undefined") {
    window.localStorage.setItem(URL_STORAGE_KEY, url);
  }
}

export function loadSavedCompanies(): SavedCompanyEntry[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.localStorage.getItem(SAVED_COMPANIES_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter(
        (x): x is SavedCompanyEntry =>
          Boolean(x) && typeof x.baseUrl === "string" && typeof x.label === "string",
      )
      .filter((x) => validateControlPlaneUrl(x.baseUrl).ok)
      .slice(0, 12);
  } catch {
    return [];
  }
}

export function upsertSavedCompany(
  baseUrl: string,
  label: string,
  instanceId?: string,
): SavedCompanyEntry[] {
  const checked = validateControlPlaneUrl(baseUrl);
  if (!checked.ok) return loadSavedCompanies();
  const normalized = checked.normalizedUrl;
  const existing = loadSavedCompanies().filter((c) => c.baseUrl !== normalized);
  const entry: SavedCompanyEntry = {
    baseUrl: normalized,
    label: label.trim() || normalized,
    ...(instanceId !== undefined ? { instanceId } : {}),
  };
  const next: SavedCompanyEntry[] = [entry, ...existing].slice(0, 12);
  if (typeof window !== "undefined") {
    window.localStorage.setItem(SAVED_COMPANIES_KEY, JSON.stringify(next));
  }
  return next;
}

export function loadAppearance(): AppearanceMode {
  if (typeof window !== "undefined") {
    const saved = window.localStorage.getItem(APPEARANCE_STORAGE_KEY);
    if (saved === "light" || saved === "dark") return saved;
  }
  return "light";
}

export function saveAppearance(mode: AppearanceMode): void {
  if (typeof window !== "undefined") {
    window.localStorage.setItem(APPEARANCE_STORAGE_KEY, mode);
  }
}
