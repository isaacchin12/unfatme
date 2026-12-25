import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useDraft } from "../context/draft";
import { useNav } from "../context/nav";
import type { Goals, GoalsReference } from "../types/api";

// One target row: label on the left, mono value (+ optional unit) on the right.
function GoalRow({ label, value, unit }: { label: string; value: number; unit?: string }) {
  return (
    <div className="goalrow">
      <span className="glabel">{label}</span>
      <span>
        <span className="gval">{Math.round(value)}</span>
        {unit && <span className="gunit">{unit}</span>}
      </span>
    </div>
  );
}

// A reference row, rendered only when its value is present.
function RefRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="refrow">
      <span className="reflabel">{label}</span>
      <span className="refval">{value}</span>
    </div>
  );
}

// Build the reference rows from whatever keys are present, omitting nulls.
function refRows(ref: GoalsReference) {
  const rows: { label: string; value: string }[] = [];
  if (ref.bmr_kcal != null) rows.push({ label: "BMR", value: `${ref.bmr_kcal} kcal` });
  if (ref.tdee_kcal != null) rows.push({ label: "TDEE", value: `${ref.tdee_kcal} kcal` });
  if (ref.deficit_kcal) {
    rows.push({
      label: ref.deficit_kcal > 0 ? "Deficit" : "Surplus",
      value: `${Math.abs(ref.deficit_kcal)} kcal/day`,
    });
  }
  if (ref.current_weight_kg != null)
    rows.push({ label: "Starting weight", value: `${ref.current_weight_kg} kg` });
  if (ref.target_weight_kg != null)
    rows.push({ label: "Target weight", value: `${ref.target_weight_kg} kg` });
  if (ref.weekly_loss_target_kg != null)
    rows.push({ label: "Weekly loss target", value: `${ref.weekly_loss_target_kg} kg` });
  return rows;
}

export default function GoalsScreen() {
  const [goals, setGoals] = useState<Goals | null>(null);
  const [error, setError] = useState(false);
  const [reloadCount, setReloadCount] = useState(0);
  const { todayVersion } = useDraft();
  const { push } = useNav();

  // Key the fetch on todayVersion so an edit (which bumps it) re-reads here too,
  // beyond the remount-on-pop the pushed frame already triggers.
  useEffect(() => {
    let alive = true;
    setError(false);
    api
      .goals()
      .then((g) => {
        if (alive) setGoals(g);
      })
      .catch(() => {
        if (alive) setError(true);
      });
    return () => {
      alive = false;
    };
  }, [todayVersion, reloadCount]);

  if (error) {
    return (
      <div className="page">
          <div className="empty">
            <h2>Couldn't load your goals</h2>
            <p style={{ marginTop: 6, marginBottom: 12 }}>Check your connection and try again.</p>
            <button
              type="button"
              className="suggestbtn"
              onClick={() => setReloadCount((c) => c + 1)}
            >
              Retry
            </button>
          </div>
        </div>
    );
  }

  if (!goals) {
    return (
      <div className="page">
          <div className="sec">Your daily targets</div>
          <div className="card">
            {[0, 1, 2, 3, 4].map((i) => (
              <div className="goalrow" key={i}>
                <div className="skeleton" style={{ height: 18, width: 80 }} />
                <div className="skeleton" style={{ height: 18, width: 48 }} />
              </div>
            ))}
          </div>
        </div>
    );
  }

  const refs = goals.reference ? refRows(goals.reference) : [];

  return (
    <div className="page">
        {goals.is_default && (
          <div className="goalnote">
            These are the default targets.
          </div>
        )}

        <div className="sec">Your daily targets</div>
        <div className="card">
          <GoalRow label="Calories" value={goals.kcal} />
          <GoalRow label="Protein" value={goals.protein_g} unit="g" />
          <GoalRow label="Carbs" value={goals.carb_g} unit="g" />
          <GoalRow label="Fat" value={goals.fat_g} unit="g" />
          <GoalRow label="Fiber" value={goals.fiber_g} unit="g" />
          <button
            type="button"
            className="editgoals"
            onClick={() => push({ screen: "goals-edit" })}
          >
            Edit goals
          </button>
        </div>

        {refs.length > 0 && (
          <>
            <div className="sec">Reference</div>
            <div className="card">
              {refs.map((r) => (
                <RefRow key={r.label} label={r.label} value={r.value} />
              ))}
            </div>
          </>
        )}

        <button
          type="button"
          className="editgoals"
          onClick={() => push({ screen: "saved" })}
          style={{ marginTop: 8 }}
        >
          Saved meals
        </button>
        <a className="editgoals privacy-link" href="/privacy" target="_blank" rel="noopener">
          Privacy policy
        </a>
      </div>
  );
}
