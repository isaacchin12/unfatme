/**
 * Client-owned draft state for the snap-to-log flow.
 *
 * The reducer mirrors the backend `apply_correction` precedence exactly, so a
 * correction never round-trips to the server (except a typed food name, which
 * is checked against what /api/confirm will log). Macros are NOT stored per item:
 * every display value is derived from `per100g * portion_g / 100` via
 * `displayMacro`. The per100g block is normally display only, see the macro
 * contract in types/api.ts.
 *
 * Splitting: each item carries an optional `share` fraction (undefined = 1.0).
 * effectivePortion(it) returns `portion_g * share` and is used for totals,
 * per-row display, and the portion_g posted to /api/confirm -- baking in the
 * split at log time, mirroring the bot's effective_estimate approach.
 */
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { api } from "../api/client";
import {
  displayMacro,
  type Alternative,
  type ConfirmItem,
  type MacroTotals,
  type MealItem,
  type Per100g,
} from "../types/api";

// Smallest portion the stepper / reducer will accept.
export const MIN_PORTION_G = 10;

// Max photos in one multi-shot album.
const MAX_PHOTOS = 3;

// A draft item is a wire MealItem plus its (optionally pre-fetched) swap candidates.
export interface DraftItem extends MealItem {
  alts?: Alternative[];
  macroOverride?: boolean; // user manually set macro values; per100g is authoritative
  share?: number;          // fraction the user keeps (undefined = 1.0, no split)
  // A typed name whose logged macros are not settled yet. Blocks Log.
  typed?: "checking" | "unmatched";
}

const ZERO_PER100G: Per100g = { kcal: 0, protein_g: 0, carb_g: 0, fat_g: 0, fiber_g: 0 };

/**
 * The effective gram count posted to /api/confirm, factoring in the share.
 * The stepper always edits the base portion_g; this applies the share at the
 * last moment (totals, row display, confirm payload) so reset is always lossless.
 */
export function effectivePortion(it: DraftItem): number {
  return it.portion_g * (it.share ?? 1);
}

/** Human-readable split badge, mirroring calorie_pipeline.split_badge. */
export function splitBadge(items: DraftItem[]): string | null {
  const shares = items.map((it) => it.share ?? 1);
  if (shares.every((s) => s === 1)) return null;
  const first = shares[0];
  const allEqual = shares.every((s) => s === first);
  if (allEqual && first > 0 && first <= 1) {
    const n = Math.round(1 / first);
    return `÷${n} (your share)`;
  }
  return "per-item split";
}

interface DraftState {
  items: DraftItem[];
  notes: string;
  analysisKey?: string;
}

// Bumping the version invalidates any draft serialized under an older shape.
const DRAFT_KEY = "nom_draft_v1";

const EMPTY_DRAFT: DraftState = { items: [], notes: "" };

// Restore a half-corrected draft across reloads. capturePhotos hold File objects
// that cannot be serialized, so only items + notes are persisted and photos
// always restore empty. A stored draft with no items is treated as no draft.
function loadDraft(): DraftState {
  try {
    const raw = localStorage.getItem(DRAFT_KEY);
    if (!raw) return EMPTY_DRAFT;
    const parsed = JSON.parse(raw) as Partial<DraftState>;
    if (Array.isArray(parsed.items) && parsed.items.length > 0) {
      return { items: parsed.items, notes: parsed.notes ?? "", analysisKey: parsed.analysisKey };
    }
  } catch {
    // Corrupt or unavailable storage: fall back to an empty draft.
  }
  return EMPTY_DRAFT;
}

export type DraftAction =
  | { type: "SET_ITEMS"; items: DraftItem[]; notes: string; analysisKey?: string }
  | { type: "UPDATE_PORTION"; index: number; portion_g: number }
  | {
      type: "SWAP_ITEM";
      index: number;
      fdc_id: number;
      food: string;
      per100g: Per100g;
      source: string;
    }
  | { type: "SET_CUSTOM"; index: number; food: string }
  | { type: "TYPED_RESOLVED"; food: string; exhausted: boolean; match: MealItem | null }
  | { type: "SET_MACROS"; index: number; per100g: Per100g }
  | { type: "SET_ALTS"; index: number; alts: Alternative[] }
  | { type: "REMOVE_ITEM"; index: number }
  | { type: "ADD_ITEM"; item: DraftItem }
  // Splitting actions (no backend involvement -- share is baked into portion_g at confirm)
  | { type: "SET_MEAL_SHARE"; share: number }   // covers presets + custom +N + ratio
  | { type: "SET_ITEM_SHARE"; index: number; share: number }
  | { type: "RESET_SHARES" };

function reducer(state: DraftState, action: DraftAction): DraftState {
  switch (action.type) {
    case "SET_ITEMS":
      return { items: action.items, notes: action.notes, analysisKey: action.analysisKey };

    case "UPDATE_PORTION": {
      // Portion-only change: clamp to the floor, keep per100g/fdc_id/source/bbox.
      // Display macros rescale in the derived totals (and per-row render) via
      // displayMacro(per100g.x, portion_g); nothing else changes here.
      const portion_g = Math.max(MIN_PORTION_G, Math.round(action.portion_g));
      return {
        ...state,
        items: state.items.map((it, i) =>
          i === action.index ? { ...it, portion_g } : it,
        ),
      };
    }

    case "SWAP_ITEM":
      // User picked a real USDA alternative: pin fdc_id, confidence 1.0,
      // source "usda", adopt its per100g, clear alts. KEEP bbox (the box on the
      // photo did not move, it is display metadata not identity).
      return {
        ...state,
        items: state.items.map((it, i) =>
          i === action.index
            ? {
                ...it,
                fdc_id: action.fdc_id,
                food: action.food,
                per100g: action.per100g,
                source: action.source,
                confidence: 1.0,
                analysis_item_index: undefined,
                alts: undefined,
                typed: undefined,
              }
            : it,
        ),
      };

    case "SET_CUSTOM":
      // Free-text correction: source "manual", confidence 1.0, drop fdc_id so
      // /api/confirm resolves by name. Keep existing per100g for display until
      // TYPED_RESOLVED. Macros the user set themselves stay authoritative.
      return {
        ...state,
        items: state.items.map((it, i) =>
          i === action.index
            ? {
                ...it,
                food: action.food,
                source: "manual",
                confidence: 1.0,
                fdc_id: null,
                analysis_item_index: undefined,
                alts: undefined,
                typed: it.macroOverride ? undefined : "checking",
              }
            : it,
        ),
      };

    case "SET_MACROS":
      // User directly edited macro numbers. Store as updated per100g so the
      // existing displayMacro scaling path is unchanged. macroOverride tells
      // confirmItems() to pass per100g through to the server bypass path.
      return {
        ...state,
        items: state.items.map((it, i) =>
          i === action.index
            ? {
                ...it,
                per100g: action.per100g,
                macroOverride: true,
                confidence: 1.0,
                analysis_item_index: undefined,
                typed: undefined,
              }
            : it,
        ),
      };

    case "TYPED_RESOLVED":
      // Keyed by name, so a removed or re-renamed item ignores a late reply.
      return {
        ...state,
        items: state.items.map((it) => {
          if (it.typed !== "checking" || it.food !== action.food) return it;
          if (!action.exhausted) return { ...it, typed: undefined };
          const m = action.match;
          if (!m) return { ...it, per100g: ZERO_PER100G, typed: "unmatched" };
          return {
            ...it,
            food: m.food,
            fdc_id: m.fdc_id,
            per100g: m.per100g,
            source: m.source,
            confidence: 1.0,
            typed: undefined,
          };
        }),
      };

    case "SET_ALTS":
      return {
        ...state,
        items: state.items.map((it, i) =>
          i === action.index ? { ...it, alts: action.alts } : it,
        ),
      };

    case "REMOVE_ITEM":
      return {
        ...state,
        items: state.items.filter((_, i) => i !== action.index),
      };

    case "ADD_ITEM":
      return { ...state, items: [...state.items, action.item] };

    // --- Splitting ---

    case "SET_MEAL_SHARE":
      // Apply the same share to every item. Covers presets (1/2, 1/3, 1/4),
      // custom /N (1/n), and uneven ratio a/(a+b). Mirrors bot splm/splc/splr.
      return {
        ...state,
        items: state.items.map((it) => ({ ...it, share: action.share })),
      };

    case "SET_ITEM_SHARE":
      // Per-item share: only the targeted index changes. Mirrors bot shitem.
      return {
        ...state,
        items: state.items.map((it, i) =>
          i === action.index ? { ...it, share: action.share } : it,
        ),
      };

    case "RESET_SHARES":
      // Remove share from every item, restoring full portions. Mirrors bot splx.
      return {
        ...state,
        items: state.items.map(({ share: _s, ...rest }) => rest),
      };

    default:
      return state;
  }
}

interface DraftValue {
  items: DraftItem[];
  notes: string;
  analysisKey?: string;
  dispatch: (action: DraftAction) => void;
  totals: MacroTotals;
  confirmItems: () => ConfirmItem[];

  // Capture album (shared by /api/detect send and /api/confirm re-send).
  capturePhotos: File[];
  addPhotos: (files: File[]) => void;
  removePhoto: (index: number) => void;
  clearPhotos: () => void;
  // Clear both capturePhotos and draft items in one call (use on FAB entry and post-confirm).
  resetDraft: () => void;

  // Bumped after a successful confirm so TodayScreen re-fetches.
  todayVersion: number;
  refreshToday: () => void;
}

const DraftContext = createContext<DraftValue | undefined>(undefined);

export function DraftProvider({ children }: { children: ReactNode }) {
  const [state, dispatch] = useReducer(reducer, undefined, loadDraft);
  const [capturePhotos, setCapturePhotos] = useState<File[]>([]);
  const [todayVersion, setTodayVersion] = useState(0);

  // Persist items + notes after every change. An empty draft (post confirm or
  // reset) clears the key so a reload does not resurrect a logged meal.
  useEffect(() => {
    try {
      if (state.items.length > 0) {
        localStorage.setItem(DRAFT_KEY, JSON.stringify(state));
      } else {
        localStorage.removeItem(DRAFT_KEY);
      }
    } catch {
      // Storage unavailable (private mode, quota): persistence is best-effort.
    }
  }, [state]);

  // Ask the server what each newly typed name will log as.
  const inFlight = useRef(new Set<string>());
  useEffect(() => {
    for (const { typed, food } of state.items) {
      if (typed !== "checking" || inFlight.current.has(food)) continue;
      inFlight.current.add(food);
      api
        .resolveTyped(food)
        .then((r) => dispatch({ type: "TYPED_RESOLVED", food, ...r }))
        // Stays "checking" (Log blocked), retried on the next draft change.
        .catch(() => {})
        .finally(() => inFlight.current.delete(food));
    }
  }, [state.items]);

  const addPhotos = useCallback((files: File[]) => {
    // Cap at MAX_PHOTOS. Existing photos win, overflow is rejected. Slicing from
    // the front keeps the already-selected photos and drops the surplus.
    setCapturePhotos((prev) => [...prev, ...files].slice(0, MAX_PHOTOS));
  }, []);

  const removePhoto = useCallback(
    (index: number) =>
      setCapturePhotos((prev) => prev.filter((_, i) => i !== index)),
    [],
  );

  const clearPhotos = useCallback(() => setCapturePhotos([]), []);

  const resetDraft = useCallback(() => {
    setCapturePhotos([]);
    dispatch({ type: "SET_ITEMS", items: [], notes: "" });
  }, []);

  const refreshToday = useCallback(() => setTodayVersion((v) => v + 1), []);

  // Totals use effectivePortion so the ring reflects the shared portion.
  const totals = useMemo<MacroTotals>(
    () =>
      state.items.reduce<MacroTotals>(
        (acc, it) => {
          const ep = effectivePortion(it);
          return {
            kcal: acc.kcal + displayMacro(it.per100g.kcal, ep),
            protein_g: acc.protein_g + displayMacro(it.per100g.protein_g, ep),
            carb_g: acc.carb_g + displayMacro(it.per100g.carb_g, ep),
            fat_g: acc.fat_g + displayMacro(it.per100g.fat_g, ep),
            fiber_g: (acc.fiber_g ?? 0) + displayMacro(it.per100g.fiber_g, ep),
          };
        },
        { kcal: 0, protein_g: 0, carb_g: 0, fat_g: 0, fiber_g: 0 },
      ),
    [state.items],
  );

  const confirmItems = useCallback(
    (): ConfirmItem[] =>
      state.items.map((it) => ({
        food: it.food,
        // Bake in the share here: server resolves macros from portion_g, so
        // scaling it is the exact equivalent of bot's effective_estimate.
        portion_g: Math.max(1, Math.round(effectivePortion(it))),
        confidence: it.confidence,
        source: it.source,
        fdc_id: it.fdc_id,
        analysis_item_index: it.analysis_item_index,
        // Past the free limit the server cannot re-estimate, so send estimated
        // and unmatched macros back as shown. A typed rename turns source
        // "manual" and drops them.
        ...(it.macroOverride || it.source === "estimate" || it.source === "unmatched"
          ? { per100g: it.per100g }
          : {}),
        ...(it.macroOverride ? { macro_override: true } : {}),
      })),
    [state.items],
  );

  const value = useMemo<DraftValue>(
    () => ({
      items: state.items,
      notes: state.notes,
      analysisKey: state.analysisKey,
      dispatch,
      totals,
      confirmItems,
      capturePhotos,
      addPhotos,
      removePhoto,
      clearPhotos,
      resetDraft,
      todayVersion,
      refreshToday,
    }),
    [
      state.items,
      state.notes,
      state.analysisKey,
      totals,
      confirmItems,
      capturePhotos,
      addPhotos,
      removePhoto,
      clearPhotos,
      resetDraft,
      todayVersion,
      refreshToday,
    ],
  );

  return <DraftContext.Provider value={value}>{children}</DraftContext.Provider>;
}

export function useDraft(): DraftValue {
  const ctx = useContext(DraftContext);
  if (!ctx) throw new Error("useDraft must be used within a DraftProvider");
  return ctx;
}
