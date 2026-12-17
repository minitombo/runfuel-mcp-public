# MyFitnessPal → Garmin Nutrition bridge

**Branch:** `feature/runfuel-full-read-write` (PR #58; draft)  
**Status:** Garmin quick-add adapter and manual MFP-to-Garmin preview/sync orchestration implemented; automated tests are in progress and live acceptance remains pending  
**Decision:** MyFitnessPal remains the source of truth for food entries. Garmin Nutrition is an optional mirrored destination.

## User problem and intended behaviour

Garmin's native MyFitnessPal connection and Garmin's own Nutrition feature can conflict. RunFuel should provide an optional bridge so a user can keep recording food in MyFitnessPal while copying those entries into Garmin Connect Nutrition.

The bridge must not silently disconnect, reconnect, or modify either provider's native account-link settings. The user is responsible for disabling Garmin's direct MFP connection if Garmin requires that before native Nutrition entries can be used.

## What the source audit established

The inspected `Taxuspt/garmin_mcp` main-branch `src/garmin_mcp/nutrition.py` exposes these Garmin Connect service operations:

| Operation | Endpoint / method | Purpose |
|---|---|---|
| Daily food log read | `GET /nutrition-service/food/logs/{date}` via `connectapi` | Inspect existing food entries and identifiers |
| Daily meals read | `GET /nutrition-service/meals/{date}` via `connectapi` | Retrieve meal IDs and account-local meal time windows |
| Nutrition settings read | `GET /nutrition-service/settings/{date}` via `connectapi` | Retrieve calorie and macro goals |
| Quick-add food | `PUT /nutrition-service/food/logs/quickAdd` via authenticated Connect API client | Write a food label and calories/carbs/protein/fat without a Garmin catalogue food ID |
| Catalogue food log | `PUT /nutrition-service/food/logs` via authenticated Connect API client | Write a food using Garmin/FatSecret food and serving IDs |
| Nutrition range read | `GET /nutrition-service/food/logs/range` via `connectapi` | Retrieve daily totals over a bounded date range |

The upstream quick-add payload uses `mealDate`, `quickAddItems`, a meal ID, local `mealTime`, a food name and macro values. Its implementation chooses a meal by comparing the supplied local time to Garmin's meal windows, falling back to Snacks. The catalogue route uses `foodLogItems`, a food ID, serving ID, quantity and source namespace.

This is useful source-level evidence that the integration has plausible write and read routes. It is **not** proof that Garmin currently accepts the routes for every account, region or subscription. The upstream project uses an unofficial Garmin Connect interface and a module-global client; neither the global-client architecture nor its tool functions are copied into RunFuel.

## Recommended bridge design

1. User explicitly enables the per-user `mfp_to_garmin_nutrition` switch using `mfp_garmin_nutrition_settings`. Default is off. Preview remains read-only and can be used before enabling.
2. MFP must be connected with native read access. Garmin must be connected with read and write enabled. Garmin write permission remains independently controlled.
3. User selects a date or date range and requests a preview. Preview reads MFP diary entries and Garmin's existing food log; it performs no writes.
4. Map MFP meal names to Garmin meal windows. Since MFP diary data may not contain an exact consumption time, use a deterministic, documented account-local meal-time default per meal category; never invent an exact timestamp and represent it as user-recorded.
5. Prefer Garmin quick-add for each MFP diary item when the MFP response provides reliable per-entry calories and macros. Preserve the food name. Use the catalogue route only if a stable matching Garmin food/serving can be resolved; do not create custom foods automatically in the first release.
6. Convert units explicitly. MFP energy/macronutrient units and Garmin quick-add string formatting must be validated before writing. Omit unavailable optional nutrients rather than inventing values.
7. Before the first write, show the exact date, entry count, meal assignments and summed calories/carbs/protein/fat for user approval. The preview returns a digest token over the MFP entries; the sync call must present that token, and the bridge re-reads both the diary and Garmin's duplicate-review state and rejects the write if either changed after preview.
8. Write sequentially under the existing per-principal Garmin write lock and deterministic per-entry idempotency key. Store an encrypted per-principal sync ledger mapping MFP diary entry IDs to Garmin log IDs when available.
9. Before each write, check the ledger and Garmin's existing daily log to prevent duplicates. The current implementation uses a conservative exact name-and-macros match for existing log entries; ambiguous matches must be reviewed rather than auto-written. A repeated sync must not add the same MFP entry again.
10. Read Garmin's daily log back and verify each new entry by stable log ID where possible. If the response has no stable ID or matching is ambiguous, return `accepted_unverified`; do not claim success.
11. Report per-entry results, partial failures and retry-safe reconciliation. Never delete MFP entries. Do not automatically delete Garmin entries in the first release.
12. Support manual date sync first. Automatic scheduled sync is a later opt-in feature after reliable idempotency and time-zone behaviour are demonstrated.

## Read-only reconciliation tool

The MCP tool `mfp_garmin_nutrition_reconcile` accepts one ISO date and 1–50 unique MyFitnessPal source diary-entry IDs. It reads the selected MFP diary, the matching Garmin daily food log and the caller's encrypted per-principal ledger records.

Results are deliberately conservative:

- `garmin_candidate_present`: one exact food-name and calories/carbs/protein/fat match was found. Garmin does not expose a reliable MFP source-entry link, so this is a candidate for manual review, not proof of identity.
- `multiple_garmin_candidates`: more than one exact candidate exists and needs manual review.
- `not_seen_in_garmin_log`: no exact candidate was found in the current read. This is not proof the original write failed and must not trigger an automatic retry.
- `source_entry_not_found`: the source ID is not present in the selected MFP diary, so no Garmin conclusion is made.

The tool reports the existing ledger status but never changes it. It has no write approval path, performs zero provider writes, and does not upgrade pending, uncertain or accepted-unverified records to verified. This is a recovery aid for a human/operator, not an automatic retry or reconciliation engine.

## Important mapping limitation

MFP diary entries in the current RunFuel client request food, nutritional contents, serving size, meal name and servings. The current request does not explicitly request a meal timestamp. The bridge must not imply that exact meal times are preserved. A meal category can be mapped to Garmin's account-local meal window, but the chosen time is a transfer default, not the original eating time.

The current MFP client also exposes an unofficial API. Its actual response schema and macro units must be confirmed with fixtures and a real account before implementing the cross-provider transformation.

## Safety and account-linking rules

- No automatic change to Garmin's native MFP connection state.
- No implicit enablement of Garmin write permissions.
- No bulk writes without a preview and explicit approval.
- No duplicate creation on repeated or uncertain requests.
- No deletion from either provider during initial sync.
- Separate per-user sync ledger and provider sessions; no global Garmin client.
- Record source provider, source entry ID, destination log ID, date, status and timestamp in a privacy-minimised audit record.
- Make the direction one-way only: MFP → Garmin. Do not import Garmin quick-add entries back into MFP.
- Treat Garmin's unofficial nutrition endpoints as unstable and fail closed on unknown response shapes.

## Acceptance plan

### Automated tests
- Meal name/time mapping, date validation and NZ/account timezone handling.
- MFP diary item normalisation, missing nutrient values and energy/macro unit conversion.
- Garmin quick-add payload contract and numeric string formatting.
- Existing Garmin entry and sync-ledger duplicate detection.
- Successful write plus stable-ID read-back verification.
- Accepted-but-no-ID, read-back mismatch, timeout-after-write and partial multi-entry failure.
- Per-principal isolation, write permissions, explicit approval bound to the exact preview snapshot, idempotency and concurrent sync.
- No provider mutation during preview and no MFP deletion under any path.

### Live account acceptance
1. Read Garmin meals and food log for a selected date.
2. Manually quick-add one clearly identifiable test item in Garmin and confirm it appears in the daily log.
3. Write one MFP diary item through RunFuel and retrieve it from Garmin.
4. Repeat the same sync and confirm no duplicate is created.
5. Test a meal with decimal macro values, a snack, and an item with missing optional nutrients.
6. Test a failed or timed-out write and reconcile before any retry.
7. Confirm the entry appears in the intended Garmin Connect Nutrition view for the user's account and that no direct MFP link is required for this mode.

No live provider credentials or mutations were used during this source audit. Do not advertise the bridge as working until the live acceptance steps pass.

## Upstream attribution

The endpoint and payload research in this document is based on `Taxuspt/garmin_mcp`, inspected on its `main` branch on 2026-12-01. Its repository includes an MIT licence (copyright Alexandre Domingues, 2025). If code is later copied or adapted, retain the required copyright and licence notice and record the exact upstream commit. The present design document does not copy its implementation code.

## Delivery sequence

- **Phase A — source contract:** completed for the listed read and quick-add routes; no live acceptance.
- **Phase B — Garmin primitive and bridge orchestration:** implemented on `develop`: per-principal adapter, MFP diary normalisation, read-only preview, default-off per-user switch, approval token bound to the exact diary snapshot, encrypted sync ledger, sequential writes, duplicate checks and read-back verification. Mock tests added; execution still pending CI runner availability.
- **Phase C — one-entry live proof:** pending. Requires user-controlled account connection and explicit approval before any live write.
- **Phase D — live date-sync acceptance:** pending. Verify repeated sync, decimal macros, snacks, partial failures and provider schema/units.
- **Phase E — optional automation:** not started; scheduled sync only after manual sync is reliable.


## Feature-branch review update — 5 Dec 2026

The feature branch includes the bridge implementation described above. A code review identified and corrected a preflight gap: sync now checks Garmin write permission before reserving any per-entry ledger records. The Garmin adapter still independently enforces write permission inside its guarded write path, so a permission change after preflight fails closed. Regression coverage verifies that a disabled Garmin write permission leaves both the sync ledger and Garmin untouched.

Current release boundary:
- Preview/reconciliation are read-only and require MFP and Garmin read permissions.
- Sync requires the per-user bridge switch, a fresh preview token, explicit approval, and Garmin write permission.
- The sync ledger is encrypted and per-principal; pending/uncertain outcomes are not blindly retried.
- Automated tests do not prove Garmin's live Nutrition endpoint or the MFP response schema/units. No live nutrition write has been performed. One-entry live acceptance requires a separate explicit user approval.
