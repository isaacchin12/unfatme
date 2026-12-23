# How UnfatMe calculates calories

The diagram follows a meal photo through a fresh analysis. SQLite caches `bbox`
and `photo_index` with the analysis draft. Confirmed meal items store macros and
food details. See [photo analysis and retries](../README.md#photo-analysis-and-retries)
for when UnfatMe reuses a draft.

For a database match, the app calculates each macro as `USDA-or-SG per-100g value x
grams / 100`. The fallback tier can estimate per-100g values and flags those
estimates for review.

The same vision model reads nutrition labels. The app scales the printed values
by servings. Text meal parsing skips vision. See the defaults and overrides in
the [model settings](../README.md#3-environment-variables).

When you type a food name while editing a draft at the free limit, the Mini App
uses the top local database match if available. Enter macros in the Mini App for
foods without a match. The bot keeps the typed name and portion as a manual item.

```mermaid
flowchart TD
    Photo["Meal photo (bytes)"]

    subgraph S1["Stage 1 — Vision detection (detect_foods)"]
        direction TB
        Vision["Vision model via OpenRouter (VISION_MODEL)<br/>VISION_PROMPT"]
        Scale["Scale-reference anchoring<br/>'26cm plate / fork / hand'<br/>(prompt hint, not geometry)"]
        Out1["Per food: name, portion_g,<br/>confidence, cooking_method, box_2d<br/><b>NO calories</b>"]
        Parse["_parse_detected<br/>box_2d 0..1000 → bbox [x,y,w,h]"]
        Oil["_inject_cooking_oil<br/>frying detected → add veg oil<br/>pan 7g / deep-fried 15g"]
        Merge["Album merge (_merge_detected)<br/>same food across frames → sum grams"]
        Vision --> Scale --> Out1 --> Parse --> Oil --> Merge
    end

    Photo --> Vision
    Merge --> Resolve

    subgraph S2["Stage 2 — Resolve each food (resolve_item, 4-tier)"]
        direction TB
        Resolve["For each DetectedFood"]
        T1["Tier 1: combined_search FTS<br/>Rank SG and USDA hits together"]
        Match["match_food uses MATCH_MODEL<br/>{index, confidence}<br/>gate: conf ≥ 0.35"]
        T1b["Tier 1b: broadened query<br/>strip parentheticals + leading word"]
        T2["Tier 2: live USDA API (fallback)"]
        T3["Tier 3: estimate_macros_llm uses MATCH_MODEL<br/>Per-100g estimates, Atwater-checked"]
        T4["Tier 4: unmatched (kcal = 0)"]
        Resolve --> T1 --> Match
        Match -- "no good match" --> T1b --> T2 --> T3 --> T4
    end

    subgraph DATA["Food datasets (local SQLite, per-100g)"]
        direction TB
        SG["SG hawker table (sg_food + FTS)<br/>fdc_id 9,000,001+<br/>HPB-derived, curated as-served"]
        USDA["USDA FoodData Central (usda_food + FTS)<br/>Foundation + SR Legacy + FNDDS<br/>Branded deliberately skipped"]
        Nut["Nutrients kept: kcal 1008, protein 1003,<br/>fat 1004, carb 1005, fiber 1079"]
        SG --- Nut
        USDA --- Nut
    end

    T1 -. searches .-> SG
    T1 -. searches .-> USDA
    Match -. reads per-100g row .-> DATA

    Match -- "match ≥ 0.35" --> Calc

    Calc["<b>Deterministic macro math</b><br/>macro = per100[x] x portion_g / 100<br/>conf = vision_conf x match_conf"]
    T3 --> Calc

    Calc --> Draft["DRAFT MealEstimate<br/>totals = sum of items"]

    subgraph REVIEW["Review the meal draft"]
        direction TB
        NR["needs_review — flag low-conf /<br/>estimate / unmatched items"]
        Corr["Adjust portions, swap, add or remove items, or set your share<br/>apply_correction: fdc_id > new_food > portion_g<br/>(portion-only re-scales, no lookup)"]
        NR --> Corr
    end

    Draft --> NR
    Corr -- "user edits, re-scale" --> Draft

    Draft --> Confirm["User confirms after resolving unmatched items<br/>and keeping at least one item"]
    Confirm --> Log["consumption_tracker.log_consumption<br/>+ content-addressed image store<br/>+ SGT local_date"]
    Log --> DB[("SQLite: meals + meal_items")]
```
