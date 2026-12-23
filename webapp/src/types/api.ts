/**
 * API contract types for the UnfatMe Mini App.
 *
 * Macro unit contract (canonical, do not deviate):
 *   - The server emits per-100g macros + portion_g for every item.
 *   - Display value = per100g.x * portion_g / 100
 *   - The gram stepper rescales locally (no server call needed).
 *   - /api/confirm re-resolves items server-side, so the client per100g block
 *     is display only, except for a user macro_override, or an item with no
 *     fdc_id once the free analyses are used up.
 *
 * Confidence color thresholds (presentational):
 *   >= 0.85  green  var(--hi)
 *   >= 0.65  amber  var(--mid)
 *    < 0.65  red    var(--lo)
 *
 * Backend CONFIDENCE_THRESHOLD = 0.55 drives needs_review, separate concern.
 */

// Per-100g macro block emitted by the server for every draft item.
export interface Per100g {
  kcal: number;
  protein_g: number;
  carb_g: number;
  fat_g: number;
  fiber_g: number;
}

// Bounding box in percent (0..100) of the original image.
// Keys match the prototype: l = left, t = top, w = width, h = height.
export interface BBox {
  l: number;
  t: number;
  w: number;
  h: number;
}

// One item in a draft or confirmed meal.
export interface MealItem {
  food: string;        // display name (matched_name or detected)
  portion_g: number;
  confidence: number;
  source: string;      // e.g. "usda", "sg_local", "manual", "unmatched"
  fdc_id: number | null;
  per100g: Per100g;
  bbox: BBox | null;
  photo_index?: number;   // which album frame this food sits in (multi-photo box filter)
  macro_override?: boolean; // client maps this flag to macroOverride
  analysis_item_index?: number;
}

// Absolute macro totals for a meal or day.
export interface MacroTotals {
  kcal: number;
  protein_g: number;
  carb_g: number;
  fat_g: number;
  fiber_g?: number;   // included in /api/today totals; absent on older meal-level responses
}

// Response from POST /api/detect.
export interface DetectResponse {
  items: MealItem[];
  totals: MacroTotals;
  notes: string;
  analysis_key?: string;
}

// Optional BMR/TDEE reference figures stored alongside goals. Every key is
// optional; the Goals view omits missing or null values.
export interface GoalsReference {
  bmr_kcal?: number;
  tdee_kcal?: number;
  deficit_kcal?: number;
  weekly_loss_target_kg?: number;
  current_weight_kg?: number | null;
  target_weight_kg?: number | null;
  timeline_weeks?: number;
}

// Daily goal targets stored per user.
export interface GoalTargets {
  kcal: number;
  protein_g: number;
  carb_g: number;
  fat_g: number;
  fiber_g: number;
}

export interface Goals extends GoalTargets {
  is_default: boolean;
  reference?: GoalsReference;
}

// One meal summary in the Today meal list. Distinct from totals.meals (a count).
export interface MealSummary {
  id: number;
  title: string;
  logged_at: string;   // ISO8601 UTC, client formats time
  item_count: number;
  total_kcal: number;
  image_hash: string | null;   // null for text-logged meals
}

// Response from GET /api/today.
export interface TodayResponse {
  totals: MacroTotals & { date: string; meals: number };
  goals: Goals;
  progress: string;  // pre-rendered text, shown in /today bot command style
  meals: MealSummary[];   // NEW, distinct from totals.meals
}

// One candidate from GET /api/alternatives.
export interface Alternative {
  fdc_id: number;
  food: string;
  per100g: Per100g;
  source: string;
}

// Item shape posted to POST /api/confirm.
// Macro contract: see the header of this file.
export interface ConfirmItem {
  food: string;
  portion_g: number;
  confidence: number;
  source: string;
  fdc_id: number | null;
  per100g?: Per100g;        // sent when macro_override is true or source is "estimate"/"unmatched"
  macro_override?: boolean; // user manually set macros in the review screen
  analysis_item_index?: number;
}

// Request body for POST /api/confirm.
// Images are sent as multipart fields alongside this JSON blob.
export interface ConfirmRequest {
  items: ConfirmItem[];
  notes?: string;
  analysis_key?: string;
}

// Response from POST /api/confirm.
export interface ConfirmResponse {
  meal_id: number;
  totals: TodayResponse;
}

// --------------------------------------------------------------------------
// Phase 3: Photo Wall + Meal Detail
// --------------------------------------------------------------------------

// Wall meal summary. Extends the Today shape with local_date for By-day grouping.
export interface WallMeal extends MealSummary {
  local_date: string;   // YYYY-MM-DD in the user's tz
}

export interface WallResponse {
  meals: WallMeal[];
  has_more: boolean;
}

// One item row in Meal Detail. Macros are stored values, never recomputed on read.
export interface MealDetailItem {
  id: number;
  fdc_id: number | null;   // present when matched to a USDA record
  food: string;
  portion_g: number;
  kcal: number;
  protein_g: number;
  carb_g: number;
  fat_g: number;
  fiber_g: number;
  confidence: number;
}

// Manual edit of one logged item. All fields optional; only the supplied ones
// are written server-side. This is a scoped manual override, not a re-estimate.
// fdc_id / new_food: food-change path (server resolves USDA macros; client macros ignored).
export interface UpdateMealItemRequest {
  fdc_id?: number;
  new_food?: string;
  portion_g?: number;
  kcal?: number;
  protein_g?: number;
  carb_g?: number;
  fat_g?: number;
  fiber_g?: number;
}

// Add a new item to an already-logged meal.
// Priority: fdc_id > new_food > manual (name + macros).
export interface AddMealItemRequest {
  fdc_id?: number;
  new_food?: string;
  portion_g: number;
  // Manual-entry fallback: used when fdc_id and new_food are absent.
  name?: string;
  kcal?: number;
  protein_g?: number;
  carb_g?: number;
  fat_g?: number;
  fiber_g?: number;
}

// Edit a meal's metadata.
export interface MealMetaPatchRequest {
  title?: string;
  meal_type?: string;
  notes?: string;
  logged_at?: string;   // ISO8601 UTC
}

// Split a meal in place.
export interface SplitMealRequest {
  fraction?: number;    // uniform multiplier for every item
  shares?: number[];    // per-item multipliers (length must equal item count)
}

// Split a meal into separate records.
export interface SplitIntoRequest {
  shares: number[];     // >= 2 entries
}

export interface MealDetail {
  id: number;
  title: string;
  meal_type: string | null;
  notes: string | null;
  logged_at: string;
  image_hash: string | null;
  image_path: string;
  image_hashes: string[];   // all image hashes for this meal, primary first
  total_kcal: number;
  total_protein_g: number;
  total_carb_g: number;
  total_fat_g: number;
  total_fiber_g: number;
  items: MealDetailItem[];
}

// --------------------------------------------------------------------------
// Phase 3: Trends
// --------------------------------------------------------------------------

// One day in the 7-day weekly series. Missing days are gap-filled to zero server-side.
export interface HistoryDay {
  date: string;        // YYYY-MM-DD
  kcal: number;
  protein_g: number;
  carb_g: number;
  fat_g: number;
  meals: number;
}

// Response from GET /api/history?range=week.
export interface HistoryResponse {
  days: HistoryDay[];          // exactly 7, oldest first
  streak: number;
  avg_kcal: number;
  avg_protein: number;
  days_within_goal: number;
  total_meals: number;
  // Delta indicators for the Averages stat cards.
  kcal_delta_pct: number | null;    // % change vs the prior 7-day window; null when no prior data
  protein_goal: number;             // user's protein goal in g (for on-target badge)
  active_days: number;              // days this week that had at least one meal
  prev_days_within_goal: number;    // days-within-goal for the previous week
}

// --------------------------------------------------------------------------
// Helpers
// --------------------------------------------------------------------------

/** The only place in the client where macros are scaled. */
export function displayMacro(per100g: number, portion_g: number): number {
  return Math.round((per100g * portion_g) / 100);
}

/** Confidence CSS class name. */
export function confClass(conf: number): "hi" | "mid" | "lo" {
  return conf >= 0.85 ? "hi" : conf >= 0.65 ? "mid" : "lo";
}

// --------------------------------------------------------------------------
// Saved meals
// --------------------------------------------------------------------------

export interface SavedMealItem {
  name: string;
  fdc_id: number | null;
  portion_g: number;
  per100g: Per100g;
  macro_override: boolean;
  source: string;
}

export interface SavedMeal {
  id: number;
  name: string;
  item_count: number;
  items: SavedMealItem[];
  totals: MacroTotals;
  updated_at: string;
}

export interface SavedMealsResponse {
  saved: SavedMeal[];
}

export interface SavedMealItemRequest {
  food: string;
  fdc_id: number | null;
  portion_g: number;
  per100g: Per100g;
  macro_override: boolean;
  source: string;
}

export interface SavedMealRequest {
  name: string;
  items: SavedMealItemRequest[];
  id?: number;
}
