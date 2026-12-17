# Structured workouts

## Conversion fidelity and lossless reporting

The conversion report's `lossless: true` means the portable workout semantics represented by the structured model were imported without a known semantic loss. It does **not** promise byte-for-byte reconstruction of Garmin's DTO.

Garmin-generated identifiers such as `stepId` and `childStepId` are not portable workout content and are intentionally not copied into a newly built workout. The complete source DTO is retained in `metadata.garmin_original_dto` for source recovery and auditing. A real Garmin upload round trip must be tested separately before claiming that Garmin accepts an unchanged reconstruction.

When Garmin omits `targetValueUnit` for `pace.zone`, the adapter interprets its positive target values as metres per second and records that inference in `conversion_report.assumptions`.

## Garmin-generated identifiers and calendar dates

Garmin assigns provider-owned `stepId` and `childStepId` values when a workout is uploaded or replaced. An update is a full workout-definition replacement, not a patch; Garmin may therefore regenerate every step identifier. Treat these identifiers as read-only provider metadata, not durable application keys. Do not store references to individual Garmin steps or assume their IDs remain stable across an update. Identify a step by its position and workout semantics when reviewing a fresh structured read.

For scheduled workouts, use the calendar entry's `date` field as the scheduled calendar day. Fields such as `createdDate` and `updatedDate` are provider audit metadata and must not be substituted for the scheduled date. Garmin responses may expose date-only values without an explicit timezone or offset. A one-day difference between those audit fields in a schedule response and a later calendar read cannot safely be attributed to UTC/NZDT conversion without the raw timestamp and timezone semantics; preserve the provider values and do not rewrite them as local dates.

The calendar MCP tool always returns an array: zero entries as `[]`, one entry as a one-item array, and multiple entries as an array. Clients should not branch on a single-entry object response. Use `garmin_get_calendar(..., compact=true)` for a lightweight planning/audit view; it returns the schedule ID, workout ID, date, workout name, sport, estimated distance and duration without the embedded workout DTO. The default `compact=false` retains the full provider response for detailed inspection.

## Workflow

1. Validate and save a local encrypted draft with `garmin_create_workout_draft`. Supply the complete structured workout and a unique idempotency key. Retain the returned `draft_id`.
2. Read the saved draft with `garmin_get_workout_draft` and review the complete workout definition.
3. Upload the reviewed `StructuredWorkout` payload with `garmin_write_upload_workout`, using a separate idempotency key. This upload tool accepts the workout payload; it does not accept a `draft_id` as an upload reference. RunFuel converts the workout to Garmin DTO form, uploads it and reads the resulting Garmin workout back.
4. Retain the returned numeric Garmin `workout_id`. Read the workout with `garmin_connect_get_workout` or the workout library to confirm its details.
5. Optionally schedule that ID using `garmin_write_schedule_workout` with a calendar date and a new idempotency key.
6. Read the date range with `garmin_connect_get_calendar` to confirm the scheduled item.

Uploading to the workout library and scheduling on the calendar are separate operations. Saving a local draft does not upload it to Garmin; the reviewed workout payload must be supplied to the upload tool as a separate operation.

## Example: 5 × 1 km threshold session

```json
{
  "name": "5 x 1 km threshold",
  "description": "Warm up, five threshold repetitions with easy recovery, cool down.",
  "sport": "running",
  "steps": [
    {
      "name": "Warm up",
      "intensity": "warmup",
      "duration_type": "time",
      "duration_value": 600
    },
    {
      "name": "5 repetitions",
      "intensity": "interval",
      "duration_type": "repetitions",
      "repetitions": 5,
      "steps": [
        {
          "name": "1 km threshold",
          "intensity": "threshold",
          "duration_type": "distance",
          "duration_value": 1000,
          "target": {
            "type": "pace",
            "minimum": 300,
            "maximum": 315,
            "unit": "seconds_per_km"
          }
        },
        {
          "name": "Easy recovery",
          "intensity": "recovery",
          "duration_type": "time",
          "duration_value": 120
        }
      ]
    },
    {
      "name": "Cool down",
      "intensity": "cooldown",
      "duration_type": "time",
      "duration_value": 600
    }
  ],
  "estimated_duration_seconds": 3300,
  "estimated_distance_meters": 7000
}
```

Pace bounds are seconds per kilometre in the neutral schema. The Garmin adapter converts them to metres per second. Swimming workouts currently support time-, distance- and open-ended steps. Absolute swim pace ranges are rejected because Garmin's supported swim secondary target is a Critical Swim Speed offset, not an absolute seconds-per-100m range. CSS-offset targets are exposed as a signed offset in seconds from the configured Critical Swim Speed. Positive offsets indicate slower than CSS; negative offsets indicate faster than CSS.

## Write permissions

Garmin workout mutations are controlled by the account's persisted RunFuel settings. Enable the global `all_writes_enabled` switch and Garmin write permission to allow Garmin write tools; turn either switch off to block writes. MyFitnessPal has its own provider write permission under the same global switch.

There is no per-operation chat approval token, short expiry window or repeated approval step. Once the relevant switches are ON, invoke the write tool directly with its complete arguments and a unique idempotency key. The server still enforces authenticated-account ownership, input validation, provider permission checks, rate limits, duplicate protection, audit logging and read-after-write verification.

Delete and unschedule tools are explicit mutations: call them only when that exact action is intended and supply the target identifier and a fresh idempotency key. Uploading a workout and scheduling it remain separate operations. A local draft or saved training plan does not automatically create or schedule a Garmin workout.

## Scheduling

The schedule tool accepts an existing numeric Garmin workout ID and a calendar date (`YYYY-MM-DD`). It checks the calendar before POSTing and reads it again after the write. An accepted HTTP response without a matching calendar read-back returns `status: "accepted_unverified"`; inspect Garmin Connect before retrying. Upload and update likewise distinguish provider acceptance from verified read-back. An uncertain provider timeout retains the pending idempotency marker so the same operation cannot be blindly repeated.

### Compact write receipts

Garmin upload, update and schedule tools verify their writes server-side but return compact receipts rather than echoing the complete Garmin workout DTO or calendar object. A successful upload/update receipt includes the workout ID, name, verification status and a small workout summary; a schedule receipt includes the workout ID, date and normalized `workoutScheduleId` (including Garmin's `scheduledWorkoutId` and `scheduleId` aliases). Accepted-but-unverified responses retain the error/status details without returning a large provider payload. Retrieve the complete saved definition only when needed with `garmin_get_workout` or `garmin_get_workout_structured`. Use `garmin_get_calendar(..., compact=true)` for low-token date-range audits, or the default full-detail mode when the embedded workout definition is required. This keeps multi-session plan creation from exhausting the chat context while preserving independent read-after-write verification.

## Full workout-library management

The RunFuel MCP exposes the following Garmin workout tools:

| Purpose | Tool |
|---|---|
| Browse workouts | `garmin_connect_get_workouts`, `garmin_connect_get_all_workouts` |
| Read workout details | `garmin_connect_get_workout` |
| Read a structured editable draft with conversion-loss reporting | `garmin_connect_get_workout_structured` |
| Check library counts | `garmin_connect_get_workout_count` |
| Read scheduled calendar | `garmin_connect_get_calendar` |
| Build and save a validated local draft | `garmin_create_workout_draft` |
| Read a saved draft | `garmin_get_workout_draft` |
| Upload a new workout | `garmin_write_upload_workout` |
| Edit an existing Garmin workout | `garmin_write_update_workout` |
| Schedule a workout | `garmin_write_schedule_workout` |
| Remove a calendar entry | `garmin_write_unschedule_workout` |
| Delete a workout from the Garmin library | `garmin_write_delete_workout` |
| List devices for push | `garmin_connect_get_devices` |
| Request a push to a device | `garmin_write_push_workout_to_device` |

All provider write tools pass through the shared RunFuel global write switch, provider write permission, idempotency and audit controls. Editing replaces the complete workout definition; supply the full new structured workout, not a partial patch. Delete and unschedule are separate operations because the workout library item and calendar entry have different identifiers.

Device listing intentionally returns only the device identifier, display name/type and model needed to select a target. A successful push request is not proof that the physical watch has synchronised.

## Building a multi-week running plan

Start with the read-only `garmin_preview_running_plan` tool. Supply a plan name and 1–84 dated sessions, each containing a complete `StructuredWorkout`. It validates every workout, rejects duplicate dates and returns per-week session count, estimated distance and duration. It does not contact Garmin or write anything. Save the reviewed plan with `garmin_create_training_plan`; manage saved plans with `garmin_list_training_plans`, `garmin_get_training_plan`, `garmin_update_training_plan` and `garmin_delete_training_plan`. Updates and deletes require the revision returned by the last read, preventing stale edits from silently overwriting newer plan changes. Plan CRUD is stored encrypted per RunFuel account and does not itself create or change Garmin workouts. After reviewing a saved plan, create each session as a saved draft and upload/schedule it individually.

A running plan is represented as a dated series of individual structured Garmin workouts. For each planned training day:

1. Create the session as a `StructuredWorkout` with a clear name, warm-up, main set, recoveries and cool-down.
2. Retrieve one dated session with the read-only `garmin_get_training_plan_session(plan_id, session_date)` tool, then save it as a local draft with `garmin_create_workout_draft` and retain its `draft_id`.
3. Review the complete session and intended calendar date.
4. Upload that workout with `garmin_write_upload_workout`.
5. Schedule its returned Garmin `workout_id` with `garmin_write_schedule_workout`.
6. Read the calendar back with `garmin_connect_get_calendar`.

Repeat this for each session in the plan. Rest days do not need a Garmin workout. Use a unique idempotency key per mutation; do not combine an entire multi-week plan into an unreviewed bulk write. This makes partial progress visible and allows a single session to be corrected without silently changing the rest of the plan.

A training plan can include easy runs, long runs, intervals, threshold/tempo sessions, recovery sessions, and cross-training workouts. Pace, heart-rate, cadence, cycling power, duration, distance and repeat-group targets are supported where Garmin's workout DTO has a verified mapping. The plan author should keep progression, recovery and weekly load sensible; Garmin stores and schedules the workouts but does not validate the coaching quality of the plan.

## Compatibility and limitations

Garmin workout DTOs and target behaviour are based on the inspected Taxuspt/garmin_mcp reference and python-garminconnect. Garmin may change these interfaces. Device support differs by model and sport. Garmin Connect acceptance does not prove the watch received the workout. Sync the device using the supported Garmin Connect mobile or Garmin Express workflow for that device, then verify on the watch itself.

Running cadence targets use steps/minute; cycling cadence targets use rpm. Unsupported targets fail validation rather than being silently dropped. Heart-rate zones use a zone number (1–5) or an explicit BPM range. Cycling power supports named zones (1–7) or an absolute watt range. Garmin uses the same power.zone target identifier for either form, distinguished by zoneNumber versus watt bounds. Strength steps support reps, exercise category/name and kilogram weight fields.


## Garmin limitations and verified library mappings

- Walking is not a supported Garmin workout sport type; uploads fail validation rather than being stored without a sport.
- Strength load values are sent in grams with Garmin's kilogram unit descriptor (for example, 40 kg is encoded as 40000).
- Absolute swimming pace ranges are not sent. Garmin's supported swimming secondary target is CSS-offset based and is implemented as a signed seconds offset from configured CSS.
- Workout updates replace the complete workout DTO in place. RunFuel reads the existing workout first and verifies the saved workout name and identifier after the update.
- Calendar scheduling uses the upstream library's schedule_workout and get_scheduled_workouts_by_period methods, then verifies the date entry by read-back.
- Garmin Connect library acceptance and retrieval are distinct from watch synchronisation. RunFuel can list registered devices and request a push to a selected device when the global and Garmin write switches are ON. The push response is reported separately; physical device synchronisation is not independently confirmed.

### Swimming CSS-offset example

A swim step can use a CSS-relative target rather than an absolute pace range:

```json
{
  "name": "CSS 400m",
  "sport": "swimming",
  "steps": [
    {
      "name": "CSS + 5 seconds",
      "duration_type": "distance",
      "duration_value": 400,
      "target": {
        "type": "swim_css_offset",
        "offset_seconds": 5
      }
    }
  ]
}
```

Positive offsets are slower than CSS; negative offsets are faster. The watch interprets the offset using the user's configured Critical Swim Speed.


## Importing and editing an existing Garmin workout

Use `garmin_connect_get_workout_structured(workout_id)` to retrieve a saved Garmin workout as a provider-neutral `StructuredWorkout`. The response includes:

- `structured_workout`: the converted draft, including the original Garmin DTO in metadata.
- `conversion_report.lossless` and `conversion_report.editable`: both must be true before treating the draft as safe to edit.
- `conversion_report.issues`: unsupported or ambiguous Garmin fields that were not represented in the neutral model.

The converter handles supported sport types, ordered executable steps, nested repeat groups, repeat count and repeat flags, time/distance/open/repetition end conditions, heart-rate zones and ranges, pace ranges, cycling power/cadence targets, swim CSS-offset targets, and supported strength exercise/weight fields. It fails closed for unsupported targets, unknown step fields, ambiguous target combinations, unsupported end conditions and multi-segment workouts. The original DTO is retained for audit; retaining it does not make an unsupported conversion editable.

Pass the returned `structured_workout` to `garmin_write_update_workout` only when the report says `editable: true`. The update path also checks that existing targets, repeat behaviour and strength metadata are not silently lost. If conversion reports issues, do not strip the metadata or force an update; keep the raw Garmin workout unchanged until the missing mapping is implemented.

The structured read is read-only. It does not upload, edit, schedule, push or delete anything.


### Structured Garmin import safety notes

The structured import distinguishes executable workout data from Garmin/provider metadata.
Null optional DTO fields and empty Garmin enum placeholders (`id: 0`, `key: null`) are ignored,
while unknown populated fields remain fail-closed. Garmin interval step types map to the
provider-neutral `interval` intensity; unknown step types are preserved as `unknown`, never
silently converted to `easy`, and cannot be uploaded until explicitly corrected. Nullable
repeat controls are preserved as nullable values. Garmin's `preferredEndConditionUnit` is
retained as opaque step metadata and round-tripped unchanged. When Garmin supplies no usable
step description, the importer marks the generated display name as a placeholder and the
conversion as non-lossless/non-editable; the upload adapter rejects that placeholder until
the user supplies a real name. Cadence units inferred from running/cycling sport semantics
are listed in `conversion_report.assumptions`. The original Garmin DTO remains available
in metadata for audit and future adapter improvements.


### Garmin native step-type mapping: easy and other running intensities

The structured model accepts semantic intensities such as `easy`, `steady`, `tempo`,
`threshold` and `vo2max`. Garmin's workout DTO does not expose separate native
step types for those intensities. RunFuel therefore maps each of them to Garmin's
generic `interval` step type. The semantic label is retained in the step description
(for example, a neutral step named `Run (easy)` is displayed as `Run (easy)` in
Garmin Connect).

On structured read-back, Garmin returns only its native `interval` type. RunFuel
therefore imports that step as neutral intensity `interval`; it does not guess whether
the original intent was easy, steady, tempo, threshold or VO2max. This is an expected
provider limitation, not a failed duration or name round trip. Warm-up, cool-down,
recovery and rest retain their distinct Garmin step types.

This mapping has been exercised in a live Garmin acceptance test. Garmin accepted a
sample workout, and the structured read-back verified all three steps and durations.
The easy run step was stored as Garmin `interval` while retaining its `Run (easy)` description. The
automated regression tests in `test_garmin_intensity_mapping.py` lock this behaviour
for easy/steady/tempo/threshold/VO2max and the distinct warmup/cooldown/recovery/rest
mappings.
