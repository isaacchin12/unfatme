import {
  useCallback,
  useEffect,
  useReducer,
  useRef,
  useState,
  type ChangeEvent,
} from "react";
import { api } from "../api/client";
import { useNav } from "../context/nav";
import { useBackButton } from "../hooks/useBackButton";
import { useMainButton } from "../hooks/useMainButton";
import { displayMacro } from "../types/api";
import type { Alternative, Per100g, SavedMealItemRequest } from "../types/api";

// Two-tap delete window, mirrors MealScreen.
const ARM_MS = 3000;

// ---------- Local state types ----------

interface EditItem {
  name: string;
  fdc_id: number | null;
  portion_g: number;
  per100g: Per100g;
  macro_override: boolean;
  source: string;
}

type EditAction =
  | { type: "SET_ITEMS"; items: EditItem[] }
  | { type: "ADD_USDA"; alt: Alternative }
  | { type: "ADD_MANUAL"; name: string; per100g: Per100g }
  | { type: "UPDATE_PORTION"; index: number; portion_g: number }
  | { type: "SET_MACROS"; index: number; per100g: Per100g }
  | { type: "REMOVE"; index: number };

const MIN_G = 10;

function reducer(state: EditItem[], action: EditAction): EditItem[] {
  switch (action.type) {
    case "SET_ITEMS":
      return action.items;
    case "ADD_USDA":
      return [
        ...state,
        {
          name: action.alt.food,
          fdc_id: action.alt.fdc_id,
          portion_g: 100,
          per100g: action.alt.per100g,
          macro_override: false,
          source: action.alt.source,
        },
      ];
    case "ADD_MANUAL":
      return [
        ...state,
        {
          name: action.name,
          fdc_id: null,
          portion_g: 100,
          per100g: action.per100g,
          macro_override: true,
          source: "manual",
        },
      ];
    case "UPDATE_PORTION":
      return state.map((it, i) =>
        i === action.index
          ? { ...it, portion_g: Math.max(MIN_G, Math.round(action.portion_g)) }
          : it,
      );
    case "SET_MACROS":
      return state.map((it, i) =>
        i === action.index ? { ...it, per100g: action.per100g, macro_override: true } : it,
      );
    case "REMOVE":
      return state.filter((_, i) => i !== action.index);
    default:
      return state;
  }
}

// ---------- Component ----------

export default function SavedMealEditScreen() {
  const { pop, current, canGoBack } = useNav();
  const editId = current.params?.id as number | undefined;
  const isEdit = editId !== undefined;

  const [items, dispatch] = useReducer(reducer, []);
  const [mealName, setMealName] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const [armed, setArmed] = useState(false);
  const [delError, setDelError] = useState(false);
  const armTimer = useRef<number | undefined>(undefined);
  const deleting = useRef(false);

  // Search state
  const [searchQuery, setSearchQuery] = useState("");
  const [searchResults, setSearchResults] = useState<Alternative[]>([]);
  const [searching, setSearching] = useState(false);
  const searchTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Manual item entry state
  const [showManual, setShowManual] = useState(false);
  const [manualName, setManualName] = useState("");
  const [manualVals, setManualVals] = useState({ kcal: "", protein: "", carbs: "", fat: "", fiber: "" });

  // Macro editor (inline, per item)
  const [editingIndex, setEditingIndex] = useState<number | null>(null);
  const [editVals, setEditVals] = useState<Record<string, string>>({});

  useBackButton(canGoBack, pop);
  // Hide the Telegram MainButton -- we use an in-page Save button.
  useMainButton({ visible: false });

  const clearArmTimer = useCallback(() => {
    if (armTimer.current !== undefined) {
      clearTimeout(armTimer.current);
      armTimer.current = undefined;
    }
  }, []);

  useEffect(() => clearArmTimer, [clearArmTimer]);

  const onDelete = useCallback(async () => {
    if (!editId) return;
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
      await api.deleteSavedMeal(editId);
      const hf = window.Telegram?.WebApp.HapticFeedback;
      if (hf?.notificationOccurred) hf.notificationOccurred("success");
      pop();
    } catch {
      setArmed(false);
      setDelError(true);
      deleting.current = false;
    }
  }, [editId, armed, clearArmTimer, pop]);

  // Load existing meal for edit mode.
  useEffect(() => {
    if (!isEdit) return;
    api
      .savedMeals()
      .then((r) => {
        const found = r.saved.find((m) => m.id === editId);
        if (!found) {
          setLoadError(true);
          return;
        }
        setMealName(found.name);
        dispatch({
          type: "SET_ITEMS",
          items: found.items.map((it) => ({
            name: it.name,
            fdc_id: it.fdc_id,
            portion_g: it.portion_g,
            per100g: it.per100g,
            macro_override: it.macro_override,
            source: it.source,
          })),
        });
      })
      .catch(() => setLoadError(true));
  }, [isEdit, editId]);

  // Debounced USDA search.
  const onSearchChange = useCallback((q: string) => {
    setSearchQuery(q);
    if (searchTimer.current) clearTimeout(searchTimer.current);
    if (!q.trim()) {
      setSearchResults([]);
      return;
    }
    searchTimer.current = setTimeout(() => {
      setSearching(true);
      api
        .alternatives(q)
        .then((r) => setSearchResults(r))
        .catch(() => setSearchResults([]))
        .finally(() => setSearching(false));
    }, 350);
  }, []);

  const pickAlt = useCallback(
    (alt: Alternative) => {
      dispatch({ type: "ADD_USDA", alt });
      setSearchQuery("");
      setSearchResults([]);
    },
    [],
  );

  const addManual = useCallback(() => {
    const toNum = (k: string) =>
      Math.max(0, parseFloat(manualVals[k as keyof typeof manualVals]) || 0);
    dispatch({
      type: "ADD_MANUAL",
      name: manualName.trim() || "Item",
      per100g: {
        kcal: toNum("kcal"),
        protein_g: toNum("protein"),
        carb_g: toNum("carbs"),
        fat_g: toNum("fat"),
        fiber_g: toNum("fiber"),
      },
    });
    setManualName("");
    setManualVals({ kcal: "", protein: "", carbs: "", fat: "", fiber: "" });
    setShowManual(false);
  }, [manualName, manualVals]);

  const openEdit = useCallback((index: number, it: EditItem) => {
    setEditingIndex(index);
    setEditVals({
      kcal: String(displayMacro(it.per100g.kcal, it.portion_g)),
      protein: String(displayMacro(it.per100g.protein_g, it.portion_g)),
      carbs: String(displayMacro(it.per100g.carb_g, it.portion_g)),
      fat: String(displayMacro(it.per100g.fat_g, it.portion_g)),
      fiber: String(displayMacro(it.per100g.fiber_g, it.portion_g)),
    });
  }, []);

  const applyEdit = useCallback(
    (index: number) => {
      const portion = items[index].portion_g;
      const toNum = (k: string) => Math.max(0, parseFloat(editVals[k]) || 0);
      dispatch({
        type: "SET_MACROS",
        index,
        per100g: {
          kcal: (toNum("kcal") / portion) * 100,
          protein_g: (toNum("protein") / portion) * 100,
          carb_g: (toNum("carbs") / portion) * 100,
          fat_g: (toNum("fat") / portion) * 100,
          fiber_g: (toNum("fiber") / portion) * 100,
        },
      });
      setEditingIndex(null);
      setEditVals({});
    },
    [items, editVals],
  );

  const onSave = useCallback(async () => {
    if (saving || !mealName.trim() || items.length === 0) return;
    setSaving(true);
    setSaveError(false);
    const requestItems: SavedMealItemRequest[] = items.map((it) => ({
      food: it.name,
      fdc_id: it.fdc_id,
      portion_g: it.portion_g,
      per100g: it.per100g,
      macro_override: it.macro_override,
      source: it.source,
    }));
    try {
      await api.saveSavedMeal({
        name: mealName.trim(),
        items: requestItems,
        ...(isEdit ? { id: editId } : {}),
      });
      pop();
    } catch {
      setSaveError(true);
    } finally {
      setSaving(false);
    }
  }, [saving, mealName, items, isEdit, editId, pop]);

  // Totals derived from current items.
  const totals = items.reduce(
    (acc, it) => ({
      kcal: acc.kcal + displayMacro(it.per100g.kcal, it.portion_g),
      protein_g: acc.protein_g + displayMacro(it.per100g.protein_g, it.portion_g),
      carb_g: acc.carb_g + displayMacro(it.per100g.carb_g, it.portion_g),
      fat_g: acc.fat_g + displayMacro(it.per100g.fat_g, it.portion_g),
      fiber_g: acc.fiber_g + displayMacro(it.per100g.fiber_g, it.portion_g),
    }),
    { kcal: 0, protein_g: 0, carb_g: 0, fat_g: 0, fiber_g: 0 },
  );

  if (loadError) {
    return (
      <div className="page">
        <div className="empty">
          <h2>Could not load meal</h2>
          <button type="button" className="suggestbtn" onClick={pop}>
            Go back
          </button>
        </div>
      </div>
    );
  }

  const canSave = mealName.trim().length > 0 && items.length > 0 && !saving;

  return (
    <div className="page savedpage">
      {/* Name field */}
      <div className="sec">{isEdit ? "Edit saved meal" : "New saved meal"}</div>
      <div className="card">
        <input
          className="savednameinput"
          type="text"
          placeholder="Meal name (e.g. Protein shake)"
          value={mealName}
          onChange={(e: ChangeEvent<HTMLInputElement>) => setMealName(e.target.value)}
          maxLength={100}
        />
      </div>

      {/* Totals summary */}
      {items.length > 0 && (
        <div className="card summ">
          <div>
            <div className="sv" style={{ color: "var(--accent)" }}>{totals.kcal}</div>
            <div className="sl">kcal</div>
          </div>
          <div className="sd" />
          <div>
            <div className="sv" style={{ color: "var(--accent)" }}>{totals.protein_g}g</div>
            <div className="sl">protein</div>
          </div>
          <div className="sd" />
          <div>
            <div className="sv" style={{ color: "var(--mid)" }}>{totals.carb_g}g</div>
            <div className="sl">carbs</div>
          </div>
          <div className="sd" />
          <div>
            <div className="sv" style={{ color: "var(--hi)" }}>{totals.fat_g}g</div>
            <div className="sl">fat</div>
          </div>
          <>
            <div className="sd" />
            <div>
              <div className="sv" style={{ color: "#8b5cf6" }}>{totals.fiber_g}g</div>
              <div className="sl">fiber</div>
            </div>
          </>
        </div>
      )}

      {/* Item list */}
      {items.length > 0 && (
        <>
          <div className="sec">{items.length} item{items.length === 1 ? "" : "s"}</div>
          <div className="card">
            {items.map((it, i) => (
              <div className="revrow" key={i}>
                <div className="revhead">
                  <div className="revname">
                    <div className="revtitle">{it.name}</div>
                    <div className="revsrc">{it.source}</div>
                  </div>
                  <div className="revk">
                    {displayMacro(it.per100g.kcal, it.portion_g)}<small>kcal</small>
                  </div>
                </div>
                <div className="revctl">
                  <div className="stepper">
                    <button
                      type="button"
                      className="stepbtn"
                      onClick={() =>
                        dispatch({ type: "UPDATE_PORTION", index: i, portion_g: it.portion_g - 10 })
                      }
                      aria-label="Decrease portion"
                    >
                      -
                    </button>
                    <span className="stepval">{it.portion_g} g</span>
                    <button
                      type="button"
                      className="stepbtn"
                      onClick={() =>
                        dispatch({ type: "UPDATE_PORTION", index: i, portion_g: it.portion_g + 10 })
                      }
                      aria-label="Increase portion"
                    >
                      +
                    </button>
                  </div>
                  <span
                    style={{
                      fontSize: "11.5px",
                      fontFamily: "var(--font-num)",
                      whiteSpace: "nowrap",
                      color: "var(--text2)",
                    }}
                  >
                    P{displayMacro(it.per100g.protein_g, it.portion_g)} C{displayMacro(it.per100g.carb_g, it.portion_g)} F{displayMacro(it.per100g.fat_g, it.portion_g)} Fb{displayMacro(it.per100g.fiber_g, it.portion_g)}
                  </span>
                  <button
                    type="button"
                    className="editbtn"
                    onClick={() =>
                      editingIndex === i ? setEditingIndex(null) : openEdit(i, it)
                    }
                    aria-label="Edit macros"
                    title="Edit macros"
                  >
                    Edit
                  </button>
                  <button
                    type="button"
                    className="xbtn"
                    onClick={() => dispatch({ type: "REMOVE", index: i })}
                    aria-label="Remove item"
                  >
                    x
                  </button>
                </div>
                {editingIndex === i && (
                  <div className="macroeditor">
                    {(["kcal", "protein", "carbs", "fat", "fiber"] as const).map((field) => (
                      <div className="merow" key={field}>
                        <span className="melabel">
                          {field === "kcal"
                            ? "Calories"
                            : field === "protein"
                              ? "Protein g"
                              : field === "carbs"
                                ? "Carbs g"
                                : field === "fat"
                                  ? "Fat g"
                                  : "Fiber g"}
                        </span>
                        <input
                          className="meinput"
                          type="number"
                          inputMode="decimal"
                          min={0}
                          value={editVals[field] ?? ""}
                          onChange={(e: ChangeEvent<HTMLInputElement>) =>
                            setEditVals((v) => ({ ...v, [field]: e.target.value }))
                          }
                        />
                      </div>
                    ))}
                    <button type="button" className="medone" onClick={() => applyEdit(i)}>
                      Done
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        </>
      )}

      {/* Add food via USDA search */}
      <div className="sec">Add item</div>
      <div className="card">
        <input
          className="savednameinput"
          type="text"
          placeholder="Search USDA foods..."
          value={searchQuery}
          onChange={(e: ChangeEvent<HTMLInputElement>) => onSearchChange(e.target.value)}
        />
        {searching && (
          <div className="sec" style={{ padding: "6px 0" }}>
            Searching...
          </div>
        )}
        {searchResults.length > 0 && (
          <div className="altrow" style={{ flexWrap: "wrap", padding: "4px 0" }}>
            {searchResults.map((a) => (
              <button
                type="button"
                key={a.fdc_id}
                className="altchip"
                onClick={() => pickAlt(a)}
              >
                {a.food}
                <span className="ak">{Math.round(a.per100g.kcal)}/100g</span>
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Add manual item */}
      <div className="card">
        {!showManual ? (
          <button
            type="button"
            className="suggestbtn"
            style={{ width: "100%", textAlign: "center" }}
            onClick={() => setShowManual(true)}
          >
            + Add manual item (enter macros)
          </button>
        ) : (
          <div className="macroeditor" style={{ padding: "8px 0" }}>
            <div className="merow">
              <span className="melabel">Name</span>
              <input
                className="meinput"
                type="text"
                placeholder="e.g. Protein shake"
                value={manualName}
                onChange={(e: ChangeEvent<HTMLInputElement>) => setManualName(e.target.value)}
                style={{ fontFamily: "inherit", fontSize: "14px" }}
              />
            </div>
            {(["kcal", "protein", "carbs", "fat", "fiber"] as const).map((field) => (
              <div className="merow" key={field}>
                <span className="melabel">
                  {field === "kcal"
                    ? "Calories"
                    : field === "protein"
                      ? "Protein g"
                      : field === "carbs"
                        ? "Carbs g"
                        : field === "fat"
                          ? "Fat g"
                          : "Fiber g"}
                </span>
                <input
                  className="meinput"
                  type="number"
                  inputMode="decimal"
                  min={0}
                  value={manualVals[field] ?? ""}
                  onChange={(e: ChangeEvent<HTMLInputElement>) =>
                    setManualVals((v) => ({ ...v, [field]: e.target.value }))
                  }
                />
              </div>
            ))}
            <div style={{ display: "flex", gap: 8, marginTop: 6 }}>
              <button type="button" className="medone" onClick={addManual} style={{ flex: 1 }}>
                Add
              </button>
              <button
                type="button"
                className="editbtn"
                onClick={() => setShowManual(false)}
              >
                Cancel
              </button>
            </div>
          </div>
        )}
      </div>

      {saveError && (
        <div className="derr">
          Could not save meal. Check your connection and try again.
        </div>
      )}

      {/* Save button */}
      <button
        type="button"
        className="savedSaveBtn"
        disabled={!canSave}
        onClick={onSave}
      >
        {saving ? "Saving..." : isEdit ? "Save changes" : "Save meal"}
      </button>

      {/* Delete button — only available when editing an existing saved meal */}
      {isEdit && (
        <>
          {delError && (
            <div className="delerr">Couldn't delete. Tap to try again.</div>
          )}
          <button
            type="button"
            className={armed ? "delbtn armed" : "delbtn"}
            onClick={onDelete}
          >
            {armed ? "Tap again to delete" : "Delete saved meal"}
          </button>
        </>
      )}

      {/* Bottom padding so the save button is not hidden behind the safe area */}
      <div style={{ height: 24 }} />
    </div>
  );
}
