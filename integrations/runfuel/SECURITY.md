# Security policy

Please do not report security vulnerabilities in public issues.

For a private report, contact the repository owner through the GitHub account associated with this repository. Include the affected commit, impact, reproduction steps and any suggested mitigation. Do not include real passwords, OAuth tokens, session cookies, Garmin credentials, GPS exports or personal health data in a report.

RunFuel is under active development. Until the security review and live acceptance tests are complete, do not expose a development deployment to untrusted users or store production fitness accounts in it.

See [docs/SECURITY.md](docs/SECURITY.md) for the current security model and controls.


## Provider request limits

Authenticated reads are limited to 120 requests per provider and principal per 60-second window. Writes are limited to 20 per provider and principal per 60-second window. Limits are enforced in Redis so separate serverless instances share the same counters. A rate-limit response does not retry a provider write automatically.

## Temporary dependency advisory exception

The CI dependency audit currently ignores only `PYSEC-2026-87` for `lxml`. The pinned `mfp-mcp==0.4.3` compatibility path depends on `myfitnesspal==2.1.2`, which requires `lxml<6`; forcing the patched `lxml>=6.1` line makes dependency resolution fail. The application keeps the existing compatibility feature rather than silently removing it. `cryptography` is upgraded to the fixed 50.x line. Revisit this exception when the cookie-compatibility parser can be migrated away from the pinned dependency (or an upstream compatible release is available). Do not add broader audit ignores without a separate review.
