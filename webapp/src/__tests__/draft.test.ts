import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

import { api } from "../api/client";
import {
  DraftProvider,
  useDraft,
  effectivePortion,
  type DraftItem,
} from "../context/draft";

function makeItem(overrides: Partial<DraftItem> = {}): DraftItem {
  return {
    food: "Apple",
    portion_g: 100,
    confidence: 0.7,
    source: "usda",
    fdc_id: 111,
    per100g: { kcal: 52, protein_g: 0.3, carb_g: 14, fat_g: 0.2, fiber_g: 2.4 },
    bbox: null,
    ...overrides,
  };
}

function setup() {
  return renderHook(() => useDraft(), { wrapper: DraftProvider });
}

beforeEach(() => {
  localStorage.clear();
});

describe("draft reducer", () => {
  it("SET_ITEMS sets items + notes and clears any prior correction", () => {
    const { result } = setup();

    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem()],
        notes: "first",
      }),
    );
    act(() =>
      result.current.dispatch({ type: "SET_CUSTOM", index: 0, food: "Pear" }),
    );
    expect(result.current.items[0].food).toBe("Pear");
    expect(result.current.items[0].confidence).toBe(1.0);

    // SET_ITEMS replaces the whole state, so the correction is gone.
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem({ food: "Banana" })],
        notes: "second",
      }),
    );
    expect(result.current.items).toHaveLength(1);
    expect(result.current.items[0].food).toBe("Banana");
    expect(result.current.items[0].confidence).toBe(0.7);
    expect(result.current.notes).toBe("second");
  });

  it("UPDATE_PORTION rescales display macros without touching per100g", () => {
    const { result } = setup();
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem({ portion_g: 100 })],
        notes: "",
      }),
    );
    expect(result.current.totals.kcal).toBe(52);

    act(() =>
      result.current.dispatch({ type: "UPDATE_PORTION", index: 0, portion_g: 200 }),
    );
    expect(result.current.items[0].portion_g).toBe(200);
    expect(result.current.items[0].per100g.kcal).toBe(52);
    expect(result.current.totals.kcal).toBe(104);
  });

  it("UPDATE_PORTION clamps to the minimum portion floor", () => {
    const { result } = setup();
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem()],
        notes: "",
      }),
    );
    act(() =>
      result.current.dispatch({ type: "UPDATE_PORTION", index: 0, portion_g: 3 }),
    );
    expect(result.current.items[0].portion_g).toBe(10);
  });

  it("a later correction overrides an earlier one and resets confidence to 1.0", () => {
    const { result } = setup();
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem({ confidence: 0.4 })],
        notes: "",
      }),
    );

    // First correction: pin a USDA alternative.
    act(() =>
      result.current.dispatch({
        type: "SWAP_ITEM",
        index: 0,
        fdc_id: 999,
        food: "Granny Smith",
        per100g: { kcal: 58, protein_g: 0.4, carb_g: 15, fat_g: 0.2, fiber_g: 2.8 },
        source: "usda",
      }),
    );
    expect(result.current.items[0].fdc_id).toBe(999);
    expect(result.current.items[0].confidence).toBe(1.0);

    // Second correction: free-text override wins, dropping the pinned fdc_id.
    act(() =>
      result.current.dispatch({
        type: "SET_CUSTOM",
        index: 0,
        food: "homemade apple sauce",
      }),
    );
    expect(result.current.items[0].food).toBe("homemade apple sauce");
    expect(result.current.items[0].fdc_id).toBeNull();
    expect(result.current.items[0].source).toBe("manual");
    expect(result.current.items[0].confidence).toBe(1.0);
  });

  it("SET_MEAL_SHARE splits every item and halves the totals", () => {
    const { result } = setup();
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem({ portion_g: 100 })],
        notes: "",
      }),
    );
    expect(result.current.totals.kcal).toBe(52);

    act(() => result.current.dispatch({ type: "SET_MEAL_SHARE", share: 0.5 }));
    expect(effectivePortion(result.current.items[0])).toBe(50);
    expect(result.current.totals.kcal).toBe(26);
  });

  it("SET_ITEM_SHARE only changes the targeted item", () => {
    const { result } = setup();
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem(), makeItem({ food: "Rice" })],
        notes: "",
      }),
    );
    act(() =>
      result.current.dispatch({ type: "SET_ITEM_SHARE", index: 1, share: 0.25 }),
    );
    expect(result.current.items[0].share).toBeUndefined();
    expect(result.current.items[1].share).toBe(0.25);
  });

  it("REMOVE_ITEM removes the item at the given index", () => {
    const { result } = setup();
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem({ food: "Apple" }), makeItem({ food: "Rice" })],
        notes: "",
      }),
    );
    act(() => result.current.dispatch({ type: "REMOVE_ITEM", index: 0 }));
    expect(result.current.items).toHaveLength(1);
    expect(result.current.items[0].food).toBe("Rice");
  });

  it("confirmItems bakes the share into the posted portion_g", () => {
    const { result } = setup();
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem({ portion_g: 100, fdc_id: 111 })],
        notes: "",
      }),
    );
    act(() => result.current.dispatch({ type: "SET_MEAL_SHARE", share: 0.5 }));

    const payload = result.current.confirmItems();
    expect(payload).toHaveLength(1);
    expect(payload[0].portion_g).toBe(50);
    expect(payload[0].fdc_id).toBe(111);
  });

  it("confirmItems sends the shown macros only for estimated items", () => {
    const { result } = setup();
    const items = [makeItem(), makeItem({ source: "estimate", fdc_id: null })];
    act(() =>
      result.current.dispatch({ type: "SET_ITEMS", items, notes: "" }),
    );

    const [pinned, estimated] = result.current.confirmItems();
    expect(pinned.per100g).toBeUndefined();
    expect(estimated.per100g).toEqual(items[1].per100g);
    expect(estimated.macro_override).toBeUndefined();
  });

  it("confirmItems does not post the replaced food's macros after a typed rename", () => {
    const { result } = setup();
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem({ source: "estimate", fdc_id: null, analysis_item_index: 0 })],
        notes: "",
        analysisKey: "example-analysis",
      }),
    );
    act(() =>
      result.current.dispatch({ type: "SET_CUSTOM", index: 0, food: "tofu" }),
    );

    const [renamed] = result.current.confirmItems();
    expect(renamed.food).toBe("tofu");
    expect(renamed.per100g).toBeUndefined();
    expect(renamed.analysis_item_index).toBeUndefined();
  });
});

describe("typed rename past the free limit", () => {
  afterEach(() => vi.restoreAllMocks());

  it.each([
    {
      name: "local hit shows and posts the database food",
      match: makeItem({
        food: "Tofu, firm",
        fdc_id: 5002,
        per100g: { kcal: 144, protein_g: 17, carb_g: 3, fat_g: 9, fiber_g: 2 },
      }),
      expected: { kcal: 144, fdc_id: 5002, typed: undefined },
    },
    {
      name: "no local hit shows zero and stays unmatched",
      match: null,
      expected: { kcal: 0, fdc_id: null, typed: "unmatched" },
    },
  ])("$name", async ({ match, expected }) => {
    vi.spyOn(api, "resolveTyped").mockResolvedValue({ exhausted: true, match });
    const { result } = setup();
    act(() =>
      result.current.dispatch({ type: "SET_ITEMS", items: [makeItem()], notes: "" }),
    );
    await act(async () =>
      result.current.dispatch({ type: "SET_CUSTOM", index: 0, food: "tofu" }),
    );

    expect(result.current.totals.kcal).toBe(expected.kcal);
    expect(result.current.items[0].typed).toBe(expected.typed);
    expect(result.current.confirmItems()[0].fdc_id).toBe(expected.fdc_id);
  });
});

describe("capture album", () => {
  // Distinct names are load-bearing: the keep-oldest direction lock is only
  // provable if [A,B,C] and [B,C,D] are distinguishable by .name.
  function makeFile(name: string): File {
    return new File(["x"], name, { type: "image/png" });
  }

  it("addPhotos under the cap keeps every photo", () => {
    const { result } = setup();
    act(() => result.current.addPhotos([makeFile("a.jpg"), makeFile("b.jpg")]));
    expect(result.current.capturePhotos.map((f) => f.name)).toEqual([
      "a.jpg",
      "b.jpg",
    ]);
  });

  it("addPhotos at the cap rejects the overflow and KEEPS the oldest (direction lock)", () => {
    const { result } = setup();
    act(() =>
      result.current.addPhotos([
        makeFile("a.jpg"),
        makeFile("b.jpg"),
        makeFile("c.jpg"),
      ]),
    );
    act(() => result.current.addPhotos([makeFile("d.jpg")]));
    // D is rejected; the album stays [A,B,C], NOT [B,C,D].
    expect(result.current.capturePhotos.map((f) => f.name)).toEqual([
      "a.jpg",
      "b.jpg",
      "c.jpg",
    ]);
  });

  it("addPhotos partial fill accepts up to the remaining slot and drops the rest", () => {
    const { result } = setup();
    act(() => result.current.addPhotos([makeFile("a.jpg"), makeFile("b.jpg")]));
    act(() => result.current.addPhotos([makeFile("c.jpg"), makeFile("d.jpg")]));
    // Only one slot left: C fills it, D is rejected.
    expect(result.current.capturePhotos.map((f) => f.name)).toEqual([
      "a.jpg",
      "b.jpg",
      "c.jpg",
    ]);
  });

  it("removePhoto deletes only the photo at the given index", () => {
    const { result } = setup();
    act(() =>
      result.current.addPhotos([
        makeFile("a.jpg"),
        makeFile("b.jpg"),
        makeFile("c.jpg"),
      ]),
    );
    act(() => result.current.removePhoto(1));
    expect(result.current.capturePhotos.map((f) => f.name)).toEqual([
      "a.jpg",
      "c.jpg",
    ]);
  });

  it("removePhoto on the last remaining photo empties the album", () => {
    const { result } = setup();
    act(() => result.current.addPhotos([makeFile("a.jpg")]));
    act(() => result.current.removePhoto(0));
    expect(result.current.capturePhotos).toHaveLength(0);
  });
});

describe("draft persistence", () => {
  it("restores a non-empty draft from localStorage on mount", () => {
    localStorage.setItem(
      "nom_draft_v1",
      JSON.stringify({ items: [makeItem({ food: "Stored" })], notes: "kept" }),
    );
    const { result } = setup();
    expect(result.current.items).toHaveLength(1);
    expect(result.current.items[0].food).toBe("Stored");
    expect(result.current.notes).toBe("kept");
  });

  it("keeps the original photo item index after reload, removal, and split", () => {
    const initial = setup();
    act(() => initial.result.current.dispatch({
      type: "SET_ITEMS",
      items: [
        makeItem(),
        makeItem({ source: "estimate", fdc_id: null, analysis_item_index: 1 }),
      ],
      notes: "",
      analysisKey: "example-analysis",
    }));
    initial.unmount();

    const { result } = setup();
    act(() => result.current.dispatch({ type: "REMOVE_ITEM", index: 0 }));
    act(() => result.current.dispatch({ type: "SET_MEAL_SHARE", share: 0.5 }));

    expect(result.current.analysisKey).toBe("example-analysis");
    expect(result.current.confirmItems()).toMatchObject([
      { analysis_item_index: 1, portion_g: 50 },
    ]);
  });

  it("clears the stored draft once it is reset to empty", () => {
    const { result } = setup();
    act(() =>
      result.current.dispatch({
        type: "SET_ITEMS",
        items: [makeItem()],
        notes: "",
      }),
    );
    expect(localStorage.getItem("nom_draft_v1")).not.toBeNull();

    act(() => result.current.resetDraft());
    expect(localStorage.getItem("nom_draft_v1")).toBeNull();
  });
});
