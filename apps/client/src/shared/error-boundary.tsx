import { Button, Notice, Stack } from "@openboa/yogurt";
import { Component, type ErrorInfo, type ReactNode } from "react";

interface ErrorBoundaryProps {
  readonly children: ReactNode;
}

interface ErrorBoundaryState {
  readonly errorMessage: string | null;
}

/** Top-level fault boundary preventing uncaught presentation errors from blanking supervision. */
export class AppErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  override state: ErrorBoundaryState = { errorMessage: null };

  static getDerivedStateFromError(error: unknown): ErrorBoundaryState {
    const msg = error instanceof Error ? error.message : "Unexpected interface error.";
    return { errorMessage: msg };
  }

  override componentDidCatch(_error: Error, _info: ErrorInfo): void {
    // Error is captured in boundary state and rendered explicitly to the operator.
  }

  override render(): ReactNode {
    if (this.state.errorMessage !== null) {
      return (
        <main className="sd-shell">
          <Stack gap={16}>
            <Notice title="Briefing surface interrupted" tone="danger">
              {this.state.errorMessage}
            </Notice>
            <div>
              <Button
                tone="brand"
                onClick={() => {
                  this.setState({ errorMessage: null });
                }}
              >
                Reload view
              </Button>
            </div>
          </Stack>
        </main>
      );
    }
    return this.props.children;
  }
}
