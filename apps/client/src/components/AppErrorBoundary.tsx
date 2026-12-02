import { Component, type ErrorInfo, type ReactNode } from "react";
import { Button, ButtonGroup, Result } from "@openboa/yogurt";

interface AppErrorBoundaryProps {
  resetKey?: string;
  children: ReactNode;
}

interface AppErrorBoundaryState {
  error: Error | null;
}

export class AppErrorBoundary extends Component<
  AppErrorBoundaryProps,
  AppErrorBoundaryState
> {
  state: AppErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): AppErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("Board Client render boundary caught error:", error, info.componentStack);
  }

  componentDidUpdate(prevProps: AppErrorBoundaryProps): void {
    if (this.state.error !== null && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ error: null });
    }
  }

  render() {
    if (this.state.error !== null) {
      return (
        <Result
          title="Screen failed to render"
          action={
            <ButtonGroup label="Screen recovery actions">
              <Button
                emphasis="soft"
                shape="pill"
                onClick={() => this.setState({ error: null })}
              >
                Retry Screen
              </Button>
              <Button
                emphasis="quiet"
                shape="pill"
                onClick={() => window.location.reload()}
              >
                Reload App
              </Button>
            </ButtonGroup>
          }
        >
          {this.state.error.message || "An unexpected UI error occurred."}
        </Result>
      );
    }
    return this.props.children;
  }
}
