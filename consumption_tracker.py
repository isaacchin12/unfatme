"""
Long-term food consumption tracker with image storage.

Two concerns, cleanly separated:

1. IMAGE STORE (on disk, not in the DB)
   Meal photos are content-addressed: the file is saved under
   <image_root>/<YYYY>/<MM>/<sha256>.<ext>. Hashing means the same photo logged
   twice is stored once. The DB row holds the relative path + hash, never the
   bytes. This keeps SQLite small and makes the image folder portable (e.g. mount
   a persistent volume or sync the directory across hosts). Storing large blobs in SQLite bloats the
   file and slows every query; the filesystem is the right place for binaries.

2. CONSUMPTION LOG (SQLite, long-term)
   meals          - one row per logged meal (totals, timestamp, image ref, notes)
   meal_items     - one row per food in a meal (resolved macros, fdc_id, portion)
   Plus query helpers for daily totals, date-range history, and per-food trends.

The bot and Mini App write meals and their photos here after confirmation.
See README.md for draft caching and audit retention before confirmation.

Design choice: meals are denormalised with their own totals column so daily/
range queries are a single SUM with no joins, while meal_items preserves the
itemised breakdown for drill-down and per-food history.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone, date, timedelta
from pathlib import Path
from typing import Any, Iterable

import model_usage

# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS meals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    logged_at TEXT NOT NULL,          -- ISO8601 UTC
    local_date TEXT NOT NULL,         -- YYYY-MM-DD in user's tz, for daily rollups
    meal_type TEXT,                   -- breakfast/lunch/dinner/snack (optional)
    total_kcal REAL, total_protein_g REAL,
    total_carb_g REAL, total_fat_g REAL, total_fiber_g REAL,
    image_hash TEXT,                  -- sha256 of photo, NULL if text-logged
    image_path TEXT,                  -- relative path under image_root
    source TEXT,                      -- 'photo' | 'text'
    notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_meals_user_date ON meals(user_id, local_date);

CREATE TABLE IF NOT EXISTS meal_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meal_id INTEGER NOT NULL,
    detected TEXT,
    matched_name TEXT,
    fdc_id INTEGER,
    portion_g REAL,
    kcal REAL, protein_g REAL, carb_g REAL, fat_g REAL, fiber_g REAL,
    confidence REAL,
    FOREIGN KEY (meal_id) REFERENCES meals(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_items_meal ON meal_items(meal_id);
CREATE INDEX IF NOT EXISTS idx_items_fdc ON meal_items(fdc_id);

CREATE TABLE IF NOT EXISTS user_goals (
    user_id   INTEGER PRIMARY KEY,
    kcal_goal      REAL,
    protein_goal   REAL,
    carb_goal      REAL,
    fat_goal       REAL,
    fiber_goal     REAL,
    reference_json TEXT,   -- reference figures + adjustment rule as JSON
    updated_at     TEXT
);

CREATE TABLE IF NOT EXISTS saved_meals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    name            TEXT NOT NULL,
    total_kcal      REAL,
    total_protein_g REAL,
    total_carb_g    REAL,
    total_fat_g     REAL,
    total_fiber_g   REAL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_saved_user ON saved_meals(user_id);

CREATE TABLE IF NOT EXISTS saved_meal_items (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    saved_meal_id     INTEGER NOT NULL,
    name              TEXT,
    fdc_id            INTEGER,
    portion_g         REAL,
    per100g_kcal      REAL,
    per100g_protein_g REAL,
    per100g_carb_g    REAL,
    per100g_fat_g     REAL,
    per100g_fiber_g   REAL,
    macro_override    INTEGER DEFAULT 0,
    source            TEXT,
    FOREIGN KEY (saved_meal_id) REFERENCES saved_meals(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_saved_items ON saved_meal_items(saved_meal_id);

CREATE TABLE IF NOT EXISTS meal_images (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    meal_id     INTEGER NOT NULL,
    image_hash  TEXT NOT NULL,
    image_path  TEXT NOT NULL,
    position    INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (meal_id) REFERENCES meals(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_meal_images_meal ON meal_images(meal_id);

CREATE TABLE IF NOT EXISTS user_usage (
    user_id          INTEGER PRIMARY KEY,
    analyses_used    INTEGER NOT NULL DEFAULT 0,
    first_seen_at    TEXT NOT NULL,
    limit_hit_at     TEXT,
    blocked_attempts INTEGER NOT NULL DEFAULT 0,
    onboarding_pending INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS analysis_cache (
    user_id INTEGER NOT NULL,
    image_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (user_id, image_hash)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('bot', 'miniapp')),
    action TEXT NOT NULL,
    meal_id INTEGER,
    image_hash TEXT,
    model TEXT,
    cost REAL
);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_replace BEFORE INSERT ON audit_log
WHEN EXISTS (SELECT 1 FROM audit_log WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""

# --------------------------------------------------------------------------- #
# Per-user goals
# --------------------------------------------------------------------------- #

# Built-in default daily macro targets. Returned when a user has
# no stored row so the bot works from day one without setup.
DEFAULT_GOALS: dict = {
    "kcal": 2050.0,
    "protein_g": 185.0,
    "carb_g": 170.0,
    "fat_g": 70.0,
    "fiber_g": 30.0,
    "is_default": True,
}

_EXT_BY_MAGIC = {
    b"\xff\xd8\xff": "jpg",
    b"\x89PNG": "png",
    b"RIFF": "webp",  # RIFF....WEBP
    b"GIF8": "gif",
}


@dataclass
class StoredImage:
    sha256: str
    rel_path: str
    abs_path: str
    deduped: bool  # True if the file already existed


# --------------------------------------------------------------------------- #
# Image store
# --------------------------------------------------------------------------- #

def _guess_ext(data: bytes, media_type: str | None) -> str:
    for magic, ext in _EXT_BY_MAGIC.items():
        if data.startswith(magic):
            return ext
    if media_type:
        if "png" in media_type:
            return "png"
        if "webp" in media_type:
            return "webp"
        if "gif" in media_type:
            return "gif"
    return "jpg"


def store_image(data: bytes, image_root: str = "meal_images",
                media_type: str | None = None,
                when: datetime | None = None) -> StoredImage:
    """Content-address a photo into <root>/<YYYY>/<MM>/<sha256>.<ext>.

    Returns a StoredImage with the hash and a path relative to image_root (store
    the relative path in the DB so the tree stays portable across hosts)."""
    when = when or datetime.now(timezone.utc)
    sha = hashlib.sha256(data).hexdigest()
    ext = _guess_ext(data, media_type)
    sub = os.path.join(f"{when:%Y}", f"{when:%m}")
    rel = os.path.join(sub, f"{sha}.{ext}")
    root = Path(image_root)
    # The month is the date of first storage, not part of the content key.
    for month in root.glob("????/??"):
        for suffix in ("jpg", "png", "webp", "gif", "jpeg"):
            existing = month / f"{sha}.{suffix}"
            if existing.is_file():
                return StoredImage(sha, str(existing.relative_to(root)), str(existing), True)
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    try:
        with tmp:
            tmp.write(data)
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return StoredImage(sha, rel, str(target), False)


def image_abs_path(rel_path: str, image_root: str = "meal_images") -> str:
    return os.path.join(image_root, rel_path)


def _cached_draft(conn: sqlite3.Connection, user_id: int, key: str) -> dict | None:
    row = conn.execute(
        "SELECT result_json FROM analysis_cache WHERE user_id=? AND image_hash=?",
        (user_id, key),
    ).fetchone()
    return json.loads(row["result_json"]) if row else None


def get_cached_draft(user_id: int, key: str, db_path: str) -> dict | None:
    conn = connect(db_path)
    try:
        return _cached_draft(conn, user_id, key)
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# DB connection
# --------------------------------------------------------------------------- #

def connect(db_path: str = "calories.db") -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    # Idempotent migrations: add columns introduced after initial schema creation.
    # SQLite does not support ADD COLUMN IF NOT EXISTS; catching OperationalError
    # is the canonical pattern. usda_food is a separate table (owned by usda_loader)
    # but shares the same DB, so its fiber column is migrated here as well.
    for _stmt in [
        "ALTER TABLE meals ADD COLUMN total_fiber_g REAL DEFAULT 0",
        "ALTER TABLE meal_items ADD COLUMN fiber_g REAL DEFAULT 0",
        "ALTER TABLE usda_food ADD COLUMN fiber_g REAL DEFAULT 0",
        "ALTER TABLE saved_meals ADD COLUMN total_fiber_g REAL DEFAULT 0",
        "ALTER TABLE saved_meal_items ADD COLUMN per100g_fiber_g REAL DEFAULT 0",
        # title: user-supplied meal name that overrides the auto-derived meal_title.
        "ALTER TABLE meals ADD COLUMN title TEXT",
        "ALTER TABLE user_usage ADD COLUMN onboarding_pending INTEGER NOT NULL DEFAULT 0",
    ]:
        try:
            conn.execute(_stmt)
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists, or table does not exist yet (usda_food)
    return conn


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #

def _local_date(
    now: datetime,
    local_tz_offset_hours: float,
    day_start_hour: int,
) -> str:
    """Return the local calendar date for `now`, given the tz offset and the
    hour of day (in local time) at which the new day starts. Meals before
    day_start_hour count toward the previous calendar date."""
    local_dt = now + timedelta(hours=local_tz_offset_hours)
    effective_dt = local_dt - timedelta(hours=day_start_hour)
    return effective_dt.strftime("%Y-%m-%d")


def log_consumption(user_id: int, result: Any, *,
                    db_path: str = "calories.db",
                    channel: str = "miniapp",
                    image_bytes: bytes | None = None,
                    extra_images: list[bytes] | None = None,
                    image_root: str = "meal_images",
                    media_type: str | None = None,
                    meal_type: str | None = None,
                    local_tz_offset_hours: float = 8.0,  # SGT default
                    day_start_hour: int = 5,
                    notes: str | None = None,
                    when: datetime | None = None) -> int:
    """Persist a confirmed MealEstimate (duck-typed: needs .items with macro
    fields and .total_* properties, .notes). Optionally store the meal photo.

    extra_images: album photos, in order. The first photo is the cover.

    local_tz_offset_hours sets the timezone for date assignment (SGT = +8).
    day_start_hour: local hour at which the new calendar day begins (default 5,
    so meals logged at 00:00-04:59 SGT still count toward the previous date).

    when: override the current time (UTC). Defaults to datetime.now(timezone.utc).
    Mainly useful in tests."""
    if not result.items:
        raise ValueError("Cannot log an empty meal")
    now = when if when is not None else datetime.now(timezone.utc)
    local_date = _local_date(now, local_tz_offset_hours, day_start_hour)

    photos = [data for data in (image_bytes, *(extra_images or [])) if data]
    conn = connect(db_path)
    stored: list[StoredImage] = []
    try:
        # Serialize writers so a rollback cannot remove another meal's photo.
        conn.execute("BEGIN IMMEDIATE")
        for data in photos:
            stored.append(store_image(data, image_root, media_type, when=now))
        img_hash = stored[0].sha256 if stored else None
        img_path = stored[0].rel_path if stored else None
        source = "photo" if stored else "text"
        cur = conn.execute(
            "INSERT INTO meals (user_id, logged_at, local_date, meal_type, "
            "total_kcal, total_protein_g, total_carb_g, total_fat_g, total_fiber_g, "
            "image_hash, image_path, source, notes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, now.isoformat(), local_date, meal_type,
             result.total_kcal, result.total_protein_g,
             result.total_carb_g, result.total_fat_g,
             getattr(result, "total_fiber_g", 0.0),
             img_hash, img_path, source, notes or getattr(result, "notes", "")),
        )
        meal_id = cur.lastrowid
        # Record all images in meal_images for the carousel (primary at 0, extras at 1+).
        for i, s in enumerate(stored):
            conn.execute(
                "INSERT OR IGNORE INTO meal_images (meal_id, image_hash, image_path, position) "
                "VALUES (?,?,?,?)",
                (meal_id, s.sha256, s.rel_path, i),
            )

        conn.executemany(
            "INSERT INTO meal_items (meal_id, detected, matched_name, fdc_id, "
            "portion_g, kcal, protein_g, carb_g, fat_g, fiber_g, confidence) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (meal_id, it.detected, it.matched_name, it.fdc_id, it.portion_g,
                 it.kcal, it.protein_g, it.carb_g, it.fat_g,
                 getattr(it, "fiber_g", 0.0), it.confidence)
                for it in result.items
            ],
        )
        append_audit(conn, user_id, channel, "meal_logged", meal_id=meal_id, image_hash=img_hash)
        conn.commit()
        return meal_id
    except Exception:
        for photo in stored:
            if not photo.deduped:
                Path(photo.abs_path).unlink(missing_ok=True)
        raise
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# History & stats
# --------------------------------------------------------------------------- #

def daily_totals(user_id: int, local_date: str | None = None,
                 db_path: str = "calories.db",
                 local_tz_offset_hours: float = 8.0,
                 day_start_hour: int = 5) -> dict[str, float]:
    """Macros for one local day. Defaults to today per the tz and day_start_hour."""
    if local_date is None:
        local_date = _local_date(
            datetime.now(timezone.utc), local_tz_offset_hours, day_start_hour
        )
    conn = connect(db_path)
    try:
        r = conn.execute(
            "SELECT COALESCE(SUM(total_kcal),0) k, COALESCE(SUM(total_protein_g),0) p, "
            "COALESCE(SUM(total_carb_g),0) c, COALESCE(SUM(total_fat_g),0) f, "
            "COALESCE(SUM(total_fiber_g),0) fib, "
            "COUNT(*) n FROM meals WHERE user_id=? AND local_date=?",
            (user_id, local_date),
        ).fetchone()
        return {"date": local_date, "kcal": r["k"], "protein_g": r["p"],
                "carb_g": r["c"], "fat_g": r["f"], "fiber_g": r["fib"], "meals": r["n"]}
    finally:
        conn.close()


def range_daily(user_id: int, start_date: str, end_date: str,
                db_path: str = "calories.db") -> list[dict]:
    """Per-day macro totals between two local dates (inclusive). One row per day
    that has data, oldest first. Good for weekly/monthly trend charts."""
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT local_date, SUM(total_kcal) kcal, SUM(total_protein_g) protein_g, "
            "SUM(total_carb_g) carb_g, SUM(total_fat_g) fat_g, "
            "SUM(total_fiber_g) fiber_g, COUNT(*) meals "
            "FROM meals WHERE user_id=? AND local_date BETWEEN ? AND ? "
            "GROUP BY local_date ORDER BY local_date",
            (user_id, start_date, end_date),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def recent_meals(user_id: int, limit: int = 10, offset: int = 0,
                 db_path: str = "calories.db") -> list[dict]:
    """Most recent meals with their items nested, for a history view.
    offset supports the Photo Wall's pagination, defaults to 0 so existing
    limit-only callers are unaffected."""
    conn = connect(db_path)
    try:
        meals = conn.execute(
            "SELECT * FROM meals WHERE user_id=? "
            "ORDER BY logged_at DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset),
        ).fetchall()
        out = []
        for m in meals:
            items = conn.execute(
                "SELECT detected, matched_name, fdc_id, portion_g, kcal, "
                "protein_g, carb_g, fat_g, COALESCE(fiber_g, 0) fiber_g, confidence "
                "FROM meal_items WHERE meal_id=?", (m["id"],),
            ).fetchall()
            d = dict(m)
            d["items"] = [dict(i) for i in items]
            out.append(d)
        return out
    finally:
        conn.close()


def meals_for_date(user_id: int, local_date: str,
                   db_path: str = "calories.db") -> list[dict]:
    """Meals for one local day, newest first, with items nested. Caller passes
    the same local_date that daily_totals() computes so list and ring agree."""
    conn = connect(db_path)
    try:
        meals = conn.execute(
            "SELECT id, logged_at, total_kcal, image_hash, notes "
            "FROM meals WHERE user_id=? AND local_date=? "
            "ORDER BY logged_at DESC",
            (user_id, local_date),
        ).fetchall()
        out = []
        for m in meals:
            items = conn.execute(
                "SELECT matched_name, detected FROM meal_items WHERE meal_id=?",
                (m["id"],),
            ).fetchall()
            d = dict(m)
            d["items"] = [dict(i) for i in items]
            out.append(d)
        return out
    finally:
        conn.close()


def meal_title(items: list[dict], notes: str | None = None) -> str:
    """First two item display names joined with ' & ', else notes, else 'Meal'.
    Display name = matched_name or detected. 'First two' = row order."""
    names = [(it.get("matched_name") or it.get("detected") or "").strip()
             for it in items]
    names = [n for n in names if n]
    if names:
        return " & ".join(names[:2])
    if notes and notes.strip():
        return notes.strip()
    return "Meal"


def food_history(user_id: int, fdc_id: int,
                 db_path: str = "calories.db") -> dict:
    """How often + how much of a specific food this user has logged. Useful for
    'you eat this a lot' insights and quick-add suggestions."""
    conn = connect(db_path)
    try:
        r = conn.execute(
            "SELECT COUNT(*) times, COALESCE(SUM(mi.kcal),0) total_kcal, "
            "COALESCE(AVG(mi.portion_g),0) avg_portion_g, MAX(m.logged_at) last_logged "
            "FROM meal_items mi JOIN meals m ON m.id=mi.meal_id "
            "WHERE m.user_id=? AND mi.fdc_id=?",
            (user_id, fdc_id),
        ).fetchone()
        return dict(r)
    finally:
        conn.close()


def user_preferred_fdc(user_id: int, detected_name: str,
                       threshold: int = 3,
                       db_path: str = "calories.db") -> tuple[int, int] | None:
    """Return (fdc_id, count) for the most-confirmed fdc_id when the user has
    logged a food with this detected name at least `threshold` times, else None.
    Case-insensitive name match via LOWER()."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT mi.fdc_id, COUNT(*) cnt "
            "FROM meal_items mi JOIN meals m ON m.id=mi.meal_id "
            "WHERE m.user_id=? AND LOWER(mi.detected)=LOWER(?) AND mi.fdc_id IS NOT NULL "
            "GROUP BY mi.fdc_id ORDER BY cnt DESC LIMIT 1",
            (user_id, detected_name),
        ).fetchone()
        if row is None or row["cnt"] < threshold:
            return None
        return (row["fdc_id"], row["cnt"])
    finally:
        conn.close()


def top_foods(user_id: int, limit: int = 10,
              db_path: str = "calories.db") -> list[dict]:
    """Most frequently logged foods for this user."""
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT mi.fdc_id, mi.matched_name, COUNT(*) times, "
            "SUM(mi.kcal) total_kcal, AVG(mi.portion_g) avg_portion_g "
            "FROM meal_items mi JOIN meals m ON m.id=mi.meal_id "
            "WHERE m.user_id=? AND mi.fdc_id IS NOT NULL "
            "GROUP BY mi.fdc_id ORDER BY times DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def image_path_for_user(user_id: int, image_hash: str,
                        db_path: str = "calories.db") -> str | None:
    """Relative image_path for a meal the user owns referencing this hash, or None.
    Checks the primary image on meals first, then extra images in meal_images.
    Ownership = the join on (user_id, image_hash). Never reconstruct a path from
    user input, return the DB-stored relative path."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT image_path FROM meals "
            "WHERE user_id=? AND image_hash=? LIMIT 1",
            (user_id, image_hash),
        ).fetchone()
        if row:
            return row["image_path"]
        # Extra images in the meal_images table (batch/album meals).
        row = conn.execute(
            "SELECT mi.image_path FROM meal_images mi "
            "JOIN meals m ON m.id = mi.meal_id "
            "WHERE m.user_id=? AND mi.image_hash=? LIMIT 1",
            (user_id, image_hash),
        ).fetchone()
        return row["image_path"] if row else None
    finally:
        conn.close()


def get_meal_image_hashes(meal_id: int, db_path: str = "calories.db") -> list[str]:
    """All image hashes for a meal, ordered by position (primary first)."""
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT image_hash FROM meal_images WHERE meal_id=? ORDER BY position",
            (meal_id,),
        ).fetchall()
        return [r["image_hash"] for r in rows]
    finally:
        conn.close()


def meal_owner(meal_id: int, db_path: str = "calories.db") -> int | None:
    """Return the user_id that owns meal_id, or None if the meal doesn't exist.
    Use this before delete_meal to enforce ownership in the bot layer."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT user_id FROM meals WHERE id=?", (meal_id,)
        ).fetchone()
        return row["user_id"] if row else None
    finally:
        conn.close()


def delete_meal(meal_id: int, db_path: str = "calories.db",
                image_root: str = "meal_images",
                remove_image: bool = False, *, channel: str = "miniapp") -> bool:
    """Delete a meal and its items. Remove the cover file on request if no
    other meal uses that path as a cover or album photo."""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT user_id, image_hash, image_path FROM meals WHERE id=?", (meal_id,)
        ).fetchone()
        if not row:
            return False
        conn.execute("DELETE FROM meals WHERE id=?", (meal_id,))
        append_audit(conn, row["user_id"], channel, "meal_deleted",
                     meal_id=meal_id, image_hash=row["image_hash"])
        conn.commit()
        if remove_image and row["image_path"]:
            # Keep the file if another cover or any album frame still uses it.
            conn.execute("BEGIN IMMEDIATE")
            other = conn.execute(
                "SELECT 1 FROM meals WHERE image_path=? UNION ALL "
                "SELECT 1 FROM meal_images WHERE image_path=? LIMIT 1",
                (row["image_path"], row["image_path"]),
            ).fetchone()
            if not other:
                Path(image_root, row["image_path"]).unlink(missing_ok=True)
            conn.commit()
        return True
    finally:
        conn.close()


def recalculate_meal_totals(meal_id: int, db_path: str = "calories.db",
                            conn: sqlite3.Connection | None = None) -> None:
    """Rewrite a meal's denormalised total_* columns to the SUM over its
    meal_items. Macros round to 1 decimal place to match how the pipeline and
    log_consumption store them.

    If conn is passed in the caller owns the transaction (no commit/close here);
    otherwise a connection is opened, committed and closed locally. This lets
    update_meal_item recompute totals inside the same transaction as the item
    update so a meal's totals never drift from its items."""
    own_conn = conn is None
    c = conn or connect(db_path)
    try:
        r = c.execute(
            "SELECT COALESCE(SUM(kcal),0) k, COALESCE(SUM(protein_g),0) p, "
            "COALESCE(SUM(carb_g),0) cb, COALESCE(SUM(fat_g),0) f, "
            "COALESCE(SUM(fiber_g),0) fib "
            "FROM meal_items WHERE meal_id=?",
            (meal_id,),
        ).fetchone()
        c.execute(
            "UPDATE meals SET total_kcal=?, total_protein_g=?, total_carb_g=?, "
            "total_fat_g=?, total_fiber_g=? WHERE id=?",
            (round(r["k"], 1), round(r["p"], 1), round(r["cb"], 1),
             round(r["f"], 1), round(r["fib"], 1), meal_id),
        )
        if own_conn:
            c.commit()
    finally:
        if own_conn:
            c.close()


def update_meal_item(item_id: int, *,
                     portion_g: float | None = None,
                     kcal: float | None = None,
                     protein_g: float | None = None,
                     carb_g: float | None = None,
                     fat_g: float | None = None,
                     fiber_g: float | None = None,
                     db_path: str = "calories.db") -> bool:
    """Edit a single already-logged meal_item, then re-sum the parent meal's
    denormalised totals in the SAME transaction.

    Two paths:
    - Portion-only (portion_g given, no explicit macro): scale all four macros by
      newPortion/oldPortion and set the new portion. If the old portion is 0 or
      NULL there is nothing to scale from, so the macros are left as-is and only
      the portion is set (no divide by zero).
    - Explicit macros: set each passed-in field directly (portion_g and/or any
      macro), leave the rest untouched. No rescale.

    This is a deliberate manual-override path for post-log corrections. It does
    NOT touch the two-stage vision/USDA estimation. Returns False if item_id is
    unknown, else True."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT meal_id, portion_g, kcal, protein_g, carb_g, fat_g, "
            "COALESCE(fiber_g, 0) fiber_g "
            "FROM meal_items WHERE id=?", (item_id,)
        ).fetchone()
        if row is None:
            return False

        explicit_macros = any(
            v is not None for v in (kcal, protein_g, carb_g, fat_g, fiber_g)
        )
        fields: dict[str, float] = {}

        if portion_g is not None and not explicit_macros:
            old = row["portion_g"]
            scale = (portion_g / old) if old not in (None, 0) else 1.0
            fields["portion_g"] = portion_g
            if scale != 1.0:
                fields["kcal"] = round((row["kcal"] or 0) * scale, 1)
                fields["protein_g"] = round((row["protein_g"] or 0) * scale, 1)
                fields["carb_g"] = round((row["carb_g"] or 0) * scale, 1)
                fields["fat_g"] = round((row["fat_g"] or 0) * scale, 1)
                fields["fiber_g"] = round((row["fiber_g"] or 0) * scale, 1)
        else:
            if portion_g is not None:
                fields["portion_g"] = portion_g
            if kcal is not None:
                fields["kcal"] = kcal
            if protein_g is not None:
                fields["protein_g"] = protein_g
            if carb_g is not None:
                fields["carb_g"] = carb_g
            if fat_g is not None:
                fields["fat_g"] = fat_g
            if fiber_g is not None:
                fields["fiber_g"] = fiber_g

        if fields:
            assignments = ", ".join(f"{col}=?" for col in fields)
            conn.execute(
                f"UPDATE meal_items SET {assignments} WHERE id=?",
                (*fields.values(), item_id),
            )
        recalculate_meal_totals(row["meal_id"], conn=conn)
        _audit_meal(conn, row["meal_id"], "meal_edited")
        conn.commit()
        return True
    finally:
        conn.close()


def _scale_item_row(conn: sqlite3.Connection, item: sqlite3.Row,
                    scale: float) -> None:
    """Rescale one meal_items row by a multiplier, rounding to 1 dp."""
    conn.execute(
        "UPDATE meal_items SET portion_g=?, kcal=?, protein_g=?, carb_g=?, "
        "fat_g=?, fiber_g=? WHERE id=?",
        (
            round((item["portion_g"] or 0) * scale, 1),
            round((item["kcal"] or 0) * scale, 1),
            round((item["protein_g"] or 0) * scale, 1),
            round((item["carb_g"] or 0) * scale, 1),
            round((item["fat_g"] or 0) * scale, 1),
            round((item["fiber_g"] or 0) * scale, 1),
            item["id"],
        ),
    )


def delete_meal_item(item_id: int, db_path: str = "calories.db") -> bool | str:
    """Delete one item from a logged meal and re-sum the parent meal totals.

    Returns:
    - "meal_deleted" when this was the last item (meal auto-deleted via cascade).
    - True when the item is deleted and the meal still has remaining items.
    - False when item_id is unknown."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT meal_id FROM meal_items WHERE id=?", (item_id,)
        ).fetchone()
        if row is None:
            return False
        meal_id = row["meal_id"]
        conn.execute("DELETE FROM meal_items WHERE id=?", (item_id,))
        remaining = conn.execute(
            "SELECT COUNT(*) c FROM meal_items WHERE meal_id=?", (meal_id,)
        ).fetchone()["c"]
        if remaining == 0:
            # Last item gone: delete the parent meal (cascade removes meal_images).
            _audit_meal(conn, meal_id, "meal_deleted")
            conn.execute("DELETE FROM meals WHERE id=?", (meal_id,))
            conn.commit()
            return "meal_deleted"
        recalculate_meal_totals(meal_id, conn=conn)
        _audit_meal(conn, meal_id, "meal_edited")
        conn.commit()
        return True
    finally:
        conn.close()


def add_meal_item(meal_id: int, *,
                  detected: str | None = None,
                  matched_name: str | None = None,
                  fdc_id: int | None = None,
                  portion_g: float,
                  kcal: float,
                  protein_g: float,
                  carb_g: float,
                  fat_g: float,
                  fiber_g: float = 0.0,
                  confidence: float = 1.0,
                  db_path: str = "calories.db") -> int:
    """Insert a new item into an existing logged meal, recalculate totals.
    Returns the new meal_items.id."""
    conn = connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO meal_items (meal_id, detected, matched_name, fdc_id, "
            "portion_g, kcal, protein_g, carb_g, fat_g, fiber_g, confidence) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (meal_id, detected, matched_name, fdc_id, portion_g,
             kcal, protein_g, carb_g, fat_g, fiber_g, confidence),
        )
        item_id = cur.lastrowid
        recalculate_meal_totals(meal_id, conn=conn)
        _audit_meal(conn, meal_id, "meal_edited")
        conn.commit()
        return item_id
    finally:
        conn.close()


def change_meal_item_food(item_id: int, *,
                          matched_name: str | None,
                          fdc_id: int | None,
                          portion_g: float,
                          kcal: float,
                          protein_g: float,
                          carb_g: float,
                          fat_g: float,
                          fiber_g: float = 0.0,
                          confidence: float = 1.0,
                          db_path: str = "calories.db") -> bool:
    """Replace a logged item's food identity (matched_name, fdc_id) and all
    macros in one operation, then re-sum the parent meal totals. The API layer
    resolves the new food server-side via resolve_by_fdc_id/resolve_item before
    calling this, so the macro values here are authoritative USDA figures.
    Returns False when item_id is unknown, else True."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT meal_id FROM meal_items WHERE id=?", (item_id,)
        ).fetchone()
        if row is None:
            return False
        meal_id = row["meal_id"]
        conn.execute(
            "UPDATE meal_items SET matched_name=?, fdc_id=?, portion_g=?, "
            "kcal=?, protein_g=?, carb_g=?, fat_g=?, fiber_g=?, confidence=? "
            "WHERE id=?",
            (matched_name, fdc_id, portion_g,
             round(kcal, 1), round(protein_g, 1), round(carb_g, 1),
             round(fat_g, 1), round(fiber_g, 1), confidence, item_id),
        )
        recalculate_meal_totals(meal_id, conn=conn)
        _audit_meal(conn, meal_id, "meal_edited")
        conn.commit()
        return True
    finally:
        conn.close()


def update_meal_meta(meal_id: int, *,
                     title: str | None = None,
                     meal_type: str | None = None,
                     notes: str | None = None,
                     logged_at: str | None = None,
                     local_tz_offset_hours: float = 8.0,
                     day_start_hour: int = 5,
                     db_path: str = "calories.db") -> bool:
    """Update a meal's metadata (title, meal_type, notes, timestamp). Only the
    passed fields are changed. On logged_at change, local_date is recomputed.
    Returns False when meal_id is unknown, else True."""
    fields: dict[str, object] = {}
    if title is not None:
        fields["title"] = title
    if meal_type is not None:
        fields["meal_type"] = meal_type
    if notes is not None:
        fields["notes"] = notes
    if logged_at is not None:
        fields["logged_at"] = logged_at
        try:
            dt = datetime.fromisoformat(logged_at.replace("Z", "+00:00"))
        except ValueError:
            dt = datetime.now(timezone.utc)
        fields["local_date"] = _local_date(dt, local_tz_offset_hours, day_start_hour)
    if not fields:
        return True  # nothing to change
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT id FROM meals WHERE id=?", (meal_id,)).fetchone()
        if row is None:
            return False
        assignments = ", ".join(f"{col}=?" for col in fields)
        conn.execute(
            f"UPDATE meals SET {assignments} WHERE id=?",
            (*fields.values(), meal_id),
        )
        _audit_meal(conn, meal_id, "meal_edited")
        conn.commit()
        return True
    finally:
        conn.close()


def split_meal_scale(meal_id: int, *,
                     fraction: float | None = None,
                     shares: list[float] | None = None,
                     db_path: str = "calories.db") -> bool:
    """Rescale a logged meal in place by a fraction or per-item share factors.

    fraction: apply the same multiplier to every item (e.g. 0.5 = half a meal).
    shares: per-item multipliers, length must equal the current item count.

    Each item's portion_g and macros are scaled by the given factor, then the
    parent meal's totals are recomputed. Returns False when meal_id is unknown or
    when shares length mismatches the item count, else True."""
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT id FROM meals WHERE id=?", (meal_id,)).fetchone()
        if row is None:
            return False
        items = conn.execute(
            "SELECT id, portion_g, kcal, protein_g, carb_g, fat_g, "
            "COALESCE(fiber_g, 0) fiber_g FROM meal_items WHERE meal_id=?",
            (meal_id,),
        ).fetchall()
        if not items:
            return True  # nothing to rescale
        if shares is not None:
            if len(shares) != len(items):
                return False
            for item, share in zip(items, shares):
                _scale_item_row(conn, item, max(0.0, share))
        elif fraction is not None:
            scale = max(0.0, fraction)
            for item in items:
                _scale_item_row(conn, item, scale)
        recalculate_meal_totals(meal_id, conn=conn)
        _audit_meal(conn, meal_id, "meal_edited")
        conn.commit()
        return True
    finally:
        conn.close()


def split_meal_into(meal_id: int, *,
                    shares: list[float],
                    local_tz_offset_hours: float = 8.0,
                    day_start_hour: int = 5,
                    db_path: str = "calories.db") -> list[int]:
    """Split one meal into N separate meal records, each a fraction of the original.

    shares: list of N >= 2 fractions (e.g. [0.5, 0.5] for equal halves).
    The original meal is rescaled to shares[0] in place. N-1 new meals are
    created for the remaining shares, all sharing the same image hashes
    (content-addressed, bytes already on disk). Returns [original_id, new_id, ...].
    Raises ValueError for unknown meal or shares list shorter than 2."""
    if len(shares) < 2:
        raise ValueError("shares must have at least 2 elements")
    conn = connect(db_path)
    try:
        meal_row = conn.execute(
            "SELECT user_id, logged_at, local_date, meal_type, source, notes, "
            "image_hash, image_path FROM meals WHERE id=?", (meal_id,)
        ).fetchone()
        if meal_row is None:
            raise ValueError(f"meal {meal_id} not found")

        # Capture original item values BEFORE any rescaling.
        items = conn.execute(
            "SELECT id, detected, matched_name, fdc_id, portion_g, kcal, "
            "protein_g, carb_g, fat_g, COALESCE(fiber_g, 0) fiber_g, confidence "
            "FROM meal_items WHERE meal_id=?", (meal_id,)
        ).fetchall()
        image_rows = conn.execute(
            "SELECT image_hash, image_path, position FROM meal_images "
            "WHERE meal_id=? ORDER BY position", (meal_id,)
        ).fetchall()

        # Rescale the original to shares[0].
        for item in items:
            _scale_item_row(conn, item, max(0.0, shares[0]))
        recalculate_meal_totals(meal_id, conn=conn)
        _audit_meal(conn, meal_id, "meal_edited")

        all_ids = [meal_id]
        for share in shares[1:]:
            scale = max(0.0, share)
            cur = conn.execute(
                "INSERT INTO meals (user_id, logged_at, local_date, meal_type, "
                "total_kcal, total_protein_g, total_carb_g, total_fat_g, total_fiber_g, "
                "image_hash, image_path, source, notes) "
                "VALUES (?,?,?,?,0,0,0,0,0,?,?,?,?)",
                (meal_row["user_id"], meal_row["logged_at"], meal_row["local_date"],
                 meal_row["meal_type"], meal_row["image_hash"], meal_row["image_path"],
                 meal_row["source"], meal_row["notes"]),
            )
            new_id = cur.lastrowid
            # Copy items, scaling from the original (pre-rescale) values.
            for item in items:
                conn.execute(
                    "INSERT INTO meal_items (meal_id, detected, matched_name, fdc_id, "
                    "portion_g, kcal, protein_g, carb_g, fat_g, fiber_g, confidence) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (new_id, item["detected"], item["matched_name"], item["fdc_id"],
                     round((item["portion_g"] or 0) * scale, 1),
                     round((item["kcal"] or 0) * scale, 1),
                     round((item["protein_g"] or 0) * scale, 1),
                     round((item["carb_g"] or 0) * scale, 1),
                     round((item["fat_g"] or 0) * scale, 1),
                     round((item["fiber_g"] or 0) * scale, 1),
                     item["confidence"]),
                )
            # Link the same images (no byte copy, content-addressed).
            for img in image_rows:
                conn.execute(
                    "INSERT OR IGNORE INTO meal_images "
                    "(meal_id, image_hash, image_path, position) VALUES (?,?,?,?)",
                    (new_id, img["image_hash"], img["image_path"], img["position"]),
                )
            recalculate_meal_totals(new_id, conn=conn)
            _audit_meal(conn, new_id, "meal_logged")
            all_ids.append(new_id)

        conn.commit()
        return all_ids
    finally:
        conn.close()


def relog_meal(meal_id: int, *,
               local_tz_offset_hours: float = 8.0,
               day_start_hour: int = 5,
               db_path: str = "calories.db") -> int:
    """Create a new meal today by copying the items from an existing meal.
    Returns the new meal_id. Images are linked by hash (no byte re-store).
    Raises ValueError when meal_id is unknown."""
    conn = connect(db_path)
    try:
        meal_row = conn.execute(
            "SELECT user_id, meal_type, source, notes, "
            "total_kcal, total_protein_g, total_carb_g, total_fat_g, "
            "COALESCE(total_fiber_g, 0) total_fiber_g, "
            "image_hash, image_path FROM meals WHERE id=?", (meal_id,)
        ).fetchone()
        if meal_row is None:
            raise ValueError(f"meal {meal_id} not found")

        items = conn.execute(
            "SELECT detected, matched_name, fdc_id, portion_g, kcal, "
            "protein_g, carb_g, fat_g, COALESCE(fiber_g, 0) fiber_g, confidence "
            "FROM meal_items WHERE meal_id=?", (meal_id,)
        ).fetchall()
        image_rows = conn.execute(
            "SELECT image_hash, image_path, position FROM meal_images "
            "WHERE meal_id=? ORDER BY position", (meal_id,)
        ).fetchall()

        now = datetime.now(timezone.utc)
        local_date = _local_date(now, local_tz_offset_hours, day_start_hour)
        cur = conn.execute(
            "INSERT INTO meals (user_id, logged_at, local_date, meal_type, "
            "total_kcal, total_protein_g, total_carb_g, total_fat_g, total_fiber_g, "
            "image_hash, image_path, source, notes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (meal_row["user_id"], now.isoformat(), local_date, meal_row["meal_type"],
             meal_row["total_kcal"], meal_row["total_protein_g"],
             meal_row["total_carb_g"], meal_row["total_fat_g"],
             meal_row["total_fiber_g"],
             meal_row["image_hash"], meal_row["image_path"],
             meal_row["source"], meal_row["notes"]),
        )
        new_id = cur.lastrowid

        for item in items:
            conn.execute(
                "INSERT INTO meal_items (meal_id, detected, matched_name, fdc_id, "
                "portion_g, kcal, protein_g, carb_g, fat_g, fiber_g, confidence) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (new_id, item["detected"], item["matched_name"], item["fdc_id"],
                 item["portion_g"], item["kcal"], item["protein_g"],
                 item["carb_g"], item["fat_g"], item["fiber_g"], item["confidence"]),
            )
        for img in image_rows:
            conn.execute(
                "INSERT OR IGNORE INTO meal_images "
                "(meal_id, image_hash, image_path, position) VALUES (?,?,?,?)",
                (new_id, img["image_hash"], img["image_path"], img["position"]),
            )

        _audit_meal(conn, new_id, "meal_logged")
        conn.commit()
        return new_id
    finally:
        conn.close()


def get_goals(user_id: int, db_path: str = "calories.db") -> dict:
    """Return this user's daily macro goals.

    Falls back to DEFAULT_GOALS when the user has no
    stored row, so the bot works immediately without any setup."""
    conn = connect(db_path)
    try:
        return _get_goals(conn, user_id)
    finally:
        conn.close()


def _get_goals(conn: sqlite3.Connection, user_id: int) -> dict:
    row = conn.execute(
        "SELECT kcal_goal, protein_goal, carb_goal, fat_goal, fiber_goal, "
        "reference_json FROM user_goals WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if row is None:
        return dict(DEFAULT_GOALS, reference={})
    ref: dict = {}
    if row["reference_json"]:
        try:
            ref = json.loads(row["reference_json"])
        except Exception:
            pass
    return {
        "kcal": row["kcal_goal"],
        "protein_g": row["protein_goal"],
        "carb_g": row["carb_goal"],
        "fat_g": row["fat_goal"],
        "fiber_g": row["fiber_goal"],
        "reference": ref,
        "is_default": False,
    }


def set_goals(user_id: int, *,
              kcal: float | None = None,
              protein_g: float | None = None,
              carb_g: float | None = None,
              fat_g: float | None = None,
              fiber_g: float | None = None,
              reference: dict | None = None,
              channel: str = "miniapp",
              db_path: str = "calories.db") -> dict:
    """Upsert daily macro goals. Omitted targets keep their current or default
    values. Returns the new goals dict."""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = _get_goals(conn, user_id)
        ref = dict(reference or current["reference"])
        new = {
            "kcal": kcal if kcal is not None else current["kcal"],
            "protein_g": protein_g if protein_g is not None else current["protein_g"],
            "carb_g": carb_g if carb_g is not None else current["carb_g"],
            "fat_g": fat_g if fat_g is not None else current["fat_g"],
            "fiber_g": fiber_g if fiber_g is not None else current["fiber_g"],
            "reference": ref,
            "is_default": False,
        }
        if kcal is not None and isinstance(ref.get("tdee_kcal"), (int, float)):
            ref["deficit_kcal"] = ref["tdee_kcal"] - kcal
        conn.execute(
            "INSERT INTO user_goals "
            "(user_id, kcal_goal, protein_goal, carb_goal, fat_goal, fiber_goal, "
            "reference_json, updated_at) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "kcal_goal=excluded.kcal_goal, protein_goal=excluded.protein_goal, "
            "carb_goal=excluded.carb_goal, fat_goal=excluded.fat_goal, "
            "fiber_goal=excluded.fiber_goal, reference_json=excluded.reference_json, "
            "updated_at=excluded.updated_at",
            (user_id, new["kcal"], new["protein_g"], new["carb_g"],
             new["fat_g"], new["fiber_g"], json.dumps(ref),
             datetime.now(timezone.utc).isoformat()),
        )
        append_audit(conn, user_id, channel, "goals_changed")
        conn.commit()
    finally:
        conn.close()
    return new


def list_saved_meals(user_id: int, db_path: str = "calories.db") -> list[dict]:
    """Return all saved meals for user_id, newest-updated first, with items nested."""
    conn = connect(db_path)
    try:
        meals = conn.execute(
            "SELECT * FROM saved_meals WHERE user_id=? ORDER BY updated_at DESC",
            (user_id,),
        ).fetchall()
        out = []
        for m in meals:
            items = conn.execute(
                "SELECT name, fdc_id, portion_g, per100g_kcal, per100g_protein_g, "
                "per100g_carb_g, per100g_fat_g, "
                "COALESCE(per100g_fiber_g, 0) per100g_fiber_g, macro_override, source "
                "FROM saved_meal_items WHERE saved_meal_id=?",
                (m["id"],),
            ).fetchall()
            d = dict(m)
            d["items"] = [dict(i) for i in items]
            out.append(d)
        return out
    finally:
        conn.close()


def get_saved_meal(saved_meal_id: int, user_id: int,
                   db_path: str = "calories.db") -> dict | None:
    """Return a single saved meal with items, or None if not found or not owned."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM saved_meals WHERE id=? AND user_id=?",
            (saved_meal_id, user_id),
        ).fetchone()
        if row is None:
            return None
        items = conn.execute(
            "SELECT name, fdc_id, portion_g, per100g_kcal, per100g_protein_g, "
            "per100g_carb_g, per100g_fat_g, "
            "COALESCE(per100g_fiber_g, 0) per100g_fiber_g, macro_override, source "
            "FROM saved_meal_items WHERE saved_meal_id=?",
            (saved_meal_id,),
        ).fetchall()
        d = dict(row)
        d["items"] = [dict(i) for i in items]
        return d
    finally:
        conn.close()


def save_saved_meal(user_id: int, name: str, items: list[dict], *,
                    saved_meal_id: int | None = None,
                    db_path: str = "calories.db") -> int:
    """Create or update a saved meal. items is a list of dicts with keys:
    name, fdc_id (or None), portion_g, per100g (dict with kcal/protein_g/carb_g/fat_g),
    macro_override (bool), source.
    Returns the saved_meal id."""
    now = datetime.now(timezone.utc).isoformat()
    # Compute denormalised totals from per100g * portion_g / 100.
    total_kcal = sum(
        (it.get("per100g", {}).get("kcal", 0) or 0) * (it.get("portion_g") or 0) / 100
        for it in items
    )
    total_protein_g = sum(
        (it.get("per100g", {}).get("protein_g", 0) or 0) * (it.get("portion_g") or 0) / 100
        for it in items
    )
    total_carb_g = sum(
        (it.get("per100g", {}).get("carb_g", 0) or 0) * (it.get("portion_g") or 0) / 100
        for it in items
    )
    total_fat_g = sum(
        (it.get("per100g", {}).get("fat_g", 0) or 0) * (it.get("portion_g") or 0) / 100
        for it in items
    )
    total_fiber_g = sum(
        (it.get("per100g", {}).get("fiber_g", 0) or 0) * (it.get("portion_g") or 0) / 100
        for it in items
    )
    conn = connect(db_path)
    try:
        if saved_meal_id is not None:
            # Edit: verify ownership, then update.
            row = conn.execute(
                "SELECT id FROM saved_meals WHERE id=? AND user_id=?",
                (saved_meal_id, user_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"saved_meal {saved_meal_id} not found or not owned by {user_id}")
            conn.execute(
                "UPDATE saved_meals SET name=?, total_kcal=?, total_protein_g=?, "
                "total_carb_g=?, total_fat_g=?, total_fiber_g=?, updated_at=? WHERE id=?",
                (name, round(total_kcal, 1), round(total_protein_g, 1),
                 round(total_carb_g, 1), round(total_fat_g, 1),
                 round(total_fiber_g, 1), now, saved_meal_id),
            )
            conn.execute("DELETE FROM saved_meal_items WHERE saved_meal_id=?", (saved_meal_id,))
            meal_id = saved_meal_id
        else:
            cur = conn.execute(
                "INSERT INTO saved_meals (user_id, name, total_kcal, total_protein_g, "
                "total_carb_g, total_fat_g, total_fiber_g, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (user_id, name, round(total_kcal, 1), round(total_protein_g, 1),
                 round(total_carb_g, 1), round(total_fat_g, 1),
                 round(total_fiber_g, 1), now, now),
            )
            meal_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO saved_meal_items "
            "(saved_meal_id, name, fdc_id, portion_g, per100g_kcal, per100g_protein_g, "
            "per100g_carb_g, per100g_fat_g, per100g_fiber_g, macro_override, source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (meal_id,
                 it.get("name") or "",
                 it.get("fdc_id"),
                 it.get("portion_g") or 100,
                 it.get("per100g", {}).get("kcal") or 0,
                 it.get("per100g", {}).get("protein_g") or 0,
                 it.get("per100g", {}).get("carb_g") or 0,
                 it.get("per100g", {}).get("fat_g") or 0,
                 it.get("per100g", {}).get("fiber_g") or 0,
                 1 if it.get("macro_override") else 0,
                 it.get("source") or "manual")
                for it in items
            ],
        )
        action = "saved_meal_created" if saved_meal_id is None else "saved_meal_edited"
        append_audit(conn, user_id, "miniapp", action, meal_id=meal_id)
        conn.commit()
        return meal_id
    finally:
        conn.close()


def delete_saved_meal(saved_meal_id: int, user_id: int,
                      db_path: str = "calories.db") -> bool:
    """Delete a saved meal owned by user_id. Returns True if deleted, False if not found or unowned."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT id FROM saved_meals WHERE id=? AND user_id=?",
            (saved_meal_id, user_id),
        ).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM saved_meals WHERE id=?", (saved_meal_id,))
        append_audit(conn, user_id, "miniapp", "saved_meal_deleted", meal_id=saved_meal_id)
        conn.commit()
        return True
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Free-tier analysis allowance & demand tracking
# --------------------------------------------------------------------------- #

DEFAULT_FREE_ANALYSIS_LIMIT = 40


def free_analysis_limit() -> int:
    """Return the configured lifetime AI analysis allowance per user."""
    raw = os.getenv("FREE_ANALYSIS_LIMIT", "").strip()
    if not raw:
        return DEFAULT_FREE_ANALYSIS_LIMIT
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_FREE_ANALYSIS_LIMIT


def owner_contact() -> str:
    """Optional Telegram @handle or t.me link shown when a user hits the limit."""
    return os.getenv("OWNER_CONTACT", "").strip()


def owner_user_id() -> int | None:
    """Telegram user ID exempt from the free limit and allowed to view owner reports."""
    raw = os.getenv("OWNER_USER_ID", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def is_owner(user_id: int) -> bool:
    """True when OWNER_USER_ID is set and matches user_id."""
    owner_id = owner_user_id()
    return owner_id is not None and user_id == owner_id


def limit_reached_message(
    limit: int | None = None,
    contact: str | None = None,
    *,
    hand_logging: bool = True,
) -> str:
    """Friendly hard-stop message shared by the bot and the Mini App."""
    n = free_analysis_limit() if limit is None else max(0, int(limit))
    c = (owner_contact() if contact is None else contact).strip()
    if n == 0:
        lead = "You've used all your free analyses on UnfatMe."
    else:
        noun = "analysis" if n == 1 else "analyses"
        lead = f"You've used all {n} free {noun} on UnfatMe."
    if c:
        cta = f"If you'd like UnfatMe running for you, message {c}."
    else:
        cta = "If you'd like UnfatMe running for you, reach out to the owner."
    if not hand_logging:
        return f"{lead} {cta}"
    return f"{lead} {cta} You can still log meals by hand and view your history."


def _ensure_usage_user(conn: sqlite3.Connection, user_id: int, now: str) -> None:
    conn.execute(
        "INSERT INTO user_usage (user_id, first_seen_at, onboarding_pending) "
        "VALUES (?, ?, NOT EXISTS (SELECT 1 FROM user_goals WHERE user_id=?) "
        "AND NOT EXISTS (SELECT 1 FROM meals WHERE user_id=?)) "
        "ON CONFLICT(user_id) DO UPDATE SET onboarding_pending=0 "
        "WHERE user_usage.onboarding_pending=1 AND excluded.onboarding_pending=0",
        (user_id, now, user_id, user_id),
    )


def record_user_seen(
    user_id: int,
    db_path: str = "calories.db",
    when: datetime | None = None,
) -> None:
    """Record first_seen_at for a user without incrementing analysis count."""
    if is_owner(user_id):
        return
    now = (when if when is not None else datetime.now(timezone.utc)).isoformat()
    conn = connect(db_path)
    try:
        _ensure_usage_user(conn, user_id, now)
        conn.commit()
    finally:
        conn.close()


def onboarding_pending(user_id: int, db_path: str = "calories.db") -> bool:
    if is_owner(user_id):
        return False
    record_user_seen(user_id, db_path)
    usage = get_user_usage(user_id, db_path)
    return bool(usage and usage["onboarding_pending"])


def complete_onboarding(user_id: int, db_path: str = "calories.db") -> None:
    if is_owner(user_id):
        return
    conn = connect(db_path)
    try:
        conn.execute(
            "INSERT INTO user_usage (user_id, first_seen_at) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET onboarding_pending=0",
            (user_id, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def append_audit(conn: sqlite3.Connection, user_id: int, channel: str, action: str,
                 *, meal_id: int | None = None, image_hash: str | None = None,
                 model: str | None = None) -> None:
    """Append within the caller's transaction. Meal deletion preserves its history."""
    actual_model, cost = model_usage.totals()
    if action == "analysis_cached":
        cost = 0
    conn.execute(
        "INSERT INTO audit_log (timestamp, user_id, channel, action, meal_id, image_hash, model, cost) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (datetime.now(timezone.utc).isoformat(), user_id, channel, action, meal_id,
         image_hash, actual_model or model, cost),
    )


def _audit_meal(conn: sqlite3.Connection, meal_id: int, action: str) -> None:
    row = conn.execute(
        "SELECT user_id, image_hash FROM meals WHERE id=?", (meal_id,)
    ).fetchone()
    if row:
        append_audit(conn, row["user_id"], "miniapp", action,
                     meal_id=meal_id, image_hash=row["image_hash"])


def record_action(user_id: int, channel: str, action: str, db_path: str, *,
                  image_hash: str | None = None, model: str | None = None) -> None:
    conn = connect(db_path)
    try:
        append_audit(conn, user_id, channel, action, image_hash=image_hash, model=model)
        conn.commit()
    finally:
        conn.close()


def consume_analysis_slot(
    user_id: int,
    *,
    limit: int | None = None,
    db_path: str = "calories.db",
    when: datetime | None = None,
    channel: str | None = None,
    cache_key: str | None = None,
    model: str | None = None,
) -> dict:
    """Look up a cached draft or check and reserve a slot in one transaction.

    A cached draft bypasses both the limit and the counter. OWNER_USER_ID is
    exempt from the counter. For everyone else, if analyses_used >= limit, increments
    blocked_attempts (and sets limit_hit_at if unset) and returns allowed=False.
    Otherwise increments analyses_used (and sets limit_hit_at once analyses_used
    reaches limit) and returns allowed=True.
    """
    lim = free_analysis_limit() if limit is None else max(0, int(limit))
    now = (when if when is not None else datetime.now(timezone.utc)).isoformat()
    conn = connect(db_path)
    try:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            if channel and cache_key:
                cached = _cached_draft(conn, user_id, cache_key)
                if cached is not None:
                    append_audit(conn, user_id, channel, "analysis_cached", image_hash=cache_key)
                    conn.execute("COMMIT")
                    return {"allowed": True, "cached": cached}
            if is_owner(user_id):
                if channel:
                    append_audit(conn, user_id, channel, "analysis_started",
                                 image_hash=cache_key, model=model)
                conn.execute("COMMIT")
                return {
                    "allowed": True, "analyses_used": 0, "limit": None,
                    "remaining": None, "blocked_attempts": 0, "limit_hit_at": None,
                }
            _ensure_usage_user(conn, user_id, now)
            row = conn.execute(
                "SELECT analyses_used, first_seen_at, limit_hit_at, blocked_attempts "
                "FROM user_usage WHERE user_id=?",
                (user_id,),
            ).fetchone()
            used = row["analyses_used"]
            if used >= lim:
                new_blocked = row["blocked_attempts"] + 1
                hit_at = row["limit_hit_at"] or now
                conn.execute(
                    "UPDATE user_usage SET blocked_attempts=?, limit_hit_at=? "
                    "WHERE user_id=?",
                    (new_blocked, hit_at, user_id),
                )
                if channel:
                    append_audit(conn, user_id, channel, "limit_refused", image_hash=cache_key)
                conn.execute("COMMIT")
                return {
                    "allowed": False,
                    "analyses_used": used,
                    "limit": lim,
                    "remaining": 0,
                    "blocked_attempts": new_blocked,
                    "limit_hit_at": hit_at,
                }
            new_used = used + 1
            hit_at = row["limit_hit_at"]
            if new_used >= lim and hit_at is None:
                hit_at = now
            conn.execute(
                "UPDATE user_usage SET analyses_used=?, limit_hit_at=? "
                "WHERE user_id=?",
                (new_used, hit_at, user_id),
            )
            if channel:
                append_audit(conn, user_id, channel, "analysis_started",
                             image_hash=cache_key, model=model)
            conn.execute("COMMIT")
            return {
                "allowed": True,
                "analyses_used": new_used,
                "limit": lim,
                "remaining": max(0, lim - new_used),
                "blocked_attempts": row["blocked_attempts"],
                "limit_hit_at": hit_at,
            }
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def analysis_budget(user_id: int, db_path: str = "calories.db") -> dict:
    """Return the current allowance without counting an attempt."""
    if is_owner(user_id):
        return {"limit": None, "remaining": None}
    limit = free_analysis_limit()
    usage = get_user_usage(user_id, db_path=db_path)
    used = usage["analyses_used"] if usage else 0
    return {"limit": limit, "remaining": max(0, limit - used)}


def analyses_exhausted(user_id: int, db_path: str = "calories.db") -> bool:
    """True once the user has no free analyses left."""
    return analysis_budget(user_id, db_path)["remaining"] == 0


def refund_analysis_slot(
    user_id: int,
    *,
    limit: int | None = None,
    db_path: str = "calories.db",
) -> None:
    """Release one reserved analysis slot after a pipeline/API error."""
    if is_owner(user_id):
        return
    lim = free_analysis_limit() if limit is None else max(0, int(limit))
    conn = connect(db_path)
    try:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT analyses_used, limit_hit_at, blocked_attempts "
                "FROM user_usage WHERE user_id=?",
                (user_id,),
            ).fetchone()
            if row is not None and row["analyses_used"] > 0:
                new_used = row["analyses_used"] - 1
                hit_at = (
                    None
                    if new_used < lim and row["blocked_attempts"] == 0
                    else row["limit_hit_at"]
                )
                conn.execute(
                    "UPDATE user_usage SET analyses_used=?, limit_hit_at=? "
                    "WHERE user_id=?",
                    (new_used, hit_at, user_id),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def get_user_usage(user_id: int, db_path: str = "calories.db") -> dict | None:
    """Return a single user's usage record, or None if never seen."""
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT user_id, analyses_used, first_seen_at, limit_hit_at, blocked_attempts, onboarding_pending "
            "FROM user_usage WHERE user_id=?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_usage_stats(db_path: str = "calories.db") -> dict:
    """Aggregate demand metrics across non-owner users for the owner /stats command."""
    owner_id = owner_user_id()
    where = " WHERE user_id != ?" if owner_id is not None else ""
    params = (owner_id,) if owner_id is not None else ()
    conn = connect(db_path)
    try:
        r = conn.execute(
            "SELECT "
            "COUNT(*) AS total_users, "
            "COALESCE(SUM(CASE WHEN analyses_used >= 1 THEN 1 ELSE 0 END), 0) AS users_with_analysis, "
            "COALESCE(SUM(CASE WHEN limit_hit_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS users_hit_limit, "
            "COALESCE(SUM(blocked_attempts), 0) AS blocked_attempts "
            f"FROM user_usage{where}",
            params,
        ).fetchone()
        return {
            "total_users": r["total_users"],
            "users_with_analysis": r["users_with_analysis"],
            "users_hit_limit": r["users_hit_limit"],
            "blocked_attempts": r["blocked_attempts"],
        }
    finally:
        conn.close()
