import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useDraft } from "../context/draft";
import { useNav } from "../context/nav";
import type { TodayResponse } from "../types/api";
import MealRow from "../components/MealRow";
import ScanBalance from "../components/ScanBalance";

interface MacroProps {
  label: string;
  used: number;
  goal: number;
  fillClass: string;
}

// One macro bar: label, mono "{used} / {goal}g" readout, and a fill clamped at
// 100%. When this macro is over goal, the readout turns red via the .over class.
// All three macros are eligible (owner's first-load data has carbs and fat over).
function MacroBar({ label, used, goal, fillClass }: MacroProps) {
  const rounded = Math.round(used);
  const over = used > goal;
  const width = goal > 0 ? Math.min(100, Math.round((used / goal) * 100)) : over ? 100 : 0;
  return (
    <div className="macro">
      <div className="macrotop">
        <span>{label}</span>
        <span className={over ? "mt-r over" : "mt-r"}>
          {rounded} / {goal}g
        </span>
      </div>
      <div className="mtrack">
        <div className={`mfill ${fillClass}`} style={{ width: `${width}%` }} />
      </div>
    </div>
  );
}

const RETRY_DELAYS = [1500, 3000];

async function fetchTodayWithRetry(): Promise<TodayResponse> {
  for (let i = 0; i <= RETRY_DELAYS.length; i++) {
    try {
      return await api.today();
    } catch (e) {
      if (i === RETRY_DELAYS.length) throw e;
      await new Promise((r) => setTimeout(r, RETRY_DELAYS[i]));
    }
  }
  throw new Error("unreachable");
}

export default function TodayScreen() {
  const [data, setData] = useState<TodayResponse | null>(null);
  const [error, setError] = useState(false);
  const [retryKey, setRetryKey] = useState(0);
  const { todayVersion } = useDraft();
  const { push } = useNav();

  useEffect(() => {
    let alive = true;
    setError(false);
    setData(null);
    fetchTodayWithRetry()
      .then((d) => {
        if (alive) setData(d);
      })
      .catch(() => {
        if (alive) setError(true);
      });
    return () => {
      alive = false;
    };
  }, [todayVersion, retryKey]);

  if (error) {
    return (
      <div className="page">
          <button
            type="button"
            aria-label="Retry"
            className="empty retry-btn"
            onClick={() => setRetryKey((k) => k + 1)}
          >
            <h2>Couldn't load today</h2>
            <p style={{ marginTop: 6 }}>Tap to retry.</p>
          </button>
        </div>
    );
  }

  if (!data) {
    return (
      <div className="page">
          <div className="card">
            <div className="hero">
              <div
                className="ringbox skeleton"
                style={{ borderRadius: "50%" }}
              />
              <div className="herostat">
                <div className="skeleton" style={{ height: 28 }} />
                <div className="skeleton" style={{ height: 28 }} />
                <div className="skeleton" style={{ height: 28 }} />
              </div>
            </div>
          </div>
          <div className="sec">Today</div>
          <div className="card">
            {[0, 1, 2].map((i) => (
              <div className="mealrow" key={i}>
                <div className="mthumb skeleton" />
                <div className="mmeta">
                  <div
                    className="skeleton"
                    style={{ height: 14, width: "60%" }}
                  />
                  <div
                    className="skeleton"
                    style={{ height: 11, width: "40%", marginTop: 6 }}
                  />
                </div>
              </div>
            ))}
          </div>
        </div>
    );
  }

  const { totals, goals, meals } = data;

  // Ring math (verbatim from UI-SPEC). Offset floored at 0 so an over-goal day
  // clamps the fill at 100% instead of overdrawing.
  const used = totals.kcal;
  const goal = goals.kcal;
  const C = 2 * Math.PI * 52;
  const ringPct = goal > 0 ? Math.min(1, used / goal) : used > 0 ? 1 : 0;
  const offset = Math.max(0, C * (1 - ringPct));
  const over = used > goal;
  const ringNum = over ? Math.round(used - goal) : Math.max(0, Math.round(goal - used));

  return (
    <div className="page">
        <div className="card">
          <div className="hero">
            <div className="ringbox">
              <svg width="128" height="128" viewBox="0 0 128 128">
                <g transform="rotate(-90 64 64)">
                  <circle
                    cx="64"
                    cy="64"
                    r="52"
                    fill="none"
                    stroke="var(--card2)"
                    strokeWidth="13"
                  />
                  <circle
                    className="accent"
                    cx="64"
                    cy="64"
                    r="52"
                    fill="none"
                    stroke={over ? "var(--lo)" : "var(--accent)"}
                    strokeWidth="13"
                    strokeLinecap="round"
                    style={{ strokeDasharray: C, strokeDashoffset: offset }}
                  />
                </g>
              </svg>
              <div className="ringtxt">
                <div
                  className="ringnum"
                  style={over ? { color: "var(--lo)" } : undefined}
                >
                  {ringNum}
                </div>
                <div className="ringcap">{over ? "kcal over" : "kcal left"}</div>
                <div className="ringtot">
                  of <b>{goal.toLocaleString()}</b>
                </div>
              </div>
            </div>
            <div className="herostat">
              <MacroBar
                label="Protein"
                used={totals.protein_g}
                goal={goals.protein_g}
                fillClass="f-p"
              />
              <MacroBar
                label="Carbs"
                used={totals.carb_g}
                goal={goals.carb_g}
                fillClass="f-c"
              />
              <MacroBar
                label="Fat"
                used={totals.fat_g}
                goal={goals.fat_g}
                fillClass="f-f"
              />
              {goals.fiber_g > 0 && (
                <MacroBar
                  label="Fiber"
                  used={totals.fiber_g ?? 0}
                  goal={goals.fiber_g}
                  fillClass="f-fib"
                />
              )}
            </div>
          </div>
          <button
            type="button"
            className="editgoals"
            onClick={() => push({ screen: "goals-edit" })}
          >
            Edit goals
          </button>
        </div>

        <ScanBalance />

        <div className="sec">
          Today · {meals.length} meals · {Math.round(totals.kcal)} kcal
        </div>

        {meals.length === 0 ? (
          <div className="empty">Tap the camera to snap your first meal</div>
        ) : (
          <div className="card">
            {meals.map((m) => (
              <MealRow key={m.id} meal={m} />
            ))}
          </div>
        )}

        <div className="caphint">
          Tap the <b>camera</b> to snap a meal. UnfatMe draws boxes around each food
          and tells you how sure it is before anything gets logged.
        </div>
      </div>
  );
}
