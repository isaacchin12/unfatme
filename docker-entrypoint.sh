#!/bin/sh
set -e
case "${TELEGRAM_BOT_TOKEN:-}" in
    *[![:space:]]*) ;;
    *) echo "TELEGRAM_BOT_TOKEN is required" >&2; exit 1 ;;
esac
if [ -n "${WEBAPP_DEV_USER:-}" ]; then
    echo "WEBAPP_DEV_USER is only supported by dev_server.py" >&2
    exit 1
fi
DB="${CALORIE_DB_PATH:-calories.db}"
SEED="${FOOD_REFERENCE_DB_PATH:-/app/food_reference.db}"
PYTHONPATH="$(dirname "$0")${PYTHONPATH:+:$PYTHONPATH}" python -c \
    'import sys, usda_local; usda_local.ensure_distinct_db_paths(sys.argv[1], sys.argv[2])' \
    "$DB" "$SEED"
if [ ! -f "$DB" ]; then
    mkdir -p "$(dirname "$DB")"
    if [ -f "$SEED" ]; then
        echo "Seeding food DB from baked copy ($SEED -> $DB)..."
        cp "$SEED" "$DB"
    else
        echo "No baked DB found, building via usda_loader.py (~210MB download)..."
        python usda_loader.py --db "$DB"
        python sg_loader.py --db "$DB"
    fi
fi

exec uvicorn api:app --host 0.0.0.0 --port "${PORT:-8000}"
