import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
} from "react";

import { useNav } from "../context/nav";
import {
  useDraft,
  MIN_PORTION_G,
  effectivePortion,
  splitBadge,
  type DraftItem,
} from "../context/draft";
import { useBackButton } from "../hooks/useBackButton";
import { useMainButton } from "../hooks/useMainButton";
import { api, type FrequentFood } from "../api/client";
import {
  confClass,
  displayMacro,
  type Alternative,
} from "../types/api";

// Below this confidence the backend flagged the item for review, so the row
// auto-shows its pre-fetched USDA alternatives. Items in 0.55..0.65 (amber)
// show only the confidence chip, no alts row. Separate from confClass tiers.
const ALTS_THRESHOLD = 0.55;

// Confidence at or above this means the user corrected the item (swap or custom
// set both pin it to 1.0), so the chip reads "matched" instead of a percentage.
const CORRECTED = 1.0;

// Debounce for the add-item search input.
const SEARCH_DEBOUNCE_MS = 300;

export default function ReviewScreen() {
  const { pop, resetRoot, canGoBack } = useNav();
  const {
    items,
    totals,
    notes,
    analysisKey,
    dispatch,
    confirmItems,
    capturePhotos,
    refreshToday,
    resetDraft,
  } = useDraft();

  const [error, setError] = useState(false);
  const [editingIndex, setEditingIndex] = useState<number | null>(null);
  const [editVals, setEditVals] = useState<Record<string, string>>({});
  const [portionInputIdx, setPortionInputIdx] = useState<number | null>(null);
  const [portionInputVal, setPortionInputVal] = useState("");
  const portionInputRef = useRef<HTMLInputElement>(null);
  const submitting = useRef(false);

  // --- Add-item sheet state ---
  const [addOpen, setAddOpen] = useState(false);
  const [addQuery, setAddQuery] = useState("");
  const [addResults, setAddResults] = useState<Alternative[]>([]);
  const [addLoading, setAddLoading] = useState(false);
  const addDebounce = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [usuals, setUsuals] = useState<FrequentFood[]>([]);
  const [usualsLoading, setUsualsLoading] = useState(false);

  // --- Split card state ---
  const [splitOpen, setSplitOpen] = useState(false);
  const [customN, setCustomN] = useState("");
  const [ratioInput, setRatioInput] = useState("");
  const [perItemN, setPerItemN] = useState<Record<number, string>>({});

  useBackButton(canGoBack, pop);

  const blocked = items.some((it) => it.typed);
  const unmatched = items.filter((it) => it.typed === "unmatched");

  const onConfirm = useCallback(async () => {
    if (submitting.current || blocked) return;
    submitting.current = true;
    setError(false);
    const mb = window.Telegram?.WebApp.MainButton;
    mb?.showProgress();
    try {
      await api.confirm(confirmItems(), capturePhotos, notes, analysisKey);
      refreshToday();
      resetDraft();
      const hf = window.Telegram?.WebApp.HapticFeedback;
      if (hf?.notificationOccurred) hf.notificationOccurred("success");
      // Single atomic transition back to the root Today frame, clearing the
      // entire capture -> detect -> review sub-flow stack in one reducer step.
      resetRoot();
    } catch {
      setError(true);
    } finally {
      mb?.hideProgress();
      submitting.current = false;
    }
  }, [blocked, confirmItems, capturePhotos, notes, analysisKey, refreshToday, resetDraft, resetRoot]);

  const onStep = useCallback(
    (index: number, current: number, delta: number) => {
      const next = Math.max(MIN_PORTION_G, current + delta);
      dispatch({ type: "UPDATE_PORTION", index, portion_g: next });
    },
    [dispatch],
  );

  const onRemove = useCallback(
    (index: number) => dispatch({ type: "REMOVE_ITEM", index }),
    [dispatch],
  );

  const pickAlt = useCallback(
    (index: number, a: Alternative) => {
      dispatch({
        type: "SWAP_ITEM",
        index,
        fdc_id: a.fdc_id,
        food: a.food,
        per100g: a.per100g,
        source: a.source,
      });
    },
    [dispatch],
  );

  const openEdit = useCallback(
    (index: number, it: DraftItem) => {
      setEditingIndex(index);
      setEditVals({
        kcal: String(displayMacro(it.per100g.kcal, it.portion_g)),
        protein: String(displayMacro(it.per100g.protein_g, it.portion_g)),
        carbs: String(displayMacro(it.per100g.carb_g, it.portion_g)),
        fat: String(displayMacro(it.per100g.fat_g, it.portion_g)),
        fiber: String(displayMacro(it.per100g.fiber_g, it.portion_g)),
      });
    },
    [],
  );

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
    [items, editVals, dispatch],
  );

  // --- Portion direct-entry ---
  const openPortionInput = useCallback((index: number, current: number) => {
    setPortionInputIdx(index);
    setPortionInputVal(String(Math.round(current)));
  }, []);

  const commitPortionInput = useCallback(
    (index: number) => {
      const val = parseInt(portionInputVal, 10);
      if (!isNaN(val) && val >= MIN_PORTION_G) {
        dispatch({ type: "UPDATE_PORTION", index, portion_g: val });
      }
      setPortionInputIdx(null);
      setPortionInputVal("");
    },
    [portionInputVal, dispatch],
  );

  // Focus the portion input whenever it opens.
  useEffect(() => {
    if (portionInputIdx !== null) {
      portionInputRef.current?.focus();
      portionInputRef.current?.select();
    }
  }, [portionInputIdx]);

  // Fetch "Your usuals" when the add sheet opens.
  useEffect(() => {
    if (!addOpen) return;
    setUsualsLoading(true);
    api.frequentFoods()
      .then(setUsuals)
      .catch(() => setUsuals([]))
      .finally(() => setUsualsLoading(false));
  }, [addOpen]);

  // --- Add-item search ---
  const onAddQuery = useCallback(
    (q: string) => {
      setAddQuery(q);
      if (addDebounce.current) clearTimeout(addDebounce.current);
      if (!q.trim()) {
        setAddResults([]);
        return;
      }
      addDebounce.current = setTimeout(async () => {
        setAddLoading(true);
        try {
          const results = await api.alternatives(q.trim());
          setAddResults(results);
        } catch {
          setAddResults([]);
        } finally {
          setAddLoading(false);
        }
      }, SEARCH_DEBOUNCE_MS);
    },
    [],
  );

  const pickAddResult = useCallback(
    (a: Alternative) => {
      dispatch({
        type: "ADD_ITEM",
        item: {
          food: a.food,
          portion_g: 100,
          confidence: 1.0,
          source: a.source,
          fdc_id: a.fdc_id,
          per100g: a.per100g,
          bbox: null,
        },
      });
      setAddOpen(false);
      setAddQuery("");
      setAddResults([]);
    },
    [dispatch],
  );

  const pickUsual = useCallback(
    (f: FrequentFood) => {
      dispatch({
        type: "ADD_ITEM",
        item: {
          food: f.name,
          portion_g: f.avg_portion_g,
          confidence: 1.0,
          source: f.source,
          fdc_id: f.fdc_id,
          per100g: f.per100g,
          bbox: null,
        },
      });
      setAddOpen(false);
      setAddQuery("");
      setAddResults([]);
      setUsuals([]);
    },
    [dispatch],
  );

  // Fallback: add by name only (server will resolve at confirm time)
  const addByText = useCallback(
    (q: string) => {
      const name = q.trim();
      if (!name) return;
      dispatch({
        type: "ADD_ITEM",
        item: {
          food: name,
          portion_g: 100,
          confidence: 0.6,
          source: "manual",
          fdc_id: null,
          per100g: { kcal: 0, protein_g: 0, carb_g: 0, fat_g: 0, fiber_g: 0 },
          bbox: null,
          typed: "checking",
        },
      });
      setAddOpen(false);
      setAddQuery("");
      setAddResults([]);
    },
    [dispatch],
  );

  // Clean up the debounce on unmount.
  useEffect(() => () => {
    if (addDebounce.current) clearTimeout(addDebounce.current);
  }, []);

  // --- Split helpers ---
  const applyCustomN = useCallback(() => {
    const n = parseInt(customN, 10);
    if (!n || n < 1) return;
    dispatch({ type: "SET_MEAL_SHARE", share: 1 / n });
    setCustomN("");
  }, [customN, dispatch]);

  const applyRatio = useCallback(() => {
    const sep = ratioInput.includes(":") ? ":" : "/";
    const parts = ratioInput.split(sep).map((p) => parseFloat(p.trim()));
    if (parts.length !== 2 || parts.some(isNaN) || parts[0] <= 0 || parts[1] <= 0) return;
    dispatch({ type: "SET_MEAL_SHARE", share: parts[0] / (parts[0] + parts[1]) });
    setRatioInput("");
  }, [ratioInput, dispatch]);

  const applyPerItemN = useCallback(
    (index: number) => {
      const n = parseInt(perItemN[index] ?? "", 10);
      if (!n || n < 1) return;
      dispatch({ type: "SET_ITEM_SHARE", index, share: 1 / n });
      setPerItemN((prev) => ({ ...prev, [index]: "" }));
    },
    [perItemN, dispatch],
  );

  const badge = splitBadge(items);
  const logKcal = Math.round(totals.kcal);

  useMainButton({
    text: `Log meal · ${logKcal} kcal`,
    visible: true,
    enabled: items.length > 0 && !blocked,
    onClick: onConfirm,
  });

  return (
    <div className="page">
      {error && (
        <div className="derr">
          <span>Couldn't log your meal. Tap Retry.</span>
          <button type="button" className="suggestbtn" onClick={onConfirm}>
            Retry
          </button>
        </div>
      )}

      {unmatched.length > 0 && (
        <div className="derr">
          <span>
            No match for {unmatched.map((it) => it.food).join(", ")}. Set macros
            with ✎, or remove it and pick a database food.
          </span>
        </div>
      )}

      {/* Totals summary card */}
      <div className="card summ">
        <div>
          <div className="sv" style={{ color: "var(--accent)" }}>
            {Math.round(totals.kcal)}
          </div>
          <div className="sl">kcal</div>
        </div>
        <div className="sd" />
        <div>
          <div className="sv" style={{ color: "var(--accent)" }}>
            {Math.round(totals.protein_g)}g
          </div>
          <div className="sl">protein</div>
        </div>
        <div className="sd" />
        <div>
          <div className="sv" style={{ color: "var(--mid)" }}>
            {Math.round(totals.carb_g)}g
          </div>
          <div className="sl">carbs</div>
        </div>
        <div className="sd" />
        <div>
          <div className="sv" style={{ color: "var(--hi)" }}>
            {Math.round(totals.fat_g)}g
          </div>
          <div className="sl">fat</div>
        </div>
        <>
          <div className="sd" />
          <div>
            <div className="sv" style={{ color: "#8b5cf6" }}>
              {Math.round(totals.fiber_g ?? 0)}g
            </div>
            <div className="sl">fiber</div>
          </div>
        </>
      </div>

      {/* Split-share card */}
      <div className="card splitcard">
        <div className="splitrow">
          <span className="splittitle">
            Sharing this meal?
            {badge && (
              <span className="splitbadge">{badge}</span>
            )}
          </span>
          <button
            type="button"
            className="altchip"
            onClick={() => setSplitOpen((o) => !o)}
          >
            {splitOpen ? "Done" : "Set share"}
          </button>
        </div>

        {splitOpen && (
          <div className="splitpanel">
            {/* Whole-meal presets */}
            <div className="splitpresets">
              <button
                type="button"
                className="altchip"
                onClick={() => dispatch({ type: "RESET_SHARES" })}
              >
                Whole
              </button>
              {[2, 3, 4].map((n) => (
                <button
                  key={n}
                  type="button"
                  className="altchip"
                  onClick={() => dispatch({ type: "SET_MEAL_SHARE", share: 1 / n })}
                >
                  {n === 2 ? "½" : n === 3 ? "⅓" : "¼"}
                </button>
              ))}
            </div>

            {/* Custom ÷N */}
            <div className="splitcustom">
              <span className="melabel">Divide by</span>
              <input
                className="meinput"
                type="number"
                inputMode="numeric"
                min={1}
                placeholder="e.g. 5"
                value={customN}
                onChange={(e) => setCustomN(e.target.value)}
                style={{ width: 64 }}
              />
              <button type="button" className="medone" onClick={applyCustomN}>
                Apply
              </button>
            </div>

            {/* Uneven ratio */}
            <div className="splitcustom">
              <span className="melabel">Ratio (yours first)</span>
              <input
                className="meinput"
                type="text"
                inputMode="decimal"
                placeholder="2:1 or 2/3"
                value={ratioInput}
                onChange={(e) => setRatioInput(e.target.value)}
                style={{ width: 80 }}
              />
              <button type="button" className="medone" onClick={applyRatio}>
                Apply
              </button>
            </div>

            {/* Per-item shares */}
            {items.length > 1 && (
              <div className="splitperitems">
                <div className="altslab">Per-item shares</div>
                {items.map((it, i) => (
                  <div key={i} className="splititemrow">
                    <span className="splititemname">{it.food}</span>
                    <span className="splititemshr">
                      {it.share != null && it.share < 1
                        ? `÷${Math.round(1 / it.share)}`
                        : "whole"}
                    </span>
                    <input
                      className="meinput"
                      type="number"
                      inputMode="numeric"
                      min={1}
                      placeholder="÷N"
                      value={perItemN[i] ?? ""}
                      onChange={(e) =>
                        setPerItemN((prev) => ({ ...prev, [i]: e.target.value }))
                      }
                      style={{ width: 52 }}
                    />
                    <button
                      type="button"
                      className="medone"
                      onClick={() => applyPerItemN(i)}
                    >
                      Set
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      <div className="sec">
        {items.length} item{items.length === 1 ? "" : "s"} detected, tap to adjust
      </div>

      <div className="card">
        {items.map((it: DraftItem, i) => {
          const corrected = it.confidence >= CORRECTED;
          const chipCls = `chip chip-${it.typed ? "lo" : confClass(it.confidence)}`;
          const chipText =
            it.typed === "unmatched"
              ? "no match"
              : it.typed === "checking"
              ? "checking"
              : corrected
              ? "✓ matched"
              : `${Math.round(it.confidence * 100)}%`;
          const showAlts =
            it.confidence < ALTS_THRESHOLD && !!it.alts && it.alts.length > 0;
          const ep = effectivePortion(it);
          const hasShare = it.share != null && it.share < 1;
          return (
            <div className="revrow" key={i}>
              <div className="revhead">
                <div className="revname">
                  <div className="revtitle">{it.food}</div>
                  <div className="revsrc">{it.source}</div>
                </div>
                <span className={chipCls}>{chipText}</span>
                <div className="revk">
                  {displayMacro(it.per100g.kcal, ep)}
                  <small>kcal</small>
                </div>
              </div>
              <div className="revctl">
                <div className="stepper">
                  <button
                    type="button"
                    className="stepbtn"
                    onClick={() => onStep(i, it.portion_g, -10)}
                    aria-label="Decrease portion"
                  >
                    −
                  </button>
                  {portionInputIdx === i ? (
                    <input
                      ref={portionInputRef}
                      className="portinput"
                      type="number"
                      inputMode="numeric"
                      min={MIN_PORTION_G}
                      value={portionInputVal}
                      onChange={(e) => setPortionInputVal(e.target.value)}
                      onBlur={() => commitPortionInput(i)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") commitPortionInput(i);
                        if (e.key === "Escape") {
                          setPortionInputIdx(null);
                          setPortionInputVal("");
                        }
                      }}
                    />
                  ) : (
                    <button
                      type="button"
                      className="stepval"
                      onClick={() => openPortionInput(i, it.portion_g)}
                      title="Tap to enter exact grams"
                      aria-label={`${it.portion_g} g, tap to edit`}
                    >
                      {it.portion_g} g
                      {hasShare && (
                        <span style={{ color: "var(--text2)", fontSize: "11px" }}>
                          {" "}→ {Math.round(ep)} g you
                        </span>
                      )}
                    </button>
                  )}
                  <button
                    type="button"
                    className="stepbtn"
                    onClick={() => onStep(i, it.portion_g, 10)}
                    aria-label="Increase portion"
                  >
                    +
                  </button>
                </div>
                {portionInputIdx === i && (
                  <div className="portpresets">
                    {[25, 50, 100, 150, 200, 300].map((g) => (
                      <button
                        key={g}
                        type="button"
                        className="portchip"
                        onMouseDown={(e) => {
                          // prevent blur-then-commit firing before the click
                          e.preventDefault();
                          dispatch({ type: "UPDATE_PORTION", index: i, portion_g: g });
                          setPortionInputIdx(null);
                          setPortionInputVal("");
                        }}
                      >
                        {g}g
                      </button>
                    ))}
                  </div>
                )}
                <span
                  style={{
                    fontSize: "11.5px",
                    fontFamily: "var(--font-num)",
                    whiteSpace: "nowrap",
                    color: "var(--text2)",
                  }}
                >
                  P{displayMacro(it.per100g.protein_g, ep)} · C
                  {displayMacro(it.per100g.carb_g, ep)} · F
                  {displayMacro(it.per100g.fat_g, ep)}
                  {` · Fb${displayMacro(it.per100g.fiber_g, ep)}`}
                </span>
                <button
                  type="button"
                  className="editbtn"
                  onClick={() => editingIndex === i ? setEditingIndex(null) : openEdit(i, it)}
                  aria-label="Edit macros"
                  title="Edit calories and macros"
                >
                  ✎
                </button>
                <button
                  type="button"
                  className="xbtn"
                  onClick={() => onRemove(i)}
                  aria-label="Remove item"
                >
                  ✕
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
                  <button
                    type="button"
                    className="medone"
                    onClick={() => applyEdit(i)}
                  >
                    Done
                  </button>
                </div>
              )}

              {showAlts && (
                <div className="alts">
                  <div className="altslab">
                    <svg width="13" height="13" viewBox="0 0 24 24" fill="none">
                      <path
                        d="M12 8v5M12 16.5v.5"
                        stroke="currentColor"
                        strokeWidth="2.4"
                        strokeLinecap="round"
                      />
                      <circle cx="12" cy="12" r="9.5" stroke="currentColor" strokeWidth="2" />
                    </svg>
                    Low confidence, did you mean?
                  </div>
                  <div className="altrow">
                    {it.alts!.map((a) => (
                      <button
                        type="button"
                        key={a.fdc_id}
                        className="altchip"
                        onClick={() => pickAlt(i, a)}
                      >
                        {a.food}
                        <span className="ak">{a.per100g.kcal}/100g</span>
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          );
        })}

        {/* Add-item button at the bottom of the item card */}
        <div style={{ borderTop: items.length > 0 ? "1px solid var(--sep)" : "none", paddingTop: items.length > 0 ? 10 : 0 }}>
          {!addOpen ? (
            <button
              type="button"
              className="altchip suggest"
              style={{ width: "100%", justifyContent: "center" }}
              onClick={() => setAddOpen(true)}
            >
              + Add item
            </button>
          ) : (
            <div className="suggestbox" style={{ flexDirection: "column", gap: 8 }}>
              {usualsLoading && (
                <div style={{ fontSize: 12, color: "var(--text2)" }}>Loading usuals...</div>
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
                        onClick={() => pickUsual(f)}
                      >
                        {f.name}
                        <span className="ak">{Math.round(f.avg_portion_g)}g avg</span>
                      </button>
                    ))}
                  </div>
                </div>
              )}
              <div style={{ display: "flex", gap: 6 }}>
                <input
                  className="suggestinput"
                  placeholder="Search for a food..."
                  value={addQuery}
                  autoFocus
                  onChange={(e) => onAddQuery(e.target.value)}
                />
                <button
                  type="button"
                  className="stepbtn"
                  onClick={() => {
                    setAddOpen(false);
                    setAddQuery("");
                    setAddResults([]);
                    setUsuals([]);
                  }}
                  aria-label="Close"
                >
                  ✕
                </button>
              </div>
              {addLoading && (
                <div style={{ fontSize: 12, color: "var(--text2)" }}>Searching...</div>
              )}
              {addResults.length > 0 && (
                <div className="altrow" style={{ flexWrap: "wrap" }}>
                  {addResults.map((a) => (
                    <button
                      type="button"
                      key={a.fdc_id}
                      className="altchip"
                      onClick={() => pickAddResult(a)}
                    >
                      {a.food}
                      <span className="ak">{a.per100g.kcal}/100g</span>
                    </button>
                  ))}
                </div>
              )}
              {addQuery.trim() && !addLoading && (
                <button
                  type="button"
                  className="altchip suggest"
                  style={{ alignSelf: "flex-start" }}
                  onClick={() => addByText(addQuery)}
                >
                  Use "{addQuery.trim()}" as typed
                </button>
              )}
            </div>
          )}
        </div>
      </div>

      <div className="caphint">
        Calories come from <b>USDA</b> records scaled by portion, never guessed by
        the vision model. Adjust a gram value and the macros update live.
      </div>
    </div>
  );
}
