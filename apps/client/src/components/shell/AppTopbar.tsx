import {
  Badge,
  Button,
  IconButton,
  Inline,
  Link,
  SidebarTrigger,
  Text,
} from "@openboa/yogurt";
import {
  resolveActiveDomainModules,
  resolveHomeMode,
} from "../../domains/registry";
import {
  useApprovalsCache,
  useControlPlane,
  useOutbox,
  usePreferences,
  useRouter,
} from "../../state/store";
import { CommandPalette } from "./CommandPalette";

export type TopbarControlAction = "pause" | "resume" | "emergency_shutdown" | null;

export interface AppTopbarProps {
  commandOpen: boolean;
  onOpenCommand: () => void;
  onCommandOpenChange: (open: boolean) => void;
  onRequestLock: () => void;
  activeControlAction: TopbarControlAction;
  onSelectControlAction: (action: TopbarControlAction) => void;
}

export function AppTopbar({
  commandOpen,
  onOpenCommand,
  onCommandOpenChange,
  onRequestLock,
  activeControlAction,
  onSelectControlAction,
}: AppTopbarProps) {
  const { navigate } = useRouter();
  const { appearance, setAppearance, pushToast } = usePreferences();
  const { meta, linkState } = useControlPlane();
  const { canWrite } = useOutbox();
  const { projection: approvalsProjection, pendingCount } = useApprovalsCache();

  const activeModules = resolveActiveDomainModules(meta?.active_domains);
  const homeMode = resolveHomeMode(activeModules);
  const pendingApprovals = approvalsProjection
    ? pendingCount
    : (meta?.pending_approvals_count ?? 0);
  const isDark = appearance === "dark";
  const isPaused =
    meta?.operational_status === "paused" ||
    (meta?.active_pauses?.some((p) => p.scope_ref === "company:all" && p.active) ??
      false) ||
    (meta?.active_restrictions_count ?? 0) > 0;

  const companyTitle =
    meta?.company_name?.trim() ||
    (meta ? `Company ${meta.company_id.slice(0, 12)}` : "Sourdough");

  const controlsDisabled = !canWrite || linkState !== "live" || !meta;

  return (
    <header className="sd-topbar">
      <Inline gap={8} align="center" wrap={false}>
        <SidebarTrigger label="Toggle sidebar" size="compact" />
        <Link
          href={homeMode === "core_only" ? "/agents" : "/"}
          className="sd-brand-link"
          onClick={(e) => {
            e.preventDefault();
            navigate(homeMode === "core_only" ? "/agents" : "/");
          }}
        >
          <Text variant="body">{companyTitle}</Text>
        </Link>
        {meta ? (
          <Badge tone={isPaused ? "warning" : "success"} variant="soft" dot={false}>
            {isPaused ? "Company Paused" : "Company Live"}
          </Badge>
        ) : null}
      </Inline>

      <Inline gap={8} align="center" wrap>
        {meta ? (
          isPaused ? (
            <Button
              emphasis="filled"
              tone="brand"
              size="compact"
              shape="pill"
              disabled={controlsDisabled}
              onClick={() =>
                onSelectControlAction(activeControlAction === "resume" ? null : "resume")
              }
            >
              Resume Company
            </Button>
          ) : (
            <>
              <Button
                emphasis="soft"
                tone="neutral"
                size="compact"
                shape="pill"
                disabled={controlsDisabled}
                onClick={() =>
                  onSelectControlAction(activeControlAction === "pause" ? null : "pause")
                }
              >
                Pause Company
              </Button>
              <Button
                emphasis="soft"
                tone="danger"
                size="compact"
                shape="pill"
                disabled={controlsDisabled}
                onClick={() =>
                  onSelectControlAction(
                    activeControlAction === "emergency_shutdown"
                      ? null
                      : "emergency_shutdown"
                  )
                }
              >
                Emergency Shutdown
              </Button>
            </>
          )
        ) : null}

        {pendingApprovals > 0 ? (
          <span className="sd-topbar-approvals">
            <Button
              emphasis="soft"
              tone="brand"
              size="compact"
              shape="pill"
              onClick={() => navigate("/approvals")}
            >
              Approvals ({pendingApprovals})
            </Button>
          </span>
        ) : null}
        <Button
          emphasis="soft"
          size="compact"
          shape="pill"
          aria-label="Open command palette"
          aria-keyshortcuts="Meta+K Control+K"
          onClick={onOpenCommand}
        >
          ⌘K
        </Button>

        <CommandPalette
          open={commandOpen}
          onOpenChange={onCommandOpenChange}
          onRequestLock={onRequestLock}
        />

        <IconButton
          size="compact"
          emphasis="quiet"
          icon={isDark ? "sun" : "moon"}
          label={isDark ? "Switch to light appearance" : "Switch to dark appearance"}
          onClick={() => {
            const next = isDark ? "light" : "dark";
            setAppearance(next);
            pushToast(`Switched appearance to ${next}.`);
          }}
        />
      </Inline>
    </header>
  );
}
