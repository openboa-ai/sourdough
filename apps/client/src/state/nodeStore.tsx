import type { Appearance, Material } from "@openboa/yogurt";
import { QueryClient, QueryClientProvider, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { SovereignApiClient, SovereignApiError } from "../api/client";
import type { BriefingResponse, CompanySummary } from "../api/types";
import {
  consumeBootstrapTokenFromFragment,
  navigateToRoute,
  type ParsedRoute,
  readCurrentRoute,
  type SurfaceId,
  subscribePopstate,
} from "../router/routes";

export type ConnectionStatus = "connecting" | "live" | "disconnected";

export interface NodeContextValue {
  readonly client: SovereignApiClient;
  readonly baseUrl: string;
  readonly companies: readonly CompanySummary[];
  readonly activeCompany: CompanySummary | null;
  readonly briefing: BriefingResponse | null;
  readonly route: ParsedRoute;
  readonly connectionStatus: ConnectionStatus;
  readonly lastSyncedAt: string | null;
  readonly authNotice: string | null;
  readonly appearance: Appearance;
  readonly material: Material;
  readonly setAppearance: (next: Appearance) => void;
  readonly setMaterial: (next: Material) => void;
  readonly selectCompany: (company: CompanySummary) => void;
  readonly navigateSurface: (surface: SurfaceId) => void;
  readonly refreshAll: () => Promise<void>;
  readonly setAuthNotice: (msg: string | null) => void;
}

const SSE_INITIAL_RETRY_MS = 1_000;
const SSE_MAX_RETRY_MS = 15_000;
const MAX_COMPANY_PAGES = 20;

function deriveConnectionStatus(params: {
  readonly sseStatus: ConnectionStatus;
  readonly companiesError: boolean;
  readonly companiesReady: boolean;
  readonly activeCompanyId: string | null;
  readonly briefingError: boolean;
  readonly briefingReady: boolean;
}): ConnectionStatus {
  if (params.companiesError || params.briefingError || params.sseStatus === "disconnected") {
    return "disconnected";
  }
  if (params.sseStatus === "live") return "live";
  if (params.companiesReady && (params.activeCompanyId === null || params.briefingReady)) {
    return "live";
  }
  return "connecting";
}

async function fetchAllAuthorizedCompanies(
  client: SovereignApiClient,
  signal: AbortSignal,
): Promise<readonly CompanySummary[]> {
  const all: CompanySummary[] = [];
  const seenIds = new Set<string>();
  const seenCursors = new Set<string>();
  let cursor: string | undefined;
  for (let pageIndex = 0; pageIndex < MAX_COMPANY_PAGES; pageIndex += 1) {
    const page = await client.listCompanies(cursor === undefined ? { signal } : { cursor, signal });
    for (const item of page.items) {
      if (!seenIds.has(item.company_id)) {
        seenIds.add(item.company_id);
        all.push(item);
      }
    }
    if (!page.has_more || page.next_cursor === null || seenCursors.has(page.next_cursor)) {
      break;
    }
    seenCursors.add(page.next_cursor);
    cursor = page.next_cursor;
  }
  return all;
}

function waitAbortable(ms: number, signal: AbortSignal): Promise<boolean> {
  if (signal.aborted) return Promise.resolve(false);
  return new Promise<boolean>((resolve) => {
    const onAbort = () => {
      clearTimeout(timer);
      resolve(false);
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve(!signal.aborted);
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

function invalidateCompanyQueries(
  queryClient: QueryClient,
  companyId: string,
  baseUrl: string,
): void {
  void queryClient.invalidateQueries({ queryKey: ["briefing", companyId] });
  void queryClient.invalidateQueries({ queryKey: ["company", companyId] });
  void queryClient.invalidateQueries({ queryKey: ["companies", baseUrl] });
}

interface SseLoopParams {
  readonly client: SovereignApiClient;
  readonly queryClient: QueryClient;
  readonly companyId: string;
  readonly baseUrl: string;
  readonly signal: AbortSignal;
  readonly onLive: () => void;
  readonly onDisconnected: () => void;
  readonly onAuthRevoked: () => void;
}

async function runCompanyEventStreamLoop(params: SseLoopParams): Promise<void> {
  let attempt = 0;
  let authFailed = false;

  const handlers = {
    onConnected: () => {
      if (params.signal.aborted) return;
      attempt = 0;
      params.onLive();
      invalidateCompanyQueries(params.queryClient, params.companyId, params.baseUrl);
    },
    onEvent: () => {
      if (params.signal.aborted) return;
      invalidateCompanyQueries(params.queryClient, params.companyId, params.baseUrl);
    },
    onDisconnect: () => {
      if (!params.signal.aborted) {
        params.onDisconnected();
      }
    },
    onAuthError: () => {
      authFailed = true;
      if (!params.signal.aborted) {
        params.onAuthRevoked();
      }
    },
  };

  while (!params.signal.aborted && !authFailed) {
    try {
      await params.client.openEventStream(params.companyId, handlers, params.signal);
    } catch {
      handlers.onDisconnect();
    }
    if (params.signal.aborted || authFailed) return;
    const delayMs = Math.min(SSE_INITIAL_RETRY_MS * 2 ** attempt, SSE_MAX_RETRY_MS);
    attempt += 1;
    const shouldRetry = await waitAbortable(delayMs, params.signal);
    if (!shouldRetry) return;
  }
}

const NodeContext = createContext<NodeContextValue | null>(null);

export function createSourdoughQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: 0,
        refetchOnWindowFocus: false,
        staleTime: 10_000,
      },
    },
  });
}

function defaultBaseUrl(): string {
  return window.location.origin;
}

const inFlightBootstrapByClient = new WeakMap<SovereignApiClient, Promise<void>>();

interface ProviderProps {
  readonly baseUrl?: string;
  readonly clientOverride?: SovereignApiClient;
  readonly queryClientOverride?: QueryClient;
  readonly children: ReactNode;
}

function NodeStateInner({
  baseUrl,
  client,
  children,
}: {
  readonly baseUrl: string;
  readonly client: SovereignApiClient;
  readonly children: ReactNode;
}) {
  const queryClient = useQueryClient();
  const sseAbortRef = useRef<AbortController | null>(null);
  const [route, setRoute] = useState<ParsedRoute>(() => readCurrentRoute());
  const prevRouteSlugRef = useRef<string | null>(route.slug);
  const [selectedCompanyId, setSelectedCompanyId] = useState<string | null>(null);
  const [sseStatus, setSseStatus] = useState<ConnectionStatus>("connecting");
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);
  const [authNotice, setAuthNotice] = useState<string | null>(null);
  const [appearance, setAppearance] = useState<Appearance>("light");
  const [material, setMaterial] = useState<Material>("neutral");
  const [bootstrapDone, setBootstrapDone] = useState(false);

  // Sync browser back/forward navigation cleanly through router module, isolating cross-company cache
  useEffect(
    () =>
      subscribePopstate((next) => {
        if (prevRouteSlugRef.current !== next.slug) {
          prevRouteSlugRef.current = next.slug;
          sseAbortRef.current?.abort();
          sseAbortRef.current = null;
          void queryClient.cancelQueries();
          queryClient.clear();
          setLastSyncedAt(null);
          setAuthNotice(null);
          setSseStatus("connecting");
          setSelectedCompanyId(null);
        }
        setRoute(next);
      }),
    [queryClient],
  );

  // Consume single-use loopback #bootstrap-token fragment once on startup (StrictMode-safe)
  useEffect(() => {
    let active = true;
    const token = consumeBootstrapTokenFromFragment();
    let pending = inFlightBootstrapByClient.get(client);
    if (token && !pending) {
      pending = client.redeemBootstrapToken(token).finally(() => {
        if (inFlightBootstrapByClient.get(client) === pending) {
          inFlightBootstrapByClient.delete(client);
        }
      });
      inFlightBootstrapByClient.set(client, pending);
    }
    if (!pending) {
      setBootstrapDone(true);
      return;
    }
    void pending
      .then(() => {
        if (!active) return;
        setAuthNotice(null);
        setBootstrapDone(true);
        void queryClient.invalidateQueries({ queryKey: ["companies", baseUrl] });
      })
      .catch((err: unknown) => {
        if (!active) return;
        const msg = err instanceof Error ? err.message : "Bootstrap pairing failed.";
        setAuthNotice(msg);
        setBootstrapDone(true);
      });
    return () => {
      active = false;
    };
  }, [client, queryClient, baseUrl]);

  const companiesQuery = useQuery({
    queryKey: ["companies", baseUrl],
    enabled: bootstrapDone,
    queryFn: async ({ signal }) => {
      try {
        const items = await fetchAllAuthorizedCompanies(client, signal);
        setLastSyncedAt(new Date().toISOString());
        return items;
      } catch (err: unknown) {
        if (err instanceof SovereignApiError && (err.status === 401 || err.status === 403)) {
          setAuthNotice(
            "Device key is not paired to this node yet. Run `sourdough open` or create a local company.",
          );
          return [];
        }
        throw err;
      }
    },
  });

  const companies = companiesQuery.data ?? [];
  const activeCompany = useMemo(() => {
    if (route.slug !== null) {
      return companies.find((c) => c.slug === route.slug) ?? null;
    }
    if (selectedCompanyId !== null) {
      const match = companies.find((c) => c.company_id === selectedCompanyId);
      if (match) return match;
    }
    return companies[0] ?? null;
  }, [companies, route.slug, selectedCompanyId]);

  const activeCompanyId = activeCompany?.company_id ?? null;

  const briefingQuery = useQuery({
    queryKey: ["briefing", activeCompanyId],
    enabled: activeCompanyId !== null,
    queryFn: async ({ signal }) => {
      if (activeCompanyId === null) throw new Error("No active company");
      try {
        const res = await client.getBriefing(activeCompanyId, signal);
        setLastSyncedAt(res.as_of || new Date().toISOString());
        return res;
      } catch (err: unknown) {
        if (err instanceof SovereignApiError && (err.status === 401 || err.status === 403)) {
          queryClient.clear();
          setSelectedCompanyId(null);
          setAuthNotice("Device authorization revoked or expired.");
        }
        throw err;
      }
    },
  });

  const connectionStatus = deriveConnectionStatus({
    sseStatus,
    companiesError: companiesQuery.isError,
    companiesReady: companiesQuery.isSuccess,
    activeCompanyId,
    briefingError: briefingQuery.isError,
    briefingReady: briefingQuery.isSuccess,
  });

  // Live signed fetch() SSE stream with abort-aware bounded-backoff reconnect & fresh signatures
  useEffect(() => {
    if (activeCompanyId === null) {
      setSseStatus("connecting");
      return;
    }
    const controller = new AbortController();
    sseAbortRef.current = controller;
    setSseStatus("connecting");
    void runCompanyEventStreamLoop({
      client,
      queryClient,
      companyId: activeCompanyId,
      baseUrl,
      signal: controller.signal,
      onLive: () => setSseStatus("live"),
      onDisconnected: () => setSseStatus("disconnected"),
      onAuthRevoked: () => {
        setSseStatus("disconnected");
        queryClient.clear();
        setSelectedCompanyId(null);
        setAuthNotice("Device authorization revoked or expired.");
      },
    });
    return () => {
      controller.abort();
      if (sseAbortRef.current === controller) {
        sseAbortRef.current = null;
      }
    };
  }, [activeCompanyId, baseUrl, client, queryClient]);

  // Zero-grace synchronous cache purge + SSE abort on company switch (experience.md §2.3)
  const selectCompany = useCallback(
    (company: CompanySummary) => {
      sseAbortRef.current?.abort();
      sseAbortRef.current = null;
      void queryClient.cancelQueries();
      queryClient.clear();
      setLastSyncedAt(null);
      setAuthNotice(null);
      setSseStatus("connecting");
      setSelectedCompanyId(company.company_id);
      prevRouteSlugRef.current = company.slug;
      navigateToRoute(company.slug, "briefing");
      setRoute({ slug: company.slug, surface: "briefing" });
    },
    [queryClient],
  );

  const navigateSurface = useCallback(
    (surface: SurfaceId) => {
      const slug = activeCompany?.slug ?? route.slug;
      if (slug) {
        navigateToRoute(slug, surface);
        setRoute({ slug, surface });
      }
    },
    [activeCompany?.slug, route.slug],
  );

  const refreshAll = useCallback(async () => {
    await queryClient.invalidateQueries();
  }, [queryClient]);

  const value = useMemo<NodeContextValue>(
    () => ({
      client,
      baseUrl,
      companies,
      activeCompany,
      briefing: briefingQuery.data ?? null,
      route,
      connectionStatus,
      lastSyncedAt,
      authNotice,
      appearance,
      material,
      setAppearance,
      setMaterial,
      selectCompany,
      navigateSurface,
      refreshAll,
      setAuthNotice,
    }),
    [
      client,
      baseUrl,
      companies,
      activeCompany,
      briefingQuery.data,
      route,
      connectionStatus,
      lastSyncedAt,
      authNotice,
      appearance,
      material,
      selectCompany,
      navigateSurface,
      refreshAll,
    ],
  );

  return <NodeContext.Provider value={value}>{children}</NodeContext.Provider>;
}

export function SovereignNodeProvider({
  baseUrl,
  clientOverride,
  queryClientOverride,
  children,
}: ProviderProps) {
  const resolvedUrl = baseUrl ?? defaultBaseUrl();
  const [queryClient] = useState<QueryClient>(
    () => queryClientOverride ?? createSourdoughQueryClient(),
  );
  const client = useMemo(
    () => clientOverride ?? new SovereignApiClient({ baseUrl: resolvedUrl }),
    [clientOverride, resolvedUrl],
  );
  return (
    <QueryClientProvider client={queryClient}>
      <NodeStateInner baseUrl={resolvedUrl} client={client}>
        {children}
      </NodeStateInner>
    </QueryClientProvider>
  );
}

export function useSovereignNode(): NodeContextValue {
  const ctx = useContext(NodeContext);
  if (ctx === null) {
    throw new Error("useSovereignNode must be called within SovereignNodeProvider.");
  }
  return ctx;
}
