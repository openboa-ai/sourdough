import {
  Badge,
  Button,
  Dialog,
  Heading,
  Icon,
  IconButton,
  Inline,
  Notice,
  ProjectMark,
  Select,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarHeader,
  SidebarItem,
  SidebarLayout,
  SidebarTrigger,
  Stack,
  Status,
  Text,
  TextField,
  Yogurt,
} from "@openboa/yogurt";
import { HonestRealityTray } from "@openboa/yogurt/agent-kit";
import { type ReactNode, useState } from "react";
import type { CompanySummary, PresenceState } from "../api/types";
import type { SurfaceId } from "../router/routes";
import { formatUtcShort, presenceLabel, presenceTone } from "../state/format";
import { useSovereignNode } from "../state/nodeStore";

const SURFACE_META: readonly {
  readonly id: SurfaceId;
  readonly label: string;
  readonly icon: "inbox" | "shield" | "workflow" | "ledger" | "settings";
}[] = [
  { id: "briefing", label: "Briefing", icon: "inbox" },
  { id: "company", label: "Company", icon: "shield" },
  { id: "work", label: "Work", icon: "workflow" },
  { id: "audit", label: "Audit", icon: "ledger" },
  { id: "settings", label: "Settings", icon: "settings" },
];

function ShellBanners({
  isDisconnected,
  lastSyncedAt,
  authNotice,
  shellError,
  recoveryKeyBanner,
  onRetryConnection,
  onClearError,
  onClearRecovery,
}: {
  readonly isDisconnected: boolean;
  readonly lastSyncedAt: string | null;
  readonly authNotice: string | null;
  readonly shellError: string | null;
  readonly recoveryKeyBanner: string | null;
  readonly onRetryConnection: () => void;
  readonly onClearError: () => void;
  readonly onClearRecovery: () => void;
}) {
  return (
    <>
      {isDisconnected ? (
        <HonestRealityTray
          title="Disconnected from Sovereign Node"
          reason={`Showing cached state as of ${formatUtcShort(lastSyncedAt)}. Execution-advancing controls are locked until live connection recovers.`}
          elapsedLabel="offline"
          tone="stale"
          retryLabel="Reconnect"
          onRetry={onRetryConnection}
        />
      ) : null}

      {authNotice ? (
        <Notice title="Device Pairing Notice" tone="warning">
          {authNotice}
        </Notice>
      ) : null}

      {shellError ? (
        <Notice
          title="Action Rejected"
          tone="danger"
          action={
            <Button emphasis="quiet" size="compact" onClick={onClearError}>
              Dismiss
            </Button>
          }
        >
          {shellError}
        </Notice>
      ) : null}

      {recoveryKeyBanner ? (
        <Notice
          title="Save Your One-Time Offline Owner Recovery Key"
          tone="warning"
          action={
            <Button emphasis="soft" size="compact" onClick={onClearRecovery}>
              Saved Offline
            </Button>
          }
        >
          <Text as="code" variant="meta" mono>
            {recoveryKeyBanner}
          </Text>
        </Notice>
      ) : null}
    </>
  );
}

function CreateCompanyModal({
  open,
  onOpenChange,
  onCreate,
}: {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly onCreate: (slug: string, name: string) => Promise<void>;
}) {
  const [slug, setSlug] = useState("");
  const [name, setName] = useState("");

  const submit = async () => {
    if (!slug.trim() || !name.trim()) return;
    await onCreate(slug.trim(), name.trim());
    setSlug("");
    setName("");
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Create Sovereign Company"
      description="Creates an isolated SQLite WAL database, bare Git repository, and cryptographic node identity."
    >
      <Stack gap={12}>
        <TextField
          label="Company name"
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="Acme Ops"
        />
        <TextField
          label="Slug"
          help="Lowercase letters, digits, and hyphens."
          value={slug}
          onChange={(e) => setSlug(e.target.value)}
          placeholder="acme-ops"
        />
        <Inline justify="end" gap={8}>
          <Button emphasis="quiet" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button emphasis="filled" tone="brand" onClick={() => void submit()}>
            Create Company
          </Button>
        </Inline>
      </Stack>
    </Dialog>
  );
}

function TopBar({
  activeCompany,
  livePresence,
  isPaused,
  isDisconnected,
  pauseBusy,
  onTogglePause,
}: {
  readonly activeCompany: CompanySummary | null;
  readonly livePresence: PresenceState;
  readonly isPaused: boolean;
  readonly isDisconnected: boolean;
  readonly pauseBusy: boolean;
  readonly onTogglePause: () => void;
}) {
  return (
    <header className="sd-topbar">
      <Inline gap={12} align="center">
        <SidebarTrigger label="Toggle navigation" />
        <Heading level={2}>{activeCompany?.name ?? "Sourdough Sovereign Node"}</Heading>
        {activeCompany ? (
          <Status tone={presenceTone(livePresence)} pulse={livePresence === "working"}>
            {presenceLabel(livePresence)}
          </Status>
        ) : null}
        {isPaused ? <Badge tone="danger">Paused</Badge> : null}
      </Inline>

      <Inline gap={8} align="center">
        {activeCompany ? (
          <Button
            emphasis={isPaused ? "filled" : "soft"}
            tone={isPaused ? "brand" : "danger"}
            size="compact"
            disabled={isDisconnected}
            pending={pauseBusy}
            onClick={onTogglePause}
          >
            {isPaused ? "Resume Company" : "Pause Company"}
          </Button>
        ) : null}
      </Inline>
    </header>
  );
}

export function SovereignShell({ children }: { readonly children: ReactNode }) {
  const {
    client,
    companies,
    activeCompany,
    briefing,
    route,
    connectionStatus,
    lastSyncedAt,
    authNotice,
    appearance,
    material,
    setAppearance,
    selectCompany,
    navigateSurface,
    refreshAll,
  } = useSovereignNode();

  const [createOpen, setCreateOpen] = useState(false);
  const [recoveryKeyBanner, setRecoveryKeyBanner] = useState<string | null>(null);
  const [shellErrorState, setShellErrorState] = useState<{
    readonly companyId: string | null;
    readonly message: string;
  } | null>(null);
  const [pauseBusy, setPauseBusy] = useState(false);

  const activeCompanyId = activeCompany?.company_id ?? null;
  const shellError =
    shellErrorState !== null && shellErrorState.companyId === activeCompanyId
      ? shellErrorState.message
      : null;
  const setShellError = (message: string | null) => {
    setShellErrorState(message === null ? null : { companyId: activeCompanyId, message });
  };

  const livePresence = briefing?.presence ?? activeCompany?.presence ?? "quiet";
  const queueCount = briefing?.sovereign_queue.length ?? 0;
  const isPaused = activeCompany?.paused ?? false;
  const isDisconnected = connectionStatus === "disconnected";

  const handleTogglePause = async () => {
    if (!activeCompany) return;
    setPauseBusy(true);
    setShellError(null);
    try {
      if (isPaused) {
        await client.resumeCompany(activeCompany.company_id, "Founder resumed from header");
      } else {
        await client.pauseCompany(activeCompany.company_id, "Founder instant pause");
      }
      await refreshAll();
    } catch (err: unknown) {
      setShellError(err instanceof Error ? err.message : "Pause/resume failed.");
    } finally {
      setPauseBusy(false);
    }
  };

  const handleCreateCompany = async (slug: string, name: string) => {
    setShellError(null);
    try {
      const created = await client.createCompany({ slug, name, ownerDisplayName: "Founder" });
      setRecoveryKeyBanner(created.ownerRecoveryPrivateKey);
      setCreateOpen(false);
      await refreshAll();
      selectCompany(created.company);
    } catch (err: unknown) {
      setShellError(err instanceof Error ? err.message : "Company creation failed.");
    }
  };

  const companyOptions = companies.map((c) => ({
    id: c.company_id,
    label: `${c.name} (${c.slug})`,
  }));

  const navigation = (
    <>
      <SidebarHeader>
        <Stack gap={10}>
          <Inline justify="between" align="center">
            <Inline gap={8} align="center">
              <ProjectMark project="sourdough" size={18} label="Sourdough" />
              <Text variant="label">Sourdough</Text>
            </Inline>
            <Button emphasis="quiet" size="compact" onClick={() => setCreateOpen(true)}>
              New
            </Button>
          </Inline>
          {companyOptions.length > 0 ? (
            <Select
              label="Active company"
              hiddenLabel
              size="compact"
              options={companyOptions}
              value={activeCompany?.company_id ?? ""}
              onValueChange={(id) => {
                const target = companies.find((c) => c.company_id === id);
                if (target) selectCompany(target);
              }}
            />
          ) : (
            <Text variant="meta">No company mounted</Text>
          )}
        </Stack>
      </SidebarHeader>

      <SidebarContent label="Primary surfaces">
        <SidebarGroup label="Surfaces">
          {SURFACE_META.map((item) => (
            <SidebarItem
              key={item.id}
              label={item.label}
              icon={<Icon name={item.icon} size={16} />}
              active={route.surface === item.id}
              badge={item.id === "briefing" && queueCount > 0 ? String(queueCount) : undefined}
              onSelect={() => navigateSurface(item.id)}
            />
          ))}
        </SidebarGroup>
      </SidebarContent>

      <SidebarFooter>
        <Inline justify="between" align="center">
          <Text variant="meta" mono>
            {activeCompany ? activeCompany.node_id.slice(0, 12) : "local-node"}
          </Text>
          <IconButton
            icon={appearance === "dark" ? "sun" : "moon"}
            label={appearance === "dark" ? "Switch to light mode" : "Switch to dark mode"}
            emphasis="quiet"
            size="compact"
            onClick={() => setAppearance(appearance === "dark" ? "light" : "dark")}
          />
        </Inline>
      </SidebarFooter>
    </>
  );

  return (
    <Yogurt appearance={appearance} material={material} className="sd-root">
      <SidebarLayout label="Sourdough navigation" navigation={navigation} variant="inset">
        <div className="sd-main-column">
          <TopBar
            activeCompany={activeCompany}
            livePresence={livePresence}
            isPaused={isPaused}
            isDisconnected={isDisconnected}
            pauseBusy={pauseBusy}
            onTogglePause={() => void handleTogglePause()}
          />
          <main className="sd-content">
            <Stack gap={16}>
              <ShellBanners
                isDisconnected={isDisconnected}
                lastSyncedAt={lastSyncedAt}
                authNotice={authNotice}
                shellError={shellError}
                recoveryKeyBanner={recoveryKeyBanner}
                onRetryConnection={() => void refreshAll()}
                onClearError={() => setShellError(null)}
                onClearRecovery={() => setRecoveryKeyBanner(null)}
              />
              {children}
            </Stack>
          </main>
        </div>
      </SidebarLayout>

      <CreateCompanyModal
        open={createOpen}
        onOpenChange={setCreateOpen}
        onCreate={handleCreateCompany}
      />
    </Yogurt>
  );
}
