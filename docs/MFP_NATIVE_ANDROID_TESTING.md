# RunFuel Android MyFitnessPal connection and test guide

## Current behaviour

The RunFuel Android app connects to MyFitnessPal through the operator's RunFuel backend:

- The user starts the connection from **Settings → Connections → Connect MyFitnessPal**.
- The app submits the sign-in flow to the configured HTTPS RunFuel backend.
- The backend handles the provider authentication and stores renewable credentials encrypted in the operator's Upstash Redis database.
- The app checks connection status and requests read-only diary/nutrition data during manual sync.
- Disconnecting from the app asks the backend to delete that user's native MyFitnessPal token record.

The Android app does not need the operator to paste an MFP password or session cookie into Token Manager for the normal native sign-in path. The legacy cookie path is a separate compatibility/troubleshooting option.

## Important API limitation

MyFitnessPal does not offer a general public consumer API for this integration. The native identity and diary endpoints used by the connector are undocumented app interfaces and may change, be restricted or stop working. This is not an official MyFitnessPal integration.

Use only accounts you own or are explicitly authorized to access. Do not attempt to bypass login verification, anti-bot controls or account security challenges. RunFuel's exposed MyFitnessPal diary operations are read-only; do not add write/edit/delete behaviour without explicit authorization and a separate review.

## Safe test procedure

1. Use your own RunFuel deployment and your own MyFitnessPal account.
2. Confirm that the app backend URL points to your HTTPS deployment, without `/mcp`.
3. Open **Settings → Connections → Connect MyFitnessPal** and complete the sign-in flow.
4. Confirm that the app reports the connection as active.
5. Trigger a manual sync from Home.
6. Check Food for the selected day's diary totals and meal entries.
7. Use the disconnect action and confirm that the connection status changes to disconnected.
8. Reconnect only if needed.

A successful APK build does not prove that MyFitnessPal will accept the current undocumented authentication flow. A real sign-in and a harmless read-only diary sync are required to verify provider compatibility.

## Troubleshooting

- If sign-in fails, check the RunFuel backend health endpoint and the app's connection status before retrying.
- If the provider changes its login flow or requires additional verification, stop and complete the official MyFitnessPal sign-in process. Do not try to bypass the challenge.
- If the session is revoked or expires, reconnect through the app. Do not share passwords, cookies, access tokens or refresh tokens in chat, screenshots, GitHub issues or logs.
- The app's local nutrition history is a cache. A successful connection does not guarantee that every historic diary date is available from the provider.
