# API support matrix

Legend: **Implemented** means code exists on `develop`; it does not imply live-account acceptance. **Pending** means not exposed as a production-ready tool.

## MyFitnessPal

| Operation | Status | Notes |
|---|---|---|
| Native login / refresh | Implemented | Ported from RunFuel; reverse-engineered identity flow |
| Per-user encrypted session | Implemented | Redis-backed Fernet vault |
| Daily food diary | Implemented | Date-scoped |
| Exercise diary read | Implemented | Via diary `types=exercise_entry` |
| Food search / details | Implemented | Native REST |
| Add food | Implemented | Nested food ID and serving_size payload |
| Delete food | Implemented | Read-before-delete and read-after-delete |
| Edit existing food | Unsupported | No documented REST edit endpoint |
| Weight read / write | Implemented | Date-filtered read; POST upserts by date |
| Water read | Implemented | Website JSON endpoint |
| Add water | Implemented | Reads current total, adds, writes, reads back |
| Set water total | Implemented | Explicit replace semantics; reads back |
| Nutrient goals read / write | Implemented | MFP controls effective date |
| Built-in exercise search | Unsupported | Referenced REST API has no built-in exercise search |
| Create custom exercise | Implemented | Custom catalogue item |
| Log / delete exercise | Implemented | Native REST diary operations |
| Cookie compatibility mode | Implemented (read-only) | One-time browser link; isolated encrypted cookie record; native sign-in preferred |

## Garmin Connect

| Operation | Status | Notes |
|---|---|---|
| Credential login | Implemented | Password not persisted |
| MFA | Implemented | Encrypted cross-request challenge state; live account test pending |
| Encrypted token persistence | Implemented | Per-principal token archive |
| Workout library list / detail | Implemented | Adapter uses python-garminconnect |
| Structured workout validation | Implemented | Provider-neutral Pydantic schema |
| Encrypted internal workout drafts | Implemented | Per-principal encrypted Redis record with 90-day default retention |
| Draft upload status | Implemented | Stores Garmin ID and verified upload result after successful upload |
| Workout upload | Implemented | Calls upstream `upload_workout` |
| Upload read-back verification | Implemented | Retrieves uploaded workout ID |
| Calendar read | Implemented | Upstream get_scheduled_workouts_by_period library method |
| Calendar schedule | Implemented | Upstream schedule_workout method; checks before and after via calendar read-back |
| Calendar unschedule | Implemented | Uses Garmin scheduled calendar-entry ID, separate from workout ID |
| Workout delete | Implemented | Requires explicit approval and write permission; read-back result reported |
| Workout update | Implemented | Read-before-write, complete DTO replacement, identifier/name read-back |
| Recent and date-paginated activities | Implemented | Compact list/detail; date history supports pagination |
| Activity detail normalization | Implemented | Preserves Garmin source fields and adds labelled SI distance, speed, pace, HR, cadence and elevation values where present |
| Activity splits / laps | Implemented | Garmin activity splits endpoint |
| GPS route points | Implemented | Explicit opt-in FIT download; downsampled to caller limit |
| Daily summary / steps | Implemented | Raw Garmin source fields preserved |
| Sleep / HRV / training status / readiness | Implemented | HRV time series opt-in |
| Body Battery / resting HR / stress | Implemented | Date-bounded |
| Garmin weigh-ins / hydration | Implemented | Read operations |
| Garmin weigh-in write | Implemented | Upstream add_weigh_in; date history read-back returned, automatic match pending live schema confirmation |
| Garmin hydration write | Implemented | Upstream add_hydration_data; daily read-back returned, automatic match pending live schema confirmation |
| Additional wellness and profile fields | Pending | More reference modules remain to be ported |
| Activity title / description updates | Implemented | Uses upstream update_activity method and verifies saved fields |
| Other activity metadata (type, RPE, feel) | Pending | Needs field-specific payload verification |
| Body composition read / write | Implemented | Upstream date-range read and FIT upload; read-back returned, automatic field match pending live schema confirmation |
| Device discovery / push request | Implemented | Device list and separately approved push request; provider response returned |
| Watch sync confirmation | Not available | Garmin Connect acceptance or push acceptance is not proof of physical-device sync |

## Workout target support

- Time, distance, open-ended and repetition-count steps.
- Repeat groups with Garmin repeat step type, smart-repeat flag and depth-first step numbering.
- Running pace targets in seconds/km converted to Garmin m/s.
- Swimming workout templates support time/distance/open steps and CSS-offset pace targets as Garmin secondary targets; absolute seconds-per-100m ranges are rejected.
- Named heart-rate zones and custom BPM ranges.
- Cycling power zones and absolute watt ranges (both use Garmin's power-zone target DTO, with either `zoneNumber` or watt bounds).
- Strength reps, exercise category/name and kilogram weight fields.
- Running and cycling speed targets in m/s use Garmin's `speed.zone` target ID.
- Walking workouts are rejected: the Garmin workout API has no supported walking workout sport type.
- Running cadence targets in steps/minute and cycling cadence targets in rpm use Garmin's cadence target DTO.


## MyFitnessPal exercise catalogue limitation

The referenced MyFitnessPal REST API has no public exercise-catalog search endpoint. RunFuel therefore supports creating a custom exercise and logging it, plus reading/deleting diary exercise entries. It does not claim to search the built-in public exercise catalogue. The upstream API reference lists a separate GraphQL SearchExercisesQuery, but that flow is not implemented or live-verified here.
