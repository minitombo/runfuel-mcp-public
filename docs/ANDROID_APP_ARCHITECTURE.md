# RunFuel Android app architecture

## Product role

The Flutter Android app under `app/` is the primary day-to-day RunFuel experience. The remote MCP endpoint is an optional companion for Claude and other compatible clients. The Android app and MCP server use the operator's own RunFuel backend and upstream accounts.

## Runtime components

1. **Flutter Android client** — Home, Training, Food, Coach and Settings screens.
2. **OAuth connection** — the app authorizes against the operator's RunFuel backend and stores its app access/refresh tokens in Android secure storage.
3. **Mobile sync API** — the app calls the authenticated `/api/mobile/sync` endpoint for the selected date. Garmin and MyFitnessPal credentials remain server-side.
4. **Local SQLite cache** — saved activity, nutrition, sleep, recovery and coaching data are cached on the phone for history and offline use.
5. **MyFitnessPal native connection** — the app initiates the connection; renewable provider credentials are stored encrypted by the backend in the operator's Upstash Redis database. Diary operations exposed by RunFuel are read-only.
6. **Coaching** — in-app answers use Google Gemini directly from the phone with the user's own API key after explicit review and approval. The ChatGPT handoff and structured coaching-history export provide an alternative.

## Reporting behaviour

- Home, Food and Training distinguish the current day from the selected reporting period.
- The shared period selector supports 7 days, 14 days, 4 weeks and 90 days.
- Period summaries provide **Total** and **Daily avg** views.
- Distance and run counts use calendar days for daily averages; nutrition averages use only days with a recorded value for each nutrient.
- Missing diary and activity records are not silently treated as zero. Each panel explains its averaging basis.
- A 90-day view uses history already stored locally; it does not imply that 90 days of provider history has automatically been fetched.

## Data and security boundaries

- Provider passwords, MyFitnessPal renewable tokens, Garmin credentials, Vercel secrets and Redis tokens must never be embedded in the APK.
- App OAuth tokens and the optional Gemini API key are stored using Android secure storage.
- The Gemini API key is configured by the user in AI Coach and is sent directly to Google by the phone. It is not a Vercel environment variable or a backend secret.
- Online coaching shows a data-sharing confirmation. The user must review the preview and approve each request.
- No local generative model is downloaded or run. Gemini requests are sent directly from the phone to Google; ChatGPT handoff is user-initiated through Android's share sheet.
- GPS geometry is not part of routine sync. Route details are retained or retrieved only for explicit run analysis where supported.
- Treat activity, nutrition, sleep, recovery and GPS data as sensitive. Only connect accounts the operator owns or is authorized to access.

## Build and delivery

The Android ARM64 release APK is built by `.github/workflows/android-apk.yml`. The workflow runs focused coaching tests, Flutter analysis, release signing configuration and APK installability checks before uploading the `RunFuel-Android-ARM64` artifact. Permanent signing secrets must remain configured in GitHub Actions; never commit a keystore or signing password.

See [app/README.md](../app/README.md), [app/BUILD.md](../app/BUILD.md), and [app/AI_OPTIONS.md](../app/AI_OPTIONS.md) for the user-facing setup instructions.
