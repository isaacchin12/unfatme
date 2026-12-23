import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useDraft } from "../context/draft";
import type { HistoryResponse } from "../types/api";

// Short weekday (Mon, Tue, ...) from a YYYY-MM-DD local date, parsed at local
// noon so the label does not drift across a timezone boundary.
function weekday(localDate: string): string {
  return new Date(`${localDate}T12:00:00`).toLocaleDateString([], {
    weekday: "short",
  });
}

// Flame icon, ported verbatim from the prototype. A hero overlay glyph, so it
// is plain white rather than a theme token.
function Flame() {
  return (
    <svg
      width="34"
      height="34"
      viewBox="0 0 24 24"
      fill="#fff"
      style={{ marginLeft: "auto", opacity: 0.9 }}
    >
      <path d="M12 2c1 4-2 5-2 8a4 4 0 008 0c0-1-1-3-2-4 0 2-1 3-2 3 1-3-1-6 0-7zM8 12c-1 1-2 3-2 5a6 6 0 0012 0c0-3-2-5-2-5 0 2-1 3-2 3 0-2 1-4-1-6 0 3-3 3-3 8z" />
    </svg>
  );
}

export default function TrendsScreen() {
  const [data, setData] = useState<HistoryResponse | null>(null);
  const [goalKcal, setGoalKcal] = useState<number | null>(null);
  const [error, setError] = useState(false);
  // The rAF mount trick: bars render at height 0 first, then grow to target so
  // the CSS height transition animates them up on load.
  const [grown, setGrown] = useState(false);
  const [reload, setReload] = useState(0);
  // Re-fetch when goals change (a goals edit bumps todayVersion), so the dashed
  // goal line moves without a manual reload. The goal line is sourced from
  // api.today().goals.kcal, so this effect must observe todayVersion.
  const { todayVersion } = useDraft();

  useEffect(() => {
    let alive = true;
    setError(false);
    Promise.all([api.history("week"), api.today()])
      .then(([h, t]) => {
        if (!alive) return;
        setData(h);
        setGoalKcal(t.goals.kcal);
      })
      .catch(() => {
        if (alive) setError(true);
      });
    return () => {
      alive = false;
    };
  }, [reload, todayVersion]);

  // Once the data is in, flip grown on the next frame so the 0 state paints
  // before the target height is applied.
  useEffect(() => {
    if (!data) return;
    setGrown(false);
    const id = requestAnimationFrame(() => setGrown(true));
    return () => cancelAnimationFrame(id);
  }, [data]);

  if (error) {
    return (
      <div
        style={{ flex: 1, overflowY: "auto", paddingBottom: "40px" }}
      >
        <button
          type="button"
          aria-label="Retry"
          className="empty retry-btn"
          onClick={() => setReload((n) => n + 1)}
        >
          Couldn't load your trends. Tap to retry.
        </button>
      </div>
    );
  }

  if (!data || goalKcal === null) {
    return (
      <div
        style={{ flex: 1, overflowY: "auto", paddingBottom: "40px" }}
      >
        <div
          className="streakcard skeleton"
          style={{ height: 90, background: undefined }}
        />
        <div className="sec" style={{ marginLeft: 14 }}>
          This week
        </div>
        <div className="chart">
          <div className="bars">
            {[0, 1, 2, 3, 4, 5, 6].map((i) => (
              <div className="barcol" key={i}>
                <div className="barwrap">
                  <div className="bar skeleton" style={{ height: "40%" }} />
                </div>
              </div>
            ))}
          </div>
        </div>
      </div>
    );
  }

  const {
    days, streak, avg_kcal, avg_protein, days_within_goal, total_meals,
    kcal_delta_pct, protein_goal, active_days, prev_days_within_goal,
  } = data;

  // Y-axis top: the tallest day rounded up to the next 100, but never below the
  // goal, so the dashed goal line can never clip above the chart.
  const peak = Math.max(...days.map((d) => d.kcal));
  const maxKcal = Math.max(Math.ceil(peak / 100) * 100, goalKcal);
  const goalBottom = (goalKcal / maxKcal) * 100;
  const isEmpty = days.every((d) => d.kcal === 0);

  return (
    <div
      style={{ flex: 1, overflowY: "auto", paddingBottom: "40px" }}
    >
      <div className="streakcard">
        <div className="streaknum">{streak}</div>
        <div className="streaktxt">
          day logging streak
          {streak >= 1 && <span>Keep it going</span>}
        </div>
        <Flame />
      </div>

      <div className="sec" style={{ marginLeft: 14 }}>
        This week
      </div>

      <div className="chart">
        <div className="bars">
          {days.map((d, i) => {
            const isToday = i === days.length - 1;
            const pct = Math.min(100, (d.kcal / maxKcal) * 100);
            const cls = isToday ? "bar today" : d.kcal < goalKcal ? "bar under" : "bar";
            return (
              <div className="barcol" key={d.date}>
                <div className="barwrap">
                  <div className={cls} style={{ height: grown ? `${pct}%` : "0%" }}>
                    <span className="barval">{Math.round(d.kcal)}</span>
                  </div>
                </div>
              </div>
            );
          })}
          {/* Goal line shares the .bars frame (no vertical padding), so its
              bottom percent aligns exactly with the bars' height percent. */}
          <div className="goalline" style={{ bottom: `${goalBottom}%` }} />
        </div>
        <div className="barlbls">
          {days.map((d) => (
            <span className="barlbl" key={d.date}>
              {weekday(d.date)}
            </span>
          ))}
        </div>
      </div>

      {isEmpty ? (
        <div className="barlegend">
          Nothing to chart yet. Log a few meals and your week fills in here.
        </div>
      ) : (
        <div className="barlegend">
          Dashed line = your {goalKcal} kcal target
        </div>
      )}

      <div className="sec" style={{ marginLeft: 14 }}>
        Averages
      </div>

      <div className="statgrid">
        <div className="statcard">
          <div className="sn">{avg_kcal}</div>
          <div className="sl">avg kcal / day</div>
          <div className="si">
            {kcal_delta_pct !== null && (
              <span className={kcal_delta_pct <= 0 ? "down" : "up"}>
                {kcal_delta_pct > 0 ? "↑" : "↓"} {Math.abs(kcal_delta_pct)}% vs last week
              </span>
            )}
          </div>
        </div>
        <div className="statcard">
          <div className="sn">{avg_protein}g</div>
          <div className="sl">avg protein</div>
          <div className="si">
            {avg_protein >= protein_goal ? (
              <span className="up">on target</span>
            ) : (
              <span className="down">
                {Math.round(avg_protein / protein_goal * 100)}% of goal
              </span>
            )}
          </div>
        </div>
        <div className="statcard">
          <div className="sn">{days_within_goal}/7</div>
          <div className="sl">days within goal</div>
          <div className="si">
            {(() => {
              const delta = days_within_goal - prev_days_within_goal;
              if (delta > 0) return <span className="up">+{delta} vs last wk</span>;
              if (delta < 0) return <span className="down">{delta} vs last wk</span>;
              return <span>same as last wk</span>;
            })()}
          </div>
        </div>
        <div className="statcard">
          <div className="sn">{total_meals}</div>
          <div className="sl">meals logged</div>
          <div className="si">
            <span>across {active_days} day{active_days !== 1 ? "s" : ""}</span>
          </div>
        </div>
      </div>

      <div style={{ height: 24 }} />
    </div>
  );
}
