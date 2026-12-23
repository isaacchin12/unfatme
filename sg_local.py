"""
Singapore hawker food search + combined search (SG first, then USDA fallback).

Wire into bot.py:
    import sg_local
    calorie_pipeline.usda_search = sg_local.combined_search

sg_search() returns candidates in the same dict shape as usda_local.local_search,
with dataType='sg_local' and fdc_id in the 9_000_001+ range.

combined_search() ranks SG and USDA candidates together by query-token
coverage first, then bm25 relevance with a small SG bonus. Coverage-first
kills the old "shares one word" bias (a hawker dish that merely shared a
single token with the query used to be forced to the top); the SG bonus keeps
genuine local dishes competitive on close calls.
"""

from __future__ import annotations

import re
import sqlite3

import usda_local

NUT_KCAL, NUT_PROTEIN, NUT_FAT, NUT_CARB, NUT_FIBER = 1008, 1003, 1004, 1005, 1079

_FTS_SANITIZE = re.compile(r'[^a-zA-Z0-9 ]')

# Subtracted from an SG candidate's bm25 (lower = better) so a local dish edges
# out a USDA hit on a near tie within the same coverage tier, without being able
# to override a clearly stronger generic match. Tuned against the live DB: at
# 2.5, generic queries (grilled chicken, beef steak, banana) lead with USDA
# while distinctive hawker dishes (char kway teow, nasi lemak, laksa) still lead
# and "chicken rice" keeps the Hainanese version in the shortlist.
_SG_RANK_BONUS = 2.5


def _fts_query(text: str) -> str:
    cleaned = _FTS_SANITIZE.sub(" ", text).strip()
    tokens = [t for t in cleaned.split() if len(t) > 1]
    if not tokens:
        return ""
    return " OR ".join(f"{t}*" for t in tokens)


def _tokens(text: str) -> list[str]:
    """Query tokens (len > 1), lowercased. Matches _fts_query tokenisation."""
    return [t.lower() for t in _FTS_SANITIZE.sub(" ", text).split() if len(t) > 1]


def _coverage(query_tokens: list[str], description: str) -> int:
    """How many distinct query tokens appear as a word-prefix in description.
    Mirrors the FTS prefix match, so 'char' covers 'chard' and 'char kway teow'
    covers its full name. This is the primary ranking signal."""
    words = _FTS_SANITIZE.sub(" ", description).lower().split()
    return sum(1 for t in query_tokens if any(w.startswith(t) for w in words))


def _row_to_candidate(row: sqlite3.Row) -> dict:
    return {
        "fdcId": row["fdc_id"],
        "description": row["description"],
        "dataType": "sg_local",
        "foodNutrients": [
            {"nutrientId": NUT_KCAL, "value": row["kcal"]},
            {"nutrientId": NUT_PROTEIN, "value": row["protein_g"]},
            {"nutrientId": NUT_CARB, "value": row["carb_g"]},
            {"nutrientId": NUT_FAT, "value": row["fat_g"]},
            {"nutrientId": NUT_FIBER, "value": 0},  # sg_food has no fiber_g column
        ],
    }


def sg_search(query: str, page_size: int = 5,
              db_path: str = "calories.db",
              with_rank: bool = False) -> list[dict]:
    """FTS search over the local sg_food table. Returns up to page_size candidates.

    with_rank attaches the raw bm25 score under '_rank' (lower is a better match)
    for combined_search's cross-source ranking."""
    fts = _fts_query(query)
    if not fts:
        return []
    rows = usda_local.query_reference_rows(
        db_path,
        """
        SELECT f.fdc_id, f.description, f.kcal, f.protein_g, f.carb_g, f.fat_g,
               bm25(sg_food_fts) AS rank
        FROM sg_food_fts fts
        JOIN sg_food f ON f.fdc_id = fts.rowid
        WHERE sg_food_fts MATCH ?
        ORDER BY rank
        LIMIT ?
        """,
        (fts, page_size),
    )
    out = []
    for r in rows:
        cand = _row_to_candidate(r)
        if with_rank:
            cand["_rank"] = r["rank"]
        out.append(cand)
    return out


def combined_search(query: str, page_size: int = 5,
                    db_path: str = "calories.db",
                    usda_min: int = 2) -> list[dict]:
    """Rank SG and USDA candidates together and return the best page_size.

    Ordering is coverage-first (how many query tokens the description matches),
    then bm25 relevance with a small SG bonus (_SG_RANK_BONUS). This replaces
    the old "all SG first" behaviour, which forced any hawker dish sharing a
    single word with the query to the top and buried the correct generic USDA
    record. usda_min USDA candidates are still guaranteed in the page (when that
    many exist) so a strong generic is never fully hidden.
    """
    qtokens = _tokens(query)
    # Over-fetch from each source so the merge has a real pool to rank.
    pool = page_size + 4
    sg = sg_search(query, page_size=pool, db_path=db_path, with_rank=True)
    usda = usda_local.local_search(query, page_size=pool, db_path=db_path,
                                   with_rank=True)

    seen = {c["fdcId"] for c in sg}
    usda = [c for c in usda if c["fdcId"] not in seen]

    def score(cand: dict, is_sg: bool) -> tuple[int, float]:
        rank = cand.get("_rank", 0.0)
        adj = rank - _SG_RANK_BONUS if is_sg else rank
        return (-_coverage(qtokens, cand["description"]), adj)

    for c in sg:
        c["_sort"] = score(c, True)
    for c in usda:
        c["_sort"] = score(c, False)

    # Stable sort preserves each source's own order (incl. USDA raw-demotion) on
    # exact ties.
    ranked = sorted(sg + usda, key=lambda c: c["_sort"])

    page = ranked[:page_size]
    # Guarantee usda_min USDA rows if that many exist, dropping the weakest-ranked
    # SG rows to make room so a strong generic is never fully hidden.
    want = min(usda_min, len(usda))
    usda_in_page = [c for c in page if c["fdcId"] not in seen]
    if len(usda_in_page) < want:
        need = want - len(usda_in_page)
        extras = [c for c in ranked[page_size:] if c["fdcId"] not in seen][:need]
        if extras:
            sg_in_page = [c for c in page if c["fdcId"] in seen]
            drop = {id(c) for c in sg_in_page[-len(extras):]}
            page = [c for c in page if id(c) not in drop] + extras
            page.sort(key=lambda c: c["_sort"])

    for c in ranked:
        c.pop("_rank", None)
        c.pop("_sort", None)
    return page[:page_size]


def get_sg_food(fdc_id: int, db_path: str = "calories.db") -> dict | None:
    """Direct lookup by fdc_id for SG foods."""
    rows = usda_local.query_reference_rows(
        db_path,
        "SELECT fdc_id, description, kcal, protein_g, carb_g, fat_g "
        "FROM sg_food WHERE fdc_id=?",
        (fdc_id,),
    )
    return _row_to_candidate(rows[0]) if rows else None
