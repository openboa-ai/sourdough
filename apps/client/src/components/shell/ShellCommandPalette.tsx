import { Command, Dialog, type IconName } from "@openboa/yogurt";
import { useMemo } from "react";
import type { AppearanceMode, LedgerAuthority, WorkspaceId } from "../../api/types";
import { agentDisplayName } from "../../state/format";
import type { CompanyDataState } from "../../state/snapshotStore";

export interface AppViewNavEntry {
  connectorName: string;
  viewId: string;
  title: string;
  ledgerAuthority: LedgerAuthority;
  targetAccount?: string;
  hasUnknown: boolean;
}

interface PaletteCommandItem {
  id: string;
  label: string;
  hint: string;
  icon: IconName;
}

const WORKSPACE_BY_NAV_ID: Readonly<Record<string, WorkspaceId>> = {
  "nav:company": "company",
  "nav:decisions": "decisions",
  "nav:missions": "missions",
  "nav:apps": "apps",
  "nav:finance": "finance",
  "nav:repo": "repo",
  "nav:system": "system",
};

function dispatchPrefixedPaletteCommand(
  id: string,
  handlers: {
    onOpenEmployee: (agentId: string) => void;
    onOpenWork: (workId: string) => void;
    onOpenFile: (path: string) => void;
    onOpenAppView: (connectorName: string, viewId: string) => void;
    onOpenCompanyWidget: (widgetPath: string) => void;
  },
): void {
  if (id.startsWith("agent:")) {
    handlers.onOpenEmployee(id.slice(6));
  } else if (id.startsWith("work:")) {
    handlers.onOpenWork(id.slice(5));
  } else if (id.startsWith("file:")) {
    handlers.onOpenFile(id.slice(5));
  } else if (id.startsWith("widget:")) {
    handlers.onOpenCompanyWidget(id.slice(7));
  } else if (id.startsWith("app:")) {
    const rest = id.slice(4);
    const sep = rest.indexOf(":");
    if (sep > 0) {
      const connectorName = rest.slice(0, sep);
      const viewId = rest.slice(sep + 1);
      if (connectorName && viewId) handlers.onOpenAppView(connectorName, viewId);
    }
  }
}

interface ShellCommandPaletteProps {
  paletteOpen: boolean;
  onPaletteOpenChange: (open: boolean) => void;
  shortcutsOpen: boolean;
  onShortcutsOpenChange: (open: boolean) => void;
  appearance: AppearanceMode;
  isPaused: boolean;
  sidebarCollapsed: boolean;
  data: CompanyDataState;
  appViewEntries: readonly AppViewNavEntry[];
  onToggleSidebar: () => void;
  onDirectCeo: () => void;
  onNewInitiative: () => void;
  onOpenCharter: () => void;
  onConnectApp: () => void;
  onOpenPauseDialog: () => void;
  onToggleAppearance: () => void;
  onSelectWorkspace: (ws: WorkspaceId) => void;
  onOpenEmployee: (agentId: string) => void;
  onOpenWork: (workId: string) => void;
  onOpenFile: (path: string) => void;
  onOpenAppView: (connectorName: string, viewId: string) => void;
  onOpenCompanyWidget: (widgetPath: string) => void;
}

export function ShellCommandPalette({
  paletteOpen,
  onPaletteOpenChange,
  shortcutsOpen,
  onShortcutsOpenChange,
  appearance,
  isPaused,
  sidebarCollapsed,
  data,
  appViewEntries,
  onToggleSidebar,
  onDirectCeo,
  onNewInitiative,
  onOpenCharter,
  onConnectApp,
  onOpenPauseDialog,
  onToggleAppearance,
  onSelectWorkspace,
  onOpenEmployee,
  onOpenWork,
  onOpenFile,
  onOpenAppView,
  onOpenCompanyWidget,
}: ShellCommandPaletteProps) {
  const commandItems = useMemo<PaletteCommandItem[]>(() => {
    const base: PaletteCommandItem[] = [
      {
        id: "toggle-sidebar",
        label: sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar to rail",
        hint: "⌘\\ or [",
        icon: "menu",
      },
      {
        id: "direct-ceo",
        label: "Direct CEO",
        hint: "Send an executive directive",
        icon: "send",
      },
      {
        id: "new-initiative",
        label: "New Initiative",
        hint: "Delegate a tracked company goal",
        icon: "plus",
      },
      {
        id: "charter",
        label: "Charter & Authority Matrix",
        hint: "Governing charter & employee boundaries",
        icon: "sliders",
      },
      {
        id: "connect-app",
        label: "Connect external app",
        hint: "Attach an external connector",
        icon: "puzzle",
      },
      {
        id: "pause-toggle",
        label: isPaused ? "Resume company operations" : "Pause company operations",
        hint: "Global safety control",
        icon: "sliders",
      },
      {
        id: "nav:company",
        label: "Company",
        hint: "Desks, Effectiveness & Readiness",
        icon: "home",
      },
      {
        id: "nav:decisions",
        label: "Decisions",
        hint: "Board sign-offs, questions, holds & briefings",
        icon: "chat",
      },
      {
        id: "nav:missions",
        label: "Missions",
        hint: "List, Board, DAG & Routines",
        icon: "workflow",
      },
      {
        id: "nav:apps",
        label: "Apps",
        hint: "Company Views, Connectors & Outbox",
        icon: "puzzle",
      },
      {
        id: "nav:finance",
        label: "Finance",
        hint: "Budget guardrails, AI spend & ledger",
        icon: "chart",
      },
      {
        id: "nav:repo",
        label: "Repo",
        hint: "Company contracts, files, branches & history",
        icon: "folder",
      },
      {
        id: "nav:system",
        label: "System",
        hint: "Runtime settings, policies, audit & export",
        icon: "sliders",
      },
      {
        id: "theme",
        label: `Switch to ${appearance === "light" ? "dark" : "light"} mode`,
        hint: "Appearance",
        icon: appearance === "light" ? "moon" : "sun",
      },
    ];
    const empItems: PaletteCommandItem[] = data.agents.map((ag) => ({
      id: `agent:${ag.agent_id}`,
      label: agentDisplayName(ag),
      hint: ag.status === "retired" ? "Retired employee" : ag.role?.trim() || "Employee desk",
      icon: "person",
    }));
    const workCmds: PaletteCommandItem[] = data.workItems.slice(0, 14).map((w) => ({
      id: `work:${w.work_id}`,
      label: w.title,
      hint: `Mission · ${w.status.replace(/_/g, " ")}`,
      icon: "workflow",
    }));
    const fileCmds: PaletteCommandItem[] = data.repoFiles
      .filter((f) => f.kind === "file" && !f.path.endsWith("/.gitkeep") && f.path !== ".gitkeep")
      .slice(0, 14)
      .map((f) => ({
        id: `file:${f.path}`,
        label: f.path,
        hint: "Repository file",
        icon: "folder",
      }));
    const appItems: PaletteCommandItem[] = appViewEntries.map((entry) => ({
      id: `app:${entry.connectorName}:${entry.viewId}`,
      label: entry.title,
      hint: entry.targetAccount
        ? `${entry.targetAccount} · ledger:${entry.ledgerAuthority}`
        : `ledger:${entry.ledgerAuthority} app`,
      icon: "puzzle",
    }));
    const widgetItems: PaletteCommandItem[] = data.repoWidgets.map((w) => ({
      id: `widget:${w.path}`,
      label: w.title,
      hint: `Company App View · ${w.path}`,
      icon: "chart",
    }));
    return [...base, ...empItems, ...workCmds, ...fileCmds, ...appItems, ...widgetItems];
  }, [
    appearance,
    isPaused,
    sidebarCollapsed,
    data.agents,
    data.workItems,
    data.repoFiles,
    data.repoWidgets,
    appViewEntries,
  ]);

  const staticActions: Readonly<Record<string, () => void>> = {
    "toggle-sidebar": onToggleSidebar,
    "direct-ceo": onDirectCeo,
    "new-initiative": onNewInitiative,
    charter: onOpenCharter,
    "connect-app": onConnectApp,
    "pause-toggle": onOpenPauseDialog,
    theme: onToggleAppearance,
  };

  const handleSelect = (id: string) => {
    onPaletteOpenChange(false);
    const direct = staticActions[id];
    if (direct) {
      direct();
      return;
    }
    const workspaceTarget = WORKSPACE_BY_NAV_ID[id];
    if (workspaceTarget) {
      onSelectWorkspace(workspaceTarget);
      return;
    }
    dispatchPrefixedPaletteCommand(id, {
      onOpenEmployee,
      onOpenWork,
      onOpenFile,
      onOpenAppView,
      onOpenCompanyWidget,
    });
  };

  return (
    <>
      <Dialog
        open={paletteOpen}
        onOpenChange={onPaletteOpenChange}
        title="Command palette"
        description="Jump to any employee, mission, repository contract, connected app, or Company App View."
      >
        <Command
          presentation="inline"
          label="Command palette"
          items={commandItems}
          onSelect={handleSelect}
        />
      </Dialog>

      <Dialog
        open={shortcutsOpen}
        onOpenChange={onShortcutsOpenChange}
        title="Keyboard shortcuts"
        description="Navigate Sourdough cleanly without lifting your hands."
      >
        <dl className="sd-impact-dl">
          <dt>⌘\ or [</dt>
          <dd>Toggle sidebar between 44px icon rail and expanded navigation</dd>
          <dt>⌘K / Ctrl+K</dt>
          <dd>Open Command Palette</dd>
          <dt>⌘[ / ⌘]</dt>
          <dd>Navigate back or forward in page history</dd>
          <dt>Esc</dt>
          <dd>Close Semi-Detail or return from any full-screen page</dd>
          <dt>⌘,</dt>
          <dd>Open System Settings</dd>
          <dt>g then c / b / m / a / f / r / s</dt>
          <dd>Jump directly to Company, Decisions, Missions, Apps, Finance, Repo, or System</dd>
          <dt>j / k / a / r</dt>
          <dd>Navigate Decisions queue, open approval confirmation, or request changes</dd>
          <dt>?</dt>
          <dd>Toggle this shortcut reference</dd>
        </dl>
      </Dialog>
    </>
  );
}
