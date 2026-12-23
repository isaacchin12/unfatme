"""
USDA FoodData Central bulk loader.

Downloads Foundation Foods + SR Legacy + FNDDS (NOT Branded, which is ~3GB of
barcode-specific products you rarely match from a photo), extracts only the four
macros per food, and loads them into a local SQLite table with full-text search.

After running this once, the calorie pipeline never needs the USDA API again:
search is a local FTS query, lookup is a primary-key read.

Why these three and not the full download:
    Foundation (32M) + SR Legacy (54M) = generic/raw/cooked foods.
    FNDDS (1.6G unzipped, but tiny after macro extraction) = mixed dishes
    ("chicken rice", "fried noodles") that match real meals.
    Branded (2.9G) = US commercial UPC products, skipped.

Final SQLite table is ~5-10MB total.

Usage:
    python usda_loader.py --db calories.db            # download + load all three
    python usda_loader.py --db calories.db --keep-csv # keep extracted CSVs
    python usda_loader.py --db calories.db --only foundation sr_legacy

The CSV schema across all three datasets shares these files:
    food.csv          -> fdc_id, data_type, description
    food_nutrient.csv -> fdc_id, nutrient_id, amount   (amount is per 100g)
    nutrient.csv      -> id, name, unit_name           (lookup; we hardcode IDs)
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import sqlite3
import sys
import zipfile
from datetime import datetime, timezone

import requests

# --------------------------------------------------------------------------- #
# Dataset URLs (update dates here when USDA publishes new releases)
# --------------------------------------------------------------------------- #

DATASETS = {
    "foundation": "https://fdc.nal.usda.gov/fdc-datasets/"
                  "FoodData_Central_foundation_food_csv_2026-04-30.zip",
    "sr_legacy": "https://fdc.nal.usda.gov/fdc-datasets/"
                 "FoodData_Central_sr_legacy_food_csv_2018-04.zip",
    "fndds": "https://fdc.nal.usda.gov/fdc-datasets/"
             "FoodData_Central_survey_food_csv_2024-10-31.zip",
}

# USDA nutrient IDs (stable across Foundation + SR Legacy), value is per 100g
NUT_KCAL = 1008
NUT_PROTEIN = 1003
NUT_FAT = 1004
NUT_CARB = 1005
NUT_FIBER = 1079  # Fiber, total dietary (g per 100g)
WANTED_NUTRIENTS = {NUT_KCAL, NUT_PROTEIN, NUT_FAT, NUT_CARB, NUT_FIBER}

# FNDDS (survey foods) stores the OLD 3-digit nutrient_nbr in food_nutrient.csv
# instead of the new 4-digit id used by Foundation + SR Legacy. Map both here.
#   208 -> energy (old nbr)   1008 -> Energy (new id)
#   203 -> protein            1003 -> Protein
#   204 -> fat                1004 -> Total lipid (fat)
#   205 -> carbs              1005 -> Carbohydrate, by difference
#   291 -> fiber (old nbr)    1079 -> Fiber, total dietary (new id)
NUT_PROTEIN_LEGACY = 203
NUT_FAT_LEGACY = 204
NUT_CARB_LEGACY = 205
NUT_FIBER_LEGACY = 291

# Preferred energy ID order: 1008 is definitive, 2048/2047 are Atwater variants
# used by some Foundation records, 208 is the old nutrient_nbr in FNDDS.
ENERGY_FALLBACKS = (1008, 2048, 2047, 208)

CHUNK = 1 << 16


# --------------------------------------------------------------------------- #
# Download + extract
# --------------------------------------------------------------------------- #

def download_zip(url: str, dest_dir: str) -> str:
    """Stream a dataset zip to disk. Returns local path."""
    os.makedirs(dest_dir, exist_ok=True)
    fname = url.rsplit("/", 1)[-1]
    path = os.path.join(dest_dir, fname)
    if os.path.exists(path):
        print(f"  already downloaded: {fname}")
        return path
    print(f"  downloading {fname} ...")
    with requests.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        done = 0
        with open(path, "wb") as f:
            for chunk in r.iter_content(CHUNK):
                f.write(chunk)
                done += len(chunk)
                if total:
                    pct = done * 100 // total
                    print(f"\r    {pct}% ({done >> 20}MB/{total >> 20}MB)",
                          end="", flush=True)
        print()
    return path


def _open_member(zf: zipfile.ZipFile, suffix: str) -> io.TextIOWrapper | None:
    """Find a CSV member whose basename exactly equals `suffix`.

    The original `endswith` match was greedy: inside the SR Legacy zip,
    `sr_legacy_food.csv` (columns: fdc_id, NDB_number) matched before the
    canonical `food.csv` (columns: fdc_id, data_type, description, ...), causing
    7,756 SR Legacy rows to load with blank descriptions and the wrong data_type.
    Exact-basename matching prevents the same trap for any dataset.
    """
    for name in zf.namelist():
        if os.path.basename(name) == suffix:
            wrapper = io.TextIOWrapper(zf.open(name), encoding="utf-8-sig")
            # Sanity-check: food.csv must have a 'description' column.
            if suffix == "food.csv":
                header = wrapper.readline()
                # Strip surrounding whitespace and quote chars from each header token.
                cols = [c.strip().strip('"').strip("'") for c in header.split(",")]
                if "description" not in cols:
                    raise RuntimeError(
                        f"Matched member '{name}' lacks a 'description' column "
                        f"(got: {cols}). Wrong file selected -- check zip contents."
                    )
                # Rewind so the DictReader sees the header.
                wrapper.seek(0)
            print(f"  matched member: {name}")
            return wrapper
    return None


# --------------------------------------------------------------------------- #
# Parse one dataset zip -> {fdc_id: {desc, data_type, macros...}}
# --------------------------------------------------------------------------- #

def parse_dataset(zip_path: str) -> dict[int, dict]:
    """Extract fdc_id -> {description, data_type, kcal, protein_g, carb_g, fat_g}.

    Reads food.csv for descriptions, then streams food_nutrient.csv keeping only
    the four macro nutrient rows. Memory stays low because we only retain macros,
    not the full ~150-nutrient profile.
    """
    foods: dict[int, dict] = {}
    energy_seen: dict[int, int] = {}  # fdc_id -> nutrient_id used for energy

    with zipfile.ZipFile(zip_path) as zf:
        # --- food.csv: descriptions ---
        food_f = _open_member(zf, "food.csv")
        if food_f is None:
            raise RuntimeError(f"food.csv not found in {zip_path}")
        reader = csv.DictReader(food_f)
        for row in reader:
            try:
                fid = int(row["fdc_id"])
            except (KeyError, ValueError):
                continue
            foods[fid] = {
                "description": (row.get("description") or "").strip(),
                "data_type": (row.get("data_type") or "").strip(),
                "kcal": 0.0, "protein_g": 0.0, "carb_g": 0.0, "fat_g": 0.0,
                "fiber_g": 0.0,
            }
        food_f.close()

        # --- food_nutrient.csv: macros only ---
        fn_f = _open_member(zf, "food_nutrient.csv")
        if fn_f is None:
            raise RuntimeError(f"food_nutrient.csv not found in {zip_path}")
        reader = csv.DictReader(fn_f)
        for row in reader:
            try:
                fid = int(row["fdc_id"])
                nid = int(row["nutrient_id"])
            except (KeyError, ValueError):
                continue
            if fid not in foods:
                continue
            amount_raw = row.get("amount", "")
            if amount_raw in ("", None):
                continue
            try:
                amount = float(amount_raw)
            except ValueError:
                continue

            if nid in ENERGY_FALLBACKS:
                # prefer 1008; only overwrite if we haven't already taken a
                # higher-priority energy id
                prev = energy_seen.get(fid)
                rank = ENERGY_FALLBACKS.index(nid)
                if prev is None or rank < ENERGY_FALLBACKS.index(prev):
                    foods[fid]["kcal"] = amount
                    energy_seen[fid] = nid
            elif nid in (NUT_PROTEIN, NUT_PROTEIN_LEGACY):
                foods[fid]["protein_g"] = amount
            elif nid in (NUT_CARB, NUT_CARB_LEGACY):
                foods[fid]["carb_g"] = amount
            elif nid in (NUT_FAT, NUT_FAT_LEGACY):
                foods[fid]["fat_g"] = amount
            elif nid in (NUT_FIBER, NUT_FIBER_LEGACY):
                foods[fid]["fiber_g"] = amount
        fn_f.close()

    # drop foods with no energy value (incomplete records, not useful for logging)
    return {fid: d for fid, d in foods.items() if d["kcal"] > 0}


# --------------------------------------------------------------------------- #
# Load into SQLite with FTS5 search
# --------------------------------------------------------------------------- #

def init_food_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS usda_food (
            fdc_id INTEGER PRIMARY KEY,
            description TEXT,
            data_type TEXT,
            kcal REAL, protein_g REAL, carb_g REAL, fat_g REAL, fiber_g REAL,
            loaded_at TEXT
        );
        -- FTS index over descriptions for fast offline fuzzy-ish search
        CREATE VIRTUAL TABLE IF NOT EXISTS usda_food_fts
            USING fts5(description, content='usda_food', content_rowid='fdc_id');
        -- keep FTS in sync
        CREATE TRIGGER IF NOT EXISTS usda_food_ai AFTER INSERT ON usda_food BEGIN
            INSERT INTO usda_food_fts(rowid, description)
            VALUES (new.fdc_id, new.description);
        END;
        CREATE TRIGGER IF NOT EXISTS usda_food_ad AFTER DELETE ON usda_food BEGIN
            INSERT INTO usda_food_fts(usda_food_fts, rowid, description)
            VALUES ('delete', old.fdc_id, old.description);
        END;
        """
    )


def load_into_db(foods: dict[int, dict], conn: sqlite3.Connection,
                 data_type_label: str) -> int:
    now = datetime.now(timezone.utc).isoformat()
    rows = [
        (fid, d["description"], d["data_type"] or data_type_label,
         d["kcal"], d["protein_g"], d["carb_g"], d["fat_g"], d.get("fiber_g", 0.0), now)
        for fid, d in foods.items()
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO usda_food "
        "(fdc_id, description, data_type, kcal, protein_g, carb_g, fat_g, fiber_g, loaded_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return len(rows)


def rebuild_fts(conn: sqlite3.Connection) -> None:
    """INSERT OR REPLACE bypasses the AFTER INSERT trigger for existing rows,
    so rebuild the FTS index once after bulk load to be safe."""
    conn.execute("INSERT INTO usda_food_fts(usda_food_fts) VALUES('rebuild')")
    conn.commit()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> int:
    ap = argparse.ArgumentParser(description="Load USDA FDC datasets into SQLite")
    ap.add_argument("--db", default="calories.db", help="SQLite DB path")
    ap.add_argument("--cache-dir", default="usda_downloads",
                    help="Where to stash downloaded zips")
    ap.add_argument("--only", nargs="+", choices=list(DATASETS),
                    help="Load only these datasets (default: all three)")
    ap.add_argument("--keep-zip", action="store_true",
                    help="Don't delete zips after loading")
    ap.add_argument("--fresh", action="store_true",
                    help="Drop usda_food + FTS tables before loading (safe: "
                         "meals/meal_items are not touched). Use when rows "
                         "from a previous broken load need to be purged.")
    args = ap.parse_args()

    targets = args.only or list(DATASETS)
    conn = sqlite3.connect(args.db)

    if args.fresh:
        print("--fresh: dropping usda_food + usda_food_fts ...")
        conn.executescript(
            "DROP TABLE IF EXISTS usda_food_fts;"
            "DROP TABLE IF EXISTS usda_food;"
        )
        conn.commit()
        print("  dropped.")

    init_food_db(conn)

    grand_total = 0
    for key in targets:
        url = DATASETS[key]
        print(f"\n=== {key} ===")
        try:
            zip_path = download_zip(url, args.cache_dir)
        except requests.RequestException as e:
            print(f"  download failed: {e}", file=sys.stderr)
            continue
        print("  parsing ...")
        foods = parse_dataset(zip_path)
        n = load_into_db(foods, conn, key)
        grand_total += n
        print(f"  loaded {n} foods with macros")
        if not args.keep_zip:
            try:
                os.remove(zip_path)
            except OSError:
                pass

    print("\nrebuilding search index ...")
    rebuild_fts(conn)

    count = conn.execute("SELECT COUNT(*) FROM usda_food").fetchone()[0]
    print(f"\nDone. {count} foods in {args.db} (this run added {grand_total}).")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
