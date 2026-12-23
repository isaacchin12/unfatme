import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { api, contactUrl, FreeLimitError } from "../api/client";
import { DraftProvider } from "../context/draft";
import { NavProvider, useNav } from "../context/nav";
import CaptureScreen from "../screens/CaptureScreen";
import DetectScreen from "../screens/DetectScreen";
import ReviewScreen from "../screens/ReviewScreen";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("contactUrl", () => {
  it("converts Telegram handles and t.me links and rejects unsafe schemes", () => {
    expect(contactUrl("@example_unfatme_bot")).toBe("https://t.me/example_unfatme_bot");
    expect(contactUrl("t.me/example_unfatme_bot")).toBe("https://t.me/example_unfatme_bot");
    expect(contactUrl("https://t.me/example_unfatme_bot")).toBe("https://t.me/example_unfatme_bot");
    expect(contactUrl("")).toBeNull();
    expect(contactUrl("javascript:alert(1)")).toBeNull();
  });
});

describe("FreeLimitError parsing", () => {
  const limitBody = JSON.stringify({
    detail: {
      code: "free_limit_reached",
      message: "You've used all 5 free analyses on UnfatMe. Message @example_unfatme_bot.",
      analyses_used: 5,
      limit: 5,
      owner_contact: "@example_unfatme_bot",
    },
  });

  it("throws FreeLimitError from api.detectText on 429", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(limitBody, { status: 429, headers: { "Content-Type": "application/json" } }),
    );
    await expect(api.detectText("eggs")).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof FreeLimitError &&
        err.message.includes("UnfatMe") &&
        err.ownerContact === "@example_unfatme_bot" &&
        err.limit === 5,
    );
  });

  it("throws FreeLimitError from api.detectStream on 429", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(limitBody, { status: 429, headers: { "Content-Type": "application/json" } }),
    );
    const file = new File(["jpg"], "meal.jpg", { type: "image/jpeg" });
    await expect(api.detectStream([file], () => {})).rejects.toSatisfy(
      (err: unknown) => err instanceof FreeLimitError && err.ownerContact === "@example_unfatme_bot",
    );
  });
});

describe("CaptureScreen free-limit UI", () => {
  it("shows friendly limit message instead of generic error and brands as UnfatMe", async () => {
    vi.spyOn(api, "detectText").mockRejectedValue(
      new FreeLimitError(
        "You've used all 5 free analyses on UnfatMe. If you'd like UnfatMe running for you, message @example_unfatme_bot.",
        "@example_unfatme_bot",
        5,
        5,
      ),
    );

    render(
      <DraftProvider>
        <NavProvider>
          <CaptureScreen />
        </NavProvider>
      </DraftProvider>,
    );

    expect(screen.getByText(/UnfatMe draws boxes/)).toBeInTheDocument();

    const input = screen.getByPlaceholderText(/pasta 500g/i);
    fireEvent.change(input, { target: { value: "chicken rice" } });
    fireEvent.click(screen.getByRole("button", { name: "Log" }));

    await waitFor(() => {
      expect(screen.getByText(/You've used all 5 free analyses on UnfatMe/)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Couldn't parse that/)).not.toBeInTheDocument();
    const link = screen.getByRole("link", { name: "Message @example_unfatme_bot" });
    expect(link).toHaveAttribute("href", "https://t.me/example_unfatme_bot");
    expect(screen.getByRole("button", { name: "Log meal by hand" })).toBeInTheDocument();
  });
});

it("sends the text analysis reference when logging a reviewed meal", async () => {
  const mainButton = {
    setText: vi.fn(), show: vi.fn(), hide: vi.fn(), enable: vi.fn(),
    disable: vi.fn(), onClick: vi.fn<(handler: () => void) => void>(),
    offClick: vi.fn(), showProgress: vi.fn(), hideProgress: vi.fn(),
  };
  vi.stubGlobal("Telegram", { WebApp: { MainButton: mainButton, initData: "" } });
  vi.spyOn(api, "usage").mockResolvedValue({ limit: 10, remaining: 9 });
  const macros = { kcal: 180, protein_g: 6, carb_g: 24, fat_g: 6, fiber_g: 2 };
  vi.spyOn(api, "detectText").mockResolvedValue({
    analysis_key: "text-draft-reference",
    notes: "",
    totals: macros,
    items: [{
      food: "Grain bowl", fdc_id: null, portion_g: 100, confidence: 0.8,
      source: "estimate", bbox: null, per100g: macros, analysis_item_index: 0,
    }],
  });
  const fetchConfirm = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("{}"));
  localStorage.clear();

  function Flow() {
    return useNav().current.screen === "review" ? <ReviewScreen /> : <CaptureScreen />;
  }

  render(<DraftProvider><NavProvider><Flow /></NavProvider></DraftProvider>);
  fireEvent.change(screen.getByPlaceholderText(/pasta 500g/i), {
    target: { value: "grain bowl" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Log" }));
  await screen.findByText("Grain bowl");
  expect(mainButton.setText).toHaveBeenLastCalledWith("Log meal · 180 kcal");
  const [logMeal] = mainButton.onClick.mock.calls.at(-1)!;
  await act(async () => logMeal());

  await waitFor(() => expect(fetchConfirm).toHaveBeenCalledWith(
    expect.stringMatching(/\/api\/confirm$/), expect.anything(),
  ));
  const body = fetchConfirm.mock.calls.at(-1)?.[1]?.body as FormData;
  expect(JSON.parse(body.get("data") as string)).toMatchObject({
    analysis_key: "text-draft-reference",
    items: [{ food: "Grain bowl", analysis_item_index: 0 }],
  });
});

describe("DetectScreen free-limit UI", () => {
  it("renders clean hard-stop message without contact link when ownerContact is empty", async () => {
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        disconnect() {}
      },
    );
    vi.spyOn(api, "detectStream").mockRejectedValue(
      new FreeLimitError(
        "You've used all 5 free analyses on UnfatMe. If you'd like UnfatMe running for you, reach out to the owner.",
        "",
        5,
        5,
      ),
    );

    render(
      <DraftProvider>
        <NavProvider>
          <DetectScreen />
        </NavProvider>
      </DraftProvider>,
    );

    await waitFor(() => {
      expect(screen.getByText("Free analyses used up")).toBeInTheDocument();
    });
    expect(screen.getByText(/reach out to the owner/)).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.queryByText(/Analysis failed/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Log meal by hand" })).toBeInTheDocument();
  });
});

describe("ReviewScreen typed food past the free limit", () => {
  it("blocks Log while a typed food has no database match", async () => {
    const mb = {
      setText: vi.fn(), show: vi.fn(), hide: vi.fn(), enable: vi.fn(),
      disable: vi.fn(), onClick: vi.fn(), offClick: vi.fn(),
    };
    vi.stubGlobal("Telegram", { WebApp: { MainButton: mb, initData: "" } });
    vi.spyOn(api, "resolveTyped").mockResolvedValue({ exhausted: true, match: null });
    vi.spyOn(api, "frequentFoods").mockResolvedValue([]);
    vi.spyOn(api, "alternatives").mockResolvedValue([]);
    localStorage.clear();

    render(
      <DraftProvider>
        <NavProvider>
          <ReviewScreen />
        </NavProvider>
      </DraftProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "+ Add item" }));
    fireEvent.change(screen.getByPlaceholderText("Search for a food..."), {
      target: { value: "zzqxv" },
    });
    fireEvent.click(screen.getByRole("button", { name: 'Use "zzqxv" as typed' }));

    await waitFor(() => expect(screen.getByText("no match")).toBeInTheDocument());
    expect(screen.getByText(/No match for zzqxv/)).toBeInTheDocument();
    expect(mb.disable.mock.invocationCallOrder.at(-1)!).toBeGreaterThan(
      Math.max(0, ...mb.enable.mock.invocationCallOrder),
    );

    fireEvent.click(screen.getByRole("button", { name: "Remove item" }));
    expect(screen.queryByText(/No match for/)).not.toBeInTheDocument();
  });
});
