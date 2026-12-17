# RunFuel deployment notes

RunFuel is deployed as one product from the repository root. The Android app, remote MCP API, Garmin and MyFitnessPal provider services, OAuth endpoints, settings page and Vercel configuration are maintained together.

## Deployment ownership

- Vercel project: `runfuel-mcp`.
- Preview deployments are used to validate feature branches.
- Production remains on the approved production branch and must not be changed as part of feature-branch work.
- Upstash Redis stores OAuth state and encrypted provider records. Use the dedicated RunFuel database and keep its credentials private.
- The root `vercel.json` includes the Python package under `integrations/runfuel/src/**`.

## Required configuration

Use the `RUNFUEL_*` variables in [`.env.example`](../.env.example), along with:

- `UPSTASH_REDIS_REST_URL`
- `UPSTASH_REDIS_REST_TOKEN`
- `MFP_NATIVE_CLIENT_ID`
- `MFP_NATIVE_CLIENT_SECRET`
- Garmin region settings where applicable.

Existing deployments can continue to use the previous environment-variable aliases during migration. Keep the encryption key value unchanged: changing it can make existing encrypted provider credentials unreadable. Do not delete or recreate the Redis database during a rename.

## Runtime endpoints

- Health: `GET /health`
- MCP: `/mcp`
- Settings: `/settings`
- OAuth authorization-server metadata: `/.well-known/oauth-authorization-server`
- OAuth protected-resource metadata: `/.well-known/oauth-protected-resource`

A successful health response does not prove that a Garmin or MyFitnessPal account is authenticated. Complete OAuth and live provider read/write acceptance separately.

## Release safety

Deploy feature branches to preview only. Verify the exact commit, build result, health endpoint, OAuth metadata and authenticated MCP behaviour before using a preview. Do not promote to production or merge the feature branch without explicit release approval.
