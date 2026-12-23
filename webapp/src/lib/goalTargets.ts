import type { GoalTargets } from "../types/api";

export function readGoalTargets(form: HTMLFormElement): GoalTargets {
  const values = new FormData(form);
  return {
    kcal: Number(values.get("kcal")),
    protein_g: Number(values.get("protein_g")),
    carb_g: Number(values.get("carb_g")),
    fat_g: Number(values.get("fat_g")),
    fiber_g: Number(values.get("fiber_g")),
  };
}
