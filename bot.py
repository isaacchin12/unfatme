"""
Telegram handler layer for the UnfatMe calorie tracking bot.

Requires:
    TELEGRAM_BOT_TOKEN   - bot token from @BotFather
    OPENROUTER_API_KEY   - for vision + matching models

Optional:
    CALORIE_DB_PATH       - path to SQLite db (default: calories.db)
    MEAL_IMAGE_ROOT       - root dir for image store (default: meal_images)
    LOCAL_TZ_OFFSET_HOURS - hours offset from UTC for local day (default: 8.0, SGT)
    LLM_MACRO_FALLBACK    - set to 0 to disable LLM estimate tier (default: 1)
    LOG_LEVEL             - logging level (default: INFO)
    FREE_ANALYSIS_LIMIT   - lifetime free AI analyses per user (default: 40)
    OWNER_CONTACT         - Telegram @handle or t.me link shown at the limit
    OWNER_USER_ID         - see owner settings in README.md
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import shutil
import sqlite3
import sys
import uuid
from datetime import datetime, timezone, timedelta
from math import isfinite
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import requests

# Load .env if present (local dev). No-op in Railway/Docker where vars are injected.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from analysis import Analysis, reserve_typed_resolution
import calorie_pipeline
import consumption_tracker
import model_usage
import usda_local
import sg_local
import sg_loader
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# --------------------------------------------------------------------------- #
# Logging -- configure once at module level
# --------------------------------------------------------------------------- #

_log_level = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, _log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
# Quiet the noisy libraries
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)

logger = logging.getLogger("calorie.bot")

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

DB_PATH = os.getenv("CALORIE_DB_PATH", "calories.db")
FOOD_REFERENCE_DB = usda_local.FOOD_REFERENCE_DB
IMAGE_ROOT = os.getenv("MEAL_IMAGE_ROOT", "meal_images")
TZ_OFFSET = float(os.getenv("LOCAL_TZ_OFFSET_HOURS", "8.0"))
DAY_START_HOUR = int(os.getenv("DAY_START_HOUR", "5"))  # SGT hour at which the day resets
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
OPENROUTER_KEY = os.getenv("OPENROUTER_API_KEY", "")
# Telegram requires a public HTTPS URL for its Mini App menu button.
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
# Telegram delivers an album as separate photo updates sharing a media_group_id.
# We collect them and process the batch once no new photo has arrived for this
# long (debounce window).
ALBUM_DEBOUNCE_SECONDS = float(os.getenv("ALBUM_DEBOUNCE_SECONDS", "2.0"))

# Wire offline SG+USDA search and propagate runtime key.
calorie_pipeline.usda_search = sg_local.combined_search
calorie_pipeline.OPENROUTER_KEY = OPENROUTER_KEY

# --------------------------------------------------------------------------- #
# DB readiness probe
# --------------------------------------------------------------------------- #

def _seed_db_if_needed(db_path: str, seed_path: str) -> None:
    """Seed db_path from seed_path on first run without modifying existing user rows."""
    if not seed_path or not os.path.exists(seed_path):
        return
    if not os.path.exists(db_path):
        parent = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(parent, exist_ok=True)
        tmp = f"{db_path}.seed.{os.getpid()}.tmp"
        shutil.copyfile(seed_path, tmp)
        os.replace(tmp, db_path)
        logger.info("Seeded food DB %s from %s", db_path, seed_path)


def _check_db() -> None:
    usda_local.ensure_distinct_db_paths(DB_PATH, FOOD_REFERENCE_DB)
    _seed_db_if_needed(DB_PATH, FOOD_REFERENCE_DB)
    try:
        if not os.path.exists(DB_PATH):
            raise FileNotFoundError(DB_PATH)
        conn = sqlite3.connect(DB_PATH)
        try:
            usda_count = conn.execute("SELECT COUNT(*) FROM usda_food_fts").fetchone()[0]
        finally:
            conn.close()
        if usda_count == 0:
            raise RuntimeError("usda_food_fts is empty")
    except Exception as e:
        sys.exit(
            f"USDA food database not ready ({DB_PATH}): {e}\n"
            f"Run: python usda_loader.py --db {DB_PATH}"
        )
    # Ensure SG food table exists and is populated (idempotent).
    conn = sqlite3.connect(DB_PATH)
    try:
        try:
            sg_count = conn.execute("SELECT COUNT(*) FROM sg_food").fetchone()[0]
        except sqlite3.OperationalError:
            sg_count = 0
        if sg_count == 0:
            sg_loader.init_sg_db(conn)
            sg_loader.load_sg_foods(conn)
    finally:
        conn.close()
    # Ensure all user tables exist (empty on first run).
    consumption_tracker.connect(DB_PATH).close()


# --------------------------------------------------------------------------- #
# Home keyboard (persistent reply keyboard)
# --------------------------------------------------------------------------- #

MENU_LABELS: dict[str, str] = {
    "📊 Today": "today",
    "📅 Week": "week",
    "🍽 Recent": "recent",
    "🏆 Top": "top",
    "🎯 Goals": "goals",
    "❓ Help": "help",
}

HOME_KEYBOARD = ReplyKeyboardMarkup(
    [["📊 Today", "📅 Week"], ["🍽 Recent", "🏆 Top"], ["🎯 Goals", "❓ Help"]],
    resize_keyboard=True,
    is_persistent=True,
)


def _webapp_info(*, goals: bool = False) -> WebAppInfo | None:
    url = WEBAPP_URL.strip()
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            return None
    except ValueError:
        return None
    if goals:
        query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                 if key != "screen"]
        query.append(("screen", "goals"))
        url = parts._replace(query=urlencode(query)).geturl()
    return WebAppInfo(url=url)


def _app_button(update: Update, text: str = "Open app", *,
                goals: bool = False) -> InlineKeyboardButton | None:
    if update.effective_chat is None or update.effective_chat.type != "private":
        return None
    web_app = _webapp_info(goals=goals)
    return InlineKeyboardButton(text, web_app=web_app) if web_app else None


def _app_markup(button: InlineKeyboardButton | None) -> InlineKeyboardMarkup | None:
    return InlineKeyboardMarkup([[button]]) if button else None


# --------------------------------------------------------------------------- #
# Draft helpers
# --------------------------------------------------------------------------- #

def _unmatched(draft: calorie_pipeline.MealEstimate) -> list[int]:
    """Return indices of items with matched=False."""
    return [i for i, it in enumerate(draft.items) if not it.matched]


# --------------------------------------------------------------------------- #
# Inline keyboard renderers
# --------------------------------------------------------------------------- #

def describe_recent_meal(meal: dict) -> str:
    """Single-line (+ optional second line) summary for /recent.

    Shows meal id, date, total kcal, and the highest-calorie item.
    Falls back gracefully when items list is absent or empty."""
    meal_id  = meal.get("id", "?")
    date_str = meal.get("local_date") or (meal.get("logged_at") or "")[:10]
    kcal     = meal.get("total_kcal", 0) or 0
    line = f"#{meal_id}  {date_str}  {kcal:.0f} kcal"
    items = meal.get("items") or []
    if items:
        top  = max(items, key=lambda it: it.get("kcal") or 0)
        name = top.get("matched_name") or top.get("detected") or "item"
        line += f"\n🍴 {name} ({(top.get('kcal') or 0):.0f} kcal)"
    return line


def render_review(
    draft: calorie_pipeline.MealEstimate,
    draft_id: str,
    flagged_alts: dict | None = None,
    *,
    app_button: InlineKeyboardButton | None = None,
) -> InlineKeyboardMarkup:
    """Main review card keyboard: one edit button per item, Add, Confirm, Cancel.

    flagged_alts: {item_idx: [candidate_dict, ...]} -- when provided, low-confidence
    items get up to 2 quick-swap buttons directly below their edit button so the
    user can correct a mis-identification with one tap.
    """
    rows: list[list[InlineKeyboardButton]] = []
    flagged = set(calorie_pipeline.needs_review(draft))
    for idx, it in enumerate(draft.items):
        label = it.detected[:20]
        rows.append([
            InlineKeyboardButton(
                f"✏️ {idx + 1}. {label}",
                callback_data=f"item:{draft_id}:{idx}",
            )
        ])
        if idx in flagged and flagged_alts and idx in flagged_alts:
            alt_row = []
            for cand in (flagged_alts[idx] or [])[:2]:
                fdc_id = cand.get("fdcId") or cand.get("fdc_id")
                desc = (cand.get("description") or "")[:22]
                if fdc_id and desc:
                    alt_row.append(InlineKeyboardButton(
                        desc, callback_data=f"pick:{draft_id}:{idx}:{fdc_id}"
                    ))
            if alt_row:
                rows.append(alt_row)
    bottom = [InlineKeyboardButton("➕ Add", callback_data=f"add:{draft_id}")]
    if draft.items:
        bottom.append(InlineKeyboardButton("🍽️ Split", callback_data=f"splmenu:{draft_id}"))
        bottom.append(InlineKeyboardButton("✅ Confirm", callback_data=f"ok:{draft_id}"))
    bottom.append(InlineKeyboardButton("❌ Cancel", callback_data=f"no:{draft_id}"))
    rows.append(bottom)
    if app_button is not None:
        rows.append([app_button])
    return InlineKeyboardMarkup(rows)


def _fetch_flagged_alts(draft: calorie_pipeline.MealEstimate,
                        db_path: str) -> dict:
    """For each low-confidence item, fetch the top 3 alternatives from the local DB.
    Returns {idx: [candidate_dict, ...]}. Runs synchronously (call via to_thread)."""
    flagged = calorie_pipeline.needs_review(draft)
    result = {}
    for idx in flagged:
        it = draft.items[idx]
        if not it.detected:
            continue
        try:
            candidates = sg_local.combined_search(it.detected, page_size=3, db_path=db_path)
            if candidates:
                result[idx] = candidates
        except Exception:
            pass
    return result


def render_item_menu(
    draft: calorie_pipeline.MealEstimate, draft_id: str, idx: int
) -> tuple[str, InlineKeyboardMarkup]:
    """Item editing screen: 5 actions + Back."""
    it = draft.items[idx]
    source_tag = {
        "estimate": " (estimated)",
        "manual": " (manual)",
        "unmatched": " -- no match",
        "api": "",
        "usda": "",
    }.get(it.source, "")
    header = (
        f"Editing {idx + 1}. {it.detected}{source_tag}\n"
        f"{it.portion_g:.0f}g  {it.kcal:.0f} kcal"
        f"  {calorie_pipeline.format_macros(it.protein_g, it.carb_g, it.fat_g)}\n\n"
        "Choose an action:"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚖️ Portion", callback_data=f"port:{draft_id}:{idx}"),
         InlineKeyboardButton("🔄 Swap food", callback_data=f"swap:{draft_id}:{idx}")],
        [InlineKeyboardButton("📋 Alternatives", callback_data=f"alts:{draft_id}:{idx}"),
         InlineKeyboardButton("🔢 Set calories", callback_data=f"kcal:{draft_id}:{idx}")],
        [InlineKeyboardButton("🗑 Remove", callback_data=f"rm:{draft_id}:{idx}"),
         InlineKeyboardButton("⬅️ Back", callback_data=f"back:{draft_id}")],
    ])
    return header, kb


def render_alternatives(
    draft: calorie_pipeline.MealEstimate,
    draft_id: str,
    idx: int,
    candidates: list[dict],
) -> tuple[str, InlineKeyboardMarkup]:
    """Alternatives picker: one button per USDA candidate + Back."""
    it = draft.items[idx]
    header = f"Pick a match for \"{it.detected}\":"
    rows: list[list[InlineKeyboardButton]] = []
    for cand in candidates[:8]:
        fdc_id = cand.get("fdcId") or cand.get("fdc_id")
        desc = (cand.get("description") or "")[:35]
        if fdc_id:
            rows.append([InlineKeyboardButton(
                desc, callback_data=f"pick:{draft_id}:{idx}:{fdc_id}"
            )])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"item:{draft_id}:{idx}")])
    return header, InlineKeyboardMarkup(rows)


def render_split_menu(draft_id: str, shares: list[float]) -> tuple[str, InlineKeyboardMarkup]:
    """Split options menu: whole-meal presets, per-item, uneven ratio, reset."""
    badge = calorie_pipeline.split_badge(shares)
    header = "🍽️ Split shared food\n"
    if badge:
        header += f"Current: {badge}\n"
    header += "\nAssumes the estimate shows the full shared dish, not just your share."
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("½", callback_data=f"splm:{draft_id}:2"),
            InlineKeyboardButton("⅓", callback_data=f"splm:{draft_id}:3"),
            InlineKeyboardButton("¼", callback_data=f"splm:{draft_id}:4"),
            InlineKeyboardButton("Custom ÷N", callback_data=f"splc:{draft_id}"),
        ],
        [
            InlineKeyboardButton("Per-item", callback_data=f"spli:{draft_id}"),
            InlineKeyboardButton("Uneven ratio", callback_data=f"splr:{draft_id}"),
        ],
        [
            InlineKeyboardButton("↩️ Reset", callback_data=f"splx:{draft_id}"),
            InlineKeyboardButton("⬅️ Back", callback_data=f"back:{draft_id}"),
        ],
    ])
    return header, kb


def render_per_item_split(
    draft: calorie_pipeline.MealEstimate,
    draft_id: str,
    shares: list[float],
) -> tuple[str, InlineKeyboardMarkup]:
    """Per-item split menu: one row per item with its current share fraction."""
    lines = ["Set your share for each item:"]
    rows: list[list[InlineKeyboardButton]] = []
    for i, item in enumerate(draft.items):
        share = shares[i] if i < len(shares) else 1.0
        if share == 1.0:
            share_label = "all mine"
        else:
            share_label = next(
                (f"÷{n}" for n in (2, 3, 4) if abs(share - 1.0 / n) < 1e-9),
                f"{share:.0%}",
            )
        lines.append(f"{i + 1}. {item.detected[:20]} [{share_label}]")
        rows.append([InlineKeyboardButton(
            f"✏️ {i + 1}. {item.detected[:18]}",
            callback_data=f"shitem:{draft_id}:{i}",
        )])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"splmenu:{draft_id}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _effective_summary(
    update: Update,
    entry: dict,
    draft_id: str,
    flagged_alts: dict | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Compute (text, keyboard) for the review card, applying any share splits."""
    shares: list[float] = entry.get("shares", [])
    eff = calorie_pipeline.effective_estimate(entry["draft"], shares)
    text = calorie_pipeline.review_summary(eff)
    badge = calorie_pipeline.split_badge(shares)
    if badge:
        text = f"🍽️ {badge}\n\n" + text
    kb = render_review(eff, draft_id, flagged_alts=flagged_alts, app_button=_app_button(update))
    return text, kb


# --------------------------------------------------------------------------- #
# Photo handler
# --------------------------------------------------------------------------- #

async def handle_photo(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    try:
        media_group_id = update.message.media_group_id
        photo = update.message.photo[-1]
        tg_file = await photo.get_file()
        image_bytes = bytes(await tg_file.download_as_bytearray())
        media_type = "image/jpeg"

        if media_group_id is not None:
            # Part of a Telegram album: buffer this photo and (re)arm a debounce
            # timer. Quota is enforced once in _finalize_album for the whole album.
            # The download above is the only await; the buffer mutation below runs
            # without an await in between, so it stays a race-free critical section.
            buffers = context.user_data.setdefault("album_buffers", {})
            buf = buffers.setdefault(media_group_id, {"images": [], "task": None})
            buf["images"].append((image_bytes, media_type))
            old = buf["task"]
            if old is not None:
                old.cancel()
            buf["task"] = asyncio.create_task(
                _finalize_album(update, context, media_group_id)
            )
            return

    except Exception as exc:
        logger.warning("Photo download failed (%s)", type(exc).__name__)
        await update.message.reply_text("Couldn't download the photo. Please try again.")
        return

    await _analyse_meal(update, context, images=[(image_bytes, media_type)])


async def _finalize_album(
    update: Update, context: ContextTypes.DEFAULT_TYPE, media_group_id: str
) -> None:
    """Fire once an album stops arriving: dedup all its photos into one draft."""
    try:
        await asyncio.sleep(ALBUM_DEBOUNCE_SECONDS)
    except asyncio.CancelledError:
        # A newer photo for this group re-armed the timer; this run is obsolete.
        return

    buf = context.user_data.get("album_buffers", {}).pop(media_group_id, None)
    if not buf or not buf["images"]:
        return
    await _analyse_meal(update, context, images=buf["images"])


# --------------------------------------------------------------------------- #
# Text handler
# --------------------------------------------------------------------------- #

async def handle_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    text = (update.message.text or "").strip()
    if not text:
        return

    # 1. Active ui_state routes input to an in-progress action
    ui_state = context.user_data.get("ui_state")
    if ui_state:
        with model_usage.capture() as calls:
            await _handle_ui_state(update, context, ui_state, text)
            if calls:
                await asyncio.to_thread(
                    consumption_tracker.record_action, update.effective_user.id, "bot", "draft_edited", DB_PATH
                )
        return

    # 2. Home keyboard menu labels
    if text in MENU_LABELS:
        action = MENU_LABELS[text]
        if action == "today":
            await cmd_today(update, context)
        elif action == "week":
            await cmd_week(update, context)
        elif action == "recent":
            await cmd_recent(update, context)
        elif action == "top":
            await cmd_top(update, context)
        elif action == "goals":
            await cmd_goals(update, context)
        elif action == "help":
            await cmd_start(update, context)
        return

    # 3. Treat as a new meal description
    await _analyse_meal(update, context, text=text)


async def _analyse_meal(update: Update, context: ContextTypes.DEFAULT_TYPE, *,
                        images: list[tuple[bytes, str]] | None = None,
                        text: str | None = None) -> None:
    uid = update.effective_user.id
    analysis = Analysis(uid, "bot", DB_PATH, images=images, text=text)
    app_button = _app_button(update)
    app_markup = _app_markup(app_button)
    refund = None
    try:
        slot = await asyncio.to_thread(analysis.prepare)
        if not slot["allowed"]:
            message = consumption_tracker.limit_reached_message(
                limit=slot["limit"], hand_logging=app_markup is not None,
            )
            if images:
                message += "\n\n" + await _scan_balance(uid)
            await update.message.reply_text(message, reply_markup=app_markup or HOME_KEYBOARD)
            return
        refund = analysis.cached is None
        message = "Looking that up..."
        if images:
            message = ("Analysing your meal..." if len(images) == 1 else
                       f"Analysing {len(images)} photos as one meal...")
        loading = await update.message.reply_text(message)
        try:
            draft = await asyncio.to_thread(analysis.run)
        finally:
            try:
                await loading.delete()
            except Exception:
                pass

        if not draft.items:
            guidance = ("Try a clearer photo or describe your meal in text." if images
                        else "Try describing your meal differently.")
            await analysis.settle(refund)
            refund = None
            await update.message.reply_text(
                f"No food detected. {guidance}",
                reply_markup=app_markup or HOME_KEYBOARD,
            )
            return
        if len(draft.items) == 1 and draft.items[0].source == "label":
            item = draft.items[0]
            message = (
                f"Nutrition label detected.\n\n{item.detected}\n"
                f"Per serving: {item.kcal:.0f} kcal, {item.protein_g:.1f}g protein, "
                f"{item.carb_g:.1f}g carbs, {item.fat_g:.1f}g fat\n\n"
                "How many servings did you eat? Reply with a number, e.g. 1 or 0.5."
            )
            if images:
                message += "\n\n" + await _scan_balance(uid)
            await update.message.reply_text(message, reply_markup=app_markup)
            context.user_data["ui_state"] = ("await_label_servings", {
                "product_name": item.detected, "serving_size_g": item.portion_g,
                "kcal": item.kcal, "protein_g": item.protein_g, "carb_g": item.carb_g,
                "fat_g": item.fat_g, "fiber_g": item.fiber_g,
            })
            refund = False
            return

        draft_id = uuid.uuid4().hex[:12]
        flagged_alts = await asyncio.to_thread(_fetch_flagged_alts, draft, DB_PATH)
        summary = calorie_pipeline.review_summary(draft)
        if images:
            summary += "\n\n" + await _scan_balance(uid)
        kb = render_review(draft, draft_id, flagged_alts=flagged_alts, app_button=app_button)
        sent = await update.message.reply_text(summary, reply_markup=kb)
        refund = False
        context.user_data.setdefault("drafts", {})[draft_id] = {
            "draft": draft,
            "images": images or [],
            "image_bytes": images[0][0] if images else None,
            "media_type": images[0][1] if images else None,
            "msg_id": sent.message_id,
            "shares": [1.0] * len(draft.items),
        }
        context.user_data["active_draft_id"] = draft_id
    except Exception as exc:
        logger.warning("Meal analysis failed (%s)", type(exc).__name__)
        if refund is not None:
            await analysis.settle(refund)
            refund = None
        await update.message.reply_text("Couldn't analyze the meal. Please try again.")
    finally:
        if refund is not None:
            await analysis.settle(refund)


async def _handle_ui_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    ui_state: tuple,
    text: str,
) -> None:
    """Route typed input when we're waiting for a portion, food name, kcal, or add."""
    kind = ui_state[0]

    # Label servings reply: ui_state[1] is the label dict (not a draft_id), so this
    # runs before the draft_id lookup below.
    if kind == "await_label_servings":
        label_dict = ui_state[1]
        try:
            servings = float(text.strip())
            if servings <= 0:
                servings = 1.0
        except ValueError:
            servings = 1.0
        context.user_data.pop("ui_state", None)
        draft = await asyncio.to_thread(
            calorie_pipeline.label_to_estimate, label_dict, servings
        )
        draft_id = uuid.uuid4().hex[:12]
        flagged_alts = await asyncio.to_thread(_fetch_flagged_alts, draft, DB_PATH)
        summary = calorie_pipeline.review_summary(draft)
        kb = render_review(
            draft, draft_id, flagged_alts=flagged_alts, app_button=_app_button(update),
        )
        sent = await update.message.reply_text(summary, reply_markup=kb)
        context.user_data.setdefault("drafts", {})[draft_id] = {
            "draft": draft,
            "image_bytes": None,
            "media_type": None,
            "msg_id": sent.message_id,
            "shares": [1.0] * len(draft.items),
        }
        context.user_data["active_draft_id"] = draft_id
        return

    draft_id = ui_state[1]
    drafts: dict = context.user_data.get("drafts", {})

    if draft_id not in drafts:
        context.user_data.pop("ui_state", None)
        await update.message.reply_text("Draft expired.", reply_markup=HOME_KEYBOARD)
        return

    entry = drafts[draft_id]

    try:
        if kind == "await_portion":
            idx = ui_state[2]
            try:
                portion = float(text)
            except ValueError:
                await update.message.reply_text("Please enter a number for grams.")
                return
            entry["draft"] = await asyncio.to_thread(
                calorie_pipeline.apply_correction,
                entry["draft"], idx, portion_g=portion, db_path=DB_PATH,
            )

        elif kind == "await_food":
            idx = ui_state[2]
            if await asyncio.to_thread(
                reserve_typed_resolution, update.effective_user.id, "bot", DB_PATH,
            ):
                entry["draft"] = await asyncio.to_thread(
                    calorie_pipeline.apply_correction,
                    entry["draft"], idx, new_food=text, db_path=DB_PATH,
                )
            else:
                items = entry["draft"].items
                items[idx] = calorie_pipeline.manual_item(text, items[idx].portion_g)

        elif kind == "await_kcal":
            idx = ui_state[2]
            try:
                kcal = float(text)
            except ValueError:
                await update.message.reply_text("Please enter a number for kcal.")
                return
            entry["draft"] = await asyncio.to_thread(
                calorie_pipeline.override_item,
                entry["draft"], idx, kcal=kcal,
            )

        elif kind == "await_add":
            # Parse "food name 150" / "food name, 150" / "food150" all as
            # 150g of food name. Falls back to 100g default when no number found.
            food_name, _grams = calorie_pipeline.split_food_portion(text)
            portion = _grams if _grams is not None else 100.0
            if await asyncio.to_thread(
                reserve_typed_resolution, update.effective_user.id, "bot", DB_PATH,
            ):
                entry["draft"] = await asyncio.to_thread(
                    calorie_pipeline.add_item,
                    entry["draft"], food_name, portion, DB_PATH,
                )
            else:
                entry["draft"].items.append(calorie_pipeline.manual_item(food_name, portion))
            # New item defaults to fully the eater's share.
            entry.setdefault("shares", []).append(1.0)

        elif kind == "await_split_n":
            try:
                n = int(text.strip())
                if n < 1:
                    raise ValueError
            except ValueError:
                await update.message.reply_text("Enter a whole number of 1 or more (e.g. 2 for half).")
                return
            frac = 1.0 / n
            entry["shares"] = [frac] * len(entry["draft"].items)

        elif kind == "await_item_share":
            idx = ui_state[2]
            try:
                n = int(text.strip())
                if n < 1:
                    raise ValueError
            except ValueError:
                await update.message.reply_text("Enter a whole number (1 = all mine, 2 = half, 3 = a third...).")
                return
            shares: list[float] = entry.setdefault("shares", [1.0] * len(entry["draft"].items))
            # Pad if needed (safety).
            while len(shares) < len(entry["draft"].items):
                shares.append(1.0)
            shares[idx] = 1.0 / n

        elif kind == "await_split_ratio":
            # Accept "2:1" or "2/1" -- my part first.
            raw = text.strip()
            sep = ":" if ":" in raw else "/" if "/" in raw else None
            if sep is None:
                await update.message.reply_text('Enter a ratio like "2:1" (your part first, e.g. "2:1" means you ate twice as much).')
                return
            try:
                raw_parts = raw.split(sep, 1)
                a, b = float(raw_parts[0]), float(raw_parts[1])
                if a <= 0 or b <= 0:
                    raise ValueError
            except (ValueError, IndexError):
                await update.message.reply_text('Enter a ratio like "2:1" (both numbers must be positive).')
                return
            frac = a / (a + b)
            entry["shares"] = [frac] * len(entry["draft"].items)

        else:
            context.user_data.pop("ui_state", None)
            return

    except Exception as exc:
        logger.warning("Draft edit failed (%s)", type(exc).__name__)
        context.user_data.pop("ui_state", None)
        await update.message.reply_text("Couldn't update the draft. Please try again.")
        return

    context.user_data.pop("ui_state", None)

    # After per-item share edit, return to per-item menu for convenience.
    if kind == "await_item_share":
        new_text, new_kb = render_per_item_split(
            entry["draft"], draft_id, entry.get("shares", [])
        )
    else:
        new_text, new_kb = _effective_summary(update, entry, draft_id)

    try:
        await context.bot.edit_message_text(
            chat_id=update.effective_chat.id,
            message_id=entry["msg_id"],
            text=new_text,
            reply_markup=new_kb,
        )
    except Exception:
        msg = await update.message.reply_text(new_text, reply_markup=new_kb)
        entry["msg_id"] = msg.message_id

    try:
        await update.message.delete()
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Callback query handler
# --------------------------------------------------------------------------- #

async def handle_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()

    data = query.data or ""
    drafts: dict = context.user_data.get("drafts", {})

    # --- del:<meal_id> (inline delete from /recent) ---
    if data.startswith("del:"):
        meal_id_str = data[4:]
        try:
            meal_id = int(meal_id_str)
        except ValueError:
            await query.edit_message_text("Invalid meal ID.")
            return
        uid = update.effective_user.id
        try:
            owner = await asyncio.to_thread(
                consumption_tracker.meal_owner, meal_id, DB_PATH
            )
            if owner is None:
                await query.edit_message_text("Meal not found.")
                return
            if owner != uid:
                await query.edit_message_text("That meal belongs to another user.")
                return
            await asyncio.to_thread(
                consumption_tracker.delete_meal, meal_id, DB_PATH, IMAGE_ROOT, channel="bot"
            )
            logger.info("user=%d deleted meal_id=%d", uid, meal_id)
            await query.edit_message_text(f"Meal #{meal_id} deleted.")
        except Exception as exc:
            logger.warning("Meal deletion failed (%s)", type(exc).__name__)
            await query.edit_message_text("Couldn't delete the meal. Please try again.")
        return

    # All other actions use the pattern action:draft_id:...
    parts = data.split(":", 2)
    action = parts[0] if parts else ""
    draft_id = parts[1] if len(parts) > 1 else ""

    # --- back:<did> ---
    if action == "back":
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        entry = drafts[draft_id]
        context.user_data.pop("ui_state", None)
        text, kb = _effective_summary(update, entry, draft_id)
        await query.edit_message_text(text, reply_markup=kb)
        return

    # --- no:<did> (cancel) ---
    if action == "no":
        drafts.pop(draft_id, None)
        context.user_data["drafts"] = drafts
        context.user_data.pop("active_draft_id", None)
        context.user_data.pop("ui_state", None)
        await query.edit_message_text("Cancelled.")
        return

    # --- ok:<did> (confirm) ---
    if action == "ok":
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        entry = drafts[draft_id]
        draft = entry["draft"]
        # Validate before popping
        if not draft.items:
            await query.edit_message_text(
                "Tap Add to enter a food before confirming.",
                reply_markup=render_review(draft, draft_id, app_button=_app_button(update)),
            )
            return
        bad = _unmatched(draft)
        if bad:
            items_str = ", ".join(str(i + 1) for i in bad)
            await query.edit_message_text(
                calorie_pipeline.review_summary(draft) +
                f"\n\nItem(s) {items_str} have no match. Tap to Swap, Set calories, or Remove, then Confirm.",
                reply_markup=render_review(draft, draft_id, app_button=_app_button(update)),
            )
            return
        # Only pop and log once validation passes
        drafts.pop(draft_id)
        context.user_data["drafts"] = drafts
        context.user_data.pop("active_draft_id", None)
        uid = update.effective_user.id
        # Apply share fractions before logging so only the eater's portion is stored.
        shares = entry.get("shares", [])
        to_log = calorie_pipeline.effective_estimate(draft, shares)
        badge = calorie_pipeline.split_badge(shares)
        try:
            # Album drafts carry several photos; the first is the representative
            # stored in image_bytes, the rest persist via extra_images.
            extra = [b for (b, _) in entry.get("images", [])[1:]] or None
            meal_id = await asyncio.to_thread(
                consumption_tracker.log_consumption,
                uid, to_log, channel="bot",
                db_path=DB_PATH,
                image_bytes=entry.get("image_bytes"),
                extra_images=extra,
                image_root=IMAGE_ROOT,
                media_type=entry.get("media_type"),
                local_tz_offset_hours=TZ_OFFSET,
                day_start_hour=DAY_START_HOUR,
            )
            logger.info("logged meal_id=%d for user=%d", meal_id, uid)
            totals, goals = await asyncio.gather(
                asyncio.to_thread(
                    consumption_tracker.daily_totals, uid, None, DB_PATH,
                    TZ_OFFSET, DAY_START_HOUR,
                ),
                asyncio.to_thread(consumption_tracker.get_goals, uid, DB_PATH),
            )
            reply = (
                f"Logged meal #{meal_id}.\n\n"
                + calorie_pipeline.format_goal_progress(
                    totals, goals, title="Today", meals=totals["meals"],
                )
            )
            await query.edit_message_text(reply, reply_markup=_app_markup(_app_button(update)))
        except Exception as exc:
            logger.warning("Meal confirmation failed (%s)", type(exc).__name__)
            await query.edit_message_text("Couldn't log the meal. Please try again.")
        return

    # --- add:<did> ---
    if action == "add":
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        context.user_data["ui_state"] = ("await_add", draft_id)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text='Type the food to add, optionally followed by grams, e.g. "banana 120".',
        )
        return

    # --- Split actions (splm/splc/spli/splr/splx/splmenu/shitem) ---
    idx_str = parts[2] if len(parts) > 2 else ""

    if action == "splmenu":
        # Open split options menu.
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        entry = drafts[draft_id]
        header, kb = render_split_menu(draft_id, entry.get("shares", []))
        await query.edit_message_text(header, reply_markup=kb)
        return

    if action == "splm":
        # Whole-meal divide by N preset.
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        try:
            n = int(idx_str)
            if n < 1:
                raise ValueError
        except ValueError:
            await query.answer("Invalid split value.")
            return
        entry = drafts[draft_id]
        entry["shares"] = [1.0 / n] * len(entry["draft"].items)
        text, kb = _effective_summary(update, entry, draft_id)
        await query.edit_message_text(text, reply_markup=kb)
        return

    if action == "splc":
        # Custom N -- prompt typed input.
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        context.user_data["ui_state"] = ("await_split_n", draft_id)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="How many people are sharing equally? Enter a number (2 = half, 3 = a third...):",
        )
        return

    if action == "spli":
        # Per-item split menu.
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        entry = drafts[draft_id]
        header, kb = render_per_item_split(entry["draft"], draft_id, entry.get("shares", []))
        await query.edit_message_text(header, reply_markup=kb)
        return

    if action == "shitem":
        # Edit share for one item.
        try:
            idx = int(idx_str)
        except (ValueError, TypeError):
            return
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        entry = drafts[draft_id]
        if not (0 <= idx < len(entry["draft"].items)):
            return
        context.user_data["ui_state"] = ("await_item_share", draft_id, idx)
        item = entry["draft"].items[idx]
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"How many people shared \"{item.detected}\"? (1 = all mine, 2 = half, 3 = a third):",
        )
        return

    if action == "splr":
        # Uneven ratio -- prompt typed input.
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        context.user_data["ui_state"] = ("await_split_ratio", draft_id)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text='Enter your share as a ratio, e.g. "2:1" means you ate twice as much as your friend:',
        )
        return

    if action == "splx":
        # Reset all shares to 1.0.
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        entry = drafts[draft_id]
        entry["shares"] = [1.0] * len(entry["draft"].items)
        text, kb = _effective_summary(update, entry, draft_id)
        await query.edit_message_text(text, reply_markup=kb)
        return

    # Actions that need an item index: item|port|swap|kcal|rm|alts|pick

    if action == "pick":
        # pick:<did>:<idx>:<fdc_id>
        idx_parts = idx_str.split(":", 1)
        raw_idx = idx_parts[0]
        fdc_id_str = idx_parts[1] if len(idx_parts) > 1 else ""
        try:
            idx = int(raw_idx)
            fdc_id = int(fdc_id_str)
        except ValueError:
            return
        if draft_id not in drafts:
            await query.edit_message_text("Draft expired.")
            return
        entry = drafts[draft_id]
        try:
            entry["draft"] = await asyncio.to_thread(
                calorie_pipeline.apply_correction,
                entry["draft"], idx, fdc_id=fdc_id, db_path=DB_PATH,
            )
        except Exception as exc:
            logger.warning("Food replacement failed (%s)", type(exc).__name__)
            await query.edit_message_text("Couldn't replace the item. Please try again.")
            return
        text, kb = _effective_summary(update, entry, draft_id)
        await query.edit_message_text(text, reply_markup=kb)
        return

    # Parse idx for remaining actions
    try:
        idx = int(idx_str)
    except (ValueError, TypeError):
        return

    if draft_id not in drafts:
        await query.edit_message_text("Draft expired.")
        return
    entry = drafts[draft_id]
    draft = entry["draft"]

    if action == "item":
        if not (0 <= idx < len(draft.items)):
            return
        header, kb = render_item_menu(draft, draft_id, idx)
        await query.edit_message_text(header, reply_markup=kb)
        return

    if action == "rm":
        if 0 <= idx < len(draft.items):
            # Sync shares before mutating the draft.
            shares: list[float] = entry.setdefault("shares", [1.0] * len(draft.items))
            if 0 <= idx < len(shares):
                shares.pop(idx)
            entry["draft"] = calorie_pipeline.remove_item(draft, idx)
        text, kb = _effective_summary(update, entry, draft_id)
        await query.edit_message_text(text, reply_markup=kb)
        return

    if action == "alts":
        if not (0 <= idx < len(draft.items)):
            return
        it = draft.items[idx]
        try:
            candidates = await asyncio.to_thread(
                usda_local.local_search, it.detected, page_size=8, db_path=DB_PATH
            )
        except Exception:
            candidates = []
        if not candidates:
            await query.edit_message_text(
                f"No local alternatives found for \"{it.detected}\". Try Swap instead.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("⬅️ Back", callback_data=f"item:{draft_id}:{idx}")
                ]]),
            )
            return
        header, kb = render_alternatives(draft, draft_id, idx, candidates)
        await query.edit_message_text(header, reply_markup=kb)
        return

    if action == "port":
        context.user_data["ui_state"] = ("await_portion", draft_id, idx)
        it = draft.items[idx]
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"Enter new portion in grams for \"{it.detected}\" (currently {it.portion_g:.0f}g):",
        )
        return

    if action == "swap":
        context.user_data["ui_state"] = ("await_food", draft_id, idx)
        it = draft.items[idx]
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"Type the correct food name to replace \"{it.detected}\":",
        )
        return

    if action == "kcal":
        context.user_data["ui_state"] = ("await_kcal", draft_id, idx)
        it = draft.items[idx]
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"Enter calories (kcal) for \"{it.detected}\" (currently {it.kcal:.0f} kcal):",
        )
        return


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

async def cmd_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    pending = False
    if update.effective_user is not None:
        try:
            pending = await asyncio.to_thread(
                consumption_tracker.onboarding_pending,
                update.effective_user.id,
                DB_PATH,
            )
        except Exception:
            logger.exception("cmd_start onboarding_pending error")
    await update.message.reply_text(
        "Welcome to UnfatMe.\n\n"
        "Send a photo or describe your meal to log calories.\n\n"
        "/today  /goals  /week  /recent  /top\n"
        "Use /usage to check how many scans you have left.",
        reply_markup=HOME_KEYBOARD,
    )
    launcher = _app_button(update, "Start setup" if pending else "Open UnfatMe")
    if launcher:
        privacy_url = urljoin(launcher.web_app.url, "/privacy")
        await update.message.reply_text(
            "Set your goals or skip straight to logging."
            if pending else "See your meals and edit your goals in the app.",
            reply_markup=InlineKeyboardMarkup([
                [launcher],
                [InlineKeyboardButton("Privacy policy", url=privacy_url)],
            ]),
        )


async def _scan_balance(user_id: int) -> str:
    budget = await asyncio.to_thread(consumption_tracker.analysis_budget, user_id, DB_PATH)
    remaining = budget["remaining"]
    if remaining is None:
        return "Unlimited scans"
    return f"{remaining} of {budget['limit']} scans left"


async def cmd_usage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(await _scan_balance(update.effective_user.id))


async def cmd_today(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    uid = update.effective_user.id
    try:
        totals, goals = await asyncio.gather(
            asyncio.to_thread(
                consumption_tracker.daily_totals, uid, None, DB_PATH,
                TZ_OFFSET, DAY_START_HOUR,
            ),
            asyncio.to_thread(consumption_tracker.get_goals, uid, DB_PATH),
        )
        await update.message.reply_text(
            calorie_pipeline.format_goal_progress(
                totals, goals, title="Today", meals=totals["meals"],
            ),
            reply_markup=HOME_KEYBOARD,
        )
    except Exception:
        logger.exception("cmd_today error")
        await update.message.reply_text("Failed to fetch today's totals.")


async def cmd_week(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    uid = update.effective_user.id
    try:
        local_now = datetime.now(timezone.utc) + timedelta(hours=TZ_OFFSET)
        effective_now = local_now - timedelta(hours=DAY_START_HOUR)
        end = effective_now.strftime("%Y-%m-%d")
        start = (effective_now - timedelta(days=6)).strftime("%Y-%m-%d")
        rows = await asyncio.to_thread(
            consumption_tracker.range_daily, uid, start, end, DB_PATH
        )
        by_date = {r["local_date"]: r for r in rows}
        days = [
            (effective_now - timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range(6, -1, -1)
        ]
        max_kcal = max((by_date.get(d, {}).get("kcal", 0) for d in days), default=1) or 1
        BARS = " ▁▂▃▄▅▆▇█"
        lines = []
        for d in days:
            kcal = by_date.get(d, {}).get("kcal", 0)
            bar_idx = round(kcal / max_kcal * (len(BARS) - 1))
            bar = BARS[bar_idx]
            label = d[5:]
            lines.append(f"{label} {bar} {kcal:.0f}")
        await update.message.reply_text(
            "Last 7 days (kcal):\n" + "\n".join(lines),
            reply_markup=HOME_KEYBOARD,
        )
    except Exception:
        logger.exception("cmd_week error")
        await update.message.reply_text("Failed to fetch weekly data.")


async def cmd_recent(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    uid = update.effective_user.id
    try:
        meals = await asyncio.to_thread(
            consumption_tracker.recent_meals, uid, 10, DB_PATH
        )
        if not meals:
            await update.message.reply_text("No meals logged yet.", reply_markup=HOME_KEYBOARD)
            return
        # Build one message per meal with an inline Delete button
        await update.message.reply_text("Recent meals:", reply_markup=HOME_KEYBOARD)
        for m in meals:
            meal_id = m.get("id", "?")
            text = describe_recent_meal(m)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 Delete", callback_data=f"del:{meal_id}")
            ]])
            await update.message.reply_text(text, reply_markup=kb)
    except Exception:
        logger.exception("cmd_recent error")
        await update.message.reply_text("Failed to fetch recent meals.")


async def cmd_top(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    uid = update.effective_user.id
    try:
        foods = await asyncio.to_thread(
            consumption_tracker.top_foods, uid, 10, DB_PATH
        )
        if not foods:
            await update.message.reply_text("No foods logged yet.", reply_markup=HOME_KEYBOARD)
            return
        lines = ["Top foods:"]
        for i, f in enumerate(foods, 1):
            name = f.get("matched_name") or "Unknown"
            times = f.get("times", 0)
            avg_g = f.get("avg_portion_g") or 0
            lines.append(f"{i}. {name}  x{times}  avg {avg_g:.0f}g")
        await update.message.reply_text("\n".join(lines), reply_markup=HOME_KEYBOARD)
    except Exception:
        logger.exception("cmd_top error")
        await update.message.reply_text("Failed to fetch top foods.")


async def cmd_goals(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Show current daily targets and reference context."""
    uid = update.effective_user.id
    try:
        goals = await asyncio.to_thread(consumption_tracker.get_goals, uid, DB_PATH)
        ref = goals.get("reference", {})
        adj = ref.get("adjustment_rules", {})
        tag = " (default)" if goals.get("is_default") else ""
        lines = [
            f"🎯 Daily targets{tag}",
            f"🔥 {goals['kcal']:.0f} kcal",
            f"🥩 Protein {goals['protein_g']:.0f}g",
            f"🍚 Carbs {goals['carb_g']:.0f}g",
            f"🧈 Fat {goals['fat_g']:.0f}g",
            f"🌿 Fiber {goals['fiber_g']:.0f}g",
        ]
        if ref:
            lines += [
                "",
                "Reference",
                f"  BMR {ref.get('bmr_kcal', '--')} kcal"
                f" / TDEE {ref.get('tdee_kcal', '--')} kcal",
            ]
            deficit = ref.get("deficit_kcal")
            if deficit:
                label = "Deficit" if deficit > 0 else "Surplus"
                lines.append(f"  {label} {abs(deficit):g} kcal/day")
            current_weight = ref.get("current_weight_kg")
            target_weight = ref.get("target_weight_kg")
            if current_weight is not None and target_weight is not None:
                timeline = ref.get("timeline_weeks")
                estimate = f" in ~{timeline} weeks" if timeline is not None else ""
                lines.append(f"  {current_weight:g} kg -> {target_weight:g} kg{estimate}")
        if adj:
            lines += [
                "",
                "Adjustment rule",
                f"  < {adj.get('if_loss_under_kg_per_week', '--')} kg/wk"
                f" -> subtract {adj.get('then_subtract_kcal', '--')} kcal",
                f"  > {adj.get('if_loss_over_kg_per_week', '--')} kg/wk"
                f" -> add {adj.get('then_add_kcal', '--')} kcal",
                f"  Recalc TDEE every {adj.get('recalc_tdee_every_kg_lost', '--')} kg lost",
            ]
        lines.append("\nTo update: /setgoals <kcal> <protein> <carb> <fat> [fiber]")
        launcher = _app_markup(_app_button(update, "Edit goals", goals=True))
        await update.message.reply_text("\n".join(lines), reply_markup=launcher or HOME_KEYBOARD)
    except Exception:
        logger.exception("cmd_goals error")
        await update.message.reply_text("Failed to fetch goals.")


async def cmd_setgoals(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """/setgoals <kcal> <protein_g> <carb_g> <fat_g> [fiber_g] -- update daily targets."""
    args = context.args or []
    if len(args) < 4:
        await update.message.reply_text(
            "Usage: /setgoals <kcal> <protein_g> <carb_g> <fat_g> [fiber_g]\n"
            "Example: /setgoals 2050 185 170 70 30"
        )
        return
    try:
        kcal = float(args[0])
        prot = float(args[1])
        carb = float(args[2])
        fat  = float(args[3])
        fiber = float(args[4]) if len(args) > 4 else None
    except ValueError:
        await update.message.reply_text("All values must be numbers.")
        return
    if any(not isfinite(v) or v < 0 for v in (kcal, prot, carb, fat, fiber) if v is not None):
        await update.message.reply_text("Values must be finite and non-negative.")
        return
    uid = update.effective_user.id
    try:
        kwargs: dict = dict(kcal=kcal, protein_g=prot, carb_g=carb, fat_g=fat, db_path=DB_PATH)
        if fiber is not None:
            kwargs["fiber_g"] = fiber
        new_goals = await asyncio.to_thread(consumption_tracker.set_goals, uid, channel="bot", **kwargs)
        lines = [
            "Goals updated.",
            f"🔥 {new_goals['kcal']:.0f} kcal",
            f"🥩 Protein {new_goals['protein_g']:.0f}g",
            f"🍚 Carbs {new_goals['carb_g']:.0f}g",
            f"🧈 Fat {new_goals['fat_g']:.0f}g",
        ]
        if fiber is not None:
            lines.append(f"🌿 Fiber {new_goals['fiber_g']:.0f}g")
        await update.message.reply_text("\n".join(lines), reply_markup=HOME_KEYBOARD)
    except Exception:
        logger.exception("cmd_setgoals error")
        await update.message.reply_text("Failed to save goals.")


async def cmd_delete(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Typed fallback: /delete <meal_id>."""
    uid = update.effective_user.id
    args = context.args
    if not args:
        await update.message.reply_text("Usage: /delete <meal_id>")
        return
    try:
        meal_id = int(args[0])
    except ValueError:
        await update.message.reply_text("meal_id must be a number.")
        return
    try:
        owner = await asyncio.to_thread(
            consumption_tracker.meal_owner, meal_id, DB_PATH
        )
        if owner is None:
            await update.message.reply_text("Meal not found.")
            return
        if owner != uid:
            await update.message.reply_text("That meal belongs to another user.")
            return
        await asyncio.to_thread(
            consumption_tracker.delete_meal, meal_id, DB_PATH, IMAGE_ROOT, channel="bot"
        )
        logger.info("user=%d deleted meal_id=%d (via /delete command)", uid, meal_id)
        await update.message.reply_text(f"Meal #{meal_id} deleted.")
    except Exception:
        logger.exception("cmd_delete error")
        await update.message.reply_text("Failed to delete meal.")


def _private_owner(update: Update) -> bool:
    user, chat = update.effective_user, update.effective_chat
    return bool(user and chat and chat.id == user.id and consumption_tracker.is_owner(user.id))


async def cmd_stats(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Show demand stats to the owner in a private chat."""
    if not _private_owner(update):
        return
    try:
        await asyncio.to_thread(
            consumption_tracker.record_action, update.effective_user.id, "bot", "stats_viewed", DB_PATH
        )
        stats = await asyncio.to_thread(
            consumption_tracker.get_usage_stats, DB_PATH
        )
        limit = consumption_tracker.free_analysis_limit()
        lines = [
            "UnfatMe usage stats",
            f"Total users: {stats['total_users']}",
            f"Users with >= 1 analysis: {stats['users_with_analysis']}",
            f"Users who hit limit ({limit}): {stats['users_hit_limit']}",
            f"Blocked attempts after limit: {stats['blocked_attempts']}",
        ]
        await update.message.reply_text("\n".join(lines), reply_markup=HOME_KEYBOARD)
    except Exception:
        logger.exception("cmd_stats error")
        await update.message.reply_text("Failed to fetch usage stats.")


def _audit_report(owner_id: int, export: bool) -> bytes | list[str]:
    conn = consumption_tracker.connect(DB_PATH)
    try:
        consumption_tracker.append_audit(
            conn, owner_id, "bot", "audit_exported" if export else "audit_viewed"
        )
        conn.commit()
        if export:
            output = io.StringIO(newline="")
            writer = csv.writer(output)
            rows = conn.execute(
                "SELECT id, timestamp, user_id, channel, action, meal_id, image_hash, model, cost "
                "FROM audit_log ORDER BY id"
            )
            writer.writerow([col[0] for col in rows.description])
            for row in rows:
                # Protect spreadsheet readers from formula-like provider model names.
                writer.writerow([
                    "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
                    else value for value in row
                ])
            return output.getvalue().encode("utf-8")

        lines = ["Recent activity (UTC)"]
        for row in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 10"):
            meal_type = "saved meal" if row["action"].startswith("saved_meal_") else "meal"
            meal = f" {meal_type} #{row['meal_id']}" if row["meal_id"] else ""
            lines.append(
                f"{row['timestamp'][:19]} {row['user_id']} {row['channel']} {row['action']}{meal}"
            )
        lines.append("\nPer-user totals (reported cost in USD)")
        for row in conn.execute(
            "SELECT user_id, analyses_used, COUNT(*) AS events, SUM(action='analysis_completed') AS analyses, "
            "SUM(action='analysis_cached') AS cached, SUM(action='limit_refused') AS refused, "
            "SUM(action='meal_logged') AS meals, SUM(cost) AS cost "
            "FROM audit_log LEFT JOIN user_usage USING(user_id) GROUP BY user_id ORDER BY user_id"
        ):
            cost = "unknown" if row["cost"] is None else f"{row['cost']:.6f}"
            used = row["analyses_used"] or 0
            lines.append(
                f"{row['user_id']} events={row['events']} analyses={row['analyses']} "
                f"slots used={used} cached={row['cached']} refused={row['refused']} "
                f"meals={row['meals']} cost={cost}"
            )
        lines.append("\n/audit csv exports all events.")
        return lines
    finally:
        conn.close()


async def cmd_audit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show recent events and per-user totals, or send the full CSV in private."""
    if not _private_owner(update):
        return
    try:
        export = bool(context.args and context.args[0].lower() == "csv")
        report = await asyncio.to_thread(_audit_report, update.effective_user.id, export)
        if isinstance(report, bytes):
            await update.message.reply_document(document=report, filename="unfatme-audit.csv")
            return
        page = ""
        for line in report:
            if len(page) + len(line) + 1 > 4096:
                await update.message.reply_text(page)
                page = ""
            page += ("\n" if page else "") + line
        await update.message.reply_text(page)
    except Exception:
        logger.exception("cmd_audit error")
        await update.message.reply_text("Failed to fetch audit log.")


# --------------------------------------------------------------------------- #
# Startup commands registration
# --------------------------------------------------------------------------- #

async def _post_init(application) -> None:
    await application.bot.set_my_commands([
        BotCommand("start", "Show help and home keyboard"),
        BotCommand("help", "Show help"),
        BotCommand("usage", "Check your remaining scans"),
        BotCommand("today", "Today's macros vs daily goals"),
        BotCommand("goals", "View daily macro targets"),
        BotCommand("setgoals", "Update daily targets"),
        BotCommand("week", "Last 7 days calorie chart"),
        BotCommand("recent", "Last 10 logged meals"),
        BotCommand("top", "Most eaten foods"),
        BotCommand("delete", "Delete a meal by ID"),
    ])
    web_app = _webapp_info()
    if web_app:
        await application.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Open app", web_app=web_app)
        )
    me = await application.bot.get_me()
    logger.info("Bot ready. Message @%s on Telegram. Ctrl+C to stop.", me.username)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def _private_only(handler):
    async def guarded(update, context):
        chat = update.effective_chat
        if chat is None:
            return
        if chat.type == "private" and update.effective_user is not None:
            await handler(update, context)
        elif chat.type in ("group", "supergroup"):
            prompt = "Please message me privately to use UnfatMe."
            if update.callback_query:
                await update.callback_query.answer(prompt)
            elif update.effective_message:
                await update.effective_message.reply_text(prompt)
    return guarded


def register_handlers(app) -> None:
    for command, handler in (
        ("start", cmd_start), ("help", cmd_start), ("usage", cmd_usage),
        ("today", cmd_today), ("goals", cmd_goals), ("setgoals", cmd_setgoals),
        ("week", cmd_week), ("recent", cmd_recent), ("top", cmd_top),
        ("delete", cmd_delete), ("stats", cmd_stats), ("audit", cmd_audit),
    ):
        app.add_handler(CommandHandler(
            command, _private_only(handler), filters=filters.UpdateType.MESSAGE
        ))
    app.add_handler(MessageHandler(
        filters.UpdateType.MESSAGE & filters.PHOTO, _private_only(handle_photo)
    ))
    app.add_handler(MessageHandler(
        filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, _private_only(handle_text)
    ))
    app.add_handler(CallbackQueryHandler(_private_only(handle_callback)))


def main() -> None:
    if not BOT_TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN not set")
    if not OPENROUTER_KEY:
        sys.exit("OPENROUTER_API_KEY not set")
    _check_db()

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(_post_init)
        .build()
    )
    register_handlers(app)

    logger.info("Bot starting...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
