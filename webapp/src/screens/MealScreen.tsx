import { useCallback, useEffect, useRef, useState } from "react";
import type { ChangeEvent, UIEvent } from "react";
import { api, type FrequentFood } from "../api/client";
import { useNav } from "../context/nav";
import { useDraft } from "../context/draft";
import { useBackButton } from "../hooks/useBackButton";
import {
  confClass,
  type Alternative,
  type MealDetail,
  type MealDetailItem,
} from "../types/api";

// The armed delete window for whole-meal delete: second tap within this ms confirms.
const ARM_MS = 3000;

// Portion stepper increment (grams). Mirrors ReviewScreen.
const STEP_G = 10;

// Debounce for food search inputs.
const SEARCH_DEBOUNCE_MS = 300;

// Undo window before a deferred item delete fires over the network.
const UNDO_MS = 5000;

// Meal-type options for the meta editor.
const MEAL_TYPES = ["Breakfast", "Lunch", "Dinner", "Snack"] as const;

// Working copy for the inline item editor.
type EditFields = {
  portion_g: number;
  kcal: string;
  protein_g: string;
  carb_g: string;
  fat_g: string;
  fiber_g: string;
};

const MACRO_FIELDS = ["kcal", "protein_g", "carb_g", "fat_g", "fiber_g"] as const;
type MacroField = (typeof MACRO_FIELDS)[number];

const MACRO_LABEL: Record<MacroField, string> = {
  kcal: "Calories",
  protein_g: "Protein g",
  carb_g: "Carbs g",
  fat_g: "Fat g",
  fiber_g: "Fiber g",
};

const round1 = (n: number) => Math.round(n * 10) / 10;

// Convert a stored macro number to a string for input fields.
const toStr = (n: number) => String(round1(n));

// Parse a numeric input string, flooring to 0.
const num = (s: string) => Math.max(0, parseFloat(s) || 0);

export default function MealScreen() {
  const { current, pop, canGoBack } = useNav();
  const { refreshToday } = useDraft();
  const id = current.params?.id as number;

  // Core meal state.
  const [meal, setMeal] = useState<MealDetail | null>(null);
  const [error, setError] = useState(false);
  const [srcs, setSrcs] = useState<string[]>([]);
  const [activeIdx, setActiveIdx] = useState(0);
  const photoScrollRef = useRef<HTMLDivElement | null>(null);

  // Whole-meal delete (two-tap arm pattern).
  const [armed, setArmed] = useState(false);
  const [delError, setDelError] = useState(false);
  const armTimer = useRef<number | undefined>(undefined);
  const deleting = useRef(false);

  // Per-item inline editor.
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editVals, setEditVals] = useState<EditFields | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState(false);

  // Change-food panel (inside the item editor).
  const [swapOpen, setSwapOpen] = useState(false);
  const [swapQuery, setSwapQuery] = useState("");
  const [swapAlts, setSwapAlts] = useState<Alternative[]>([]);
  const [swapLoading, setSwapLoading] = useState(false);
  const swapDebounce = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [swapBusy, setSwapBusy] = useState(false);

  // Deferred single-item delete + undo toast.
  // pendingDeleteId: the item being held for deletion.
  // savedItems: snapshot of items list before optimistic removal.
  const [pendingDeleteId, setPendingDeleteId] = useState<number | null>(null);
  const [savedItems, setSavedItems] = useState<MealDetailItem[]>([]);
  const [undoVisible, setUndoVisible] = useState(false);
  const undoTimer = useRef<number | undefined>(undefined);
  const itemDeleteInFlight = useRef(false);

  // Add-item sheet.
  const [addOpen, setAddOpen] = useState(false);
  const [addQuery, setAddQuery] = useState("");
  const [addAlts, setAddAlts] = useState<Alternative[]>([]);
  const [addLoading, setAddLoading] = useState(false);
  const addDebounce = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [usuals, setUsuals] = useState<FrequentFood[]>([]);
  const [usualsLoading, setUsualsLoading] = useState(false);
  const [addPortion, setAddPortion] = useState(100);
  const [addBusy, setAddBusy] = useState(false);
  const [addError, setAddError] = useState(false);

  // Split card.
  const [splitOpen, setSplitOpen] = useState(false);
  // 'rescale': PATCH the existing meal in place. 'split-into': create two separate logs.
  const [splitMode, setSplitMode] = useState<"rescale" | "split-into">("rescale");
  const [splitFraction, setSplitFraction] = useState(0.5);
  const [splitCustomN, setSplitCustomN] = useState("");
  const [splitBusy, setSplitBusy] = useState(false);
  const [splitError, setSplitError] = useState("");

  // Meta edit panel.
  const [metaOpen, setMetaOpen] = useState(false);
  const [metaTitle, setMetaTitle] = useState("");
  const [metaType, setMetaType] = useState<string>("");
  const [metaNotes, setMetaNotes] = useState("");
  const [metaBusy, setMetaBusy] = useState(false);
  const [metaError, setMetaError] = useState(false);

  // Re-log.
  const [relogBusy, setRelogBusy] = useState(false);

  // General toast (non-undo confirmations).
  const [toast, setToast] = useState<string | null>(null);
  const toastTimer = useRef<number | undefined>(undefined);

  useBackButton(canGoBack, pop);

  // Fetch the meal on mount.
  useEffect(() => {
    let alive = true;
    api
      .meal(id)
      .then((m) => {
        if (alive) setMeal(m);
      })
      .catch(() => {
        if (alive) setError(true);
      });
    return () => {
      alive = false;
    };
  }, [id]);

  // Blob-fetch photos: img elements cannot carry X-Init-Data, so fetch manually.
  useEffect(() => {
    if (!meal) return;
    const hashes: string[] = meal.image_hashes?.length
      ? meal.image_hashes
      : meal.image_hash
        ? [meal.image_hash]
        : [];
    if (!hashes.length) return;

    let alive = true;
    const urls: string[] = [];

    Promise.all(hashes.map((h) => api.image(h)))
      .then((fetched) => {
        if (!alive) {
          fetched.forEach((u) => URL.revokeObjectURL(u));
          return;
        }
        urls.push(...fetched);
        setSrcs(fetched);
      })
      .catch(() => {
        if (alive) setSrcs([]);
      });

    return () => {
      alive = false;
      urls.forEach((u) => URL.revokeObjectURL(u));
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [meal?.id]);

  // Seed meta-edit fields from the loaded meal.
  useEffect(() => {
    if (!meal) return;
    setMetaTitle(meal.title ?? "");
    setMetaType(meal.meal_type ?? "");
    setMetaNotes(meal.notes ?? "");
  }, [meal]);

  // Fetch usuals when the add-item sheet opens.
  useEffect(() => {
    if (!addOpen) return;
    setUsualsLoading(true);
    api
      .frequentFoods()
      .then(setUsuals)
      .catch(() => setUsuals([]))
      .finally(() => setUsualsLoading(false));
  }, [addOpen]);

  // Clear all timers on unmount.
  useEffect(() => {
    return () => {
      if (armTimer.current !== undefined) clearTimeout(armTimer.current);
      if (undoTimer.current !== undefined) clearTimeout(undoTimer.current);
      if (toastTimer.current !== undefined) clearTimeout(toastTimer.current);
      if (swapDebounce.current) clearTimeout(swapDebounce.current);
      if (addDebounce.current) clearTimeout(addDebounce.current);
    };
  }, []);

  // --------------------------------------------------------------------------
  // Toast helpers.
  // --------------------------------------------------------------------------

  const showToast = useCallback((msg: string, durationMs = 3500) => {
    setToast(msg);
    if (toastTimer.current !== undefined) clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), durationMs);
  }, []);

  // --------------------------------------------------------------------------
  // Whole-meal delete (two-tap arm).
  // --------------------------------------------------------------------------

  const clearArmTimer = useCallback(() => {
    if (armTimer.current !== undefined) {
      clearTimeout(armTimer.current);
      armTimer.current = undefined;
    }
  }, []);

  const onDeleteMeal = useCallback(async () => {
    if (!armed) {
      setArmed(true);
      setDelError(false);
      const hf = window.Telegram?.WebApp.HapticFeedback;
      if (hf?.impactOccurred) hf.impactOccurred("light");
      clearArmTimer();
      armTimer.current = window.setTimeout(() => setArmed(false), ARM_MS);
      return;
    }
    if (deleting.current) return;
    deleting.current = true;
    clearArmTimer();
    try {
      await api.deleteMeal(id);
      refreshToday();
      const hf = window.Telegram?.WebApp.HapticFeedback;
      if (hf?.notificationOccurred) hf.notificationOccurred("success");
      pop();
    } catch {
      setArmed(false);
      setDelError(true);
      deleting.current = false;
    }
  }, [armed, clearArmTimer, id, pop, refreshToday]);

  // --------------------------------------------------------------------------
  // Per-item inline editor.
  // --------------------------------------------------------------------------

  const closeEdit = useCallback(() => {
    setEditingId(null);
    setEditVals(null);
    setSaveError(false);
    setSaving(false);
    setSwapOpen(false);
    setSwapQuery("");
    setSwapAlts([]);
  }, []);

  const openEdit = useCallback((it: MealDetailItem) => {
    setEditingId(it.id);
    setEditVals({
      portion_g: it.portion_g,
      kcal: toStr(it.kcal),
      protein_g: toStr(it.protein_g),
      carb_g: toStr(it.carb_g),
      fat_g: toStr(it.fat_g),
      fiber_g: toStr(it.fiber_g),
    });
    setSaveError(false);
    setSwapOpen(false);
    setSwapQuery("");
    setSwapAlts([]);
  }, []);

  const stepPortion = useCallback((delta: number) => {
    setEditVals((v) => {
      if (!v) return v;
      const old = v.portion_g;
      const next = Math.max(0, old + delta);
      if (old > 0 && next > 0) {
        const s = next / old;
        const scale = (x: string) => String(round1((parseFloat(x) || 0) * s));
        return {
          portion_g: next,
          kcal: scale(v.kcal),
          protein_g: scale(v.protein_g),
          carb_g: scale(v.carb_g),
          fat_g: scale(v.fat_g),
          fiber_g: scale(v.fiber_g),
        };
      }
      return { ...v, portion_g: next };
    });
  }, []);

  const setMacro = useCallback((field: MacroField, value: string) => {
    setEditVals((v) => (v ? { ...v, [field]: value } : v));
  }, []);

  const saveEdit = useCallback(
    async (itemId: number) => {
      if (!meal || !editVals || saving) return;
      setSaving(true);
      setSaveError(false);
      try {
        const updated = await api.patchMealItem(meal.id, itemId, {
          portion_g: editVals.portion_g,
          kcal: num(editVals.kcal),
          protein_g: num(editVals.protein_g),
          carb_g: num(editVals.carb_g),
          fat_g: num(editVals.fat_g),
          fiber_g: num(editVals.fiber_g),
        });
        setMeal(updated);
        refreshToday();
        const hf = window.Telegram?.WebApp.HapticFeedback;
        if (hf?.notificationOccurred) hf.notificationOccurred("success");
        closeEdit();
      } catch {
        setSaveError(true);
        setSaving(false);
      }
    },
    [meal, editVals, saving, refreshToday, closeEdit],
  );

  // --------------------------------------------------------------------------
  // Change food (swap panel inside editor).
  // --------------------------------------------------------------------------

  const onSwapQuery = useCallback((q: string) => {
    setSwapQuery(q);
    if (swapDebounce.current) clearTimeout(swapDebounce.current);
    if (!q.trim()) {
      setSwapAlts([]);
      return;
    }
    swapDebounce.current = setTimeout(async () => {
      setSwapLoading(true);
      try {
        const results = await api.alternatives(q.trim());
        setSwapAlts(results);
      } catch {
        setSwapAlts([]);
      } finally {
        setSwapLoading(false);
      }
    }, SEARCH_DEBOUNCE_MS);
  }, []);

  const pickSwapAlt = useCallback(
    async (itemId: number, alt: Alternative) => {
      if (!meal || swapBusy) return;
      setSwapBusy(true);
      setSaveError(false);
      try {
        const updated = await api.patchMealItem(meal.id, itemId, {
          fdc_id: alt.fdc_id,
          portion_g: editVals?.portion_g ?? 100,
        });
        setMeal(updated);
        refreshToday();
        const hf = window.Telegram?.WebApp.HapticFeedback;
        if (hf?.notificationOccurred) hf.notificationOccurred("success");
        closeEdit();
      } catch {
        setSaveError(true);
      } finally {
        setSwapBusy(false);
      }
    },
    [meal, swapBusy, editVals, refreshToday, closeEdit],
  );

  const applySwapText = useCallback(
    async (itemId: number) => {
      const q = swapQuery.trim();
      if (!meal || !q || swapBusy) return;
      setSwapBusy(true);
      setSaveError(false);
      try {
        const updated = await api.patchMealItem(meal.id, itemId, {
          new_food: q,
          portion_g: editVals?.portion_g ?? 100,
        });
        setMeal(updated);
        refreshToday();
        const hf = window.Telegram?.WebApp.HapticFeedback;
        if (hf?.notificationOccurred) hf.notificationOccurred("success");
        closeEdit();
      } catch {
        setSaveError(true);
      } finally {
        setSwapBusy(false);
      }
    },
    [meal, swapQuery, swapBusy, editVals, refreshToday, closeEdit],
  );

  // --------------------------------------------------------------------------
  // Single-item delete with undo toast (deferred network call).
  // --------------------------------------------------------------------------

  const commitItemDelete = useCallback(
    async (itemId: number) => {
      if (!meal || itemDeleteInFlight.current) return;
      itemDeleteInFlight.current = true;
      setUndoVisible(false);
      setPendingDeleteId(null);
      try {
        const result = await api.deleteMealItem(meal.id, itemId);
        if ("deleted_meal" in result && result.deleted_meal) {
          // Last item was deleted; the server auto-deleted the meal.
          refreshToday();
          const hf = window.Telegram?.WebApp.HapticFeedback;
          if (hf?.notificationOccurred) hf.notificationOccurred("success");
          pop();
        } else {
          setMeal(result as MealDetail);
          refreshToday();
        }
      } catch {
        // Network failed: restore the saved items snapshot.
        setMeal((m) => m ? { ...m, items: savedItems } : m);
        showToast("Couldn't delete item, restored.");
      } finally {
        itemDeleteInFlight.current = false;
        setSavedItems([]);
      }
    },
    [meal, refreshToday, pop, savedItems, showToast],
  );

  const onDeleteItem = useCallback(
    (itemId: number) => {
      if (!meal) return;
      // Cancel any in-flight undo for a previous delete (commit it immediately).
      if (pendingDeleteId !== null && undoTimer.current !== undefined) {
        clearTimeout(undoTimer.current);
        commitItemDelete(pendingDeleteId);
      }
      // Optimistically remove the item.
      setSavedItems(meal.items);
      setMeal((m) => m ? { ...m, items: m.items.filter((it) => it.id !== itemId) } : m);
      setPendingDeleteId(itemId);
      setUndoVisible(true);
      const hf = window.Telegram?.WebApp.HapticFeedback;
      if (hf?.impactOccurred) hf.impactOccurred("light");
      // Start the deferred commit timer.
      if (undoTimer.current !== undefined) clearTimeout(undoTimer.current);
      undoTimer.current = window.setTimeout(() => commitItemDelete(itemId), UNDO_MS);
    },
    [meal, pendingDeleteId, commitItemDelete],
  );

  const undoItemDelete = useCallback(() => {
    if (undoTimer.current !== undefined) {
      clearTimeout(undoTimer.current);
      undoTimer.current = undefined;
    }
    // Restore the optimistically removed item.
    setMeal((m) => m ? { ...m, items: savedItems } : m);
    setPendingDeleteId(null);
    setSavedItems([]);
    setUndoVisible(false);
  }, [savedItems]);

  // --------------------------------------------------------------------------
  // Add-item sheet.
  // --------------------------------------------------------------------------

  const closeAddSheet = useCallback(() => {
    setAddOpen(false);
    setAddQuery("");
    setAddAlts([]);
    setUsuals([]);
    setAddPortion(100);
    setAddError(false);
  }, []);

  const onAddQuery = useCallback((q: string) => {
    setAddQuery(q);
    if (addDebounce.current) clearTimeout(addDebounce.current);
    if (!q.trim()) {
      setAddAlts([]);
      return;
    }
    addDebounce.current = setTimeout(async () => {
      setAddLoading(true);
      try {
        const results = await api.alternatives(q.trim());
        setAddAlts(results);
      } catch {
        setAddAlts([]);
      } finally {
        setAddLoading(false);
      }
    }, SEARCH_DEBOUNCE_MS);
  }, []);

  const pickAddAlt = useCallback(
    async (alt: Alternative) => {
      if (!meal || addBusy) return;
      setAddBusy(true);
      setAddError(false);
      try {
        const updated = await api.addMealItem(meal.id, {
          fdc_id: alt.fdc_id,
          portion_g: addPortion,
        });
        setMeal(updated);
        refreshToday();
        const hf = window.Telegram?.WebApp.HapticFeedback;
        if (hf?.notificationOccurred) hf.notificationOccurred("success");
        closeAddSheet();
      } catch {
        setAddError(true);
      } finally {
        setAddBusy(false);
      }
    },
    [meal, addBusy, addPortion, refreshToday, closeAddSheet],
  );

  const pickUsual = useCallback(
    async (f: FrequentFood) => {
      if (!meal || addBusy) return;
      setAddBusy(true);
      setAddError(false);
      try {
        const updated = await api.addMealItem(meal.id, {
          fdc_id: f.fdc_id,
          portion_g: f.avg_portion_g,
        });
        setMeal(updated);
        refreshToday();
        const hf = window.Telegram?.WebApp.HapticFeedback;
        if (hf?.notificationOccurred) hf.notificationOccurred("success");
        closeAddSheet();
      } catch {
        setAddError(true);
      } finally {
        setAddBusy(false);
      }
    },
    [meal, addBusy, refreshToday, closeAddSheet],
  );

  const addByText = useCallback(
    async (q: string) => {
      const name = q.trim();
      if (!meal || !name || addBusy) return;
      setAddBusy(true);
      setAddError(false);
      try {
        const updated = await api.addMealItem(meal.id, {
          new_food: name,
          portion_g: addPortion,
        });
        setMeal(updated);
        refreshToday();
        const hf = window.Telegram?.WebApp.HapticFeedback;
        if (hf?.notificationOccurred) hf.notificationOccurred("success");
        closeAddSheet();
      } catch {
        setAddError(true);
      } finally {
        setAddBusy(false);
      }
    },
    [meal, addBusy, addPortion, refreshToday, closeAddSheet],
  );

  // --------------------------------------------------------------------------
  // Split card.
  // --------------------------------------------------------------------------

  const applySplit = useCallback(async () => {
    if (!meal || splitBusy) return;
    if (splitFraction <= 0 || splitFraction > 1) {
      setSplitError("Fraction must be between 0 and 1.");
      return;
    }
    setSplitBusy(true);
    setSplitError("");
    try {
      if (splitMode === "rescale") {
        // In-place rescale: the meal stays, totals shrink.
        const updated = await api.splitMeal(meal.id, { fraction: splitFraction });
        setMeal(updated);
        refreshToday();
        setSplitOpen(false);
        const hf = window.Telegram?.WebApp.HapticFeedback;
        if (hf?.notificationOccurred) hf.notificationOccurred("success");
        showToast(`Meal rescaled to ${Math.round(splitFraction * 100)}%.`);
      } else {
        // Split into separate logs.
        const other = parseFloat((1 - splitFraction).toFixed(6));
        await api.splitMealInto(meal.id, { shares: [splitFraction, other] });
        refreshToday();
        const hf = window.Telegram?.WebApp.HapticFeedback;
        if (hf?.notificationOccurred) hf.notificationOccurred("success");
        pop(); // Navigate back to Today/Wall where the new entries are visible.
      }
    } catch {
      setSplitError("Split failed, please try again.");
    } finally {
      setSplitBusy(false);
    }
  }, [meal, splitBusy, splitFraction, splitMode, refreshToday, pop, showToast]);

  const applyCustomSplitN = useCallback(() => {
    const n = parseInt(splitCustomN, 10);
    if (!n || n < 2) return;
    setSplitFraction(parseFloat((1 / n).toFixed(6)));
    setSplitCustomN("");
  }, [splitCustomN]);

  // --------------------------------------------------------------------------
  // Meta edit.
  // --------------------------------------------------------------------------

  const saveMeta = useCallback(async () => {
    if (!meal || metaBusy) return;
    setMetaBusy(true);
    setMetaError(false);
    try {
      const updated = await api.patchMeal(meal.id, {
        title: metaTitle.trim() || undefined,
        meal_type: metaType || undefined,
        notes: metaNotes.trim() || undefined,
      });
      setMeal(updated);
      refreshToday();
      setMetaOpen(false);
    } catch {
      setMetaError(true);
    } finally {
      setMetaBusy(false);
    }
  }, [meal, metaBusy, metaTitle, metaType, metaNotes, refreshToday]);

  // --------------------------------------------------------------------------
  // Re-log.
  // --------------------------------------------------------------------------

  const onRelog = useCallback(async () => {
    if (!meal || relogBusy) return;
    setRelogBusy(true);
    try {
      await api.relogMeal(meal.id);
      refreshToday();
      const hf = window.Telegram?.WebApp.HapticFeedback;
      if (hf?.notificationOccurred) hf.notificationOccurred("success");
      showToast("Logged again for today.");
    } catch {
      showToast("Couldn't relog, please try again.");
    } finally {
      setRelogBusy(false);
    }
  }, [meal, relogBusy, refreshToday, showToast]);

  // --------------------------------------------------------------------------
  // Render: loading / error states.
  // --------------------------------------------------------------------------

  if (error) {
    return (
      <div className="empty" onClick={pop} style={{ cursor: "pointer" }}>
        Couldn't load this meal. Tap to go back.
      </div>
    );
  }

  if (!meal) {
    return (
      <div style={{ flex: 1 }}>
        <div
          className="skeleton"
          style={{ width: "100%", aspectRatio: "1", borderRadius: 0 }}
        />
        <div className="mdtot">
          <div className="skeleton" style={{ height: 30, width: 120 }} />
        </div>
      </div>
    );
  }

  // --------------------------------------------------------------------------
  // Render.
  // --------------------------------------------------------------------------

  const dt = new Date(meal.logged_at);
  const dayLabel = dt.toLocaleDateString([], {
    weekday: "short",
    day: "numeric",
    month: "short",
  });
  const time = dt.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

  return (
    <div style={{ flex: 1, overflowY: "auto", paddingBottom: undoVisible ? 72 : 0 }}>
      {/* ---------- Hero photo strip ---------- */}
      <div className="mdhero">
        {srcs.length === 0 ? (
          <div className="mdphoto" />
        ) : srcs.length === 1 ? (
          <img className="mdphoto" src={srcs[0]} alt="" />
        ) : (
          <div
            className="photoscroll"
            ref={photoScrollRef}
            onScroll={(e: UIEvent<HTMLDivElement>) => {
              const el = e.currentTarget;
              setActiveIdx(Math.round(el.scrollLeft / el.clientWidth));
            }}
          >
            {srcs.map((s, i) => (
              <img key={i} className="mdphoto" src={s} alt="" />
            ))}
          </div>
        )}
        {srcs.length > 1 && (
          <div className="photodots">
            {srcs.map((_, i) => (
              <div key={i} className={`photodot${i === activeIdx ? " active" : ""}`} />
            ))}
          </div>
        )}
        <div className="mdgrad">
          <div style={{ display: "flex", alignItems: "flex-end", gap: 6 }}>
            <div style={{ flex: 1 }}>
              <div className="mdtitle">{meal.title}</div>
              <div className="mdtime">
                {dayLabel} · {time}
                {meal.meal_type ? ` · ${meal.meal_type}` : ""}
              </div>
            </div>
            {/* Tap to edit meta (title / type / notes). */}
            <button
              type="button"
              className="editbtn"
              style={{ color: "rgba(255,255,255,0.75)", flexShrink: 0, marginBottom: 2 }}
              onClick={() => setMetaOpen((o) => !o)}
              aria-label="Edit meal details"
              title="Edit name, type, and notes"
            >
              ✎
            </button>
          </div>
        </div>
      </div>

      {/* ---------- Meta edit panel ---------- */}
      {metaOpen && (
        <div className="card" style={{ margin: "0 0 0", borderRadius: 0, borderTop: "1px solid var(--sep)" }}>
          <div style={{ display: "flex", flexDirection: "column", gap: 10, padding: "12px 16px" }}>
            <div className="merow">
              <span className="melabel">Meal name</span>
              <input
                className="meinput"
                type="text"
                placeholder="e.g. Post-workout lunch"
                value={metaTitle}
                onChange={(e: ChangeEvent<HTMLInputElement>) => setMetaTitle(e.target.value)}
              />
            </div>
            <div>
              <div className="melabel" style={{ marginBottom: 6 }}>Type</div>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                {MEAL_TYPES.map((t) => (
                  <button
                    key={t}
                    type="button"
                    className={`portchip${metaType === t ? " active" : ""}`}
                    onClick={() => setMetaType(metaType === t ? "" : t)}
                  >
                    {t}
                  </button>
                ))}
              </div>
            </div>
            <div className="merow">
              <span className="melabel">Notes</span>
              <textarea
                className="meinput"
                rows={2}
                placeholder="Any notes about this meal..."
                value={metaNotes}
                style={{ resize: "none", fontFamily: "inherit" }}
                onChange={(e: ChangeEvent<HTMLTextAreaElement>) => setMetaNotes(e.target.value)}
              />
            </div>
            {metaError && (
              <div className="delerr">Couldn't save. Tap Save to retry.</div>
            )}
            <div style={{ display: "flex", gap: 8 }}>
              <button
                type="button"
                className="medone"
                style={{ flex: 1, background: "var(--card2)", color: "var(--text2)" }}
                onClick={() => { setMetaOpen(false); setMetaError(false); }}
              >
                Cancel
              </button>
              <button
                type="button"
                className="medone"
                style={{ flex: 2 }}
                disabled={metaBusy}
                onClick={saveMeta}
              >
                {metaBusy ? "Saving..." : "Save"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* ---------- Macro totals ---------- */}
      <div className="mdtot">
        <b>{Math.round(meal.total_kcal)}</b>
        <span>kcal total</span>
      </div>

      <div className="mdmac">
        <div className="mdmpill p">
          <b>{Math.round(meal.total_protein_g)}g</b>
          <span>protein</span>
        </div>
        <div className="mdmpill c">
          <b>{Math.round(meal.total_carb_g)}g</b>
          <span>carbs</span>
        </div>
        <div className="mdmpill f">
          <b>{Math.round(meal.total_fat_g)}g</b>
          <span>fat</span>
        </div>
        <div className="mdmpill fib">
          <b>{Math.round(meal.total_fiber_g)}g</b>
          <span>fiber</span>
        </div>
      </div>

      {/* ---------- Items list ---------- */}
      <div className="sec">
        {meal.items.length} item{meal.items.length === 1 ? "" : "s"}, tap ✎ to edit
      </div>

      {meal.items.map((it) => (
        <div key={it.id}>
          <div className="itemrow">
            <span className={`chip chip-${confClass(it.confidence)}`}>
              {Math.round(it.confidence * 100)}%
            </span>
            <span className="iname">{it.food}</span>
            <span className="ik">{Math.round(it.kcal)}</span>
            <button
              type="button"
              className="editbtn"
              onClick={() => (editingId === it.id ? closeEdit() : openEdit(it))}
              aria-label="Edit item"
              title="Edit portion and macros"
            >
              ✎
            </button>
            <button
              type="button"
              className="xbtn"
              onClick={() => onDeleteItem(it.id)}
              aria-label="Delete item"
              title="Delete this item"
            >
              ✕
            </button>
          </div>

          {editingId === it.id && editVals && (
            <div className="macroeditor">
              {/* Portion stepper */}
              <div className="stepper" style={{ gridColumn: "1 / -1" }}>
                <button
                  type="button"
                  className="stepbtn"
                  onClick={() => stepPortion(-STEP_G)}
                  aria-label="Decrease portion"
                >
                  −
                </button>
                <span className="stepval">{editVals.portion_g} g</span>
                <button
                  type="button"
                  className="stepbtn"
                  onClick={() => stepPortion(STEP_G)}
                  aria-label="Increase portion"
                >
                  +
                </button>
              </div>

              {/* Macro override fields */}
              {MACRO_FIELDS.map((field) => (
                <div className="merow" key={field}>
                  <span className="melabel">{MACRO_LABEL[field]}</span>
                  <input
                    className="meinput"
                    type="number"
                    inputMode="decimal"
                    min={0}
                    value={editVals[field]}
                    onChange={(e: ChangeEvent<HTMLInputElement>) =>
                      setMacro(field, e.target.value)
                    }
                  />
                </div>
              ))}

              {/* Change-food toggle */}
              <div style={{ gridColumn: "1 / -1", marginTop: 4 }}>
                <button
                  type="button"
                  className="altchip"
                  style={{ width: "100%", justifyContent: "center" }}
                  onClick={() => { setSwapOpen((o) => !o); setSwapQuery(""); setSwapAlts([]); }}
                >
                  {swapOpen ? "Cancel food change" : "Change food ▾"}
                </button>
              </div>

              {swapOpen && (
                <div style={{ gridColumn: "1 / -1", display: "flex", flexDirection: "column", gap: 8 }}>
                  <input
                    className="suggestinput"
                    placeholder="Search USDA database..."
                    value={swapQuery}
                    autoFocus
                    onChange={(e: ChangeEvent<HTMLInputElement>) => onSwapQuery(e.target.value)}
                  />
                  {swapLoading && (
                    <div style={{ fontSize: 12, color: "var(--text2)" }}>Searching...</div>
                  )}
                  {swapAlts.length > 0 && (
                    <div className="altrow" style={{ flexWrap: "wrap" }}>
                      {swapAlts.map((a) => (
                        <button
                          type="button"
                          key={a.fdc_id}
                          className="altchip"
                          disabled={swapBusy}
                          onClick={() => pickSwapAlt(it.id, a)}
                        >
                          {a.food}
                          <span className="ak">{Math.round(a.per100g.kcal)}/100g</span>
                        </button>
                      ))}
                    </div>
                  )}
                  {swapQuery.trim() && !swapLoading && (
                    <button
                      type="button"
                      className="altchip suggest"
                      disabled={swapBusy}
                      onClick={() => applySwapText(it.id)}
                    >
                      {swapBusy ? "Resolving..." : `Use "${swapQuery.trim()}" (AI resolve)`}
                    </button>
                  )}
                </div>
              )}

              {saveError && (
                <div className="delerr" style={{ gridColumn: "1 / -1" }}>
                  Couldn't save. Tap Save to retry.
                </div>
              )}
              <button
                type="button"
                className="medone"
                style={{ gridColumn: "1 / -1" }}
                disabled={saving || swapBusy}
                onClick={() => saveEdit(it.id)}
              >
                {saving ? "Saving..." : "Save"}
              </button>
            </div>
          )}
        </div>
      ))}

      {/* ---------- Add item ---------- */}
      <div
        style={{
          borderTop: meal.items.length > 0 ? "1px solid var(--sep)" : "none",
          margin: "0 16px",
          paddingTop: 10,
          paddingBottom: 10,
        }}
      >
        {!addOpen ? (
          <button
            type="button"
            className="altchip suggest"
            style={{ width: "100%", justifyContent: "center" }}
            onClick={() => setAddOpen(true)}
          >
            + Add food
          </button>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {/* Portion for the item being added */}
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <span className="melabel" style={{ flexShrink: 0 }}>Portion</span>
              <div className="stepper" style={{ flex: 1 }}>
                <button
                  type="button"
                  className="stepbtn"
                  onClick={() => setAddPortion((p) => Math.max(10, p - STEP_G))}
                >
                  −
                </button>
                <span className="stepval">{addPortion} g</span>
                <button
                  type="button"
                  className="stepbtn"
                  onClick={() => setAddPortion((p) => p + STEP_G)}
                >
                  +
                </button>
              </div>
            </div>
            {/* Portion presets */}
            <div className="portpresets">
              {[50, 100, 150, 200, 300].map((g) => (
                <button
                  key={g}
                  type="button"
                  className={`portchip${addPortion === g ? " active" : ""}`}
                  onClick={() => setAddPortion(g)}
                >
                  {g}g
                </button>
              ))}
            </div>

            {/* Usuals */}
            {usualsLoading && (
              <div style={{ fontSize: 12, color: "var(--text2)" }}>Loading your usuals...</div>
            )}
            {!usualsLoading && usuals.length > 0 && (
              <div>
                <div style={{ fontSize: 11, color: "var(--text2)", marginBottom: 4 }}>Your usuals</div>
                <div className="altrow" style={{ flexWrap: "wrap" }}>
                  {usuals.map((f) => (
                    <button
                      type="button"
                      key={f.fdc_id}
                      className="altchip"
                      disabled={addBusy}
                      onClick={() => pickUsual(f)}
                    >
                      {f.name}
                      <span className="ak">{Math.round(f.avg_portion_g)}g avg</span>
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* Search */}
            <div style={{ display: "flex", gap: 6 }}>
              <input
                className="suggestinput"
                placeholder="Search for a food..."
                value={addQuery}
                autoFocus={!usuals.length}
                onChange={(e: ChangeEvent<HTMLInputElement>) => onAddQuery(e.target.value)}
              />
              <button
                type="button"
                className="stepbtn"
                onClick={closeAddSheet}
                aria-label="Close"
              >
                ✕
              </button>
            </div>
            {addLoading && (
              <div style={{ fontSize: 12, color: "var(--text2)" }}>Searching...</div>
            )}
            {addAlts.length > 0 && (
              <div className="altrow" style={{ flexWrap: "wrap" }}>
                {addAlts.map((a) => (
                  <button
                    type="button"
                    key={a.fdc_id}
                    className="altchip"
                    disabled={addBusy}
                    onClick={() => pickAddAlt(a)}
                  >
                    {a.food}
                    <span className="ak">{Math.round(a.per100g.kcal)}/100g</span>
                  </button>
                ))}
              </div>
            )}
            {addQuery.trim() && !addLoading && (
              <button
                type="button"
                className="altchip suggest"
                style={{ alignSelf: "flex-start" }}
                disabled={addBusy}
                onClick={() => addByText(addQuery)}
              >
                {addBusy ? "Adding..." : `Use "${addQuery.trim()}" as typed`}
              </button>
            )}
            {addError && (
              <div className="delerr">Couldn't add item. Try again.</div>
            )}
          </div>
        )}
      </div>

      {/* ---------- Split card ---------- */}
      <div className="card splitcard" style={{ margin: "0 0 0" }}>
        <div className="splitrow">
          <span className="splittitle">Split this meal</span>
          <button
            type="button"
            className="altchip"
            onClick={() => setSplitOpen((o) => !o)}
          >
            {splitOpen ? "Done" : "Set split"}
          </button>
        </div>

        {splitOpen && (
          <div className="splitpanel">
            {/* Mode toggle */}
            <div style={{ display: "flex", gap: 8, marginBottom: 4 }}>
              <button
                type="button"
                className={`portchip${splitMode === "rescale" ? " active" : ""}`}
                onClick={() => setSplitMode("rescale")}
              >
                Rescale this meal
              </button>
              <button
                type="button"
                className={`portchip${splitMode === "split-into" ? " active" : ""}`}
                onClick={() => setSplitMode("split-into")}
              >
                Separate logs
              </button>
            </div>
            <div style={{ fontSize: 12, color: "var(--text2)", marginBottom: 10 }}>
              {splitMode === "rescale"
                ? "Shrinks this meal's totals by your share. Good for removing your portion from a shared dish."
                : "Creates two separate log entries from this meal. Both appear in Today and the photo wall."}
            </div>

            {/* Preset fractions */}
            <div className="splitpresets">
              {[1, 2, 3, 4].map((n) => {
                const frac = parseFloat((1 / n).toFixed(6));
                return (
                  <button
                    key={n}
                    type="button"
                    className={`altchip${splitFraction === frac ? " suggest" : ""}`}
                    onClick={() => setSplitFraction(frac)}
                  >
                    {n === 1 ? "Whole" : n === 2 ? "½" : n === 3 ? "⅓" : "¼"}
                  </button>
                );
              })}
            </div>

            {/* Custom ÷N */}
            <div className="splitcustom" style={{ marginTop: 8 }}>
              <span className="melabel">Divide by</span>
              <input
                className="meinput"
                type="number"
                inputMode="numeric"
                min={2}
                placeholder="e.g. 5"
                value={splitCustomN}
                onChange={(e: ChangeEvent<HTMLInputElement>) => setSplitCustomN(e.target.value)}
                style={{ width: 64 }}
              />
              <button type="button" className="medone" onClick={applyCustomSplitN}>
                Apply
              </button>
            </div>

            <div style={{ fontSize: 13, margin: "10px 0 4px", color: "var(--text2)" }}>
              Your share: <b style={{ color: "var(--text)" }}>{Math.round(splitFraction * 100)}%</b>
              {" "}({Math.round(meal.total_kcal * splitFraction)} kcal)
            </div>

            {splitError && <div className="delerr">{splitError}</div>}

            <button
              type="button"
              className="medone"
              style={{ marginTop: 8, width: "100%" }}
              disabled={splitBusy || splitFraction <= 0 || splitFraction > 1}
              onClick={applySplit}
            >
              {splitBusy
                ? "Splitting..."
                : splitMode === "rescale"
                  ? `Rescale to ${Math.round(splitFraction * 100)}%`
                  : `Create 2 logs`}
            </button>
          </div>
        )}
      </div>

      {/* ---------- Re-log ---------- */}
      <div style={{ margin: "12px 16px 4px" }}>
        <button
          type="button"
          className="altchip"
          style={{ width: "100%", justifyContent: "center", opacity: relogBusy ? 0.6 : 1 }}
          disabled={relogBusy}
          onClick={onRelog}
        >
          {relogBusy ? "Logging..." : "Log again today"}
        </button>
      </div>

      {/* ---------- General toast (non-undo) ---------- */}
      {toast && (
        <div className="toast" role="status">
          {toast}
        </div>
      )}

      {/* ---------- Whole-meal delete ---------- */}
      <div style={{ margin: "16px 16px 0" }}>
        {delError && (
          <div className="delerr">Couldn't delete. Tap to try again.</div>
        )}
        {meal.notes && (
          <div style={{ fontSize: 13, color: "var(--text2)", marginBottom: 10, fontStyle: "italic" }}>
            "{meal.notes}"
          </div>
        )}
        <button
          className={armed ? "delbtn armed" : "delbtn"}
          style={{ marginBottom: 16 }}
          onClick={onDeleteMeal}
        >
          {armed ? "Tap again to delete meal" : "Delete this meal"}
        </button>
      </div>

      {/* ---------- Undo toast (item delete) ---------- */}
      {undoVisible && (
        <div className="toast toastundo" role="status">
          <span>Item removed</span>
          <button type="button" className="toastundobtn" onClick={undoItemDelete}>
            Undo
          </button>
        </div>
      )}
    </div>
  );
}
