import { Component, type ReactNode } from "react";

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
  componentStack: string;
}

// Surface the real error (message + stack + React component
// stack) right on screen so a crash is debuggable from the phone, no console
// or remote logs needed. "Try again" clears the boundary and re-renders.
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null, componentStack: "" };

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error };
  }

  componentDidCatch(error: Error, info: { componentStack: string }) {
    console.error("[UnfatMe] Uncaught render error:", error, info.componentStack);
    this.setState({ componentStack: info.componentStack });
  }

  private details(): string {
    const { error, componentStack } = this.state;
    if (!error) return "";
    return [
      `${error.name}: ${error.message}`,
      error.stack ?? "",
      componentStack ? `\nComponent stack:${componentStack}` : "",
    ]
      .filter(Boolean)
      .join("\n");
  }

  render() {
    const { error } = this.state;
    if (error) {
      const pre: React.CSSProperties = {
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
        fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
        fontSize: 12,
        lineHeight: 1.5,
        textAlign: "left",
        margin: "0.75rem 0",
        padding: "0.75rem",
        maxHeight: "50vh",
        overflow: "auto",
        background: "rgba(127,127,127,0.12)",
        borderRadius: 8,
      };
      return (
        <div style={{ padding: "1.5rem", textAlign: "center" }}>
          <p style={{ fontWeight: 600 }}>Something went wrong.</p>
          <pre style={pre}>{this.details()}</pre>
          <div style={{ display: "flex", gap: 8, justifyContent: "center" }}>
            <button
              type="button"
              onClick={() => navigator.clipboard?.writeText(this.details())}
            >
              Copy error
            </button>
            <button
              type="button"
              onClick={() => this.setState({ error: null, componentStack: "" })}
            >
              Try again
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}
