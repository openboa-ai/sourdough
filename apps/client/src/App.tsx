import { Button, Notice, Stack, Surface } from "@openboa/yogurt";
import { Component, type ReactNode } from "react";
import { SovereignShell } from "./components/SovereignShell";
import { SovereignNodeProvider, useSovereignNode } from "./state/nodeStore";
import { AuditWorkspace } from "./workspaces/AuditWorkspace";
import { BriefingWorkspace } from "./workspaces/BriefingWorkspace";
import { CompanyWorkspace } from "./workspaces/CompanyWorkspace";
import { SettingsWorkspace } from "./workspaces/SettingsWorkspace";
import { WorkWorkspace } from "./workspaces/WorkWorkspace";

interface BoundaryState {
  readonly error: Error | null;
}

class SurfaceErrorBoundary extends Component<{ readonly children: ReactNode }, BoundaryState> {
  override state: BoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): BoundaryState {
    return { error };
  }

  override render() {
    if (this.state.error !== null) {
      return (
        <Surface variant="raised" className="sd-panel">
          <Stack gap={12}>
            <Notice
              title="Workspace failed to render"
              tone="danger"
              action={
                <Button
                  emphasis="quiet"
                  size="compact"
                  onClick={() => this.setState({ error: null })}
                >
                  Retry view
                </Button>
              }
            >
              {this.state.error.message || "An unexpected rendering error occurred."}
            </Notice>
          </Stack>
        </Surface>
      );
    }
    return this.props.children;
  }
}

function ActiveSurface() {
  const { route, activeCompany } = useSovereignNode();
  const companyKey = activeCompany?.company_id ?? "none";
  const view =
    route.surface === "company" ? (
      <CompanyWorkspace key={companyKey} />
    ) : route.surface === "work" ? (
      <WorkWorkspace key={companyKey} />
    ) : route.surface === "audit" ? (
      <AuditWorkspace key={companyKey} />
    ) : route.surface === "settings" ? (
      <SettingsWorkspace key={companyKey} />
    ) : (
      <BriefingWorkspace key={companyKey} />
    );
  return <SurfaceErrorBoundary key={`${route.surface}:${companyKey}`}>{view}</SurfaceErrorBoundary>;
}

export function App() {
  return (
    <SovereignNodeProvider>
      <SovereignShell>
        <ActiveSurface />
      </SovereignShell>
    </SovereignNodeProvider>
  );
}
