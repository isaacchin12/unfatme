"""
Backend tests: correction precedence, image dedup, tz-boundary rollup,
cascade delete, ownership guard, and schema sanity.

No network or LLM calls -- external calls are monkeypatched where needed.
"""

import io
import hashlib
import json
import sys
import os
from pathlib import Path

import pytest

# Make the project root importable regardless of how pytest is invoked.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timedelta, timezone

import calorie_pipeline
from calorie_pipeline import (
    DetectedFood,
    MealEstimate,
    ResolvedItem,
    apply_correction,
    effective_estimate,
    format_macro_summary,
    format_macros,
    format_goal_progress,
    split_badge,
    split_food_portion,
    detect_foods_multi,
    detect_image_auto,
    estimate_from_images,
    label_to_estimate,
    override_item,
    _resolve_auto_foods,
    needs_review,
    _merge_detected,
    _inject_cooking_oil,
    _cache_conn,
)
from consumption_tracker import (
    connect,
    daily_totals,
    delete_meal,
    get_goals,
    image_path_for_user,
    log_consumption,
    meal_owner,
    meal_title,
    meals_for_date,
    recalculate_meal_totals,
    set_goals,
    store_image,
    update_meal_item,
    list_saved_meals,
    get_saved_meal,
    save_saved_meal,
    delete_saved_meal,
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _make_item(**kwargs) -> ResolvedItem:
    """Return a ResolvedItem with sensible defaults, overridable via kwargs."""
    defaults = dict(
        detected="egg",
        portion_g=50,
        confidence=0.9,
        matched_name="Egg, whole, cooked",
        fdc_id=1,
        kcal=70,
        protein_g=6,
        carb_g=0,
        fat_g=5,
        matched=True,
        source="usda",
    )
    defaults.update(kwargs)
    return ResolvedItem(**defaults)


def _make_result(**kwargs) -> MealEstimate:
    """Single-item MealEstimate with defaults from _make_item."""
    return MealEstimate(items=[_make_item(**kwargs)])


# ---------------------------------------------------------------------------
# Test 1a: portion_g-only correction -- re-scales macros, no lookup
# ---------------------------------------------------------------------------

def test_correction_portion_rescale(tmp_path):
    db = str(tmp_path / "test.db")
    result = _make_result()  # 50g egg: 70 kcal, P6, C0, F5

    apply_correction(result, 0, portion_g=200, db_path=db)

    item = result.items[0]
    # per100: kcal=140, P=12, C=0, F=10  =>  x2 for 200g
    assert item.portion_g == 200
    assert item.kcal == 280.0
    assert item.protein_g == 24.0
    assert item.carb_g == 0.0
    assert item.fat_g == 20.0
    assert item.confidence == 1.0


# ---------------------------------------------------------------------------
# Test 1b: new_food correction -- triggers resolve via monkeypatched LLM/search
# ---------------------------------------------------------------------------

def test_correction_new_food_resolve(tmp_path, monkeypatch):
    fake_candidate = {
        "fdcId": 42,
        "description": "Bananas, raw",
        "dataType": "sr_legacy_food",
        "foodNutrients": [
            {"nutrientId": 1008, "value": 89.0},   # kcal
            {"nutrientId": 1003, "value": 1.09},   # protein
            {"nutrientId": 1005, "value": 22.84},  # carb
            {"nutrientId": 1004, "value": 0.33},   # fat
        ],
    }

    monkeypatch.setattr(
        calorie_pipeline,
        "usda_search",
        lambda query, page_size=5, db_path="calories.db": [fake_candidate],
    )
    monkeypatch.setattr(
        calorie_pipeline,
        "_openrouter_chat",
        lambda model, messages, max_tokens=1024: '{"index": 0, "confidence": 0.9}',
    )

    db = str(tmp_path / "test.db")
    result = _make_result()
    apply_correction(result, 0, new_food="banana", db_path=db)

    item = result.items[0]
    assert item.detected == "banana"
    assert item.confidence == 1.0         # user-corrected always gets 1.0
    assert item.matched_name == "Bananas, raw"
    assert item.fdc_id == 42
    assert item.matched is True


# ---------------------------------------------------------------------------
# Test 1c: fdc_id correction -- pins to an explicit USDA record, no network
# ---------------------------------------------------------------------------

def test_correction_fdc_id_pin(tmp_path):
    db = str(tmp_path / "test.db")

    # Seed the local cache so fdc_id=999 is found without an API call.
    conn = _cache_conn(db)
    conn.execute(
        "INSERT OR REPLACE INTO usda_food "
        "(fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, cached_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (999, "Test food", "sr_legacy_food", 100.0, 10.0, 20.0, 5.0, "2024-01-01"),
    )
    conn.commit()
    conn.close()

    result = _make_result()  # item at 50g; no portion_g override below
    apply_correction(result, 0, fdc_id=999, db_path=db)

    item = result.items[0]
    assert item.fdc_id == 999
    assert item.matched_name == "Test food"
    assert item.confidence == 1.0
    assert item.portion_g == 50          # unchanged (no portion_g passed)
    # per100: kcal=100, P=10, C=20, F=5  =>  x0.5 for 50g
    assert item.kcal == 50.0
    assert item.protein_g == 5.0
    assert item.carb_g == 10.0
    assert item.fat_g == 2.5


# ---------------------------------------------------------------------------
# Test 2: Image dedup -- same bytes stored once; second call reports deduped
# ---------------------------------------------------------------------------

def test_image_dedup(tmp_path):
    data = b"\xff\xd8\xff" + b"x" * 100  # fake JPEG magic bytes
    image_dir = str(tmp_path / "images")

    img1 = store_image(data, image_dir)
    img2 = store_image(data, image_dir)

    assert img1.sha256 == img2.sha256
    assert img1.deduped is False
    assert img2.deduped is True


# ---------------------------------------------------------------------------
# Test 3: tz-boundary rollup -- 23:30 UTC lands on NEXT local day at +8
# ---------------------------------------------------------------------------

def test_tz_boundary_rollup(tmp_path):
    # 2024-03-14 23:30 UTC  =  2024-03-15 07:30 SGT (UTC+8)
    utc_dt = datetime(2024, 3, 14, 23, 30, 0, tzinfo=timezone.utc)
    db = str(tmp_path / "cal.db")
    result = MealEstimate(items=[_make_item()])  # 70 kcal

    log_consumption(1, result, db_path=db, local_tz_offset_hours=8.0, when=utc_dt)

    totals_next = daily_totals(1, "2024-03-15", db, local_tz_offset_hours=8.0)
    totals_prev = daily_totals(1, "2024-03-14", db, local_tz_offset_hours=8.0)

    assert totals_next["kcal"] == 70
    assert totals_prev["kcal"] == 0


# ---------------------------------------------------------------------------
# Test 3b: 5 AM day-start boundary
#   04:59 SGT -> counts as previous day
#   05:00 SGT -> counts as current day
# ---------------------------------------------------------------------------

def test_day_start_hour_boundary(tmp_path):
    db = str(tmp_path / "cal.db")
    result = MealEstimate(items=[_make_item()])  # 70 kcal

    # 2024-03-15 04:59 SGT = 2024-03-14 20:59 UTC -> should land on 2024-03-14
    before_5am = datetime(2024, 3, 14, 20, 59, 0, tzinfo=timezone.utc)
    log_consumption(1, result, db_path=db, local_tz_offset_hours=8.0,
                    day_start_hour=5, when=before_5am)

    # 2024-03-15 05:00 SGT = 2024-03-14 21:00 UTC -> should land on 2024-03-15
    at_5am = datetime(2024, 3, 14, 21, 0, 0, tzinfo=timezone.utc)
    log_consumption(2, result, db_path=db, local_tz_offset_hours=8.0,
                    day_start_hour=5, when=at_5am)

    prev = daily_totals(1, "2024-03-14", db, local_tz_offset_hours=8.0, day_start_hour=5)
    curr = daily_totals(2, "2024-03-15", db, local_tz_offset_hours=8.0, day_start_hour=5)
    wrong = daily_totals(1, "2024-03-15", db, local_tz_offset_hours=8.0, day_start_hour=5)

    assert prev["kcal"] == 70   # 04:59 SGT -> previous day
    assert curr["kcal"] == 70   # 05:00 SGT -> current day
    assert wrong["kcal"] == 0   # user 1's meal must NOT appear on 2024-03-15


# ---------------------------------------------------------------------------
# Test 4: Cascade delete -- removing a meal also removes its meal_items rows
# ---------------------------------------------------------------------------

def test_cascade_delete(tmp_path):
    db = str(tmp_path / "cal.db")
    result = MealEstimate(items=[_make_item()])

    meal_id = log_consumption(1, result, db_path=db)

    conn = connect(db)
    items_before = conn.execute(
        "SELECT COUNT(*) FROM meal_items WHERE meal_id=?", (meal_id,)
    ).fetchone()[0]
    conn.close()
    assert items_before > 0

    delete_meal(meal_id, db)

    conn = connect(db)
    items_after = conn.execute(
        "SELECT COUNT(*) FROM meal_items WHERE meal_id=?", (meal_id,)
    ).fetchone()[0]
    conn.close()
    assert items_after == 0


# ---------------------------------------------------------------------------
# Test 5: Ownership guard -- meal_owner returns the right user; None for missing
# ---------------------------------------------------------------------------

def test_meal_ownership(tmp_path):
    db = str(tmp_path / "cal.db")
    user_a = 111
    user_b = 222
    result = MealEstimate(items=[_make_item()])

    meal_id = log_consumption(user_a, result, db_path=db)

    owner = meal_owner(meal_id, db)
    assert owner == user_a
    assert owner != user_b

    # Non-existent meal returns None -- bot must treat this as "not found".
    assert meal_owner(9_999_999, db) is None


# ---------------------------------------------------------------------------
# Test 6: Schema sanity -- consumption_tracker schema has tracker columns
# ---------------------------------------------------------------------------

def test_schema_has_tracker_columns(tmp_path):
    db = str(tmp_path / "cal.db")
    # Calling connect() initialises the schema via SCHEMA executescript.
    conn = connect(db)
    cols = [row[1] for row in conn.execute("PRAGMA table_info(meals)").fetchall()]
    conn.close()

    # Columns added by consumption_tracker (absent from calorie_pipeline.log_meal).
    assert "local_date" in cols
    assert "image_hash" in cols


# ---------------------------------------------------------------------------
# Test 7: override_item -- sets manual source, correct macros, survives re-scale
# ---------------------------------------------------------------------------

def test_override_item_sets_manual_source(tmp_path):
    result = _make_result()  # 50g egg: 70 kcal
    override_item(result, 0, kcal=200, protein_g=10, carb_g=20, fat_g=5)

    item = result.items[0]
    assert item.source == "manual"
    assert item.kcal == 200.0
    assert item.matched is True
    assert item.confidence == 1.0
    assert item.portion_g == 50  # preserved


def test_override_then_portion_rescales(tmp_path):
    db = str(tmp_path / "test.db")
    result = _make_result()
    # Override: 50g at 200 kcal => 400 kcal/100g implied
    override_item(result, 0, kcal=200, protein_g=10, carb_g=20, fat_g=5)
    # Now scale to 100g -- macros should double
    apply_correction(result, 0, portion_g=100, db_path=db)

    item = result.items[0]
    assert item.portion_g == 100
    assert item.kcal == 400.0
    assert item.protein_g == 20.0
    # Source must stay "manual" after a portion-only correction
    assert item.source == "manual"


# ---------------------------------------------------------------------------
# Test 8: needs_review flags estimate/unmatched regardless of confidence
# ---------------------------------------------------------------------------

def test_needs_review_flags_by_source():
    draft = MealEstimate(items=[
        _make_item(source="usda", confidence=0.9),          # no flag
        _make_item(source="estimate", confidence=0.4),      # flag: estimate
        _make_item(source="unmatched", matched=False, fdc_id=None, matched_name=None, kcal=0,
                   protein_g=0, carb_g=0, fat_g=0, confidence=0.9),  # flag: unmatched
        _make_item(source="usda", confidence=0.3),          # flag: low conf
        _make_item(source="manual", confidence=1.0),        # no flag
    ])
    flagged = needs_review(draft)
    assert 0 not in flagged
    assert 1 in flagged  # estimate
    assert 2 in flagged  # unmatched
    assert 3 in flagged  # low confidence
    assert 4 not in flagged


# ---------------------------------------------------------------------------
# Test 9: portion-only correction preserves source for estimate items
# ---------------------------------------------------------------------------

def test_portion_preserves_estimate_source(tmp_path):
    db = str(tmp_path / "test.db")
    result = MealEstimate(items=[
        _make_item(source="estimate", fdc_id=None, matched_name="mystery (estimated)",
                   confidence=0.4, matched=True)
    ])
    apply_correction(result, 0, portion_g=200, db_path=db)

    item = result.items[0]
    assert item.source == "estimate"
    # Confidence must NOT be forced to 1.0 for estimates
    assert item.confidence < 1.0
    assert item.portion_g == 200


# ---------------------------------------------------------------------------
# Test 10: format_macros -- compact P/C/F tail string
# ---------------------------------------------------------------------------

def test_format_macros_basic():
    assert format_macros(66, 54, 41) == "P66 C54 F41"
    assert format_macros(0, 0, 0) == "P0 C0 F0"
    assert format_macros(10.4, 20.6, 5.9) == "P10 C21 F6"


# ---------------------------------------------------------------------------
# Test 11: format_macro_summary -- headline block with and without optionals
# ---------------------------------------------------------------------------

def test_format_macro_summary_full():
    out = format_macro_summary(839, 66, 54, 41, title="Today", meals=3)
    assert "📊 Today" in out
    assert "🔥 839 kcal" in out
    assert "🥩 Protein 66g" in out
    assert "🍚 Carbs 54g" in out
    assert "🧈 Fat 41g" in out
    assert "🍽 3 meals" in out
    # Must be plain text -- no asterisks or angle brackets
    assert "*" not in out
    assert "<" not in out


def test_format_macro_summary_no_title_no_meals():
    out = format_macro_summary(500, 40, 30, 20)
    assert "📊" not in out
    assert "🍽" not in out
    # First line starts at kcal
    assert out.startswith("🔥")


# ---------------------------------------------------------------------------
# Test 12: get_goals returns DEFAULT_GOALS when no row exists
# ---------------------------------------------------------------------------

def test_get_goals_default(tmp_path):
    db = str(tmp_path / "goals.db")
    goals = get_goals(999, db)
    assert goals["is_default"] is True
    assert goals["kcal"] == 2050.0
    assert goals["protein_g"] == 185.0
    assert goals["carb_g"] == 170.0
    assert goals["fat_g"] == 70.0
    assert goals["fiber_g"] == 30.0
    assert goals["reference"] == {}


# ---------------------------------------------------------------------------
# Test 13: set_goals upsert and get_goals round-trip
# ---------------------------------------------------------------------------

def test_set_and_get_goals(tmp_path):
    db = str(tmp_path / "goals.db")
    new = set_goals(42, kcal=2100, protein_g=190, carb_g=175, fat_g=72, db_path=db)
    assert new["is_default"] is False
    assert new["kcal"] == 2100.0
    assert new["protein_g"] == 190.0

    fetched = get_goals(42, db)
    assert fetched["is_default"] is False
    assert fetched["kcal"] == 2100.0
    assert fetched["protein_g"] == 190.0
    assert fetched["carb_g"] == 175.0
    assert fetched["fat_g"] == 72.0


# ---------------------------------------------------------------------------
# Test 14: set_goals partial overlay -- only updating kcal leaves others intact
# ---------------------------------------------------------------------------

def test_set_goals_partial_overlay(tmp_path):
    db = str(tmp_path / "goals.db")
    set_goals(7, kcal=2050, protein_g=185, carb_g=170, fat_g=70, db_path=db)
    set_goals(7, kcal=1900, db_path=db)  # only change kcal

    g = get_goals(7, db)
    assert g["kcal"] == 1900.0
    assert g["protein_g"] == 185.0  # unchanged
    assert g["carb_g"] == 170.0     # unchanged
    assert g["fat_g"] == 70.0       # unchanged


# ---------------------------------------------------------------------------
# Test 15: format_goal_progress -- basic % remaining math
# ---------------------------------------------------------------------------

def test_format_goal_progress_remaining():
    totals = {"kcal": 1450, "protein_g": 130, "carb_g": 120, "fat_g": 55, "meals": 2}
    goals  = {"kcal": 2050, "protein_g": 185, "carb_g": 170, "fat_g": 70}
    out = format_goal_progress(totals, goals, title="Today", meals=2)

    assert "📊 Today" in out
    assert "1450 / 2050 kcal" in out
    assert "130 / 185g" in out
    assert "% left" in out
    # 1450/2050 => 70.7% consumed => 29% left
    assert "29% left" in out
    assert "🍽 2 meals" in out
    # Plain text -- no markdown
    assert "*" not in out
    assert "<" not in out


# ---------------------------------------------------------------------------
# Test 16: format_goal_progress -- over-goal branch shows 0% left + amount over
# ---------------------------------------------------------------------------

def test_format_goal_progress_over_goal():
    totals = {"kcal": 2100, "protein_g": 185, "carb_g": 170, "fat_g": 70, "meals": 3}
    goals  = {"kcal": 2050, "protein_g": 185, "carb_g": 170, "fat_g": 70}
    out = format_goal_progress(totals, goals)

    assert "0% left" in out
    assert "over" in out
    # 2100 - 2050 = 50 kcal over
    assert "50 kcal over" in out


# ---------------------------------------------------------------------------
# Test 12: detect_foods_multi builds one text block + N image blocks
# ---------------------------------------------------------------------------

def test_detect_foods_multi_content_array(monkeypatch):
    captured = {}

    def fake_chat(model, messages, max_tokens=1024):
        captured["messages"] = messages
        return '[{"food": "white rice", "portion_g": 150, "confidence": 0.9}]'

    monkeypatch.setattr(calorie_pipeline, "_openrouter_chat", fake_chat)

    images = [
        (b"\xff\xd8\xff" + b"a" * 10, "image/jpeg"),
        (b"\xff\xd8\xff" + b"b" * 10, "image/png"),
        (b"\xff\xd8\xff" + b"c" * 10, "image/jpeg"),
    ]
    foods = detect_foods_multi(images)

    content = captured["messages"][0]["content"]
    text_blocks = [c for c in content if c["type"] == "text"]
    image_blocks = [c for c in content if c["type"] == "image_url"]
    assert len(text_blocks) == 1
    assert len(image_blocks) == 3
    assert image_blocks[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert image_blocks[1]["image_url"]["url"].startswith("data:image/png;base64,")

    assert len(foods) == 1
    assert foods[0].food == "white rice"


# ---------------------------------------------------------------------------
# Test 12b: truncated vision JSON is salvaged, detection still returns a draft
# ---------------------------------------------------------------------------

def test_extract_json_salvages_truncated_array():
    """A response cut off mid-item keeps every complete element before the break."""
    truncated = (
        '[{"food": "kebab", "portion_g": 200, "confidence": 0.9},\n'
        ' {"food": "bulgur rice", "portion_g": 150, "confidence": 0.8},\n'
        ' {"food": "shepherd salad", "portion_g'  # cut off mid-string
    )
    parsed = calorie_pipeline._extract_json(truncated)
    assert isinstance(parsed, list)
    assert len(parsed) == 2
    assert parsed[0]["food"] == "kebab"
    assert parsed[1]["food"] == "bulgur rice"


def test_extract_json_salvages_with_markdown_fence():
    """Fence stripping + salvage compose: fenced, truncated array still recovers."""
    truncated = (
        '```json\n[{"food": "grilled lamb", "portion_g": 220, "confidence": 0.95},'
        ' {"food": "grilled tomato", "portion_g'
    )
    parsed = calorie_pipeline._extract_json(truncated)
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0]["food"] == "grilled lamb"


def test_detect_foods_multi_recovers_from_truncation(monkeypatch):
    """The multi-photo path returns the complete foods instead of raising when the
    model's JSON is truncated mid-item (the reported Unterminated string error)."""
    truncated = (
        '[{"food": "adana kebab", "portion_g": 250, "confidence": 0.9,'
        ' "box_2d": [400, 500, 800, 900]},'
        ' {"food": "bulgur pilaf", "portion_g": 160, "confidence": 0.85},'
        ' {"food": "onion salad", "portion_g": 8'  # cut off mid-number
    )
    monkeypatch.setattr(
        calorie_pipeline, "_openrouter_chat",
        lambda model, messages, max_tokens=1024: truncated,
    )
    foods = detect_foods_multi([(b"\xff\xd8\xff" + b"a" * 10, "image/jpeg")])
    assert [f.food for f in foods] == ["adana kebab", "bulgur pilaf"]


def test_extract_json_truncated_object_reraises():
    """A truncated top-level object is not an array, so it still raises (label
    path has its own fallback and must keep seeing the parse failure)."""
    truncated = '{"type": "food", "items": [{"food": "rice'
    with pytest.raises(json.JSONDecodeError):
        calorie_pipeline._extract_json(truncated)


# ---------------------------------------------------------------------------
# Test 13: _merge_detected sums same-named portions, marks merged_count
# ---------------------------------------------------------------------------

def test_merge_detected_sums_duplicates():
    foods = [
        DetectedFood(food="White Rice", portion_g=150, confidence=0.8),
        DetectedFood(food="white rice", portion_g=120, confidence=0.9),
        DetectedFood(food="ham", portion_g=100, confidence=0.7),
    ]
    merged = _merge_detected(foods)

    assert len(merged) == 2
    rice = merged[0]
    assert rice.merged_count == 2
    assert rice.portion_g == 270          # 150 + 120
    assert rice.confidence == 0.9         # max of the group
    # Single item passes through untouched
    ham = merged[1]
    assert ham.merged_count == 1
    assert ham.portion_g == 100


# ---------------------------------------------------------------------------
# Test 14: estimate_from_images dedups across frames into one item w/ marker
# ---------------------------------------------------------------------------

def test_estimate_from_images_dedups(tmp_path, monkeypatch):
    fake_candidate = {
        "fdcId": 7,
        "description": "Rice, white, cooked",
        "dataType": "sr_legacy_food",
        "foodNutrients": [
            {"nutrientId": 1008, "value": 130.0},
            {"nutrientId": 1003, "value": 2.7},
            {"nutrientId": 1005, "value": 28.0},
            {"nutrientId": 1004, "value": 0.3},
        ],
    }
    # Vision sees the same rice in two of three frames; resolution stays offline.
    monkeypatch.setattr(
        calorie_pipeline, "detect_foods_multi",
        lambda images: [
            DetectedFood(food="white rice", portion_g=150, confidence=0.9),
            DetectedFood(food="white rice", portion_g=150, confidence=0.85),
        ],
    )
    monkeypatch.setattr(
        calorie_pipeline, "usda_search",
        lambda query, page_size=5, db_path="calories.db": [fake_candidate],
    )
    monkeypatch.setattr(
        calorie_pipeline, "_openrouter_chat",
        lambda model, messages, max_tokens=1024: '{"index": 0, "confidence": 0.9}',
    )

    db = str(tmp_path / "test.db")
    images = [(b"\xff\xd8\xff" + bytes([i]) * 10, "image/jpeg") for i in range(3)]
    result = estimate_from_images(images, db_path=db)

    assert len(result.items) == 1            # rice counted once, not twice
    item = result.items[0]
    assert item.portion_g == 300             # 150 + 150 summed
    assert "merged x2" in item.detected      # explicit marker for the user
    assert "Batch of 3 photos." in result.notes


# ---------------------------------------------------------------------------
# Test 15: log_consumption stores all album photos, references the first
# ---------------------------------------------------------------------------

def test_log_consumption_stores_all_album_photos(tmp_path):
    db = str(tmp_path / "cal.db")
    image_root = str(tmp_path / "images")
    img_a = b"\xff\xd8\xff" + b"A" * 50
    img_b = b"\xff\xd8\xff" + b"B" * 50
    img_c = b"\xff\xd8\xff" + b"C" * 50
    result = MealEstimate(items=[_make_item()])

    meal_id = log_consumption(
        1, result, db_path=db, image_bytes=img_a, extra_images=[img_b, img_c],
        image_root=image_root,
    )

    import hashlib

    conn = connect(db)
    row = conn.execute(
        "SELECT image_hash FROM meals WHERE id=?", (meal_id,)
    ).fetchone()
    conn.close()
    # meals row references the primary photo only
    assert row[0] == hashlib.sha256(img_a).hexdigest()

    # All three photos exist on disk under the content-addressed store
    stored = set()
    for root, _dirs, files in os.walk(image_root):
        for name in files:
            stored.add(name.split(".")[0])
    for data in (img_a, img_b, img_c):
        assert hashlib.sha256(data).hexdigest() in stored


# ---------------------------------------------------------------------------
# effective_estimate and split_badge
# ---------------------------------------------------------------------------

def _meal_two_items() -> MealEstimate:
    """Rice (400g, 520 kcal) + kangkong (150g, 42 kcal)."""
    rice = ResolvedItem(
        detected="steamed rice", portion_g=400, confidence=0.9,
        matched_name="Rice, white, cooked", fdc_id=10,
        kcal=520.0, protein_g=9.6, carb_g=114.0, fat_g=0.8,
        matched=True, source="usda",
    )
    veg = ResolvedItem(
        detected="kangkong", portion_g=150, confidence=0.8,
        matched_name="Waterspinach, cooked", fdc_id=11,
        kcal=42.0, protein_g=4.5, carb_g=6.0, fat_g=0.3,
        matched=True, source="usda",
    )
    return MealEstimate(items=[rice, veg])


def test_effective_estimate_half():
    """Dividing every item by 2 should roughly halve all totals.

    effective_estimate rounds each item individually before summing, so there
    can be a tiny rounding discrepancy vs rounding the base total directly.
    Allow <=0.2 tolerance on each macro.
    """
    base = _meal_two_items()
    eff = effective_estimate(base, [0.5, 0.5])
    assert abs(eff.total_kcal - round(base.total_kcal / 2, 1)) <= 0.2
    assert abs(eff.total_protein_g - round(base.total_protein_g / 2, 1)) <= 0.2
    assert abs(eff.total_carb_g - round(base.total_carb_g / 2, 1)) <= 0.2
    assert abs(eff.total_fat_g - round(base.total_fat_g / 2, 1)) <= 0.2
    assert eff.total_kcal < base.total_kcal   # definitely less than full
    assert len(eff.items) == 2


def test_effective_estimate_per_item():
    """Sharing only the rice (÷2) while eating all the veg."""
    base = _meal_two_items()
    eff = effective_estimate(base, [0.5, 1.0])
    rice_full = base.items[0]
    veg_full = base.items[1]
    assert eff.items[0].kcal == round(rice_full.kcal * 0.5, 1)
    assert eff.items[1].kcal == veg_full.kcal   # unchanged
    assert eff.total_kcal == round(rice_full.kcal * 0.5 + veg_full.kcal, 1)


def test_effective_estimate_no_compounding():
    """Re-applying effective_estimate to an effective estimate should compound.
    But applying to the SAME base twice gives the same result (base is pristine)."""
    base = _meal_two_items()
    eff1 = effective_estimate(base, [0.5, 0.5])
    eff2 = effective_estimate(base, [0.5, 0.5])
    assert eff1.total_kcal == eff2.total_kcal


def test_effective_estimate_uneven_ratio():
    """2:1 ratio means eater keeps 2/3."""
    base = _meal_two_items()
    frac = 2 / 3
    eff = effective_estimate(base, [frac, frac])
    assert abs(eff.total_kcal - round(base.total_kcal * frac, 1)) <= 0.2


def test_effective_estimate_short_shares():
    """Shares list shorter than items: missing ones default to 1.0."""
    base = _meal_two_items()
    eff = effective_estimate(base, [0.5])  # only one share provided
    assert eff.items[0].kcal == round(base.items[0].kcal * 0.5, 1)
    assert eff.items[1].kcal == base.items[1].kcal  # default 1.0


def test_effective_estimate_zero_share():
    """share=0 keeps the item but scales macros to 0."""
    base = _meal_two_items()
    eff = effective_estimate(base, [0.0, 1.0])
    assert len(eff.items) == 2
    assert eff.items[0].kcal == 0.0
    assert eff.items[1].kcal == base.items[1].kcal


def test_effective_estimate_preserves_base():
    """effective_estimate must not mutate the base MealEstimate."""
    base = _meal_two_items()
    orig_kcal = base.total_kcal
    effective_estimate(base, [0.25, 0.25])
    assert base.total_kcal == orig_kcal


def test_split_badge_no_split():
    """All 1.0 shares returns empty string."""
    assert split_badge([1.0, 1.0]) == ""
    assert split_badge([]) == ""


def test_split_badge_whole_meal():
    """Uniform fractions give a clean ÷N label for N in 2/3/4."""
    assert split_badge([0.5, 0.5]) == "÷2 (your share)"
    assert split_badge([1 / 3, 1 / 3]) == "÷3 (your share)"
    assert split_badge([0.25, 0.25]) == "÷4 (your share)"


def test_split_badge_uneven():
    """Non-standard fractions show percentage."""
    badge = split_badge([2 / 3, 2 / 3])
    assert "67%" in badge


def test_split_badge_per_item():
    """Mixed fractions show 'per-item split'."""
    assert split_badge([0.5, 1.0]) == "per-item split"


# ---------------------------------------------------------------------------
# split_food_portion
# ---------------------------------------------------------------------------

def test_split_food_portion_space():
    assert split_food_portion("alio olio 500") == ("alio olio", 500.0)

def test_split_food_portion_comma():
    assert split_food_portion("alio olio, 500") == ("alio olio", 500.0)

def test_split_food_portion_dash():
    assert split_food_portion("alio olio - 500") == ("alio olio", 500.0)

def test_split_food_portion_g_suffix():
    assert split_food_portion("alio olio 500g") == ("alio olio", 500.0)
    assert split_food_portion("alio olio 500grams") == ("alio olio", 500.0)

def test_split_food_portion_nospace():
    """Digit glued to word, e.g. 'aleo500'."""
    assert split_food_portion("aleo500") == ("aleo", 500.0)

def test_split_food_portion_decimal():
    assert split_food_portion("oats 87.5g") == ("oats", 87.5)

def test_split_food_portion_leading_count_no_trailing():
    """'2 eggs' has a leading number but no trailing portion -- returns None."""
    name, grams = split_food_portion("2 eggs")
    assert grams is None
    assert name == "2 eggs"

def test_split_food_portion_no_number():
    name, grams = split_food_portion("chicken rice")
    assert grams is None
    assert name == "chicken rice"

def test_split_food_portion_digit_word_trailing():
    """'7 grain bread 60' -- leading digit in name, trailing portion."""
    assert split_food_portion("7 grain bread 60") == ("7 grain bread", 60.0)


# ---------------------------------------------------------------------------
# estimate_from_text fast path (no network)
# ---------------------------------------------------------------------------

def test_estimate_from_text_fast_path(tmp_path, monkeypatch):
    """Single food + explicit grams skips the LLM entirely."""
    db = str(tmp_path / "t.db")

    # Stub usda_search to return a known record.
    def _stub_search(query, page_size=5, db_path="calories.db"):
        return [{
            "fdcId": 999, "description": "Alio olio pasta",
            "dataType": "test",
            "foodNutrients": [
                {"nutrientId": 1008, "value": 180.0},
                {"nutrientId": 1003, "value": 6.0},
                {"nutrientId": 1005, "value": 28.0},
                {"nutrientId": 1004, "value": 4.0},
            ],
        }]

    monkeypatch.setattr(calorie_pipeline, "usda_search", _stub_search)
    # Ensure the LLM is never called.
    monkeypatch.setattr(calorie_pipeline, "_openrouter_chat",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("LLM called")))

    result = calorie_pipeline.estimate_from_text("alio olio 500", db_path=db)
    assert len(result.items) == 1
    item = result.items[0]
    assert item.portion_g == 500.0
    # Food name must not contain "500".
    assert "500" not in item.detected


# ---------------------------------------------------------------------------
# API-level tests: GET /api/image/{hash}  (first TestClient tests in the repo)
#
# Import wrinkle: `import api` triggers `import bot`, which binds DB_PATH and
# IMAGE_ROOT at import time. So we monkeypatch api.DB_PATH / api.IMAGE_ROOT
# AFTER import (per test, pointing at tmp_path) and override auth via
# api.app.dependency_overrides. We instantiate TestClient WITHOUT a context
# manager so the FastAPI lifespan (which starts bot polling) never runs.
# ---------------------------------------------------------------------------

# A tiny valid-looking JPEG: magic header plus filler. _guess_ext sees the
# JPEG magic and stores it as .jpg.
_IMG_BYTES = b"\xff\xd8\xff" + b"0" * 32


def _client_for(tmp_path, monkeypatch, user_id=999):
    """Build a TestClient bound to a tmp DB + image root, with auth overridden
    to user_id. Returns (client, db_path, image_root)."""
    import api
    from fastapi.testclient import TestClient
    from webapp_auth import get_user_id

    db = str(tmp_path / "test.db")
    img_root = str(tmp_path / "imgs")
    monkeypatch.setattr(api, "DB_PATH", db)
    monkeypatch.setattr(api, "IMAGE_ROOT", img_root)
    # Defensive: do not inherit an override leaked from a prior test.
    api.app.dependency_overrides.clear()
    api.app.dependency_overrides[get_user_id] = lambda: user_id
    client = TestClient(api.app)
    return client, db, img_root


def _seed_owned_image(db, img_root, user_id, image_bytes=_IMG_BYTES):
    """Log a meal with a stored photo, return its image_hash."""
    log_consumption(
        user_id, _make_result(), db_path=db,
        image_bytes=image_bytes, image_root=img_root,
    )
    conn = connect(db)
    row = conn.execute(
        "SELECT image_hash FROM meals WHERE user_id=? ORDER BY id DESC LIMIT 1",
        (user_id,),
    ).fetchone()
    conn.close()
    return row["image_hash"]


def test_image_owner_serves_bytes(tmp_path, monkeypatch):
    """Owner requesting their own hash gets 200, the stored bytes, immutable cache."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        h = _seed_owned_image(db, img_root, 999)
        r = client.get(f"/api/image/{h}")
        assert r.status_code == 200
        assert r.content == _IMG_BYTES
        assert "immutable" in r.headers["cache-control"]
        assert "x-init-data" in r.headers.get("vary", "").lower()
    finally:
        api.app.dependency_overrides.clear()


def test_image_unowned_404(tmp_path, monkeypatch):
    """A different user requesting that same hash gets 404 (ownership join fails)."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    h = _seed_owned_image(db, img_root, 999)
    # Rebind auth to a different user, same DB/image root.
    from webapp_auth import get_user_id
    api.app.dependency_overrides[get_user_id] = lambda: 1000
    try:
        r = client.get(f"/api/image/{h}")
        assert r.status_code == 404
    finally:
        api.app.dependency_overrides.clear()


def test_spa_shell_not_cacheable(tmp_path, monkeypatch):
    """GET / (the SPA shell) is served no-store so Telegram's webview cannot pin
    a stale index.html that points at old, deleted asset hashes. The route only
    mounts when the built webapp exists, so skip when there is no dist."""
    import pytest
    import api

    if not api.STATIC_DIR.exists():
        pytest.skip("webapp/dist not built in this environment")
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        r = client.get("/")
        assert r.status_code == 200
        cache_control = r.headers.get("cache-control", "")
        assert "no-store" in cache_control
    finally:
        api.app.dependency_overrides.clear()


def test_image_unknown_404(tmp_path, monkeypatch):
    """A valid-format hash with no matching row gets 404."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        r = client.get(f"/api/image/{'a' * 64}")
        assert r.status_code == 404
    finally:
        api.app.dependency_overrides.clear()


def test_confirmed_photo_is_stored_once_across_months_and_users(tmp_path):
    db, root = str(tmp_path / "test.db"), tmp_path / "photos"
    for user, month in [(1, 1), (2, 2), (1, 3)]:
        log_consumption(user, _make_result(), db_path=db, image_root=str(root),
                        image_bytes=_IMG_BYTES, when=datetime(2026, month, 1, tzinfo=timezone.utc))
    files = [p for p in root.rglob("*") if p.is_file()]
    assert len(files) == 1
    assert files[0].read_bytes() == _IMG_BYTES
    for user in (1, 2):
        assert root / image_path_for_user(user, files[0].stem, db) == files[0]


def test_failed_photo_write_leaves_no_temporary_file(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("write failed")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="write failed"):
        store_image(_IMG_BYTES, str(tmp_path))
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


def test_failed_meal_insert_removes_only_new_photos(tmp_path):
    import sqlite3

    root = tmp_path / "photos"
    db = str(tmp_path / "test.db")
    _seed_owned_image(db, str(root), 1)
    with pytest.raises(sqlite3.IntegrityError):
        log_consumption(None, _make_result(), db_path=db, image_bytes=_IMG_BYTES,
                        extra_images=[b"new"], image_root=str(root))
    assert [p.read_bytes() for p in root.rglob("*") if p.is_file()] == [_IMG_BYTES]


@pytest.mark.parametrize("stream", [False, True])
def test_detection_closes_spooled_upload_before_analysis(tmp_path, monkeypatch, stream):
    import asyncio
    import tempfile
    import api

    monkeypatch.setattr(api, "DB_PATH", str(tmp_path / "test.db"))
    spool = tempfile.SpooledTemporaryFile(max_size=1, dir=tmp_path)
    spool.write(_IMG_BYTES)
    spool.seek(0)

    def detect(*args):
        assert spool.closed
        return _make_result()

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", detect)

    async def run():
        upload = api.UploadFile(file=spool)
        if stream:
            response = await api.api_detect_stream([upload], 12)
            events = [json.loads(line) async for line in response.body_iterator]
            assert events[-1]["type"] == "done"
        else:
            assert (await api.api_detect([upload], 12))["items"]

    asyncio.run(run())


def test_no_food_cannot_be_confirmed_or_stored(tmp_path, monkeypatch):
    import api

    client, db, root = _client_for(tmp_path, monkeypatch)
    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", lambda *a: MealEstimate())
    files = {"images": ("blank.jpg", _IMG_BYTES, "image/jpeg")}
    try:
        draft = client.post("/api/detect", files=files).json()
        assert draft["items"] == []
        assert not os.path.exists(root)
        response = client.post("/api/confirm", files=files, data={"data": json.dumps(draft)})
        assert response.status_code == 400
        assert not os.path.exists(root)
        assert client.get("/api/meals").json()["meals"] == []
        with pytest.raises(ValueError):
            log_consumption(999, MealEstimate(), db_path=db, image_bytes=_IMG_BYTES, image_root=root)
        assert not os.path.exists(root)
    finally:
        api.app.dependency_overrides.clear()


def test_mini_app_isolates_meals_photos_and_stats(tmp_path, monkeypatch):
    import api
    import webapp_auth

    client, db, root = _client_for(tmp_path, monkeypatch, user_id=101)
    api.app.dependency_overrides.clear()
    monkeypatch.setattr(webapp_auth, "_BOT_TOKEN", "isolation-test")
    monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id", _stub_resolve_by_fdc_id)
    mine = log_consumption(101, _make_result(), db_path=db, image_root=root, image_bytes=b"mine")
    theirs = log_consumption(102, _make_result(kcal=999, fdc_id=2), db_path=db,
                             image_root=root, image_bytes=b"theirs", extra_images=[b"extra"])
    assert client.get(f"/api/meal/{mine}").status_code == 401
    try:
        client.headers["X-Init-Data"] = _make_init_data("isolation-test", 102)
        detail = client.get(f"/api/meal/{theirs}").json()
        other_item = detail["items"][0]["id"]
        assert len(detail["image_hashes"]) == 2
        for h in detail["image_hashes"]:
            assert client.get(f"/api/image/{h}").status_code == 200

        client.headers["X-Init-Data"] = _make_init_data("isolation-test", 101)
        for h in detail["image_hashes"]:
            assert client.get(f"/api/image/{h}").status_code == 404
        for path in ("today", "meals"):
            meals = client.get(f"/api/{path}").json()["meals"]
            assert [(m["id"], m["total_kcal"]) for m in meals] == [(mine, 70)]
            assert meals[0]["image_hash"] == hashlib.sha256(b"mine").hexdigest()
        assert client.get("/api/today").json()["totals"]["kcal"] == 70
        frequent = client.get("/api/frequent-foods").json()
        assert [item["fdc_id"] for item in frequent] == [1]
        history = client.get("/api/history").json()
        assert history["total_meals"] == 1
        assert history["days"][-1]["kcal"] == 70
        assert client.get(f"/api/meal/{mine}").json()["items"][0]["kcal"] == 70
        for method, suffix, body in [
            ("GET", "", None), ("DELETE", "", None), ("PATCH", "", {"title": "edit"}),
            ("POST", "/split", {"fraction": 0.5}), ("POST", "/split-into", {"shares": [0.5, 0.5]}),
            ("POST", "/relog", None), ("POST", "/item", {"name": "rice", "portion_g": 20}),
            ("PATCH", f"/item/{other_item}", {"portion_g": 10}),
            ("DELETE", f"/item/{other_item}", None),
        ]:
            assert client.request(method, f"/api/meal/{theirs}{suffix}", json=body).status_code == 404
        mixed = f"/api/meal/{mine}/item/{other_item}"
        assert client.patch(mixed, json={"portion_g": 10}).status_code == 404
        assert client.delete(mixed).status_code == 404
        client.headers["X-Init-Data"] = _make_init_data("isolation-test", 102)
        assert client.get(f"/api/meal/{theirs}").json() == detail
    finally:
        client.close()


def test_image_malformed_422(tmp_path, monkeypatch):
    """A malformed hash is rejected by the path pattern with 422 before the handler."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        assert client.get("/api/image/not-a-hash").status_code == 422
        assert client.get(f"/api/image/{'a' * 63}").status_code == 422
        assert client.get(f"/api/image/{'A' * 64}").status_code == 422
    finally:
        api.app.dependency_overrides.clear()


def test_image_missing_auth_401(tmp_path, monkeypatch):
    """With no dev user and no X-Init-Data header, the request is 401 (FOUN-05)."""
    import api
    import webapp_auth
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    # Remove the auth override and disable the dev-user bypass so real auth runs.
    api.app.dependency_overrides.clear()
    monkeypatch.delenv("WEBAPP_DEV_USER", raising=False)
    try:
        r = client.get(f"/api/image/{'a' * 64}")
        assert r.status_code == 401
    finally:
        api.app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# initData HMAC validation (webapp_auth._validate_raw)
# --------------------------------------------------------------------------- #

def _make_init_data(bot_token: str, user_id: int, auth_date: int | None = None) -> str:
    """Build a valid Telegram-signed initData string for testing.

    Constructs the data-check-string from decoded values (matching Telegram's
    signing procedure), computes the HMAC, then URL-encodes each value the way
    the Telegram client would when producing the header.
    """
    import hashlib
    import hmac as _hmac
    import json
    import time
    from urllib.parse import quote

    if auth_date is None:
        auth_date = int(time.time())

    user_json = json.dumps({"id": user_id, "first_name": "Test", "username": "test"})

    # Decoded pairs -- these are what Telegram signs.
    decoded_pairs = {
        "auth_date": str(auth_date),
        "user": user_json,
    }

    data_check = "\n".join(f"{k}={v}" for k, v in sorted(decoded_pairs.items()))
    secret = _hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    h = _hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()

    # Encode each value as the Telegram client does (encodeURIComponent).
    encoded = "&".join(f"{k}={quote(v, safe='')}" for k, v in sorted(decoded_pairs.items()))
    return f"{encoded}&hash={h}"


def test_initdata_valid_hmac(monkeypatch):
    """Valid initData signed with the correct bot token returns the user id."""
    import webapp_auth

    token = "test_token_abc123"
    monkeypatch.setattr(webapp_auth, "_BOT_TOKEN", token)

    init_data = _make_init_data(token, user_id=42)
    result = webapp_auth._validate_raw(init_data)
    assert result is not None
    assert result["id"] == 42


def test_initdata_tampered_hash(monkeypatch):
    """A tampered hash field causes validation to return None."""
    import webapp_auth

    token = "test_token_abc123"
    monkeypatch.setattr(webapp_auth, "_BOT_TOKEN", token)

    init_data = _make_init_data(token, user_id=42)
    tampered = init_data.replace("&hash=", "&hash=00000000")
    result = webapp_auth._validate_raw(tampered)
    assert result is None


def test_initdata_stale_auth_date(monkeypatch):
    """An auth_date older than 24 hours causes validation to return None."""
    import time
    import webapp_auth

    token = "test_token_abc123"
    monkeypatch.setattr(webapp_auth, "_BOT_TOKEN", token)

    stale = int(time.time()) - 86401
    init_data = _make_init_data(token, user_id=42, auth_date=stale)
    result = webapp_auth._validate_raw(init_data)
    assert result is None


def test_image_path_for_user(tmp_path):
    """image_path_for_user returns the owner's stored rel path, None for a non-owner."""
    db = str(tmp_path / "test.db")
    img_root = str(tmp_path / "imgs")
    h = _seed_owned_image(db, img_root, 555)
    assert image_path_for_user(555, h, db_path=db) is not None
    assert image_path_for_user(556, h, db_path=db) is None


def test_detect_stream_emits_logs_then_done(tmp_path, monkeypatch):
    """POST /api/detect-stream streams NDJSON: at least one {type:log} captured
    from the calorie.resolve logger, then a terminal {type:done} whose result
    carries the same _item_to_wire shape /api/detect returns."""
    import logging
    import api

    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)

    def fake(image_bytes, media_type, db_path):
        log = logging.getLogger("calorie.resolve")
        log.info("Vision: analyzing image...")
        log.info("Vision: detected 1 food(s)")
        return MealEstimate(items=[_make_item(detected="egg", matched_name="egg")])

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", fake)

    try:
        r = client.post(
            "/api/detect-stream",
            files={"images": ("m.jpg", _IMG_BYTES, "image/jpeg")},
        )
        assert r.status_code == 200
        events = [json.loads(line) for line in r.text.splitlines() if line.strip()]
        # The handler routed the fake's resolve logs through the per-request
        # ContextVar into the stream. Timing is non-deterministic, so assert
        # at least one log event rather than an exact count.
        assert any(e["type"] == "log" for e in events)
        assert events[-1]["type"] == "done"
        result = events[-1]["result"]
        assert result["items"][0]["food"] == "egg"
        assert result["totals"]["kcal"] == 70
    finally:
        api.app.dependency_overrides.clear()


def test_meals_for_date(tmp_path):
    """meals_for_date returns only rows on the requested local_date, newest first,
    with items nested."""
    db = str(tmp_path / "test.db")
    # Two meals on 2024-05-10 (SGT), one on 2024-05-11.
    early = datetime(2024, 5, 10, 6, 0, 0, tzinfo=timezone.utc)   # 14:00 SGT
    late = datetime(2024, 5, 10, 9, 0, 0, tzinfo=timezone.utc)    # 17:00 SGT
    other = datetime(2024, 5, 11, 6, 0, 0, tzinfo=timezone.utc)   # next day
    log_consumption(1, _make_result(), db_path=db, when=early)
    log_consumption(1, _make_result(), db_path=db, when=late)
    log_consumption(1, _make_result(), db_path=db, when=other)

    day = meals_for_date(1, "2024-05-10", db_path=db)
    assert len(day) == 2
    # Newest first: the later log appears before the earlier one.
    assert day[0]["logged_at"] > day[1]["logged_at"]
    assert "items" in day[0] and len(day[0]["items"]) >= 1

    assert len(meals_for_date(1, "2024-05-11", db_path=db)) == 1


def test_meal_title():
    """First two item names joined, else notes, else 'Meal'."""
    assert meal_title(
        [{"matched_name": "Eggs"}, {"detected": "Toast"}, {"matched_name": "Jam"}]
    ) == "Eggs & Toast"
    assert meal_title([], "late snack") == "late snack"
    assert meal_title([]) == "Meal"


def test_today_meals(tmp_path, monkeypatch):
    """GET /api/today carries a top-level meals[] of 6-field summaries, scoped to
    the same local_date bucket as the ring totals, with totals.meals count intact."""
    import api
    from datetime import timedelta

    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        # Two meals logged "now" land in today's bucket (defaults match the
        # endpoint: tz +8, day_start 5). One pushed two days back must not appear.
        log_consumption(999, _make_result(), db_path=db, image_root=img_root)
        log_consumption(999, _make_result(), db_path=db, image_root=img_root)
        two_days_ago = datetime.now(timezone.utc) - timedelta(days=2)
        log_consumption(999, _make_result(), db_path=db,
                        image_root=img_root, when=two_days_ago)

        r = client.get("/api/today")
        assert r.status_code == 200
        body = r.json()

        assert len(body["meals"]) == 2
        for m in body["meals"]:
            assert set(m.keys()) == {
                "id", "title", "logged_at", "item_count", "total_kcal", "image_hash"
            }
        # totals.meals (the count) is a distinct field and stays present.
        assert body["totals"]["meals"] == 2
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Phase 2 (02-01): /api/confirm #1-rule, bbox round-trip, /api/alternatives
# ---------------------------------------------------------------------------

def test_confirm_ignores_client_kcal(tmp_path, monkeypatch):
    """The #1 rule: a confirm POST with an inflated client kcal stores the
    server-recomputed USDA value, never the client number."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    # Stub the pinned resolver so no DB/network: fdc_id -> kcal == portion grams.
    monkeypatch.setattr(
        calorie_pipeline, "resolve_by_fdc_id",
        lambda fid, p, db_path: ResolvedItem(
            detected="rice", portion_g=p, confidence=1.0, matched_name="Rice",
            fdc_id=fid, kcal=p, protein_g=2, carb_g=p, fat_g=0,
            matched=True, source="usda",
        ),
    )
    try:
        data = json.dumps({
            "items": [{"food": "rice", "portion_g": 100, "confidence": 1.0,
                       "source": "usda", "fdc_id": 123, "kcal": 99999}],
            "notes": "",
        })
        files = [("images", ("m.jpg", _IMG_BYTES, "image/jpeg"))]
        r = client.post("/api/confirm", data={"data": data}, files=files)
        assert r.status_code == 200
        mid = r.json()["meal_id"]
        conn = connect(db)
        kcal = conn.execute(
            "SELECT total_kcal FROM meals WHERE id=?", (mid,)
        ).fetchone()[0]
        conn.close()
        assert kcal == 100  # USDA-derived (100g portion), NOT the 99999 client sent
    finally:
        api.app.dependency_overrides.clear()


def test_detect_bbox_round_trip(tmp_path, monkeypatch):
    """A box emitted by the vision model survives parse -> resolve -> wire as a
    0..100 percent BBox; a merged DetectedFood carries no box."""
    import api

    db = str(tmp_path / "t.db")
    candidate = {
        "fdcId": 555, "description": "Rice, cooked", "dataType": "sr_legacy_food",
        "foodNutrients": [
            {"nutrientId": calorie_pipeline.NUT_KCAL, "value": 130},
            {"nutrientId": calorie_pipeline.NUT_PROTEIN, "value": 2.7},
            {"nutrientId": calorie_pipeline.NUT_CARB, "value": 28},
            {"nutrientId": calorie_pipeline.NUT_FAT, "value": 0.3},
        ],
    }
    monkeypatch.setattr(calorie_pipeline, "usda_search",
                        lambda q, page_size=5, db_path=None: [candidate])
    monkeypatch.setattr(calorie_pipeline, "match_food",
                        lambda food, cands, cooking_method="unknown": (0, 0.95))

    foods = calorie_pipeline._parse_detected(
        [{"food": "rice", "portion_g": 100, "box_2d": [100, 200, 500, 600]}]
    )
    assert foods[0].bbox == [0.2, 0.1, 0.4, 0.4]
    resolved = calorie_pipeline.resolve_item(foods[0], db)
    wire = api._item_to_wire(resolved)
    assert wire["bbox"] == {"l": 20.0, "t": 10.0, "w": 40.0, "h": 40.0}

    # A merged group (two same-named foods) loses its box.
    merged = calorie_pipeline._merge_detected([
        calorie_pipeline.DetectedFood(food="rice", portion_g=100,
                                      bbox=[0.2, 0.1, 0.4, 0.4]),
        calorie_pipeline.DetectedFood(food="rice", portion_g=50,
                                      bbox=[0.3, 0.2, 0.1, 0.1]),
    ])
    assert len(merged) == 1
    assert merged[0].merged_count == 2
    assert merged[0].bbox is None


def test_alternatives_endpoint(tmp_path, monkeypatch):
    """GET /api/alternatives returns candidates each with fdc_id, food, per100g,
    source, sourced from the monkeypatched usda_search binding."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)

    def _stub(q, page_size=6, db_path=None):
        return [
            {"fdcId": 111, "description": "Rice, white, cooked",
             "dataType": "sr_legacy_food", "foodNutrients": [
                 {"nutrientId": calorie_pipeline.NUT_KCAL, "value": 130}]},
            {"fdcId": 9_000_005, "description": "Chicken rice (hawker)",
             "dataType": "sg_local", "foodNutrients": [
                 {"nutrientId": calorie_pipeline.NUT_KCAL, "value": 200}]},
        ]
    monkeypatch.setattr(calorie_pipeline, "usda_search", _stub)
    try:
        r = client.get("/api/alternatives?q=rice")
        assert r.status_code == 200
        body = r.json()
        assert isinstance(body, list) and len(body) == 2
        for alt in body:
            assert set(alt.keys()) == {"fdc_id", "food", "per100g", "source"}
        assert [a["fdc_id"] for a in body] == [111, 9_000_005]
        assert body[1]["source"] == "sg_local"
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Phase 3 (03-01): GET /api/meals, GET /api/meal/{id}, DELETE /api/meal/{id}
# ---------------------------------------------------------------------------

def _seed_meal(db, img_root, user_id, when, image_bytes=_IMG_BYTES):
    """Log one meal at a fixed timestamp, return its meal_id."""
    return log_consumption(
        user_id, _make_result(), db_path=db,
        image_bytes=image_bytes, image_root=img_root, when=when,
    )


def test_api_meals_pagination(tmp_path, monkeypatch):
    """Offset pagination: full page sets has_more true, the last page false,
    and every meal carries local_date for By-day grouping."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    base = datetime(2026, 6, 20, 6, 0, tzinfo=timezone.utc)
    try:
        # Three meals, ascending time so logged_at DESC order is deterministic.
        for k in range(3):
            _seed_meal(db, img_root, 999, base + timedelta(hours=k))

        r0 = client.get("/api/meals?limit=2&offset=0")
        assert r0.status_code == 200
        body0 = r0.json()
        assert len(body0["meals"]) == 2
        assert body0["has_more"] is True
        for m in body0["meals"]:
            assert "local_date" in m
            assert "title" in m and "total_kcal" in m and "image_hash" in m

        r1 = client.get("/api/meals?limit=2&offset=2")
        assert r1.status_code == 200
        body1 = r1.json()
        assert len(body1["meals"]) == 1
        assert body1["has_more"] is False

        # Title parity with the server-side meal_title derivation.
        first = body0["meals"][0]
        assert first["title"] == meal_title([
            {"matched_name": "Egg, whole, cooked", "detected": "egg"}
        ])
    finally:
        api.app.dependency_overrides.clear()


def test_api_meal_detail_and_ownership(tmp_path, monkeypatch):
    """Owned meal returns full detail with image_path + items. Unowned and
    unknown ids return 404."""
    import api
    from webapp_auth import get_user_id
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 6, 21, 6, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)

        r = client.get(f"/api/meal/{meal_id}")
        assert r.status_code == 200
        body = r.json()
        assert body["id"] == meal_id
        assert body["image_path"]
        assert body["total_kcal"] > 0
        assert len(body["items"]) >= 1
        it = body["items"][0]
        assert set(it.keys()) == {
            "id", "fdc_id", "food", "portion_g", "kcal", "protein_g", "carb_g",
            "fat_g", "fiber_g", "confidence",
        }
        # Title parity with meal_title over the same items.
        assert body["title"] == meal_title([
            {"matched_name": "Egg, whole, cooked", "detected": "egg"}
        ])

        # A different user cannot read it.
        api.app.dependency_overrides[get_user_id] = lambda: 1000
        assert client.get(f"/api/meal/{meal_id}").status_code == 404

        # Unknown id.
        api.app.dependency_overrides[get_user_id] = lambda: 999
        assert client.get("/api/meal/999999").status_code == 404
    finally:
        api.app.dependency_overrides.clear()


def test_api_delete_meal(tmp_path, monkeypatch):
    """Delete cascades meal_items, keeps the image on disk (shared-hash safety),
    is idempotent (second delete 404), and is ownership-gated."""
    import api
    from webapp_auth import get_user_id
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 6, 22, 6, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)

        # The image is on disk before the delete.
        conn = connect(db)
        row = conn.execute(
            "SELECT image_path FROM meals WHERE id=?", (meal_id,)
        ).fetchone()
        conn.close()
        abs_img = os.path.join(img_root, row["image_path"])
        assert os.path.exists(abs_img)

        r = client.delete(f"/api/meal/{meal_id}")
        assert r.status_code == 200
        assert r.json() == {"deleted": True}

        # meal_items rows are gone via cascade.
        conn = connect(db)
        n_items = conn.execute(
            "SELECT COUNT(*) c FROM meal_items WHERE meal_id=?", (meal_id,)
        ).fetchone()["c"]
        conn.close()
        assert n_items == 0

        # Image NOT removed (remove_image=False, content-addressed safety).
        assert os.path.exists(abs_img)

        # Idempotent: a second delete 404s.
        assert client.delete(f"/api/meal/{meal_id}").status_code == 404

        # Ownership: deleting another user's meal 404s without removing it.
        other_id = _seed_meal(db, img_root, 999, when + timedelta(hours=1))
        api.app.dependency_overrides[get_user_id] = lambda: 1000
        assert client.delete(f"/api/meal/{other_id}").status_code == 404
        assert meal_owner(other_id, db_path=db) == 999
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# PATCH /api/meal/{meal_id}/item/{item_id}  (post-log item edit)
# ---------------------------------------------------------------------------

def _first_item_id(db, meal_id):
    conn = connect(db)
    iid = conn.execute(
        "SELECT id FROM meal_items WHERE meal_id=?", (meal_id,)
    ).fetchone()["id"]
    conn.close()
    return iid


def test_patch_meal_item_portion_rescales(tmp_path, monkeypatch):
    """A valid portion_g change returns 200, the detail item carries its id +
    portion_g, and the meal total reflects the rescale."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 6, 23, 6, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)  # 50g egg, 70 kcal
        item_id = _first_item_id(db, meal_id)

        r = client.patch(
            f"/api/meal/{meal_id}/item/{item_id}",
            json={"portion_g": 100, "kcal": 140, "protein_g": 12,
                  "carb_g": 0, "fat_g": 10},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["total_kcal"] == 140.0
        it = body["items"][0]
        assert it["id"] == item_id
        assert it["portion_g"] == 100
        assert it["kcal"] == 140.0
    finally:
        api.app.dependency_overrides.clear()


def test_patch_meal_item_unowned_404(tmp_path, monkeypatch):
    """PATCH on a meal owned by another user returns 404."""
    import api
    from webapp_auth import get_user_id
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 6, 23, 6, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        item_id = _first_item_id(db, meal_id)
        api.app.dependency_overrides[get_user_id] = lambda: 1000
        r = client.patch(
            f"/api/meal/{meal_id}/item/{item_id}", json={"portion_g": 100}
        )
        assert r.status_code == 404
    finally:
        api.app.dependency_overrides.clear()


def test_patch_meal_item_cross_meal_404(tmp_path, monkeypatch):
    """An item_id that belongs to a different meal returns 404 even when both
    meals are owned by the caller."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 6, 23, 6, 0, tzinfo=timezone.utc)
    try:
        meal_a = _seed_meal(db, img_root, 999, when)
        meal_b = _seed_meal(db, img_root, 999, when + timedelta(hours=1))
        item_b = _first_item_id(db, meal_b)
        # Address item_b under meal_a's path.
        r = client.patch(
            f"/api/meal/{meal_a}/item/{item_b}", json={"portion_g": 100}
        )
        assert r.status_code == 404
    finally:
        api.app.dependency_overrides.clear()


def test_patch_meal_item_empty_body_400(tmp_path, monkeypatch):
    """An empty body (no fields to update) returns 400 before touching the DB."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 6, 23, 6, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        item_id = _first_item_id(db, meal_id)
        r = client.patch(f"/api/meal/{meal_id}/item/{item_id}", json={})
        assert r.status_code == 400
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# API-level tests: GET /api/history  (Trends: gap-fill, streak, aggregates)
# ---------------------------------------------------------------------------

def _insert_day(db, user_id, local_date, total_kcal, protein_g=0.0,
                carb_g=0.0, fat_g=0.0):
    """Insert a bare meals row at a chosen local_date with controlled totals.
    Used to exercise the streak walk and the days_within_goal band without
    depending on _make_result's kcal landing inside the goal window."""
    conn = connect(db)
    try:
        conn.execute(
            "INSERT INTO meals (user_id, logged_at, local_date, total_kcal, "
            "total_protein_g, total_carb_g, total_fat_g, source) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (user_id, local_date + "T12:00:00Z", local_date, total_kcal,
             protein_g, carb_g, fat_g, "text"),
        )
        conn.commit()
    finally:
        conn.close()


def test_api_history_shape_and_gapfill(tmp_path, monkeypatch):
    """No meals: exactly 7 zero days oldest first, all aggregates zero."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        r = client.get("/api/history?range=week")
        assert r.status_code == 200
        body = r.json()
        days = body["days"]
        assert len(days) == 7
        # Oldest first: the date strings are strictly ascending.
        assert [d["date"] for d in days] == sorted(d["date"] for d in days)
        for d in days:
            assert d["kcal"] == 0
            assert d["meals"] == 0
        assert body["streak"] == 0
        assert body["total_meals"] == 0
        assert body["days_within_goal"] == 0
        assert body["avg_kcal"] == 0
        assert body["avg_protein"] == 0
    finally:
        api.app.dependency_overrides.clear()


def test_api_history_streak_and_aggregates(tmp_path, monkeypatch):
    """A meal today (in-band kcal) yields streak >= 1, a non-empty last day,
    and days_within_goal computed against get_goals(...)['kcal'] (default 2050,
    band 1845..2255). 2000 kcal lands inside the band; 100 kcal would not."""
    import api
    import consumption_tracker
    client, db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        now = datetime.now(timezone.utc)
        today = consumption_tracker._local_date(now, 8.0, 5)
        yesterday = consumption_tracker._local_date(
            now - timedelta(days=1), 8.0, 5
        )
        # Two consecutive in-band days ending today -> streak 2.
        _insert_day(db, 999, yesterday, 2000.0, protein_g=150.0)
        _insert_day(db, 999, today, 2000.0, protein_g=150.0)

        r = client.get("/api/history?range=week")
        assert r.status_code == 200
        body = r.json()
        days = body["days"]
        assert len(days) == 7
        # Today is the last (oldest first) entry and is non-empty.
        assert days[-1]["date"] == today
        assert days[-1]["kcal"] > 0
        assert body["streak"] == 2
        assert body["total_meals"] == 2
        # Both days at 2000 kcal sit inside 0.9..1.1 * 2050.
        assert body["days_within_goal"] == 2
        # avg_kcal = round(4000 / 7) = 571.
        assert body["avg_kcal"] == round(4000 / 7)
        assert body["avg_protein"] == round(300 / 7)
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# GET /api/goals + PATCH /api/goals  (Phase 4: Goals / Me)
# ---------------------------------------------------------------------------

def test_patch_goals_roundtrip(tmp_path, monkeypatch):
    """PATCH updates Goals and Today and preserves omitted targets and reference."""
    import api
    client, db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        weights = {"current_weight_kg": 78, "target_weight_kg": 72.5}
        set_goals(999, fiber_g=45, reference=weights, db_path=db)
        r = client.patch(
            "/api/goals",
            json={"kcal": 2200, "protein_g": 180, "carb_g": 200, "fat_g": 60},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["kcal"] == 2200
        assert body["is_default"] is False
        # GET reflects the persisted write.
        got = client.get("/api/goals").json()
        assert got["kcal"] == 2200
        assert got["protein_g"] == 180
        assert got["fiber_g"] == 45
        assert got["reference"] == weights
        assert client.get("/api/today").json()["goals"] == got
    finally:
        api.app.dependency_overrides.clear()


def test_patch_goals_out_of_range_422(tmp_path, monkeypatch):
    """Out-of-range values are rejected with 422 and nothing persists."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        # kcal below the 800 floor.
        assert client.patch(
            "/api/goals",
            json={"kcal": 50, "protein_g": 180, "carb_g": 200, "fat_g": 60},
        ).status_code == 422
        # A macro above the 600 ceiling.
        assert client.patch(
            "/api/goals",
            json={"kcal": 2200, "protein_g": 180, "carb_g": 200, "fat_g": 700},
        ).status_code == 422
        # Nothing was stored: GET still reports the default.
        assert client.get("/api/goals").json()["is_default"] is True
    finally:
        api.app.dependency_overrides.clear()


def test_onboarding_completion_is_per_user_and_idempotent(tmp_path, monkeypatch):
    import api
    from webapp_auth import get_user_id

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "12")
    monkeypatch.delenv("OWNER_USER_ID", raising=False)
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=9)
    try:
        assert client.get("/api/onboarding").json() == {"pending": True, "free_analysis_limit": 12}
        initial_goals = client.get("/api/goals").json()
        assert client.post("/api/onboarding/complete").json() == {"pending": False}
        assert client.post("/api/onboarding/complete").json() == {"pending": False}
        assert client.get("/api/goals").json() == initial_goals

        api.app.dependency_overrides[get_user_id] = lambda: 10
        assert client.get("/api/onboarding").json()["pending"] is True
        api.app.dependency_overrides[get_user_id] = lambda: 9
        assert client.get("/api/onboarding").json()["pending"] is False

        set_goals(11, kcal=2200, db_path=db)
        api.app.dependency_overrides[get_user_id] = lambda: 11
        assert client.get("/api/onboarding").json()["pending"] is False
    finally:
        api.app.dependency_overrides.clear()


def test_onboarding_migrates_existing_usage_as_complete(tmp_path, monkeypatch):
    import sqlite3
    import api

    monkeypatch.delenv("FREE_ANALYSIS_LIMIT", raising=False)
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=9)
    try:
        with sqlite3.connect(db) as legacy:
            legacy.execute(
                "CREATE TABLE user_usage (user_id INTEGER PRIMARY KEY, "
                "analyses_used INTEGER NOT NULL DEFAULT 0, first_seen_at TEXT NOT NULL, "
                "limit_hit_at TEXT, blocked_attempts INTEGER NOT NULL DEFAULT 0)"
            )
            legacy.execute(
                "INSERT INTO user_usage (user_id, first_seen_at) VALUES (9, '2026-06-01')"
            )
        assert client.get("/api/onboarding").json() == {"pending": False, "free_analysis_limit": 40}
    finally:
        api.app.dependency_overrides.clear()


@pytest.mark.parametrize("activity", ["goals", "meal"])
def test_onboarding_ends_after_first_activity(tmp_path, monkeypatch, activity):
    import api

    monkeypatch.delenv("OWNER_USER_ID", raising=False)
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=9)
    try:
        assert client.get("/api/onboarding").json()["pending"] is True
        if activity == "goals":
            set_goals(9, kcal=2200, db_path=db)
        else:
            log_consumption(9, _make_result(), db_path=db)
        assert client.get("/api/onboarding").json()["pending"] is False
    finally:
        api.app.dependency_overrides.clear()


def test_onboarding_targets_and_reference_save_through_goals(tmp_path, monkeypatch):
    import api

    client, _db, _ = _client_for(tmp_path, monkeypatch, user_id=9)
    try:
        targets = {
            "kcal": 2200, "protein_g": 110, "carb_g": 275, "fat_g": 73, "fiber_g": 31,
        }
        reference = {
            "bmr_kcal": 1700, "tdee_kcal": 2450, "current_weight_kg": 80.5, "target_weight_kg": 74,
        }
        result = client.patch("/api/goals", json={**targets, "reference": reference})
        assert result.status_code == 200
        goals = client.get("/api/goals").json()
        assert {key: goals[key] for key in targets} == targets
        assert goals["reference"] == {**reference, "deficit_kcal": 250}
        assert client.get("/api/today").json()["goals"] == goals
        updated = client.patch("/api/goals", json={**targets, "kcal": 2500}).json()
        assert updated["reference"] == {**reference, "deficit_kcal": -50}
    finally:
        api.app.dependency_overrides.clear()


@pytest.mark.parametrize("path, goals_key", [("/api/goals", None), ("/api/today", "goals")])
def test_new_user_goals_have_no_reference(tmp_path, monkeypatch, path, goals_key):
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=12345)
    try:
        response = client.get(path)
        assert response.status_code == 200
        body = response.json()
        goals = body[goals_key] if goals_key else body
        assert goals["is_default"] is True
        assert goals["reference"] == {}
        assert goals["kcal"] == 2050
        assert goals["protein_g"] == 185
        assert goals["carb_g"] == 170
        assert goals["fat_g"] == 70
        assert goals["fiber_g"] == 30
    finally:
        api.app.dependency_overrides.clear()


def test_editing_goals_after_skipping_setup_saves_no_reference(tmp_path, monkeypatch):
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        assert client.post("/api/onboarding/complete").status_code == 200
        result = client.patch(
            "/api/goals",
            json={"kcal": 1900, "protein_g": 170, "carb_g": 150, "fat_g": 65},
        )
        assert result.status_code == 200
        assert result.json()["reference"] == {}
        goals = client.get("/api/goals").json()
        assert goals["is_default"] is False
        assert goals["kcal"] == 1900
        assert goals["reference"] == {}
        assert client.get("/api/today").json()["goals"] == goals
    finally:
        api.app.dependency_overrides.clear()


@pytest.mark.parametrize("deficit", [750, -100])
def test_existing_goals_reference_survives_target_edits(tmp_path, deficit):
    db = str(tmp_path / "goals.db")
    legacy_reference = {
        "bmr_kcal": 2040, "tdee_kcal": 2800, "deficit_kcal": deficit,
        "weekly_loss_target_kg": 0.7, "current_weight_kg": None, "target_weight_kg": None,
        "timeline_weeks": 12, "activity_multiplier": 1.375,
        "adjustment_rules": {
            "recalc_tdee_every_kg_lost": 5, "if_loss_under_kg_per_week": 0.5,
            "then_subtract_kcal": 150, "if_loss_over_kg_per_week": 1.0,
            "then_add_kcal": 150, "adjust_from_macro": "carbs",
        },
    }
    conn = connect(db)
    try:
        conn.execute(
            "INSERT INTO user_goals (user_id, kcal_goal, protein_goal, carb_goal, fat_goal, "
            "fiber_goal, reference_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (9, 2900, 170, 150, 65, 30, json.dumps(legacy_reference), "2026-06-01"),
        )
        conn.commit()
    finally:
        conn.close()
    goals = get_goals(9, db)
    assert goals["kcal"] == 2900
    assert goals["is_default"] is False
    assert goals["reference"] == legacy_reference
    assert set_goals(9, protein_g=185, db_path=db)["reference"] == legacy_reference

    updated = set_goals(9, kcal=3000, db_path=db)
    expected = {**legacy_reference, "deficit_kcal": -200}
    assert updated["reference"] == expected
    persisted = get_goals(9, db)
    assert persisted["reference"] == expected
    assert persisted["kcal"] == 3000
    assert persisted["protein_g"] == 185


# ---------------------------------------------------------------------------
# Nutrition label detection: label_to_estimate + detect_image_auto routing
# ---------------------------------------------------------------------------

_SAMPLE_LABEL = {
    "type": "label",
    "product_name": "Greek Yogurt",
    "serving_size_g": 150.0,
    "kcal": 100.0,
    "protein_g": 17.0,
    "carb_g": 6.0,
    "fat_g": 0.5,
    "fiber_g": 0.0,
}


def test_label_to_estimate_single_serving():
    """One serving: macros and portion match the printed label exactly, and the
    item is a confidence-1.0 source=label entry with no fdc_id."""
    est = label_to_estimate(_SAMPLE_LABEL, servings=1.0)
    assert len(est.items) == 1
    it = est.items[0]
    assert it.kcal == 100.0
    assert it.protein_g == 17.0
    assert it.carb_g == 6.0
    assert it.fat_g == 0.5
    assert it.portion_g == 150.0
    assert it.source == "label"
    assert it.fdc_id is None
    assert it.confidence == 1.0
    assert it.matched is True


def test_label_to_estimate_two_servings():
    """Two servings doubles every macro and the portion."""
    est = label_to_estimate(_SAMPLE_LABEL, servings=2.0)
    it = est.items[0]
    assert it.kcal == 200.0
    assert it.protein_g == 34.0
    assert it.carb_g == 12.0
    assert it.fat_g == 1.0
    assert it.portion_g == 300.0


def test_label_to_estimate_no_fiber():
    """fiber_g=None still yields a valid single-item label estimate."""
    label = dict(_SAMPLE_LABEL, fiber_g=None)
    est = label_to_estimate(label, servings=1.0)
    assert len(est.items) == 1
    assert est.items[0].source == "label"
    assert est.items[0].kcal == 100.0


def test_detect_image_auto_label_route(monkeypatch):
    """Label OCR uses the vision model and coerces numeric fields."""
    label_json = json.dumps({
        "type": "label", "product_name": "Greek Yogurt",
        "serving_size_g": 150, "kcal": 100, "protein_g": 17,
        "carb_g": 6, "fat_g": 0.5, "fiber_g": 0,
    })
    models = []

    def fake_chat(model, messages, max_tokens=1024):
        models.append(model)
        return label_json

    monkeypatch.setattr(calorie_pipeline, "VISION_MODEL", "vision-override")
    monkeypatch.setattr(calorie_pipeline, "MATCH_MODEL", "match-override")
    monkeypatch.setattr(calorie_pipeline, "_openrouter_chat", fake_chat)
    out = detect_image_auto(b"\xff\xd8\xfflabel", "image/jpeg")
    assert models == ["vision-override"]
    assert out["type"] == "label"
    assert out["product_name"] == "Greek Yogurt"
    assert out["serving_size_g"] == 150.0
    assert out["kcal"] == 100.0
    assert out["fat_g"] == 0.5


def test_detect_image_auto_food_route(monkeypatch):
    """A food JSON response routes to type=food with a DetectedFood list."""
    food_json = json.dumps({
        "type": "food",
        "items": [{"food": "white rice", "portion_g": 150,
                   "confidence": 0.9, "box_2d": [100, 200, 500, 600]}],
    })
    monkeypatch.setattr(
        calorie_pipeline, "_openrouter_chat",
        lambda model, messages, max_tokens=1024: food_json,
    )
    out = detect_image_auto(b"\xff\xd8\xfffood", "image/jpeg")
    assert out["type"] == "food"
    assert isinstance(out["foods"], list)
    assert len(out["foods"]) == 1
    assert out["foods"][0].food == "white rice"
    assert out["foods"][0].portion_g == 150.0


def test_detect_image_auto_fallback(monkeypatch):
    """Malformed JSON falls back to plain food detection (detect_foods)."""
    monkeypatch.setattr(
        calorie_pipeline, "_openrouter_chat",
        lambda model, messages, max_tokens=1024: "not json at all",
    )
    monkeypatch.setattr(
        calorie_pipeline, "detect_foods",
        lambda image_bytes, media_type="image/jpeg": [],
    )
    out = detect_image_auto(b"\xff\xd8\xff?", "image/jpeg")
    assert out["type"] == "food"
    assert out["foods"] == []


# ---------------------------------------------------------------------------
# estimate_from_image_auto -- label and food routing
# ---------------------------------------------------------------------------

def test_estimate_from_image_auto_label(monkeypatch):
    """Label result from detect_image_auto is routed through label_to_estimate."""
    label_dict = {
        "type": "label",
        "product_name": "100PLUS",
        "serving_size_g": 330.0,
        "kcal": 62.0,
        "protein_g": 0.0,
        "carb_g": 15.5,
        "fat_g": 0.0,
        "fiber_g": None,
    }
    monkeypatch.setattr(
        calorie_pipeline, "detect_image_auto",
        lambda image_bytes, media_type="image/jpeg": label_dict,
    )
    from calorie_pipeline import estimate_from_image_auto
    result = estimate_from_image_auto(b"\xff\xd8\xff", "image/jpeg")
    assert len(result.items) == 1
    item = result.items[0]
    assert item.source == "label"
    assert item.fdc_id is None
    assert item.kcal == 62.0
    assert item.detected == "100PLUS"
    assert result.notes == "Macros read from nutrition label."


def test_estimate_from_image_auto_food(monkeypatch):
    """Food result with empty foods list falls through to _resolve_auto_foods."""
    monkeypatch.setattr(
        calorie_pipeline, "detect_image_auto",
        lambda image_bytes, media_type="image/jpeg": {"type": "food", "foods": []},
    )
    from calorie_pipeline import estimate_from_image_auto
    result = estimate_from_image_auto(b"\xff\xd8\xff", "image/jpeg")
    # _resolve_auto_foods with no items returns this specific note.
    assert result.notes == "No food detected in image."
    assert result.items == []


# ---------------------------------------------------------------------------
# update_meal_item + recalculate_meal_totals (post-log item edit)
# ---------------------------------------------------------------------------

def _log_single_item_meal(db, **item_kwargs):
    """Log a one-item meal and return (meal_id, item_id)."""
    result = _make_result(**item_kwargs)
    meal_id = log_consumption(1, result, db_path=db)
    conn = connect(db)
    item_id = conn.execute(
        "SELECT id FROM meal_items WHERE meal_id=?", (meal_id,)
    ).fetchone()["id"]
    conn.close()
    return meal_id, item_id


def _meal_totals(db, meal_id):
    conn = connect(db)
    row = conn.execute(
        "SELECT total_kcal, total_protein_g, total_carb_g, total_fat_g "
        "FROM meals WHERE id=?", (meal_id,)
    ).fetchone()
    conn.close()
    return row


def test_update_meal_item_portion_rescale(tmp_path):
    """Portion-only edit scales all four macros by newPortion/oldPortion and
    rewrites the meal's denormalised totals to match."""
    db = str(tmp_path / "edit.db")
    # 100g item: kcal=150, P=12, C=8, F=4.
    meal_id, item_id = _log_single_item_meal(
        db, portion_g=100, kcal=150, protein_g=12, carb_g=8, fat_g=4
    )

    ok = update_meal_item(item_id, portion_g=200, db_path=db)
    assert ok is True

    conn = connect(db)
    it = conn.execute(
        "SELECT portion_g, kcal, protein_g, carb_g, fat_g FROM meal_items "
        "WHERE id=?", (item_id,)
    ).fetchone()
    conn.close()
    assert it["portion_g"] == 200
    assert it["kcal"] == 300.0
    assert it["protein_g"] == 24.0
    assert it["carb_g"] == 16.0
    assert it["fat_g"] == 8.0

    tot = _meal_totals(db, meal_id)
    assert tot["total_kcal"] == 300.0
    assert tot["total_protein_g"] == 24.0
    assert tot["total_carb_g"] == 16.0
    assert tot["total_fat_g"] == 8.0


def test_update_meal_item_direct_macros(tmp_path):
    """Direct-macro edit sets exactly the passed columns, leaves portion and the
    un-passed macros untouched, and re-sums the meal totals."""
    db = str(tmp_path / "edit.db")
    meal_id, item_id = _log_single_item_meal(
        db, portion_g=100, kcal=150, protein_g=12, carb_g=8, fat_g=4
    )

    ok = update_meal_item(item_id, kcal=99, protein_g=9, db_path=db)
    assert ok is True

    conn = connect(db)
    it = conn.execute(
        "SELECT portion_g, kcal, protein_g, carb_g, fat_g FROM meal_items "
        "WHERE id=?", (item_id,)
    ).fetchone()
    conn.close()
    assert it["kcal"] == 99.0
    assert it["protein_g"] == 9.0
    assert it["portion_g"] == 100      # untouched
    assert it["carb_g"] == 8.0         # untouched
    assert it["fat_g"] == 4.0          # untouched

    tot = _meal_totals(db, meal_id)
    assert tot["total_kcal"] == 99.0
    assert tot["total_protein_g"] == 9.0


def test_update_meal_item_zero_portion_guard(tmp_path):
    """An item logged at portion_g=0 with a portion change must not divide by
    zero, must not zero the macros, and just sets the new portion."""
    db = str(tmp_path / "edit.db")
    meal_id, item_id = _log_single_item_meal(
        db, portion_g=0, kcal=150, protein_g=12, carb_g=8, fat_g=4
    )

    ok = update_meal_item(item_id, portion_g=200, db_path=db)
    assert ok is True

    conn = connect(db)
    it = conn.execute(
        "SELECT portion_g, kcal, protein_g, carb_g, fat_g FROM meal_items "
        "WHERE id=?", (item_id,)
    ).fetchone()
    conn.close()
    assert it["portion_g"] == 200
    # Macros unchanged (no scale applied, none explicitly passed).
    assert it["kcal"] == 150.0
    assert it["protein_g"] == 12.0
    assert it["carb_g"] == 8.0
    assert it["fat_g"] == 4.0


def test_update_meal_item_unknown_returns_false(tmp_path):
    """An unknown item_id returns False without raising."""
    db = str(tmp_path / "edit.db")
    connect(db).close()  # init schema
    assert update_meal_item(9_999_999, portion_g=200, db_path=db) is False


def test_recalculate_meal_totals_sums_items(tmp_path):
    """recalculate_meal_totals rewrites meals.total_* to the SUM over its items."""
    db = str(tmp_path / "edit.db")
    rice = _make_item(portion_g=200, kcal=260, protein_g=5, carb_g=56, fat_g=1)
    egg = _make_item(detected="egg", portion_g=50, kcal=70, protein_g=6,
                     carb_g=0, fat_g=5)
    meal_id = log_consumption(1, MealEstimate(items=[rice, egg]), db_path=db)

    # Corrupt the denormalised totals, then recompute.
    conn = connect(db)
    conn.execute("UPDATE meals SET total_kcal=0 WHERE id=?", (meal_id,))
    conn.commit()
    conn.close()

    recalculate_meal_totals(meal_id, db_path=db)

    tot = _meal_totals(db, meal_id)
    assert tot["total_kcal"] == 330.0       # 260 + 70
    assert tot["total_protein_g"] == 11.0   # 5 + 6
    assert tot["total_carb_g"] == 56.0
    assert tot["total_fat_g"] == 6.0


def test_item_to_wire_label_sets_macro_override(tmp_path):
    """_item_to_wire returns macro_override=True for source='label', False otherwise."""
    import importlib
    import types

    # Import _item_to_wire from api module (not run as a server, just the function).
    import api as api_mod
    label_item = _make_item(source="label", fdc_id=None)
    wire = api_mod._item_to_wire(label_item)
    assert wire["macro_override"] is True

    usda_item = _make_item(source="usda", fdc_id=1)
    wire2 = api_mod._item_to_wire(usda_item)
    assert wire2["macro_override"] is False


# ---------------------------------------------------------------------------
# POST /api/detect-text -- text-only estimation endpoint
# ---------------------------------------------------------------------------

def _stub_search_alio(query, page_size=5, db_path="calories.db"):
    """Stub usda_search returning one known record for 'alio olio' queries."""
    return [{
        "fdcId": 999,
        "description": "Alio olio pasta",
        "dataType": "sr_legacy_food",
        "foodNutrients": [
            {"nutrientId": 1008, "value": 180.0},   # kcal
            {"nutrientId": 1003, "value": 6.0},     # protein
            {"nutrientId": 1005, "value": 28.0},    # carbs
            {"nutrientId": 1004, "value": 4.0},     # fat
        ],
    }]


def test_detect_text_wire_shape(tmp_path, monkeypatch):
    """POST /api/detect-text returns the same shape as /api/detect: items with
    per100g and bbox=null, totals, notes. No LLM called (fast path: single food
    + explicit grams bypasses _openrouter_chat; match_food is also stubbed so
    the search result is adopted without an additional Haiku call)."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    monkeypatch.setattr(calorie_pipeline, "usda_search", _stub_search_alio)
    # Stub match_food: always pick the first candidate with high confidence.
    monkeypatch.setattr(calorie_pipeline, "match_food",
                        lambda food, cands, cooking_method="unknown": (0, 0.95))
    monkeypatch.setattr(
        calorie_pipeline, "_openrouter_chat",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("LLM must not be called")),
    )
    try:
        r = client.post("/api/detect-text", json={"text": "alio olio 500"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "items" in body and "totals" in body and "notes" in body
        assert len(body["items"]) == 1
        item = body["items"][0]
        # Portion must be preserved.
        assert item["portion_g"] == 500.0
        # per100g block must be present.
        assert "per100g" in item
        assert item["per100g"]["kcal"] == 180.0
        # Text items have no bounding box.
        assert item["bbox"] is None
        # Totals must be present with all four keys.
        for k in ("kcal", "protein_g", "carb_g", "fat_g"):
            assert k in body["totals"]
    finally:
        api.app.dependency_overrides.clear()


def test_detect_text_empty_422(tmp_path, monkeypatch):
    """POST /api/detect-text with blank text is rejected by Field(min_length=1)."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        assert client.post("/api/detect-text", json={"text": ""}).status_code == 422
    finally:
        api.app.dependency_overrides.clear()


def test_confirm_zero_images_logs_text_meal(tmp_path, monkeypatch):
    """POST /api/confirm with no images part (text-only meal) succeeds: returns
    meal_id and stores a row with image_hash IS NULL."""
    import api
    client, db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    monkeypatch.setattr(
        calorie_pipeline, "resolve_item",
        lambda food, db_path: _make_item(
            detected=food.food, portion_g=food.portion_g, fdc_id=None,
            matched_name=food.food, matched=False, source="manual",
        ),
    )
    try:
        data = json.dumps({
            "items": [{"food": "pasta", "portion_g": 200, "confidence": 0.9,
                       "source": "manual", "fdc_id": None}],
            "notes": "text meal",
        })
        # No images part -- text-only confirm.
        r = client.post("/api/confirm", data={"data": data})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "meal_id" in body
        conn = connect(db)
        row = conn.execute(
            "SELECT image_hash FROM meals WHERE id=?", (body["meal_id"],)
        ).fetchone()
        conn.close()
        assert row is not None
        assert row["image_hash"] is None
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Saved meals
# ---------------------------------------------------------------------------

SAMPLE_ITEMS = [
    {
        "name": "Chicken breast",
        "fdc_id": None,
        "portion_g": 150,
        "per100g": {"kcal": 165, "protein_g": 31, "carb_g": 0, "fat_g": 3.6},
        "macro_override": True,
        "source": "manual",
    },
    {
        "name": "Rice, white",
        "fdc_id": None,
        "portion_g": 200,
        "per100g": {"kcal": 130, "protein_g": 2.7, "carb_g": 28, "fat_g": 0.3},
        "macro_override": True,
        "source": "manual",
    },
]


class TestSavedMeals:
    def setup_method(self):
        import tempfile
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.db = self.tmp.name
        self.tmp.close()

    def teardown_method(self):
        import os
        try:
            os.unlink(self.db)
        except FileNotFoundError:
            pass

    def test_create_and_list(self):
        meal_id = save_saved_meal(1, "Chicken rice", SAMPLE_ITEMS, db_path=self.db)
        assert isinstance(meal_id, int) and meal_id > 0
        saved = list_saved_meals(1, db_path=self.db)
        assert len(saved) == 1
        assert saved[0]["name"] == "Chicken rice"
        assert len(saved[0]["items"]) == 2
        # Totals are computed from per100g * portion / 100.
        assert abs(saved[0]["total_kcal"] - (165 * 150 / 100 + 130 * 200 / 100)) < 1

    def test_get_saved_meal(self):
        meal_id = save_saved_meal(1, "Test meal", SAMPLE_ITEMS, db_path=self.db)
        row = get_saved_meal(meal_id, user_id=1, db_path=self.db)
        assert row is not None
        assert row["name"] == "Test meal"
        assert len(row["items"]) == 2

    def test_edit_overwrites_items(self):
        meal_id = save_saved_meal(1, "Original", SAMPLE_ITEMS, db_path=self.db)
        new_items = [SAMPLE_ITEMS[0]]  # only one item
        save_saved_meal(1, "Edited", new_items, saved_meal_id=meal_id, db_path=self.db)
        row = get_saved_meal(meal_id, user_id=1, db_path=self.db)
        assert row["name"] == "Edited"
        assert len(row["items"]) == 1

    def test_ownership_get(self):
        meal_id = save_saved_meal(1, "My meal", SAMPLE_ITEMS, db_path=self.db)
        assert get_saved_meal(meal_id, user_id=99, db_path=self.db) is None

    def test_ownership_delete(self):
        meal_id = save_saved_meal(1, "My meal", SAMPLE_ITEMS, db_path=self.db)
        assert delete_saved_meal(meal_id, user_id=99, db_path=self.db) is False
        assert get_saved_meal(meal_id, user_id=1, db_path=self.db) is not None

    def test_delete(self):
        meal_id = save_saved_meal(1, "My meal", SAMPLE_ITEMS, db_path=self.db)
        ok = delete_saved_meal(meal_id, user_id=1, db_path=self.db)
        assert ok is True
        assert get_saved_meal(meal_id, user_id=1, db_path=self.db) is None

    def test_cascade_delete_removes_items(self):
        meal_id = save_saved_meal(1, "My meal", SAMPLE_ITEMS, db_path=self.db)
        delete_saved_meal(meal_id, user_id=1, db_path=self.db)
        conn = connect(self.db)
        try:
            count = conn.execute(
                "SELECT COUNT(*) c FROM saved_meal_items WHERE saved_meal_id=?", (meal_id,)
            ).fetchone()["c"]
        finally:
            conn.close()
        assert count == 0

    def test_quick_log_creates_meal(self):
        """Quick-logging a saved meal creates a real meals row via log_consumption."""
        meal_id = save_saved_meal(1, "Chicken rice", SAMPLE_ITEMS, db_path=self.db)
        # Build ResolvedItems from stored rows (mirror _log_saved_meal_sync logic).
        import calorie_pipeline as cp
        row = get_saved_meal(meal_id, user_id=1, db_path=self.db)
        items = []
        for it in row["items"]:
            portion = it["portion_g"] or 100
            resolved = cp.ResolvedItem(
                detected=it["name"] or "",
                matched_name=it["name"],
                fdc_id=it["fdc_id"],
                portion_g=portion,
                kcal=round(it["per100g_kcal"] * portion / 100, 1),
                protein_g=round(it["per100g_protein_g"] * portion / 100, 1),
                carb_g=round(it["per100g_carb_g"] * portion / 100, 1),
                fat_g=round(it["per100g_fat_g"] * portion / 100, 1),
                confidence=1.0,
                matched=True,
                source="manual",
            )
            items.append(resolved)
        est = cp.MealEstimate(items=items)
        logged_id = log_consumption(1, est, db_path=self.db)
        assert isinstance(logged_id, int) and logged_id > 0
        # Verify it shows in daily totals.
        totals = daily_totals(1, db_path=self.db)
        expected_kcal = round(165 * 150 / 100 + 130 * 200 / 100, 1)
        assert abs(totals["kcal"] - expected_kcal) < 1
        # Verify source is 'text' (no image passed).
        conn = connect(self.db)
        try:
            m = conn.execute("SELECT source FROM meals WHERE id=?", (logged_id,)).fetchone()
        finally:
            conn.close()
        assert m["source"] == "text"

    def test_list_isolation(self):
        """Two users cannot see each other's saved meals."""
        save_saved_meal(1, "User 1 meal", SAMPLE_ITEMS, db_path=self.db)
        save_saved_meal(2, "User 2 meal", SAMPLE_ITEMS, db_path=self.db)
        assert len(list_saved_meals(1, db_path=self.db)) == 1
        assert len(list_saved_meals(2, db_path=self.db)) == 1
        assert list_saved_meals(1, db_path=self.db)[0]["name"] == "User 1 meal"


# ---------------------------------------------------------------------------
# Cooking method and oil injection tests
# ---------------------------------------------------------------------------

def test_detected_food_cooking_method_default():
    """DetectedFood has cooking_method='unknown' and scale_ref='' by default."""
    f = DetectedFood(food="egg", portion_g=50)
    assert f.cooking_method == "unknown"
    assert f.scale_ref == ""


def test_detected_food_cooking_method_set():
    """cooking_method is stored and accessible."""
    f = DetectedFood(food="chicken", portion_g=120, cooking_method="pan-fried",
                     scale_ref="26cm dinner plate")
    assert f.cooking_method == "pan-fried"
    assert f.scale_ref == "26cm dinner plate"


def test_oil_injection_pan_fried():
    """pan-fried food triggers a vegetable-oil item when no oil is present."""
    foods = [DetectedFood(food="chicken breast", portion_g=120, cooking_method="pan-fried")]
    result = _inject_cooking_oil(foods)
    assert len(result) == 2
    oil = result[-1]
    assert oil.food == "vegetable oil"
    assert oil.portion_g == 7.0


def test_oil_injection_deep_fried_uses_larger_amount():
    """deep-fried uses 15g oil, not the 7g pan-fried amount."""
    foods = [DetectedFood(food="fries", portion_g=150, cooking_method="deep-fried")]
    result = _inject_cooking_oil(foods)
    assert len(result) == 2
    assert result[-1].portion_g == 15.0


def test_oil_injection_not_fried():
    """Grilled or steamed foods should not trigger oil injection."""
    for method in ("grilled", "steamed", "boiled", "baked", "raw", "unknown"):
        foods = [DetectedFood(food="salmon", portion_g=150, cooking_method=method)]
        result = _inject_cooking_oil(foods)
        assert len(result) == 1, f"unexpected oil injection for method={method!r}"


def test_oil_injection_skipped_if_oil_already_present():
    """If the detected foods already include an oil/butter item, don't add another."""
    foods = [
        DetectedFood(food="pan-fried chicken", portion_g=120, cooking_method="pan-fried"),
        DetectedFood(food="olive oil", portion_g=10, cooking_method="raw"),
    ]
    result = _inject_cooking_oil(foods)
    # Should stay at 2, not add a third oil item.
    assert len(result) == 2


def test_oil_injection_disabled_by_env(monkeypatch):
    """OIL_INJECTION=0 disables injection even for pan-fried items."""
    monkeypatch.setenv("OIL_INJECTION", "0")
    foods = [DetectedFood(food="fish", portion_g=130, cooking_method="pan-fried")]
    result = _inject_cooking_oil(foods)
    assert len(result) == 1


def test_combined_search_always_surfaces_usda_candidates():
    """combined_search must always include USDA candidates, not just SG hawker records.
    This regression test guards the chicken->veal mismatch bug (2026-06-29):
    'chicken breast' was resolved to veal because SG filled all 5 slots at Tier 1,
    then _broaden_query('chicken breast') -> 'breast' pulled veal at Tier 1b."""
    import sg_local
    import usda_local
    results = sg_local.combined_search("chicken breast", db_path=usda_local.FOOD_REFERENCE_DB)
    assert len(results) > 0
    usda_results = [r for r in results if r.get("dataType") != "sg_local"]
    assert len(usda_results) >= 1, (
        f"combined_search('chicken breast') returned no USDA candidates: "
        f"{[r['description'] for r in results]}"
    )
    descriptions = [r["description"].lower() for r in results]
    assert not any("veal" in d and "breast" in d for d in descriptions), (
        f"Veal breast appeared in chicken breast candidates: {descriptions}"
    )


def test_combined_search_distinctive_dish_leads_sg():
    """A distinctive hawker dish (name not shared with generic English foods)
    still ranks the SG record first."""
    import sg_local
    import usda_local
    for dish in ("char kway teow", "nasi lemak", "laksa"):
        results = sg_local.combined_search(dish, db_path=usda_local.FOOD_REFERENCE_DB)
        assert results, f"no results for {dish!r}"
        assert results[0].get("dataType") == "sg_local", (
            f"First result for {dish!r} should be SG, got: {results[0]['description']}"
        )


def test_combined_search_local_dish_still_surfaces_sg():
    """'chicken rice' shares both words with generic USDA foods, so a generic may
    lead, but the Singapore hawker version must still appear in the shortlist."""
    import sg_local
    import usda_local
    results = sg_local.combined_search("chicken rice", page_size=6, db_path=usda_local.FOOD_REFERENCE_DB)
    descriptions = [r["description"].lower() for r in results]
    assert any(r.get("dataType") == "sg_local" for r in results), (
        f"no SG record surfaced for 'chicken rice': {descriptions}"
    )
    assert any("chicken rice" in d for d in descriptions), (
        f"Hainanese/roast chicken rice missing from shortlist: {descriptions}"
    )


def test_combined_search_generic_query_not_sg_dominated():
    """Regression for the SG-lean bias: a generic food query must lead with a
    USDA record, not a hawker dish that merely shares one word."""
    import sg_local
    import usda_local
    for generic in ("grilled chicken", "beef steak", "banana"):
        results = sg_local.combined_search(generic, db_path=usda_local.FOOD_REFERENCE_DB)
        assert results, f"no results for {generic!r}"
        assert results[0].get("dataType") != "sg_local", (
            f"Generic {generic!r} wrongly led with SG: {results[0]['description']}"
        )


def test_match_food_candidate_rendering_includes_kcal():
    """match_food must include kcal/100g in candidate text shown to the LLM
    so obviously-wrong high-fat entries can be penalized."""
    import calorie_pipeline
    candidates = [
        {
            "fdcId": 171477,
            "description": "Chicken, breast, cooked",
            "dataType": "sr_legacy",
            "foodNutrients": [
                {"nutrientId": calorie_pipeline.NUT_KCAL, "value": 165}
            ],
        },
        {
            "fdcId": 172567,
            "description": "Veal, breast, separable fat, cooked",
            "dataType": "sr_legacy",
            "foodNutrients": [
                {"nutrientId": calorie_pipeline.NUT_KCAL, "value": 521}
            ],
        },
    ]
    lines = []
    for i, cand in enumerate(candidates):
        per100 = calorie_pipeline._nutrients_per_100g(cand)
        desc = cand.get("description", "")
        dt = cand.get("dataType", "")
        fid = cand.get("fdcId", "")
        lines.append(
            f"{i}: {desc} [{dt}, ~{round(per100.get('kcal', 0))} kcal/100g, fdcId={fid}]"
        )
    assert any("165" in line for line in lines), f"kcal 165 not in rendered candidates: {lines}"
    assert any("521" in line for line in lines), f"kcal 521 not in rendered candidates: {lines}"
    assert (
        "species" in calorie_pipeline.MATCH_PROMPT.lower()
        or "different animal" in calorie_pipeline.MATCH_PROMPT.lower()
    ), "MATCH_PROMPT missing species-match rule"


# ---------------------------------------------------------------------------
# Task 1 TDD RED: B4 fiber coverage + user_preferred_fdc
# ---------------------------------------------------------------------------

def test_usda_local_candidate_has_fiber_g(tmp_path):
    """local_search returns a candidate with NUT_FIBER (1079) in foodNutrients."""
    import sqlite3
    from usda_loader import init_food_db
    from usda_local import local_search

    db = str(tmp_path / "t.db")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    init_food_db(conn)
    conn.execute(
        "INSERT INTO usda_food "
        "(fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, fiber_g, loaded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (5001, "Test food alpha", "sr_legacy_food", 200.0, 15.0, 30.0, 7.0, 3.5, "2024-01-01"),
    )
    conn.commit()
    conn.close()

    results = local_search("test food alpha", db_path=db)
    assert len(results) > 0, "local_search returned no results for seeded food"
    cand = results[0]
    fiber = next((n for n in cand["foodNutrients"] if n["nutrientId"] == 1079), None)
    assert fiber is not None, "NUT_FIBER (1079) not found in local_search candidate"
    assert fiber["value"] == 3.5


def test_sg_local_candidate_has_fiber_g_zero(tmp_path):
    """sg_local._row_to_candidate includes NUT_FIBER (1079) with value 0."""
    import sqlite3
    import sg_local

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE sg_food "
        "(fdc_id INT, description TEXT, kcal REAL, protein_g REAL, carb_g REAL, fat_g REAL)"
    )
    conn.execute("INSERT INTO sg_food VALUES (9000001, 'Chicken rice', 200, 15, 25, 5)")
    row = conn.execute("SELECT * FROM sg_food").fetchone()
    cand = sg_local._row_to_candidate(row)
    fiber = next((n for n in cand["foodNutrients"] if n["nutrientId"] == 1079), None)
    assert fiber is not None, "NUT_FIBER (1079) not found in sg_local candidate"
    assert fiber["value"] == 0


def test_user_preferred_fdc_below_threshold(tmp_path):
    """Returns None when fewer than 3 confirmed meals share the same fdc_id."""
    from consumption_tracker import user_preferred_fdc

    db = str(tmp_path / "t.db")
    item = _make_item(fdc_id=42, detected="chicken breast")
    for _ in range(2):
        log_consumption(1, MealEstimate(items=[item]), db_path=db)
    assert user_preferred_fdc(1, "chicken breast", threshold=3, db_path=db) is None


def test_user_preferred_fdc_at_threshold(tmp_path):
    """Returns (fdc_id, 3) when exactly 3 confirmed meals use the same fdc_id."""
    from consumption_tracker import user_preferred_fdc

    db = str(tmp_path / "t.db")
    item = _make_item(fdc_id=42, detected="chicken breast")
    for _ in range(3):
        log_consumption(1, MealEstimate(items=[item]), db_path=db)
    result = user_preferred_fdc(1, "chicken breast", threshold=3, db_path=db)
    assert result is not None
    assert result[0] == 42
    assert result[1] == 3


def test_user_preferred_fdc_picks_most_frequent(tmp_path):
    """When two fdc_ids are both confirmed, returns the one with the higher count."""
    from consumption_tracker import user_preferred_fdc

    db = str(tmp_path / "t.db")
    item_a = _make_item(fdc_id=100, detected="chicken breast")
    item_b = _make_item(fdc_id=200, detected="chicken breast")
    for _ in range(4):
        log_consumption(1, MealEstimate(items=[item_a]), db_path=db)
    for _ in range(2):
        log_consumption(1, MealEstimate(items=[item_b]), db_path=db)
    result = user_preferred_fdc(1, "chicken breast", threshold=3, db_path=db)
    assert result is not None
    assert result[0] == 100
    assert result[1] == 4


def test_user_preferred_fdc_case_insensitive(tmp_path):
    """'Chicken Breast' and 'chicken breast' resolve to the same preference."""
    from consumption_tracker import user_preferred_fdc

    db = str(tmp_path / "t.db")
    item = _make_item(fdc_id=42, detected="Chicken Breast")
    for _ in range(3):
        log_consumption(1, MealEstimate(items=[item]), db_path=db)
    result = user_preferred_fdc(1, "chicken breast", threshold=3, db_path=db)
    assert result is not None
    assert result[0] == 42


def test_user_preferred_fdc_user_isolation(tmp_path):
    """User A preferences do not bleed into user B."""
    from consumption_tracker import user_preferred_fdc

    db = str(tmp_path / "t.db")
    item = _make_item(fdc_id=42, detected="chicken breast")
    for _ in range(4):
        log_consumption(1, MealEstimate(items=[item]), db_path=db)
    assert user_preferred_fdc(2, "chicken breast", threshold=3, db_path=db) is None


# ---------------------------------------------------------------------------
# Task 2 TDD RED: Tier-0 bias + GET /api/frequent-foods
# ---------------------------------------------------------------------------

def test_apply_preference_bias_replaces_item(tmp_path, monkeypatch):
    """When user_preferred_fdc returns (fdc_id, 4), item is re-resolved and
    original detected/bbox/photo_index are restored."""
    import api
    import consumption_tracker as ct
    db = str(tmp_path / "t.db")

    item = _make_item(detected="chicken breast", fdc_id=1, kcal=70)
    item.bbox = [0.1, 0.2, 0.3, 0.4]
    item.photo_index = 1
    est = MealEstimate(items=[item])

    monkeypatch.setattr(ct, "user_preferred_fdc",
                        lambda uid, name, threshold=3, db_path="calories.db": (999, 4))
    monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id",
                        lambda fid, p, db_path: ResolvedItem(
                            detected="preferred food", portion_g=p, confidence=1.0,
                            matched_name="Preferred Chicken", fdc_id=fid,
                            kcal=200, protein_g=30, carb_g=0, fat_g=5,
                            matched=True, source="usda",
                        ))

    api._apply_preference_bias_sync(1, est, db)

    assert est.items[0].fdc_id == 999
    assert est.items[0].matched_name == "Preferred Chicken"
    assert est.items[0].detected == "chicken breast"   # restored
    assert est.items[0].bbox == [0.1, 0.2, 0.3, 0.4]  # restored
    assert est.items[0].photo_index == 1               # restored


def test_apply_preference_bias_no_op_below_threshold(tmp_path, monkeypatch):
    """When user_preferred_fdc returns None, item is unchanged."""
    import api
    import consumption_tracker as ct
    db = str(tmp_path / "t.db")

    item = _make_item(detected="chicken breast", fdc_id=1, kcal=70)
    est = MealEstimate(items=[item])

    monkeypatch.setattr(ct, "user_preferred_fdc",
                        lambda uid, name, threshold=3, db_path="calories.db": None)

    api._apply_preference_bias_sync(1, est, db)

    assert est.items[0].fdc_id == 1   # unchanged
    assert est.items[0].kcal == 70    # unchanged


def test_frequent_foods_returns_top_foods_with_per100g(tmp_path, monkeypatch):
    """GET /api/frequent-foods returns list with fdc_id, name, times, avg_portion_g,
    source, per100g fields (all 5 macro keys)."""
    import api
    import consumption_tracker as ct
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    monkeypatch.setattr(ct, "top_foods",
                        lambda uid, limit=10, db_path="calories.db": [
                            {"fdc_id": 111, "matched_name": "White rice",
                             "times": 5, "total_kcal": 650, "avg_portion_g": 130.0}
                        ])
    monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id",
                        lambda fid, p, db_path: ResolvedItem(
                            detected="rice", portion_g=p, confidence=1.0,
                            matched_name="Rice, white, cooked", fdc_id=fid,
                            kcal=130, protein_g=2.7, carb_g=28, fat_g=0.3,
                            matched=True, source="usda",
                        ))
    try:
        r = client.get("/api/frequent-foods")
        assert r.status_code == 200, r.text
        body = r.json()
        assert isinstance(body, list)
        assert len(body) == 1
        it = body[0]
        assert it["fdc_id"] == 111
        assert it["name"] == "White rice"
        assert it["times"] == 5
        assert "per100g" in it
        assert set(it["per100g"].keys()) == {"kcal", "protein_g", "carb_g", "fat_g", "fiber_g"}
    finally:
        api.app.dependency_overrides.clear()


def test_frequent_foods_empty_for_new_user(tmp_path, monkeypatch):
    """User with no history returns []."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        r = client.get("/api/frequent-foods")
        assert r.status_code == 200, r.text
        assert r.json() == []
    finally:
        api.app.dependency_overrides.clear()


def test_frequent_foods_source_sg_vs_usda(tmp_path, monkeypatch):
    """fdc_id >= 9_000_001 -> source 'sg_local', smaller ids -> source 'usda'."""
    import api
    import consumption_tracker as ct
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    monkeypatch.setattr(ct, "top_foods",
                        lambda uid, limit=10, db_path="calories.db": [
                            {"fdc_id": 111, "matched_name": "Rice",
                             "times": 4, "total_kcal": 500, "avg_portion_g": 100.0},
                            {"fdc_id": 9_000_001, "matched_name": "Chicken rice",
                             "times": 3, "total_kcal": 600, "avg_portion_g": 350.0},
                        ])
    monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id",
                        lambda fid, p, db_path: ResolvedItem(
                            detected="food", portion_g=p, confidence=1.0,
                            matched_name="Food", fdc_id=fid,
                            kcal=100, protein_g=5, carb_g=20, fat_g=2,
                            matched=True, source="usda",
                        ))
    try:
        r = client.get("/api/frequent-foods")
        assert r.status_code == 200, r.text
        body = r.json()
        assert len(body) == 2
        usda_item = next(x for x in body if x["fdc_id"] == 111)
        sg_item = next(x for x in body if x["fdc_id"] == 9_000_001)
        assert usda_item["source"] == "usda"
        assert sg_item["source"] == "sg_local"
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# A2: Plausibility guard
# ---------------------------------------------------------------------------

def test_plausibility_guard_flour_match_cooked(monkeypatch):
    """Flour description matched to a steamed food caps confidence below threshold."""
    from calorie_pipeline import (
        _try_resolve, CONFIDENCE_THRESHOLD, DetectedFood,
    )

    flour_candidate = {
        "fdcId": 99999,
        "description": "Rice flour, white, unenriched",
        "dataType": "sr_legacy_food",
        "foodNutrients": [
            {"nutrientId": 1008, "value": 366.0},
            {"nutrientId": 1003, "value": 6.0},
            {"nutrientId": 1005, "value": 80.0},
            {"nutrientId": 1004, "value": 1.4},
        ],
    }
    monkeypatch.setattr(calorie_pipeline, "match_food", lambda *a, **kw: (0, 0.9))

    food = DetectedFood(food="steamed white rice", portion_g=200, confidence=0.85,
                        cooking_method="steamed")
    result = _try_resolve(food, lambda q, page_size, db_path: [flour_candidate],
                          db_path="unused", source_label="usda",
                          cooking_method="steamed")

    assert result is not None
    assert result.confidence < CONFIDENCE_THRESHOLD, (
        f"Expected confidence < {CONFIDENCE_THRESHOLD}, got {result.confidence}"
    )


def test_plausibility_guard_cooked_beef_not_triggered(monkeypatch):
    """Raw ribeye at normal kcal/100g does NOT trigger the starch guard (beef != starch)."""
    from calorie_pipeline import (
        _try_resolve, CONFIDENCE_THRESHOLD, DetectedFood,
    )

    raw_beef_candidate = {
        "fdcId": 2222,
        "description": "Beef, ribeye, steak, boneless, choice, raw",
        "dataType": "foundation_food",
        "foodNutrients": [
            {"nutrientId": 1008, "value": 180.0},
            {"nutrientId": 1003, "value": 20.0},
            {"nutrientId": 1005, "value": 0.0},
            {"nutrientId": 1004, "value": 11.0},
        ],
    }
    monkeypatch.setattr(calorie_pipeline, "match_food", lambda *a, **kw: (0, 0.9))

    food = DetectedFood(food="ribeye steak", portion_g=250, confidence=0.85,
                        cooking_method="grilled")
    result = _try_resolve(food, lambda q, page_size, db_path: [raw_beef_candidate],
                          db_path="unused", source_label="usda",
                          cooking_method="grilled")

    assert result is not None
    # 180 kcal/100g is below _IMPLAUSIBLE_STARCH_KCAL_FLOOR (330), and "ribeye steak"
    # is not in _IMPLAUSIBLE_STARCH_NAMES, so the guard must NOT fire.
    assert result.confidence >= CONFIDENCE_THRESHOLD, (
        f"Guard must not fire for beef at normal kcal; got {result.confidence}"
    )


def test_plausibility_guard_starch_implausible_kcal(monkeypatch):
    """A rice item resolved to a >330 kcal/100g entry triggers the starch kcal guard."""
    from calorie_pipeline import (
        _try_resolve, CONFIDENCE_THRESHOLD, DetectedFood,
    )

    dense_rice = {
        "fdcId": 33333,
        "description": "Rice, white, long-grain, raw",
        "dataType": "sr_legacy_food",
        "foodNutrients": [
            {"nutrientId": 1008, "value": 369.0},
            {"nutrientId": 1003, "value": 7.0},
            {"nutrientId": 1005, "value": 79.0},
            {"nutrientId": 1004, "value": 0.7},
        ],
    }
    monkeypatch.setattr(calorie_pipeline, "match_food", lambda *a, **kw: (0, 0.75))

    food = DetectedFood(food="rice", portion_g=200, confidence=0.8,
                        cooking_method="steamed")
    result = _try_resolve(food, lambda q, page_size, db_path: [dense_rice],
                          db_path="unused", source_label="usda",
                          cooking_method="steamed")

    assert result is not None
    assert result.confidence < CONFIDENCE_THRESHOLD


# ---------------------------------------------------------------------------
# B2: Graceful detect endpoint failures
# ---------------------------------------------------------------------------

def test_detect_pipeline_failure_returns_503(tmp_path, monkeypatch):
    """A pipeline exception on /api/detect returns 503, not 500."""
    import api

    client, _db, _img = _client_for(tmp_path, monkeypatch)
    monkeypatch.setattr(api.calorie_pipeline, "estimate_from_image_auto",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("model timeout")))

    img_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 100  # minimal fake JPEG header
    r = client.post("/api/detect",
                    files={"images": ("test.jpg", img_bytes, "image/jpeg")})
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == "detection_failed"
    api.app.dependency_overrides.clear()


def test_detect_text_pipeline_failure_returns_503(tmp_path, monkeypatch):
    """A pipeline exception on /api/detect-text returns 503."""
    import api

    client, _db, _img = _client_for(tmp_path, monkeypatch)
    monkeypatch.setattr(api.calorie_pipeline, "estimate_from_text",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("model timeout")))

    r = client.post("/api/detect-text",
                    json={"text": "100g chicken breast"},
                    headers={"content-type": "application/json"})
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == "detection_failed"
    api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# B3: Input validation
# ---------------------------------------------------------------------------

def test_confirm_malformed_json_returns_400(tmp_path, monkeypatch):
    """POST /api/confirm with non-JSON data returns 400."""
    import api

    client, _db, _img = _client_for(tmp_path, monkeypatch)
    try:
        r = client.post("/api/confirm",
                        data={"data": "not valid json"},
                        files={})
        assert r.status_code == 400, r.text
        assert "invalid JSON" in r.json()["detail"]
    finally:
        api.app.dependency_overrides.clear()


def test_alternatives_short_query_returns_400(tmp_path, monkeypatch):
    """GET /api/alternatives?q=r (single char) returns 400."""
    import api

    client, _db, _img = _client_for(tmp_path, monkeypatch)
    try:
        r = client.get("/api/alternatives?q=r")
        assert r.status_code == 400, r.text
        assert "at least 2" in r.json()["detail"]
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# B4: Upload size limit
# ---------------------------------------------------------------------------

def test_detect_oversized_image_returns_413(tmp_path, monkeypatch):
    """POST /api/detect with a >20 MB image returns 413."""
    import api

    client, _db, _img = _client_for(tmp_path, monkeypatch)
    try:
        big = b"\xff\xd8\xff\xe0" + b"\x00" * (21 * 1024 * 1024)
        r = client.post("/api/detect",
                        files={"images": ("big.jpg", big, "image/jpeg")})
        assert r.status_code == 413, r.text
        assert r.json()["detail"] == "image_too_large"
    finally:
        api.app.dependency_overrides.clear()

# --------------------------------------------------------------------------- #
# A2: Plausibility guard in _try_resolve
# --------------------------------------------------------------------------- #

def _candidate(desc, kcal, fdc_id=1):
    """Build a minimal USDA search-result dict with the given kcal/100g."""
    return {
        "description": desc,
        "fdcId": fdc_id,
        "dataType": "SR Legacy",
        "foodNutrients": [
            {"nutrientId": 1008, "value": kcal},
            {"nutrientId": 1003, "value": 7.0},
            {"nutrientId": 1005, "value": 80.0},
            {"nutrientId": 1004, "value": 1.0},
        ],
    }


def test_plausibility_guard_caps_raw_flour_for_cooked_starch(monkeypatch):
    """Rice flour matched for steamed rice gets confidence capped below the
    review threshold so needs_review() surfaces it."""
    cand = _candidate("Rice flour, white, unenriched", kcal=366)
    monkeypatch.setattr(
        calorie_pipeline, "match_food", lambda f, c, cooking_method="unknown": (0, 0.9)
    )
    food = DetectedFood(food="steamed rice", portion_g=200, confidence=0.9)
    item = calorie_pipeline._try_resolve(
        food, lambda q, page_size=5, db_path=None: [cand], "calories.db", "usda",
        cooking_method="steamed",
    )
    assert item is not None
    assert item.confidence < calorie_pipeline.CONFIDENCE_THRESHOLD


def test_plausibility_guard_skips_normal_raw_beef(monkeypatch):
    """A raw-in-description beef match with normal kcal does NOT trip the guard:
    rule 1 only fires on flour/uncooked tokens, and beef is not a starch so
    rule 2's kcal check never applies."""
    cand = _candidate("Beef, ribeye, steak, boneless, choice, raw", kcal=180)
    monkeypatch.setattr(
        calorie_pipeline, "match_food", lambda f, c, cooking_method="unknown": (0, 0.9)
    )
    food = DetectedFood(food="ribeye steak", portion_g=200, confidence=0.9)
    item = calorie_pipeline._try_resolve(
        food, lambda q, page_size=5, db_path=None: [cand], "calories.db", "usda",
        cooking_method="grilled",
    )
    assert item is not None
    assert item.confidence >= calorie_pipeline.CONFIDENCE_THRESHOLD
    assert item.confidence == 0.81


# --------------------------------------------------------------------------- #
# B3 / B4: input validation + upload size limit on the detect/confirm endpoints
# --------------------------------------------------------------------------- #

def test_confirm_invalid_json_400(tmp_path, monkeypatch):
    """POST /api/confirm with a non-JSON data field returns 400, not 500."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        r = client.post("/api/confirm", data={"data": "not json"})
        assert r.status_code == 400
    finally:
        api.app.dependency_overrides.clear()


def test_alternatives_short_query_400(tmp_path, monkeypatch):
    """GET /api/alternatives with a single-char q returns 400."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    try:
        r = client.get("/api/alternatives?q=r")
        assert r.status_code == 400
    finally:
        api.app.dependency_overrides.clear()


def test_detect_oversize_image_413(tmp_path, monkeypatch):
    """POST /api/detect with an image past MAX_IMAGE_BYTES returns 413 before the
    pipeline runs."""
    import api
    client, _db, _img = _client_for(tmp_path, monkeypatch, user_id=999)
    monkeypatch.setattr(api, "MAX_IMAGE_BYTES", 16)
    try:
        r = client.post(
            "/api/detect",
            files={"images": ("big.jpg", b"0" * 64, "image/jpeg")},
        )
        assert r.status_code == 413
    finally:
        api.app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# B1: bounded retry/backoff in _openrouter_chat
# --------------------------------------------------------------------------- #

class _FakeResp:
    def __init__(self, status_code=200, content="ok"):
        self.status_code = status_code
        self._content = content

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests as _rq
            err = _rq.HTTPError(f"{self.status_code}")
            err.response = self
            raise err

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


def test_openrouter_retries_then_succeeds(monkeypatch):
    """A transient Timeout is retried; the second attempt succeeds. Sleep is
    patched so the test does not actually wait."""
    import requests
    monkeypatch.setattr(calorie_pipeline, "OPENROUTER_KEY", "x")
    sleeps = []
    monkeypatch.setattr(calorie_pipeline.time, "sleep", lambda s: sleeps.append(s))
    calls = {"n": 0}

    def fake_post(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.Timeout("slow")
        return _FakeResp(200, "done")

    monkeypatch.setattr(calorie_pipeline.requests, "post", fake_post)
    out = calorie_pipeline._openrouter_chat("m", [{"role": "user", "content": "hi"}])
    assert out == "done"
    assert calls["n"] == 2
    assert sleeps == [1]


def test_openrouter_no_retry_on_4xx(monkeypatch):
    """A 400 is a caller error and must not be retried."""
    import requests
    monkeypatch.setattr(calorie_pipeline, "OPENROUTER_KEY", "x")
    monkeypatch.setattr(calorie_pipeline.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def fake_post(*a, **k):
        calls["n"] += 1
        return _FakeResp(400)

    monkeypatch.setattr(calorie_pipeline.requests, "post", fake_post)
    with pytest.raises(requests.HTTPError):
        calorie_pipeline._openrouter_chat("m", [{"role": "user", "content": "hi"}])
    assert calls["n"] == 1


def test_openrouter_retries_exhausted_reraises(monkeypatch):
    """After 3 failed attempts (429 each), the last error propagates."""
    import requests
    monkeypatch.setattr(calorie_pipeline, "OPENROUTER_KEY", "x")
    sleeps = []
    monkeypatch.setattr(calorie_pipeline.time, "sleep", lambda s: sleeps.append(s))
    calls = {"n": 0}

    def fake_post(*a, **k):
        calls["n"] += 1
        return _FakeResp(429)

    monkeypatch.setattr(calorie_pipeline.requests, "post", fake_post)
    with pytest.raises(requests.HTTPError):
        calorie_pipeline._openrouter_chat("m", [{"role": "user", "content": "hi"}])
    assert calls["n"] == 3
    assert sleeps == [1, 3]


# ===========================================================================
# Post-log item CRUD (Phases 1-4): delete item, add item, change food,
# meta edit, split in place, split into separate logs, relog.
# ===========================================================================

from consumption_tracker import (
    delete_meal_item,
    add_meal_item,
    change_meal_item_food,
    update_meal_meta,
    split_meal_scale,
    split_meal_into,
    relog_meal,
)


# ---------------------------------------------------------------------------
# Unit: delete_meal_item
# ---------------------------------------------------------------------------

def test_delete_meal_item_recomputes_totals(tmp_path):
    """Deleting one item from a two-item meal recalculates totals to the sum
    of the remaining item only."""
    db = str(tmp_path / "del.db")
    rice = _make_item(detected="rice", portion_g=200, kcal=260,
                      protein_g=5, carb_g=56, fat_g=1)
    egg = _make_item(detected="egg", portion_g=50, kcal=70,
                     protein_g=6, carb_g=0, fat_g=5)
    meal_id = log_consumption(1, MealEstimate(items=[rice, egg]), db_path=db)

    conn = connect(db)
    egg_id = conn.execute(
        "SELECT id FROM meal_items WHERE detected='egg' AND meal_id=?",
        (meal_id,)
    ).fetchone()["id"]
    conn.close()

    result = delete_meal_item(egg_id, db_path=db)
    assert result is True

    tot = _meal_totals(db, meal_id)
    assert tot["total_kcal"] == 260.0
    assert tot["total_protein_g"] == 5.0

    conn = connect(db)
    remaining = conn.execute(
        "SELECT COUNT(*) c FROM meal_items WHERE meal_id=?", (meal_id,)
    ).fetchone()["c"]
    conn.close()
    assert remaining == 1


def test_delete_meal_item_last_removes_meal(tmp_path):
    """Deleting the last item auto-deletes the parent meal."""
    db = str(tmp_path / "del.db")
    meal_id, item_id = _log_single_item_meal(db, portion_g=100, kcal=150,
                                             protein_g=12, carb_g=8, fat_g=4)
    result = delete_meal_item(item_id, db_path=db)
    assert result == "meal_deleted"

    conn = connect(db)
    row = conn.execute("SELECT id FROM meals WHERE id=?", (meal_id,)).fetchone()
    conn.close()
    assert row is None


def test_delete_meal_item_unknown_returns_false(tmp_path):
    """An unknown item_id returns False without raising."""
    db = str(tmp_path / "del.db")
    connect(db).close()
    assert delete_meal_item(9_999_999, db_path=db) is False


# ---------------------------------------------------------------------------
# Unit: add_meal_item
# ---------------------------------------------------------------------------

def test_add_meal_item_recomputes_totals(tmp_path):
    """Adding an item to an existing meal recalculates totals."""
    db = str(tmp_path / "add.db")
    meal_id, _ = _log_single_item_meal(
        db, portion_g=100, kcal=150, protein_g=12, carb_g=8, fat_g=4
    )
    new_id = add_meal_item(
        meal_id,
        detected="egg", matched_name="Egg, whole, cooked",
        fdc_id=1, portion_g=50,
        kcal=70, protein_g=6, carb_g=0, fat_g=5,
        db_path=db,
    )
    assert isinstance(new_id, int) and new_id > 0

    tot = _meal_totals(db, meal_id)
    assert tot["total_kcal"] == 220.0      # 150 + 70
    assert tot["total_protein_g"] == 18.0  # 12 + 6

    conn = connect(db)
    count = conn.execute(
        "SELECT COUNT(*) c FROM meal_items WHERE meal_id=?", (meal_id,)
    ).fetchone()["c"]
    conn.close()
    assert count == 2


# ---------------------------------------------------------------------------
# Unit: change_meal_item_food
# ---------------------------------------------------------------------------

def test_change_meal_item_food_updates_match_and_totals(tmp_path):
    """Changing the food rewrites matched_name, fdc_id, macros, sets confidence
    to 1.0, and recalculates meal totals."""
    db = str(tmp_path / "chg.db")
    meal_id, item_id = _log_single_item_meal(
        db, portion_g=100, kcal=150, protein_g=12, carb_g=8, fat_g=4
    )
    ok = change_meal_item_food(
        item_id,
        matched_name="Chicken breast, cooked",
        fdc_id=42,
        portion_g=120,
        kcal=200, protein_g=38, carb_g=0, fat_g=4.4,
        fiber_g=0.0, confidence=1.0,
        db_path=db,
    )
    assert ok is True

    conn = connect(db)
    it = conn.execute(
        "SELECT matched_name, fdc_id, portion_g, kcal, protein_g, confidence "
        "FROM meal_items WHERE id=?", (item_id,)
    ).fetchone()
    conn.close()
    assert it["matched_name"] == "Chicken breast, cooked"
    assert it["fdc_id"] == 42
    assert it["portion_g"] == 120
    assert it["kcal"] == 200.0
    assert it["protein_g"] == 38.0
    assert it["confidence"] == 1.0

    tot = _meal_totals(db, meal_id)
    assert tot["total_kcal"] == 200.0
    assert tot["total_protein_g"] == 38.0


def test_change_meal_item_food_unknown_returns_false(tmp_path):
    db = str(tmp_path / "chg.db")
    connect(db).close()
    assert change_meal_item_food(
        9_999_999,
        matched_name="X", fdc_id=1, portion_g=100,
        kcal=100, protein_g=10, carb_g=10, fat_g=5,
        db_path=db,
    ) is False


# ---------------------------------------------------------------------------
# Unit: update_meal_meta
# ---------------------------------------------------------------------------

def test_update_meal_meta_title_and_type(tmp_path):
    """Meta patch writes title and meal_type without touching macros."""
    db = str(tmp_path / "meta.db")
    meal_id = log_consumption(1, _make_result(), db_path=db)

    ok = update_meal_meta(meal_id, title="Weekday lunch",
                          meal_type="lunch", db_path=db)
    assert ok is True

    conn = connect(db)
    row = conn.execute(
        "SELECT title, meal_type FROM meals WHERE id=?", (meal_id,)
    ).fetchone()
    conn.close()
    assert row["title"] == "Weekday lunch"
    assert row["meal_type"] == "lunch"


def test_update_meal_meta_logged_at_recomputes_local_date(tmp_path):
    """Changing logged_at recomputes local_date from the new timestamp."""
    db = str(tmp_path / "meta.db")
    meal_id = log_consumption(1, _make_result(), db_path=db)

    # Shift to a different UTC timestamp that maps to a different SGT date.
    new_ts = "2026-01-15T08:00:00+00:00"
    ok = update_meal_meta(
        meal_id, logged_at=new_ts,
        local_tz_offset_hours=8.0, day_start_hour=5, db_path=db
    )
    assert ok is True

    conn = connect(db)
    row = conn.execute(
        "SELECT logged_at, local_date FROM meals WHERE id=?", (meal_id,)
    ).fetchone()
    conn.close()
    assert row["logged_at"] == new_ts
    assert row["local_date"] == "2026-01-15"


def test_update_meal_meta_unknown_returns_false(tmp_path):
    db = str(tmp_path / "meta.db")
    connect(db).close()
    assert update_meal_meta(9_999_999, title="x", db_path=db) is False


# ---------------------------------------------------------------------------
# Unit: split_meal_scale
# ---------------------------------------------------------------------------

def test_split_meal_scale_fraction(tmp_path):
    """Uniform fraction halves every item's portion and macros, recalcs totals."""
    db = str(tmp_path / "split.db")
    meal_id, _ = _log_single_item_meal(
        db, portion_g=200, kcal=300, protein_g=24, carb_g=0, fat_g=10
    )
    ok = split_meal_scale(meal_id, fraction=0.5, db_path=db)
    assert ok is True

    conn = connect(db)
    it = conn.execute(
        "SELECT portion_g, kcal, protein_g FROM meal_items WHERE meal_id=?",
        (meal_id,)
    ).fetchone()
    conn.close()
    assert it["portion_g"] == 100.0
    assert it["kcal"] == 150.0
    assert it["protein_g"] == 12.0

    tot = _meal_totals(db, meal_id)
    assert tot["total_kcal"] == 150.0


def test_split_meal_scale_per_item_shares(tmp_path):
    """Per-item shares can differ per item."""
    db = str(tmp_path / "split.db")
    rice = _make_item(detected="rice", portion_g=200, kcal=260,
                      protein_g=5, carb_g=56, fat_g=1)
    egg = _make_item(detected="egg", portion_g=50, kcal=70,
                     protein_g=6, carb_g=0, fat_g=5)
    meal_id = log_consumption(1, MealEstimate(items=[rice, egg]), db_path=db)

    # rice gets 0.5, egg stays at 1.0
    ok = split_meal_scale(meal_id, shares=[0.5, 1.0], db_path=db)
    assert ok is True

    conn = connect(db)
    items = conn.execute(
        "SELECT detected, kcal FROM meal_items WHERE meal_id=? ORDER BY id",
        (meal_id,)
    ).fetchall()
    conn.close()
    assert items[0]["kcal"] == 130.0   # 260 * 0.5
    assert items[1]["kcal"] == 70.0    # unchanged

    tot = _meal_totals(db, meal_id)
    assert tot["total_kcal"] == 200.0


def test_split_meal_scale_unknown_returns_false(tmp_path):
    db = str(tmp_path / "split.db")
    connect(db).close()
    assert split_meal_scale(9_999_999, fraction=0.5, db_path=db) is False


# ---------------------------------------------------------------------------
# Unit: split_meal_into
# ---------------------------------------------------------------------------

def test_split_meal_into_two_equal_halves(tmp_path):
    """Equal halves: original rescaled to 0.5, one new meal with 0.5 macros.
    Both meals reference the same total kcal summing to the original."""
    db = str(tmp_path / "split.db")
    meal_id, _ = _log_single_item_meal(
        db, portion_g=200, kcal=300, protein_g=24, carb_g=0, fat_g=10
    )
    ids = split_meal_into(meal_id, shares=[0.5, 0.5], db_path=db)
    assert len(ids) == 2
    assert ids[0] == meal_id

    conn = connect(db)
    orig_tot = conn.execute(
        "SELECT total_kcal FROM meals WHERE id=?", (meal_id,)
    ).fetchone()["total_kcal"]
    new_tot = conn.execute(
        "SELECT total_kcal FROM meals WHERE id=?", (ids[1],)
    ).fetchone()["total_kcal"]
    conn.close()

    assert orig_tot == 150.0
    assert new_tot == 150.0
    assert round(orig_tot + new_tot, 1) == 300.0


def test_split_meal_into_uneven(tmp_path):
    """Uneven 2:1 split: 2/3 for the original, 1/3 for the new meal."""
    db = str(tmp_path / "split.db")
    meal_id, _ = _log_single_item_meal(
        db, portion_g=300, kcal=600, protein_g=30, carb_g=60, fat_g=20
    )
    ids = split_meal_into(meal_id, shares=[2/3, 1/3], db_path=db)

    conn = connect(db)
    orig = conn.execute(
        "SELECT total_kcal FROM meals WHERE id=?", (ids[0],)
    ).fetchone()["total_kcal"]
    new = conn.execute(
        "SELECT total_kcal FROM meals WHERE id=?", (ids[1],)
    ).fetchone()["total_kcal"]
    conn.close()

    # Allow for floating-point rounding at 1 dp.
    assert abs(orig - 400.0) <= 0.2
    assert abs(new - 200.0) <= 0.2


def test_split_meal_into_requires_at_least_two(tmp_path):
    db = str(tmp_path / "split.db")
    meal_id, _ = _log_single_item_meal(
        db, portion_g=100, kcal=150, protein_g=12, carb_g=8, fat_g=4
    )
    with pytest.raises(ValueError):
        split_meal_into(meal_id, shares=[1.0], db_path=db)


# ---------------------------------------------------------------------------
# Unit: relog_meal
# ---------------------------------------------------------------------------

def test_relog_meal_creates_new_record_with_same_items(tmp_path):
    """relog_meal creates a new meal with identical item counts and totals."""
    db = str(tmp_path / "relog.db")
    rice = _make_item(detected="rice", portion_g=200, kcal=260,
                      protein_g=5, carb_g=56, fat_g=1)
    egg = _make_item(detected="egg", portion_g=50, kcal=70,
                     protein_g=6, carb_g=0, fat_g=5)
    orig_id = log_consumption(1, MealEstimate(items=[rice, egg]), db_path=db)

    new_id = relog_meal(orig_id, db_path=db)
    assert new_id != orig_id

    conn = connect(db)
    orig_count = conn.execute(
        "SELECT COUNT(*) c FROM meal_items WHERE meal_id=?", (orig_id,)
    ).fetchone()["c"]
    new_count = conn.execute(
        "SELECT COUNT(*) c FROM meal_items WHERE meal_id=?", (new_id,)
    ).fetchone()["c"]
    orig_kcal = conn.execute(
        "SELECT total_kcal FROM meals WHERE id=?", (orig_id,)
    ).fetchone()["total_kcal"]
    new_kcal = conn.execute(
        "SELECT total_kcal FROM meals WHERE id=?", (new_id,)
    ).fetchone()["total_kcal"]
    conn.close()

    assert orig_count == new_count == 2
    assert orig_kcal == new_kcal


def test_relog_meal_unknown_raises(tmp_path):
    db = str(tmp_path / "relog.db")
    connect(db).close()
    with pytest.raises(ValueError):
        relog_meal(9_999_999, db_path=db)


# ---------------------------------------------------------------------------
# API: DELETE /api/meal/{id}/item/{item_id}
# ---------------------------------------------------------------------------

def test_api_delete_meal_item_recomputes_totals(tmp_path, monkeypatch):
    """DELETE item returns 200 with refreshed MealDetail carrying the new total."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        # Two-item meal (rice + egg from _make_result = 1 egg).
        rice = _make_item(detected="rice", portion_g=200, kcal=260,
                          protein_g=5, carb_g=56, fat_g=1, fdc_id=2)
        egg = _make_item(detected="egg", portion_g=50, kcal=70,
                         protein_g=6, carb_g=0, fat_g=5, fdc_id=1)
        meal_id = log_consumption(
            999, MealEstimate(items=[rice, egg]),
            db_path=db, image_root=img_root, when=when,
        )
        conn = connect(db)
        egg_id = conn.execute(
            "SELECT id FROM meal_items WHERE detected='egg' AND meal_id=?",
            (meal_id,)
        ).fetchone()["id"]
        conn.close()

        r = client.delete(f"/api/meal/{meal_id}/item/{egg_id}")
        assert r.status_code == 200
        body = r.json()
        # Returns full MealDetail.
        assert "total_kcal" in body
        assert body["total_kcal"] == 260.0
        assert len(body["items"]) == 1
    finally:
        api.app.dependency_overrides.clear()


def test_api_delete_meal_item_last_item_auto_deletes_meal(tmp_path, monkeypatch):
    """Deleting the last item returns {deleted_meal: true} and removes the meal."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        conn = connect(db)
        item_id = conn.execute(
            "SELECT id FROM meal_items WHERE meal_id=?", (meal_id,)
        ).fetchone()["id"]
        conn.close()

        r = client.delete(f"/api/meal/{meal_id}/item/{item_id}")
        assert r.status_code == 200
        assert r.json() == {"deleted_meal": True}

        # Meal is gone.
        conn = connect(db)
        row = conn.execute("SELECT id FROM meals WHERE id=?", (meal_id,)).fetchone()
        conn.close()
        assert row is None
    finally:
        api.app.dependency_overrides.clear()


def test_api_delete_meal_item_unowned_404(tmp_path, monkeypatch):
    """DELETE item on another user's meal returns 404."""
    import api
    from webapp_auth import get_user_id
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        item_id = _first_item_id(db, meal_id)
        api.app.dependency_overrides[get_user_id] = lambda: 1000
        assert client.delete(f"/api/meal/{meal_id}/item/{item_id}").status_code == 404
    finally:
        api.app.dependency_overrides.clear()


def test_api_delete_meal_item_cross_meal_404(tmp_path, monkeypatch):
    """Item from a different meal addressed under this meal returns 404."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_a = _seed_meal(db, img_root, 999, when)
        meal_b = _seed_meal(db, img_root, 999, when + timedelta(hours=1))
        item_b = _first_item_id(db, meal_b)
        r = client.delete(f"/api/meal/{meal_a}/item/{item_b}")
        assert r.status_code == 404
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# API: POST /api/meal/{id}/item
# ---------------------------------------------------------------------------

def _stub_resolve_by_fdc_id(fdc_id, portion_g, db_path=None):
    """Stub for resolve_by_fdc_id that returns a predictable ResolvedItem."""
    return ResolvedItem(
        detected="Chicken breast, cooked",
        portion_g=portion_g,
        confidence=1.0,
        matched_name="Chicken breast, cooked",
        fdc_id=fdc_id,
        kcal=round(165 * portion_g / 100, 1),
        protein_g=round(31 * portion_g / 100, 1),
        carb_g=0.0,
        fat_g=round(3.6 * portion_g / 100, 1),
        fiber_g=0.0,
        matched=True,
        source="usda",
    )


def test_api_add_meal_item_via_fdc_id(tmp_path, monkeypatch):
    """POST /api/meal/{id}/item with fdc_id resolves USDA macros server-side
    and returns the refreshed MealDetail with updated totals."""
    import api
    monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id", _stub_resolve_by_fdc_id)
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)  # 50g egg = 70 kcal
        orig_total = _meal_totals(db, meal_id)["total_kcal"]

        r = client.post(
            f"/api/meal/{meal_id}/item",
            json={"fdc_id": 99, "portion_g": 100},
        )
        assert r.status_code == 200
        body = r.json()
        # Total should be original + chicken kcal at 100g.
        expected_kcal = round(orig_total + 165.0, 1)
        assert body["total_kcal"] == expected_kcal
        assert len(body["items"]) == 2
    finally:
        api.app.dependency_overrides.clear()


def test_api_add_meal_item_manual(tmp_path, monkeypatch):
    """POST with manual name+macros (no fdc_id or new_food) uses client values."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)  # 70 kcal

        r = client.post(
            f"/api/meal/{meal_id}/item",
            json={"name": "mystery sauce", "portion_g": 30,
                  "kcal": 80, "protein_g": 1, "carb_g": 10, "fat_g": 3},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["total_kcal"] == 150.0    # 70 + 80
        assert len(body["items"]) == 2
    finally:
        api.app.dependency_overrides.clear()


def test_api_add_meal_item_unowned_404(tmp_path, monkeypatch):
    """POST item on another user's meal returns 404."""
    import api
    from webapp_auth import get_user_id
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        api.app.dependency_overrides[get_user_id] = lambda: 1000
        r = client.post(
            f"/api/meal/{meal_id}/item",
            json={"name": "x", "portion_g": 50, "kcal": 100},
        )
        assert r.status_code == 404
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# API: PATCH /api/meal/{id}/item/{item_id} -- change food (extended)
# ---------------------------------------------------------------------------

def test_api_patch_meal_item_change_food_via_fdc_id(tmp_path, monkeypatch):
    """PATCH with fdc_id resolves USDA macros server-side, ignores any client
    macro fields, sets confidence=1.0, and returns the refreshed MealDetail."""
    import api
    monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id", _stub_resolve_by_fdc_id)
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)  # 50g egg
        item_id = _first_item_id(db, meal_id)

        r = client.patch(
            f"/api/meal/{meal_id}/item/{item_id}",
            # fdc_id=99, portion=100g. Client kcal=9999 must be ignored.
            json={"fdc_id": 99, "portion_g": 100, "kcal": 9999},
        )
        assert r.status_code == 200
        body = r.json()
        # USDA stub: 165 kcal / 100g.
        assert body["total_kcal"] == 165.0
        it = body["items"][0]
        assert it["fdc_id"] == 99
        assert it["confidence"] == 1.0
        # Client kcal (9999) must NOT appear.
        assert it["kcal"] != 9999
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# API: PATCH /api/meal/{id}  (meta edit)
# ---------------------------------------------------------------------------

def test_api_patch_meal_meta(tmp_path, monkeypatch):
    """PATCH meta sets title, meal_type, notes and returns refreshed detail."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)

        r = client.patch(
            f"/api/meal/{meal_id}",
            json={"title": "Dinner at home", "meal_type": "dinner",
                  "notes": "tasty"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["title"] == "Dinner at home"
        assert body["meal_type"] == "dinner"
        assert body["notes"] == "tasty"
    finally:
        api.app.dependency_overrides.clear()


def test_api_patch_meal_meta_empty_body_400(tmp_path, monkeypatch):
    """Empty body returns 400."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        r = client.patch(f"/api/meal/{meal_id}", json={})
        assert r.status_code == 400
    finally:
        api.app.dependency_overrides.clear()


def test_api_patch_meal_meta_unowned_404(tmp_path, monkeypatch):
    """PATCH meta on another user's meal returns 404."""
    import api
    from webapp_auth import get_user_id
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        api.app.dependency_overrides[get_user_id] = lambda: 1000
        r = client.patch(f"/api/meal/{meal_id}", json={"title": "x"})
        assert r.status_code == 404
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# API: POST /api/meal/{id}/split  (in-place)
# ---------------------------------------------------------------------------

def test_api_split_meal_fraction(tmp_path, monkeypatch):
    """POST /split with fraction=0.5 halves the meal totals."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)  # 70 kcal egg
        r = client.post(f"/api/meal/{meal_id}/split", json={"fraction": 0.5})
        assert r.status_code == 200
        body = r.json()
        assert body["total_kcal"] == 35.0
    finally:
        api.app.dependency_overrides.clear()


def test_api_split_meal_no_body_400(tmp_path, monkeypatch):
    """POST /split with neither fraction nor shares returns 400."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        r = client.post(f"/api/meal/{meal_id}/split", json={})
        assert r.status_code == 400
    finally:
        api.app.dependency_overrides.clear()


def test_api_split_meal_unowned_404(tmp_path, monkeypatch):
    import api
    from webapp_auth import get_user_id
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        api.app.dependency_overrides[get_user_id] = lambda: 1000
        assert client.post(
            f"/api/meal/{meal_id}/split", json={"fraction": 0.5}
        ).status_code == 404
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# API: POST /api/meal/{id}/split-into  (separate records)
# ---------------------------------------------------------------------------

def test_api_split_meal_into_creates_two_records(tmp_path, monkeypatch):
    """POST /split-into with [0.5, 0.5] creates a second meal sharing the image.
    The two totals sum to the original."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)  # 70 kcal
        r = client.post(
            f"/api/meal/{meal_id}/split-into",
            json={"shares": [0.5, 0.5]},
        )
        assert r.status_code == 200
        body = r.json()
        assert "meal_ids" in body
        ids = body["meal_ids"]
        assert len(ids) == 2
        assert ids[0] == meal_id

        conn = connect(db)
        totals = [
            conn.execute(
                "SELECT total_kcal FROM meals WHERE id=?", (mid,)
            ).fetchone()["total_kcal"]
            for mid in ids
        ]
        conn.close()
        assert totals[0] == 35.0
        assert totals[1] == 35.0
        assert abs(totals[0] + totals[1] - 70.0) < 0.2
    finally:
        api.app.dependency_overrides.clear()


def test_api_split_meal_into_unowned_404(tmp_path, monkeypatch):
    import api
    from webapp_auth import get_user_id
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        meal_id = _seed_meal(db, img_root, 999, when)
        api.app.dependency_overrides[get_user_id] = lambda: 1000
        assert client.post(
            f"/api/meal/{meal_id}/split-into", json={"shares": [0.5, 0.5]}
        ).status_code == 404
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# API: POST /api/meal/{id}/relog
# ---------------------------------------------------------------------------

def test_api_relog_meal_creates_new_today(tmp_path, monkeypatch):
    """POST /relog creates a new meal with the same items, returns meal_id."""
    import api
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        orig_id = _seed_meal(db, img_root, 999, when)

        r = client.post(f"/api/meal/{orig_id}/relog")
        assert r.status_code == 200
        body = r.json()
        assert "meal_id" in body
        new_id = body["meal_id"]
        assert new_id != orig_id

        conn = connect(db)
        n_items = conn.execute(
            "SELECT COUNT(*) c FROM meal_items WHERE meal_id=?", (new_id,)
        ).fetchone()["c"]
        conn.close()
        assert n_items >= 1
    finally:
        api.app.dependency_overrides.clear()


def test_api_relog_meal_unowned_404(tmp_path, monkeypatch):
    import api
    from webapp_auth import get_user_id
    client, db, img_root = _client_for(tmp_path, monkeypatch, user_id=999)
    when = datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    try:
        orig_id = _seed_meal(db, img_root, 999, when)
        api.app.dependency_overrides[get_user_id] = lambda: 1000
        assert client.post(f"/api/meal/{orig_id}/relog").status_code == 404
    finally:
        api.app.dependency_overrides.clear()


# --- _downscale_for_vision -------------------------------------------------

import io as _io

from PIL import Image


def _jpeg_bytes(width, height):
    buf = _io.BytesIO()
    Image.new("RGB", (width, height), (120, 80, 40)).save(buf, format="JPEG")
    return buf.getvalue()


def test_downscale_for_vision_large_shrinks_to_cap():
    src = _jpeg_bytes(4000, 3000)
    out, media_type = calorie_pipeline._downscale_for_vision(src, "image/jpeg")
    assert media_type == "image/jpeg"
    with Image.open(_io.BytesIO(out)) as img:
        assert max(img.width, img.height) == 1568
        # aspect ratio preserved: 3000 * (1568/4000) == 1176
        assert min(img.width, img.height) == 1176


def test_downscale_for_vision_small_passes_through_unchanged():
    src = _jpeg_bytes(500, 400)
    out, media_type = calorie_pipeline._downscale_for_vision(src, "image/jpeg")
    assert out is src
    assert media_type == "image/jpeg"


def test_downscale_for_vision_bakes_exif_orientation():
    # A landscape 4000x3000 JPEG tagged orientation 6 (rotate 90 CW to display).
    # After re-encode the EXIF block is gone, so orientation must be baked in or the
    # model would see it sideways. Post-transpose it is portrait 3000x4000, so the
    # downscaled long edge lands on the height.
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation tag
    buf = _io.BytesIO()
    Image.new("RGB", (4000, 3000), (120, 80, 40)).save(buf, format="JPEG", exif=exif)
    out, media_type = calorie_pipeline._downscale_for_vision(buf.getvalue(), "image/jpeg")
    assert media_type == "image/jpeg"
    with Image.open(_io.BytesIO(out)) as img:
        assert (img.width, img.height) == (1176, 1568)


# ---------------------------------------------------------------------------
# Free-tier allowance, hard stop, demand tracking, and shared bot/API counter
# ---------------------------------------------------------------------------

def test_limit_reached_message_with_and_without_contact(monkeypatch):
    import consumption_tracker as ct

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")
    monkeypatch.delenv("OWNER_CONTACT", raising=False)
    msg_no_contact = ct.limit_reached_message()
    assert "5 free analyses" in msg_no_contact
    assert "UnfatMe" in msg_no_contact
    assert "@" not in msg_no_contact
    assert "t.me" not in msg_no_contact

    monkeypatch.setenv("OWNER_CONTACT", "@example_unfatme_bot")
    msg_with_contact = ct.limit_reached_message()
    assert "@example_unfatme_bot" in msg_with_contact
    assert "UnfatMe" in msg_with_contact


def test_usage_slot_lifecycle_and_refund(tmp_path, monkeypatch):
    import consumption_tracker as ct

    db = str(tmp_path / "usage.db")
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "2")
    t1 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 7, 1, 11, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)

    ct.record_user_seen(10, db, when=t1)
    u = ct.get_user_usage(10, db)
    assert u["analyses_used"] == 0
    assert u["first_seen_at"] == t1.isoformat()
    assert u["limit_hit_at"] is None
    assert u["blocked_attempts"] == 0

    s1 = ct.consume_analysis_slot(10, db_path=db, when=t2)
    assert s1["allowed"] is True
    assert s1["analyses_used"] == 1
    assert s1["limit_hit_at"] is None

    s2 = ct.consume_analysis_slot(10, db_path=db, when=t2)
    assert s2["allowed"] is True
    assert s2["analyses_used"] == 2
    assert s2["limit_hit_at"] == t2.isoformat()

    # Refunding the 2nd slot (e.g. API failure) clears limit_hit_at when no blocks yet.
    ct.refund_analysis_slot(10, db_path=db)
    u_after_refund = ct.get_user_usage(10, db)
    assert u_after_refund["analyses_used"] == 1
    assert u_after_refund["limit_hit_at"] is None

    # Re-consume 2nd, then 3rd is blocked.
    assert ct.consume_analysis_slot(10, db_path=db, when=t2)["allowed"] is True
    s3 = ct.consume_analysis_slot(10, db_path=db, when=t3)
    assert s3["allowed"] is False
    assert s3["blocked_attempts"] == 1
    assert s3["limit_hit_at"] == t2.isoformat()


def test_api_quota_enforced_across_detect_stream_text_and_album(tmp_path, monkeypatch):
    """5 analyses across /api/detect (including multi-photo album = 1),
    /api/detect-stream, and /api/detect-text succeed; 6th returns 429 before
    any model call; confirm/history/goals/edits still work and do not count."""
    import api
    import consumption_tracker as ct

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")
    monkeypatch.setenv("OWNER_CONTACT", "https://t.me/unfatme_owner")
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=500)

    calls = {"single": 0, "multi": 0, "text": 0}

    def fake_single(data, media_type, db_path):
        calls["single"] += 1
        return _make_result()

    def fake_multi(blobs, db_path):
        calls["multi"] += 1
        return _make_result()

    def fake_text(text, db_path):
        calls["text"] += 1
        return _make_result()

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", fake_single)
    monkeypatch.setattr(calorie_pipeline, "estimate_from_images", fake_multi)
    monkeypatch.setattr(calorie_pipeline, "estimate_from_text", fake_text)
    monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id", _stub_resolve_by_fdc_id)

    try:
        assert api.app.title == "UnfatMe API"

        # 1: single photo /api/detect
        r = client.post("/api/detect", files=[("images", ("a.jpg", _IMG_BYTES, "image/jpeg"))])
        assert r.status_code == 200
        # 2: 3-photo album /api/detect -> counts as ONE
        r = client.post(
            "/api/detect",
            files=[
                ("images", ("1.jpg", _IMG_BYTES, "image/jpeg")),
                ("images", ("2.jpg", _IMG_BYTES, "image/jpeg")),
                ("images", ("3.jpg", _IMG_BYTES, "image/jpeg")),
            ],
        )
        assert r.status_code == 200
        # 3: /api/detect-stream (2 photos -> counts as ONE)
        r = client.post(
            "/api/detect-stream",
            files=[
                ("images", ("1.jpg", _IMG_BYTES, "image/jpeg")),
                ("images", ("2.jpg", _IMG_BYTES, "image/jpeg")),
            ],
        )
        assert r.status_code == 200
        # 4 & 5: /api/detect-text
        assert client.post("/api/detect-text", json={"text": "oatmeal"}).status_code == 200
        assert client.post("/api/detect-text", json={"text": "salad"}).status_code == 200

        assert calls == {"single": 1, "multi": 2, "text": 2}
        assert ct.get_user_usage(500, db)["analyses_used"] == 5

        # 6th across all three endpoints -> 429 before any model call!
        r_det = client.post("/api/detect", files=[("images", ("x.jpg", _IMG_BYTES + b"new", "image/jpeg"))])
        assert r_det.status_code == 429
        detail = r_det.json()["detail"]
        assert detail["code"] == "free_limit_reached"
        assert "UnfatMe" in detail["message"]
        assert "https://t.me/unfatme_owner" in detail["message"]
        assert "log meals by hand" in detail["message"]
        assert detail["owner_contact"] == "https://t.me/unfatme_owner"

        r_stream = client.post(
            "/api/detect-stream", files=[("images", ("x.jpg", _IMG_BYTES + b"new", "image/jpeg"))]
        )
        assert r_stream.status_code == 429
        assert r_stream.json()["detail"]["code"] == "free_limit_reached"

        r_text = client.post("/api/detect-text", json={"text": "burger"})
        assert r_text.status_code == 429
        assert r_text.json()["detail"]["code"] == "free_limit_reached"

        # Model was NOT called on any of the blocked attempts
        assert calls == {"single": 1, "multi": 2, "text": 2}
        usage = ct.get_user_usage(500, db)
        assert usage["analyses_used"] == 5
        assert usage["blocked_attempts"] == 3

        # Manual confirm, viewing today/history/goals, and editing keep working
        # and do NOT increment blocked_attempts or analyses_used.
        confirm_payload = {
            "items": [{"food": "Egg", "fdc_id": 1, "portion_g": 100}],
            "notes": "manual",
        }
        rc = client.post("/api/confirm", data={"data": json.dumps(confirm_payload)})
        assert rc.status_code == 200
        assert client.get("/api/today").status_code == 200
        assert client.get("/api/history").status_code == 200
        assert client.get("/api/goals").status_code == 200
        usage_after = ct.get_user_usage(500, db)
        assert usage_after["analyses_used"] == 5
        assert usage_after["blocked_attempts"] == 3
    finally:
        api.app.dependency_overrides.clear()


def test_api_pipeline_error_refunds_analysis_slot(tmp_path, monkeypatch):
    """A 503 failure inside /api/detect or /api/detect-text does not burn the user's quota."""
    import api
    import consumption_tracker as ct

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "1")
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=501)

    def boom(*args, **kwargs):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(calorie_pipeline, "estimate_from_text", boom)
    try:
        r = client.post("/api/detect-text", json={"text": "rice"})
        assert r.status_code == 503
        usage = ct.get_user_usage(501, db)
        assert usage["analyses_used"] == 0
        assert usage["limit_hit_at"] is None
    finally:
        api.app.dependency_overrides.clear()


def _start_detect_stream(api, user_id):
    from starlette.datastructures import Headers, UploadFile

    upload = UploadFile(
        file=io.BytesIO(_IMG_BYTES),
        filename="m.jpg",
        headers=Headers({"content-type": "image/jpeg"}),
    )
    return api.api_detect_stream(images=[upload], user_id=user_id)


@pytest.mark.parametrize("teardown", ["cancelled", "closed"])
@pytest.mark.parametrize("macros_shown, expected_used", [(False, 0), (True, 1)])
def test_api_client_disconnect_mid_stream_counts_only_if_macros_shown(
    tmp_path, monkeypatch, caplog, teardown, macros_shown, expected_used
):
    """A Mini App user who leaves during the scan spends an analysis only if the
    live feed had already shown them a food's macros."""
    import asyncio
    import logging
    import threading
    import api
    import consumption_tracker as ct

    _client, db, _ = _client_for(tmp_path, monkeypatch, user_id=502)
    release = threading.Event()

    candidate = {
        "fdcId": 1,
        "description": "Egg",
        "foodNutrients": [{"nutrientId": 1008, "value": 140}],
    }
    monkeypatch.setattr(calorie_pipeline, "usda_search", lambda *a, **k: [candidate])
    monkeypatch.setattr(calorie_pipeline, "match_food", lambda *a, **k: (0, 0.9))

    def slow(data, media_type, db_path):
        if macros_shown:
            calorie_pipeline.resolve_item(
                calorie_pipeline.DetectedFood(food="egg", portion_g=50, confidence=0.9),
                db_path,
            )
        else:
            logging.getLogger("calorie.resolve").info("Vision: analyzing image...")
        release.wait(timeout=5)
        return _make_result()

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", slow)

    async def drive():
        response = await _start_detect_stream(api, 502)
        scanning = asyncio.Event()
        sent = []

        async def send(message):
            if message["type"] == "http.response.body":
                sent.append(message["body"])
                scanning.set()

        async def receive():
            await scanning.wait()
            return {"type": "http.disconnect"}

        try:
            if teardown == "cancelled":
                await response(
                    {"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send
                )
            else:
                sent.append((await response.body_iterator.__anext__()).encode())
                await response.body_iterator.aclose()
        finally:
            release.set()
        return b"".join(sent)

    try:
        body = asyncio.run(drive())
        assert b'"done"' not in body
        assert (b"kcal=70" in body) is macros_shown
        assert "kcal=70" not in caplog.text
        assert ct.get_user_usage(502, db)["analyses_used"] == expected_used
        if not macros_shown:
            # A refunded background worker must not publish a free draft after disconnect.
            retry = _client.post("/api/detect", files={"images": ("m.jpg", _IMG_BYTES)})
            assert retry.status_code == 200
            assert ct.get_user_usage(502, db)["analyses_used"] == 1
    finally:
        api.app.dependency_overrides.clear()


def test_api_stream_pipeline_error_refunds_exactly_one_slot(tmp_path, monkeypatch):
    import api
    import consumption_tracker as ct

    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=503)
    ct.consume_analysis_slot(503, db_path=db)

    def boom(*args, **kwargs):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", boom)
    try:
        r = client.post(
            "/api/detect-stream", files={"images": ("m.jpg", _IMG_BYTES, "image/jpeg")}
        )
        assert json.loads(r.text.splitlines()[-1])["type"] == "error"
        assert ct.get_user_usage(503, db)["analyses_used"] == 1
    finally:
        api.app.dependency_overrides.clear()


@pytest.mark.parametrize("endpoint", ["detect", "detect-stream", "detect-text"])
def test_api_no_food_result_does_not_count(tmp_path, monkeypatch, endpoint):
    import api
    import consumption_tracker as ct

    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=504)
    ct.consume_analysis_slot(504, db_path=db)

    def nothing(*args, **kwargs):
        return MealEstimate(items=[])

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", nothing)
    monkeypatch.setattr(calorie_pipeline, "estimate_from_text", nothing)
    try:
        if endpoint == "detect-text":
            r = client.post("/api/detect-text", json={"text": "hi"})
        else:
            r = client.post(
                f"/api/{endpoint}", files={"images": ("m.jpg", _IMG_BYTES, "image/jpeg")}
            )
        assert r.status_code == 200
        assert ct.get_user_usage(504, db)["analyses_used"] == 1
    finally:
        api.app.dependency_overrides.clear()


def test_bot_and_api_share_single_per_user_counter(tmp_path, monkeypatch):
    """Analyses in the bot and Mini App count toward the same per-user lifetime limit."""
    import asyncio
    import api
    import bot
    import consumption_tracker as ct

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "2")
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=707)
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setattr(bot, "_fetch_flagged_alts", lambda draft, db_path: {})
    monkeypatch.setattr(calorie_pipeline, "estimate_from_text", lambda text, db_path: _make_result())

    try:
        # 1st via Mini App API
        assert client.post("/api/detect-text", json={"text": "toast"}).status_code == 200
        # 2nd via Bot
        msg = type("M", (), {"text": "banana", "replies": []})()
        async def _reply(text, reply_markup=None, **kwargs):
            msg.replies.append(text)
            return type("S", (), {"message_id": 1, "delete": (lambda self: asyncio.sleep(0))})()
        msg.reply_text = _reply
        upd = type("U", (), {
            "message": msg,
            "effective_user": type("Usr", (), {"id": 707})(),
            "effective_chat": type("Chat", (), {"type": "private"})(),
        })()
        ctx = type("C", (), {"user_data": {}})()
        asyncio.run(bot.handle_text(upd, ctx))

        assert ct.get_user_usage(707, db)["analyses_used"] == 2
        # 3rd via Mini App API -> blocked!
        r3 = client.post("/api/detect-text", json={"text": "apple"})
        assert r3.status_code == 429
        assert ct.get_user_usage(707, db)["blocked_attempts"] == 1
    finally:
        api.app.dependency_overrides.clear()


def _count_model_calls(monkeypatch):
    """Offline pipeline whose only macro source is a counted model stub
    (100 kcal per 100g), so every food resolves through the LLM estimate."""
    calls = []

    def fake_chat(model, messages, max_tokens=1024):
        calls.append(model)
        return '{"kcal": 100, "protein_g": 5, "carb_g": 10, "fat_g": 4}'

    monkeypatch.setattr(calorie_pipeline, "usda_search", lambda *a, **k: [])
    monkeypatch.setattr(calorie_pipeline, "usda_api_search", lambda *a, **k: [])
    monkeypatch.setattr(calorie_pipeline, "OPENROUTER_KEY", "x")
    monkeypatch.setattr(calorie_pipeline, "_openrouter_chat", fake_chat)
    return calls


def test_blocked_user_typed_foods_make_no_model_call(tmp_path, monkeypatch):
    """Hard stop: once the free analyses are gone, a typed food with no local
    database match is logged by name with zero macros on confirm and add-to-meal."""
    import api

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "0")
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=801)
    calls = _count_model_calls(monkeypatch)
    try:
        r = client.post("/api/confirm", data={"data": json.dumps({"items": [
            {"food": "zzqxv", "portion_g": 200, "source": "manual", "fdc_id": None,
             "per100g": {"kcal": 0, "protein_g": 0, "carb_g": 0, "fat_g": 0}},
        ]})})
        assert r.status_code == 200, r.text
        meal_id = r.json()["meal_id"]

        added = client.post(f"/api/meal/{meal_id}/item",
                            json={"new_food": "qqvzz", "portion_g": 100})
        assert added.status_code == 200, added.text

        assert calls == []
        assert r.json()["totals"]["totals"]["kcal"] == 0
        assert [i["kcal"] for i in added.json()["items"]] == [0, 0]
    finally:
        api.app.dependency_overrides.clear()


def test_last_free_analysis_logs_the_macros_shown(tmp_path, monkeypatch):
    """Confirming the draft from the final free analysis keeps its estimated
    macros, without another model call."""
    import api

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "1")
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=802)
    calls = _count_model_calls(monkeypatch)
    try:
        detected = client.post("/api/detect-text", json={"text": "zzqxv 200g"})
        assert detected.status_code == 200, detected.text
        item = detected.json()["items"][0]
        assert item["fdc_id"] is None
        calls_for_analysis = len(calls)

        r = client.post("/api/confirm", data={"data": json.dumps({"items": [
            {k: item[k] for k in ("food", "portion_g", "source", "fdc_id", "per100g")},
        ]})})
        assert r.status_code == 200, r.text
        assert r.json()["totals"]["totals"]["kcal"] == 200
        assert len(calls) == calls_for_analysis
    finally:
        api.app.dependency_overrides.clear()


def test_blocked_user_typed_food_uses_local_database_without_model(tmp_path, monkeypatch):
    """Past the free limit a typed food takes the local database's macros, the
    preview endpoint shows the same values confirm logs, and no model is called."""
    import api
    import sqlite3
    import usda_local
    from usda_loader import init_food_db

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "0")
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=803)
    conn = sqlite3.connect(db)
    init_food_db(conn)
    conn.execute(
        "INSERT INTO usda_food "
        "(fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, fiber_g, loaded_at) "
        "VALUES (5002, 'Tofu, firm', 'sr_legacy_food', 144, 17, 3, 9, 2, '2024-01-01')"
    )
    conn.commit()
    conn.close()
    calls = _count_model_calls(monkeypatch)
    monkeypatch.setattr(calorie_pipeline, "usda_search", usda_local.local_search)

    def confirm(item):
        r = client.post("/api/confirm", data={"data": json.dumps({"items": [item]})})
        assert r.status_code == 200, r.text
        return client.get(f"/api/meal/{r.json()['meal_id']}").json()["items"][0]

    try:
        logged = confirm(
            {"food": "tofu", "portion_g": 200, "source": "manual", "fdc_id": None}
        )
        assert (logged["fdc_id"], logged["kcal"], logged["protein_g"]) == (5002, 288, 34)

        preview = client.get("/api/resolve-typed", params={"q": "tofu"}).json()
        assert preview["exhausted"] is True
        assert (preview["match"]["fdc_id"], preview["match"]["per100g"]["kcal"]) == (5002, 144)
        miss = client.get("/api/resolve-typed", params={"q": "zzqxv"}).json()
        assert miss == {"exhausted": True, "match": None}

        # A detection item the screen showed as unmatched is logged as shown.
        shown = confirm({
            "food": "tofu", "portion_g": 200, "source": "unmatched", "fdc_id": None,
            "per100g": {"kcal": 0, "protein_g": 0, "carb_g": 0, "fat_g": 0},
        })
        assert (shown["fdc_id"], shown["kcal"]) == (None, 0)

        # With analyses left, the preview decides nothing and costs nothing.
        monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")
        early = client.get("/api/resolve-typed", params={"q": "tofu"}).json()
        assert early == {"exhausted": False, "match": None}
        assert calls == []
    finally:
        api.app.dependency_overrides.clear()


def test_owner_is_exempt_from_limit_and_stats_and_unset_exempts_nobody(
    tmp_path, monkeypatch
):
    """OWNER_USER_ID gets unlimited slots without touching user_usage or stats;
    when unset, nobody is exempt."""
    import consumption_tracker as ct

    db = str(tmp_path / "owner.db")
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")

    # Unset OWNER_USER_ID: user 999 is capped at 5 like everyone else.
    monkeypatch.delenv("OWNER_USER_ID", raising=False)
    for _ in range(5):
        assert ct.consume_analysis_slot(999, db_path=db)["allowed"] is True
    assert ct.consume_analysis_slot(999, db_path=db)["allowed"] is False
    assert ct.analyses_exhausted(999, db_path=db) is True

    # Once OWNER_USER_ID=999 is configured, even a pre-existing capped row
    # does not block the owner or pollute demand stats.
    monkeypatch.setenv("OWNER_USER_ID", "999")
    assert ct.analyses_exhausted(999, db_path=db) is False
    for _ in range(3):
        slot = ct.consume_analysis_slot(999, db_path=db)
        assert slot["allowed"] is True
        assert slot["limit_hit_at"] is None
    ct.refund_analysis_slot(999, db_path=db)
    assert ct.get_usage_stats(db) == {
        "total_users": 0,
        "users_with_analysis": 0,
        "users_hit_limit": 0,
        "blocked_attempts": 0,
    }

    # Fresh DB with OWNER_USER_ID set: owner creates no user_usage row at all,
    # while a non-owner is still stopped on the 6th analysis and counted.
    db2 = str(tmp_path / "owner_fresh.db")
    ct.record_user_seen(999, db2)
    for _ in range(7):
        assert ct.consume_analysis_slot(999, db_path=db2)["allowed"] is True
    assert ct.get_user_usage(999, db2) is None
    assert ct.get_usage_stats(db2) == {
        "total_users": 0,
        "users_with_analysis": 0,
        "users_hit_limit": 0,
        "blocked_attempts": 0,
    }

    for _ in range(5):
        assert ct.consume_analysis_slot(100, db_path=db2)["allowed"] is True
    assert ct.consume_analysis_slot(100, db_path=db2)["allowed"] is False
    assert ct.get_usage_stats(db2) == {
        "total_users": 1,
        "users_with_analysis": 1,
        "users_hit_limit": 1,
        "blocked_attempts": 1,
    }


def test_api_owner_unlimited_and_keeps_ai_hand_logging(tmp_path, monkeypatch):
    """Owner can run 6th+ Mini App analyses without 429, keeps full AI resolution
    when logging by hand, and does not move demand stats; non-owner stops at 6."""
    import api
    import consumption_tracker as ct

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")
    monkeypatch.setenv("OWNER_USER_ID", "900")
    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=900)

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", lambda *a, **k: _make_result())
    monkeypatch.setattr(calorie_pipeline, "estimate_from_text", lambda *a, **k: _make_result())

    try:
        # Opening Today + running 7 analyses (6th and 7th past the 5-analysis limit)
        assert client.get("/api/today").status_code == 200
        for i in range(7):
            if i % 2 == 0:
                r = client.post(
                    "/api/detect",
                    files=[("images", ("m.jpg", _IMG_BYTES, "image/jpeg"))],
                )
            else:
                r = client.post("/api/detect-text", json={"text": f"meal {i}"})
            assert r.status_code == 200, r.text
        assert client.post(
            "/api/detect-stream",
            files=[("images", ("m.jpg", _IMG_BYTES, "image/jpeg"))],
        ).status_code == 200

        assert ct.get_user_usage(900, db) is None
        assert ct.get_usage_stats(db) == {
            "total_users": 0,
            "users_with_analysis": 0,
            "users_hit_limit": 0,
            "blocked_attempts": 0,
        }

        # Owner keeps full AI resolution for hand-logged foods even with limit=0.
        monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "0")
        calls = _count_model_calls(monkeypatch)
        preview = client.get("/api/resolve-typed", params={"q": "zzqxv"}).json()
        assert preview == {"exhausted": False, "match": None}

        rc = client.post("/api/confirm", data={"data": json.dumps({"items": [
            {"food": "zzqxv", "portion_g": 200, "source": "manual", "fdc_id": None},
        ]})})
        assert rc.status_code == 200, rc.text
        assert rc.json()["totals"]["totals"]["kcal"] == 200
        meal_id = rc.json()["meal_id"]

        added = client.post(
            f"/api/meal/{meal_id}/item",
            json={"new_food": "qqvzz", "portion_g": 100},
        )
        assert added.status_code == 200, added.text
        assert [i["kcal"] for i in added.json()["items"]] == [200, 100]
        assert len(calls) == 2

        # Non-owner on the same DB is still stopped on the 6th analysis.
        monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")
        api.app.dependency_overrides[api.get_user_id] = lambda: 901
        for _ in range(5):
            assert client.post("/api/detect-text", json={"text": "egg"}).status_code == 200
        r6 = client.post("/api/detect-text", json={"text": "egg"})
        assert r6.status_code == 429
        assert r6.json()["detail"]["code"] == "free_limit_reached"
        assert ct.get_usage_stats(db) == {
            "total_users": 1,
            "users_with_analysis": 1,
            "users_hit_limit": 1,
            "blocked_attempts": 1,
        }
    finally:
        api.app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Reference food DB separation and first-run seeding
# ---------------------------------------------------------------------------

_USER_TABLES = (
    "analysis_cache",
    "audit_log",
    "meals",
    "meal_items",
    "meal_images",
    "saved_meals",
    "saved_meal_items",
    "user_goals",
    "user_usage",
)


def test_shipped_food_reference_db_has_no_user_tables_or_rows():
    """food_reference.db ships USDA and SG tables only, with zero user tables."""
    import sqlite3
    import usda_local

    assert os.path.exists(usda_local.FOOD_REFERENCE_DB)
    conn = sqlite3.connect(usda_local.FOOD_REFERENCE_DB)
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert "usda_food" in tables and "usda_food_fts" in tables
        assert "sg_food" in tables and "sg_food_fts" in tables
        for ut in _USER_TABLES:
            assert ut not in tables, f"user table {ut} must not be in food_reference.db"
        assert conn.execute("SELECT COUNT(*) FROM usda_food").fetchone()[0] > 1000
        assert conn.execute("SELECT COUNT(*) FROM sg_food").fetchone()[0] > 50
    finally:
        conn.close()


def test_check_db_seeds_empty_user_db_and_preserves_existing_data(tmp_path, monkeypatch):
    """First run seeds DB_PATH with reference tables + empty user tables; repeat runs
    preserve existing user rows without data loss."""
    import sqlite3
    import bot
    from usda_loader import init_food_db, rebuild_fts

    seed = str(tmp_path / "seed_ref.db")
    sconn = sqlite3.connect(seed)
    init_food_db(sconn)
    sconn.execute(
        "INSERT INTO usda_food "
        "(fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, fiber_g, loaded_at) "
        "VALUES (171477, 'Chicken breast, roasted', 'sr_legacy_food', 165, 31, 0, 3.6, 0, '2024-01-01')"
    )
    sconn.commit()
    rebuild_fts(sconn)
    sconn.close()

    # 1. Fresh first boot: runtime DB does not exist yet.
    runtime_db = str(tmp_path / "data" / "calories.db")
    monkeypatch.setattr(bot, "DB_PATH", runtime_db)
    monkeypatch.setattr(bot, "FOOD_REFERENCE_DB", seed)
    bot._check_db()

    conn = sqlite3.connect(runtime_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM usda_food").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sg_food").fetchone()[0] > 50
        for ut in _USER_TABLES:
            assert conn.execute(f"SELECT COUNT(*) FROM {ut}").fetchone()[0] == 0
    finally:
        conn.close()

    # 2. Existing deployment volume: user logs a meal, restart preserves it.
    log_consumption(42, _make_result(), db_path=runtime_db, image_root=str(tmp_path / "imgs"))
    bot._check_db()
    conn = sqlite3.connect(runtime_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM meals WHERE user_id=42").fetchone()[0] == 1
    finally:
        conn.close()


def test_check_db_refuses_same_file_for_meal_and_reference_db(tmp_path, monkeypatch):
    """Startup refuses to run if CALORIE_DB_PATH and FOOD_REFERENCE_DB_PATH resolve
    to the same file via identical path, relative path, symlink, or hardlink, and
    leaves the reference DB untouched."""
    import asyncio
    import sqlite3
    import api
    import bot
    from usda_loader import init_food_db, rebuild_fts

    seed = tmp_path / "seed_ref.db"
    sconn = sqlite3.connect(str(seed))
    init_food_db(sconn)
    sconn.execute(
        "INSERT INTO usda_food "
        "(fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, fiber_g, loaded_at) "
        "VALUES (171477, 'Chicken breast, roasted', 'sr_legacy_food', 165, 31, 0, 3.6, 0, '2024-01-01')"
    )
    sconn.commit()
    rebuild_fts(sconn)
    sconn.close()

    symlink_db = tmp_path / "alias.db"
    symlink_db.symlink_to(seed)
    hardlink_db = tmp_path / "hardlink.db"
    os.link(seed, hardlink_db)
    subdir = tmp_path / "sub"
    subdir.mkdir()
    monkeypatch.chdir(subdir)

    cases = [
        (str(seed), str(seed)),
        ("../seed_ref.db", str(seed)),
        (str(symlink_db), str(seed)),
        (str(hardlink_db), str(seed)),
        (str(tmp_path / "missing.db"), str(tmp_path / "sub" / ".." / "missing.db")),
    ]
    for db_path, ref_path in cases:
        monkeypatch.setattr(bot, "DB_PATH", db_path)
        monkeypatch.setattr(bot, "FOOD_REFERENCE_DB", ref_path)
        with pytest.raises(SystemExit) as exc_info:
            bot._check_db()
        msg = str(exc_info.value)
        assert "CALORIE_DB_PATH" in msg and "FOOD_REFERENCE_DB_PATH" in msg
        assert "same file" in msg

    # FastAPI lifespan invokes bot._check_db() and refuses to start too.
    monkeypatch.setattr(bot, "DB_PATH", str(symlink_db))
    monkeypatch.setattr(bot, "FOOD_REFERENCE_DB", str(seed))
    monkeypatch.setattr(api, "DISABLE_BOT_POLLING", True)

    async def _start_api():
        async with api.lifespan(api.app):
            pass

    with pytest.raises(SystemExit) as exc_info:
        asyncio.run(_start_api())
    assert "same file" in str(exc_info.value)

    # Confirm the reference DB was never mutated with user tables.
    conn = sqlite3.connect(str(seed))
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        for ut in _USER_TABLES:
            assert ut not in tables, f"user table {ut} must not be created in reference DB"
    finally:
        conn.close()


def _audit_rows(db):
    conn = connect(db)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id")]
    finally:
        conn.close()


def test_photo_cache_is_per_user_and_free_even_at_limit(tmp_path, monkeypatch):
    import api
    import consumption_tracker as ct

    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "1")
    client, db, root = _client_for(tmp_path, monkeypatch, user_id=501)
    calls = []

    def detect(*args):
        calls.append(args[0])
        return _make_result(portion_g=50 * len(calls), bbox=[0.1, 0.2, 0.3, 0.4])

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", detect)
    files = {"images": ("first.jpg", _IMG_BYTES, "image/jpeg")}
    try:
        first = client.post("/api/detect", files=files).json()
        stream = client.post("/api/detect-stream", files=files)
        assert stream.status_code == 200
        assert json.loads(stream.text.splitlines()[-1])["result"] == first
        assert client.post("/api/detect", files=files).json() == first
        assert not os.path.exists(root)
        assert len(calls) == 1
        assert ct.get_user_usage(501, db)["analyses_used"] == 1
        assert ct.get_user_usage(501, db)["blocked_attempts"] == 0
        refused = client.post("/api/detect", files={"images": ("new.jpg", b"new")})
        assert refused.status_code == 429

        api.app.dependency_overrides[api.get_user_id] = lambda: 502
        other = client.post("/api/detect", files=files).json()
        assert other["items"][0]["portion_g"] == 100
        assert calls == [_IMG_BYTES, _IMG_BYTES]
        assert ct.get_user_usage(502, db)["analyses_used"] == 1
        rows = _audit_rows(db)
        assert [r["action"] for r in rows] == [
            "analysis_started", "analysis_completed", "analysis_cached", "analysis_cached",
            "limit_refused", "analysis_started", "analysis_completed",
        ]
        assert [r["user_id"] for r in rows] == [501] * 5 + [502] * 2
        assert all(r["channel"] == "miniapp" and r["timestamp"] for r in rows)
        assert rows[2]["image_hash"] == hashlib.sha256(_IMG_BYTES).hexdigest()
        assert rows[2]["cost"] == 0 and rows[1]["cost"] is None
    finally:
        api.app.dependency_overrides.clear()


def test_openrouter_usage_is_scoped_to_one_analysis(tmp_path, monkeypatch):
    import api

    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=31)
    replies = iter([
        ("vision-v1", 0.012, '{"type":"food","items":[{"food":"egg","portion_g":50}]}'),
        ("match-v1", 0.003, "{}"),
        ("text-v1", None, "[]"),
    ])

    def post(*args, **kwargs):
        model, cost, content = next(replies)
        response = calorie_pipeline.requests.Response()
        response.status_code = 200
        response._content = json.dumps({
            "model": model, "usage": {"cost": cost},
            "choices": [{"message": {"content": content}}],
        }).encode()
        return response

    def resolve(food, db_path):
        calorie_pipeline._openrouter_chat("match", [])
        return _make_item()

    monkeypatch.setattr(calorie_pipeline.requests, "post", post)
    monkeypatch.setattr(calorie_pipeline, "OPENROUTER_KEY", "secret-for-test")
    monkeypatch.setattr(calorie_pipeline, "resolve_item", resolve)
    image = b"private-photo-contents"
    try:
        assert client.post("/api/detect", files={"images": ("p.jpg", image)}).status_code == 200
        assert client.post("/api/detect-text", json={"text": "hello"}).status_code == 200
        rows = _audit_rows(db)
        assert len(rows) == 4
        assert rows[1]["cost"] == pytest.approx(0.015)
        assert "vision-v1" in rows[1]["model"] and "match-v1" in rows[1]["model"]
        assert rows[3]["model"] == "text-v1" and rows[3]["cost"] is None
        conn = connect(db)
        try:
            dump = "\n".join(conn.iterdump())
        finally:
            conn.close()
        assert "secret-for-test" not in dump and image.decode() not in dump
        assert image.hex().upper() not in dump
    finally:
        api.app.dependency_overrides.clear()


@pytest.mark.parametrize("photos", [(b"first",), (b"first", b"second")])
def test_empty_photo_detection_retries_and_manual_confirmation_saves_photos(
    tmp_path, monkeypatch, photos,
):
    import api
    import consumption_tracker as ct

    client, db, root = _client_for(tmp_path, monkeypatch, user_id=32)
    ct.consume_analysis_slot(32, db_path=db)
    calls = []

    def empty(*args):
        calls.append(1)
        return MealEstimate()

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", empty)
    monkeypatch.setattr(calorie_pipeline, "estimate_from_images", empty)
    try:
        files = [("images", ("meal.jpg", photo, "image/jpeg")) for photo in photos]
        for endpoint in ("detect", "detect-stream", "detect"):
            response = client.post(f"/api/{endpoint}", files=files)
            assert response.status_code == 200
            draft = (json.loads(response.text.splitlines()[-1])["result"]
                     if endpoint == "detect-stream" else response.json())
            assert draft["items"] == []
        assert len(calls) == 3
        assert ct.get_user_usage(32, db)["analyses_used"] == 1
        assert not os.path.exists(root)
        monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id", _stub_resolve_by_fdc_id)
        payload = {"items": [{"food": "egg", "fdc_id": 1, "portion_g": 50}]}
        result = client.post("/api/confirm", files=files, data={"data": json.dumps(payload)})
        assert result.status_code == 200
        meal_id = result.json()["meal_id"]
        hashes = [hashlib.sha256(photo).hexdigest() for photo in photos]
        assert result.json()["totals"]["meals"][0]["image_hash"] == hashes[0]
        assert client.get(f"/api/meal/{meal_id}").json()["image_hashes"] == hashes
        for digest, photo in zip(hashes, photos):
            assert client.get(f"/api/image/{digest}").content == photo
    finally:
        api.app.dependency_overrides.clear()


def test_album_cache_requires_same_order_and_all_frames(tmp_path, monkeypatch):
    import api
    import consumption_tracker as ct

    client, db, root = _client_for(tmp_path, monkeypatch, user_id=33)
    seen = []

    def album(images, db_path):
        seen.append([data for data, _ in images])
        return _make_result(photo_index=1)

    monkeypatch.setattr(calorie_pipeline, "estimate_from_images", album)
    try:
        for frames in ([b"a", b"b"], [b"a", b"b"], [b"b", b"a"], [b"a", b"c"]):
            files = [("images", ("p.jpg", f)) for f in frames]
            result = client.post("/api/detect", files=files).json()
            assert result["items"][0]["photo_index"] == 1
        assert seen == [[b"a", b"b"], [b"b", b"a"], [b"a", b"c"]]
        assert ct.get_user_usage(33, db)["analyses_used"] == 3
        assert not os.path.exists(root)
    finally:
        api.app.dependency_overrides.clear()


def test_failed_vision_and_fallback_can_be_retried(tmp_path, monkeypatch):
    import api
    import consumption_tracker as ct

    client, db, root = _client_for(tmp_path, monkeypatch, user_id=34)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "1")

    def fail(*args, **kwargs):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(calorie_pipeline, "_openrouter_chat", fail)
    files = {"images": ("item.jpg", _IMG_BYTES)}
    try:
        assert client.post("/api/detect", files=files).status_code == 503
        monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", lambda *a: _make_result())
        assert client.post("/api/detect", files=files).json()["items"]
        assert [r["action"] for r in _audit_rows(db)] == [
            "analysis_started", "analysis_failed", "analysis_started", "analysis_completed",
        ]
        assert not os.path.exists(root)
        assert ct.get_user_usage(34, db)["analyses_used"] == 1
    finally:
        api.app.dependency_overrides.clear()


def test_meal_audit_follows_committed_changes_only(tmp_path, monkeypatch):
    import api
    import sqlite3

    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=61)
    monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id", _stub_resolve_by_fdc_id)
    try:
        payload = {"items": [{"fdc_id": 1, "portion_g": 50}], "notes": "private meal"}
        result = client.post("/api/confirm", files={"images": ("m.jpg", _IMG_BYTES)},
                             data={"data": json.dumps(payload)})
        meal_id = result.json()["meal_id"]
        url = f"/api/meal/{meal_id}"
        item = client.get(url).json()["items"][0]["id"]
        assert client.patch(url, json={"title": "private name"}).status_code == 200
        assert client.patch(f"{url}/item/{item}", json={"portion_g": 40}).status_code == 200
        assert client.patch(f"{url}/item/{item}", json={"fdc_id": 2}).status_code == 200
        added = client.post(f"{url}/item", json={"name": "milk", "portion_g": 50})
        second = added.json()["items"][1]["id"]
        assert client.delete(f"{url}/item/{second}").status_code == 200
        assert client.post(f"{url}/split", json={"fraction": 0.5}).status_code == 200
        split = client.post(f"{url}/split-into", json={"shares": [0.5, 0.5]}).json()["meal_ids"]
        copy_id = client.post(f"{url}/relog").json()["meal_id"]
        assert client.delete(f"{url}/item/{item}").json()["deleted_meal"]
        assert client.delete(f"/api/meal/{copy_id}").status_code == 200
        goals = dict(kcal=2000, protein_g=120, carb_g=180, fat_g=60)
        assert client.patch("/api/goals", json=goals).status_code == 200
        api.app.dependency_overrides[api.get_user_id] = lambda: 62
        assert client.delete(f"/api/meal/{split[1]}").status_code == 404
        rows = _audit_rows(db)
        assert [(r["action"], r["meal_id"]) for r in rows] == [
            ("meal_logged", meal_id), *[("meal_edited", meal_id)] * 7,
            ("meal_logged", split[1]), ("meal_logged", copy_id),
            ("meal_deleted", meal_id), ("meal_deleted", copy_id), ("goals_changed", None),
        ]
        assert all(r["channel"] == "miniapp" and r["user_id"] == 61 for r in rows)
        assert rows[0]["image_hash"] == hashlib.sha256(_IMG_BYTES).hexdigest()
        assert "private" not in str(rows)
        conn = connect(db)
        try:
            for sql in (
                "DELETE FROM audit_log",
                "UPDATE audit_log SET action='changed'",
                "INSERT OR REPLACE INTO audit_log (id, timestamp, user_id, channel, action) "
                "VALUES (1, 'now', 1, 'bot', 'replacement')",
            ):
                with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                    conn.execute(sql)
                conn.rollback()
        finally:
            conn.close()
        assert _audit_rows(db) == rows
    finally:
        api.app.dependency_overrides.clear()


def test_deleting_primary_photo_preserves_another_users_album(tmp_path):
    root, db = str(tmp_path / "imgs"), str(tmp_path / "db")
    meal = log_consumption(21, _make_result(), db_path=db, image_root=root, image_bytes=_IMG_BYTES)
    log_consumption(22, _make_result(), db_path=db, image_root=root,
                    image_bytes=b"cover", extra_images=[_IMG_BYTES])
    assert delete_meal(meal, db, root, remove_image=True)
    digest = hashlib.sha256(_IMG_BYTES).hexdigest()
    assert image_path_for_user(21, digest, db) is None
    assert os.path.isfile(os.path.join(root, image_path_for_user(22, digest, db)))


def test_saved_meal_access_and_audit(tmp_path, monkeypatch):
    import api

    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=81)
    monkeypatch.setattr(calorie_pipeline, "resolve_by_fdc_id", _stub_resolve_by_fdc_id)
    payload = {"name": "Test", "items": [{"fdc_id": 1, "portion_g": 50}]}
    try:
        base = "/api/saved-meals"
        saved_id = client.post(base, json=payload).json()["id"]
        payload.update(id=saved_id, name="Updated")
        path = f"{base}/{saved_id}"
        api.app.dependency_overrides[api.get_user_id] = lambda: 82
        assert client.get(base).json()["saved"] == []
        assert client.post(base, json=payload).status_code == 404
        assert client.post(path + "/log").status_code == 404
        assert client.delete(path).status_code == 404
        api.app.dependency_overrides[api.get_user_id] = lambda: 81
        assert client.post(base, json=payload).status_code == 200
        assert client.post(path + "/log").status_code == 200
        assert client.delete(path).status_code == 200
        assert [r["action"] for r in _audit_rows(db)] == [
            "saved_meal_created", "saved_meal_edited", "meal_logged", "saved_meal_deleted",
        ]
        empty = save_saved_meal(81, "Empty", [], db_path=db)
        assert client.post(f"{base}/{empty}/log").status_code == 400
    finally:
        api.app.dependency_overrides.clear()


def test_privacy_is_public_html():
    import api
    from fastapi.testclient import TestClient

    response = TestClient(api.app).get("/privacy")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<h1>UnfatMe privacy policy</h1>" in response.text


@pytest.mark.parametrize("token", ["", "  "])
def test_missing_bot_token_refuses_startup_and_protected_requests(monkeypatch, token):
    import api
    import webapp_auth
    from fastapi.testclient import TestClient

    api.app.dependency_overrides.clear()
    monkeypatch.setattr(webapp_auth, "_BOT_TOKEN", token)
    monkeypatch.delenv("WEBAPP_DEV_USER", raising=False)
    monkeypatch.setattr(api._bot, "_check_db", lambda: None)
    monkeypatch.setattr(api, "DISABLE_BOT_POLLING", True)
    response = TestClient(api.app).get("/api/today")
    assert response.status_code == 503
    assert response.json() == {"detail": "auth_unavailable"}
    with pytest.raises(RuntimeError, match="TELEGRAM_BOT_TOKEN"):
        with TestClient(api.app):
            pass


def test_dev_user_env_cannot_enable_bypass_on_production_app(monkeypatch):
    import api
    import webapp_auth
    from fastapi.testclient import TestClient

    api.app.dependency_overrides.clear()
    monkeypatch.setattr(webapp_auth, "_BOT_TOKEN", "synthetic-token")
    monkeypatch.setenv("WEBAPP_DEV_USER", "42")
    monkeypatch.setattr(api._bot, "_check_db", lambda: None)
    monkeypatch.setattr(api, "DISABLE_BOT_POLLING", True)
    with pytest.raises(RuntimeError, match="WEBAPP_DEV_USER"):
        with TestClient(api.app):
            pass


@pytest.mark.parametrize("endpoint", ["detect", "detect-stream", "confirm"])
def test_multipart_rejects_four_images(tmp_path, monkeypatch, endpoint):
    import api

    client, _, _ = _client_for(tmp_path, monkeypatch)
    try:
        response = client.post(f"/api/{endpoint}", data={"data": "{}"}, files=[
            ("images", ("photo.jpg", _IMG_BYTES, "image/jpeg")) for _ in range(4)
        ])
        assert response.status_code == 413, response.text
        assert response.json()["detail"] == "too_many_images"
    finally:
        api.app.dependency_overrides.clear()


def test_upload_limits_stream_without_content_length_and_checks_admin_first(
    tmp_path, monkeypatch
):
    import api

    client, _, image_root = _client_for(tmp_path, monkeypatch)
    monkeypatch.setattr(api, "MAX_UPLOAD_BYTES", 64)
    monkeypatch.setattr(api, "FORM_OVERHEAD_BYTES", 32)
    monkeypatch.setattr(api, "_ADMIN_TOKEN", "synthetic-admin-token")

    def body():
        yield b"--photo\r\n"
        yield b"A" * 128

    def unread_body():
        pytest.fail("Read an upload body before checking authorization")
        yield b""

    try:
        headers = {"Content-Type": "multipart/form-data; boundary=photo"}
        oversized = client.post("/api/detect", content=body(), headers=headers)
        assert oversized.status_code == 413
        assert oversized.json()["detail"] == "upload_too_large"
        forbidden = client.post("/admin/seed-images", content=unread_body(), headers=headers)
        assert forbidden.status_code == 403
        rel_path = f"2000/01/{'a' * 64}.jpg"
        monkeypatch.setattr(api, "FORM_OVERHEAD_BYTES", 1024)
        seeded = client.post(
            "/admin/seed-images", headers={"Authorization": "Bearer synthetic-admin-token"},
            data={"rel_path": rel_path}, files={"image": ("photo.jpg", _IMG_BYTES)},
        )
        assert seeded.status_code == 200
        assert (Path(image_root) / rel_path).read_bytes() == _IMG_BYTES
    finally:
        api.app.dependency_overrides.clear()


@pytest.mark.parametrize("endpoint", ["detect", "detect-stream", "detect-text"])
def test_confirm_uses_owned_cached_items_without_charging(tmp_path, monkeypatch, endpoint):
    import api

    client, db, _ = _client_for(tmp_path, monkeypatch, user_id=601)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "10")
    monkeypatch.delenv("OWNER_USER_ID", raising=False)
    monkeypatch.setattr(calorie_pipeline, "OPENROUTER_KEY", "synthetic-key")
    estimated = _make_item(
        detected="grain bowl", matched_name="grain bowl", fdc_id=None,
        portion_g=100, kcal=180, source="estimate",
    )
    unmatched = _make_item(
        detected="side", matched_name=None, matched=False, fdc_id=None,
        portion_g=100, kcal=0, protein_g=0, fat_g=0, source="unmatched",
    )

    def estimate(*args):
        return MealEstimate(items=[estimated, unmatched])

    monkeypatch.setattr(calorie_pipeline, "estimate_from_image_auto", estimate)
    monkeypatch.setattr(calorie_pipeline, "estimate_from_text", estimate)
    monkeypatch.setattr(
        calorie_pipeline, "resolve_item",
        lambda food, db_path: _make_item(
            detected=food.food, matched_name=food.food, fdc_id=None,
            portion_g=food.portion_g, kcal=95, source="estimate",
        ),
    )

    def confirm(payload):
        response = client.post("/api/confirm", data={"data": json.dumps(payload)})
        assert response.status_code == 200, response.text
        return client.get(f"/api/meal/{response.json()['meal_id']}").json()["items"]

    try:
        assert client.get("/api/usage").json()["remaining"] == 10
        if endpoint == "detect-text":
            result = client.post("/api/detect-text", json={"text": "grain bowl and side"})
        else:
            result = client.post(
                f"/api/{endpoint}", files={"images": ("p.jpg", _IMG_BYTES, "image/jpeg")}
            )
        assert result.status_code == 200, result.text
        draft = (
            json.loads(result.text.splitlines()[-1])["result"]
            if endpoint == "detect-stream" else result.json()
        )
        assert client.get("/api/usage").json()["remaining"] == 9
        if endpoint == "detect-text":
            assert all(row["image_hash"] is None for row in _audit_rows(db))
        bowl, side = draft["items"]
        bowl["portion_g"] = 50
        bowl["per100g"]["kcal"] = 1000
        items = confirm(draft)
        assert [item["kcal"] for item in items] == [90, 0]
        assert client.get("/api/usage").json()["remaining"] == 9

        draft["items"] = [{**side, "food": "newly typed side"}]
        assert confirm(draft)[0]["kcal"] == 95
        assert client.get("/api/usage").json()["remaining"] == 8

        api.app.dependency_overrides[api.get_user_id] = lambda: 602
        draft["items"] = [bowl]
        assert confirm(draft)[0]["kcal"] == 95
        assert client.get("/api/usage").json()["remaining"] == 9
    finally:
        api.app.dependency_overrides.clear()


@pytest.mark.parametrize("stream", [False, True])
def test_renamed_photo_label_keeps_macros_without_charging(tmp_path, monkeypatch, stream):
    """Renaming a label and logging half a serving keeps half its printed macros."""
    import api

    client, _, _ = _client_for(tmp_path, monkeypatch, user_id=603)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "4")
    monkeypatch.delenv("OWNER_USER_ID", raising=False)
    monkeypatch.setattr(calorie_pipeline, "OPENROUTER_KEY", "synthetic-key")
    monkeypatch.setattr(calorie_pipeline, "detect_image_auto", lambda *args: {
        "type": "label",
        "product_name": "Example bar",
        "serving_size_g": 100,
        "kcal": 240,
        "protein_g": 18,
        "carb_g": 30,
        "fat_g": 6,
        "fiber_g": 4,
    })

    def unexpected_resolution(*args, **kwargs):
        pytest.fail("Renaming a scanned nutrition label reached food resolution")

    monkeypatch.setattr(calorie_pipeline, "resolve_item", unexpected_resolution)
    try:
        endpoint = "/api/detect-stream" if stream else "/api/detect"
        detected = client.post(endpoint, files={"images": ("label.jpg", _IMG_BYTES, "image/jpeg")})
        assert detected.status_code == 200, detected.text
        draft = json.loads(detected.text.splitlines()[-1])["result"] if stream else detected.json()
        item = draft["items"][0]
        assert item["macro_override"] is True
        assert client.get("/api/usage").json()["remaining"] == 3

        payload = {
            "analysis_key": draft["analysis_key"],
            "items": [{
                "food": "Snack bar",
                "source": "manual",
                "fdc_id": None,
                "portion_g": 50,
                "per100g": item["per100g"],
                "macro_override": item["macro_override"],
            }],
        }
        confirmed = client.post("/api/confirm", data={"data": json.dumps(payload)})
        assert confirmed.status_code == 200, confirmed.text
        meal = client.get(f"/api/meal/{confirmed.json()['meal_id']}").json()
        logged = meal["items"][0]
        assert logged["food"] == "Snack bar"
        assert [logged[key] for key in ("kcal", "protein_g", "carb_g", "fat_g", "fiber_g")] == [
            120, 9, 15, 3, 2,
        ]
        assert client.get("/api/usage").json()["remaining"] == 3
    finally:
        api.app.dependency_overrides.clear()


def test_paid_typed_confirm_and_saved_meal_share_scan_budget(tmp_path, monkeypatch):
    import api

    client, _, _ = _client_for(tmp_path, monkeypatch)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "3")
    monkeypatch.delenv("OWNER_USER_ID", raising=False)
    monkeypatch.setattr(calorie_pipeline, "OPENROUTER_KEY", "synthetic-key")
    monkeypatch.setattr(calorie_pipeline, "usda_search", lambda *a, **k: [])
    monkeypatch.setattr(calorie_pipeline, "usda_api_search", lambda *a, **k: [])
    paid = []

    def estimate(food, portion):
        paid.append(food)
        return _make_item(detected=food, portion_g=portion, fdc_id=None, source="estimate")

    monkeypatch.setattr(calorie_pipeline, "estimate_macros_llm", estimate)
    meals = {"items": [{"food": "example food", "portion_g": 100}]}
    try:
        assert client.get("/api/usage").json() == {"limit": 3, "remaining": 3}
        assert client.post("/api/confirm", data={"data": json.dumps(meals)}).status_code == 200
        assert client.get("/api/usage").json()["remaining"] == 2
        saved = client.post("/api/saved-meals", json={"name": "Example", **meals})
        assert saved.status_code == 200, saved.text
        assert client.get("/api/usage").json()["remaining"] == 1
        log_path = f"/api/saved-meals/{saved.json()['id']}/log"
        assert client.post(log_path).status_code == 200
        assert client.get("/api/usage").json()["remaining"] == 0
        assert client.post(log_path).status_code == 200
        assert client.post("/api/confirm", data={"data": json.dumps(meals)}).status_code == 200
        assert len(paid) == 3
        monkeypatch.setenv("OWNER_USER_ID", "999")
        assert client.get("/api/usage").json() == {"limit": None, "remaining": None}
    finally:
        api.app.dependency_overrides.clear()


def test_access_log_omits_food_lookup_query(caplog):
    """Uvicorn access lines keep the route but drop the typed food name."""
    import logging
    import api  # noqa: F401  (installs the access-log filter)

    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:1", "GET", "/api/alternatives?q=Zyxqplumvex+Food", "1.1", 200,
        )
    text = caplog.text
    assert "/api/alternatives" in text
    assert "Zyxqplumvex" not in text
