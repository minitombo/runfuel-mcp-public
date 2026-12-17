# RunFuel

## About RunFuel

**RunFuel is an Android-first training, nutrition and recovery app** that brings Garmin activity and wellness data together with your MyFitnessPal diary and coaching tools. The self-hosted MCP server is an optional companion for Claude and other remote MCP clients.

> **Self-hosting only:** RunFuel handles fitness, nutrition, account credentials, and potentially precise GPS data. Deploy your own copy and use your own accounts, Vercel project, and Upstash Redis database. Never connect a fork to another person's credentials or database.

## Features

- **Primary Android app:** Flutter client for daily training, nutrition, sleep/recovery and coaching, with a local data cache and manual sync.
- Combines selected Garmin and MyFitnessPal read/write tools behind one optional remote MCP endpoint, with separate permissions and operation-level safeguards.
- Uses OAuth for MCP clients that support remote MCP OAuth.
- Uses Upstash Redis for OAuth state and tokens, rate limiting, and encrypted managed credentials.
- Gives each RunFuel OAuth principal its own isolated MyFitnessPal connection and encrypted credential record.
- Supports per-user MyFitnessPal sign-in in **native mode** (the default). Renewable credentials are stored encrypted and refreshed as required. This relies on reverse-engineered MyFitnessPal mobile identity endpoints, not an official public API, and may change without notice.
- Retains an optional deployment-wide `MFP_AUTH_MODE=cookie` compatibility mode. Cookie-mode connections are also isolated per principal; never share a session cookie.
- Exposes bounded MyFitnessPal diary reads and supported, permission-gated MyFitnessPal write operations, alongside Garmin reads and supported Garmin changes. Every write is subject to OAuth write scope, per-provider permissions/mode, the master safety switch, and idempotency and verification controls.
- Supports MyFitnessPal saved-recipe discovery, read-only serving-scaled nutrition previews, and explicitly approved recipe-to-diary logging as one private custom food. Available calories, protein, carbohydrates, fat, fibre and sugar are carried through; uncertain provider outcomes are flagged to prevent blind retries.
- Supports read-only meal nutrition previews from Claude-extracted photo or text ingredients. Each ingredient carries its exact quantity and nutrition values with provenance (`mfp_catalogue`, `food_label`, or `estimated`); totals are scaled by batch servings, and missing fibre/sugar remain unknown rather than being silently treated as zero. The preview does not write to MyFitnessPal; the existing explicitly approved quick-add tool is used only after review.
- Uses Garmin as the source of truth for activity and step data; MyFitnessPal exercise tools are excluded.
- Supports structured Garmin workouts: build and validate running-plan sessions, save drafts, upload, read, edit, schedule, unschedule, delete, and request delivery to a selected Garmin device. See [the RunFuel workout workflow and Garmin limitations](docs/RUNFUEL_WORKOUTS.md); physical watch sync still needs confirmation on the device.
- Bounds MyFitnessPal history requests to 7 days by default and a maximum of 31 days per request.
- Includes a mobile-friendly `/settings` page for securely managing deployment credentials.
- Uses Google Gemini for in-app AI answers with the user's own Google AI Studio API key; retains reviewed ChatGPT handoff and structured coaching-history export.
- Removes known identity fields and detailed GPS coordinates from routine activity responses. GPS tracks are retrieved only when explicitly requested for a selected activity, sampled to at most 2,000 points, and processed in memory.

## Start here

- **[Android app setup](app/README.md)** — install, connect Garmin/MyFitnessPal, and use the app.
- **[AI options and setup](app/AI_OPTIONS.md)** — Gemini key setup, ChatGPT export, privacy and chat archives.
- **[Self-hosting guide](docs/SELF_HOSTING.md)** — setup for GitHub, Vercel, Upstash Redis, credentials, and Claude.
- [Privacy and data minimization](PRIVACY.md)
- [Security policy](SECURITY.md)
- [Contributing](CONTRIBUTING.md)
- [MIT License](LICENSE)

## Fork and deploy your own RunFuel instance

RunFuel is source code you host yourself — this repository is not a shared hosted service. A fork gives you your own codebase; you must supply your own hosting, database, provider credentials and accounts.

### What you need

- A GitHub account to fork this repository.
- A Vercel account to host the MCP backend.
- An Upstash Redis database dedicated to your RunFuel deployment.
- Your own Garmin and MyFitnessPal accounts.
- For the default MyFitnessPal native sign-in mode, your own server-side native client ID and secret. See the self-hosting guide for the supported alternatives.
- Claude or another client that supports remote MCP with OAuth, if you want to use the MCP server.

### Quick deployment

1. **Fork this repository** to your own GitHub account or organisation.
2. **Create an Upstash Redis database** and keep its REST URL and token private.
3. **Import your fork into Vercel.** Deploy from your fork, not from another person's deployment.
4. **Add your own environment variables** in Vercel → Settings → Environment Variables. At minimum, configure `RUNFUEL_BASE_URL`, a strong unique `RUNFUEL_OAUTH_PASSWORD`, `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN`. Add your own `GARMIN_PERSONAL_API_KEY` and, for native MyFitnessPal sign-in, `MFP_NATIVE_CLIENT_ID` and `MFP_NATIVE_CLIENT_SECRET`. The full variable list and authentication options are in the [self-hosting guide](docs/SELF_HOSTING.md).
5. **Redeploy** after setting the environment variables. Open `https://YOUR-DOMAIN/health` to check that the service responds, then open `https://YOUR-DOMAIN/settings` and sign in with username `admin` and your OAuth password. Add or verify your provider credentials there.
6. **Connect your MCP client** to `https://YOUR-DOMAIN/mcp` and complete the OAuth flow using your own deployment password.
7. **Optionally install the Android app.** Build it from the included source using the [Android build guide](app/BUILD.md), then enter your own backend's base URL in the app (without `/mcp`).

For the complete walkthrough — including Upstash setup, native and cookie-based MyFitnessPal connection, Android setup, privacy and updates — follow **[Self-hosting RunFuel](docs/SELF_HOSTING.md)**.

> **Important — writes are enabled by default.** New RunFuel accounts currently start with Garmin and MyFitnessPal read/write permissions enabled, both write modes set to `always`, and the global write switch on. This means an explicitly invoked write or deletion can run without an additional RunFuel approval prompt. Review the integration settings and change either provider to `ask` or `never` before connecting real accounts if you want an approval step or read-only access. MyFitnessPal-to-Garmin nutrition sync is off by default. RunFuel does not initiate writes by itself; a write tool must still be explicitly called.

> **Keep your installation separate.** Use your own Vercel project, Redis database, Garmin/MFP credentials, OAuth password and Android signing key. Never copy credentials, tokens, cookies, environment variables or database details from another RunFuel installation. Do not commit secrets to your fork.

## Architecture

```text
Claude (or another remote MCP client)
              |
         HTTPS + OAuth
              |
     Your Vercel deployment
              |
       RunFuel MCP server
          /         \
       Garmin     MyFitnessPal
              |
       Your Upstash Redis
```

Each operator supplies their own deployment credentials. Each OAuth authorization has a separate RunFuel principal and MyFitnessPal connection. A fork must use its own Vercel project, Redis database, and upstream accounts.

## Endpoints

Replace `YOUR-DOMAIN` with the stable HTTPS domain of your own deployment:

| Purpose | Endpoint |
| --- | --- |
| Remote MCP (Claude connector) | `https://YOUR-DOMAIN/mcp` |
| Health check | `https://YOUR-DOMAIN/health` |
| Credential manager | `https://YOUR-DOMAIN/settings` |
| Android app backend (base URL) | `https://YOUR-DOMAIN` |
| Android selected-day sync | `https://YOUR-DOMAIN/api/mobile/sync?date=YYYY-MM-DD` |

The Android app source and build workflow are included in this repository under `app/`. Enter your own backend base URL in RunFuel (do not add `/mcp`); the app's mobile sync endpoint requires its valid RunFuel OAuth bearer token. The optional `date` parameter accepts a past or current date in `YYYY-MM-DD` format; when omitted, the server uses the current New Zealand date. The response includes Garmin running data for the seven-day window ending on the selected date, that day's Garmin wellness metrics, and the MyFitnessPal diary for that exact date. Invalid and future dates are rejected.

The health endpoint confirms that the service responds; it does not validate Garmin or MyFitnessPal account connections.

## Android app and AI setup

The Android app is the primary day-to-day RunFuel client. It shows the selected day separately from the shared reporting period on Home, Food and Training. Period summaries support **Total** and **Daily avg** for 7 days, 14 days, 4 weeks and 90 days. Missing diary records are excluded rather than counted as zero.

In-app coaching uses Google Gemini with your own Google AI Studio API key. The standard/default is **Gemini 3.5 Flash-Lite** (`gemini-3.5-flash-lite`) for quick daily reviews; Google does not list a Gemini 3.6 Flash-Lite model ID. **Gemini 3.6 Flash** is the next capability option and **Gemini 3.8 Flash** is the most advanced option in RunFuel. Google's lifecycle documentation lists Gemini 3.6 Flash for retirement on 19 November 2026, so check the [live model list](https://ai.google.dev/gemini-api/docs/models) before relying on it. RunFuel also retains a reviewed ChatGPT handoff and structured coaching-history export. Local/offline generative AI and downloadable Gemma models have been removed.

**Optional Google Gemini API key:** [Open Google AI Studio — API keys](https://aistudio.google.com/app/apikey).

To enable online Gemini, create your own key at that link, then open **AI Coach → Coaching tools → Configure Gemini API key** in RunFuel. The app checks that the key can reach Google's API; this connection indicator is separate from the RunFuel backend health check. The key is stored in Android secure storage and the phone calls Google's Gemini API directly after you review and approve the data-sharing preview. It is not a Vercel environment variable and is not routed through the RunFuel backend. Read [AI_OPTIONS.md](app/AI_OPTIONS.md), including Google's unpaid-tier privacy and billing notes, before sending personal information.

To build or download the Android app, follow [app/BUILD.md](app/BUILD.md) and the **Build RunFuel Android APK** workflow in GitHub Actions.

## Security essentials

- New accounts using the root Vercel backend default to Garmin and MyFitnessPal read/write permissions ON, both provider write modes set to `always`, and the global write switch ON. Account owners can change these settings or disable writes at any time. `always` removes RunFuel's per-operation approval prompt; it does not cause unsolicited writes. A write tool must still be explicitly invoked. This includes destructive operations such as deletions, so check the target and arguments carefully. MyFitnessPal → Garmin nutrition sync remains OFF by default.

- Never commit `.env`, API keys, MyFitnessPal cookies, OAuth passwords, Redis tokens, access tokens, or real user data.
- Store deployment secrets in your own Vercel Environment Variables. Keep `.env.example` placeholders only.
- Treat MyFitnessPal passwords, renewable tokens, and session cookies as account secrets. Never paste them into source code, GitHub, screenshots, or AI chat.
- Keep `RUNFUEL_OAUTH_PASSWORD` and `UPSTASH_REDIS_REST_TOKEN` stable while managed credentials are stored. The default encryption key is derived from these values. Changing either may require credentials to be entered again; see the self-hosting guide before rotating them.
- GPS coordinates can reveal sensitive locations. Only connect accounts you own or have permission to access, and review [PRIVACY.md](PRIVACY.md).
- RunFuel filters known identity fields, but key-based filtering cannot guarantee anonymity if upstream APIs change. Review responses and dependencies after updates.

## Upstream projects and attribution

RunFuel builds on the following projects by **Mason-Levyy**:

- [Garmin Personal MCP](https://github.com/Mason-Levyy/garmin-personal-mcp)
- [MyFitnessPal MCP](https://github.com/Mason-Levyy/myfitnesspal-mcp)

Thanks to Mason-Levyy for the upstream work. RunFuel is a separate integration project and does not claim authorship of those projects. Preserve their licence notices when redistributing. RunFuel's own contributions are licensed under the MIT License; see [LICENSE](LICENSE).

## Development and tests

Python 3.12 is required by the Garmin dependency. To run the automated tests locally:

```bash
python -m venv .venv
# Activate the virtual environment, then:
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

For deployment setup, environment variables, MyFitnessPal connection modes, and Claude authorization steps, follow the [self-hosting guide](docs/SELF_HOSTING.md).


### Future development

Garmin badge and challenge tracking is parked for a future release. It is not exposed by the current MCP server because the pinned Garmin client does not provide the required badge methods. This keeps the active tool surface aligned with supported provider operations.

### Claude meal photo and text workflow

Claude owns the intelligence in this workflow. RunFuel is the MyFitnessPal bridge: it exposes catalogue lookups, validates the structured nutrition Claude supplies, and performs the approved diary write. It does not attempt to recognise foods in images or independently invent nutrition values.

For a meal photo or written description, Claude should:

1. Identify the foods and likely ingredients, estimate quantities, and state any material assumptions. Ask a short clarification only when uncertainty would materially change the entry.
2. When a catalogue match is useful, use `mfp_search_foods` to find candidate MyFitnessPal foods and `mfp_get_food` to inspect the chosen item's nutrition and serving sizes. Claude decides whether the match is appropriate; do not claim a match unless it came from these tools. For mixed dishes or foods without a good catalogue match, use a clearly-labelled estimate or the user's food-label values.
3. Convert each ingredient's nutrition to the exact quantity in the meal. Mark its source as `mfp_catalogue`, `food_label`, or `estimated`; include the MFP `food_id` for catalogue-sourced items. Do not send per-100g values as though they were the quantity eaten. If fibre or sugar is unavailable, send null rather than guessing.
4. Call `mfp_preview_meal` with those ingredient details and the batch/consumed serving counts. This read-only backend tool validates the values, totals them, and scales them to the requested servings. It does not perform food recognition or catalogue matching.
5. Show the food choices, quantities, assumptions, and nutrition to the user. Keep estimated values visibly identified.
6. Only after explicit user approval of the exact date, diary meal and nutrition, call `mfp_write_quick_add` once with the preview's `nutrition_to_log`. It creates one custom food and one diary entry. Do not log each ingredient separately when the user asked to log the whole meal. Never blindly retry an uncertain provider result.

This division keeps Claude responsible for judgement and MyFitnessPal-specific food selection, while RunFuel handles authentication, input validation, nutrition totals, approval gating, idempotency and diary verification.

### Existing saved MyFitnessPal recipes

When the meal already exists in the user's MyFitnessPal recipe library, prefer the saved-recipe path instead of rebuilding it from ingredients:

1. Use `mfp_get_saved_recipes` to locate the recipe, then `mfp_get_saved_recipe` if its details need inspection.
2. Call `mfp_preview_saved_recipe` with the exact recipe ID and the number of servings the user intends to log. The preview reads the saved recipe's batch nutrition, divides by its declared serving count, and scales to the requested amount. It is read-only.
3. Show the recipe name, serving amount, date, diary meal and complete available nutrition to the user. State clearly if fibre or sugar is unavailable.
4. Only after explicit approval of that exact summary, call `mfp_write_log_saved_recipe` once with the recipe ID, servings, date, meal, a fresh unique idempotency key and `approved=true`. This creates one private custom food and one diary entry; it does not alter the saved recipe.
5. Check the returned verification status. If the result is uncertain, accepted-but-unverified, or shows a nutrition mismatch, inspect the diary before doing anything else. Never retry with a new idempotency key until the original result has been reconciled.

Use the photo/text `mfp_preview_meal` → `mfp_write_quick_add` path for new meals or meals that are not already saved as an MFP recipe. Do not use both write paths for the same meal.

Example ingredient payload (values below are illustrative):

```json
{
  "name": "Chicken rice bowl",
  "servings": 1,
  "servings_to_log": 1,
  "ingredients": [
    {
      "name": "Cooked chicken breast",
      "quantity": 150,
      "unit": "g",
      "source": "estimated",
      "nutrition": {
        "calories": 248,
        "protein": 46.5,
        "carbohydrates": 0,
        "fat": 5.4,
        "fiber": null,
        "sugar": null
      }
    }
  ]
}
```
