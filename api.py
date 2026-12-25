"""
FastAPI service for the UnfatMe Telegram Mini App.

Wraps the calorie pipeline and consumption tracker over HTTP.
Also runs the Telegram bot in polling mode as a background asyncio task
inside the FastAPI lifespan, so one uvicorn process handles both.

Env vars (all shared with bot.py):
    TELEGRAM_BOT_TOKEN    - bot token from @BotFather
    OPENROUTER_API_KEY    - for vision + matching models
    CALORIE_DB_PATH       - path to SQLite db (default: calories.db)
    MEAL_IMAGE_ROOT       - root dir for image store (default: meal_images)
    LOCAL_TZ_OFFSET_HOURS - hours offset from UTC (default: 8.0 = SGT)
    DAY_START_HOUR        - local hour at which the day resets (default: 5)
    FREE_ANALYSIS_LIMIT   - see environment variables in README.md
    OWNER_CONTACT         - Telegram @handle or t.me link shown at the limit
    OWNER_USER_ID         - see owner settings in README.md

See Local Setup in README.md for launch instructions.
"""

from __future__ import annotations

import asyncio
import contextvars
import hmac
import json
import logging
import os
import re as _re
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Load .env before any other local imports so all modules see the vars.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

# Side-effect import: executes the mandatory monkeypatch in bot.py:
#   calorie_pipeline.usda_search = sg_local.combined_search
#   calorie_pipeline.OPENROUTER_KEY = OPENROUTER_KEY
# and configures logging. We never call bot.main().
import bot as _bot

from analysis import Analysis, reserve_typed_resolution
import calorie_pipeline
import consumption_tracker
import model_usage
from webapp_auth import get_user_id, require_bot_token

logger = logging.getLogger("calorie.api")

# Re-use the same resolved config that bot.py already read from env.
DB_PATH = _bot.DB_PATH
IMAGE_ROOT = _bot.IMAGE_ROOT
TZ_OFFSET = _bot.TZ_OFFSET
DAY_START_HOUR = _bot.DAY_START_HOUR

MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB per image
MAX_IMAGES = 3
MAX_UPLOAD_BYTES = 30 * 1024 * 1024
FORM_OVERHEAD_BYTES = 1024 * 1024
MAX_MEAL_ITEMS = 30

STATIC_DIR = Path(__file__).parent / "webapp" / "dist"

# Set DISABLE_BOT_POLLING=1 in local dev when a remote deployment is already
# polling the same token (two pollers = Conflict error from Telegram).
DISABLE_BOT_POLLING = os.getenv("DISABLE_BOT_POLLING", "0") == "1"
_ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "").strip()
_REL_PATH_RE = _re.compile(r"^\d{4}/\d{2}/[a-f0-9]{64}\.(jpg|jpeg|png|webp)$")


# --------------------------------------------------------------------------- #
# Per-request log streaming for /api/detect-stream
#
# The bot and every webapp request emit progress from the same process.
# A naive per-request handler attach would leak the
# bot's resolve logs (or a second concurrent stream's logs) into this request's
# feed. Instead we attach ONE app-lifetime handler and route by a per-request
# ContextVar. `asyncio.to_thread` copies the current context into the worker
# thread, so a record emitted inside a request's pipeline thread resolves to
# THAT request's queue. Records emitted outside a stream (the bot, or any code
# that never set the var) find `default=None` and are dropped here, so nothing
# ever leaks between requests.
# --------------------------------------------------------------------------- #

_log_queue_var: contextvars.ContextVar[asyncio.Queue | None] = contextvars.ContextVar(
    "detect_log_queue", default=None
)


class _QueueLogHandler(logging.Handler):
    """Route a formatted log record to the asyncio.Queue in the current request's
    ContextVar, if one is set. The `if q is None` gate is the entire isolation
    defense: no record is ever enqueued outside an active stream's context."""

    def emit(self, record: logging.LogRecord) -> None:
        q = _log_queue_var.get()
        if q is None:
            return
        loop = getattr(q, "_detect_loop", None)
        if loop is None:
            return
        try:
            msg = self.format(record)
            loop.call_soon_threadsafe(q.put_nowait, msg)
        except Exception:
            # A streaming log line is best-effort; never let it break the request.
            pass


class _StripQueryFilter(logging.Filter):
    """Drop the query string from uvicorn access-log lines. Food lookups carry
    the typed food name in `?q=`, which must stay out of shared logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


logging.getLogger("uvicorn.access").addFilter(_StripQueryFilter())

_resolve_log = logging.getLogger("calorie.resolve")
_resolve_log.setLevel(logging.INFO)
_detect_log_handler = _QueueLogHandler(level=logging.INFO)
_detect_log_handler.setFormatter(logging.Formatter("%(message)s"))
_resolve_log.addHandler(_detect_log_handler)


# --------------------------------------------------------------------------- #
# PTB bot: manual lifecycle inside FastAPI lifespan
# --------------------------------------------------------------------------- #

def _build_ptb_app():
    """Create and wire up the PTB Application (handlers only, no polling)."""
    from telegram.ext import ApplicationBuilder

    ptb = ApplicationBuilder().token(_bot.BOT_TOKEN).build()
    _bot.register_handlers(ptb)
    return ptb


@asynccontextmanager
async def lifespan(fast_app: FastAPI):
    if getattr(fast_app.state, "local_dev_user", None) is None:
        if os.getenv("WEBAPP_DEV_USER", ""):
            raise RuntimeError("WEBAPP_DEV_USER is only supported by dev_server.py")
        require_bot_token()
    _bot._check_db()

    # Only start the bot if credentials are available and polling is not
    # explicitly disabled. Set DISABLE_BOT_POLLING=1 in local dev when a
    # remote deployment already holds the polling slot for this token.
    bot_ready = bool(_bot.BOT_TOKEN and _bot.OPENROUTER_KEY and not DISABLE_BOT_POLLING)
    ptb = None

    if DISABLE_BOT_POLLING:
        logger.info("Bot polling disabled (DISABLE_BOT_POLLING=1). API-only mode.")
    elif bot_ready:
        ptb = _build_ptb_app()
        await ptb.initialize()
        # ApplicationBuilder.post_init is NOT called by initialize() in a
        # manual lifecycle. Call it explicitly so commands are registered.
        await _bot._post_init(ptb)
        await ptb.updater.start_polling(drop_pending_updates=True)
        await ptb.start()
        logger.info("Telegram bot polling started.")
    else:
        logger.warning(
            "BOT_TOKEN or OPENROUTER_KEY missing, Telegram bot not started."
        )

    yield

    if ptb is not None:
        await ptb.updater.stop()
        await ptb.stop()
        await ptb.shutdown()
        logger.info("Telegram bot stopped.")


# --------------------------------------------------------------------------- #
# FastAPI app
# --------------------------------------------------------------------------- #

app = FastAPI(title="UnfatMe API", version="0.1.0", lifespan=lifespan)


@app.get("/privacy", include_in_schema=False)
async def privacy():
    return FileResponse(Path(__file__).with_name("privacy.html"), media_type="text/html")


# --------------------------------------------------------------------------- #
# /api/today  (Phase 0: proves the end-to-end path)
# --------------------------------------------------------------------------- #

def _build_today(user_id: int) -> dict:
    """Assemble today's totals/goals/progress/meals. Fully synchronous; both
    /api/today and /api/confirm dispatch it through asyncio.to_thread."""
    consumption_tracker.record_user_seen(user_id, db_path=DB_PATH)
    totals = consumption_tracker.daily_totals(
        user_id,
        db_path=DB_PATH,
        local_tz_offset_hours=TZ_OFFSET,
        day_start_hour=DAY_START_HOUR,
    )
    goals = consumption_tracker.get_goals(user_id, db_path=DB_PATH)
    progress = calorie_pipeline.format_goal_progress(totals, goals)

    # Scope the meal list to the SAME local_date daily_totals used, so the
    # section count and the ring agree even across the 05:00 day boundary.
    local_date = consumption_tracker._local_date(
        datetime.now(timezone.utc), TZ_OFFSET, DAY_START_HOUR
    )
    rows = consumption_tracker.meals_for_date(user_id, local_date, db_path=DB_PATH)
    meals = [
        {
            "id": r["id"],
            "title": consumption_tracker.meal_title(r["items"], r.get("notes")),
            "logged_at": r["logged_at"],
            "item_count": len(r["items"]),
            "total_kcal": r["total_kcal"],
            "image_hash": r["image_hash"],
        }
        for r in rows
    ]
    return {
        "totals": totals,
        "goals": goals,
        "progress": progress,
        "meals": meals,
    }


@app.get("/api/today")
async def api_today(user_id: int = Depends(get_user_id)):
    """Return today's macro totals, daily goals, and a formatted progress string."""
    return await asyncio.to_thread(_build_today, user_id)


@app.get("/api/usage")
async def api_usage(user_id: int = Depends(get_user_id)):
    budget = await asyncio.to_thread(consumption_tracker.analysis_budget, user_id, DB_PATH)
    return JSONResponse(budget, headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------- #
# /api/image/{hash}  (user-scoped, ownership-gated)
# --------------------------------------------------------------------------- #

@app.get("/api/image/{image_hash}")
async def api_image(
    image_hash: str = PathParam(pattern=r"^[a-f0-9]{64}$"),
    user_id: int = Depends(get_user_id),
):
    """Serve a meal photo the requesting user owns. 422 for a malformed hash
    (rejected by the path pattern before this runs), 404 for unknown/unowned."""
    rel = await asyncio.to_thread(
        consumption_tracker.image_path_for_user,
        user_id, image_hash, db_path=DB_PATH,
    )
    if not rel:
        raise HTTPException(status_code=404, detail="Not found")
    abs_path = consumption_tracker.image_abs_path(rel, IMAGE_ROOT)
    if not os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="Not found")
    # Separate even private cache entries by Telegram credentials on shared devices.
    return FileResponse(
        abs_path,
        headers={"Cache-Control": "private, max-age=31536000, immutable", "Vary": "X-Init-Data"},
    )


# --------------------------------------------------------------------------- #
# /api/detect, /api/confirm, /api/alternatives  (the snap-to-log write flow)
# --------------------------------------------------------------------------- #

def _item_to_wire(it) -> dict:
    """Reshape a ResolvedItem into the MealItem wire dict. Unlike asdict(), this
    carries per100g and food, and converts the 0..1 bbox to 0..100 percent so the
    declared BBox type {l,t,w,h} is truthful on the wire."""
    per100 = calorie_pipeline._per100_from_item(it)
    bbox = None
    if it.bbox is not None:
        l, t, w, h = it.bbox  # 0..1 list [x,y,w,h]
        bbox = {"l": l * 100, "t": t * 100, "w": w * 100, "h": h * 100}
    return {
        "food": it.matched_name or it.detected,
        "portion_g": it.portion_g,
        "confidence": it.confidence,
        "source": it.source,
        "fdc_id": it.fdc_id,
        "per100g": {k: round(v, 1) for k, v in per100.items()},
        "bbox": bbox,
        "photo_index": it.photo_index,
        "macro_override": it.source == "label",
    }


def _resolve_local(name: str, portion_g: float):
    """Top local database hit with no model call. Zero-macro manual item when
    nothing matches."""
    # Same page size as /api/alternatives: combined_search's ranking depends on it.
    rows = calorie_pipeline.usda_search(name, 6, DB_PATH)
    if not rows:
        return calorie_pipeline.manual_item(name, portion_g)
    resolved = calorie_pipeline.resolve_by_fdc_id(rows[0]["fdcId"], portion_g, DB_PATH)
    resolved.detected = name
    return resolved


def _resolve_typed(user_id: int, name: str, portion_g: float):
    """Reserve a slot before any model matching or estimation can run."""
    if not reserve_typed_resolution(user_id, "miniapp", DB_PATH):
        return _resolve_local(name, portion_g)
    return calorie_pipeline.resolve_item(
        calorie_pipeline.DetectedFood(food=name, portion_g=portion_g, confidence=1.0),
        DB_PATH,
    )


def _cached_analysis_item(
    draft: list[dict], index: object, name: str, portion: float,
) -> calorie_pipeline.ResolvedItem | None:
    if type(index) is not int or not 0 <= index < len(draft):
        return None
    cached = draft[index]
    cached_name = cached["matched_name"] or cached["detected"]
    if cached["fdc_id"] is not None or cached_name != name:
        return None
    item = calorie_pipeline.ResolvedItem(**cached)
    per100 = calorie_pipeline._per100_from_item(item)
    return replace(item, portion_g=portion, **calorie_pipeline._scale_from_per100(per100, portion))


def _normalise_items(
    payload_items: list[dict], user_id: int, *, analysed_items: list[dict] | None = None,
) -> list:
    """Reuse cached analysis items and normalise typed, pinned, and manual items.
    Past the free limit, an item without an fdc_id can keep the per100g the
    client was shown, since it cannot be re-estimated."""
    items = []
    for it in payload_items:
        fid = it.get("fdc_id")
        portion = float(it.get("portion_g") or 100)
        name = it.get("food") or it.get("name") or ""
        if analysed_items and fid is None and not it.get("macro_override"):
            cached_item = _cached_analysis_item(
                analysed_items, it.get("analysis_item_index"), name, portion,
            )
            if cached_item is not None:
                items.append(cached_item)
                continue
        use_shown = it.get("per100g") and (it.get("macro_override") or (
            fid is None and consumption_tracker.analyses_exhausted(user_id, db_path=DB_PATH)
        ))
        if fid is not None:
            resolved = calorie_pipeline.resolve_by_fdc_id(int(fid), portion, DB_PATH)
            resolved.detected = it.get("food") or resolved.detected
        elif use_shown:
            resolved = calorie_pipeline.manual_item(name, portion)
        else:
            resolved = _resolve_typed(user_id, name, portion)
        if use_shown:
            per = it["per100g"]
            resolved.kcal = round(per["kcal"] * portion / 100, 1)
            resolved.protein_g = round(per["protein_g"] * portion / 100, 1)
            resolved.carb_g = round(per["carb_g"] * portion / 100, 1)
            resolved.fat_g = round(per["fat_g"] * portion / 100, 1)
            resolved.fiber_g = round(per.get("fiber_g", 0) * portion / 100, 1)
            resolved.source = "manual"
        items.append(resolved)
    return items


def _apply_preference_bias_sync(user_id: int, est, db_path: str) -> None:
    """Post-process a draft MealEstimate in-place: for each item whose detected
    food has a user preference (>= 3 confirms), re-resolve to the preferred fdc_id.
    Restores original detected, bbox, photo_index (draft-only fields).
    Called via asyncio.to_thread -- must not be async."""
    for i, item in enumerate(est.items):
        pref = consumption_tracker.user_preferred_fdc(
            user_id, item.detected, db_path=db_path
        )
        if pref is None:
            continue
        fdc_id, _ = pref
        orig_detected = item.detected
        orig_bbox = item.bbox
        orig_photo_index = item.photo_index
        try:
            new_item = calorie_pipeline.resolve_by_fdc_id(fdc_id, item.portion_g, db_path)
        except ValueError:
            continue  # fdc_id no longer in DB, skip silently
        new_item.detected = orig_detected
        new_item.bbox = orig_bbox
        new_item.photo_index = orig_photo_index
        est.items[i] = new_item


def _enforce_analysis_limit(analysis: Analysis) -> None:
    slot = analysis.prepare()
    if not slot["allowed"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "free_limit_reached",
                "message": consumption_tracker.limit_reached_message(
                    limit=slot["limit"]
                ),
                "analyses_used": slot["analyses_used"],
                "limit": slot["limit"],
                "owner_contact": consumption_tracker.owner_contact(),
            },
        )


async def _read_images(images: list[UploadFile]) -> list[tuple[bytes, str]]:
    """Release multipart spool files before any model call or streaming response."""
    blobs = []
    total = 0
    try:
        for image in images:
            data = await image.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                raise HTTPException(status_code=413, detail="image_too_large")
            total += len(data)
            if total > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="upload_too_large")
            blobs.append((data, image.content_type or "image/jpeg"))
    finally:
        for image in images:
            await image.close()
    return blobs


@asynccontextmanager
async def _upload_form(request: Request, *, max_files: int, max_bytes: int):
    """Limit the request stream before the form parser can buffer or spool it."""
    body_limit = max_bytes + FORM_OVERHEAD_BYTES
    try:
        declared = int(request.headers.get("content-length", "0"))
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid_content_length") from None
    if declared > body_limit:
        raise HTTPException(status_code=413, detail="upload_too_large")

    received = 0

    async def receive():
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > body_limit:
            # The multipart parser closes partially spooled files on this exception.
            raise MultiPartException("upload_too_large")
        return message

    bounded = Request(request.scope, receive)
    try:
        form = await bounded.form(max_files=max_files, max_fields=2)
    except (StarletteHTTPException, MultiPartException) as exc:
        detail = exc.detail if isinstance(exc, StarletteHTTPException) else exc.message
        if detail == "upload_too_large":
            raise HTTPException(status_code=413, detail=detail) from None
        if detail.startswith("Too many files."):
            raise HTTPException(status_code=413, detail="too_many_images") from None
        raise HTTPException(status_code=400, detail="invalid_upload_form") from None
    try:
        yield form
    finally:
        await form.close()


def _form_images(form: FormData) -> list[UploadFile]:
    images = form.getlist("images")
    if any(not isinstance(image, UploadFile) for image in images):
        raise HTTPException(status_code=422, detail="invalid_images")
    return images


async def _image_uploads(request: Request, _user_id: int = Depends(get_user_id)):
    async with _upload_form(request, max_files=MAX_IMAGES, max_bytes=MAX_UPLOAD_BYTES) as form:
        images = _form_images(form)
        if not images:
            raise HTTPException(status_code=422, detail="missing_images")
        yield images


@app.post("/api/detect")
async def api_detect(
    images: list[UploadFile] = Depends(_image_uploads),
    user_id: int = Depends(get_user_id),
):
    """Run Stage-1 detection + Stage-2 resolution over the uploaded photo(s).
    Returns a draft with macros and bounding boxes. Only confirmation logs a meal."""
    blobs = await _read_images(images)
    if not blobs:
        raise HTTPException(status_code=400, detail="no images")
    return await _detect(Analysis(user_id, "miniapp", DB_PATH, images=blobs))


async def _detect(analysis: Analysis) -> dict:
    await asyncio.to_thread(_enforce_analysis_limit, analysis)
    refund = analysis.cached is None
    try:
        est = await asyncio.to_thread(analysis.run)
        if analysis.images:
            await asyncio.to_thread(_apply_preference_bias_sync, analysis.user_id, est, DB_PATH)
        result = _est_to_detect_result(est, analysis.cache_key)
        refund = refund and not est.items
        return result
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Detection failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="detection_failed") from None
    finally:
        await analysis.settle(refund)


def _est_to_detect_result(est, analysis_key: str | None) -> dict:
    items = [_item_to_wire(item) for item in est.items]
    result = {
        "items": items,
        "totals": {
            "kcal": est.total_kcal,
            "protein_g": est.total_protein_g,
            "carb_g": est.total_carb_g,
            "fat_g": est.total_fat_g,
            "fiber_g": est.total_fiber_g,
        },
        "notes": est.notes,
    }
    if analysis_key:
        for index, item in enumerate(items):
            if item["fdc_id"] is None:
                item["analysis_item_index"] = index
                result["analysis_key"] = analysis_key
    return result


@app.post("/api/detect-stream")
async def api_detect_stream(
    images: list[UploadFile] = Depends(_image_uploads),
    user_id: int = Depends(get_user_id),
):
    """Stream request-scoped progress as NDJSON ({"type":"log","msg":...}).

    The terminal message is either {"type":"done","result":{...}} with the
    /api/detect result shape or {"type":"error","detail":"detection_failed"}.
    Per-food calorie updates belong in this stream, where the requesting user
    can see them without exposing them in shared logs.
    """
    blobs = await _read_images(images)
    if not blobs:
        raise HTTPException(status_code=400, detail="no images")
    analysis = Analysis(user_id, "miniapp", DB_PATH, images=blobs)
    await asyncio.to_thread(_enforce_analysis_limit, analysis)

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    # The handler runs in the pipeline thread and needs this loop to enqueue.
    queue._detect_loop = loop  # type: ignore[attr-defined]

    def emit_scan_progress(message: str) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, message)
        except RuntimeError:
            pass  # The server may have shut down while the worker was running.

    async def stream():
        # Set BEFORE spawning the worker so to_thread's copied context carries
        # this queue into the pipeline thread.
        token = _log_queue_var.set(queue)
        progress_token = calorie_pipeline.scan_progress.set(emit_scan_progress)
        refund = analysis.cached is None
        try:
            worker = asyncio.create_task(asyncio.to_thread(analysis.run))
            while True:
                get_task = asyncio.create_task(queue.get())
                done, _pending = await asyncio.wait(
                    {get_task, worker}, return_when=asyncio.FIRST_COMPLETED
                )
                if get_task in done:
                    msg = get_task.result()
                    refund = refund and "kcal" not in msg
                    yield json.dumps({"type": "log", "msg": msg}) + "\n"
                else:
                    get_task.cancel()
                if worker in done:
                    # The worker thread finished; call_soon_threadsafe is FIFO and
                    # the executor's result callback is scheduled after the log
                    # puts, so any trailing lines are already queued. Drain them.
                    while not queue.empty():
                        msg = queue.get_nowait()
                        refund = refund and "kcal" not in msg
                        yield json.dumps({"type": "log", "msg": msg}) + "\n"
                    break
            est = worker.result()
            await asyncio.to_thread(_apply_preference_bias_sync, user_id, est, DB_PATH)
            result = json.dumps(
                {"type": "done", "result": _est_to_detect_result(est, analysis.cache_key)}
            ) + "\n"
            refund = refund and not est.items
        except Exception as exc:
            logger.warning("Streaming detection failed (%s)", type(exc).__name__)
            yield json.dumps(
                {"type": "error", "detail": "detection_failed"}
            ) + "\n"
            return
        finally:
            try:
                await analysis.settle(refund)
            finally:
                calorie_pipeline.scan_progress.reset(progress_token)
                _log_queue_var.reset(token)
        yield result

    return StreamingResponse(stream(), media_type="application/x-ndjson")


@model_usage.capture()
def _confirm_sync(user_id, payload, blobs, media_type):
    """Normalise the items, log the meal, and return (meal_id, today payload)."""
    key = payload.get("analysis_key")
    draft = None
    if isinstance(key, str) and key:
        draft = consumption_tracker.get_cached_draft(user_id, key, DB_PATH)
    analysed_items = draft["items"] if draft else None
    items = _normalise_items(payload["items"], user_id, analysed_items=analysed_items)
    if not items:
        raise HTTPException(status_code=400, detail="Cannot log an empty meal")
    est = calorie_pipeline.MealEstimate(items=items, notes=payload.get("notes") or "")
    meal_id = consumption_tracker.log_consumption(
        user_id, est, db_path=DB_PATH,
        image_bytes=(blobs[0] if blobs else None),
        extra_images=(blobs[1:] if len(blobs) > 1 else None),
        image_root=IMAGE_ROOT, media_type=media_type,
        local_tz_offset_hours=TZ_OFFSET, day_start_hour=DAY_START_HOUR,
        notes=payload.get("notes"),
    )
    return meal_id, _build_today(user_id)


@app.post("/api/confirm")
async def api_confirm(
    request: Request,
    user_id: int = Depends(get_user_id),
):
    """Log the confirmed draft. Macros are recomputed server-side, see
    _normalise_items for when client-supplied per100g is kept."""
    async with _upload_form(request, max_files=MAX_IMAGES, max_bytes=MAX_UPLOAD_BYTES) as form:
        data = form.get("data")
        if not isinstance(data, str):
            raise HTTPException(status_code=422, detail="missing_meal_data")
        try:
            payload = json.loads(data)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid JSON in data field") from None
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise HTTPException(status_code=422, detail="invalid_meal_items")
        if len(items) > MAX_MEAL_ITEMS:
            raise HTTPException(status_code=422, detail="too_many_meal_items")
        images = _form_images(form)
        media_type = images[0].content_type if images else None
        blobs = [data for data, _ in await _read_images(images)]
    meal_id, totals = await asyncio.to_thread(
        _confirm_sync, user_id, payload, blobs, media_type
    )
    return {"meal_id": meal_id, "totals": totals}


@app.get("/api/alternatives")
async def api_alternatives(q: str, user_id: int = Depends(get_user_id)):
    """USDA + SG candidate search for the box-tap popover and Review alt chips.
    Uses the monkeypatched usda_search binding so SG hawker foods (which confirm
    can pin) stay in the result set."""
    if not q or len(q.strip()) < 2:
        raise HTTPException(status_code=400, detail="q must be at least 2 characters")
    rows = await asyncio.to_thread(calorie_pipeline.usda_search, q, 6, DB_PATH)
    return [
        {
            "fdc_id": r["fdcId"],
            "food": r["description"],
            "source": r.get("dataType", "usda"),
            "per100g": calorie_pipeline._nutrients_per_100g(r),
        }
        for r in rows
    ]


@app.get("/api/resolve-typed")
async def api_resolve_typed(q: str, user_id: int = Depends(get_user_id)):
    """What a typed food will log as, so Review shows it before confirm. Past
    the free limit that is the top local database hit, or null for no match.
    With analyses left the server resolves it at confirm."""
    def _resolve():
        if not consumption_tracker.analyses_exhausted(user_id, db_path=DB_PATH):
            return {"exhausted": False, "match": None}
        ri = _resolve_local(q, 100.0)
        return {
            "exhausted": True,
            "match": None if ri.fdc_id is None else _item_to_wire(ri),
        }

    return await asyncio.to_thread(_resolve)


# --------------------------------------------------------------------------- #
# /api/meals, /api/meal/{id}, DELETE /api/meal/{id}  (Photo Wall + Meal Detail)
# --------------------------------------------------------------------------- #

def _build_meals(user_id: int, limit: int, offset: int) -> dict:
    """One page of meal summaries, newest first. Fetch limit+1 rows to derive
    has_more without a separate COUNT. Title and item_count mirror _build_today
    exactly so the Wall reads identically to the Today list."""
    rows = consumption_tracker.recent_meals(
        user_id, limit=limit + 1, offset=offset, db_path=DB_PATH
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    meals = [
        {
            "id": r["id"],
            "title": consumption_tracker.meal_title(r["items"], r.get("notes")),
            "logged_at": r["logged_at"],
            "item_count": len(r["items"]),
            "total_kcal": r["total_kcal"],
            "image_hash": r["image_hash"],
            "local_date": r["local_date"],
        }
        for r in rows
    ]
    return {"meals": meals, "has_more": has_more}


@app.get("/api/meals")
async def api_meals(
    limit: int = 20,
    offset: int = 0,
    user_id: int = Depends(get_user_id),
):
    """Paginated meal summaries for the Photo Wall. Clamp limit so a client
    cannot request an unbounded page."""
    limit = max(1, min(limit, 50))
    offset = max(0, offset)
    return await asyncio.to_thread(_build_meals, user_id, limit, offset)


def _build_meal_detail(user_id: int, meal_id: int) -> dict | None:
    """Full meal detail for an owned meal, or None when missing/unowned (404).
    Macro values are served verbatim from the stored meal_items columns. No
    re-resolution happens on read, so the two-stage rule is untouched."""
    conn = consumption_tracker.connect(DB_PATH)
    try:
        m = conn.execute(
            "SELECT * FROM meals WHERE id=? AND user_id=?", (meal_id, user_id)
        ).fetchone()
        if m is None:
            return None
        items = conn.execute(
            "SELECT id, detected, matched_name, fdc_id, portion_g, kcal, "
            "protein_g, carb_g, fat_g, COALESCE(fiber_g, 0) fiber_g, confidence "
            "FROM meal_items WHERE meal_id=?",
            (meal_id,),
        ).fetchall()
    finally:
        conn.close()
    m = dict(m)  # convert sqlite3.Row to dict so .get() works below
    item_dicts = [dict(i) for i in items]

    # Build image_hashes from meal_images table. Fall back to the primary
    # image_hash on older meals that predate the meal_images table.
    image_hashes = consumption_tracker.get_meal_image_hashes(meal_id, db_path=DB_PATH)
    if not image_hashes and m["image_hash"]:
        image_hashes = [m["image_hash"]]

    # Use a custom title if set; fall back to the auto-derived one from items.
    custom_title = m["title"] if "title" in m.keys() else None
    derived_title = consumption_tracker.meal_title(item_dicts, m["notes"])
    return {
        "id": m["id"],
        "title": custom_title or derived_title,
        "meal_type": m.get("meal_type"),
        "notes": m.get("notes"),
        "logged_at": m["logged_at"],
        "image_hash": m["image_hash"],
        "image_path": m["image_path"],
        "image_hashes": image_hashes,
        "total_kcal": m["total_kcal"],
        "total_protein_g": m["total_protein_g"],
        "total_carb_g": m["total_carb_g"],
        "total_fat_g": m["total_fat_g"],
        "total_fiber_g": m["total_fiber_g"] or 0,
        "items": [
            {
                "id": it["id"],
                "fdc_id": it.get("fdc_id"),
                "food": it.get("matched_name") or it.get("detected"),
                "portion_g": it["portion_g"],
                "kcal": it["kcal"],
                "protein_g": it["protein_g"],
                "carb_g": it["carb_g"],
                "fat_g": it["fat_g"],
                "fiber_g": it.get("fiber_g") or 0,
                "confidence": it["confidence"],
            }
            for it in item_dicts
        ],
    }


@app.get("/api/meal/{meal_id}")
async def api_meal(meal_id: int, user_id: int = Depends(get_user_id)):
    """Full meal detail. 404 for an unknown or unowned meal."""
    detail = await asyncio.to_thread(_build_meal_detail, user_id, meal_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Not found")
    return detail


class MealItemPatch(BaseModel):
    """Edit one already-logged meal item. All fields optional.

    Two paths:
    - Food-change (fdc_id or new_food): the server resolves the new food via
      resolve_by_fdc_id / resolve_item and writes authoritative USDA macros.
      Client macro fields are ignored on this path (two-stage rule).
    - Manual override (no fdc_id/new_food): raw portion/macro values are written
      directly. This is the deliberate two-stage exception for post-log edits.

    Precedence when both food-change and manual fields are supplied: fdc_id >
    new_food > manual macros."""
    fdc_id: int | None = Field(default=None, ge=1)
    new_food: str | None = Field(default=None, min_length=1, max_length=200)
    portion_g: float | None = Field(default=None, ge=0, le=10000)
    kcal: float | None = Field(default=None, ge=0, le=20000)
    protein_g: float | None = Field(default=None, ge=0, le=2000)
    carb_g: float | None = Field(default=None, ge=0, le=2000)
    fat_g: float | None = Field(default=None, ge=0, le=2000)
    fiber_g: float | None = Field(default=None, ge=0, le=500)


class AddMealItemBody(BaseModel):
    """Add a food item to an already-logged meal.

    Priority: fdc_id > new_food > manual (name + macros).
    For fdc_id and new_food the server resolves USDA macros (two-stage rule).
    For manual, the client supplies macros directly ('use as typed' path)."""
    fdc_id: int | None = Field(default=None, ge=1)
    new_food: str | None = Field(default=None, min_length=1, max_length=200)
    portion_g: float = Field(ge=1, le=10000)
    # Manual-entry fallback.
    name: str | None = Field(default=None, min_length=1, max_length=200)
    kcal: float | None = Field(default=None, ge=0, le=20000)
    protein_g_manual: float | None = Field(default=None, alias="protein_g",
                                            ge=0, le=2000)
    carb_g_manual: float | None = Field(default=None, alias="carb_g",
                                         ge=0, le=2000)
    fat_g_manual: float | None = Field(default=None, alias="fat_g",
                                        ge=0, le=2000)
    fiber_g_manual: float | None = Field(default=None, alias="fiber_g",
                                          ge=0, le=500)

    model_config = {"populate_by_name": True}


class MealMetaPatch(BaseModel):
    """Edit a meal's metadata: title, meal_type, notes, or logged_at.
    Only supplied fields are written."""
    title: str | None = Field(default=None, max_length=200)
    meal_type: str | None = Field(default=None, max_length=50)
    notes: str | None = Field(default=None, max_length=2000)
    logged_at: str | None = None  # ISO8601 UTC string


class MealSplitBody(BaseModel):
    """In-place portion split. Either fraction (uniform) or shares (per-item)."""
    fraction: float | None = Field(default=None, gt=0, le=1)
    shares: list[float] | None = None


class MealSplitIntoBody(BaseModel):
    """Split into separate meal records. shares[i] is the fraction each new
    record gets. Must have >= 2 entries summing to roughly 1."""
    shares: list[float] = Field(min_length=2)


@app.patch("/api/meal/{meal_id}/item/{item_id}")
async def api_patch_meal_item(
    meal_id: int,
    item_id: int,
    body: MealItemPatch,
    user_id: int = Depends(get_user_id),
):
    """Edit one item of an owned meal, then return the refreshed MealDetail with
    re-summed totals. 404 for an unknown/unowned meal or an item that does not
    belong to it; 400 when the body carries no fields to update.

    When fdc_id or new_food is supplied the server resolves the new food via
    resolve_by_fdc_id/resolve_item (two-stage rule). Client macro values are
    ignored on that path. Without fdc_id/new_food the raw manual-override path
    (existing behaviour) is used."""
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update")

    @model_usage.capture()
    def _patch():
        if consumption_tracker.meal_owner(meal_id, db_path=DB_PATH) != user_id:
            return None
        conn = consumption_tracker.connect(DB_PATH)
        try:
            row = conn.execute(
                "SELECT meal_id, portion_g FROM meal_items WHERE id=?", (item_id,)
            ).fetchone()
        finally:
            conn.close()
        if row is None or row["meal_id"] != meal_id:
            return None

        # Food-change path: resolve server-side, ignore client macros.
        fdc_id = fields.pop("fdc_id", None)
        new_food = fields.pop("new_food", None)
        if fdc_id is not None or new_food is not None:
            portion = fields.get("portion_g") or row["portion_g"] or 100.0
            if fdc_id is not None:
                ri = calorie_pipeline.resolve_by_fdc_id(fdc_id, portion, DB_PATH)
            else:
                ri = _resolve_typed(user_id, new_food, portion)
                if ri.source in ("usda", "api"):
                    ri.confidence = 1.0
            consumption_tracker.change_meal_item_food(
                item_id,
                matched_name=ri.matched_name,
                fdc_id=ri.fdc_id,
                portion_g=ri.portion_g,
                kcal=ri.kcal,
                protein_g=ri.protein_g,
                carb_g=ri.carb_g,
                fat_g=ri.fat_g,
                fiber_g=ri.fiber_g,
                confidence=1.0,
                db_path=DB_PATH,
            )
        else:
            # Manual override path: write what the client sent directly.
            consumption_tracker.update_meal_item(item_id, **fields, db_path=DB_PATH)

        return _build_meal_detail(user_id, meal_id)

    detail = await asyncio.to_thread(_patch)
    if detail is None:
        raise HTTPException(status_code=404, detail="Not found")
    return detail


@app.delete("/api/meal/{meal_id}")
async def api_delete_meal(meal_id: int, user_id: int = Depends(get_user_id)):
    """Delete an owned meal (cascades meal_items). The photo is kept on disk
    (remove_image=False) since other meals may reference the same hash. 404
    for an unknown or unowned meal."""
    def _del():
        if consumption_tracker.meal_owner(meal_id, db_path=DB_PATH) != user_id:
            return False
        return consumption_tracker.delete_meal(
            meal_id, db_path=DB_PATH, image_root=IMAGE_ROOT, remove_image=False
        )
    ok = await asyncio.to_thread(_del)
    if not ok:
        raise HTTPException(status_code=404, detail="Not found")
    return {"deleted": True}


@app.delete("/api/meal/{meal_id}/item/{item_id}")
async def api_delete_meal_item(
    meal_id: int,
    item_id: int,
    user_id: int = Depends(get_user_id),
):
    """Delete one item from an owned meal. If it was the last item the meal
    itself is auto-deleted and {deleted_meal: true} is returned so the client
    can navigate away. 404 for an unknown/unowned meal or an item not in it."""
    def _delete():
        if consumption_tracker.meal_owner(meal_id, db_path=DB_PATH) != user_id:
            return "unowned"
        conn = consumption_tracker.connect(DB_PATH)
        try:
            row = conn.execute(
                "SELECT meal_id FROM meal_items WHERE id=?", (item_id,)
            ).fetchone()
        finally:
            conn.close()
        if row is None or row["meal_id"] != meal_id:
            return "not_found"
        result = consumption_tracker.delete_meal_item(item_id, db_path=DB_PATH)
        if result == "meal_deleted":
            return {"deleted_meal": True}
        return _build_meal_detail(user_id, meal_id)

    outcome = await asyncio.to_thread(_delete)
    if outcome in ("unowned", "not_found"):
        raise HTTPException(status_code=404, detail="Not found")
    return outcome


@app.post("/api/meal/{meal_id}/item")
async def api_add_meal_item(
    meal_id: int,
    body: AddMealItemBody,
    user_id: int = Depends(get_user_id),
):
    """Add a food item to an already-logged meal. Priority: fdc_id > new_food >
    manual macros. For fdc_id and new_food the server resolves USDA macros
    (two-stage rule). 404 for an unknown/unowned meal."""
    @model_usage.capture()
    def _add():
        if consumption_tracker.meal_owner(meal_id, db_path=DB_PATH) != user_id:
            return None
        if body.fdc_id is not None:
            ri = calorie_pipeline.resolve_by_fdc_id(
                body.fdc_id, body.portion_g, DB_PATH
            )
        elif body.new_food is not None:
            ri = _resolve_typed(user_id, body.new_food, body.portion_g)
            if ri.source in ("usda", "api"):
                ri.confidence = 1.0
        else:
            # Manual 'use as typed' path: client supplies macros.
            ri = calorie_pipeline.ResolvedItem(
                detected=body.name or "unknown",
                portion_g=body.portion_g,
                confidence=1.0,
                matched_name=body.name,
                fdc_id=None,
                kcal=body.kcal or 0.0,
                protein_g=body.protein_g_manual or 0.0,
                carb_g=body.carb_g_manual or 0.0,
                fat_g=body.fat_g_manual or 0.0,
                fiber_g=body.fiber_g_manual or 0.0,
                matched=False,
                source="manual",
            )
        consumption_tracker.add_meal_item(
            meal_id,
            detected=ri.detected,
            matched_name=ri.matched_name,
            fdc_id=ri.fdc_id,
            portion_g=ri.portion_g,
            kcal=ri.kcal,
            protein_g=ri.protein_g,
            carb_g=ri.carb_g,
            fat_g=ri.fat_g,
            fiber_g=ri.fiber_g,
            confidence=ri.confidence,
            db_path=DB_PATH,
        )
        return _build_meal_detail(user_id, meal_id)

    detail = await asyncio.to_thread(_add)
    if detail is None:
        raise HTTPException(status_code=404, detail="Not found")
    return detail


@app.patch("/api/meal/{meal_id}")
async def api_patch_meal(
    meal_id: int,
    body: MealMetaPatch,
    user_id: int = Depends(get_user_id),
):
    """Edit a meal's metadata (title, meal_type, notes, logged_at). Only the
    supplied fields are changed. Returns the refreshed MealDetail. 400 when
    no fields are provided; 404 for an unknown/unowned meal."""
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update")

    def _patch():
        if consumption_tracker.meal_owner(meal_id, db_path=DB_PATH) != user_id:
            return None
        ok = consumption_tracker.update_meal_meta(
            meal_id,
            local_tz_offset_hours=TZ_OFFSET,
            day_start_hour=DAY_START_HOUR,
            db_path=DB_PATH,
            **fields,
        )
        if not ok:
            return None
        return _build_meal_detail(user_id, meal_id)

    detail = await asyncio.to_thread(_patch)
    if detail is None:
        raise HTTPException(status_code=404, detail="Not found")
    return detail


@app.post("/api/meal/{meal_id}/split")
async def api_split_meal(
    meal_id: int,
    body: MealSplitBody,
    user_id: int = Depends(get_user_id),
):
    """Rescale a meal in place by a fraction (uniform) or per-item shares.
    Returns the refreshed MealDetail with scaled totals. 400 when neither
    fraction nor shares is supplied; 404 for an unknown/unowned meal."""
    if body.fraction is None and body.shares is None:
        raise HTTPException(status_code=400, detail="fraction or shares required")

    def _split():
        if consumption_tracker.meal_owner(meal_id, db_path=DB_PATH) != user_id:
            return None
        ok = consumption_tracker.split_meal_scale(
            meal_id,
            fraction=body.fraction,
            shares=body.shares,
            db_path=DB_PATH,
        )
        if not ok:
            return None
        return _build_meal_detail(user_id, meal_id)

    detail = await asyncio.to_thread(_split)
    if detail is None:
        raise HTTPException(status_code=404, detail="Not found")
    return detail


@app.post("/api/meal/{meal_id}/split-into")
async def api_split_meal_into(
    meal_id: int,
    body: MealSplitIntoBody,
    user_id: int = Depends(get_user_id),
):
    """Split a meal into N separate meal records, each a fraction of the original.
    The original meal is rescaled to shares[0]; N-1 new meals are created. All
    share the same image. Returns {meal_ids: [original, new, ...]}. 404 for an
    unknown/unowned meal."""
    def _split():
        if consumption_tracker.meal_owner(meal_id, db_path=DB_PATH) != user_id:
            return None
        try:
            ids = consumption_tracker.split_meal_into(
                meal_id,
                shares=body.shares,
                local_tz_offset_hours=TZ_OFFSET,
                day_start_hour=DAY_START_HOUR,
                db_path=DB_PATH,
            )
        except ValueError:
            return None
        return {"meal_ids": ids}

    result = await asyncio.to_thread(_split)
    if result is None:
        raise HTTPException(status_code=404, detail="Not found")
    return result


@app.post("/api/meal/{meal_id}/relog")
async def api_relog_meal(
    meal_id: int,
    user_id: int = Depends(get_user_id),
):
    """Re-log a meal today by copying its items into a new meal record. The
    image hash is linked but bytes are not re-stored. Returns {meal_id, totals}
    matching the /api/confirm shape. 404 for an unknown/unowned meal."""
    def _relog():
        if consumption_tracker.meal_owner(meal_id, db_path=DB_PATH) != user_id:
            return None
        try:
            new_id = consumption_tracker.relog_meal(
                meal_id,
                local_tz_offset_hours=TZ_OFFSET,
                day_start_hour=DAY_START_HOUR,
                db_path=DB_PATH,
            )
        except ValueError:
            return None
        return {"meal_id": new_id, "totals": _build_today(user_id)}

    result = await asyncio.to_thread(_relog)
    if result is None:
        raise HTTPException(status_code=404, detail="Not found")
    return result
    return {"deleted": True}


# --------------------------------------------------------------------------- #
# /api/history  (Trends: 7-day gap-fill, streak, weekly aggregates)
# --------------------------------------------------------------------------- #

def _build_history(user_id: int) -> dict:
    """Assemble the weekly Trends payload. Pure read over stored daily totals:
    a 7-day series gap-filled to zero on empty days, a streak count unbounded
    by the chart window, aggregates, and week-over-week delta indicators.
    No write, no macro recomputation, so the two-stage rule is untouched."""
    now = datetime.now(timezone.utc)
    # Current week: k=6..0 (oldest first, today last).
    dates = [
        consumption_tracker._local_date(now - timedelta(days=k), TZ_OFFSET, DAY_START_HOUR)
        for k in range(6, -1, -1)
    ]
    # Previous week: k=13..7 (oldest first, 7 days ago last).
    prev_dates = [
        consumption_tracker._local_date(now - timedelta(days=k), TZ_OFFSET, DAY_START_HOUR)
        for k in range(13, 6, -1)
    ]

    rows = {
        r["local_date"]: r
        for r in consumption_tracker.range_daily(
            user_id, dates[0], dates[-1], db_path=DB_PATH
        )
    }
    prev_rows = {
        r["local_date"]: r
        for r in consumption_tracker.range_daily(
            user_id, prev_dates[0], prev_dates[-1], db_path=DB_PATH
        )
    }

    days = []
    for d in dates:
        r = rows.get(d)
        days.append({
            "date": d,
            "kcal": r["kcal"] if r else 0,
            "protein_g": r["protein_g"] if r else 0,
            "carb_g": r["carb_g"] if r else 0,
            "fat_g": r["fat_g"] if r else 0,
            "meals": r["meals"] if r else 0,
        })
    prev_days = []
    for d in prev_dates:
        r = prev_rows.get(d)
        prev_days.append({
            "kcal": r["kcal"] if r else 0,
            "meals": r["meals"] if r else 0,
        })

    goals_dict = consumption_tracker.get_goals(user_id, db_path=DB_PATH)
    goal = goals_dict["kcal"]
    protein_goal = round(goals_dict["protein_g"])

    days_within_goal = sum(1 for x in days if 0.9 * goal <= x["kcal"] <= 1.1 * goal)
    prev_days_within_goal = sum(1 for x in prev_days if 0.9 * goal <= x["kcal"] <= 1.1 * goal)
    active_days = sum(1 for x in days if x["meals"] > 0)
    total_meals = sum(x["meals"] for x in days)
    avg_kcal = round(sum(x["kcal"] for x in days) / 7)
    avg_protein = round(sum(x["protein_g"] for x in days) / 7)

    # Week-over-week kcal delta. None when the previous week has no data (avoids
    # a divide-by-zero and "0% change" that would be meaningless).
    prev_avg_kcal = round(sum(x["kcal"] for x in prev_days) / 7)
    kcal_delta_pct: int | None = None
    if prev_avg_kcal > 0:
        kcal_delta_pct = round((avg_kcal - prev_avg_kcal) / prev_avg_kcal * 100)

    # Streak: distinct meal-dates, unbounded by the 7-day window so a long
    # run is not capped at a week.
    conn = consumption_tracker.connect(DB_PATH)
    try:
        meal_dates = {
            row["local_date"]
            for row in conn.execute(
                "SELECT DISTINCT local_date FROM meals WHERE user_id=?", (user_id,)
            ).fetchall()
        }
    finally:
        conn.close()
    today = consumption_tracker._local_date(now, TZ_OFFSET, DAY_START_HOUR)
    # Today counts only if it already has a meal. Otherwise an unlogged morning
    # does not zero a real streak; the run is measured ending yesterday.
    streak = 0
    cursor = now if today in meal_dates else now - timedelta(days=1)
    while True:
        d = consumption_tracker._local_date(cursor, TZ_OFFSET, DAY_START_HOUR)
        if d in meal_dates:
            streak += 1
            cursor -= timedelta(days=1)
        else:
            break

    return {
        "days": days,
        "streak": streak,
        "avg_kcal": avg_kcal,
        "avg_protein": avg_protein,
        "days_within_goal": days_within_goal,
        "total_meals": total_meals,
        # Delta indicators for the Trends stat cards.
        "kcal_delta_pct": kcal_delta_pct,
        "protein_goal": protein_goal,
        "active_days": active_days,
        "prev_days_within_goal": prev_days_within_goal,
    }


@app.get("/api/history")
async def api_history(range: str = "week", user_id: int = Depends(get_user_id)):
    """Weekly trends. Only "week" is supported in Phase 3; other values are
    ignored and the week is computed regardless."""
    return await asyncio.to_thread(_build_history, user_id)


# --------------------------------------------------------------------------- #
# /api/detect-text  (text-only estimation; mirrors /api/detect shape exactly)
# --------------------------------------------------------------------------- #

class DetectTextBody(BaseModel):
    """Request body for POST /api/detect-text."""
    text: str = Field(min_length=1)


@app.post("/api/detect-text")
async def api_detect_text(
    body: DetectTextBody,
    user_id: int = Depends(get_user_id),
):
    """Text-only estimation path. Calls estimate_from_text (which runs the
    match model to parse the description) and returns the same wire shape as
    /api/detect. The caller must confirm via /api/confirm to log a meal.

    Blocking pipeline work is wrapped in asyncio.to_thread so the event loop
    stays free for bot polling and other requests."""
    return await _detect(Analysis(user_id, "miniapp", DB_PATH, text=body.text))


# --------------------------------------------------------------------------- #
# /api/goals
# --------------------------------------------------------------------------- #

class GoalsReferencePatch(BaseModel):
    bmr_kcal: int = Field(gt=0, le=6000)
    tdee_kcal: int = Field(gt=0, le=10000)
    current_weight_kg: float = Field(ge=25, le=500)
    target_weight_kg: float | None = Field(ge=25, le=500, default=None)


class GoalsPatch(BaseModel):
    """Daily targets with optional fiber and reference updates."""
    kcal: int = Field(ge=800, le=6000)
    protein_g: int = Field(ge=0, le=600)
    carb_g: int = Field(ge=0, le=600)
    fat_g: int = Field(ge=0, le=600)
    fiber_g: int | None = Field(ge=0, le=150, default=None)
    reference: GoalsReferencePatch | None = None


@app.get("/api/goals")
async def api_goals(user_id: int = Depends(get_user_id)):
    """Return the full goals dict (kcal/protein_g/carb_g/fat_g/fiber_g/reference/
    is_default). is_default is True when the user has no stored row."""
    return await asyncio.to_thread(
        consumption_tracker.get_goals, user_id, db_path=DB_PATH
    )


@app.patch("/api/goals")
async def api_patch_goals(
    body: GoalsPatch,
    user_id: int = Depends(get_user_id),
):
    """Save daily targets. Omit fiber to keep its target or reference to reuse estimates."""
    return await asyncio.to_thread(
        consumption_tracker.set_goals, user_id, db_path=DB_PATH,
        **body.model_dump(exclude_none=True),
    )


@app.get("/api/onboarding")
async def api_onboarding(user_id: int = Depends(get_user_id)):
    return {
        "pending": await asyncio.to_thread(consumption_tracker.onboarding_pending, user_id, DB_PATH),
        "free_analysis_limit": consumption_tracker.free_analysis_limit(),
    }


@app.post("/api/onboarding/complete")
async def api_complete_onboarding(user_id: int = Depends(get_user_id)):
    await asyncio.to_thread(consumption_tracker.complete_onboarding, user_id, DB_PATH)
    return {"pending": False}


# --------------------------------------------------------------------------- #
# /api/saved-meals  (saved standard meals)
# --------------------------------------------------------------------------- #

class SavedMealBody(BaseModel):
    """Request body for POST /api/saved-meals (create or edit)."""
    name: str = Field(min_length=1, max_length=100)
    items: list[dict] = Field(max_length=MAX_MEAL_ITEMS)
    id: int | None = None   # set for edit, omit for create


def _build_saved_meals(user_id: int) -> dict:
    rows = consumption_tracker.list_saved_meals(user_id, db_path=DB_PATH)
    return {
        "saved": [
            {
                "id": r["id"],
                "name": r["name"],
                "item_count": len(r["items"]),
                "items": [
                    {
                        "name": it["name"],
                        "fdc_id": it["fdc_id"],
                        "portion_g": it["portion_g"],
                        "per100g": {
                            "kcal": it["per100g_kcal"],
                            "protein_g": it["per100g_protein_g"],
                            "carb_g": it["per100g_carb_g"],
                            "fat_g": it["per100g_fat_g"],
                            "fiber_g": it.get("per100g_fiber_g") or 0,
                        },
                        "macro_override": bool(it["macro_override"]),
                        "source": it["source"],
                    }
                    for it in r["items"]
                ],
                "totals": {
                    "kcal": r["total_kcal"],
                    "protein_g": r["total_protein_g"],
                    "carb_g": r["total_carb_g"],
                    "fat_g": r["total_fat_g"],
                    "fiber_g": r.get("total_fiber_g") or 0,
                },
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
    }


@app.get("/api/saved-meals")
async def api_saved_meals(user_id: int = Depends(get_user_id)):
    """List all saved meals for the user."""
    return await asyncio.to_thread(_build_saved_meals, user_id)


@model_usage.capture()
def _save_meal_sync(user_id: int, body: SavedMealBody) -> dict:
    """Normalise items server-side, persist the saved meal, return the saved meal."""
    if body.id is not None and consumption_tracker.get_saved_meal(body.id, user_id, DB_PATH) is None:
        raise HTTPException(status_code=404, detail="Not found")
    # Normalise each item the same way confirm does.
    normalised = _normalise_items(body.items, user_id)
    # Map normalised ResolvedItems back to the per100g dicts for storage.
    item_dicts = []
    for orig, resolved in zip(body.items, normalised):
        p100 = calorie_pipeline._per100_from_item(resolved)
        item_dicts.append({
            "name": resolved.matched_name or resolved.detected,
            "fdc_id": resolved.fdc_id,
            "portion_g": resolved.portion_g,
            "per100g": p100,
            "macro_override": resolved.source == "manual",
            "source": resolved.source,
        })
    meal_id = consumption_tracker.save_saved_meal(
        user_id, body.name, item_dicts,
        saved_meal_id=body.id,
        db_path=DB_PATH,
    )
    row = consumption_tracker.get_saved_meal(meal_id, user_id, db_path=DB_PATH)
    return {
        "id": row["id"],
        "name": row["name"],
        "item_count": len(row["items"]),
        "items": [
            {
                "name": it["name"],
                "fdc_id": it["fdc_id"],
                "portion_g": it["portion_g"],
                "per100g": {
                    "kcal": it["per100g_kcal"],
                    "protein_g": it["per100g_protein_g"],
                    "carb_g": it["per100g_carb_g"],
                    "fat_g": it["per100g_fat_g"],
                    "fiber_g": it.get("per100g_fiber_g") or 0,
                },
                "macro_override": bool(it["macro_override"]),
                "source": it["source"],
            }
            for it in row["items"]
        ],
        "totals": {
            "kcal": row["total_kcal"],
            "protein_g": row["total_protein_g"],
            "carb_g": row["total_carb_g"],
            "fat_g": row["total_fat_g"],
            "fiber_g": row.get("total_fiber_g") or 0,
        },
        "updated_at": row["updated_at"],
    }


@app.post("/api/saved-meals")
async def api_save_meal(body: SavedMealBody, user_id: int = Depends(get_user_id)):
    """Create or update a saved meal. Set body.id to edit an existing one."""
    try:
        return await asyncio.to_thread(_save_meal_sync, user_id, body)
    except ValueError:
        raise HTTPException(status_code=404, detail="not_found") from None


@app.delete("/api/saved-meals/{saved_meal_id}")
async def api_delete_saved_meal(
    saved_meal_id: int,
    user_id: int = Depends(get_user_id),
):
    """Delete an owned saved meal (cascades items). 404 if not found or unowned."""
    ok = await asyncio.to_thread(
        consumption_tracker.delete_saved_meal, saved_meal_id, user_id, db_path=DB_PATH
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Not found")
    return {"deleted": True}


@model_usage.capture()
def _log_saved_meal_sync(user_id: int, saved_meal_id: int):
    """Build a MealEstimate from the saved meal's stored rows and log it."""
    row = consumption_tracker.get_saved_meal(saved_meal_id, user_id, db_path=DB_PATH)
    if row is None:
        return None
    if not row["items"]:
        raise HTTPException(status_code=400, detail="Cannot log an empty meal")
    items = []
    for it in row["items"]:
        portion = it["portion_g"] or 100
        p100 = {
            "kcal": it["per100g_kcal"] or 0,
            "protein_g": it["per100g_protein_g"] or 0,
            "carb_g": it["per100g_carb_g"] or 0,
            "fat_g": it["per100g_fat_g"] or 0,
            "fiber_g": it.get("per100g_fiber_g") or 0,
        }
        if it["macro_override"] or (
            it["fdc_id"] is None
            and consumption_tracker.analyses_exhausted(user_id, db_path=DB_PATH)
        ):
            resolved = calorie_pipeline.ResolvedItem(
                detected=it["name"] or "",
                matched_name=it["name"],
                fdc_id=it["fdc_id"],
                portion_g=portion,
                kcal=round(p100["kcal"] * portion / 100, 1),
                protein_g=round(p100["protein_g"] * portion / 100, 1),
                carb_g=round(p100["carb_g"] * portion / 100, 1),
                fat_g=round(p100["fat_g"] * portion / 100, 1),
                fiber_g=round(p100["fiber_g"] * portion / 100, 1),
                confidence=1.0,
                matched=True,
                source="manual",
            )
        else:
            fid = it["fdc_id"]
            if fid is not None:
                resolved = calorie_pipeline.resolve_by_fdc_id(int(fid), portion, DB_PATH)
                resolved.detected = it["name"] or resolved.detected
            else:
                resolved = _resolve_typed(user_id, it["name"] or "", portion)
        items.append(resolved)
    est = calorie_pipeline.MealEstimate(items=items, notes=f"Saved: {row['name']}")
    meal_id = consumption_tracker.log_consumption(
        user_id, est, db_path=DB_PATH,
        image_root=IMAGE_ROOT,
        local_tz_offset_hours=TZ_OFFSET,
        day_start_hour=DAY_START_HOUR,
    )
    return meal_id, _build_today(user_id)


@app.post("/api/saved-meals/{saved_meal_id}/log")
async def api_log_saved_meal(
    saved_meal_id: int,
    user_id: int = Depends(get_user_id),
):
    """Quick-log a saved meal. No image; source becomes 'text' automatically.
    Returns the same shape as /api/confirm."""
    result = await asyncio.to_thread(_log_saved_meal_sync, user_id, saved_meal_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Not found")
    meal_id, totals = result
    return {"meal_id": meal_id, "totals": totals}


@app.get("/api/frequent-foods")
async def api_frequent_foods(user_id: int = Depends(get_user_id)):
    """Return the user's top 10 most-confirmed foods, enriched with per-100g macros.
    Useful for 'Your usuals' quick-add chips in the review screen."""
    def _fetch():
        rows = consumption_tracker.top_foods(user_id, limit=10, db_path=DB_PATH)
        result = []
        for r in rows:
            fdc_id = r["fdc_id"]
            source = "sg_local" if fdc_id >= 9_000_001 else "usda"
            try:
                ri = calorie_pipeline.resolve_by_fdc_id(fdc_id, 100.0, DB_PATH)
                per100g = {
                    "kcal": round(ri.kcal, 1),
                    "protein_g": round(ri.protein_g, 1),
                    "carb_g": round(ri.carb_g, 1),
                    "fat_g": round(ri.fat_g, 1),
                    "fiber_g": round(ri.fiber_g, 1),
                }
            except ValueError:
                continue  # fdc_id no longer in DB, skip silently
            result.append({
                "fdc_id": fdc_id,
                "name": r["matched_name"] or str(fdc_id),
                "times": r["times"],
                "avg_portion_g": round(r["avg_portion_g"], 1),
                "source": source,
                "per100g": per100g,
            })
        return result
    return await asyncio.to_thread(_fetch)


# --------------------------------------------------------------------------- #
# Admin: one-time migration endpoint to seed meal images onto the volume.
# Protected by ADMIN_TOKEN env var. Disabled (403) if token is not set.
# --------------------------------------------------------------------------- #

@app.post("/admin/seed-images")
async def admin_seed_images(
    request: Request,
):
    """Upload one meal image to the volume at the exact relative path stored in the DB.

    rel_path must match YYYY/MM/<sha256>.<ext>. Returns 403 if ADMIN_TOKEN is
    unset or wrong. Use the local upload script to batch all images at once."""
    token = request.headers.get("authorization", "")
    if not _ADMIN_TOKEN or not hmac.compare_digest(
        token.encode(), f"Bearer {_ADMIN_TOKEN}".encode()
    ):
        raise HTTPException(status_code=403, detail="forbidden")
    async with _upload_form(request, max_files=1, max_bytes=MAX_IMAGE_BYTES) as form:
        image, rel_path = form.get("image"), form.get("rel_path")
        if not isinstance(rel_path, str) or not _REL_PATH_RE.fullmatch(rel_path):
            raise HTTPException(status_code=422, detail="invalid_image_path")
        if not isinstance(image, UploadFile):
            raise HTTPException(status_code=422, detail="missing_image")
        [(data, _)] = await _read_images([image])
    abs_path = os.path.join(IMAGE_ROOT, rel_path)
    await asyncio.to_thread(os.makedirs, os.path.dirname(abs_path), exist_ok=True)
    def _write():
        with open(abs_path, "wb") as fh:
            fh.write(data)
    await asyncio.to_thread(_write)
    return {"stored": rel_path, "size": len(data)}


# --------------------------------------------------------------------------- #
# Static frontend (mounted only when the webapp build exists)
# --------------------------------------------------------------------------- #

if STATIC_DIR.exists():
    # Serve hashed JS/CSS assets from the Vite build.
    app.mount(
        "/assets",
        StaticFiles(directory=str(STATIC_DIR / "assets")),
        name="assets",
    )

    @app.get("/", include_in_schema=False)
    @app.get("/app", include_in_schema=False)
    async def spa_root():
        # The HTML shell is the only un-hashed file (Vite fingerprints JS/CSS),
        # so it must never be cached. Telegram's in-app webview otherwise keeps
        # serving a stale index.html that points at old asset hashes, which is
        # why shipped webapp changes fail to appear after a deploy.
        return FileResponse(
            str(STATIC_DIR / "index.html"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
