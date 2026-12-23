"""
Singapore hawker food loader.

Creates a separate `sg_food` table (+ FTS5) in the same SQLite database and
populates it with a curated list of common local dishes, keyed by fdc_id in
the 9_000_001+ range to avoid collisions with USDA records.

Macros are per 100g of the dish as served (not raw ingredients). Values are
sourced from HPB's published food composition data and peer-reviewed research
on SG local dishes.

Usage:
    python sg_loader.py                     # loads into calories.db
    python sg_loader.py --db /path/to.db    # custom db path
    python sg_loader.py --fresh             # drop + reload
"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone


# --------------------------------------------------------------------------- #
# Curated SG food data
# Each tuple: (fdc_id, description, kcal, protein_g, carb_g, fat_g)
# Macros are per 100g of dish as served.
# fdc_id range: 9_000_001 to 9_099_999 (safe from USDA collision)
# --------------------------------------------------------------------------- #

SG_FOODS: list[tuple[int, str, float, float, float, float]] = [
    # Rice dishes
    (9_000_001, "Hainanese chicken rice, with steamed chicken and rice", 175, 12.0, 22.0, 4.5),
    (9_000_002, "Roast chicken rice, with roast chicken and rice", 185, 13.0, 22.0, 5.5),
    (9_000_003, "Roast duck rice, with braised duck and rice", 190, 13.0, 21.0, 6.5),
    (9_000_004, "Char siu pork, BBQ roast pork (siu yuk equivalent, lean)", 285, 25.0, 14.0, 14.0),
    (9_000_005, "Siu yuk, crispy roast pork belly", 380, 28.0, 1.0, 29.0),
    (9_000_006, "Nasi lemak, coconut rice with sambal, egg, anchovies, peanuts", 185, 5.5, 23.0, 8.5),
    (9_000_007, "Nasi lemak, coconut rice only", 220, 4.0, 39.0, 5.5),
    (9_000_008, "Economy rice, cai fan, plain steamed white rice", 130, 2.5, 29.0, 0.5),
    (9_000_009, "Economy rice, mixed plate with two dishes and rice", 180, 8.5, 25.0, 6.0),
    (9_000_010, "Claypot rice, with chicken and lap cheong sausage", 165, 8.5, 24.0, 4.5),
    (9_000_011, "Lu rou fan, Taiwanese braised pork rice", 210, 10.0, 27.0, 7.5),
    (9_000_012, "Chicken porridge, plain rice porridge with chicken", 75, 5.0, 13.0, 1.0),
    (9_000_013, "Pork porridge, rice porridge with minced pork and century egg", 80, 5.5, 13.0, 1.5),
    (9_000_014, "Fish porridge, rice porridge with sliced fish", 72, 6.0, 12.0, 0.8),

    # Noodle dishes
    (9_000_020, "Char kway teow, stir-fried flat rice noodles with cockles and bean sprouts", 150, 5.5, 20.0, 6.0),
    (9_000_021, "Hokkien mee, stir-fried yellow noodles and bee hoon with seafood", 130, 6.5, 17.0, 4.5),
    (9_000_022, "Laksa, spicy coconut milk noodle soup with prawns and cockles", 105, 5.5, 11.5, 4.5),
    (9_000_023, "Mee goreng, Indian-style fried yellow noodles", 145, 6.0, 20.0, 5.0),
    (9_000_024, "Mee siam, thin rice vermicelli in sour spicy gravy", 130, 4.5, 20.5, 4.0),
    (9_000_025, "Mee rebus, yellow noodles in thick potato-prawn gravy", 125, 5.0, 20.0, 3.0),
    (9_000_026, "Wonton noodles, dry style with char siu and wontons", 162, 8.5, 24.0, 4.0),
    (9_000_027, "Wonton noodles, soup style", 110, 7.0, 16.0, 2.0),
    (9_000_028, "Bak chor mee, minced pork noodles with vinegar", 145, 9.0, 19.0, 4.0),
    (9_000_029, "Prawn noodles, soup with yellow noodles and bee hoon", 88, 5.5, 13.0, 2.0),
    (9_000_030, "Fish ball noodle soup, with bee hoon or yellow noodles", 95, 5.5, 17.0, 1.0),
    (9_000_031, "Beef noodle soup, with sliced beef and flat rice noodles", 100, 8.0, 13.0, 2.0),
    (9_000_032, "Fried bee hoon, stir-fried rice vermicelli with vegetables", 140, 4.0, 22.0, 4.5),
    (9_000_033, "Ipoh hor fun, smooth flat noodles in chicken broth with poached chicken", 95, 7.0, 13.0, 2.0),

    # Roti and Indian-Muslim
    (9_000_040, "Roti prata, plain, pan-fried flatbread", 280, 7.5, 41.0, 10.0),
    (9_000_041, "Roti prata, egg, with egg filling", 310, 9.5, 41.0, 12.5),
    (9_000_042, "Roti prata, cheese, with cheese filling", 330, 10.5, 41.0, 14.5),
    (9_000_043, "Thosai, South Indian fermented rice and lentil crepe", 170, 4.5, 30.0, 4.0),
    (9_000_044, "Idli, steamed South Indian rice cake", 80, 3.0, 15.5, 0.8),
    (9_000_045, "Sambar, South Indian lentil and vegetable stew", 45, 2.5, 7.0, 1.0),
    (9_000_046, "Coconut chutney", 200, 2.0, 16.0, 15.0),
    (9_000_047, "Nasi padang, steamed rice with mixed Malay dishes", 200, 9.5, 25.0, 7.5),
    (9_000_048, "Beef rendang, slow-cooked dry coconut curry beef", 195, 18.0, 5.0, 11.0),
    (9_000_049, "Chicken rendang, slow-cooked dry coconut curry chicken", 180, 17.0, 4.5, 10.0),
    (9_000_050, "Sayur lodeh, vegetable coconut milk curry", 65, 2.0, 6.0, 4.0),
    (9_000_051, "Murtabak, stuffed pan-fried flatbread with minced meat and egg", 250, 10.0, 32.0, 9.5),

    # Kaya and toast
    (9_000_055, "Kaya toast, thick bread with kaya jam and butter", 285, 7.0, 44.0, 9.5),
    (9_000_056, "Kaya jam, coconut and egg jam", 290, 3.0, 68.0, 3.5),
    (9_000_057, "Soft boiled eggs, Singapore style lightly cooked eggs with soy sauce", 155, 12.5, 1.0, 11.0),

    # Satay and grilled
    (9_000_060, "Chicken satay, grilled skewered chicken with peanut sauce", 220, 20.0, 11.5, 10.0),
    (9_000_061, "Beef satay, grilled skewered beef with peanut sauce", 225, 19.0, 11.5, 11.0),
    (9_000_062, "Pork satay, grilled skewered pork with peanut sauce", 235, 18.0, 11.5, 13.0),
    (9_000_063, "Satay peanut sauce, peanut-based dipping sauce", 360, 10.0, 24.0, 26.0),
    (9_000_064, "Sambal stingray, grilled stingray with sambal chilli", 105, 15.0, 4.0, 3.5),
    (9_000_065, "Sotong bakar, grilled squid with sambal", 100, 13.5, 5.0, 3.0),

    # Seafood
    (9_000_070, "Chilli crab, crab in tomato-chilli gravy (crab meat only)", 120, 14.0, 5.5, 4.5),
    (9_000_071, "Black pepper crab, crab in black pepper sauce (crab meat only)", 130, 15.0, 4.5, 5.5),
    (9_000_072, "Steamed fish with ginger and soy sauce", 92, 17.5, 2.0, 2.0),
    (9_000_073, "Fish head curry, fish head in spiced coconut-tamarind gravy", 100, 12.0, 3.5, 4.5),
    (9_000_074, "Fried crispy squid, battered and deep-fried squid", 200, 13.5, 14.0, 10.0),
    (9_000_075, "Sambal prawns, prawns cooked in sambal chilli paste", 110, 14.0, 5.0, 4.0),
    (9_000_076, "Steamed prawns with garlic", 90, 16.0, 2.0, 2.0),

    # Hawker snacks and sides
    (9_000_080, "Popiah, fresh spring roll with turnip filling", 100, 4.0, 15.0, 3.0),
    (9_000_081, "Popiah skin, thin wheat flour crepe", 200, 5.5, 42.0, 1.0),
    (9_000_082, "Kueh pie tee, crispy pastry cups with turnip filling", 200, 5.0, 28.0, 8.0),
    (9_000_083, "Rojak, fruit and vegetable salad with shrimp paste dressing", 92, 3.0, 12.0, 4.0),
    (9_000_084, "Yong tau foo, stuffed tofu and vegetables in clear soup", 65, 5.5, 8.0, 1.5),
    (9_000_085, "Oyster omelette, orh luak, fried egg with oysters and starch", 160, 7.0, 17.5, 7.5),
    (9_000_086, "Chai tow kway white, carrot cake stir-fried without dark sauce", 140, 3.0, 19.5, 6.0),
    (9_000_087, "Chai tow kway black, carrot cake stir-fried with dark soy sauce", 155, 3.0, 21.0, 7.0),
    (9_000_088, "Goreng pisang, deep-fried banana fritter", 180, 1.5, 27.5, 8.0),
    (9_000_089, "Curry puff, baked pastry with curried potato and egg filling", 260, 5.5, 32.0, 12.5),
    (9_000_090, "Curry puff, fried pastry with curried potato filling", 310, 5.5, 34.0, 17.0),
    (9_000_091, "Spring roll, fried with vegetable filling", 220, 5.0, 27.0, 10.0),
    (9_000_092, "Fried wonton, deep-fried pork and prawn dumpling", 230, 8.0, 25.0, 11.0),
    (9_000_093, "Steamed wonton, pork and prawn dumpling in soup", 112, 7.5, 14.0, 3.0),
    (9_000_094, "Char siu bao, steamed BBQ pork bun", 240, 8.0, 37.0, 7.0),
    (9_000_095, "Har gow, steamed prawn dumpling", 110, 7.0, 14.5, 3.0),
    (9_000_096, "Siew mai, steamed open-topped pork and prawn dumpling", 130, 9.0, 11.5, 5.0),

    # Bak kut teh and soups
    (9_000_100, "Bak kut teh, pork rib herbal broth soup", 90, 10.0, 2.0, 4.5),
    (9_000_101, "Teochew bak kut teh, clear peppery pork rib soup", 80, 10.0, 1.0, 4.0),
    (9_000_102, "Sup tulang, mutton bone marrow soup", 115, 9.0, 3.5, 7.5),

    # Protein mains
    (9_000_110, "Steamed white cut chicken", 140, 22.0, 1.0, 5.5),
    (9_000_111, "Curry chicken, Singaporean-style with potatoes", 130, 12.0, 5.0, 7.5),
    (9_000_112, "Gong bao chicken, kung pao stir-fried chicken with peanuts and chilli", 180, 14.0, 9.0, 10.0),
    (9_000_113, "Sweet and sour pork, deep-fried pork in tomato-pineapple sauce", 205, 11.0, 22.0, 9.0),
    (9_000_114, "Tofu with minced meat, steamed soft tofu in savoury sauce", 120, 9.0, 5.0, 7.0),
    (9_000_115, "Egg tofu, steamed Japanese-style egg custard tofu", 60, 5.0, 4.0, 2.5),

    # Vegetables
    (9_000_120, "Kai lan, Chinese broccoli stir-fried with garlic and oyster sauce", 70, 3.0, 6.0, 4.0),
    (9_000_121, "Bok choy, stir-fried with garlic", 40, 2.0, 5.0, 2.0),
    (9_000_122, "Kang kong belacan, water spinach stir-fried with shrimp paste", 60, 2.5, 5.0, 3.5),
    (9_000_123, "Bean sprouts, stir-fried with salted fish", 55, 3.5, 5.5, 2.5),

    # Drinks
    (9_000_130, "Teh tarik, pulled milk tea with condensed milk", 55, 2.0, 8.5, 1.5),
    (9_000_131, "Kopi, Singapore coffee with condensed milk", 48, 1.0, 6.5, 2.0),
    (9_000_132, "Kopi O, Singapore black coffee with sugar", 20, 0.5, 4.5, 0.0),
    (9_000_133, "Milo, hot malted chocolate drink with condensed milk", 78, 3.0, 11.5, 2.0),
    (9_000_134, "Milo dinosaur, iced Milo with extra Milo powder on top", 95, 3.5, 15.0, 2.5),
    (9_000_135, "Bandung, rose syrup with evaporated milk", 70, 1.5, 14.0, 1.5),
    (9_000_136, "Teh O limau, iced tea with lime and sugar", 30, 0.0, 7.5, 0.0),
    (9_000_137, "Soya bean milk, fresh unsweetened", 45, 3.5, 4.5, 1.5),
    (9_000_138, "Barley water, sweetened", 35, 0.5, 8.5, 0.0),
    (9_000_139, "Sugar cane juice, fresh", 50, 0.0, 12.5, 0.0),

    # Desserts
    (9_000_150, "Ice kachang, shaved ice with red beans, attap seeds and syrup", 100, 1.0, 24.0, 0.5),
    (9_000_151, "Chendol, shaved ice with coconut milk, palm sugar and green rice flour jelly", 130, 1.5, 22.0, 4.5),
    (9_000_152, "Tau huay, silken soy beancurd dessert with light syrup", 55, 3.5, 9.0, 0.8),
    (9_000_153, "Tau suan, mung bean dessert with you tiao crullers", 110, 3.0, 25.0, 0.5),
    (9_000_154, "Bubur cha cha, coconut milk dessert with yam, sweet potato and tapioca pearls", 120, 1.0, 18.5, 5.0),
    (9_000_155, "Orh nee, teochew yam paste with coconut milk and gingko nuts", 210, 2.5, 29.0, 10.0),
    (9_000_156, "Pulut hitam, black glutinous rice dessert with coconut milk", 130, 3.0, 23.5, 3.0),
    (9_000_157, "Ondeh ondeh, pandan glutinous rice ball with palm sugar filling", 270, 3.0, 50.0, 6.5),
    (9_000_158, "Kueh lapis, layered steamed kueh with coconut milk", 260, 3.0, 45.0, 8.0),
    (9_000_159, "Ang ku kueh, red glutinous rice dumpling with mung bean filling", 240, 4.0, 48.0, 4.0),
    (9_000_160, "Pandan cake, light chiffon cake with pandan flavour", 310, 6.0, 44.0, 12.0),
    (9_000_161, "Kueh dadar, pandan crepe roll with coconut filling", 220, 3.0, 32.0, 9.0),

    # You tiao / other
    (9_000_170, "You tiao, deep-fried Chinese crullers (dough fritters)", 340, 7.5, 40.0, 17.0),
    (9_000_171, "Chwee kueh, steamed water rice cake with chai poh topping", 100, 2.0, 20.0, 1.5),
    (9_000_172, "Peanut pancake, min jian kueh with peanut and sugar filling", 280, 7.0, 44.0, 9.0),
    (9_000_173, "Muah chee, glutinous rice balls rolled in peanut sugar", 290, 5.0, 55.0, 6.0),
]


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #

_DDL = """
CREATE TABLE IF NOT EXISTS sg_food (
    fdc_id   INTEGER PRIMARY KEY,
    description TEXT NOT NULL,
    kcal     REAL,
    protein_g REAL,
    carb_g   REAL,
    fat_g    REAL,
    loaded_at TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS sg_food_fts
    USING fts5(description, content='sg_food', content_rowid='fdc_id');
CREATE TRIGGER IF NOT EXISTS sg_food_ai AFTER INSERT ON sg_food BEGIN
    INSERT INTO sg_food_fts(rowid, description) VALUES (new.fdc_id, new.description);
END;
CREATE TRIGGER IF NOT EXISTS sg_food_ad AFTER DELETE ON sg_food BEGIN
    INSERT INTO sg_food_fts(sg_food_fts, rowid, description)
    VALUES ('delete', old.fdc_id, old.description);
END;
"""


def init_sg_db(conn: sqlite3.Connection) -> None:
    conn.executescript(_DDL)


def load_sg_foods(conn: sqlite3.Connection) -> int:
    now = datetime.now(timezone.utc).isoformat()
    rows = [
        (fdc_id, desc, kcal, protein_g, carb_g, fat_g, now)
        for fdc_id, desc, kcal, protein_g, carb_g, fat_g in SG_FOODS
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO sg_food "
        "(fdc_id, description, kcal, protein_g, carb_g, fat_g, loaded_at) "
        "VALUES (?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    # INSERT OR REPLACE bypasses the AFTER INSERT trigger for existing rows.
    conn.execute("INSERT INTO sg_food_fts(sg_food_fts) VALUES('rebuild')")
    conn.commit()
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description="Load Singapore hawker food data into SQLite")
    ap.add_argument("--db", default="calories.db", help="SQLite DB path")
    ap.add_argument("--fresh", action="store_true",
                    help="Drop and recreate sg_food tables before loading")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)

    if args.fresh:
        print("--fresh: dropping sg_food tables ...")
        conn.executescript(
            "DROP TABLE IF EXISTS sg_food_fts;"
            "DROP TABLE IF EXISTS sg_food;"
        )
        conn.commit()

    init_sg_db(conn)
    n = load_sg_foods(conn)
    count = conn.execute("SELECT COUNT(*) FROM sg_food").fetchone()[0]
    conn.close()
    print(f"Loaded {n} SG foods. Total in sg_food: {count} ({args.db})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
