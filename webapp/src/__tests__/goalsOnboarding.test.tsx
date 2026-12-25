import { afterEach, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import App from "../App";
import type { ScanBudget } from "../api/client";
import { suggestGoals } from "../lib/goalSuggestion";

const DEFAULT_TARGETS = {
  kcal: 2050, protein_g: 185, carb_g: 170, fat_g: 70, fiber_g: 30,
  reference: {}, is_default: true,
};

function mockBackend(
  initialPending: boolean,
  scanBudget: ScanBudget = { limit: 40, remaining: 37 },
) {
  let goals = DEFAULT_TARGETS;
  let pending = initialPending;
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (path, options) => {
    switch (path) {
      case "/api/onboarding":
        return Response.json({ pending, free_analysis_limit: 12 });
      case "/api/onboarding/complete":
        pending = false;
        return Response.json({ pending });
      case "/api/goals":
        if (options?.method === "PATCH") {
          goals = { ...goals, ...JSON.parse(String(options.body)), is_default: false };
        }
        return Response.json(goals);
      case "/api/today":
        return Response.json({
          goals, meals: [], totals: { kcal: 0, protein_g: 0, carb_g: 0, fat_g: 0 },
        });
      case "/api/usage":
        return Response.json(scanBudget);
      default:
        throw new Error(`Unexpected request: ${path}`);
    }
  });
}

afterEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

it("shows the current server scan count on Today and refreshes it on Capture", async () => {
  const budget = { limit: 40, remaining: 37 };
  mockBackend(false, budget);
  render(<App />);

  await screen.findByText("37 of 40");
  expect(screen.getByText("37 of 40").parentElement).toHaveTextContent("37 of 40 scans left");
  budget.remaining = 0;
  fireEvent.click(screen.getByRole("button", { name: "Log a meal" }));
  expect(await screen.findByText("0 of 40")).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent("0 of 40 scans left");
});

it("shows the owner has unlimited scans", async () => {
  mockBackend(false, { limit: null, remaining: null });
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Log a meal" }));
  expect(await screen.findByRole("status")).toHaveTextContent("Unlimited scans");
});

it("opens the Goals link, saves edits, and shows the saved targets on both tabs", async () => {
  window.history.replaceState(null, "", "/?screen=goals");
  const fetch = mockBackend(true);
  render(<App />);
    expect(await screen.findByRole("link", { name: "Privacy policy" })).toHaveAttribute("href", "/privacy");
  fireEvent.click(await screen.findByRole("button", { name: "Edit goals" }));
  fireEvent.change(await screen.findByRole("spinbutton", { name: "Protein (g)" }), {
    target: { value: "120" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Save goals" }));
  expect(await screen.findByText("120")).toBeInTheDocument();
  expect(fetch).toHaveBeenCalledWith("/api/goals", expect.objectContaining({
    method: "PATCH",
    body: JSON.stringify({ kcal: 2050, protein_g: 120, carb_g: 170, fat_g: 70, fiber_g: 30 }),
  }));
  fireEvent.click(screen.getByRole("button", { name: "Today" }));
  expect(await screen.findByText("0 / 120g")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Edit goals" })).toBeInTheDocument();
});

it("allows first-run setup to be skipped and shows the live free scan count", async () => {
  const fetch = mockBackend(true);
  const view = render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Skip goal setup" }));
  expect(screen.getByText("12 free scans")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Go to Today" }));
  expect(await screen.findByRole("button", { name: "Edit goals" })).toBeInTheDocument();
  expect(fetch.mock.calls.some(([, options]) => options?.method === "PATCH")).toBe(false);
  view.unmount();
  render(<App />);
  expect(await screen.findByRole("button", { name: "Edit goals" })).toBeInTheDocument();
  expect(screen.queryByText("Welcome to UnfatMe")).not.toBeInTheDocument();
});

it("lets a new user edit suggested targets before saving them", async () => {
  const fetch = mockBackend(true);
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Set up my goals" }));
  for (const [label, value] of [
    ["Sex for the estimate", "male"], ["Age (years)", "30"], ["Height (cm)", "180"],
    ["Weight (kg)", "80"], ["Activity", "moderate"], ["Aim", "lose"],
    ["Target weight (kg, optional)", "75"],
  ]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByRole("button", { name: "See suggested goals" }));
  const calories = await screen.findByRole("spinbutton", { name: "Calories (kcal)" });
  expect(calories).toHaveValue(2483);
  fireEvent.change(calories, { target: { value: "2400" } });
  fireEvent.click(screen.getByRole("button", { name: "Save goals" }));
  expect(await screen.findByRole("heading", { name: "Log your first meal" })).toBeInTheDocument();
  const write = fetch.mock.calls.find(([, options]) => options?.method === "PATCH");
  expect(JSON.parse(String(write?.[1]?.body))).toMatchObject({
    kcal: 2400,
    reference: { bmr_kcal: 1780, tdee_kcal: 2759, current_weight_kg: 80, target_weight_kg: 75 },
  });
});

it("suggests a modest deficit or surplus around estimated maintenance", () => {
  const stats = {
    sex: "female", age: 30, height: 165, weight: 75, activity: "moderate",
  } as const;
  const maintain = suggestGoals({ ...stats, aim: "maintain" });
  const lose = suggestGoals({ ...stats, aim: "lose" });
  const gain = suggestGoals({ ...stats, aim: "gain" });
  expect(maintain?.targets.kcal).toBe(2279);
  expect(lose?.targets.kcal).toBe(2051);
  expect(gain?.targets.kcal).toBe(2507);
  expect(suggestGoals({ ...stats, aim: "lose", targetWeight: 40 })).toBeNull();
});
