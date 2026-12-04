import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  Button,
  Command,
  Dialog,
  Divider,
  Icon,
  Inline,
  Notice,
  Popover,
  ProjectMark,
  SidebarContent,
  SidebarGroup,
  SidebarItem,
  SidebarLayout,
  SidebarTrigger,
  Stack,
  Text,
  ToastStack,
  type IconName,
} from "@openboa/yogurt";
import { IconButton } from "@openboa/yogurt/icon-button";
import type { WorkspaceId } from "../api/types";
import { useCompany } from "../state/companyStore";
import {
  activeAgentsOnly,
  formatMinorAmount,
  formatRelativeMs,
  isBoardEscalatedWork,
  isDesktopWebView,
} from "../state/format";
import { ConnectAppSheet } from "./ConnectAppSheet";
import { ConsequenceConfirmDialog } from "./ConsequenceConfirmDialog";
import { DirectCeoSheet } from "./DirectCeoSheet";
import { EmployeeDeskSheet } from "./EmployeeDeskSheet";

const VIEW_LABELS: Record<WorkspaceId, string> = {
  company: "Company",
  briefings: "Briefings",
  work: "Work",
  app: "App",
  finance: "Finance",
  repository: "Repository",
  system: "System",
};

interface AppShellProps {
  children: ReactNode;
  topbarAction?: ReactNode;
  fillHeight?: boolean;
}

export function AppShell({ children, topbarAction, fillHeight = false }: AppShellProps) {
  const {
    baseUrl,
    sseState,
    lastSyncedAt,
    appearance,
    workspace,
    activeAppView,
    client,
    data,
    toasts,
    setWorkspace,
    openAppView,
    openDirectCeo,
    openConnectApp,
    openEmployeeDesk,
    toggleAppearance,
    disconnect,
    refreshAll,
    pushToast,
    dismissToast,
  } = useCompany();

  const [paletteOpen, setPaletteOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [statusPopoverOpen, setStatusPopoverOpen] = useState(false);
  const [pauseDialogOpen, setPauseDialogOpen] = useState(false);

  const isDesktop = useMemo(() => isDesktopWebView(), []);
  const isPaused = (data.status?.active_pauses ?? []).includes("company:all");
  const isReconnecting = sseState === "connecting" || sseState === "reconnecting";
  const isOffline = sseState === "reconnecting" || sseState === "disconnected";
  const isLoopbackTarget = useMemo(
    () => /^https?:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?(?:\/|$)/i.test(baseUrl),
    [baseUrl],
  );
  const activeAgents = useMemo(() => activeAgentsOnly(data.agents), [data.agents]);
  const pendingReviewCount = useMemo(
    () => data.workItems.filter((w) => isBoardEscalatedWork(w, data.agents)).length,
    [data.workItems, data.agents],
  );
  const unknownOutboxCount = data.outbox.filter((o) => o.state === "outcome_unknown").length;
  const decisionCount = pendingReviewCount + unknownOutboxCount;
  const activeWorkCount = data.workItems.filter(
    (w) =>
      w.status === "open" ||
      w.status === "in_progress" ||
      w.status === "blocked" ||
      w.status === "in_review",
  ).length;

  const operatingCash = useMemo(() => {
    const cashAcct = data.accounts.find((a) => a.code.startsWith("asset:cash"));
    if (!cashAcct) return null;
    const netMinor = cashAcct.posted_debit_minor - cashAcct.posted_credit_minor;
    return formatMinorAmount(netMinor, cashAcct.currency, cashAcct.minor_exponent);
  }, [data.accounts]);

  const apiSpendLabel = useMemo(() => {
    const minor = data.usageSummary?.total_api_cost_minor ?? 0;
    return formatMinorAmount(minor, "USD", 6);
  }, [data.usageSummary]);

  const appViewEntries = useMemo(() => {
    const entries: Array<{
      connectorName: string;
      viewId: string;
      title: string;
      environment: "sandbox" | "test" | "live";
      hasUnknown: boolean;
    }> = [];
    for (const conn of data.connectors) {
      const hasUnknown = data.outbox.some(
        (o) => o.connector_id === conn.connector_id && o.state === "outcome_unknown",
      );
      if (conn.views.length > 0) {
        for (const v of conn.views) {
          entries.push({
            connectorName: conn.name,
            viewId: v.view_id,
            title: conn.views.length === 1 ? conn.name : `${conn.name} · ${v.title}`,
            environment: conn.environment,
            hasUnknown,
          });
        }
      } else {
        entries.push({
          connectorName: conn.name,
          viewId: "__summary__",
          title: conn.name,
          environment: conn.environment,
          hasUnknown,
        });
      }
    }
    return entries;
  }, [data.connectors, data.outbox]);

  // Global keyboard shortcuts (Cmd+K, ?, Esc) — safely suppressed inside text inputs
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((prev) => !prev);
        return;
      }
      const target = e.target as HTMLElement | null;
      const isEditing =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);
      if (!isEditing && e.key === "?" && !e.metaKey && !e.ctrlKey) {
        e.preventDefault();
        setShortcutsOpen((prev) => !prev);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const handleTogglePauseConfirmed = async () => {
    if (!client) return;
    try {
      if (isPaused) {
        await client.resumePause("company:all");
        pushToast("Company resumed — autonomous employees are active.");
      } else {
        await client.engagePause("company:all", "Board Chairman paused operations");
        pushToast("Company paused — all autonomous Shifts halted.");
      }
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Could not update company state.");
    }
  };

  const commandItems = useMemo(() => {
    const base = [
      { id: "direct-ceo", label: "Direct Executive Lead", hint: "Issue a goal or priority shift", icon: "send" as IconName },
      { id: "connect-app", label: "Connect external app", hint: "Attach a service with live views", icon: "plus" as IconName },
      { id: "pause-toggle", label: isPaused ? "Resume company operations" : "Pause company operations", hint: "Global safety control", icon: "sliders" as IconName },
      { id: "nav:company", label: "Company", hint: "Living organization & executive feed", icon: "home" as IconName },
      { id: "nav:briefings", label: "Briefings", hint: "Executive reports, decisions & channels", icon: "chat" as IconName },
      { id: "nav:work", label: "Work", hint: "Initiatives, approvals & routines", icon: "workflow" as IconName },
      { id: "nav:finance", label: "Finance", hint: "Cash, ledger & AI spend", icon: "chart" as IconName },
      { id: "nav:repository", label: "Repository", hint: "Company files, diffs & restore", icon: "folder" as IconName },
      { id: "nav:system", label: "System", hint: "Settings, connected apps & audit log", icon: "sliders" as IconName },
      { id: "theme", label: `Switch to ${appearance === "light" ? "dark" : "light"} mode`, hint: "Appearance", icon: (appearance === "light" ? "moon" : "sun") as IconName },
    ];
    const empItems = data.agents.map((ag) => ({
      id: `agent:${ag.agent_id}`,
      label: ag.display_name,
      hint: "Employee desk",
      icon: "person" as IconName,
    }));
    const appItems = appViewEntries.map((entry) => ({
      id: `app:${entry.connectorName}:${entry.viewId}`,
      label: entry.title,
      hint: `${entry.environment} app`,
      icon: "puzzle" as IconName,
    }));
    return [...base, ...empItems, ...appItems];
  }, [appearance, isPaused, data.agents, appViewEntries]);

  const handleCommandSelect = (id: string) => {
    setPaletteOpen(false);
    if (id === "direct-ceo") {
      openDirectCeo();
    } else if (id === "connect-app") {
      openConnectApp();
    } else if (id === "pause-toggle") {
      setPauseDialogOpen(true);
    } else if (id === "theme") {
      toggleAppearance();
    } else if (id.startsWith("nav:")) {
      setWorkspace(id.slice(4) as WorkspaceId);
    } else if (id.startsWith("agent:")) {
      openEmployeeDesk(id.slice(6));
    } else if (id.startsWith("app:")) {
      const [, connectorName, viewId] = id.split(":");
      if (connectorName && viewId) openAppView(connectorName, viewId);
    }
  };

  const liveDotState = isPaused
    ? "danger"
    : sseState === "live"
      ? "live"
      : isReconnecting
        ? "warning"
        : "muted";
  const liveLabel = isPaused
    ? "Paused"
    : sseState === "live"
      ? "Live"
      : isReconnecting
        ? "Reconnecting"
        : "Offline";

  const activeTitle =
    workspace === "app" && activeAppView
      ? appViewEntries.find(
          (e) =>
            e.connectorName === activeAppView.connectorName && e.viewId === activeAppView.viewId,
        )?.title ?? activeAppView.connectorName
      : VIEW_LABELS[workspace];

  const primaryNav: Array<{ id: WorkspaceId; label: string; icon: IconName; count?: number }> = [
    { id: "company", label: "Company", icon: "home", count: decisionCount || undefined },
    { id: "briefings", label: "Briefings", icon: "chat", count: pendingReviewCount || undefined },
    { id: "work", label: "Work", icon: "workflow", count: activeWorkCount || undefined },
  ];

  const recordNav: Array<{ id: WorkspaceId; label: string; icon: IconName }> = [
    { id: "finance", label: "Finance", icon: "chart" },
    { id: "repository", label: "Repository", icon: "folder" },
  ];

  const navigation = (
    <>
      <div className="sd-rail-head">
        {!isDesktop && (
          <span className="sd-brand-row">
            <ProjectMark project="sourdough" size={22} label="" />
            <Text className="sd-brand-name">{data.status?.instance_id || "Sourdough"}</Text>
          </span>
        )}
        <IconButton
          icon="search"
          size="compact"
          emphasis="quiet"
          label="Open command palette"
          onClick={() => setPaletteOpen(true)}
        />
      </div>

      {isDesktop && (
        <div className="sd-rail-company-band">
          <span className="sd-brand-row">
            <ProjectMark project="sourdough" size={22} label="" />
            <Text className="sd-brand-name">{data.status?.instance_id || "Sourdough"}</Text>
          </span>
        </div>
      )}

      <div className="sd-rail-body">
        <SidebarContent label="Workspace navigation">
          <SidebarGroup label="Company">
            {primaryNav.map((item) => (
              <SidebarItem
                key={item.id}
                label={item.label}
                icon={<Icon name={item.icon} />}
                active={workspace === item.id}
                badge={
                  item.count ? (
                    <span className="sd-nav-count" aria-label={`${item.count} pending`}>
                      {item.count}
                    </span>
                  ) : undefined
                }
                onSelect={() => setWorkspace(item.id)}
              />
            ))}
          </SidebarGroup>

          <SidebarGroup label="Apps">
            {appViewEntries.map((entry) => {
              const isCurrent =
                workspace === "app" &&
                activeAppView?.connectorName === entry.connectorName &&
                activeAppView?.viewId === entry.viewId;
              return (
                <SidebarItem
                  key={`${entry.connectorName}:${entry.viewId}`}
                  label={entry.title}
                  icon={<Icon name="puzzle" />}
                  active={isCurrent}
                  badge={
                    <Inline gap={4} align="center" wrap={false}>
                      {entry.hasUnknown && (
                        <span
                          className="sd-env-dot"
                          data-env="test"
                          aria-label="Needs status reconciliation"
                          title="Unresolved external action needs reconciliation"
                        />
                      )}
                      <span
                        className="sd-env-dot"
                        data-env={entry.environment}
                        aria-label={entry.environment}
                      />
                    </Inline>
                  }
                  onSelect={() => openAppView(entry.connectorName, entry.viewId)}
                />
              );
            })}
            <SidebarItem
              label="Connect app"
              icon={<Icon name="plus" />}
              active={false}
              onSelect={openConnectApp}
            />
          </SidebarGroup>

          <SidebarGroup label="Records">
            {recordNav.map((item) => (
              <SidebarItem
                key={item.id}
                label={item.label}
                icon={<Icon name={item.icon} />}
                active={workspace === item.id}
                onSelect={() => setWorkspace(item.id)}
              />
            ))}
          </SidebarGroup>
        </SidebarContent>
      </div>

      <div className="sd-rail-foot">
        <Popover
          label="Connection and system menu"
          side="top"
          align="start"
          open={statusPopoverOpen}
          onOpenChange={setStatusPopoverOpen}
          trigger={
            <Button size="compact" emphasis="quiet">
              <span className="sd-live-trigger">
                <span className="sd-live-dot" data-state={liveDotState} aria-hidden="true" />
                <span>{liveLabel}</span>
              </span>
            </Button>
          }
        >
          <div className="sd-popover-body">
            <Stack gap={12}>
              <Stack gap={2}>
                <Text className="sd-label">{data.status?.instance_id || "Sourdough"}</Text>
                <Text variant="help" className="sd-tabular">
                  {baseUrl} · Synced {formatRelativeMs(lastSyncedAt)}
                </Text>
              </Stack>
              <Divider />
              <Stack gap={6}>
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() => {
                    setStatusPopoverOpen(false);
                    setWorkspace("system");
                  }}
                >
                  System settings &amp; audit
                </Button>
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() => {
                    setStatusPopoverOpen(false);
                    void refreshAll();
                  }}
                >
                  Sync now
                </Button>
                <Button
                  size="compact"
                  emphasis="quiet"
                  onClick={() => {
                    setStatusPopoverOpen(false);
                    setShortcutsOpen(true);
                  }}
                >
                  Keyboard shortcuts (?)
                </Button>
                <Button
                  size="compact"
                  emphasis="quiet"
                  tone="danger"
                  onClick={() => {
                    setStatusPopoverOpen(false);
                    disconnect();
                  }}
                >
                  Switch server
                </Button>
              </Stack>
            </Stack>
          </div>
        </Popover>

        <Inline gap={4} align="center" wrap={false}>
          <Button
            size="compact"
            emphasis={isPaused ? "filled" : "quiet"}
            tone={isPaused ? "brand" : "danger"}
            disabled={isOffline}
            onClick={() => setPauseDialogOpen(true)}
          >
            {isPaused ? "Resume" : "Pause"}
          </Button>
          <IconButton
            icon={appearance === "light" ? "moon" : "sun"}
            size="compact"
            emphasis="quiet"
            label={`Switch to ${appearance === "light" ? "dark" : "light"} mode`}
            onClick={toggleAppearance}
          />
        </Inline>
      </div>
    </>
  );

  return (
    <div className="sd-root" data-desktop={isDesktop ? "true" : "false"}>
      <SidebarLayout
        label="Sourdough navigation"
        width="15.5rem"
        compactAt={860}
        variant="flat"
        collapse="hide"
        navigation={navigation}
      >
        <div className="sd-main-column">
          <header className="sd-topbar">
            <div className="sd-topbar-left">
              <span className="sd-sidebar-trigger-slot">
                <SidebarTrigger label="Toggle sidebar" />
              </span>
              <Text className="sd-topbar-title">{activeTitle}</Text>
              <span className="sd-verdict-strip" aria-label="Company verdict summary">
                <span className="sd-verdict-sep" aria-hidden="true">·</span>
                <Text variant="help">
                  {activeAgents.length} employee{activeAgents.length === 1 ? "" : "s"}
                </Text>
                {decisionCount > 0 && (
                  <>
                    <span className="sd-verdict-sep" aria-hidden="true">·</span>
                    <Button
                      size="compact"
                      emphasis="quiet"
                      onClick={() => setWorkspace("briefings")}
                    >
                      {decisionCount} awaiting approval
                    </Button>
                  </>
                )}
                {operatingCash && (
                  <>
                    <span className="sd-verdict-sep" aria-hidden="true">·</span>
                    <Button
                      size="compact"
                      emphasis="quiet"
                      onClick={() => setWorkspace("finance")}
                    >
                      {operatingCash}
                    </Button>
                  </>
                )}
                <span className="sd-verdict-sep" aria-hidden="true">·</span>
                <Text variant="help">AI {apiSpendLabel}</Text>
              </span>
            </div>

            <div className="sd-topbar-right">
              {topbarAction ?? (
                <Button
                  size="compact"
                  emphasis="filled"
                  tone="brand"
                  disabled={isOffline}
                  onClick={() => openDirectCeo()}
                >
                  Direct CEO
                </Button>
              )}
            </div>
          </header>

          {(isPaused || isReconnecting || isOffline) && (
            <div className="sd-banner-slot">
              {isPaused ? (
                <Notice
                  tone="danger"
                  title="Company operations are paused"
                  action={
                    <Button
                      size="compact"
                      emphasis="filled"
                      tone="brand"
                      disabled={isOffline}
                      onClick={() => setPauseDialogOpen(true)}
                    >
                      Resume company
                    </Button>
                  }
                >
                  All autonomous employee Shifts and scheduled routines are safely halted until you resume.
                </Notice>
              ) : (
                <Notice
                  tone="warning"
                  title={
                    isLoopbackTarget
                      ? "Reconnecting to local company server"
                      : "Reconnecting to remote company server"
                  }
                >
                  {isLoopbackTarget
                    ? `Local daemon at ${baseUrl} appears stopped or restarting. Showing verified data from ${formatRelativeMs(lastSyncedAt)}; mutating controls are paused until live connection resumes.`
                    : `Network connection to ${baseUrl} interrupted. Showing verified data from ${formatRelativeMs(lastSyncedAt)}; mutating controls are paused until live connection resumes.`}
                </Notice>
              )}
            </div>
          )}

          <main className="sd-stage" data-fill={fillHeight ? "true" : "false"}>
            {children}
          </main>
        </div>
      </SidebarLayout>

      <Dialog
        open={paletteOpen}
        onOpenChange={setPaletteOpen}
        title="Command palette"
        description="Jump to any employee, briefing, app view, or governance action."
      >
        <Command
          presentation="inline"
          label="Command palette"
          items={commandItems}
          onSelect={handleCommandSelect}
        />
      </Dialog>

      <Dialog
        open={shortcutsOpen}
        onOpenChange={setShortcutsOpen}
        title="Keyboard shortcuts"
        description="Navigate Sourdough cleanly without lifting your hands."
      >
        <dl className="sd-impact-dl">
          <dt>⌘K / Ctrl+K</dt>
          <dd>Open Command Palette</dd>
          <dt>j / k</dt>
          <dd>Move across briefings and decisions</dd>
          <dt>Esc</dt>
          <dd>Close active sheet or dialog</dd>
          <dt>?</dt>
          <dd>Show this keyboard guide</dd>
        </dl>
      </Dialog>

      <ConsequenceConfirmDialog
        open={pauseDialogOpen}
        onOpenChange={setPauseDialogOpen}
        title={isPaused ? "Resume company operations?" : "Pause all autonomous operations?"}
        whatChanges={
          isPaused
            ? "Autonomous employees resume scheduled routines and queued work immediately."
            : "Halts active Shifts, prevents new autonomous runs, and holds outbound actions immediately."
        }
        whatStaysUntouched="Published /repo history, financial ledger entries, and Board read-only access remain completely intact."
        confirmLabel={isPaused ? "Resume company" : "Pause company"}
        tone={isPaused ? "brand" : "danger"}
        onConfirm={handleTogglePauseConfirmed}
      />

      <DirectCeoSheet />
      <ConnectAppSheet />
      <EmployeeDeskSheet />

      {toasts.length > 0 && (
        <div className="sd-toast-host">
          <ToastStack
            items={toasts.map((t) => ({ id: t.id, message: t.message }))}
            onDismiss={dismissToast}
          />
        </div>
      )}
    </div>
  );
}
