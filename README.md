# UnfatMe

UnfatMe estimates calories and nutrients from a meal photo or description. Review the estimate before logging the meal in Telegram, or open the Mini App to see your history and edit your goals.

**[Try it in Telegram](https://t.me/unfatme_bot)**. Tap **Start**, then send a photo of your meal. You get **40 free photo scans**. Text analysis and some AI-assisted edits draw from the same lifetime allowance. Send `/usage` to check your balance.

Calorie, nutrient, and goal numbers are estimates. UnfatMe does not provide medical advice.

[Privacy policy](https://calorie-tracker-bot-production-75f7.up.railway.app/privacy) · [Report a bug or suggest a change](https://github.com/isaacchin12/unfatme/issues) · [Contact @thunder_chin on Telegram](https://t.me/thunder_chin)

## Run your own copy

Use Python 3.12. Create a Telegram bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and get an [OpenRouter API key](https://openrouter.ai/keys) with credit available.

```bash
git clone https://github.com/isaacchin12/unfatme.git
cd unfatme
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Set `TELEGRAM_BOT_TOKEN` and `OPENROUTER_API_KEY` in `.env`, then run `python bot.py`. Open your new bot in Telegram, tap **Start**, and send a meal photo. The bot initializes its database from the bundled food reference on first run.

See [self-hosting](#self-hosting) to run the bot and Mini App together over HTTPS, or [local setup](#local-setup) to preview the Mini App on your computer.

## How meal estimates work

For meal photos, the vision model identifies foods and estimates portions in grams. UnfatMe scales per-100g values from USDA or Singapore hawker data and flags any model-generated macro estimate for review. For nutrition label photos, the vision model reads the printed values and UnfatMe scales them by the number of servings.

## Open the Mini App and edit goals

The bot handles commands, meal messages and review buttons only in private chats. Send `/start` or `/help` and tap **Start setup** or **Open UnfatMe** in the follow-up message. You can also tap **Open app** in the chat menu or on a meal review or confirmation.

If the welcome screen appears, tap **Set up my goals** to enter body stats and adjust the suggested targets before saving. Tap **Skip goal setup** to keep your current targets. The last step explains how to log meals and shows the total allowance if free scans are available. Tap **Go to Today** to finish. Accounts with saved goals or logged meals skip setup.

The calorie estimate starts with the Mifflin-St Jeor resting energy equation, then accounts for activity and your aim. [Original equation](https://pubmed.ncbi.nlm.nih.gov/2305711/)

In the app, tap **Edit goals** on Today or Goals to change calories, protein, carbs, fat, or fiber. In chat, send `/goals` or tap **🎯 Goals** on the chat keyboard to see your targets. Tap **Edit goals** below the reply to open the Goals tab directly. To update targets in chat, use `/setgoals <kcal> <protein> <carb> <fat> [fiber]`. Leave out fiber to keep its current value.

---

## Architecture

See the [calculation flow](docs/CALCULATION_FLOW.md) for the detection, food resolution, and confirmation stages.

---

## Tech stack

| Layer | Technology |
|---|---|
| Vision and nutrition label OCR | OpenRouter ([`VISION_MODEL`](#3-environment-variables)) |
| Food matching, text meal parsing, and macro fallback | OpenRouter ([`MATCH_MODEL`](#3-environment-variables)) |
| Backend API | FastAPI + asyncio |
| Bot | python-telegram-bot with album batching and inline keyboards |
| Food database | USDA FoodData Central (Foundation + SR Legacy + FNDDS) + Singapore hawker table, local SQLite FTS5, offline-first |
| Frontend | React + Vite + TypeScript (Telegram Mini App SDK) |
| Storage | SQLite (meals, goals, saved meal templates) + content-addressed filesystem (photos) |
| Auth | Telegram `initData` HMAC-SHA256 validation server-side |
| Deploy | Docker + Railway + persistent volume |
| Tests | pytest and Vitest |

---

## Project structure

```
calorie_pipeline.py     Core of the system. Two-stage pipeline: vision detection,
                        multi-tier food resolution, confirmation/correction API.
                        Includes apply_correction(), add_item(), remove_item(),
                        effective_estimate() (meal splitting), format_goal_progress().

analysis.py             Shared analysis cache and quota handling for both channels.
model_usage.py          OpenRouter model and cost tracking for each action.
consumption_tracker.py  Meal log, daily/weekly rollups, user goals, saved meals,
                        content-addressed image store and audit log.

api.py                  FastAPI: /api/detect, /api/confirm, /api/today,
                        /api/history (week-over-week trends), /api/goals,
                        /api/meal/{id}, /api/saved-meals, and /privacy.

bot.py                  Telegram handler: photo/album/text estimation,
                        review/correction keyboard flow, all slash commands.
                        Album debounce batches multi-photo messages into one meal.

food_reference.db       Bundled SQLite food reference.

usda_loader.py          One-time ETL: downloads USDA datasets,
                        extracts 5 nutrients, builds local SQLite FTS5 index.

usda_local.py           Offline FTS5 search with identical signature to the
                        live API path (one-line swap at startup).

sg_loader.py / sg_local.py
                        Singapore hawker food dataset (HPB-derived) and its
                        local search implementation.

webapp_auth.py          Telegram initData HMAC validation (server-side).

webapp/src/screens/     TodayScreen, CaptureScreen, DetectScreen (bbox overlay),
                        ReviewScreen, WallScreen, TrendsScreen, MealScreen,
                        GoalsEditScreen, SavedMealsScreen, SavedMealEditScreen.
```

---

## Key design decisions

**Why two stages?** The model estimates what's on the plate, then the resolution stage scales the matched food's nutrition values by portion size. Using a reference record for matched foods keeps the calorie calculation independent of the vision model.

**Why offline-first?** The bundled SQLite database lets food searches use a local FTS5 index. The live USDA API is a fallback for edge cases; the LLM macro estimate tier is a last resort and is flagged as such to the user.

**Why Singapore hawker data?** A curated table adds dishes like chicken rice, char kway teow, and laksa, with per-100g values for the dishes as served.

**Why content-addressed image storage?** UnfatMe saves attached photos when you confirm a meal with food items. Identical photo bytes share a file even if you log them in different months. SQLite holds each photo's relative path and SHA-256 hash. Mount the photo directory on persistent storage to keep your photo history across redeployments.

**Who can see a meal?** Today, Trends, meal history and the photo wall use the Telegram account verified by the server. An image requires a matching meal owned by that account. Deleting a meal removes that link. The shared file, cached draft and audit history can remain after deletion.

**Food preferences.** The Mini App can favor a match based on how often you logged it for the same detected food name.

**Async processing.** Detection and meal logging run synchronous database and model work in worker threads so the API can serve requests while the bot polls.

### Photo analysis and retries

The bot and Mini App share a cache of unedited photo drafts with food items. To reuse a draft, send identical photo bytes from the same Telegram account. For an album, send the same photos in the same order. A cache hit skips the analysis model calls and uses no free slot, even after you reach the limit.

Empty detections return the reserved slot. If a photo comes back empty, retry it or add food manually in the Mini App and confirm to keep the photos with your meal. Failed scans also return the slot unless a Mini App scan has already streamed macro results.

Today, Capture and the bot's `/usage` command show your remaining scans. The bot also shows the balance after a successful photo analysis and when it refuses a photo at the limit.

A fresh photo analysis uses one slot, including when you scan an album. Text meal analysis and model-assisted lookups during draft edits, meal confirmation, or saving and logging saved meals share the same budget. Confirming a photo or text draft in the Mini App uses no additional slots when you keep the analysed foods. At the limit, you can still log meals manually in the Mini App and view your history.

The Mini App API accepts up to three photos per upload, with a limit of 20 MiB per photo and 30 MiB for all photos combined.

---

## Local setup

To preview the Mini App, install the Python dependencies as shown in [run your own copy](#run-your-own-copy). Install Node.js 24 and npm, then run the two development servers.

```bash
# First terminal, from the repo root
python dev_server.py
# Second terminal, from the repo root
npm --prefix webapp ci
npm --prefix webapp run dev
```

Open `http://127.0.0.1:5173`. Both development servers bind to loopback. The API launcher uses a temporary meal database and photo directory and starts without polling Telegram or requiring a bot token. Set `OPENROUTER_API_KEY` to try AI analysis. For regular API and bot operation, use the [self-hosting settings](#self-hosting). If you run FastAPI directly, build the Mini App with `npm --prefix webapp run build` before starting `uvicorn api:app`.

### Database startup

The repository ships `food_reference.db` with USDA and Singapore hawker reference tables only. Startup refuses to proceed if `CALORIE_DB_PATH` and `FOOD_REFERENCE_DB_PATH` point to the same file, including through a symbolic link or hard link. Set `CALORIE_DB_PATH` to a separate writable path for meals, goals, saved meals, and usage records. Keep the runtime database and meal photos outside published source.

When the runtime database path (normally the gitignored `calories.db`) is missing, startup copies the seed and creates empty user tables in the runtime copy.

If the runtime database already exists, startup skips the seed copy and preserves existing user records. If its USDA search index is missing or empty, load it with `python usda_loader.py --db calories.db`, substituting your runtime path. Docker runs both food loaders for a missing runtime database when the seed is unavailable.

Use these commands to rebuild `food_reference.db` from the USDA datasets and the curated Singapore hawker list.

```bash
python usda_loader.py --db food_reference.db --fresh
python sg_loader.py --db food_reference.db --fresh
```

---

## Self-hosting

The Docker build compiles the Mini App into the image. FastAPI serves it and runs the Telegram bot in polling mode. Use a public HTTPS URL to open the Mini App inside Telegram. The bot itself uses polling and needs no webhook.

Before you share your bot, replace the bot, contact, and hosting details in [privacy.html](privacy.html), and check its statements against your own setup.

### 1. Create credentials

1. **Telegram bot token (`TELEGRAM_BOT_TOKEN`).** Message [@BotFather](https://t.me/BotFather) on Telegram, send `/newbot`, choose a display name and username, and copy the HTTP API token.
2. **OpenRouter API key (`OPENROUTER_API_KEY`).** Sign in at [openrouter.ai/keys](https://openrouter.ai/keys), create an API key with credit available, and copy it. Both vision detection and food candidate matching route through OpenRouter.

### 2. Choose free-tier limit and owner settings

UnfatMe tracks per-user AI analysis usage in SQLite (`user_usage`) across both chat and the Mini App.

- **Private or personal instance.** Set `OWNER_USER_ID` to exempt your Telegram account from the free analysis limit.
- **Public or shared instance.** Set `FREE_ANALYSIS_LIMIT` to cap lifetime analyses per Telegram user. See [photo analysis and retries](#photo-analysis-and-retries) for what counts against the limit.
- **Owner contact and stats.** Set `OWNER_CONTACT` (for example `@yourhandle` or `https://t.me/yourhandle`) to include a contact prompt in the limit-reached message. Set `OWNER_USER_ID` to your numeric Telegram user ID to unlock `/stats` and exclude your account from the usage totals it reports.

Send owner commands in a private chat with the bot. `/audit` shows the ten most recent actions and totals by Telegram user, including the owner. `/audit csv` sends the full event history. Treat the export as private user data.

The append-only audit log in the runtime database tracks analysis activity, logged and saved meal changes, goal changes, and access to owner reports. The `meals` total in `/audit` counts meal log events recorded since auditing began. Completed analyses include empty detections, so their count can differ from the free slots used.

In the CSV, `meal_id` refers to a saved meal for `saved_meal_*` actions and a logged meal for other actions with a meal ID. Cost is the sum of amounts OpenRouter reported for that action. A blank cost means no amount was reported. Cache hits have zero cost. The export includes user IDs and photo hashes where applicable. The log excludes photo bytes, prompts, meal contents and API keys.

<a name="environment-variables"></a>

### 3. Environment variables

| Variable | Required | Default | Notes |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Yes, except for the Mini App preview | -- | Bot token from @BotFather. Normal API startup rejects a missing or blank token even with polling disabled. |
| `OPENROUTER_API_KEY` | For the bot and AI analysis | -- | Authenticates OpenRouter calls |
| `CALORIE_DB_PATH` | No | `calories.db` | Writable SQLite path for the running app. See [Database startup](#database-startup). |
| `FOOD_REFERENCE_DB_PATH` | No | `food_reference.db` beside the Python modules | SQLite seed path. See [Database startup](#database-startup). |
| `MEAL_IMAGE_ROOT` | No | `meal_images` | Directory for content-addressed meal photos (`YYYY/MM/<sha256>.<ext>`) |
| `WEBAPP_URL` | No | -- | Public HTTPS URL of the app. Enables the [Mini App launch buttons](#open-the-mini-app-and-edit-goals) and points the bot's privacy link to `/privacy` on that host. |
| `FREE_ANALYSIS_LIMIT` | No | `40` | Lifetime free AI analyses per Telegram user across bot and Mini App |
| `OWNER_CONTACT` | No | -- | Telegram `@handle` or `https://t.me/...` link shown when a user hits `FREE_ANALYSIS_LIMIT` |
| `OWNER_USER_ID` | No | -- | Owner's numeric Telegram user ID. See [owner settings](#2-choose-free-tier-limit-and-owner-settings). |
| `LOCAL_TZ_OFFSET_HOURS` | No | `8.0` | Hours offset from UTC for daily date rollups |
| `DAY_START_HOUR` | No | `5` | Local hour (0-23) when a new tracking day begins |
| `VISION_MODEL` | No | `google/gemini-3.1-flash-lite` | Photo and nutrition label model override |
| `MATCH_MODEL` | No | `google/gemma-4-26b-a4b-it` | Matching, text meal parsing, and macro estimation fallback model override |
| `LLM_MACRO_FALLBACK` | No | `1` | Set to `0` to disable Tier 3 LLM macro estimation |
| `USDA_FDC_API_KEY` | No | `DEMO_KEY` | Live USDA FoodData Central API key for Tier 2 network fallback |
| `LOG_LEVEL` | No | `INFO` | Python log level. See [Debugging resolution](#debugging-resolution). |
| `WEBAPP_DEV_USER` | No | `1` in the preview | Positive synthetic user ID for `dev_server.py`. Unset this for normal API or Docker startup. |
| `DISABLE_BOT_POLLING` | Dev only | -- | Set to `1` locally when another instance is already polling the same bot token |
| `ADMIN_TOKEN` | No | -- | Shared token for `scripts/seed_images.sh`. Set it on the deployment and the uploader to use the script. The script sends it as a bearer token in the `Authorization` header. |

### 4a. Run with Docker

Mount a persistent host directory at `/data` so user meals, goals, usage records, and meal photos survive container restarts:

```bash
docker build -t unfatme .

mkdir -p ./unfatme-data
docker run -d \
  --name unfatme \
  --restart unless-stopped \
  -p 8000:8000 \
  -v "$(pwd)/unfatme-data:/data" \
  -e TELEGRAM_BOT_TOKEN="your_bot_token" \
  -e OPENROUTER_API_KEY="your_openrouter_key" \
  -e CALORIE_DB_PATH="/data/calories.db" \
  -e MEAL_IMAGE_ROOT="/data/meal_images" \
  -e FREE_ANALYSIS_LIMIT="40" \
  -e OWNER_CONTACT="@yourhandle" \
  -e OWNER_USER_ID="123456789" \
  unfatme
```

If you put the container behind an HTTPS reverse proxy (Caddy, Nginx, Cloudflare Tunnel), pass `-e WEBAPP_URL="https://your-domain.example"` as well.

### 4b. Deploy on Railway

1. Fork or push this repository to GitHub, create a new Railway project, and deploy from the repository (Railway builds the root `Dockerfile` automatically).
2. Attach a Railway Volume to the service mounted at `/data`.
3. Add the service variables:
   - `TELEGRAM_BOT_TOKEN`
   - `OPENROUTER_API_KEY`
   - `CALORIE_DB_PATH=/data/calories.db`
   - `MEAL_IMAGE_ROOT=/data/meal_images`
   - Optional: `FREE_ANALYSIS_LIMIT`, `OWNER_CONTACT`, `OWNER_USER_ID`, `LOCAL_TZ_OFFSET_HOURS`, `DAY_START_HOUR`
4. Generate a public domain in Railway networking settings (`https://<your-service>.up.railway.app`), then set `WEBAPP_URL` to that full `https://` URL.

---

## Running tests

```bash
python -m pytest -q
npm --prefix webapp ci
npm --prefix webapp test
npm --prefix webapp run build
```

The backend and bot tests cover meal corrections, image deduplication, day boundaries, deletion and ownership, goal updates, keyboard rendering, and Telegram's 64-byte callback data limit. The web tests cover draft editing, navigation, goals, and scan limits.

---

## Debugging resolution

The `calorie.resolve` logger records resolution outcomes at INFO, such as `Food resolved via local` or `No food match`. During a scan, the API sends per-food calorie updates to the requesting user in the detection stream. API access logs omit query strings.

---

## License

MIT. See [LICENSE](LICENSE).

## Export a public snapshot

After committing the release, run `python scripts/public-export.py /path/to/new-directory` from the source checkout with the project dependencies installed. Choose a destination that does not exist and is outside the source worktree. The exporter copies allowlisted files from `HEAD` and fails if a JPEG in the snapshot carries GPS EXIF. The export omits Git history, internal planning and design handoff files, meal photos and the runtime database. It includes the shipped food reference database.

Review and secret-scan the exported directory before publishing it.
