# RunFuel Android app

The RunFuel Android app is the primary day-to-day client for Garmin training, MyFitnessPal nutrition, sleep/recovery and coaching. It is developed in Flutter under this folder. The remote MCP backend is an optional companion for Claude and other compatible clients; it is not required to use the Android app's local features.

## Install and update

1. Download the latest successful **Build RunFuel Android APK** artifact from this repository's GitHub Actions.
2. Extract `RunFuel-Android-ARM64.apk` from the artifact ZIP.
3. Install it on an ARM64 Android phone.
4. For updates, install over the existing app when the APK uses the same permanent signing key. Do not uninstall first unless you have confirmed you have a backup of any local-only data.

The GitHub Actions workflow runs Flutter tests and static analysis before building the APK. See [BUILD.md](BUILD.md) for exact build and signing details.

## First-time setup

1. Open RunFuel and go to **Settings**.
2. Leave the backend URL blank if you only want to use features that do not require Garmin/MyFitnessPal sync.
3. If you are connecting your own RunFuel backend, enter its HTTPS base URL only, for example `https://your-project.vercel.app`. Do not add `/mcp`, `/settings`, or a trailing slash.
4. Connect Garmin from **Settings → Connections**, then sync from Home when you want to refresh saved activity and wellness history.
5. Connect MyFitnessPal from **Settings → Connections → Connect MyFitnessPal** and complete the sign-in flow inside the app. Do not paste your MFP password or session cookie into RunFuel chat or the Token Manager for normal Android app use.
6. Use the Home, Training and Food tabs to review the selected day and the shared reporting period. Period summaries support **Total** and **Daily avg** views; missing diary records are excluded rather than treated as zero.

The app's MyFitnessPal sign-in is separate from the MCP/Claude account-connection flow. You can use the Android app without configuring Claude or the MCP endpoint.

## AI coaching

In-app AI answers use **Google Gemini** with your own Google AI Studio API key. The standard/default model is **Gemini 3.5 Flash-Lite** (`gemini-3.5-flash-lite`) for fast daily reviews; Google does not list a Gemini 3.6 Flash-Lite model ID. **Gemini 3.6 Flash** is the next capability level and **Gemini 3.8 Flash** is the most advanced option. Google currently lists Gemini 3.6 Flash for retirement on 19 November 2026, so check the [live model list](https://ai.google.dev/gemini-api/docs/models) before relying on it. There are no Basic/Advanced offline model downloads or local inference fallback. Configure the key from **AI Coach → Coaching tools → Configure Gemini API key**. The live Gemini status indicator is separate from backend health. Review the data-sharing preview before every request.

RunFuel also retains **Open ChatGPT**, **Paste Reply**, and **Export coaching history** so you can choose ChatGPT or another assistant instead. RunFuel opens Android's share sheet; it does not automatically send your data to ChatGPT.

Chats are automatically archived when Android terminates the app process. Simply switching to ChatGPT and returning to RunFuel does not archive the conversation. See [AI_OPTIONS.md](AI_OPTIONS.md) for setup, privacy and archive behaviour.

**Get a Google Gemini API key:** [Open Google AI Studio — API keys](https://aistudio.google.com/app/apikey)

## Repository layout

- `lib/` — Flutter application source.
- `test/` — Flutter unit and widget tests.
- [BUILD.md](BUILD.md) — build, CI artifact and Android signing instructions.
- [AI_OPTIONS.md](AI_OPTIONS.md) — full local and online AI setup guide.

## Development

Install Flutter stable, Java 17 and the Android SDK, then run:

```bash
cd app
flutter pub get
flutter test
flutter analyze
flutter run
```

Do not commit local build output, signing keys, keystores, passwords, cookies, provider API keys, personal health data or environment files.
