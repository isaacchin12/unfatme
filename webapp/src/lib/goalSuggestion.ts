import type { Goals, GoalTargets } from "../types/api";

export const ACTIVITY = {
  sedentary: { label: "Mostly sitting", factor: 1.2 },
  light: { label: "Lightly active", factor: 1.375 },
  moderate: { label: "Moderately active", factor: 1.55 },
  high: { label: "Very active", factor: 1.725 },
};

export interface BodyStats {
  sex: "female" | "male";
  age: number;
  height: number;
  weight: number;
  activity: keyof typeof ACTIVITY;
  aim: "lose" | "maintain" | "gain";
  targetWeight?: number;
}

export function suggestGoals(stats: BodyStats): {
  targets: GoalTargets;
  reference: NonNullable<Goals["reference"]>;
} | null {
  const { sex, age, height, weight, activity, aim, targetWeight } = stats;
  // Mifflin-St Jeor estimates resting energy, then activity estimates daily use.
  const resting = 10 * weight + 6.25 * height - 5 * age + (sex === "male" ? 5 : -161);
  const maintenance = Math.round(resting * ACTIVITY[activity].factor);
  const adultFloor = sex === "male" ? 1500 : 1200;
  const weightFloor = 18.5 * (height / 100) ** 2;
  if (aim === "lose" && ((targetWeight ?? weight) < weightFloor || weight < weightFloor ||
      maintenance <= adultFloor)) return null;

  const adjustment = Math.min(300, Math.round(maintenance * 0.1));
  const daily = maintenance + (aim === "lose" ? -adjustment : aim === "gain" ? adjustment : 0);
  const kcal = Math.min(6000, Math.max(adultFloor, daily));
  const carb_g = Math.min(600, Math.round(kcal * 0.5 / 4));
  const fat_g = Math.round(kcal * 0.3 / 9);
  return {
    targets: {
      kcal,
      protein_g: Math.round((kcal - carb_g * 4 - fat_g * 9) / 4),
      carb_g,
      fat_g,
      fiber_g: Math.round(kcal * 14 / 1000),
    },
    reference: {
      bmr_kcal: Math.round(resting),
      tdee_kcal: maintenance,
      current_weight_kg: weight,
      target_weight_kg: targetWeight,
    },
  };
}
