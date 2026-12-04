import { useState, type ReactNode } from "react";
import { ToastStack, type IconName } from "@openboa/yogurt";
import { Badge } from "@openboa/yogurt/badge";
import { Button } from "@openboa/yogurt/button";
import { Dialog } from "@openboa/yogurt/dialog";
import { Icon } from "@openboa/yogurt/icon";
import { IconButton } from "@openboa/yogurt/icon-button";
import { Inline } from "@openboa/yogurt/inline";
import { CommandButton } from "@openboa/yogurt/motion-command-button";
import { ProjectMark } from "@openboa/yogurt/project-mark";
import {
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarHeader,
  SidebarItem,
  SidebarLayout,
  SidebarTrigger,
} from "@openboa/yogurt/sidebar-layout";
import { Stack } from "@openboa/yogurt/stack";
import { Text } from "@openboa/yogurt/text";
import { TextField } from "@openboa/yogurt/text-field";
import type { WorkspaceId } from "../api/types";
import { useCompany } from "../state/companyStore";

interface NavSpec {
  id: WorkspaceId;
  label: string;
  icon: IconName;
  description: string;
}

const NAV_ITEMS: readonly NavSpec[] = [
  { id: "overview", label: "Overview", icon: "home", description: "Executive Desk & escalations" },
  { id: "channels", label: "Channels", icon: "chat", description: "Autonomous team threads" },
  { id: "work", label: "Work", icon: "workflow", description: "Task board & reviews" },
  { id: "team", label: "Team & Repo", icon: "folder", description: "Employees, shifts & /repo" },
  { id: "finance", label: "Finance", icon: "chart", description: "General Ledger & usage" },
  {
    id: "connectors",
    label: "Connectors & Settings",
    icon: "sliders",
    description: "Integrations, config & audit",
  },
];

export function AppShell({ children }: { children: ReactNode }) {
  const {
    baseUrl,
    sseState,
    appearance,
    workspace,
    data,
    client,
    toasts,
    setWorkspace,
    toggleAppearance,
    disconnect,
    refreshAll,
    pushToast,
    dismissToast,
  } = useCompany();

  const [pauseDialogOpen, setPauseDialogOpen] = useState(false);
  const [pauseReason, setPauseReason] = useState("Board operational check");
  const [pauseBusy, setPauseBusy] = useState(false);

  const activePauses = data.status?.active_pauses ?? [];
  const isGlobalPaused = activePauses.includes("company:all");
  const pendingEscalations =
    data.workItems.filter((w) => w.status === "in_review").length +
    data.outbox.filter((o) => o.state === "outcome_unknown").length;

  const handlePauseToggle = async () => {
    if (!client) return;
    setPauseBusy(true);
    try {
      if (isGlobalPaused) {
        await client.resumePause("company:all");
        pushToast("Operational Pause cleared (company:all resumed).");
      } else {
        const res = await client.engagePause(
          "company:all",
          pauseReason.trim() || "Board emergency pause",
        );
        pushToast(`Operational Pause active (${res.revoked_tokens} active tokens revoked).`);
      }
      setPauseDialogOpen(false);
      await refreshAll();
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Pause update failed.");
    } finally {
      setPauseBusy(false);
    }
  };

  const sseBadgeTone =
    sseState === "live" ? "success" : sseState === "reconnecting" ? "warning" : "neutral";
  const sseLabel =
    sseState === "live"
      ? "SSE Live"
      : sseState === "reconnecting"
        ? "Reconnecting"
        : "Connecting";

  const commandItems = [
    ...NAV_ITEMS.map((item) => ({
      id: `nav:${item.id}`,
      label: `Go to ${item.label}`,
      hint: item.description,
      icon: item.icon,
    })),
    {
      id: "action:refresh",
      label: "Refresh all projections",
      hint: "Fetch latest state from :8080",
      icon: "clock" as IconName,
    },
    {
      id: "action:theme",
      label: appearance === "dark" ? "Switch to Light appearance" : "Switch to Dark appearance",
      hint: "Toggle Yogurt theme",
      icon: (appearance === "dark" ? "sun" : "moon") as IconName,
    },
    {
      id: "action:pause",
      label: isGlobalPaused ? "Resume company operations" : "Engage Operational Pause (Kill Switch)",
      hint: "company:all scope",
      icon: "info" as IconName,
    },
  ];

  const handleCommand = (id: string) => {
    if (id.startsWith("nav:")) {
      setWorkspace(id.slice(4) as WorkspaceId);
      return;
    }
    if (id === "action:refresh") {
      void refreshAll();
      return;
    }
    if (id === "action:theme") {
      toggleAppearance();
      return;
    }
    if (id === "action:pause") {
      setPauseDialogOpen(true);
    }
  };

  const navigation = (
    <>
      <SidebarHeader
        compact={<ProjectMark project="sourdough" label="Sourdough" size={24} />}
      >
        <Inline gap={8} align="center">
          <ProjectMark project="sourdough" label="Sourdough" size={24} />
          <span className="sd-brand-title">{data.status?.instance_id ?? "Sourdough"}</span>
        </Inline>
      </SidebarHeader>

      <SidebarContent label="Board workspaces">
        <SidebarGroup label="Executive & Operations">
          {NAV_ITEMS.map((item) => {
            const countBadge =
              item.id === "overview" && pendingEscalations > 0 ? (
                <Badge tone="warning" dot={false}>
                  {pendingEscalations}
                </Badge>
              ) : item.id === "work" && data.workItems.length > 0 ? (
                <Badge tone="neutral" dot={false}>
                  {data.workItems.length}
                </Badge>
              ) : item.id === "team" && data.agents.length > 0 ? (
                <Badge tone="neutral" dot={false}>
                  {data.agents.length}
                </Badge>
              ) : undefined;

            return (
              <SidebarItem
                key={item.id}
                label={item.label}
                icon={<Icon name={item.icon} />}
                active={workspace === item.id}
                badge={countBadge}
                onSelect={() => setWorkspace(item.id)}
              />
            );
          })}
        </SidebarGroup>
      </SidebarContent>

      <SidebarFooter
        compact={
          <IconButton
            icon="sliders"
            label="Switch server"
            emphasis="quiet"
            onClick={disconnect}
          />
        }
      >
        <Stack gap={6}>
          <Text variant="meta" className="sd-mono">
            {baseUrl}
          </Text>
          <Inline gap={6} align="center" justify="between">
            <Badge tone={sseBadgeTone} dot>
              {sseLabel}
            </Badge>
            <Button size="compact" emphasis="quiet" onClick={disconnect}>
              Detach
            </Button>
          </Inline>
        </Stack>
      </SidebarFooter>
    </>
  );

  return (
    <div className="sd-shell">
      <SidebarLayout label="Sourdough Board navigation" navigation={navigation} width="248px">
        <header className="sd-topbar">
          <div className="sd-topbar-group">
            <SidebarTrigger label="Toggle sidebar" />
            <Badge tone={sseBadgeTone} dot>
              {sseLabel}
            </Badge>
            <span className={isGlobalPaused ? undefined : "sd-hide-xs"}>
              <Badge tone={isGlobalPaused ? "danger" : "neutral"} dot={isGlobalPaused}>
                {isGlobalPaused ? "Paused (company:all)" : "Autonomous"}
              </Badge>
            </span>
          </div>

          <div className="sd-topbar-group">
            <CommandButton
              label="Command palette"
              title="Board Command Palette"
              triggerText="Search ⌘K"
              items={commandItems}
              onSelect={handleCommand}
            />
            <Button
              size="compact"
              emphasis={isGlobalPaused ? "filled" : "soft"}
              tone={isGlobalPaused ? "brand" : "danger"}
              onClick={() => setPauseDialogOpen(true)}
            >
              {isGlobalPaused ? "Resume ops" : "0ms Pause"}
            </Button>
            <IconButton
              icon={appearance === "dark" ? "sun" : "moon"}
              label={appearance === "dark" ? "Switch to light mode" : "Switch to dark mode"}
              emphasis="soft"
              size="compact"
              onClick={toggleAppearance}
            />
          </div>
        </header>

        {isGlobalPaused && (
          <div className="sd-pause-banner" role="alert">
            <Text variant="body">
              Operational Pause active on company:all — all ShiftTokens revoked and dispatch halted.
            </Text>
            <Button size="compact" tone="brand" onClick={() => setPauseDialogOpen(true)}>
              Resume operations
            </Button>
          </div>
        )}

        <main className="sd-main">{children}</main>
      </SidebarLayout>

      <Dialog
        open={pauseDialogOpen}
        onOpenChange={setPauseDialogOpen}
        title={isGlobalPaused ? "Resume Company Operations" : "Engage 0ms Operational Pause"}
        description={
          isGlobalPaused
            ? "Resuming company:all allows scheduled timers and inbox dispatch to continue autonomously."
            : "Immediately revokes every active ShiftToken in memory and blocks :8000 / :8080 dispatch until resumed."
        }
      >
        <Stack gap={16}>
          {!isGlobalPaused && (
            <TextField
              label="Audit reason"
              value={pauseReason}
              onChange={(e) => setPauseReason(e.target.value)}
            />
          )}
          <Inline justify="end" gap={8}>
            <Button emphasis="soft" onClick={() => setPauseDialogOpen(false)}>
              Cancel
            </Button>
            <Button
              tone={isGlobalPaused ? "brand" : "danger"}
              emphasis="filled"
              pending={pauseBusy}
              pendingLabel="Updating"
              onClick={() => void handlePauseToggle()}
            >
              {isGlobalPaused ? "Confirm resume" : "Engage 0ms pause"}
            </Button>
          </Inline>
        </Stack>
      </Dialog>

      {toasts.length > 0 && (
        <div className="sd-toast-dock">
          <ToastStack items={toasts} onDismiss={dismissToast} label="Board notifications" />
        </div>
      )}
    </div>
  );
}
