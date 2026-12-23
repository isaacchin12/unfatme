/**
 * Typed API client for the UnfatMe backend.
 *
 * Sends Telegram initData as the X-Init-Data header on every request.
 * In dev (no Telegram context), the header is empty and the backend uses
 * WEBAPP_DEV_USER to identify the caller.
 */

import type {
  TodayResponse,
  DetectResponse,
  Alternative,
  MealItem,
  ConfirmItem,
  ConfirmResponse,
  WallResponse,
  MealDetail,
  UpdateMealItemRequest,
  AddMealItemRequest,
  MealMetaPatchRequest,
  SplitMealRequest,
  SplitIntoRequest,
  HistoryResponse,
  Goals,
  GoalTargets,
  SavedMealsResponse,
  SavedMeal,
  SavedMealRequest,
  Per100g,
} from "../types/api";

export interface FrequentFood {
  fdc_id: number;
  name: string;
  times: number;
  avg_portion_g: number;
  source: string;
  per100g: Per100g;
}

export interface OnboardingStatus {
  pending: boolean;
  free_analysis_limit: number;
}

export interface ScanBudget {
  limit: number | null;
  remaining: number | null;
}

// Base URL: empty string means same origin (the FastAPI server serves both
// the static bundle and the API). Override with VITE_API_BASE for local dev.
const BASE = import.meta.env.VITE_API_BASE ?? "";

function initData(): string {
  return window.Telegram?.WebApp.initData ?? "";
}

export class FreeLimitError extends Error {
  ownerContact: string;
  analysesUsed: number;
  limit: number;

  constructor(message: string, ownerContact = "", analysesUsed = 0, limit = 40) {
    super(message);
    this.name = "FreeLimitError";
    this.ownerContact = ownerContact;
    this.analysesUsed = analysesUsed;
    this.limit = limit;
  }
}

// Turn a Telegram @handle or t.me link into a safe https URL, or null.
export function contactUrl(contact: string): string | null {
  const c = contact.trim();
  if (!c) return null;
  if (/^@[A-Za-z0-9_]{3,}$/.test(c)) return `https://t.me/${c.slice(1)}`;
  if (/^https?:\/\/t\.me\/[A-Za-z0-9_/+?=.-]+$/i.test(c)) return c;
  if (/^t\.me\/[A-Za-z0-9_/+?=.-]+$/i.test(c)) return `https://${c}`;
  return null;
}

async function parseErrorResponse(
  method: string,
  path: string,
  res: Response
): Promise<Error> {
  const text = await res.text().catch(() => "");
  if (res.status === 429 && text) {
    try {
      const parsed = JSON.parse(text) as {
        detail?: {
          code?: string;
          message?: string;
          owner_contact?: string;
          analyses_used?: number;
          limit?: number;
        };
      };
      if (parsed?.detail?.code === "free_limit_reached" && parsed.detail.message) {
        return new FreeLimitError(
          parsed.detail.message,
          parsed.detail.owner_contact ?? "",
          parsed.detail.analyses_used ?? 0,
          parsed.detail.limit ?? 40
        );
      }
    } catch {
      // Fall through to generic Error below.
    }
  }
  return new Error(`${method} ${path} -> ${res.status}: ${text}`);
}

async function request<T>(
  method: string,
  path: string,
  options: { body?: unknown; formData?: FormData } = {}
): Promise<T> {
  const headers: Record<string, string> = {
    "X-Init-Data": initData(),
  };
  let body: BodyInit | undefined;

  if (options.formData) {
    body = options.formData;
    // Let the browser set Content-Type with the boundary.
  } else if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }

  const res = await fetch(`${BASE}${path}`, { method, headers, body });
  if (!res.ok) {
    throw await parseErrorResponse(method, path, res);
  }
  return res.json() as Promise<T>;
}

export const api = {
  today(): Promise<TodayResponse> {
    return request("GET", "/api/today");
  },

  usage(): Promise<ScanBudget> {
    return request("GET", "/api/usage");
  },

  async image(hash: string): Promise<string> {
    // <img src> cannot carry the X-Init-Data header, so fetch the blob
    // manually and hand back an object URL. The caller revokes it on unmount.
    const res = await fetch(`${BASE}/api/image/${hash}`, {
      headers: { "X-Init-Data": initData() },
    });
    if (!res.ok) throw new Error(`image ${hash} -> ${res.status}`);
    const blob = await res.blob();
    return URL.createObjectURL(blob);
  },

  detect(files: File[]): Promise<DetectResponse> {
    const fd = new FormData();
    files.forEach((f) => fd.append("images", f));
    return request("POST", "/api/detect", { formData: fd });
  },

  // Streaming twin of detect(). Streams NDJSON: {type:"log",msg} lines as the
  // pipeline works, then a terminal {type:"done",result} carrying the same
  // DetectResponse shape detect() returns. onLog is called per log line so the
  // caller can render a live feed. Resolves with the draft once done arrives.
  // Pass an AbortSignal to cancel mid-flight (e.g. user pressed back).
  async detectStream(
    files: File[],
    onLog: (msg: string) => void,
    signal?: AbortSignal
  ): Promise<DetectResponse> {
    const fd = new FormData();
    files.forEach((f) => fd.append("images", f));
    // Do not set Content-Type; the browser adds the multipart boundary.
    const res = await fetch(`${BASE}/api/detect-stream`, {
      method: "POST",
      headers: { "X-Init-Data": initData() },
      body: fd,
      signal,
    });
    if (!res.ok) {
      throw await parseErrorResponse("POST", "/api/detect-stream", res);
    }

    const reader = res.body!.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let result: DetectResponse | null = null;

    const handleLine = (line: string) => {
      const trimmed = line.trim();
      if (!trimmed) return;
      let obj: Record<string, unknown>;
      try {
        obj = JSON.parse(trimmed) as Record<string, unknown>;
      } catch {
        // Malformed line (e.g., stream truncated by a timeout). Skip it.
        return;
      }
      if (obj.type === "log") onLog((obj.msg as string) ?? "");
      else if (obj.type === "done") result = (obj.result as DetectResponse) ?? null;
      else if (obj.type === "error") {
        // Backend signals a pipeline failure. Surface it so the catch in
        // runDetect can show the retry UI.
        throw new Error((obj.detail as string) ?? "detection_failed");
      }
    };

    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let nl: number;
      while ((nl = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, nl);
        buffer = buffer.slice(nl + 1);
        handleLine(line);
      }
    }
    // Flush any trailing line the stream did not newline-terminate.
    if (buffer.trim()) handleLine(buffer);

    if (!result) throw new Error("detect-stream ended without a done event");
    return result;
  },

  alternatives(q: string): Promise<Alternative[]> {
    return request("GET", `/api/alternatives?q=${encodeURIComponent(q)}`);
  },

  // What a typed food will log as. match is only set once the free analyses
  // are used up and the local database has a hit.
  resolveTyped(q: string): Promise<{ exhausted: boolean; match: MealItem | null }> {
    return request("GET", `/api/resolve-typed?q=${encodeURIComponent(q)}`);
  },

  confirm(
    items: ConfirmItem[],
    images: File[],
    notes?: string,
    analysisKey?: string,
  ): Promise<ConfirmResponse> {
    // Macro contract: see the header of types/api.ts.
    const fd = new FormData();
    fd.append("data", JSON.stringify({ items, notes, analysis_key: analysisKey }));
    images.forEach((f) => fd.append("images", f));
    return request("POST", "/api/confirm", { formData: fd });
  },

  meals(limit = 20, offset = 0): Promise<WallResponse> {
    return request("GET", `/api/meals?limit=${limit}&offset=${offset}`);
  },

  meal(id: number): Promise<MealDetail> {
    return request("GET", `/api/meal/${id}`);
  },

  deleteMeal(id: number): Promise<{ deleted: boolean }> {
    return request("DELETE", `/api/meal/${id}`);
  },

  patchMealItem(
    mealId: number,
    itemId: number,
    body: UpdateMealItemRequest
  ): Promise<MealDetail> {
    return request("PATCH", `/api/meal/${mealId}/item/${itemId}`, { body });
  },

  history(range = "week"): Promise<HistoryResponse> {
    return request("GET", `/api/history?range=${range}`);
  },

  goals(): Promise<Goals> {
    return request("GET", "/api/goals");
  },

  patchGoals(body: GoalTargets & { reference?: Goals["reference"] }): Promise<Goals> {
    return request("PATCH", "/api/goals", { body });
  },

  onboarding(): Promise<OnboardingStatus> {
    return request("GET", "/api/onboarding");
  },

  completeOnboarding(): Promise<{ pending: false }> {
    return request("POST", "/api/onboarding/complete");
  },

  detectText(text: string): Promise<DetectResponse> {
    return request("POST", "/api/detect-text", { body: { text } });
  },

  savedMeals(): Promise<SavedMealsResponse> {
    return request("GET", "/api/saved-meals");
  },

  saveSavedMeal(body: SavedMealRequest): Promise<SavedMeal> {
    return request("POST", "/api/saved-meals", { body });
  },

  deleteSavedMeal(id: number): Promise<{ deleted: boolean }> {
    return request("DELETE", `/api/saved-meals/${id}`);
  },

  logSavedMeal(id: number): Promise<ConfirmResponse> {
    return request("POST", `/api/saved-meals/${id}/log`);
  },

  frequentFoods(): Promise<FrequentFood[]> {
    return request("GET", "/api/frequent-foods");
  },

  // --- Post-log meal editing ---

  deleteMealItem(
    mealId: number,
    itemId: number
  ): Promise<MealDetail | { deleted_meal: true }> {
    return request("DELETE", `/api/meal/${mealId}/item/${itemId}`);
  },

  addMealItem(mealId: number, body: AddMealItemRequest): Promise<MealDetail> {
    return request("POST", `/api/meal/${mealId}/item`, { body });
  },

  patchMeal(mealId: number, body: MealMetaPatchRequest): Promise<MealDetail> {
    return request("PATCH", `/api/meal/${mealId}`, { body });
  },

  splitMeal(mealId: number, body: SplitMealRequest): Promise<MealDetail> {
    return request("POST", `/api/meal/${mealId}/split`, { body });
  },

  splitMealInto(
    mealId: number,
    body: SplitIntoRequest
  ): Promise<{ meal_ids: number[] }> {
    return request("POST", `/api/meal/${mealId}/split-into`, { body });
  },

  relogMeal(mealId: number): Promise<{ meal_id: number; totals: TodayResponse }> {
    return request("POST", `/api/meal/${mealId}/relog`);
  },
} as const;
