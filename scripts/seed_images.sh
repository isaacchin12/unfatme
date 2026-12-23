#!/bin/sh
# One-time script: upload local meal_images/ to the deployed image store via the
# /admin/seed-images endpoint. Run from the project root after deploying.
#
# Usage:
#   ADMIN_TOKEN=your_token API=https://your-app.up.railway.app ./scripts/seed_images.sh

API="${API}"
TOKEN="${ADMIN_TOKEN}"

if [ -z "$API" ]; then
    echo "Error: API is not set (e.g. API=https://your-app.up.railway.app)"
    exit 1
fi

if [ -z "$TOKEN" ]; then
    echo "Error: ADMIN_TOKEN is not set"
    exit 1
fi

ok=0
fail=0

find meal_images -type f | while read f; do
    rel="${f#meal_images/}"
    result=$(curl -sS -w "\n%{http_code}" -X POST "$API/admin/seed-images" \
        -H "Authorization: Bearer $TOKEN" \
        -F "image=@$f" \
        -F "rel_path=$rel")
    code=$(echo "$result" | tail -1)
    if [ "$code" = "200" ]; then
        echo "  OK  $rel"
    else
        echo "  FAIL $rel (HTTP $code)"
    fi
done
