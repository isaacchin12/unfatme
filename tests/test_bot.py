"""
Bot layer tests: keyboard builders, ui helpers, and callback_data length.

No live Telegram API calls. Tests exercise render_review, render_item_menu,
_unmatched, and pure logic that runs without a bot token or real database.

IMPORTANT: env vars must be set before importing bot, because bot.py reads
them at module level. The setdefault calls below run before `import bot`.
"""

import sys
import os
import uuid
import asyncio
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock

import pytest

# Make the project root importable regardless of how pytest is invoked.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Set required env vars before importing bot so module-level reads succeed.
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test_token")
os.environ.setdefault("OPENROUTER_API_KEY", "test_key")
os.environ.setdefault("CALORIE_DB_PATH", "/tmp/test_bot_cal.db")

import bot  # noqa: E402 -- intentional: must follow env-var setup above
from calorie_pipeline import MealEstimate, ResolvedItem


# ---------------------------------------------------------------------------
# Shared helper
# ---------------------------------------------------------------------------

def _make_item(**kwargs) -> ResolvedItem:
    defaults = dict(
        detected="egg",
        portion_g=50,
        confidence=0.9,
        matched_name="Egg",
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


# ---------------------------------------------------------------------------
# Test 7: Empty draft -- Confirm absent, Cancel present
# ---------------------------------------------------------------------------

def test_empty_draft_keyboard_no_confirm():
    draft = MealEstimate(items=[])
    kb = bot.render_review(draft, "testdraft")
    all_buttons = [btn.text for row in kb.inline_keyboard for btn in row]
    assert not any("Confirm" in b for b in all_buttons)
    assert any("Add" in b for b in all_buttons)
    assert any("Cancel" in b for b in all_buttons)


# ---------------------------------------------------------------------------
# Test 8: Non-empty draft -- one edit button per item + Confirm + Cancel
# ---------------------------------------------------------------------------

def test_nonempty_draft_has_edit_and_confirm():
    draft = MealEstimate(items=[_make_item(), _make_item(detected="toast", fdc_id=2)])
    kb = bot.render_review(draft, "testdraft")
    all_buttons = [btn.text for row in kb.inline_keyboard for btn in row]
    # One edit button per item
    edit_buttons = [b for b in all_buttons if b.startswith("✏️")]
    assert len(edit_buttons) == 2
    assert any("Confirm" in b for b in all_buttons)
    assert any("Cancel" in b for b in all_buttons)


# ---------------------------------------------------------------------------
# Test 8b: render_item_menu -- exposes all five actions + Back
# ---------------------------------------------------------------------------

def test_item_menu_has_five_actions():
    draft = MealEstimate(items=[_make_item()])
    header, kb = bot.render_item_menu(draft, "did123", 0)
    all_buttons = [btn.text for row in kb.inline_keyboard for btn in row]
    assert any("Portion" in b for b in all_buttons)
    assert any("Swap" in b for b in all_buttons)
    assert any("Alternatives" in b for b in all_buttons)
    assert any("calories" in b.lower() for b in all_buttons)
    assert any("Remove" in b for b in all_buttons)
    assert any("Back" in b for b in all_buttons)


# ---------------------------------------------------------------------------
# Test 8c: _unmatched -- returns indices with matched=False
# ---------------------------------------------------------------------------

def test_unmatched_returns_correct_indices():
    draft = MealEstimate(items=[
        _make_item(matched=True, source="usda"),
        _make_item(matched=False, source="unmatched", fdc_id=None, matched_name=None),
        _make_item(matched=True, source="estimate", fdc_id=None, matched_name="x (est)"),
    ])
    unmatched = bot._unmatched(draft)
    # Only item 1 has matched=False
    assert unmatched == [1]


# ---------------------------------------------------------------------------
# Test 9: /week zero-fill -- days without data report 0 kcal
# ---------------------------------------------------------------------------

def test_week_zero_fill():
    rows = [{"local_date": "2024-03-12", "kcal": 1800}]
    by_date = {r["local_date"]: r for r in rows}

    now = datetime(2024, 3, 15, 12, 0, tzinfo=timezone.utc)
    days = [
        (now - timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(6, -1, -1)
    ]
    kcal_by_day = {d: by_date.get(d, {}).get("kcal", 0) for d in days}

    assert kcal_by_day["2024-03-12"] == 1800
    assert all(kcal_by_day[d] == 0 for d in days if d != "2024-03-12")


# ---------------------------------------------------------------------------
# Test 10: callback_data fits within Telegram's 64-byte limit
# ---------------------------------------------------------------------------

def test_describe_recent_meal():
    # Multi-item meal: top-calorie item should appear on the second line.
    meal = {
        "id": 5,
        "local_date": "2026-06-27",
        "total_kcal": 650,
        "items": [
            {"matched_name": "Rice",           "detected": "rice",           "kcal": 200},
            {"matched_name": "Fried chicken",  "detected": "fried chicken",  "kcal": 420},
            {"matched_name": "Salad",          "detected": "salad",          "kcal": 30},
        ],
    }
    out = bot.describe_recent_meal(meal)
    assert out.startswith("#5  2026-06-27  650 kcal")
    assert "Fried chicken" in out
    assert "420 kcal" in out
    # Rice and Salad should not appear
    assert "Rice" not in out
    assert "Salad" not in out

    # Meal with no items falls back to bare line (no crash, no item line).
    bare = bot.describe_recent_meal({"id": 9, "local_date": "2026-06-27", "total_kcal": 300})
    assert bare == "#9  2026-06-27  300 kcal"
    assert "🍴" not in bare

    # matched_name absent -- falls back to detected.
    only_detected = {
        "id": 3,
        "local_date": "2026-06-27",
        "total_kcal": 100,
        "items": [{"matched_name": None, "detected": "mystery food", "kcal": 100}],
    }
    d = bot.describe_recent_meal(only_detected)
    assert "mystery food" in d


def test_callback_data_fits_64_bytes():
    did = uuid.uuid4().hex[:12]  # 12 hex chars, as used in bot.py

    for cb in [
        f"item:{did}:9",
        f"port:{did}:9",
        f"swap:{did}:9",
        f"kcal:{did}:9",
        f"rm:{did}:9",
        f"alts:{did}:9",
        f"back:{did}",
        f"ok:{did}",
        f"no:{did}",
        f"add:{did}",
        f"del:99999999",
        f"pick:{did}:9:99999999",  # longest realistic pick callback
        # split actions
        f"splmenu:{did}",
        f"splm:{did}:4",           # preset ÷4
        f"splc:{did}",
        f"spli:{did}",
        f"splr:{did}",
        f"splx:{did}",
        f"shitem:{did}:9",         # per-item share, idx up to 9
    ]:
        assert len(cb.encode()) <= 64, f"Too long ({len(cb.encode())}): {cb!r}"


# ---------------------------------------------------------------------------
# Album batching: stubs for the Telegram objects handle_photo touches
# ---------------------------------------------------------------------------

class _FakeFile:
    def __init__(self, data: bytes):
        self._data = data

    async def download_as_bytearray(self):
        return bytearray(self._data)


class _FakePhotoSize:
    def __init__(self, data: bytes):
        self._data = data

    async def get_file(self):
        return _FakeFile(self._data)


class _FakeMessage:
    """Stands in for both incoming and bot-sent messages."""
    _counter = 0

    def __init__(self, photo_data: bytes = b"", media_group_id=None, text: str = ""):
        self.photo = [_FakePhotoSize(photo_data)] if photo_data else []
        self.media_group_id = media_group_id
        self.text = text
        self.replies = []
        self.reply_markups = []

    async def reply_text(self, text, reply_markup=None, **kwargs):
        _FakeMessage._counter += 1
        sent = _FakeMessage()
        sent.message_id = _FakeMessage._counter
        sent.text = text
        self.replies.append(text)
        self.reply_markups.append(reply_markup)
        return sent

    async def delete(self):
        return None


class _FakeUpdate:
    def __init__(self, message, user_id: int = 1):
        self.message = message
        self.effective_user = type("U", (), {"id": user_id})()
        self.effective_chat = type("C", (), {"id": user_id, "type": "private"})()


class _FakeContext:
    def __init__(self):
        self.user_data = {}
        self.args = []
        self.bot = type(
            "B",
            (),
            {
                "edit_message_text": self._noop,
                "send_message": self._noop,
            },
        )()

    async def _noop(self, *args, **kwargs):
        return _FakeMessage()


def _photo_update(data: bytes, media_group_id=None, user_id: int = 1):
    return _FakeUpdate(_FakeMessage(data, media_group_id), user_id=user_id)


def _text_update(text: str, user_id: int = 1):
    return _FakeUpdate(_FakeMessage(text=text), user_id=user_id)


# ---------------------------------------------------------------------------
# Test 11: single (non-album) food photo routes detect_image_auto -> resolve,
# one draft, no album path
# ---------------------------------------------------------------------------

def test_single_photo_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "40")
    monkeypatch.delenv("OWNER_USER_ID", raising=False)
    calls = {"auto": 0, "resolve": 0, "multi": 0}

    def fake_auto(image_bytes, media_type="image/jpeg"):
        calls["auto"] += 1
        return {
            "type": "food",
            "foods": [bot.calorie_pipeline.DetectedFood(
                food="egg", portion_g=50, confidence=0.9
            )],
        }

    def fake_resolve(foods, db_path):
        calls["resolve"] += 1
        return MealEstimate(items=[_make_item()])

    def fake_multi(images, db_path):
        calls["multi"] += 1
        return MealEstimate(items=[_make_item()])

    monkeypatch.setattr(bot.calorie_pipeline, "detect_image_auto", fake_auto)
    monkeypatch.setattr(bot.calorie_pipeline, "_resolve_auto_foods", fake_resolve)
    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_images", fake_multi)

    ctx = _FakeContext()
    update = _photo_update(b"\xff\xd8\xffsolo", media_group_id=None)
    asyncio.run(bot.handle_photo(update, ctx))

    assert calls["auto"] == 1
    assert calls["resolve"] == 1
    assert calls["multi"] == 0
    assert len(ctx.user_data["drafts"]) == 1
    assert update.message.replies[-1].endswith("39 of 40 scans left")
    usage = _text_update("/usage")
    asyncio.run(bot.cmd_usage(usage, ctx))
    assert usage.message.replies == ["39 of 40 scans left"]
    monkeypatch.setenv("OWNER_USER_ID", "1")
    owner_usage = _text_update("/usage")
    asyncio.run(bot.cmd_usage(owner_usage, ctx))
    assert owner_usage.message.replies == ["Unlimited scans"]


# ---------------------------------------------------------------------------
# Test 11b: a label photo asks for servings, then the reply builds a source=label
# draft with macros scaled by the number of servings
# ---------------------------------------------------------------------------

def test_label_photo_asks_servings_then_logs_draft(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "bot.db"))
    def fake_auto(image_bytes, media_type="image/jpeg"):
        return {
            "type": "label", "product_name": "Greek Yogurt",
            "serving_size_g": 150.0, "kcal": 100.0, "protein_g": 17.0,
            "carb_g": 6.0, "fat_g": 0.5, "fiber_g": 0.0,
        }

    monkeypatch.setattr(bot.calorie_pipeline, "detect_image_auto", fake_auto)
    # Keep the review build offline: a label item is never low-confidence anyway.
    monkeypatch.setattr(bot, "_fetch_flagged_alts", lambda draft, db_path: {})

    ctx = _FakeContext()
    update = _photo_update(b"\xff\xd8\xfflabel", media_group_id=None)
    asyncio.run(bot.handle_photo(update, ctx))

    # No draft yet: the bot is waiting for the servings reply.
    assert not ctx.user_data.get("drafts")
    assert ctx.user_data["ui_state"][0] == "await_label_servings"

    # User replies "2" servings -> draft created with doubled macros.
    reply = _FakeUpdate(_FakeMessage("dummy"))
    asyncio.run(bot._handle_ui_state(reply, ctx, ctx.user_data["ui_state"], "2"))

    drafts = ctx.user_data["drafts"]
    assert len(drafts) == 1
    entry = next(iter(drafts.values()))
    assert entry["image_bytes"] is None
    item = entry["draft"].items[0]
    assert item.source == "label"
    assert item.fdc_id is None
    assert item.kcal == 200.0
    assert item.portion_g == 300.0
    assert "ui_state" not in ctx.user_data


# ---------------------------------------------------------------------------
# Test 12: album photos buffer, then fire estimate_from_images exactly once
# ---------------------------------------------------------------------------

def test_album_debounce_fires_once(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setattr(bot, "ALBUM_DEBOUNCE_SECONDS", 0.05)

    seen = {"calls": 0, "n_images": None}

    def fake_multi(images, db_path):
        seen["calls"] += 1
        seen["n_images"] = len(images)
        return MealEstimate(items=[_make_item()])

    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_images", fake_multi)

    async def drive():
        ctx = _FakeContext()
        mgid = "album-1"
        for i in range(3):
            update = _photo_update(b"\xff\xd8\xff" + bytes([i]) * 5, media_group_id=mgid)
            await bot.handle_photo(update, ctx)

        # Buffered, not yet fired
        assert seen["calls"] == 0
        assert len(ctx.user_data["album_buffers"][mgid]["images"]) == 3

        # Let the debounce elapse and the finalize task run
        await asyncio.sleep(bot.ALBUM_DEBOUNCE_SECONDS + 0.1)

        assert seen["calls"] == 1
        assert seen["n_images"] == 3
        # Buffer popped after firing
        assert mgid not in ctx.user_data.get("album_buffers", {})
        # One draft holding all three images, primary = first
        drafts = ctx.user_data["drafts"]
        assert len(drafts) == 1
        entry = next(iter(drafts.values()))
        assert len(entry["images"]) == 3
        assert entry["image_bytes"] == entry["images"][0][0]

    asyncio.run(drive())


# ---------------------------------------------------------------------------
# render_split_menu + render_per_item_split
# ---------------------------------------------------------------------------

def test_render_split_menu_no_split():
    """With default shares (all 1.0) the menu should not show a 'Current:' line."""
    did = "abc123def456"
    header, kb = bot.render_split_menu(did, [1.0, 1.0])
    assert "Current:" not in header
    buttons = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert f"splm:{did}:2" in buttons
    assert f"splm:{did}:3" in buttons
    assert f"splm:{did}:4" in buttons
    assert f"splc:{did}" in buttons
    assert f"spli:{did}" in buttons
    assert f"splr:{did}" in buttons
    assert f"splx:{did}" in buttons
    assert f"back:{did}" in buttons


def test_render_split_menu_with_split():
    """Active split shows a 'Current:' line in the header."""
    did = "abc123def456"
    header, _ = bot.render_split_menu(did, [0.5, 0.5])
    assert "Current:" in header
    assert "÷2" in header


def test_render_per_item_split_buttons():
    """Each item gets its own shitem button, plus a Back button."""
    draft = MealEstimate(items=[_make_item(detected="rice"), _make_item(detected="veg")])
    did = "abc123def456"
    header, kb = bot.render_per_item_split(draft, did, [0.5, 1.0])
    assert "rice" in header
    assert "veg" in header
    assert "÷2" in header
    assert "all mine" in header
    buttons = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert f"shitem:{did}:0" in buttons
    assert f"shitem:{did}:1" in buttons
    assert f"splmenu:{did}" in buttons


def test_render_review_has_split_button():
    """render_review's bottom row must include the 🍽️ Split button for non-empty drafts."""
    draft = MealEstimate(items=[_make_item()])
    kb = bot.render_review(draft, "did123")
    all_cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "splmenu:did123" in all_cbs
    texts = [btn.text for row in kb.inline_keyboard for btn in row]
    assert any("Split" in t for t in texts)


# ---------------------------------------------------------------------------
# Free allowance, album counting, corrections, /stats, and UnfatMe rename
# ---------------------------------------------------------------------------

def test_bot_quota_refuses_sixth_analysis_and_album_counts_once(tmp_path, monkeypatch):
    """5 free analyses across photo, album (3 photos = 1), and text succeed;
    6th is refused before any model call and increments blocked_attempts."""
    db = str(tmp_path / "quota.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setattr(bot, "ALBUM_DEBOUNCE_SECONDS", 0.02)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")
    monkeypatch.setenv("OWNER_CONTACT", "@unfatme_owner")
    monkeypatch.setattr(bot, "_fetch_flagged_alts", lambda draft, db_path: {})

    model_calls = {"photo": 0, "album": 0, "text": 0}

    def fake_auto(image_bytes, media_type="image/jpeg"):
        model_calls["photo"] += 1
        return {
            "type": "food",
            "foods": [bot.calorie_pipeline.DetectedFood(
                food="egg", portion_g=50, confidence=0.9
            )],
        }

    def fake_resolve(foods, db_path):
        return MealEstimate(items=[_make_item()])

    def fake_multi(images, db_path):
        model_calls["album"] += 1
        return MealEstimate(items=[_make_item()])

    def fake_text(text, db_path):
        model_calls["text"] += 1
        return MealEstimate(items=[_make_item()])

    monkeypatch.setattr(bot.calorie_pipeline, "detect_image_auto", fake_auto)
    monkeypatch.setattr(bot.calorie_pipeline, "_resolve_auto_foods", fake_resolve)
    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_images", fake_multi)
    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_text", fake_text)

    async def drive():
        ctx = _FakeContext()
        # 1-2: two single photos
        await bot.handle_photo(_photo_update(b"\xff\xd8\xff1", user_id=42), ctx)
        await bot.handle_photo(_photo_update(b"\xff\xd8\xff2", user_id=42), ctx)
        # 3: one 3-photo album -> must count as ONE analysis
        for i in range(3):
            await bot.handle_photo(
                _photo_update(b"\xff\xd8\xff" + bytes([i]), media_group_id="alb-1", user_id=42),
                ctx,
            )
        await asyncio.sleep(bot.ALBUM_DEBOUNCE_SECONDS + 0.08)
        # 4-5: two text meal descriptions
        await bot.handle_text(_text_update("2 eggs and toast", user_id=42), ctx)
        await bot.handle_text(_text_update("chicken rice", user_id=42), ctx)

        assert model_calls == {"photo": 2, "album": 1, "text": 2}
        usage = bot.consumption_tracker.get_user_usage(42, db)
        assert usage["analyses_used"] == 5
        assert usage["limit_hit_at"] is not None
        assert usage["blocked_attempts"] == 0

        # 6th attempt via photo -> refused before model call
        u6 = _photo_update(b"\xff\xd8\xff6", user_id=42)
        await bot.handle_photo(u6, ctx)
        assert model_calls["photo"] == 2
        assert any("UnfatMe" in r and "@unfatme_owner" in r for r in u6.message.replies)
        assert u6.message.replies[-1].endswith("0 of 5 scans left")
        assert not any("by hand" in r for r in u6.message.replies)

        # 7th attempt via text -> also refused before model call
        u7 = _text_update("noodles", user_id=42)
        await bot.handle_text(u7, ctx)
        assert model_calls["text"] == 2
        assert any("UnfatMe" in r and "@unfatme_owner" in r for r in u7.message.replies)

        # 8th attempt via 3-photo album -> refused ONCE for the whole album
        last_u = None
        for i in range(3):
            last_u = _photo_update(
                b"\xff\xd8\xff" + bytes([i + 10]), media_group_id="alb-2", user_id=42
            )
            await bot.handle_photo(last_u, ctx)
        await asyncio.sleep(bot.ALBUM_DEBOUNCE_SECONDS + 0.08)
        assert model_calls["album"] == 1
        assert any("UnfatMe" in r for r in last_u.message.replies)

        usage = bot.consumption_tracker.get_user_usage(42, db)
        assert usage["analyses_used"] == 5
        assert usage["blocked_attempts"] == 3

    asyncio.run(drive())


def test_bot_no_food_result_does_not_count(tmp_path, monkeypatch):
    """A greeting or a non-food photo shows no macros, so it costs nothing."""
    db = str(tmp_path / "nofood.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "40")
    monkeypatch.setattr(bot, "ALBUM_DEBOUNCE_SECONDS", 0.02)
    bot.consumption_tracker.consume_analysis_slot(43, db_path=db)

    def nothing(*args, **kwargs):
        return MealEstimate(items=[])

    monkeypatch.setattr(
        bot.calorie_pipeline, "detect_image_auto",
        lambda *a, **k: {"type": "food", "foods": []},
    )
    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_images", nothing)
    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_text", nothing)

    async def drive():
        ctx = _FakeContext()
        text = _text_update("hi", user_id=43)
        photo = _photo_update(b"\xff\xd8\xff1", user_id=43)
        album = _photo_update(b"\xff\xd8\xff2", media_group_id="alb", user_id=43)
        await bot.handle_text(text, ctx)
        await bot.handle_photo(photo, ctx)
        await bot.handle_photo(_photo_update(b"\xff\xd8\xff3", media_group_id="alb", user_id=43), ctx)
        await bot.handle_photo(album, ctx)
        await asyncio.sleep(bot.ALBUM_DEBOUNCE_SECONDS + 0.08)
        assert text.message.replies[-1] == "No food detected. Try describing your meal differently."
        assert photo.message.replies[-1] == album.message.replies[-1] == (
            "No food detected. Try a clearer photo or describe your meal in text."
        )

    asyncio.run(drive())
    assert bot.consumption_tracker.get_user_usage(43, db)["analyses_used"] == 1


def test_bot_photo_failures_omit_scan_balance(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "failed.db"))
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "40")
    update = _photo_update(b"photo")
    ctx = _FakeContext()

    def fail_analysis(*args):
        raise RuntimeError("analysis unavailable")

    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_image_auto", fail_analysis)
    asyncio.run(bot.handle_photo(update, ctx))
    assert update.message.replies[-1] == "Couldn't analyze the meal. Please try again."

    photo = update.message.photo[0]
    monkeypatch.setattr(photo, "get_file", AsyncMock(side_effect=RuntimeError("download failed")))
    asyncio.run(bot.handle_photo(update, ctx))
    assert update.message.replies[-1] == "Couldn't download the photo. Please try again."


def test_empty_photo_draft_can_be_repaired_and_confirmed(tmp_path, monkeypatch):
    from hashlib import sha256
    from unittest.mock import AsyncMock

    db = str(tmp_path / "bot.db")
    root = tmp_path / "imgs"
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setattr(bot, "IMAGE_ROOT", str(root))
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")
    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_image_auto",
                        lambda *args: MealEstimate(items=[_make_item()]))
    monkeypatch.setattr(bot.calorie_pipeline, "resolve_item",
                        lambda food, db_path: _make_item(detected=food.food, matched_name="Banana"))
    photo = b"meal photo"
    user_id = 45

    async def drive():
        ctx = _FakeContext()
        update = _photo_update(photo, user_id=user_id)
        await bot.handle_photo(update, ctx)
        draft_id = ctx.user_data["active_draft_id"]
        update.callback_query = query = AsyncMock()

        query.data = f"rm:{draft_id}:0"
        await bot.handle_callback(update, ctx)
        keyboard = query.edit_message_text.await_args.kwargs["reply_markup"]
        assert [button.callback_data for row in keyboard.inline_keyboard for button in row] == [
            f"add:{draft_id}", f"no:{draft_id}",
        ]

        query.data = f"ok:{draft_id}"
        await bot.handle_callback(update, ctx)
        reply = query.edit_message_text.await_args
        assert "Tap Add" in reply.args[0]
        assert not root.exists()

        query.data = reply.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await bot.handle_callback(update, ctx)
        await bot.handle_text(_text_update("banana 50", user_id=user_id), ctx)
        query.data = f"ok:{draft_id}"
        await bot.handle_callback(update, ctx)
        assert query.edit_message_text.await_args.args[0].startswith("Logged meal #")

    asyncio.run(drive())
    path = bot.consumption_tracker.image_path_for_user(user_id, sha256(photo).hexdigest(), db)
    assert path is not None
    assert (root / path).read_bytes() == photo


def test_bot_corrections_do_not_count(tmp_path, monkeypatch):
    """Portion edits, kcal overrides, and menu button taps do not increment analyses_used."""
    db = str(tmp_path / "corr.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")
    monkeypatch.setattr(bot, "_fetch_flagged_alts", lambda draft, db_path: {})
    monkeypatch.setattr(
        bot.calorie_pipeline,
        "estimate_from_text",
        lambda text, db_path: MealEstimate(items=[_make_item()]),
    )

    async def drive():
        ctx = _FakeContext()
        # 1 analysis creates a draft
        await bot.handle_text(_text_update("one egg", user_id=77), ctx)
        assert bot.consumption_tracker.get_user_usage(77, db)["analyses_used"] == 1

        did = ctx.user_data["active_draft_id"]
        # Correction via ui_state: portion edit
        ctx.user_data["ui_state"] = ("await_portion", did, 0)
        await bot.handle_text(_text_update("100", user_id=77), ctx)
        # Correction via ui_state: kcal override
        ctx.user_data["ui_state"] = ("await_kcal", did, 0)
        await bot.handle_text(_text_update("250", user_id=77), ctx)
        # Viewing goals / today menu label
        await bot.handle_text(_text_update("🎯 Goals", user_id=77), ctx)
        await bot.handle_text(_text_update("📊 Today", user_id=77), ctx)

        usage = bot.consumption_tracker.get_user_usage(77, db)
        assert usage["analyses_used"] == 1
        assert usage["blocked_attempts"] == 0

    asyncio.run(drive())


@pytest.mark.parametrize("first_edit", ["await_add", "await_food"])
def test_bot_typed_add_and_swap_share_the_scan_budget(tmp_path, monkeypatch, first_edit):
    db = str(tmp_path / "typed.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "2")
    monkeypatch.setattr(bot, "_fetch_flagged_alts", lambda draft, db_path: {})
    monkeypatch.setattr(
        bot.calorie_pipeline,
        "estimate_from_text",
        lambda text, db_path: MealEstimate(items=[_make_item()]),
    )
    calls = []

    def fake_chat(model, messages, max_tokens=1024):
        calls.append(model)
        return '{"kcal": 100, "protein_g": 5, "carb_g": 10, "fat_g": 4}'

    monkeypatch.setattr(bot.calorie_pipeline, "usda_search", lambda *a, **k: [])
    monkeypatch.setattr(bot.calorie_pipeline, "usda_api_search", lambda *a, **k: [])
    monkeypatch.setattr(bot.calorie_pipeline, "OPENROUTER_KEY", "x")
    monkeypatch.setattr(bot.calorie_pipeline, "_openrouter_chat", fake_chat)

    async def drive():
        ctx = _FakeContext()

        async def typed(state, text):
            ctx.user_data["ui_state"] = state
            await bot.handle_text(_text_update(text, user_id=88), ctx)

        await bot.handle_text(_text_update("one egg", user_id=88), ctx)
        did = ctx.user_data["active_draft_id"]
        if first_edit == "await_food":
            await typed(("await_food", did, 0), "zzqxv")
            edited_index = 0
        else:
            await typed(("await_add", did), "zzqxv 100")
            edited_index = 1
        assert len(calls) == 1
        assert ctx.user_data["drafts"][did]["draft"].items[edited_index].kcal > 0
        assert bot.consumption_tracker.get_user_usage(88, db)["analyses_used"] == 2

        await typed(("await_add", did), "qqvzz 200")
        await typed(("await_food", did, 0), "vvqzz")

        assert len(calls) == 1
        items = ctx.user_data["drafts"][did]["draft"].items
        assert [(i.detected, i.portion_g, i.kcal, i.matched) for i in (items[0], items[-1])] == [
            ("vvqzz", 50, 0, False),
            ("qqvzz", 200, 0, False),
        ]
        assert bot.consumption_tracker.get_user_usage(88, db)["analyses_used"] == 2

    asyncio.run(drive())


def test_cmd_goals_only_shows_saved_weights(tmp_path, monkeypatch):
    db = str(tmp_path / "goals.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    ctx = _FakeContext()

    new_user = _text_update("/goals", user_id=1)
    asyncio.run(bot.cmd_goals(new_user, ctx))
    reply = new_user.message.replies[0]
    assert "2050 kcal" in reply
    assert "Reference" not in reply

    bot.consumption_tracker.set_goals(
        2,
        reference={"current_weight_kg": 78, "target_weight_kg": 72.5, "timeline_weeks": 10},
        db_path=db,
    )
    existing_user = _text_update("/goals", user_id=2)
    asyncio.run(bot.cmd_goals(existing_user, ctx))
    assert "78 kg -> 72.5 kg in ~10 weeks" in existing_user.message.replies[0]


def test_cmd_stats_owner_only_and_silently_ignored(tmp_path, monkeypatch):
    """/stats reports totals to OWNER_USER_ID and is silently ignored for everyone else."""
    db = str(tmp_path / "stats.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "2")
    monkeypatch.setenv("OWNER_USER_ID", "999")

    # User 1: opened app only (0 analyses)
    bot.consumption_tracker.record_user_seen(1, db)
    # User 2: 1 analysis (below limit)
    bot.consumption_tracker.consume_analysis_slot(2, limit=2, db_path=db)
    # User 3: 2 analyses (hit limit) + 2 blocked attempts
    bot.consumption_tracker.consume_analysis_slot(3, limit=2, db_path=db)
    bot.consumption_tracker.consume_analysis_slot(3, limit=2, db_path=db)
    bot.consumption_tracker.consume_analysis_slot(3, limit=2, db_path=db)
    bot.consumption_tracker.consume_analysis_slot(3, limit=2, db_path=db)

    ctx = _FakeContext()

    # Non-owner: silently ignored (no replies at all)
    non_owner = _text_update("/stats", user_id=123)
    asyncio.run(bot.cmd_stats(non_owner, ctx))
    assert non_owner.message.replies == []

    # Owner: receives all four metrics
    owner = _text_update("/stats", user_id=999)
    asyncio.run(bot.cmd_stats(owner, ctx))
    assert len(owner.message.replies) == 1
    reply = owner.message.replies[0]
    assert "Total users: 3" in reply
    assert "Users with >= 1 analysis: 2" in reply
    assert "Users who hit limit (2): 1" in reply
    assert "Blocked attempts after limit: 2" in reply

    # When OWNER_USER_ID is unset, even user 999 is silently ignored
    monkeypatch.delenv("OWNER_USER_ID", raising=False)
    unset = _text_update("/stats", user_id=999)
    asyncio.run(bot.cmd_stats(unset, ctx))
    assert unset.message.replies == []


@pytest.mark.parametrize(("url", "chat_type", "has_launcher"), [
    ("https://example.com/app?lang=en", "private", True),
    ("https://example.com/app?lang=en", "group", False),
    ("", "private", False),
    ("http://localhost:5173", "private", False),
])
def test_bot_app_launch_commands(tmp_path, monkeypatch, url, chat_type, has_launcher):
    db = str(tmp_path / "brand.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setattr(bot, "WEBAPP_URL", url)
    monkeypatch.delenv("OWNER_USER_ID", raising=False)
    fake_app = type("App", (), {"bot": AsyncMock()})()
    asyncio.run(bot._post_init(fake_app))

    start = _text_update("/start", user_id=55)
    start.effective_chat.type = chat_type
    asyncio.run(bot.cmd_start(start, _FakeContext()))
    assert "UnfatMe" in start.message.replies[0]
    keyboard = start.message.reply_markups[0]
    assert keyboard.is_persistent is True
    assert "🎯 Goals" in [button.text for row in keyboard.keyboard for button in row]
    assert bot.consumption_tracker.get_user_usage(55, db)["analyses_used"] == 0

    goals = _text_update("🎯 Goals", user_id=55)
    goals.effective_chat.type = chat_type
    asyncio.run(bot.handle_text(goals, _FakeContext()))
    assert "/setgoals" in goals.message.replies[0]

    if url.startswith("https://"):
        menu = fake_app.bot.set_chat_menu_button.call_args.kwargs["menu_button"]
        assert (menu.text, menu.web_app.url) == ("Open app", url)
    else:
        fake_app.bot.set_chat_menu_button.assert_not_called()

    if has_launcher:
        assert len(start.message.replies) == 2
        launch = start.message.reply_markups[1].inline_keyboard[0][0]
        assert (launch.text, launch.web_app.url) == ("Start setup", url)
        privacy = start.message.reply_markups[1].inline_keyboard[1][0]
        assert (privacy.text, privacy.url) == ("Privacy policy", "https://example.com/privacy")
        edit = goals.message.reply_markups[0].inline_keyboard[0][0]
        assert (edit.text, edit.web_app.url) == ("Edit goals", f"{url}&screen=goals")

        edit_context = _FakeContext()
        edit_context.args = ["2400", "185", "170", "70"]
        asyncio.run(bot.cmd_setgoals(_text_update("/setgoals", user_id=55), edit_context))
        updated_goals = _text_update("/goals", user_id=55)
        asyncio.run(bot.cmd_goals(updated_goals, _FakeContext()))
        assert "2400 kcal" in updated_goals.message.replies[0]
        assert "Reference" not in updated_goals.message.replies[0]

        returning = _text_update("/start", user_id=55)
        asyncio.run(bot.cmd_start(returning, _FakeContext()))
        assert len(returning.message.replies) == 2
        assert returning.message.reply_markups[0] == keyboard
        launch = returning.message.reply_markups[1].inline_keyboard[0][0]
        assert (launch.text, launch.web_app.url) == ("Open UnfatMe", url)
    else:
        assert len(start.message.replies) == 1
        assert goals.message.reply_markups[0] == bot.HOME_KEYBOARD


@pytest.mark.parametrize(("url", "chat_type", "has_button"), [
    ("https://example.com", "private", True),
    ("https://example.com", "group", False),
    ("http://localhost:5173", "private", False),
    ("", "private", False),
])
def test_photo_review_and_confirmation_app_button(tmp_path, monkeypatch, url, chat_type, has_button):
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setattr(bot, "IMAGE_ROOT", str(tmp_path / "images"))
    monkeypatch.setattr(bot, "WEBAPP_URL", url)
    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_image_auto",
                        lambda *args: MealEstimate(items=[_make_item()]))
    update = _photo_update(b"meal photo")
    update.effective_chat.type = chat_type
    context = _FakeContext()
    asyncio.run(bot.handle_photo(update, context))

    review = update.message.reply_markups[-1]
    buttons = [button for row in review.inline_keyboard for button in row]
    draft_id = context.user_data["active_draft_id"]
    assert any(button.callback_data == f"ok:{draft_id}" for button in buttons)
    assert [button.web_app.url for button in buttons if button.web_app] == ([url] if has_button else [])

    update.callback_query = AsyncMock()
    update.callback_query.data = f"ok:{draft_id}"
    asyncio.run(bot.handle_callback(update, context))
    reply = update.callback_query.edit_message_text.call_args
    assert "Logged meal #1" in reply.args[0]
    markup = reply.kwargs["reply_markup"]
    if has_button:
        assert markup.inline_keyboard[0][0].web_app.url == url
    else:
        assert markup is None


@pytest.mark.parametrize(("kcal", "fiber"), [("inf", "30"), ("2050", "-5")])
def test_cmd_setgoals_rejects_invalid_targets(tmp_path, monkeypatch, kcal, fiber):
    db = str(tmp_path / "goals.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    update = _text_update("/setgoals")
    context = _FakeContext()
    context.args = [kcal, "185", "170", "70", fiber]
    asyncio.run(bot.cmd_setgoals(update, context))
    assert bot.consumption_tracker.get_goals(1, db)["is_default"]


def test_bot_owner_unlimited_ai_hand_logging_and_excluded_from_stats(
    tmp_path, monkeypatch
):
    """Owner runs 6th+ bot analyses without seeing the limit message, keeps AI
    resolution on typed Add/Swap, and does not move /stats counts; non-owner
    stops at 6."""
    db = str(tmp_path / "owner_bot.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "5")
    monkeypatch.setenv("OWNER_USER_ID", "999")
    monkeypatch.setattr(bot, "_fetch_flagged_alts", lambda draft, db_path: {})
    monkeypatch.setattr(
        bot.calorie_pipeline,
        "estimate_from_text",
        lambda text, db_path: MealEstimate(items=[_make_item()]),
    )
    calls = []

    def fake_chat(model, messages, max_tokens=1024):
        calls.append(model)
        return '{"kcal": 100, "protein_g": 5, "carb_g": 10, "fat_g": 4}'

    monkeypatch.setattr(bot.calorie_pipeline, "usda_search", lambda *a, **k: [])
    monkeypatch.setattr(bot.calorie_pipeline, "usda_api_search", lambda *a, **k: [])
    monkeypatch.setattr(bot.calorie_pipeline, "OPENROUTER_KEY", "x")
    monkeypatch.setattr(bot.calorie_pipeline, "_openrouter_chat", fake_chat)

    async def drive():
        owner_ctx = _FakeContext()
        await bot.cmd_start(_text_update("/start", user_id=999), owner_ctx)

        # Owner runs 7 analyses (6th and 7th succeed with no limit message).
        for i in range(7):
            u = _text_update(f"meal {i}", user_id=999)
            await bot.handle_text(u, owner_ctx)
            assert not any("free analyses" in r for r in u.message.replies)

        # Owner keeps AI resolution on typed Add and Swap even past 5 analyses.
        did = owner_ctx.user_data["active_draft_id"]
        owner_ctx.user_data["ui_state"] = ("await_add", did)
        await bot.handle_text(_text_update("zzqxv 100", user_id=999), owner_ctx)
        owner_ctx.user_data["ui_state"] = ("await_food", did, 0)
        await bot.handle_text(_text_update("qqvzz", user_id=999), owner_ctx)
        assert len(calls) == 2

        # Non-owner is still stopped on the 6th analysis.
        other_ctx = _FakeContext()
        for i in range(5):
            u = _text_update(f"meal {i}", user_id=123)
            await bot.handle_text(u, other_ctx)
            assert not any("free analyses" in r for r in u.message.replies)
        u6 = _text_update("meal 6", user_id=123)
        await bot.handle_text(u6, other_ctx)
        assert any("5 free analyses" in r for r in u6.message.replies)

        # /stats counts only the non-owner, not the owner.
        stats_u = _text_update("/stats", user_id=999)
        await bot.cmd_stats(stats_u, owner_ctx)
        assert len(stats_u.message.replies) == 1
        reply = stats_u.message.replies[0]
        assert "Total users: 1" in reply
        assert "Users with >= 1 analysis: 1" in reply
        assert "Users who hit limit (5): 1" in reply
        assert "Blocked attempts after limit: 1" in reply

    asyncio.run(drive())


def test_bot_reuses_mini_app_draft_without_sharing_edits(tmp_path, monkeypatch):
    import api
    from fastapi.testclient import TestClient

    db = str(tmp_path / "shared.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setattr(api, "DB_PATH", db)
    monkeypatch.setenv("FREE_ANALYSIS_LIMIT", "1")
    monkeypatch.setitem(api.app.dependency_overrides, api.get_user_id, lambda: 17)
    calls = []

    def detect(*args):
        calls.append(1)
        return MealEstimate(items=[_make_item()])

    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_image_auto", detect)
    photo = b"same photo"
    client = TestClient(api.app)
    assert client.post("/api/detect", files={"images": ("m.jpg", photo)}).status_code == 200
    for _ in range(2):
        ctx = _FakeContext()
        asyncio.run(bot.handle_photo(_photo_update(photo, user_id=17), ctx))
        draft = ctx.user_data["drafts"][ctx.user_data["active_draft_id"]]["draft"]
        assert draft.items[0].portion_g == 50
        draft.items[0].portion_g = 200
    assert calls == [1]
    assert bot.consumption_tracker.get_user_usage(17, db)["analyses_used"] == 1


def test_owner_reports_are_private_and_audited(tmp_path, monkeypatch):
    import csv
    import io
    from unittest.mock import AsyncMock

    db = str(tmp_path / "bot.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setenv("OWNER_USER_ID", "500")
    ctx = _FakeContext()
    ctx.args = ["csv"]
    for uid, chat in [(100, 100), (500, -20)]:
        other = _text_update("/audit csv", user_id=uid)
        other.effective_chat.id = chat
        other.message.reply_document = AsyncMock()
        asyncio.run(bot.cmd_audit(other, ctx))
        asyncio.run(bot.cmd_stats(other, ctx))
        assert not other.message.replies
        other.message.reply_document.assert_not_awaited()

    owner = _text_update("/audit", user_id=500)
    owner.message.reply_document = AsyncMock()
    monkeypatch.delenv("OWNER_USER_ID")
    asyncio.run(bot.cmd_audit(owner, ctx))
    owner.message.reply_document.assert_not_awaited()
    monkeypatch.setenv("OWNER_USER_ID", "500")
    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_text",
                        lambda *args: MealEstimate(items=[_make_item()]))
    asyncio.run(bot.handle_text(_text_update("private text", user_id=100), ctx))
    ctx.args = []
    asyncio.run(bot.cmd_stats(owner, ctx))
    asyncio.run(bot.cmd_audit(owner, ctx))
    summary = owner.message.replies[-1]
    assert "Recent" in summary and "analysis_completed" in summary
    assert "100" in summary and "analyses=1" in summary and "slots used=1" in summary
    ctx.args = ["csv"]
    asyncio.run(bot.cmd_audit(owner, ctx))
    kwargs = owner.message.reply_document.await_args.kwargs
    assert kwargs["filename"].endswith(".csv")
    content = kwargs["document"].decode()
    assert "private text" not in content
    rows = list(csv.DictReader(io.StringIO(content)))
    assert [(r["user_id"], r["action"]) for r in rows] == [
        ("100", "analysis_started"), ("100", "analysis_completed"),
        ("500", "stats_viewed"), ("500", "audit_viewed"), ("500", "audit_exported"),
    ]
    assert all(r["channel"] == "bot" for r in rows)


def test_audit_labels_saved_and_logged_meals_with_the_same_id(tmp_path, monkeypatch):
    db = str(tmp_path / "bot.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setenv("OWNER_USER_ID", "500")
    tracker = bot.consumption_tracker
    saved_id = tracker.save_saved_meal(100, "Breakfast", [], db_path=db)
    tracker.save_saved_meal(100, "Lunch", [], db_path=db, saved_meal_id=saved_id)
    meal_id = tracker.log_consumption(100, MealEstimate(items=[_make_item()]), db_path=db)
    assert tracker.delete_saved_meal(saved_id, 100, db_path=db)
    assert saved_id == meal_id

    owner = _text_update("/audit", user_id=500)
    asyncio.run(bot.cmd_audit(owner, _FakeContext()))
    report = owner.message.replies[-1]
    for action in ("created", "edited", "deleted"):
        assert f"saved_meal_{action} saved meal #{saved_id}" in report
    assert f"meal_logged meal #{meal_id}" in report


def test_bot_meal_and_goals_audit(tmp_path, monkeypatch):
    db = str(tmp_path / "bot.db")
    monkeypatch.setattr(bot, "DB_PATH", db)
    monkeypatch.setattr(bot, "IMAGE_ROOT", str(tmp_path / "imgs"))
    monkeypatch.setattr(bot.calorie_pipeline, "estimate_from_image_auto",
                        lambda *args: MealEstimate(items=[_make_item()]))
    ctx = _FakeContext()
    update = _photo_update(b"meal photo", user_id=45)
    asyncio.run(bot.handle_photo(update, ctx))
    assert not os.path.exists(bot.IMAGE_ROOT)
    update.callback_query = AsyncMock()
    update.callback_query.data = "ok:" + ctx.user_data["active_draft_id"]
    asyncio.run(bot.handle_callback(update, ctx))
    ctx.args = ["2000", "180", "100", "80", "25"]
    asyncio.run(bot.cmd_setgoals(update, ctx))
    assert "Goals updated." in update.message.replies[-1]
    asyncio.run(bot.cmd_goals(update, ctx))
    assert "2000 kcal" in update.message.replies[-1]
    assert "Protein 180g" in update.message.replies[-1]
    assert "Fiber 25g" in update.message.replies[-1]
    asyncio.run(bot.cmd_today(update, ctx))
    assert "/ 2000" in update.message.replies[-1]
    ctx.args = ["1"]
    asyncio.run(bot.cmd_delete(update, ctx))
    conn = bot.consumption_tracker.connect(db)
    try:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
        assert [(r["action"], r["meal_id"]) for r in rows] == [
            ("analysis_started", None), ("analysis_completed", None),
            ("meal_logged", 1), ("goals_changed", None), ("meal_deleted", 1),
        ]
        assert all(r["channel"] == "bot" and r["user_id"] == 45 for r in rows)
    finally:
        conn.close()


def test_registered_handlers_keep_group_commands_intake_and_callbacks_private(monkeypatch):
    from telegram import CallbackQuery, Message, Update, User

    from api import _build_ptb_app

    app = _build_ptb_app()
    monkeypatch.setattr(app.bot, "_bot_user", User(51, "Test", True, username="example_unfatme_bot"))
    reply = AsyncMock()
    answer = AsyncMock()
    monkeypatch.setattr(Message, "reply_text", reply)
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    sender = {"id": 42, "is_bot": False, "first_name": "Test"}
    base_message = {
        "message_id": 17, "date": 0, "from": sender,
        "chat": {"id": -47, "type": "group"},
    }
    payloads = [
        {"message": {**base_message, "text": "/today", "entities": [
            {"type": "bot_command", "offset": 0, "length": 6},
        ]}},
        {"message": {**base_message, "text": "test meal"}},
        {"message": {**base_message, "photo": [
            {"file_id": "fixture", "file_unique_id": "fixture", "width": 1, "height": 1},
        ]}},
        {"callback_query": {
            "id": "fixture", "from": sender, "chat_instance": "fixture",
            "message": {**base_message, "date": 1}, "data": "confirm:fixture",
        }},
    ]
    for payload in payloads:
        update = Update.de_json({"update_id": 50, **payload}, app.bot)
        dispatch = next(handler for handler in app.handlers[0] if handler.check_update(update))
        asyncio.run(dispatch.callback(update, _FakeContext()))

    prompt = "Please message me privately to use UnfatMe."
    assert reply.await_count == 3
    assert all(call.args == (prompt,) for call in reply.await_args_list)
    answer.assert_awaited_once_with(prompt)
