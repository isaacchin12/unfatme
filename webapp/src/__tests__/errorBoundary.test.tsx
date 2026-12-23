import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

import { ErrorBoundary } from "../components/ErrorBoundary";

function Boom(): React.ReactElement {
  throw new Error("kaboom detail 42");
}

describe("ErrorBoundary", () => {
  it("shows the real error message, not just a generic notice", () => {
    // React logs the caught error to console.error; silence it for the test.
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    render(
      <ErrorBoundary>
        <Boom />
      </ErrorBoundary>,
    );
    expect(screen.getByText("Something went wrong.")).toBeInTheDocument();
    expect(screen.getByText(/kaboom detail 42/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
    spy.mockRestore();
  });
});
