"""
Offline USDA search against the locally loaded database (see usda_loader.py).

Replaces the network call in calorie_pipeline.usda_search with a local FTS5
query, so the bot never touches the USDA API. Returns candidate dicts in the
exact shape calorie_pipeline expects (description, dataType, fdcId,
foodNutrients per-100g), so it's a drop-in.

Wire it in calorie_pipeline.py:
    from usda_local import local_search as usda_search
or monkeypatch:
    import calorie_pipeline, usda_local
    calorie_pipeline.usda_search = usda_local.local_search
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys

FOOD_REFERENCE_DB = os.getenv(
    "FOOD_REFERENCE_DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "food_reference.db"),
)


def ensure_distinct_db_paths(db_path: str, reference_path: str) -> None:
    """Refuse to start if the meal DB and food reference DB resolve to the same file."""
    if not db_path or not reference_path:
        return
    resolved_db = os.path.realpath(db_path)
    resolved_ref = os.path.realpath(reference_path)
    same = resolved_db == resolved_ref
    if not same:
        try:
            same = os.path.samefile(db_path, reference_path)
        except OSError:
            same = False
    if same:
        target = resolved_db if resolved_db == resolved_ref else f"{resolved_db} and {resolved_ref}"
        sys.exit(
            f"Refusing to start: CALORIE_DB_PATH ({db_path}) and "
            f"FOOD_REFERENCE_DB_PATH ({reference_path}) point to the same file "
            f"({target}). Set CALORIE_DB_PATH to a separate writable database path."
        )


NUT_KCAL, NUT_PROTEIN, NUT_FAT, NUT_CARB, NUT_FIBER = 1008, 1003, 1004, 1005, 1079

# data_type preference: cleaner generic entries first, survey dishes last.
_TYPE_RANK = {
    "foundation_food": 0, "sr_legacy_food": 1,
    "survey_fndds_food": 2, "sub_sample_food": 3,
}

_FTS_SANITIZE = re.compile(r'[^a-zA-Z0-9 ]')


def _fts_query(text: str) -> str:
    """Turn a free-text food name into a safe FTS5 OR-query. Each token becomes a
    prefix match so 'grilled chicken' matches 'chicken, grilled'."""
    cleaned = _FTS_SANITIZE.sub(" ", text).strip()
    tokens = [t for t in cleaned.split() if len(t) > 1]
    if not tokens:
        return ""
    return " OR ".join(f"{t}*" for t in tokens)


def _row_to_candidate(row: sqlite3.Row) -> dict:
    return {
        "fdcId": row["fdc_id"],
        "description": row["description"],
        "dataType": row["data_type"],
        "foodNutrients": [
            {"nutrientId": NUT_KCAL, "value": row["kcal"]},
            {"nutrientId": NUT_PROTEIN, "value": row["protein_g"]},
            {"nutrientId": NUT_CARB, "value": row["carb_g"]},
            {"nutrientId": NUT_FAT, "value": row["fat_g"]},
            {"nutrientId": NUT_FIBER, "value": row["fiber_g"]},
        ],
    }


def _ensure_fiber_column(conn: sqlite3.Connection) -> None:
    """Add fiber_g to usda_food if the DB was loaded before fiber support.
    Safe to call on any connection; silently no-ops if column already exists
    or the table does not exist yet."""
    try:
        conn.execute("ALTER TABLE usda_food ADD COLUMN fiber_g REAL DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass


def query_reference_rows(
    db_path: str,
    sql: str,
    params: tuple,
    *,
    ensure_fiber: bool = False,
) -> list[sqlite3.Row]:
    """Query db_path. Returns [] when the file is missing or lacks the table,
    and never creates an empty file."""
    if not os.path.exists(db_path):
        return []
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    if ensure_fiber:
        _ensure_fiber_column(conn)
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def local_search(query: str, page_size: int = 5,
                 db_path: str = "calories.db",
                 with_rank: bool = False) -> list[dict]:
    """FTS search over the local USDA table. Ranked by FTS relevance (bm25),
    then nudged by data_type preference so generic foods beat survey dishes
    on ties. Returns up to page_size candidates.

    with_rank attaches the raw bm25 score under '_rank' (lower is a better
    match) so sg_local.combined_search can rank USDA and SG hits together."""
    fts = _fts_query(query)
    if not fts:
        return []
    rows = query_reference_rows(
        db_path,
        """
        SELECT f.fdc_id, f.description, f.data_type,
               f.kcal, f.protein_g, f.carb_g, f.fat_g, f.fiber_g,
               bm25(usda_food_fts) AS rank
        FROM usda_food_fts fts
        JOIN usda_food f ON f.fdc_id = fts.rowid
        WHERE usda_food_fts MATCH ?
        ORDER BY rank
        LIMIT ?
        """,
        (fts, page_size * 4),  # over-fetch, then re-rank by type
        ensure_fiber=True,
    )

    # Re-rank: demote entries whose description contains " raw" below non-raw ones.
    # BM25 order favours raw USDA entries (shorter descriptions -> higher token density)
    # even when the detected food is clearly cooked. Stable sort preserves BM25 rank
    # within each tier so the best cooked match still leads. ponytail: simple key; if
    # false-positives on truly-raw foods appear, add a caller-supplied cooked_only flag.
    candidates = []
    for r in rows:
        cand = _row_to_candidate(r)
        if with_rank:
            cand["_rank"] = r["rank"]
        candidates.append(cand)
    candidates.sort(key=lambda c: 1 if re.search(r'\braw\b', c['description'], re.IGNORECASE) else 0)
    return candidates[:page_size]


def get_food(fdc_id: int, db_path: str = "calories.db") -> dict | None:
    """Direct lookup by fdc_id (for pinning a specific record)."""
    rows = query_reference_rows(
        db_path,
        "SELECT fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, "
        "COALESCE(fiber_g, 0) fiber_g "
        "FROM usda_food WHERE fdc_id=?",
        (fdc_id,),
        ensure_fiber=True,
    )
    return _row_to_candidate(rows[0]) if rows else None
