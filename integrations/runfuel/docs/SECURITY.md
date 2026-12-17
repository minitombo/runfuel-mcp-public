# Security

## Credentials and sessions

- Garmin and MyFitnessPal use separate provider session records.
- Provider records are keyed by a hash of the authenticated principal and provider name.
- Session and permission records are Fernet-encrypted before Redis persistence.
- Garmin passwords and MFP passwords are used only for authentication and are not persisted.
- Tokens, cookies, passwords and provider response bodies must not be logged.
- Disconnect deletes the corresponding provider session record.
- Use a dedicated, stable Fernet key. Rotating it without migrating stored data makes sessions unreadable.

## Permissions and writes

- Provider read and write permissions default to false.
- Enabling write permission requires read permission so mutations can be verified.
- Every mutation requires a caller-supplied idempotency key and explicit approval.
- Writes are serialized per principal/provider.
- Provider writes also hold the principal-wide lifecycle lease shared with account deletion. Its 15-minute Redis TTL is renewed every 60 seconds by a token-checked Lua operation; if renewal fails or ownership changes, the owning operation is cancelled. Release is also token-checked so a prior owner cannot delete a successor's lock.
- Uncertain write outcomes keep the idempotency key reserved to avoid accidental duplicate operations.
- Audit records contain operation names, timestamps, hashed principal and hashed idempotency key only.
- Destructive operations should use additional explicit confirmation.

## OAuth

Remote MCP requests require a bearer token issued by the RunFuel OAuth 2.1 authorization service. Authorization codes use PKCE S256. Access tokens are audience/resource bound and short-lived; refresh tokens are stored as hashes. The browser identity cookie is Secure, HttpOnly and SameSite=Lax.

## Operational controls

- Use HTTPS only in production.
- Restrict Redis to the RunFuel deployment.
- Use separate Redis databases/instances for independent deployments.
- Keep all secrets in the host's secret manager.
- Do not expose the local stdio server as a shared service.
- Keep GPS and route data out of routine summaries unless requested.
- Apply backups and deletion policies to the Redis instance.
- Review provider terms and upstream project changes regularly.

Report security issues privately to the repository maintainer rather than publishing credentials or exploit details in an issue.
