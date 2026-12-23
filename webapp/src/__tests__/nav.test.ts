import { describe, expect, it } from "vitest";
import { act, renderHook } from "@testing-library/react";

import { NavProvider, useNav } from "../context/nav";

function setup() {
  return renderHook(() => useNav(), { wrapper: NavProvider });
}

describe("nav reducer", () => {
  it("starts at the today root with the tab bar visible and no back", () => {
    const { result } = setup();
    expect(result.current.current.screen).toBe("today");
    expect(result.current.stack).toHaveLength(1);
    expect(result.current.canGoBack).toBe(false);
    expect(result.current.tabBarVisible).toBe(true);
  });

  it("push adds a frame, hides the tab bar, and enables back", () => {
    const { result } = setup();
    act(() => result.current.push({ screen: "capture" }));
    expect(result.current.stack).toHaveLength(2);
    expect(result.current.current.screen).toBe("capture");
    expect(result.current.canGoBack).toBe(true);
    expect(result.current.tabBarVisible).toBe(false);
  });

  it("pop returns to the previous frame and is a no-op at the root", () => {
    const { result } = setup();

    // No-op when the stack already holds only the root.
    act(() => result.current.pop());
    expect(result.current.stack).toHaveLength(1);
    expect(result.current.current.screen).toBe("today");

    act(() => result.current.push({ screen: "capture" }));
    act(() => result.current.pop());
    expect(result.current.stack).toHaveLength(1);
    expect(result.current.current.screen).toBe("today");
  });

  it("replace swaps the current frame without growing the stack", () => {
    const { result } = setup();
    act(() => result.current.push({ screen: "capture" }));
    expect(result.current.stack).toHaveLength(2);

    act(() => result.current.replace({ screen: "review" }));
    expect(result.current.stack).toHaveLength(2);
    expect(result.current.current.screen).toBe("review");
  });

  it("resetRoot collapses the stack back to the today root", () => {
    const { result } = setup();
    act(() => result.current.push({ screen: "capture" }));
    act(() => result.current.push({ screen: "detect" }));
    expect(result.current.stack).toHaveLength(3);

    act(() => result.current.resetRoot());
    expect(result.current.stack).toHaveLength(1);
    expect(result.current.current.screen).toBe("today");
    expect(result.current.tabBarVisible).toBe(true);
  });

  it("a non-tab root screen keeps the tab bar hidden", () => {
    const { result } = setup();
    // A pushed root tab still hides the bar because the stack is deeper than one.
    act(() => result.current.push({ screen: "wall" }));
    expect(result.current.tabBarVisible).toBe(false);
    // Replacing the root frame with another tab keeps the bar visible.
    act(() => result.current.pop());
    act(() => result.current.replace({ screen: "wall" }));
    expect(result.current.stack).toHaveLength(1);
    expect(result.current.tabBarVisible).toBe(true);
  });
});
