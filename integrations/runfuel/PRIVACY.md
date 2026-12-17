# Privacy

RunFuel is designed to store only the data required to connect a user's own Garmin Connect and MyFitnessPal accounts.

## Data handled

Depending on the connected provider and enabled tools, RunFuel may process:
- Provider access/refresh tokens and Garmin session token files.
- MyFitnessPal session cookies when the optional compatibility mode is used.
- Nutrition diary entries, food data, nutrient goals, weight and exercise entries.
- Garmin workouts, activities, wellness information and GPS routes when those tools are implemented and requested.
- OAuth principal identifiers and minimal audit metadata.

## Storage and isolation

Provider sessions and permissions are encrypted with a Fernet key before being written to Redis. Garmin and MyFitnessPal sessions use separate records scoped to a hashed RunFuel principal. The optional MyFitnessPal cookie compatibility record is separately encrypted and read-only.

Passwords are used only during the authentication exchange and are not stored. OAuth refresh tokens are stored as hashes. Audit records do not contain passwords, cookies, provider tokens or raw principal identifiers.

## Data minimisation

GPS and route datasets should only be retrieved when specifically requested. Routine summaries should use compact metrics. The project must not collect unnecessary identity/profile fields.

## User controls

Users can disconnect Garmin or MyFitnessPal independently. Disconnect removes the corresponding stored provider session; disconnecting MyFitnessPal also removes the cookie compatibility record. A deployment operator must also provide a retention/deletion policy for OAuth and audit records in Redis.

## Important status

RunFuel is not yet a production service. Before production use, complete the security review, validate backup/deletion behaviour, define retention periods, test account isolation under concurrent load and publish a deployment-specific privacy notice.
