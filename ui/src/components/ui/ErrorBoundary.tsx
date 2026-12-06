import { Component } from "react";
import type { ErrorInfo, ReactNode } from "react";
import Banner from "./Banner";
import Button from "./Button";

interface ErrorBoundaryProps {
  /** Name of the contained view, shown in the failure message. */
  view?: string;
  children?: ReactNode;
}

interface ErrorBoundaryState {
  error: Error | null;
}

/** Contains a render failure to one view so the rest of the Control Tower stays usable. */
export default class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error(`View failed to render${this.props.view ? `: ${this.props.view}` : ""}`, error, info.componentStack);
  }

  private reset = (): void => {
    this.setState({ error: null });
  };

  render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <Banner
        variant="error"
        title={this.props.view ? `${this.props.view} failed to render` : "This view failed to render"}
        action={<Button onClick={this.reset}>Retry view</Button>}
      >
        {error.message || "Unexpected error."} Other views are unaffected.
      </Banner>
    );
  }
}
