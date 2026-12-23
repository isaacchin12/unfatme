"""
Two-stage calorie estimation pipeline for the Telegram calorie bot.

See docs/CALCULATION_FLOW.md for detection, food resolution, and macro calculation.

Stack: Python, OpenRouter, USDA FDC API, SQLite (logging helper included).

Env vars required:
    OPENROUTER_API_KEY   - your OpenRouter key
    USDA_FDC_API_KEY     - free key from https://fdc.nal.usda.gov/api-key-signup.html
                           (use "DEMO_KEY" for low-volume testing)

Usage:
    from calorie_pipeline import estimate_from_image, log_meal

    result = estimate_from_image(image_bytes)
    print(result.total_kcal, result.items)
    log_meal(user_id=123, result=result, db_path="calories.db")
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import sqlite3
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any

import requests

import model_usage

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
USDA_SEARCH_URL = "https://api.nal.usda.gov/fdc/v1/foods/search"
USDA_FOOD_URL = "https://api.nal.usda.gov/fdc/v1/food/{fdc_id}"

VISION_MODEL = os.getenv("VISION_MODEL", "google/gemini-3.1-flash-lite")
MATCH_MODEL = os.getenv("MATCH_MODEL", "google/gemma-4-26b-a4b-it")

OPENROUTER_KEY = os.getenv("OPENROUTER_API_KEY", "")
USDA_KEY = os.getenv("USDA_FDC_API_KEY", "DEMO_KEY")

# USDA nutrient IDs
NUT_KCAL = 1008      # Energy (kcal)
NUT_PROTEIN = 1003   # Protein (g)
NUT_FAT = 1004       # Total lipid / fat (g)
NUT_CARB = 1005      # Carbohydrate, by difference (g)
NUT_FIBER = 1079     # Fiber, total dietary (g)

REQUEST_TIMEOUT = 60

_resolve_logger = logging.getLogger("calorie.resolve")
# Meal details belong only in the authenticated scan's live progress feed.
scan_progress: ContextVar[Callable[[str], None] | None] = ContextVar("scan_progress", default=None)


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #

@dataclass
class DetectedFood:
    food: str
    portion_g: float
    confidence: float = 0.5
    raw_count: float | None = None  # e.g. "2 eggs" before gram conversion
    merged_count: int = 1  # >1 when this food was merged across album photos
    bbox: list[float] | None = None  # [x,y,w,h] 0..1, draft only
    photo_index: int = 0  # which album frame this food is most visible in
    cooking_method: str = "unknown"  # grilled/steamed/boiled/baked/raw/pan-fried/deep-fried/sauced/unknown
    scale_ref: str = ""  # scale reference used to estimate portion (informational)


@dataclass
class ResolvedItem:
    detected: str
    portion_g: float
    confidence: float
    matched_name: str | None
    fdc_id: int | None
    kcal: float
    protein_g: float
    carb_g: float
    fat_g: float
    matched: bool
    source: str = "usda"
    bbox: list[float] | None = None  # [x,y,w,h] 0..1, draft only
    photo_index: int = 0  # which album frame this food is most visible in
    fiber_g: float = 0.0  # dietary fiber; 0 for LLM-estimated or unmatched items


@dataclass
class MealEstimate:
    items: list[ResolvedItem] = field(default_factory=list)
    notes: str = ""

    @property
    def total_kcal(self) -> float:
        return round(sum(i.kcal for i in self.items), 1)

    @property
    def total_protein_g(self) -> float:
        return round(sum(i.protein_g for i in self.items), 1)

    @property
    def total_carb_g(self) -> float:
        return round(sum(i.carb_g for i in self.items), 1)

    @property
    def total_fat_g(self) -> float:
        return round(sum(i.fat_g for i in self.items), 1)

    @property
    def total_fiber_g(self) -> float:
        return round(sum(i.fiber_g for i in self.items), 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [asdict(i) for i in self.items],
            "totals": {
                "kcal": self.total_kcal,
                "protein_g": self.total_protein_g,
                "carb_g": self.total_carb_g,
                "fat_g": self.total_fat_g,
            },
            "notes": self.notes,
        }


# --------------------------------------------------------------------------- #
# OpenRouter helper
# --------------------------------------------------------------------------- #

def _openrouter_chat(model: str, messages: list[dict], max_tokens: int = 1024) -> str:
    if not OPENROUTER_KEY:
        raise RuntimeError("OPENROUTER_API_KEY not set")
    delays = [1, 3]  # sleep before attempt 2, then attempt 3
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = requests.post(
                OPENROUTER_URL,
                headers={
                    "Authorization": f"Bearer {OPENROUTER_KEY}",
                    "Content-Type": "application/json",
                },
                json={"model": model, "messages": messages, "max_tokens": max_tokens},
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            response = resp.json()
            model_usage.record(model, response)
            choice = response["choices"][0]
            if choice.get("finish_reason") == "length":
                # The model hit the output cap before closing its JSON (reasoning
                # models can burn the budget thinking on a busy plate). Log it so
                # the truncation is diagnosable; _extract_json salvages what it can.
                _resolve_logger.warning(
                    "openrouter response truncated (finish_reason=length, max_tokens=%d)",
                    max_tokens,
                )
            return choice["message"]["content"]
        except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
            # 4xx other than 429 are caller errors: do not retry.
            if isinstance(exc, requests.HTTPError):
                status = exc.response.status_code if exc.response is not None else None
                if status is not None and 400 <= status < 500 and status != 429:
                    raise
            last_exc = exc
            if attempt < len(delays):
                _resolve_logger.warning(
                    "openrouter call failed (%s), retrying in %ds (attempt %d/3)",
                    type(exc).__name__, delays[attempt], attempt + 2,
                )
                time.sleep(delays[attempt])
    raise last_exc  # type: ignore[misc]


def _extract_json(text: str) -> Any:
    """Strip markdown fences and parse JSON, tolerating minor preamble."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.startswith("json"):
            text = text[4:]
        text = text.strip().rstrip("`").strip()
    # Strip any preamble up to the first JSON opener. Use the EARLIEST of [ or {
    # by position, not a fixed [-before-{ preference: a top-level object that
    # contains an array (the unified label/food shape) must not be truncated to
    # its inner array.
    positions = [i for i in (text.find("["), text.find("{")) if i != -1]
    if positions:
        text = text[min(positions):]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # The model output was cut off (e.g. a vision response truncated mid-array
        # on a busy plate, leaving an unterminated string). Salvage every complete
        # element emitted before the break so detection returns a usable draft
        # instead of failing outright. Non-array or unsalvageable text re-raises.
        salvaged = _salvage_json_array(text)
        if salvaged is not None:
            _resolve_logger.warning(
                "JSON truncated; salvaged %d complete element(s)", len(salvaged)
            )
            return salvaged
        raise


def _salvage_json_array(text: str) -> list | None:
    """Recover complete elements from a truncated JSON array.

    A response cut off mid-item leaves an unterminated string and an unbalanced
    bracket, so a plain json.loads rejects the whole thing. We decode element by
    element and stop at the first incomplete one, returning everything that parsed
    cleanly. Returns None when the text is not an array or nothing was recovered."""
    if not text.startswith("["):
        return None
    decoder = json.JSONDecoder()
    idx = 1  # past the opening bracket
    n = len(text)
    items: list = []
    while idx < n:
        while idx < n and text[idx] in " \t\r\n,":
            idx += 1
        if idx >= n or text[idx] == "]":
            break
        try:
            value, idx = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            break  # this element was truncated; keep the complete ones before it
        items.append(value)
    return items or None


# --------------------------------------------------------------------------- #
# Stage 1: Vision detection
# --------------------------------------------------------------------------- #

VISION_PROMPT = """You are a food recognition system. Identify every distinct food \
and drink in this image. For each, estimate the portion in GRAMS (convert counts \
like "2 eggs" to grams: 1 large egg ~= 50g). Before estimating grams, commit to a \
visible scale reference (e.g. "26cm dinner plate", "standard fork", "hand", or \
"default 26cm plate" if nothing is visible) and use it consistently. Also identify \
the cooking method for each item.

Only include food and drink that is clearly intended for this person to consume \
(i.e. what is directly in front of them or on their own plate/tray). Ignore food \
at other tables, background objects, items belonging to other diners, and \
multi-portion displays where the full quantity is not for this person.

Return ONLY a JSON array, no prose. Each element:
{"food": "<specific name, e.g. 'steamed white rice'>", "portion_g": <number>, \
"raw_count": <number or null>, "confidence": <0.0-1.0>, \
"cooking_method": "<one of: grilled, steamed, boiled, baked, raw, pan-fried, deep-fried, sauced, unknown>", \
"scale_ref": "<scale reference used, e.g. '26cm dinner plate'>", \
"box_2d": [ymin, xmin, ymax, xmax]}

box_2d is the tightest bounding box around this food in the image, as four \
integers from 0 to 1000 in [ymin, xmin, ymax, xmax] order (origin top-left, \
normalized to image dimensions).

If the image contains no food, return []."""


VISION_PROMPT_MULTI = """You are a food recognition system. These images are \
MULTIPLE PHOTOS OF THE SAME SINGLE MEAL, taken from different angles. The same \
dish often appears in several photos (e.g. a bowl of rice visible in the \
background of three shots). Identify each DISTINCT food or drink ONCE across the \
whole set. Do NOT count an item multiple times just because it appears in more \
than one photo. Only list an item more than once if there are genuinely two \
separate servings of it on the table.

Only include food and drink that is clearly intended for this person to consume \
(i.e. what is directly in front of them or on their own plate/tray). Ignore food \
at other tables, background objects, items belonging to other diners, and \
multi-portion displays where the full quantity is not for this person.

For each distinct food, estimate the TOTAL portion in GRAMS for the meal \
(convert counts like "2 eggs" to grams: 1 large egg ~= 50g). Before estimating \
grams, commit to a visible scale reference (e.g. "26cm dinner plate", "fork", \
"hand", or "default 26cm plate" if nothing is visible). Also identify the cooking \
method for each item.

Return ONLY a JSON array, no prose. Each element:
{"food": "<specific name, e.g. 'steamed white rice'>", "portion_g": <number>, \
"raw_count": <number or null>, "confidence": <0.0-1.0>, \
"cooking_method": "<one of: grilled, steamed, boiled, baked, raw, pan-fried, deep-fried, sauced, unknown>", \
"scale_ref": "<scale reference used, e.g. '26cm dinner plate'>", \
"box_2d": [ymin, xmin, ymax, xmax], "photo_index": <0-based index of the photo \
this food is most visible in>}

box_2d is the tightest bounding box around this food, as four integers from 0 to \
1000 in [ymin, xmin, ymax, xmax] order (origin top-left, normalized to the \
dimensions of the photo named by photo_index).

If the images contain no food, return []."""


LABEL_VISION_PROMPT = """You are a nutrition image classifier. Look at this image \
and decide whether it shows:
A) A NUTRITION FACTS PANEL or printed nutritional information label (the rectangular \
panel listing per-serving macros), or
B) Actual food or a meal.

If it is a NUTRITION FACTS PANEL, read the printed numbers exactly as shown and \
return ONLY this JSON, no prose:
{"type": "label", "product_name": "<product name, or 'Unknown product' if not visible>", \
"serving_size_g": <serving size in grams as a number>, \
"kcal": <calories per serving as a number>, \
"protein_g": <protein per serving in grams as a number>, \
"carb_g": <total carbohydrate per serving in grams as a number>, \
"fat_g": <total fat per serving in grams as a number>, \
"fiber_g": <dietary fiber per serving in grams as a number, or null if not shown>}

If it is food or a meal, identify every distinct food or drink and estimate the \
portion in GRAMS (convert counts like "2 eggs" to grams: 1 large egg is about 50g). \
Commit to a visible scale reference (e.g. "26cm plate", "fork", or "default 26cm \
plate" if none is visible) and identify the cooking method for each item. \
NEVER include calorie or macro values for food items, only portion in grams. The \
calories are computed separately from a food database, so a food item must never \
carry kcal. Return ONLY this JSON, no prose:
{"type": "food", "items": [{"food": "<specific name>", "portion_g": <number>, \
"raw_count": <number or null>, "confidence": <0.0-1.0>, \
"cooking_method": "<grilled|steamed|boiled|baked|raw|pan-fried|deep-fried|sauced|unknown>", \
"scale_ref": "<reference used, e.g. '26cm plate'>", \
"box_2d": [ymin, xmin, ymax, xmax]}]}

box_2d is the tightest bounding box around the food, four integers from 0 to 1000 \
in [ymin, xmin, ymax, xmax] order (origin top-left, normalized to image dimensions).
If the image is food but contains no detectable food, return {"type": "food", "items": []}.
Return ONLY the JSON object."""


def _parse_detected(parsed: list) -> list[DetectedFood]:
    """Turn the vision/text model's JSON array into DetectedFood, skipping any
    malformed entries. Shared by detect_foods and detect_foods_multi."""
    foods: list[DetectedFood] = []
    for item in parsed:
        try:
            # Convert Gemini's native [ymin,xmin,ymax,xmax]/1000 to [x,y,w,h] 0..1.
            # Range guard runs AFTER conversion; pixel coords (>1000) reject to None.
            bbox = None
            raw = item.get("box_2d")
            if isinstance(raw, (list, tuple)) and len(raw) == 4:
                try:
                    ymin, xmin, ymax, xmax = (float(v) for v in raw)
                    cand = [round(xmin / 1000, 4), round(ymin / 1000, 4),
                            round((xmax - xmin) / 1000, 4), round((ymax - ymin) / 1000, 4)]
                    if all(0.0 <= v <= 1.0 for v in cand):
                        bbox = cand
                except (ValueError, TypeError):
                    bbox = None
            foods.append(
                DetectedFood(
                    food=str(item["food"]).strip(),
                    portion_g=float(item["portion_g"]),
                    confidence=float(item.get("confidence", 0.5)),
                    raw_count=item.get("raw_count"),
                    bbox=bbox,
                    photo_index=int(item.get("photo_index", 0) or 0),
                    cooking_method=str(item.get("cooking_method") or "unknown").lower().strip(),
                    scale_ref=str(item.get("scale_ref") or "").strip(),
                )
            )
        except (KeyError, ValueError, TypeError):
            continue
    return foods


# Long-edge cap for the copy of a photo sent to the vision model. Must stay >= 1568
# so nutrition-label OCR in detect_image_auto keeps printed numbers legible. Only the
# in-memory copy handed to the model is shrunk; the photo persisted to disk is untouched.
VISION_MAX_EDGE = 1568


def _downscale_for_vision(image_bytes: bytes, media_type: str) -> tuple[bytes, str]:
    """Shrink an oversized photo before it is base64-encoded for the vision model.

    Fail-open: on any error (Pillow missing, decode failure, corrupt or unsupported
    bytes) the original bytes and media_type are returned unchanged. Images already
    within VISION_MAX_EDGE pass through byte-for-byte with no re-encode or upscale.
    """
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(image_bytes)) as img:
            long_edge = max(img.width, img.height)
            if long_edge <= VISION_MAX_EDGE:
                # Small image: return the original bytes untouched. Any EXIF
                # orientation flag rides along and the decoder on the other side
                # honors it, exactly as before this change.
                return image_bytes, media_type
            # Re-encoding to JPEG drops the EXIF block, so bake in any orientation
            # flag first or a rotated phone photo would reach the model sideways.
            img = ImageOps.exif_transpose(img)
            long_edge = max(img.width, img.height)
            scale = VISION_MAX_EDGE / long_edge
            new_size = (round(img.width * scale), round(img.height * scale))
            resized = img.resize(new_size, Image.LANCZOS)
            if resized.mode not in ("RGB", "L"):
                resized = resized.convert("RGB")
            buf = io.BytesIO()
            resized.save(buf, format="JPEG", quality=85)
            return buf.getvalue(), "image/jpeg"
    except Exception as exc:  # noqa: BLE001 - fail-open by contract
        logging.debug("vision downscale skipped, passing original bytes: %s", exc)
        return image_bytes, media_type


def detect_foods(image_bytes: bytes, media_type: str = "image/jpeg") -> list[DetectedFood]:
    image_bytes, media_type = _downscale_for_vision(image_bytes, media_type)
    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:{media_type};base64,{b64}"
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": VISION_PROMPT},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }
    ]
    raw = _openrouter_chat(VISION_MODEL, messages, max_tokens=4096)
    return _parse_detected(_extract_json(raw))


def detect_foods_multi(images: list[tuple[bytes, str]]) -> list[DetectedFood]:
    """Vision detection over several photos of ONE meal in a single call. The
    model is told to identify each distinct food once across all frames."""
    content: list[dict] = [{"type": "text", "text": VISION_PROMPT_MULTI}]
    for image_bytes, media_type in images:
        image_bytes, media_type = _downscale_for_vision(image_bytes, media_type)
        b64 = base64.b64encode(image_bytes).decode("ascii")
        content.append(
            {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{b64}"}}
        )
    messages = [{"role": "user", "content": content}]
    # Bigger budget than the single-image path: a meal shot from many angles can
    # surface more distinct foods.
    raw = _openrouter_chat(VISION_MODEL, messages, max_tokens=6144)
    return _parse_detected(_extract_json(raw))


def _merge_detected(foods: list[DetectedFood]) -> list[DetectedFood]:
    """Auto-merge safety net for the batch path: collapse same-named foods the
    vision model failed to dedup, summing their portions. merged_count tracks how
    many entries were combined so the UI can flag it.

    Caveat: if the model emits the SAME physical serving twice (the same bowl
    seen in two frames), summing over-counts. We accept that here because the
    merge is surfaced explicitly ("merged xN") and the portion stays editable, so
    the user can correct it before logging."""
    groups: dict[str, list[DetectedFood]] = {}
    order: list[str] = []
    for f in foods:
        key = _norm_query(f.food)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(f)

    merged: list[DetectedFood] = []
    for key in order:
        group = groups[key]
        if len(group) == 1:
            merged.append(group[0])
            continue
        head = group[0]
        # Merged groups have no single box: bbox stays None so the UI draws no
        # box for merged_count > 1 items (they still appear in the list).
        merged.append(
            DetectedFood(
                food=head.food,
                portion_g=round(sum(f.portion_g for f in group), 1),
                confidence=max(f.confidence for f in group),
                raw_count=head.raw_count,
                merged_count=len(group),
            )
        )
    return merged


# --------------------------------------------------------------------------- #
# Stage 2a: USDA search + nutrient extraction
# --------------------------------------------------------------------------- #

def _init_cache(conn: sqlite3.Connection) -> None:
    """Permanent USDA cache. USDA records are CC0 and effectively immutable per
    fdc_id, so we cache with no expiry. Two tables:
      - usda_food: per-100g macros keyed by immutable fdc_id
      - usda_query: maps a normalised search string to the candidate fdc_ids
                    (in USDA relevance order) so repeat searches skip the API.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS usda_food (
            fdc_id INTEGER PRIMARY KEY,
            description TEXT, data_type TEXT,
            kcal REAL, protein_g REAL, carb_g REAL, fat_g REAL, fiber_g REAL,
            cached_at TEXT
        );
        CREATE TABLE IF NOT EXISTS usda_query (
            query TEXT PRIMARY KEY,
            fdc_ids TEXT,            -- JSON list, relevance order
            cached_at TEXT
        );
        """
    )
    # Idempotent migration: add fiber_g if this DB was created by an older schema.
    try:
        conn.execute("ALTER TABLE usda_food ADD COLUMN fiber_g REAL DEFAULT 0")
        conn.commit()
    except Exception:
        pass  # column already exists


def _cache_conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    _init_cache(conn)
    # Idempotent migration: add fiber_g when the table was created by an older
    # version of _init_cache. SQLite has no ADD COLUMN IF NOT EXISTS.
    try:
        conn.execute("ALTER TABLE usda_food ADD COLUMN fiber_g REAL DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    return conn


def _norm_query(q: str) -> str:
    return " ".join(q.lower().split())


def usda_search(query: str, page_size: int = 5, db_path: str = "calories.db") -> list[dict]:
    """Search USDA, cached permanently. Returns candidate dicts in the shape
    the matcher expects: description, dataType, fdcId, foodNutrients (per-100g)."""
    norm = _norm_query(query)
    conn = _cache_conn(db_path)
    try:
        row = conn.execute(
            "SELECT fdc_ids FROM usda_query WHERE query=?", (norm,)
        ).fetchone()
        if row:
            fdc_ids = json.loads(row[0])[:page_size]
            cached = [_food_from_cache(conn, fid) for fid in fdc_ids]
            cached = [c for c in cached if c]
            if cached:
                return cached  # full cache hit, zero API calls

        # cache miss -> hit the API
        resp = requests.get(
            USDA_SEARCH_URL,
            params={
                "api_key": USDA_KEY,
                "query": query,
                "pageSize": page_size,
                "dataType": ["Foundation", "SR Legacy", "Survey (FNDDS)"],
            },
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        foods = resp.json().get("foods", [])

        now = datetime.now(timezone.utc).isoformat()
        ordered_ids = []
        for f in foods:
            fid = f.get("fdcId")
            if fid is None:
                continue
            ordered_ids.append(fid)
            per100 = _nutrients_per_100g(f)
            conn.execute(
                "INSERT OR REPLACE INTO usda_food "
                "(fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, fiber_g, cached_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (fid, f.get("description"), f.get("dataType"),
                 per100["kcal"], per100["protein_g"], per100["carb_g"],
                 per100["fat_g"], per100.get("fiber_g", 0.0), now),
            )
        conn.execute(
            "INSERT OR REPLACE INTO usda_query (query, fdc_ids, cached_at) VALUES (?,?,?)",
            (norm, json.dumps(ordered_ids), now),
        )
        conn.commit()
        return foods
    finally:
        conn.close()

usda_api_search = usda_search  # alias; survives the bot's monkeypatch


def _food_from_cache(conn: sqlite3.Connection, fdc_id: int) -> dict | None:
    """Rebuild a candidate dict from the cache in the same shape as a fresh
    API result, so downstream code (_nutrients_per_100g, match_food) is identical."""
    r = conn.execute(
        "SELECT fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, "
        "COALESCE(fiber_g, 0) fiber_g "
        "FROM usda_food WHERE fdc_id=?", (fdc_id,)
    ).fetchone()
    if not r:
        return None
    return {
        "fdcId": r[0], "description": r[1], "dataType": r[2],
        "foodNutrients": [
            {"nutrientId": NUT_KCAL, "value": r[3]},
            {"nutrientId": NUT_PROTEIN, "value": r[4]},
            {"nutrientId": NUT_CARB, "value": r[5]},
            {"nutrientId": NUT_FAT, "value": r[6]},
            {"nutrientId": NUT_FIBER, "value": r[7]},
        ],
    }


def _nutrients_per_100g(food: dict) -> dict[str, float]:
    """Extract kcal/protein/carb/fat/fiber per 100g from a USDA search result.

    Floors all values to 0.0: raw meat entries occasionally carry trace-negative
    carb figures (e.g. -0.3g) due to rounding in the USDA source data.
    """
    out = {"kcal": 0.0, "protein_g": 0.0, "carb_g": 0.0, "fat_g": 0.0, "fiber_g": 0.0}
    for n in food.get("foodNutrients", []):
        nid = n.get("nutrientId")
        val = max(0.0, n.get("value", 0.0) or 0.0)
        if nid == NUT_KCAL:
            out["kcal"] = val
        elif nid == NUT_PROTEIN:
            out["protein_g"] = val
        elif nid == NUT_CARB:
            out["carb_g"] = val
        elif nid == NUT_FAT:
            out["fat_g"] = val
        elif nid == NUT_FIBER:
            out["fiber_g"] = val
    return out


# --------------------------------------------------------------------------- #
# Stage 2b: LLM fuzzy match to the best USDA candidate
# --------------------------------------------------------------------------- #

MATCH_PROMPT = """\
Given a detected food and a list of USDA database candidates, pick the index of the candidate that best matches the detected food. Prefer plain, generic, cooked-as-served entries over branded or raw-ingredient ones unless the detected food is clearly raw or branded. When a cooking method is given, prefer candidates that reflect that preparation (e.g. fried, baked, cooked vs. raw).

The main ingredient and species must match the detected food. Never substitute a different animal (e.g. do not return veal, turkey, or quail for chicken; do not return pork for beef). Avoid "separable fat" or pure trimmed-fat entries unless the detected food is itself a fat or oil.

Detected food: "{food}"
Cooking method: {cooking_method}

Candidates:
{candidates}

Return ONLY a JSON object: {{"index": <int>, "confidence": <0.0-1.0>}}. If none are a reasonable match, return {{"index": -1, "confidence": 0.0}}.
"""


def match_food(detected: str, candidates: list[dict],
               cooking_method: str = "unknown") -> tuple[int, float]:
    if not candidates:
        return -1, 0.0
    lines = []
    for i, cand in enumerate(candidates):
        per100 = _nutrients_per_100g(cand)
        desc = cand.get("description", "")
        dt = cand.get("dataType", "")
        fid = cand.get("fdcId", "")
        lines.append(
            f"{i}: {desc} [{dt}, ~{round(per100.get('kcal', 0))} kcal/100g, fdcId={fid}]"
        )
    listing = "\n".join(lines)
    messages = [
        {"role": "user", "content": MATCH_PROMPT.format(
            food=detected, cooking_method=cooking_method, candidates=listing)}
    ]
    try:
        raw = _openrouter_chat(MATCH_MODEL, messages, max_tokens=128)
        obj = _extract_json(raw)
        idx = int(obj.get("index", -1))
        conf = float(obj.get("confidence", 0.0))
        if 0 <= idx < len(candidates):
            return idx, conf
    except Exception:
        # fall back to first candidate (USDA relevance order)
        return 0, 0.3
    return -1, 0.0


# --------------------------------------------------------------------------- #
# Orchestration helpers
# --------------------------------------------------------------------------- #

def _broaden_query(text: str) -> str:
    """Strip parentheticals and leading word for a broader USDA search.
    e.g. 'steamed white rice' -> 'white rice', 'egg (fried)' -> 'egg'."""
    text = re.sub(r"\s*\(.*?\)", "", text).strip()
    words = text.split()
    return " ".join(words[1:]).strip() if len(words) > 1 else ""


def _llm_macro_enabled() -> bool:
    return os.getenv("LLM_MACRO_FALLBACK", "1").strip().lower() not in ("0", "false", "off", "no")


_LLM_ESTIMATE_PROMPT = (
    'Estimate the per-100g macros for "{food}". '
    'Return ONLY a JSON object: {{"kcal": <number>, "protein_g": <number>, '
    '"carb_g": <number>, "fat_g": <number>}}. Use typical cooked values. '
    'Do not explain.'
)


def estimate_macros_llm(food: str, portion_g: float) -> "ResolvedItem | None":
    """Ask MATCH_MODEL for per-100g macros. Returns None on missing key,
    malformed JSON, or implausible values (fail closed)."""
    if not OPENROUTER_KEY:
        _resolve_logger.debug("LLM estimate skipped: no OPENROUTER_KEY")
        return None
    try:
        raw = _openrouter_chat(
            MATCH_MODEL,
            [{"role": "user", "content": _LLM_ESTIMATE_PROMPT.format(food=food)}],
            max_tokens=128,
        )
        data = _extract_json(raw)
        kcal = float(data["kcal"])
        protein_g_v = float(data["protein_g"])
        carb_g_v = float(data["carb_g"])
        fat_g_v = float(data["fat_g"])
        if kcal < 0 or protein_g_v < 0 or carb_g_v < 0 or fat_g_v < 0:
            _resolve_logger.info("LLM estimate rejected (negative values)")
            return None
        implied = 4 * protein_g_v + 4 * carb_g_v + 9 * fat_g_v
        if kcal > 5 and not (0.5 * kcal <= implied <= 2.0 * kcal):
            _resolve_logger.info("LLM estimate rejected (inconsistent macros)")
            return None
        s = portion_g / 100.0
        return ResolvedItem(
            detected=food, portion_g=portion_g, confidence=0.4,
            matched_name=f"{food} (estimated)", fdc_id=None,
            kcal=round(kcal * s, 1), protein_g=round(protein_g_v * s, 1),
            carb_g=round(carb_g_v * s, 1), fat_g=round(fat_g_v * s, 1),
            matched=True, source="estimate",
        )
    except Exception as exc:
        _resolve_logger.info("LLM estimate failed (%s)", type(exc).__name__)
        return None


# Minimum match_conf from match_food() to accept a USDA candidate. Below this,
# the match is considered garbage and the item falls through to the LLM estimate
# (Tier 3). Calibrate from post-reload runs; set conservatively here to catch
# known garbage cases (pumpkin seeds for flatbread at 0.27, salsa for harissa
# at ~0.38) without discarding reasonable weak matches.
MATCH_CONF_FLOOR = float(os.getenv("MATCH_CONF_FLOOR", "0.35"))


def _try_resolve(
    food: "DetectedFood", search_fn: Any, db_path: str, source_label: str,
    cooking_method: str = "unknown",
) -> "ResolvedItem | None":
    """Run search_fn then match_food. Returns ResolvedItem only if idx >= 0 and
    match_conf >= MATCH_CONF_FLOOR. Below the floor, the caller falls through
    to the LLM estimate rather than accepting a bad USDA row.

    Note: a matcher exception falls back to idx=0 conf=0.3, which is below the
    default floor, so exception fallbacks also route to the LLM estimate.
    """
    try:
        candidates = search_fn(food.food, page_size=5, db_path=db_path)
    except Exception as exc:
        _resolve_logger.debug("Food search failed (%s, %s)", source_label, type(exc).__name__)
        return None
    if not candidates:
        return None
    idx, match_conf = match_food(food.food, candidates, cooking_method=cooking_method)
    if idx < 0:
        return None
    if match_conf < MATCH_CONF_FLOOR:
        _resolve_logger.info(
            "Low-confidence match in %s tier; trying fallback", source_label,
        )
        return None
    chosen = candidates[idx]
    per100 = _nutrients_per_100g(chosen)
    s = food.portion_g / 100.0
    combined = round(food.confidence * (match_conf or 0.5), 2)

    # Plausibility guard: deterministically cap confidence below the review
    # threshold when the match looks like a raw/flour stand-in for a cooked food,
    # so needs_review() surfaces it instead of silently logging dense macros.
    desc = (chosen.get("description") or "").lower()
    name_l = food.food.lower()
    raw_desc_match = (
        cooking_method in _COOKED_METHODS
        and any(p.search(desc) for p in _RAW_DESC_TOKENS)
    )
    starch_kcal_match = (
        per100["kcal"] > _IMPLAUSIBLE_STARCH_KCAL_FLOOR
        and any(tok in name_l for tok in _IMPLAUSIBLE_STARCH_NAMES)
    )
    if raw_desc_match or starch_kcal_match:
        capped = min(combined, CONFIDENCE_THRESHOLD - 0.01)
        if capped < combined:
            _resolve_logger.warning(
                "Plausibility check flagged a match for review",
            )
            combined = capped

    return ResolvedItem(
        detected=food.food, portion_g=food.portion_g, confidence=combined,
        matched_name=chosen.get("description"), fdc_id=chosen.get("fdcId"),
        kcal=round(per100["kcal"] * s, 1), protein_g=round(per100["protein_g"] * s, 1),
        carb_g=round(per100["carb_g"] * s, 1), fat_g=round(per100["fat_g"] * s, 1),
        fiber_g=round(per100.get("fiber_g", 0.0) * s, 1),
        matched=True, source=source_label,
    )


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def _log_resolved_item(item: ResolvedItem, tier: str) -> None:
    emit = scan_progress.get()
    if emit is not None:
        emit(f"{item.detected}: kcal={item.kcal:.0f}")
    _resolve_logger.info("Food resolved via %s", tier)


def resolve_item(food: DetectedFood, db_path: str = "calories.db") -> ResolvedItem:
    """4-tier fallback: local USDA -> broadened local -> live USDA API -> LLM estimate -> unmatched."""
    name = food.food
    # Capture the draft box at entry: broadened/merged paths build fresh foods
    # without it, so we stamp from here onto whatever ResolvedItem we return.
    b, pi = food.bbox, food.photo_index
    cooking_method = food.cooking_method or "unknown"

    # Tier 1: local fuzzy (bot monkeypatches usda_search to usda_local.local_search)
    item = _try_resolve(food, usda_search, db_path, "usda", cooking_method=cooking_method)
    if item is not None:
        item.bbox = b
        item.photo_index = pi
        _log_resolved_item(item, "local")
        return item

    # Tier 1b: broadened query
    broad = _broaden_query(name)
    if broad and broad != name:
        _resolve_logger.debug("Local miss; broadening query")
        broad_food = DetectedFood(
            food=broad, portion_g=food.portion_g, confidence=food.confidence,
            cooking_method=cooking_method,
        )
        item = _try_resolve(broad_food, usda_search, db_path, "usda", cooking_method=cooking_method)
        if item is not None:
            item.detected = name
            item.bbox = b
            item.photo_index = pi
            _log_resolved_item(item, "local-broadened")
            return item

    # Tier 2: live USDA API
    _resolve_logger.debug("Broadened query missed; trying USDA API")
    try:
        item = _try_resolve(food, usda_api_search, db_path, "api", cooking_method=cooking_method)
    except Exception:
        item = None
    if item is not None:
        item.bbox = b
        item.photo_index = pi
        _log_resolved_item(item, "api")
        return item

    # Tier 3: LLM macro estimate
    _resolve_logger.debug("USDA API missed; trying model estimation")
    if _llm_macro_enabled():
        item = estimate_macros_llm(name, food.portion_g)
        if item is not None:
            item.bbox = b
            item.photo_index = pi
            _log_resolved_item(item, "estimate")
            return item
    else:
        _resolve_logger.debug("LLM macro fallback disabled")

    # Tier 4: unmatched
    _resolve_logger.info("No food match")
    return ResolvedItem(
        detected=name, portion_g=food.portion_g, confidence=food.confidence,
        matched_name=None, fdc_id=None, kcal=0, protein_g=0, carb_g=0, fat_g=0,
        matched=False, source="unmatched", bbox=b, photo_index=pi,
    )


def _fallback_food(image_bytes: bytes, media_type: str) -> dict:
    """Let a second detection failure propagate."""
    return {"type": "food", "foods": detect_foods(image_bytes, media_type)}


def detect_image_auto(image_bytes: bytes, media_type: str = "image/jpeg") -> dict:
    """Classify an image as a nutrition label or food.

    Returns either:
      {"type": "food", "foods": [DetectedFood, ...]}
      {"type": "label", "product_name": str, "serving_size_g": float, "kcal": float,
       "protein_g": float, "carb_g": float, "fat_g": float, "fiber_g": float|None}

    If classification fails or returns an unexpected result, try plain food
    detection. If that also fails, propagate its exception.
    """
    image_bytes, media_type = _downscale_for_vision(image_bytes, media_type)
    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:{media_type};base64,{b64}"
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": LABEL_VISION_PROMPT},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }
    ]
    try:
        _resolve_logger.info("Vision: analyzing image...")
        raw = _openrouter_chat(VISION_MODEL, messages, max_tokens=4096)
        parsed = _extract_json(raw)
    except Exception as exc:
        _resolve_logger.info("detect_image_auto parse failed (%s)", type(exc).__name__)
        return _fallback_food(image_bytes, media_type)

    if not isinstance(parsed, dict) or "type" not in parsed:
        return _fallback_food(image_bytes, media_type)

    ptype = parsed.get("type")
    if ptype == "label":
        try:
            return {
                "type": "label",
                "product_name": str(parsed.get("product_name") or "Unknown product"),
                "serving_size_g": float(parsed["serving_size_g"]),
                "kcal": float(parsed["kcal"]),
                "protein_g": float(parsed["protein_g"]),
                "carb_g": float(parsed["carb_g"]),
                "fat_g": float(parsed["fat_g"]),
                "fiber_g": (
                    float(parsed["fiber_g"])
                    if parsed.get("fiber_g") is not None else None
                ),
            }
        except (KeyError, ValueError, TypeError) as exc:
            _resolve_logger.info("detect_image_auto label fields invalid (%s)", type(exc).__name__)
            return _fallback_food(image_bytes, media_type)
    if ptype == "food":
        return {"type": "food", "foods": _parse_detected(parsed.get("items") or [])}
    return _fallback_food(image_bytes, media_type)


def label_to_estimate(label: dict, servings: float = 1.0) -> MealEstimate:
    """Build a draft MealEstimate directly from a nutrition label, scaling the
    printed per-serving macros by the number of servings eaten. The single item
    has source 'label', confidence 1.0, and no fdc_id (no USDA lookup)."""
    product = str(label.get("product_name") or "Unknown product")[:60]
    item = ResolvedItem(
        detected=product,
        portion_g=round(float(label["serving_size_g"]) * servings, 1),
        confidence=1.0,
        matched_name=product,
        fdc_id=None,
        kcal=round(float(label["kcal"]) * servings, 1),
        protein_g=round(float(label["protein_g"]) * servings, 1),
        carb_g=round(float(label["carb_g"]) * servings, 1),
        fat_g=round(float(label["fat_g"]) * servings, 1),
        fiber_g=round(float(label.get("fiber_g") or 0) * servings, 1),
        matched=True,
        source="label",
    )
    return MealEstimate(items=[item], notes="Macros read from nutrition label.")


def _inject_cooking_oil(foods: list["DetectedFood"]) -> list["DetectedFood"]:
    """Add a synthetic cooking-oil DetectedFood when frying is detected and no
    oil item is already present. The oil item resolves through USDA like any
    other food, so its calories come from real per-100g data, not a hardcoded
    buffer. Disable by setting OIL_INJECTION=0 in the environment.

    Amounts are conservative single-meal estimates:
      pan-fried: 7g (~1 tsp absorbed / absorbed residue)
      deep-fried: 15g (~1 tbsp absorbed)
    When both methods appear, the higher amount is used.
    """
    if os.getenv("OIL_INJECTION", "1").strip().lower() in ("0", "false", "off", "no"):
        return foods

    _OIL_KEYWORDS = ("oil", "butter", "fat", "ghee", "lard", "grease")
    has_oil = any(
        any(kw in f.food.lower() for kw in _OIL_KEYWORDS) for f in foods
    )
    if has_oil:
        return foods  # user or vision model already listed an oil/fat item

    has_deep = any(f.cooking_method == "deep-fried" for f in foods)
    has_pan = any(f.cooking_method in ("pan-fried", "fried") for f in foods)

    if has_deep:
        oil_g = 15.0
    elif has_pan:
        oil_g = 7.0
    else:
        return foods

    _resolve_logger.info(
        "Added cooking oil estimate",
    )
    oil_item = DetectedFood(
        food="vegetable oil",
        portion_g=oil_g,
        confidence=0.65,  # inferred from cooking method, not visually detected
        cooking_method="raw",
    )
    return foods + [oil_item]


def _resolve_auto_foods(foods: list[DetectedFood],
                        db_path: str = "calories.db") -> MealEstimate:
    """Resolve a list of detected foods to a draft MealEstimate. Extracted from
    estimate_from_image so the bot can reuse a vision result without a second
    vision call."""
    if not foods:
        return MealEstimate(notes="No food detected in image.")
    foods = _inject_cooking_oil(foods)
    items = [resolve_item(f, db_path) for f in foods]
    unmatched = [i.detected for i in items if not i.matched]
    notes = ""
    if unmatched:
        notes = "No USDA match for: " + ", ".join(unmatched)
    return MealEstimate(items=items, notes=notes)


def estimate_from_image(image_bytes: bytes, media_type: str = "image/jpeg",
                        db_path: str = "calories.db") -> MealEstimate:
    """Food-only path. Routes through detect_foods (food prompt only), skipping
    label detection. See estimate_from_image_auto for the label-aware webapp path."""
    return _resolve_auto_foods(detect_foods(image_bytes, media_type), db_path)


def estimate_from_image_auto(image_bytes: bytes, media_type: str = "image/jpeg",
                             db_path: str = "calories.db") -> MealEstimate:
    """Webapp single-image path. Routes through detect_image_auto so nutrition
    label photos are handled identically to the bot (label macros read from the
    printed panel, not estimated). Food photos fall through to _resolve_auto_foods."""
    result = detect_image_auto(image_bytes, media_type)
    if result["type"] == "label":
        _resolve_logger.info("Vision: read nutrition label")
        return label_to_estimate(result)
    _resolve_logger.info("Vision: detected %d food(s)", len(result.get("foods") or []))
    return _resolve_auto_foods(result.get("foods") or [], db_path)


def estimate_from_images(images: list[tuple[bytes, str]],
                         db_path: str = "calories.db") -> MealEstimate:
    """Batch path: treat several photos as one meal, dedup across frames, and
    return a single draft. Mirrors estimate_from_image but over a list."""
    foods = _merge_detected(detect_foods_multi(images))
    if not foods:
        return MealEstimate(notes="No food detected in images.")
    foods = _inject_cooking_oil(foods)
    items: list[ResolvedItem] = []
    for f in foods:
        item = resolve_item(f, db_path)
        if f.merged_count > 1:
            # Surface the merge in the review card (and meal_items.detected) so
            # the user can sanity-check the summed portion. matched_name (used
            # for macros) stays clean.
            item.detected = f"{item.detected} (merged x{f.merged_count}, portions summed)"
        items.append(item)
    unmatched = [i.detected for i in items if not i.matched]
    notes = f"Batch of {len(images)} photos."
    if unmatched:
        notes += " No USDA match for: " + ", ".join(unmatched)
    return MealEstimate(items=items, notes=notes)


# Matches a trailing portion: optional delimiter then number then optional unit.
# The food name must end in a letter or ')' so bare numbers like "500" don't match,
# and "aleo500" splits on the digit boundary.
_PORTION_RE = re.compile(
    r"^(?P<food>.*?[A-Za-z)])"
    r"\s*[,\-–—=:@]?\s*"
    r"(?P<num>\d+(?:\.\d+)?)"
    r"\s*(?:g|gram|grams)?\s*$",
    re.IGNORECASE,
)

_MULTI_SEPS = (" and ", " + ", " & ", " plus ")


def split_food_portion(text: str) -> tuple[str, float | None]:
    """Split a single-food entry into (food_name, grams).

    Accepts comma, dash, bare trailing number, 'g'/'grams' suffix, and the
    no-space form 'aleo500'. Returns (text.strip(), None) when no trailing
    number is found.
    """
    m = _PORTION_RE.match(text.strip())
    if m:
        return m.group("food").strip(), float(m.group("num"))
    return text.strip(), None


def estimate_from_text(text: str, db_path: str = "calories.db") -> MealEstimate:
    """Text-only path: skip vision, ask the match model to parse the description."""
    # Fast path: single food with an explicit gram weight -- no LLM needed for
    # the portion. Multi-food strings (containing "and", "+", "&", "plus", or a
    # comma inside the food name) fall through to the LLM.
    food_name, grams = split_food_portion(text)
    is_multi = any(sep in food_name.lower() for sep in _MULTI_SEPS) or (
        "," in food_name and grams is None
    )
    if grams is not None and not is_multi:
        food = DetectedFood(food=food_name, portion_g=grams, confidence=0.6)
        return MealEstimate(items=[resolve_item(food, db_path)])

    parse_prompt = (
        "Parse this meal description into a JSON array of "
        '{"food": str, "portion_g": number, "raw_count": number|null, '
        '"confidence": number}. Convert counts to grams (1 large egg ~=50g, '
        "1 slice bread ~=30g). A bare trailing number is the portion in grams "
        "(e.g. \"pasta 500\" means 500g of pasta) -- do not include it in the "
        "food name. Return ONLY the JSON array.\n\n"
        f'Meal: "{text}"'
    )
    raw = _openrouter_chat(MATCH_MODEL, [{"role": "user", "content": parse_prompt}])
    parsed = _extract_json(raw)
    foods = [
        DetectedFood(
            food=str(p["food"]),
            portion_g=float(p["portion_g"]),
            confidence=float(p.get("confidence", 0.6)),
            raw_count=p.get("raw_count"),
        )
        for p in parsed
    ]
    items = [resolve_item(f, db_path) for f in foods]
    return MealEstimate(items=items)


# --------------------------------------------------------------------------- #
# Confirmation & correction
# --------------------------------------------------------------------------- #
#
# Flow: estimate_from_image/text() returns a DRAFT MealEstimate (nothing logged).
# The bot renders it for review. The user can:
#   - adjust a portion           -> apply_correction(..., portion_g=...)
#   - swap the matched food       -> apply_correction(..., new_food="...")
#   - pin to a specific USDA id   -> apply_correction(..., fdc_id=...)
#   - remove an item              -> remove_item(...)
#   - add a missed item           -> add_item(...)
# Only after the user confirms do you call log_meal().
#
# CONFIDENCE_THRESHOLD flags items the bot should ask about by default.

CONFIDENCE_THRESHOLD = 0.55

# Plausibility guard inputs (used by _try_resolve). Cooked starches resolved to a
# raw/flour USDA row read far too dense (rice flour ~360 kcal/100g vs cooked rice
# ~130), and those bad matches otherwise clear CONFIDENCE_THRESHOLD so the review
# UI never flags them. The guard caps confidence below the threshold instead.
_IMPLAUSIBLE_STARCH_NAMES = frozenset({"rice", "noodle", "pasta", "bread", "potato"})
_IMPLAUSIBLE_STARCH_KCAL_FLOOR = 330
_COOKED_METHODS = frozenset(
    {"grilled", "steamed", "boiled", "baked", "pan-fried", "deep-fried", "sauced"}
)
_RAW_DESC_TOKENS = (re.compile(r"\buncooked\b"), re.compile(r"\bflour\b"))


def _scale_from_per100(per100: dict[str, float], portion_g: float) -> dict[str, float]:
    s = portion_g / 100.0
    return {
        "kcal": round(max(0.0, per100["kcal"]) * s, 1),
        "protein_g": round(max(0.0, per100["protein_g"]) * s, 1),
        "carb_g": round(max(0.0, per100["carb_g"]) * s, 1),
        "fat_g": round(max(0.0, per100["fat_g"]) * s, 1),
        "fiber_g": round(max(0.0, per100.get("fiber_g", 0.0)) * s, 1),
    }


def _per100_from_item(item: ResolvedItem) -> dict[str, float]:
    """Recover per-100g macros from an already-resolved item (for re-scaling
    a portion change without another API/cache call)."""
    if item.portion_g <= 0:
        return {"kcal": 0, "protein_g": 0, "carb_g": 0, "fat_g": 0, "fiber_g": 0}
    s = 100.0 / item.portion_g
    return {
        "kcal": item.kcal * s, "protein_g": item.protein_g * s,
        "carb_g": item.carb_g * s, "fat_g": item.fat_g * s,
        "fiber_g": item.fiber_g * s,
    }


def effective_estimate(base: MealEstimate, shares: list[float]) -> MealEstimate:
    """Return a new MealEstimate scaled by per-item share fractions.

    shares[i] is the fraction the eater keeps of item i (0, 1].
    Missing shares (list shorter than items) default to 1.0.
    Items with share <= 0 are scaled to zero but kept so that button
    indices remain stable between the base draft and the effective view.
    """
    new_items: list[ResolvedItem] = []
    for i, item in enumerate(base.items):
        share = shares[i] if i < len(shares) else 1.0
        if share == 1.0:
            new_items.append(item)
        else:
            s = max(share, 0.0)
            new_items.append(ResolvedItem(
                detected=item.detected,
                portion_g=round(item.portion_g * s, 1),
                confidence=item.confidence,
                matched_name=item.matched_name,
                fdc_id=item.fdc_id,
                kcal=round(item.kcal * s, 1),
                protein_g=round(item.protein_g * s, 1),
                carb_g=round(item.carb_g * s, 1),
                fat_g=round(item.fat_g * s, 1),
                fiber_g=round(item.fiber_g * s, 1),
                matched=item.matched,
                source=item.source,
            ))
    return MealEstimate(items=new_items, notes=base.notes)


def split_badge(shares: list[float]) -> str:
    """Short label for active split state, or '' when no split is set."""
    if not shares or all(s == 1.0 for s in shares):
        return ""
    unique = {round(s, 9) for s in shares}
    if len(unique) == 1:
        s = next(iter(unique))
        for n in (2, 3, 4):
            if abs(s - 1.0 / n) < 1e-9:
                return f"÷{n} (your share)"  # ÷2 etc.
        return f"{s:.0%} (your share)"
    return "per-item split"


def format_macro_summary(
    kcal: float, protein_g: float, carb_g: float, fat_g: float,
    *, title: str | None = None, meals: int | None = None,
) -> str:
    """Structured plain-text macro block for Telegram. No parse_mode needed."""
    lines = []
    if title:
        lines.append(f"📊 {title}")
    lines.append(f"🔥 {kcal:.0f} kcal")
    lines.append(f"🥩 Protein {protein_g:.0f}g")
    lines.append(f"🍚 Carbs {carb_g:.0f}g")
    lines.append(f"🧈 Fat {fat_g:.0f}g")
    if meals is not None:
        lines.append(f"🍽 {meals} meals")
    return "\n".join(lines)


def format_goal_progress(
    totals: dict, goals: dict,
    *, title: str | None = "Today", meals: int | None = None,
) -> str:
    """Goal-aware daily summary showing % of each target remaining.

    totals: dict from daily_totals() -- keys kcal, protein_g, carb_g, fat_g.
    goals:  dict from get_goals()    -- keys kcal, protein_g, carb_g, fat_g.

    Example line:
        🔥 1450 / 2050 kcal  ▓▓▓▓▓▓▓░░░  29% left
        🔥 2100 / 2050 kcal  ▓▓▓▓▓▓▓▓▓▓  0% left (50 kcal over)
    """
    BAR_LEN = 10
    FILL = "▓"   # ▓
    EMPTY = "░"  # ░

    def _bar_and_pct(consumed: float, goal: float, unit: str) -> str:
        if goal <= 0:
            return FILL * BAR_LEN
        filled = min(BAR_LEN, round(consumed / goal * BAR_LEN))
        bar = FILL * filled + EMPTY * (BAR_LEN - filled)
        remaining = goal - consumed
        if remaining < 0:
            return f"{bar}  0% left ({abs(remaining):.0f}{unit} over)"
        pct_left = round(remaining / goal * 100)
        return f"{bar}  {pct_left}% left"

    lines: list[str] = []
    if title:
        lines.append(f"📊 {title}")

    kcal_c = totals.get("kcal", 0) or 0
    kcal_g = goals.get("kcal") or 0
    prot_c = totals.get("protein_g", 0) or 0
    prot_g = goals.get("protein_g") or 0
    carb_c = totals.get("carb_g", 0) or 0
    carb_g_val = goals.get("carb_g") or 0
    fat_c  = totals.get("fat_g", 0) or 0
    fat_g_val  = goals.get("fat_g") or 0
    fib_c  = totals.get("fiber_g", 0) or 0
    fib_g_val  = goals.get("fiber_g") or 0

    lines.append(
        f"🔥 {kcal_c:.0f} / {kcal_g:.0f} kcal  "
        f"{_bar_and_pct(kcal_c, kcal_g, ' kcal')}"
    )
    lines.append(
        f"🥩 Protein {prot_c:.0f} / {prot_g:.0f}g  "
        f"{_bar_and_pct(prot_c, prot_g, 'g')}"
    )
    lines.append(
        f"🍚 Carbs {carb_c:.0f} / {carb_g_val:.0f}g  "
        f"{_bar_and_pct(carb_c, carb_g_val, 'g')}"
    )
    lines.append(
        f"🧈 Fat {fat_c:.0f} / {fat_g_val:.0f}g  "
        f"{_bar_and_pct(fat_c, fat_g_val, 'g')}"
    )
    if fib_g_val > 0:
        lines.append(
            f"🌾 Fiber {fib_c:.0f} / {fib_g_val:.0f}g  "
            f"{_bar_and_pct(fib_c, fib_g_val, 'g')}"
        )
    if meals is not None:
        lines.append(f"🍽 {meals} meal{'s' if meals != 1 else ''}")
    return "\n".join(lines)


def format_macros(protein_g: float, carb_g: float, fat_g: float) -> str:
    """Compact inline macro tail for per-item lines, e.g. 'P66 C54 F41'."""
    return f"P{protein_g:.0f} C{carb_g:.0f} F{fat_g:.0f}"


def needs_review(result: MealEstimate, threshold: float = CONFIDENCE_THRESHOLD) -> list[int]:
    """Return indices the bot should proactively flag: unmatched, estimated,
    or low-confidence DB matches."""
    flagged = []
    for i, item in enumerate(result.items):
        if item.source in ("estimate", "unmatched") or item.confidence < threshold:
            flagged.append(i)
    return flagged


def review_summary(result: MealEstimate, threshold: float = CONFIDENCE_THRESHOLD) -> str:
    """Plain-text draft for Telegram (no parse_mode). Marks items by source."""
    if not result.items:
        return result.notes or "No items detected."
    flagged = set(needs_review(result, threshold))
    lines = ["Draft -- confirm before logging:"]
    for i, it in enumerate(result.items):
        mark = f"[{it.confidence * 100:.0f}%]"
        name = it.matched_name or it.detected
        if it.source == "unmatched":
            lines.append(f"{i + 1}. {mark} {it.detected}  0g -- no match")
        elif it.source == "estimate":
            lines.append(
                f"{i + 1}. {mark} {it.detected} (estimated)  {it.portion_g:.0f}g"
                f"  {it.kcal:.0f} kcal  {format_macros(it.protein_g, it.carb_g, it.fat_g)}"
            )
        elif it.source == "manual":
            lines.append(
                f"{i + 1}. {mark} {it.detected} (manual)  {it.portion_g:.0f}g"
                f"  {it.kcal:.0f} kcal  {format_macros(it.protein_g, it.carb_g, it.fat_g)}"
            )
        else:
            lines.append(
                f"{i + 1}. {mark} {it.detected} -> {name}  {it.portion_g:.0f}g"
                f"  {it.kcal:.0f} kcal  {format_macros(it.protein_g, it.carb_g, it.fat_g)}"
            )
    lines.append(
        "\n" + format_macro_summary(
            result.total_kcal, result.total_protein_g,
            result.total_carb_g, result.total_fat_g,
            title="Total",
        )
    )
    if flagged:
        lines.append("Low-confidence items are worth a check. Tap a food to correct, estimate, or remove.")
    return "\n".join(lines)


def resolve_by_fdc_id(fdc_id: int, portion_g: float, db_path: str = "calories.db") -> ResolvedItem:
    """Resolve a PINNED USDA/SG record by exact fdc_id (no name re-search) and
    scale by portion_g. Shared by apply_correction and POST /api/confirm so the
    #1 rule (server recompute) and the correction path use one tested mechanism.

    Cannot know the original detected name, so it uses the record description as
    a placeholder; callers that have the original name restore it afterward."""
    # SG hawker foods (fdc_id 9_000_001+) live in sg_food, not usda_food.
    if fdc_id >= 9_000_001:
        import sg_local  # local import avoids circular dep at module level
        food = sg_local.get_sg_food(fdc_id, db_path)
        food_source = "sg_local"
    else:
        food = None
        if os.path.exists(db_path):
            conn = _cache_conn(db_path)
            try:
                food = _food_from_cache(conn, fdc_id)
            finally:
                conn.close()
        if food is None:
            food = _fetch_food_detail(fdc_id, db_path)
        food_source = "usda"
    if food is None:
        raise ValueError(f"fdc_id {fdc_id} not found")
    per100 = _nutrients_per_100g(food)
    macros = _scale_from_per100(per100, portion_g)
    return ResolvedItem(
        detected=food.get("description") or "", portion_g=portion_g, confidence=1.0,
        matched_name=food.get("description"), fdc_id=fdc_id, matched=True,
        source=food_source, **macros,
    )


def manual_item(food: str, portion_g: float) -> ResolvedItem:
    """A typed food with no lookup and no model call: name kept, zero macros,
    left unmatched. Used once the free analyses are gone."""
    return ResolvedItem(
        detected=food, matched_name=food, portion_g=portion_g, confidence=1.0,
        fdc_id=None, kcal=0, protein_g=0, carb_g=0, fat_g=0, matched=False,
        source="manual",
    )


def apply_correction(result: MealEstimate, index: int, *,
                     portion_g: float | None = None,
                     new_food: str | None = None,
                     fdc_id: int | None = None,
                     db_path: str = "calories.db") -> MealEstimate:
    """Mutate one item in the draft and return the updated estimate.

    fdc_id    : pin to a specific USDA record.
    new_food  : re-resolve against a corrected food name.
    portion_g : re-scale existing match to a new gram weight (no API call).
    Precedence: fdc_id > new_food > portion_g.
    """
    if not (0 <= index < len(result.items)):
        raise IndexError(f"item index {index} out of range")
    item = result.items[index]

    if fdc_id is not None:
        portion = portion_g if portion_g is not None else item.portion_g
        resolved = resolve_by_fdc_id(fdc_id, portion, db_path)
        # resolve_by_fdc_id uses the record description as detected; restore the
        # original detected name and carry the box (pinning does not move it).
        resolved.detected = item.detected
        resolved.bbox = item.bbox
        resolved.photo_index = item.photo_index
        result.items[index] = resolved
        return result

    if new_food is not None:
        portion = portion_g if portion_g is not None else item.portion_g
        resolved = resolve_item(DetectedFood(food=new_food, portion_g=portion, confidence=1.0), db_path)
        resolved.detected = new_food
        # Force confidence=1.0 only for real DB matches; estimates stay flagged.
        if resolved.source in ("usda", "api"):
            resolved.confidence = 1.0
        result.items[index] = resolved
        return result

    if portion_g is not None:
        per100 = _per100_from_item(item)
        macros = _scale_from_per100(per100, portion_g)
        # Preserve source; force confidence=1.0 only for real DB/manual matches.
        new_conf = 1.0 if item.source in ("usda", "api", "manual") else item.confidence
        result.items[index] = ResolvedItem(
            detected=item.detected, portion_g=portion_g, confidence=new_conf,
            matched_name=item.matched_name, fdc_id=item.fdc_id,
            matched=item.matched, source=item.source, **macros,
            bbox=item.bbox, photo_index=item.photo_index,
        )
        return result

    return result


def remove_item(result: MealEstimate, index: int) -> MealEstimate:
    if 0 <= index < len(result.items):
        result.items.pop(index)
    return result


def add_item(result: MealEstimate, food: str, portion_g: float,
             db_path: str = "calories.db") -> MealEstimate:
    """Add a food the vision step missed."""
    resolved = resolve_item(DetectedFood(food=food, portion_g=portion_g, confidence=1.0), db_path)
    if resolved.source in ("usda", "api"):
        resolved.confidence = 1.0
    result.items.append(resolved)
    return result


def override_item(result: MealEstimate, index: int, *,
                  kcal: float,
                  protein_g: float | None = None,
                  carb_g: float | None = None,
                  fat_g: float | None = None) -> MealEstimate:
    """Set absolute macros manually. Keeps portion_g so a later portion
    edit re-scales via _per100_from_item."""
    if not (0 <= index < len(result.items)):
        raise IndexError(f"item index {index} out of range")
    item = result.items[index]
    p = protein_g if protein_g is not None else 0.0
    c = carb_g if carb_g is not None else 0.0
    f = fat_g if fat_g is not None else 0.0
    result.items[index] = ResolvedItem(
        detected=item.detected, portion_g=item.portion_g, confidence=1.0,
        matched_name=item.matched_name or item.detected, fdc_id=item.fdc_id,
        kcal=round(kcal, 1), protein_g=round(p, 1), carb_g=round(c, 1), fat_g=round(f, 1),
        matched=True, source="manual",
    )
    return result


def _fetch_food_detail(fdc_id: int, db_path: str = "calories.db") -> dict | None:
    """Fetch a single food record by fdc_id and cache it. Used when the user
    pins an fdc_id not already in the candidate cache."""
    resp = requests.get(
        USDA_FOOD_URL.format(fdc_id=fdc_id),
        params={"api_key": USDA_KEY}, timeout=REQUEST_TIMEOUT,
    )
    if resp.status_code != 200:
        return None
    data = resp.json()
    # detail endpoint nests nutrient under foodNutrients[].nutrient.id
    norm_nutrients = []
    for n in data.get("foodNutrients", []):
        nid = (n.get("nutrient") or {}).get("id")
        val = n.get("amount", 0.0) or 0.0
        if nid:
            norm_nutrients.append({"nutrientId": nid, "value": val})
    food = {
        "fdcId": fdc_id, "description": data.get("description"),
        "dataType": data.get("dataType"), "foodNutrients": norm_nutrients,
    }
    conn = _cache_conn(db_path)
    try:
        per100 = _nutrients_per_100g(food)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO usda_food "
                "(fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, fiber_g, cached_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (fdc_id, food["description"], food["dataType"], per100["kcal"],
                 per100["protein_g"], per100["carb_g"], per100["fat_g"],
                 per100.get("fiber_g", 0.0),
                 datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        except Exception:
            pass  # cache-write failure must not kill resolution
    finally:
        conn.close()
    return food


def confirm_and_log(result: MealEstimate, user_id: int,
                    db_path: str = "calories.db") -> int:
    """Final step: persist the user-confirmed draft. Thin wrapper over log_meal
    so the bot's 'Confirm' button has one obvious call to make."""
    return log_meal(user_id, result, db_path)




def _init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            logged_at TEXT NOT NULL,
            total_kcal REAL, total_protein_g REAL,
            total_carb_g REAL, total_fat_g REAL,
            notes TEXT
        );
        CREATE TABLE IF NOT EXISTS meal_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meal_id INTEGER NOT NULL,
            detected TEXT, matched_name TEXT, fdc_id INTEGER,
            portion_g REAL, kcal REAL, protein_g REAL,
            carb_g REAL, fat_g REAL, confidence REAL,
            FOREIGN KEY (meal_id) REFERENCES meals(id)
        );
        """
    )


def log_meal(user_id: int, result: MealEstimate, db_path: str = "calories.db") -> int:
    conn = sqlite3.connect(db_path)
    try:
        _init_db(conn)
        cur = conn.execute(
            "INSERT INTO meals (user_id, logged_at, total_kcal, total_protein_g, "
            "total_carb_g, total_fat_g, notes) VALUES (?,?,?,?,?,?,?)",
            (
                user_id,
                datetime.now(timezone.utc).isoformat(),
                result.total_kcal, result.total_protein_g,
                result.total_carb_g, result.total_fat_g, result.notes,
            ),
        )
        meal_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO meal_items (meal_id, detected, matched_name, fdc_id, "
            "portion_g, kcal, protein_g, carb_g, fat_g, confidence) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (meal_id, i.detected, i.matched_name, i.fdc_id, i.portion_g,
                 i.kcal, i.protein_g, i.carb_g, i.fat_g, i.confidence)
                for i in result.items
            ],
        )
        conn.commit()
        return meal_id
    finally:
        conn.close()


def daily_totals(user_id: int, date_iso: str | None = None,
                 db_path: str = "calories.db") -> dict[str, float]:
    """Sum macros for a user on a given UTC date (YYYY-MM-DD). Defaults to today."""
    date_iso = date_iso or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = sqlite3.connect(db_path)
    try:
        _init_db(conn)
        row = conn.execute(
            "SELECT COALESCE(SUM(total_kcal),0), COALESCE(SUM(total_protein_g),0), "
            "COALESCE(SUM(total_carb_g),0), COALESCE(SUM(total_fat_g),0) "
            "FROM meals WHERE user_id=? AND substr(logged_at,1,10)=?",
            (user_id, date_iso),
        ).fetchone()
        return {"kcal": row[0], "protein_g": row[1], "carb_g": row[2], "fat_g": row[3]}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# CLI smoke test
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        path = sys.argv[1]
        with open(path, "rb") as f:
            img = f.read()
        mt = "image/png" if path.lower().endswith(".png") else "image/jpeg"
        est = estimate_from_image(img, mt)
    else:
        est = estimate_from_text("two fried eggs, 2 slices toast, black coffee")

    print(json.dumps(est.to_dict(), indent=2))
    print("\n" + review_summary(est))
    flagged = needs_review(est)
    if flagged:
        print(f"\nItems to confirm before logging: {flagged}")
    else:
        print("\nAll items high-confidence, safe to confirm_and_log().")
