import type { GoalTargets } from "../types/api";

const FIELDS = [
  { name: "kcal", label: "Calories", unit: "kcal", min: 800, max: 6000 },
  { name: "protein_g", label: "Protein", unit: "g", min: 0, max: 600 },
  { name: "carb_g", label: "Carbs", unit: "g", min: 0, max: 600 },
  { name: "fat_g", label: "Fat", unit: "g", min: 0, max: 600 },
  { name: "fiber_g", label: "Fiber", unit: "g", min: 0, max: 150 },
] as const;

export default function GoalFields({ targets, disabled }: { targets: GoalTargets; disabled: boolean }) {
  return (
    <fieldset className="card goal-fields" aria-label="Daily targets" disabled={disabled}>
      {FIELDS.map(({ name, label, unit, min, max }) => (
        <label className="gedit" key={name}>
          <span className="glabel">{label} <span className="goal-field-unit">({unit})</span></span>
          <input
            className="ginput"
            name={name}
            type="number"
            inputMode="numeric"
            min={min}
            max={max}
            required
            defaultValue={Math.round(targets[name])}
          />
        </label>
      ))}
    </fieldset>
  );
}
