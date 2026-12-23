import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import { useDraft } from "../context/draft";
import { useNav } from "../context/nav";
import { useBackButton } from "../hooks/useBackButton";
import { useMainButton } from "../hooks/useMainButton";
import type { SavedMeal } from "../types/api";

export default function SavedMealsScreen() {
  const { pop, push, canGoBack } = useNav();
  const { refreshToday } = useDraft();
  const [meals, setMeals] = useState<SavedMeal[] | null>(null);
  const [error, setError] = useState(false);
  const [loggingId, setLoggingId] = useState<number | null>(null);
  const [logError, setLogError] = useState<number | null>(null);

  useBackButton(canGoBack, pop);
  useMainButton({ visible: false });

  const load = useCallback(() => {
    setError(false);
    api
      .savedMeals()
      .then((r) => setMeals(r.saved))
      .catch(() => setError(true));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const onLog = useCallback(
    async (id: number) => {
      if (loggingId !== null) return;
      setLogError(null);
      setLoggingId(id);
      const hf = window.Telegram?.WebApp.HapticFeedback;
      try {
        await api.logSavedMeal(id);
        refreshToday();
        if (hf?.notificationOccurred) hf.notificationOccurred("success");
        pop();
      } catch {
        setLogError(id);
        if (hf?.notificationOccurred) hf.notificationOccurred("error");
      } finally {
        setLoggingId(null);
      }
    },
    [loggingId, refreshToday, pop],
  );

  const onEdit = useCallback(
    (id: number) => push({ screen: "saved-edit", params: { id } }),
    [push],
  );

  const onNew = useCallback(
    () => push({ screen: "saved-edit" }),
    [push],
  );

  if (error) {
    return (
      <div className="page">
        <div className="empty">
          <h2>Could not load saved meals</h2>
          <p style={{ marginTop: 6, marginBottom: 12 }}>Check your connection and try again.</p>
          <button type="button" className="suggestbtn" onClick={load}>
            Retry
          </button>
        </div>
      </div>
    );
  }

  if (!meals) {
    return (
      <div className="page">
        <div className="sec">Saved meals</div>
        <div className="card">
          {[0, 1, 2].map((i) => (
            <div className="savedrow" key={i}>
              <div className="skeleton" style={{ height: 18, width: 120 }} />
              <div className="skeleton" style={{ height: 18, width: 60 }} />
            </div>
          ))}
        </div>
      </div>
    );
  }

  return (
    <div className="page">
      <div className="sec">Saved meals</div>

      {meals.length === 0 ? (
        <div className="empty">
          <h2>No saved meals yet</h2>
          <p style={{ marginTop: 6, marginBottom: 12 }}>
            Save meals you eat regularly to log them in one tap.
          </p>
          <button type="button" className="suggestbtn" onClick={onNew}>
            Add first meal
          </button>
        </div>
      ) : (
        <>
          <div className="card">
            {meals.map((m) => (
              <div className="savedrow" key={m.id}>
                <div className="savedinfo" onClick={() => onEdit(m.id)}>
                  <div className="savedname">{m.name}</div>
                  <div className="savedmeta">
                    {Math.round(m.totals.kcal)} kcal
                    <span className="savedpcf">
                      {" "}· P{Math.round(m.totals.protein_g)} C{Math.round(m.totals.carb_g)} F{Math.round(m.totals.fat_g)} · Fb{Math.round(m.totals.fiber_g ?? 0)}
                    </span>
                  </div>
                  {logError === m.id && (
                    <div className="derr" style={{ marginTop: 4, padding: "4px 0" }}>
                      Log failed, try again.
                    </div>
                  )}
                </div>
                <button
                  type="button"
                  className="savedlogbtn"
                  disabled={loggingId !== null}
                  onClick={() => onLog(m.id)}
                  aria-label={`Log ${m.name}`}
                >
                  {loggingId === m.id ? "..." : "Log"}
                </button>
              </div>
            ))}
          </div>

          <button type="button" className="editgoals" onClick={onNew}>
            + New saved meal
          </button>
        </>
      )}
    </div>
  );
}
