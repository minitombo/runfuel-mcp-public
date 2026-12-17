# Self-hosting RunFuel

This guide is intended for people deploying their own fork. It covers GitHub, Vercel, Upstash Redis, and Claude. Menu names can change slightly as these services update.

## Before you start

You need accounts for:

- [GitHub](https://github.com/) — to fork and own the source repository.
- [Vercel](https://vercel.com/) — to host the server.
- [Upstash](https://upstash.com/) — to provide a dedicated Redis database.
- [Garmin](https://connect.garmin.com/) and [MyFitnessPal](https://www.myfitnesspal.com/) — your own accounts.
- [Claude](https://claude.ai/) or another client that supports remote MCP servers and OAuth.

RunFuel is not a hosted service. Each operator is responsible for their own deployment, credentials, database, access controls, and data.

## 1. Fork the GitHub repository

1. Open the RunFuel repository on GitHub.
2. Select **Fork**, and create the fork under your own GitHub account or organisation.
3. Keep your fork's default branch as `main`, unless you intentionally configure a different production branch.
4. Do not add credentials to repository files, commit messages, issues, pull requests, or screenshots.

When you update your fork later, review upstream changes before merging them. Do not blindly overwrite your own configuration or code.

## 2. Create your Vercel project

1. Sign in to [Vercel](https://vercel.com/).
2. Choose **Add New → Project** (or the current equivalent).
3. Import **your fork**, not another person's fork or deployment.
4. Keep the repository root as the project root. Use the default detected configuration unless you have a specific reason to change it.
5. Deploy once. The first deployment may use Vercel's deployment host for its initial host validation.
6. After a stable production domain is assigned, add `RUNFUEL_BASE_URL` with the exact canonical HTTPS origin you intend to use, for example `https://your-project.vercel.app` (no trailing slash). Redeploy after adding or changing environment variables.

Vercel builds deployments from Git branches. Pushes to the configured production branch generally create production deployments; other branches can create preview deployments. Keep secrets scoped to **Production** unless you intentionally need separate Preview credentials.

Official reference: [Deploying Git repositories with Vercel](https://vercel.com/docs/git).

## 3. Create your own Upstash Redis database

RunFuel needs its own Redis database for OAuth state and token records, rate limiting, and encrypted managed credentials. Do not use the maintainer's database.

1. Open the [Upstash Console](https://console.upstash.com/) or use the Upstash integration from your Vercel dashboard.
2. Create a new **Redis** database for your RunFuel instance. Choose a region suitable for your deployment and your own needs.
3. In the database details, find the REST URL and REST token.
4. Add these to your own Vercel project as environment variables:
   - `UPSTASH_REDIS_REST_URL`
   - `UPSTASH_REDIS_REST_TOKEN`
5. Save the variables and redeploy.

If you use Vercel's Upstash integration, confirm that the variables created by the integration use the exact names RunFuel expects. Never publish the REST token.

Official reference: [Upstash's Vercel integration guide](https://upstash.com/docs/redis/howto/vercelintegration).

## 4. Configure environment variables in Vercel

Open your Vercel project → **Settings → Environment Variables**. Add the variables below using values from your own accounts and services. Select **Production** for the live deployment. Save changes and redeploy.

| Variable | Required? | What it is |
| --- | --- | --- |
| `RUNFUEL_BASE_URL` | Yes for a stable production setup | Canonical HTTPS origin of your own deployment, without a trailing slash |
| `RUNFUEL_OAUTH_PASSWORD` | Yes | Strong, unique server-side password used for RunFuel's OAuth sign-in and Token Manager Basic Auth |
| `UPSTASH_REDIS_REST_URL` | Yes | Your own Upstash Redis REST URL |
| `UPSTASH_REDIS_REST_TOKEN` | Yes | Your own Upstash Redis REST token |
| `GARMIN_PERSONAL_API_KEY` | Yes unless supplied in Token Manager | Your own Garmin Personal API key |
| `MFP_AUTH_MODE` | Optional | Global MCP mode: `native` (default) or `cookie`; redeploy after changing |
| `MFP_NATIVE_CLIENT_ID` | Native mode only | Native MyFitnessPal mobile identity client ID; keep server-side |
| `MFP_NATIVE_CLIENT_SECRET` | Native mode only | Native MyFitnessPal mobile identity client secret; keep server-side |
| `MFP_COOKIE` | Legacy compatibility only | Old shared MyFitnessPal website session cookie; not used by per-user MCP diary tools |
| `MFP_USERNAME` | Legacy compatibility only | Old shared-cookie account username |
| `MFP_MCP_DATA_DIR` | Optional | Local cache directory; for Vercel use `/tmp/runfuel-mfp` |
| `RUNFUEL_SECRET_ENCRYPTION_KEY` | Optional | Dedicated Fernet key override for stored managed credentials |
| `RUNFUEL_ACCESS_TOKEN` | Optional legacy fallback | Static bearer token for clients that specifically require it; prefer OAuth |

RunFuel normally derives the managed-credential encryption key from `RUNFUEL_OAUTH_PASSWORD` and `UPSTASH_REDIS_REST_TOKEN`; you do not need to generate a separate key. Keep both values stable while encrypted credentials are stored. If either must change, plan to re-enter the managed credentials after the change, or configure and migrate to a dedicated encryption key first.

Do not copy values from another RunFuel installation. Never put secrets in `.env.example`, GitHub, or client-side code.

## 5. Deploy and check the service

1. Confirm that the latest deployment is **Ready** in Vercel.
2. Open `https://YOUR-DOMAIN/health`. A successful response confirms the health route responds; it does not validate upstream accounts.
3. Open `https://YOUR-DOMAIN/settings` and sign in with username `admin` and your `RUNFUEL_OAUTH_PASSWORD`.
4. Add your `GARMIN_PERSONAL_API_KEY` if you use Garmin, then save it securely.
5. Choose the global MFP mode in Vercel Environment Variables: `MFP_AUTH_MODE=native` (default) or `MFP_AUTH_MODE=cookie`. Redeploy after changing it.

In native mode, configure `MFP_NATIVE_CLIENT_ID` and `MFP_NATIVE_CLIENT_SECRET` as server-only Vercel variables. In cookie mode, those native client variables are not needed. Each MCP principal connects its own account using the link returned by `mfp_connect_account`. The old shared `MFP_COOKIE` and `MFP_USERNAME` Token Manager fields remain only for legacy single-owner compatibility and are not used by per-user MCP reads.

## 6. Connect Claude

The exact Claude menu may vary by plan and app version, but the flow is:

1. Open Claude's settings and find **Connectors** (or the custom integrations/MCP section).
2. Add a custom remote MCP connector/server.
3. Enter your own endpoint: `https://YOUR-DOMAIN/mcp`.
4. Save and complete the OAuth sign-in/authorization flow in the browser when prompted. Use your own RunFuel OAuth password.
5. Confirm that Claude shows RunFuel as connected.
6. Test one harmless read-only Garmin tool and one harmless read-only MyFitnessPal tool using your own data.

With OAuth, you do not need to paste a static bearer token into Claude. Each OAuth authorization receives its own isolated principal and its own encrypted MFP connection. Different MCP client installations or re-authorizations receive separate principals and must connect MFP separately.

**Current account model:** the shared `RUNFUEL_OAUTH_PASSWORD` authorizes this private self-hosted deployment; it is not a public user-registration system. Do not operate this as a public multi-tenant SaaS without individual RunFuel accounts and account recovery.

**Native mode:** the user signs in on the RunFuel HTTPS page. The password is used for the experimental mobile identity exchange and is not stored; only encrypted renewable tokens are retained. This uses reverse-engineered mobile identity endpoints, not an official public API, and may break without notice.

**Cookie mode:** each user pastes their own `__Secure-next-auth.session-token` value or full Cookie header, plus their MyFitnessPal username, into the short-lived RunFuel HTTPS connection page. The cookie is encrypted per principal and never sent to Claude. This uses the upstream MyFitnessPal web-session approach and may be affected by Cloudflare, expiry, or site changes. It does not silently fall back to another user's cookie.

The mode is global for the deployment, not per user: changing `MFP_AUTH_MODE` and redeploying changes the authentication method used by all MCP users. Existing records for the other method remain isolated but are not selected until the mode is switched back. Disconnect removes both methods for the current principal.

## 7. Per-user MyFitnessPal cookie connection (phone-friendly)

This section applies when `MFP_AUTH_MODE=cookie`. Each user connects their own cookie through the private link generated by `mfp_connect_account`; do not paste it into the shared Token Manager fields.

On Android, one documented approach is to use Firefox and the official [Cookie-Editor add-on](https://addons.mozilla.org/en-US/firefox/addon/cookie-editor/):

1. Open MyFitnessPal in Firefox and sign in normally. Complete any verification the site requests.
2. Open Cookie-Editor for the MyFitnessPal tab and find `__Secure-next-auth.session-token`.
3. Copy the cookie value, and note your MyFitnessPal username.
4. In Claude, call `mfp_connect_account` and open the returned one-time RunFuel link.
5. Paste the cookie value and username into that page. RunFuel validates the session and stores it encrypted for that OAuth principal only.
6. Return to Claude and call `mfp_get_diary` or `fitness_get_day`.

The link expires after 10 minutes and is single-use. The cookie grants access to your account; never send it in chat, screenshots, issues, or logs. Cookie mode uses the upstream web-session approach and may require reconnecting when MyFitnessPal expires or changes the session. Do not use tools that attempt to bypass MyFitnessPal verification or anti-bot controls. For upstream details, see [MyFitnessPal MCP](https://github.com/Mason-Levyy/myfitnesspal-mcp).

The old shared `MFP_COOKIE` and `MFP_USERNAME` settings are retained only for legacy single-owner compatibility; the per-user MCP cookie mode does not read them.

## 8. Android app and optional Google Gemini

The Android app is the primary RunFuel client. Device-stored plans and saved history remain available without connecting a backend. In-app AI coaching requires your own Google Gemini API key; ChatGPT handoff and structured export are also available. To sync Garmin and MyFitnessPal:

1. Install the RunFuel ARM64 APK from the repository's successful **Build RunFuel Android APK** GitHub Actions artifact.
2. Open RunFuel → **Settings** and enter your own backend's HTTPS base URL only (for example `https://your-project.vercel.app`; do not append `/mcp`).
3. Connect RunFuel data through the app's authorization flow.
4. Connect Garmin and MyFitnessPal from **Settings → Connections**. Complete the MyFitnessPal sign-in inside the app; normal Android use does not require copying a MyFitnessPal cookie into Token Manager.
5. Use Home to sync when you want updated data. Training, Food and Home retain local history and share the reporting-period selector.

For optional online coaching, the app can use your own Google Gemini API key:

1. Open [Google AI Studio — API keys](https://aistudio.google.com/app/apikey).
2. Sign in and create or select a Gemini API key.
3. In RunFuel, open **AI Coach → Coaching tools → Configure Gemini API key**.
4. Paste the key, select an app-supported Gemini model, and save.
5. Review and approve the data-sharing preview before each online request.

**The Google Gemini key is stored in Android secure storage and is used directly by the phone to call Google. It is not a Vercel environment variable, is not stored in Upstash, and is not routed through the RunFuel backend. The app's live Gemini connection indicator checks Google's API separately from the RunFuel backend health check.** In-app AI answers require this key. ChatGPT handoff/export remains available separately. Review [the AI options and privacy guide](../app/AI_OPTIONS.md), especially Google's unpaid-tier data-use terms, quotas and billing, before sending personal data.

## 9. Data, privacy, and serverless notes

- RunFuel filters known account-identity fields from exposed tool results, but sanitization is not a guarantee of anonymity. Upstream schemas can change.
- GPS coordinates are suppressed from routine reads and retrieved only through the explicit selected-activity track tool. Treat GPS and fitness/nutrition data as sensitive.
- Provider sessions and native MyFitnessPal token records are encrypted in Redis. Integration settings and their audit history are plain JSON control-plane metadata, not Fernet-encrypted. Settings have no TTL; the settings audit list is capped at 200 entries. Provider write audit lists are capped at 1,000 entries per provider/principal.
- Nutrition-sync ledger records expire after one year, idempotency markers after seven days, and workout drafts after 90 days by default. OAuth access tokens expire after one hour and refresh tokens after 30 days. Other records may persist until explicitly disconnected or deleted.
- Disconnecting a provider is not a full account-data erasure: settings, audit records, ledgers, idempotency markers, backups, Vercel logs and upstream records may remain. Operators must define a principal-scoped deletion process and must not delete shared Redis data belonging to other principals.
- MyFitnessPal diary reads and supported write operations are exposed separately. Writes require the OAuth `runfuel:write` scope, per-provider permission/mode, the master write switch and the configured approval/idempotency gates. Exercise tools are intentionally excluded; Garmin is the activity source of truth.
- Vercel's local filesystem is not durable. Some upstream MyFitnessPal cache/session state may disappear between cold starts or separate function instances. RunFuel does not promise automatic cookie renewal.
- Only connect accounts you own or have explicit permission to access. Read [PRIVACY.md](../PRIVACY.md) and [SECURITY.md](../SECURITY.md).

## 10. Updating your fork

1. Review new commits in the original repository and read the changelog/PR descriptions.
2. Bring changes into your fork using GitHub's sync-fork function or a reviewed pull request.
3. Check the Vercel preview deployment and relevant automated tests before merging to your production branch.
4. Review environment-variable changes before redeploying. Do not copy the original maintainer's secrets or database configuration.

## Local tests

Python 3.12 is required by the Garmin dependency.

```bash
python -m venv .venv
# Activate the environment, then:
pip install -r requirements.txt
python -m unittest discover -s tests -v
```
