"""Convert provider-neutral workouts to Garmin Connect workout DTOs.

The DTO field conventions are adapted from Taxuspt/garmin_mcp, which delegates
uploads to python-garminconnect. Live provider acceptance still requires a
connected Garmin account and post-upload retrieval.
"""
from __future__ import annotations

import math

from runfuel.models.workout import StructuredWorkout, WorkoutStep

SPORTS = {
    "running": (1, "running"), "cycling": (2, "cycling"),
    "swimming": (4, "swimming"), "strength": (5, "strength_training"),
    "other": (3, "other"), "walking": (6, "walking"),
}
STEP_IDS = {"warmup": (1, "warmup"), "cooldown": (2, "cooldown"),
            "easy": (3, "interval"), "steady": (3, "interval"),
            "tempo": (3, "interval"), "threshold": (3, "interval"),
            "vo2max": (3, "interval"), "interval": (3, "interval"),
            "recovery": (4, "recovery"), "rest": (5, "rest"), "strength": (3, "interval")}
END_IDS = {"open": (1, "lap.button"), "time": (2, "time"),
           "distance": (3, "distance"), "repetitions": (7, "iterations"), "reps": (10, "reps")}

# Garmin adds server-owned fields on read-back. Compare every workout-defining
# field sent by RunFuel while ignoring provider metadata such as author IDs.
_VERIFY_WORKOUT_KEYS = {
    "workoutName", "description", "estimatedDurationInSecs", "estimatedDistanceInMeters",
    "sportTypeId", "sportTypeKey", "segmentOrder", "workoutSegments", "sportType",
    "workoutSteps", "type", "stepOrder", "stepType", "description",
    "numberOfIterations", "smartRepeat", "skipLastRestStep", "endCondition", "endConditionValue",
    "preferredEndConditionUnit",
    "targetType", "targetValueOne", "targetValueTwo", "zoneNumber",
    "secondaryTargetType", "secondaryTargetValueOne", "secondaryTargetValueTwo",
    "category", "exerciseName", "weightValue", "weightUnit",
    "stepTypeId", "stepTypeKey", "conditionTypeId", "conditionTypeKey",
    "workoutTargetTypeId", "workoutTargetTypeKey", "unitId", "unitKey", "factor",
}


def _workout_verification_projection(value):
    if isinstance(value, dict):
        return {
            key: _workout_verification_projection(child)
            for key, child in value.items()
            if key in _VERIFY_WORKOUT_KEYS
        }
    if isinstance(value, list):
        return [_workout_verification_projection(child) for child in value]
    return value


def _workout_values_match(expected, actual) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and _workout_values_match(value, actual[key])
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(
            _workout_values_match(left, right) for left, right in zip(expected, actual)
        )
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        return (isinstance(actual, (int, float)) and not isinstance(actual, bool)
                and math.isclose(float(expected), float(actual), rel_tol=1e-6, abs_tol=1e-6))
    return expected == actual


def workout_readback_matches(expected: dict, actual: dict) -> bool:
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return False
    projected = _workout_verification_projection(expected)
    return bool(projected) and _workout_values_match(
        projected, _workout_verification_projection(actual)
    )


def _workout_receipt(value: dict | None) -> dict | None:
    """Return a compact summary instead of Garmin's full workout DTO."""
    if not isinstance(value, dict):
        return None
    segments = value.get("workoutSegments") or []
    top_level_steps = total_steps = 0
    def count_steps(steps):
        if not isinstance(steps, list):
            return 0
        return sum(1 + count_steps(step.get("workoutSteps") or [])
                   for step in steps if isinstance(step, dict))
    if isinstance(segments, list):
        for segment in segments:
            if isinstance(segment, dict):
                steps = segment.get("workoutSteps") or []
                if isinstance(steps, list):
                    top_level_steps += len(steps)
                    total_steps += count_steps(steps)
    sport = value.get("sportType")
    return {
        "workout_id": value.get("workoutId"),
        "workoutName": value.get("workoutName"),
        "sport": sport.get("sportTypeKey") if isinstance(sport, dict) else None,
        "estimated_duration_seconds": value.get("estimatedDurationInSecs"),
        "estimated_distance_meters": value.get("estimatedDistanceInMeters"),
        "top_level_step_count": top_level_steps,
        "total_step_count": total_steps,
    }


def _schedule_receipt(value: dict | None) -> dict | None:
    """Return identifiers/date metadata, normalizing Garmin's schedule-ID aliases."""
    if not isinstance(value, dict):
        return None
    receipt = {key: value[key] for key in
               ("scheduledWorkoutId", "workoutScheduleId", "scheduleId",
                "workoutId", "date", "createdDate")
               if key in value and isinstance(value[key], (str, int, float))}
    schedule_id = next((value[key] for key in
                        ("workoutScheduleId", "scheduledWorkoutId", "scheduleId")
                        if value.get(key) is not None), None)
    if schedule_id is not None:
        receipt["workoutScheduleId"] = schedule_id
    return receipt


def _calendar_receipt(value: dict) -> dict:
    """Project a full Garmin calendar entry onto stable, compact planning fields."""
    workout = value.get("workout") if isinstance(value.get("workout"), dict) else {}
    sport = workout.get("sportType") or value.get("sportType") or {}
    if isinstance(sport, dict):
        sport = sport.get("sportTypeKey") or sport.get("sportTypeName")
    schedule_id = next((value[key] for key in
                        ("workoutScheduleId", "scheduledWorkoutId", "scheduleId")
                        if value.get(key) is not None), None)
    workout_id = value.get("workoutId") or workout.get("workoutId")
    fields = {
        "workoutScheduleId": schedule_id,
        "workoutId": workout_id,
        "date": value.get("date") or value.get("scheduleDate") or value.get("calendarDate"),
        "workoutName": workout.get("workoutName") or value.get("workoutName") or value.get("name"),
        "sport": sport,
        "estimatedDistanceInMeters": workout.get("estimatedDistanceInMeters")
            or value.get("estimatedDistanceInMeters"),
        "estimatedDurationInSecs": workout.get("estimatedDurationInSecs")
            or value.get("estimatedDurationInSecs"),
    }
    return {key: item for key, item in fields.items() if item is not None}


def _provider_id_receipt(value: dict | None, key: str) -> dict | None:
    """Keep only the provider-generated identifier from a write response."""
    if not isinstance(value, dict):
        return None
    return {key: value[key]} if key in value and isinstance(value[key], (str, int)) else {}


def _step_lists(value: dict) -> list:
    segments = value.get("workoutSegments") or []
    if not isinstance(segments, list):
        return []
    return [
        segment.get("workoutSteps") or []
        for segment in segments if isinstance(segment, dict)
    ]


def _merge_existing_provider_fields(existing: dict, replacement: dict) -> dict:
    """Carry provider-owned metadata through a structured edit without changing its semantics."""
    import copy
    merged = copy.deepcopy(replacement)
    for key in ("subSportType", "estimateType", "isWheelchair", "estimatedDistanceUnit",
                "avgTrainingSpeed", "author", "atpPlanId", "workoutThumbnailUrl", "shared"):
        if key in existing:
            merged[key] = copy.deepcopy(existing[key])
    old_segments = existing.get("workoutSegments") or []
    new_segments = merged.get("workoutSegments") or []
    for old_segment, new_segment in zip(old_segments, new_segments):
        for key in ("avgTrainingSpeed", "subSportType"):
            if key in old_segment:
                new_segment[key] = copy.deepcopy(old_segment[key])
        old_steps = old_segment.get("workoutSteps") or []
        new_steps = new_segment.get("workoutSteps") or []
        def preserve_step_metadata(old_items, new_items):
            for old_step, new_step in zip(old_items, new_items):
                for key in ("subSportType", "strokeType", "equipmentType", "targetValueUnit",
                            "stepId", "workoutStepId", "childStepId", "stepAudioNote"):
                    if key in old_step:
                        new_step[key] = copy.deepcopy(old_step[key])
                if old_step.get("type") == "RepeatGroupDTO" and new_step.get("type") == "RepeatGroupDTO":
                    preserve_step_metadata(old_step.get("workoutSteps") or [],
                                           new_step.get("workoutSteps") or [])
        preserve_step_metadata(old_steps, new_steps)
    return merged


def _assert_existing_features_preserved(
    existing: dict, replacement: dict, workout: StructuredWorkout,
) -> None:
    """Fail closed when a replacement would silently discard Garmin-only features.

    The structured model is intentionally provider-neutral. Until every Garmin
    detail DTO field has a lossless reverse mapping, updates must preserve
    existing targets, repeat-group controls and strength exercise metadata.
    """
    conversion_issues = workout.metadata.get("garmin_conversion_issues")
    if conversion_issues:
        raise ValueError(
            "This Garmin workout contains unsupported or ambiguous fields and is not safe to update: "
            + "; ".join(str(issue) for issue in conversion_issues[:10])
        )
    # A caller can submit a newly constructed replacement instead of the
    # structured import. Re-inspect the live DTO so that this path cannot
    # bypass fail-closed handling for unknown populated Garmin fields.
    existing_conversion = from_garmin_dto(existing)
    existing_issues = existing_conversion["conversion_report"]["issues"]
    if existing_issues:
        raise ValueError(
            "The existing Garmin workout contains unsupported or ambiguous fields and is not safe to update: "
            + "; ".join(str(issue) for issue in existing_issues[:10])
        )
    old_segments = _step_lists(existing)
    new_segments = _step_lists(replacement)

    def compare_steps(old_steps, new_steps, model_steps, path: str) -> None:
        for index, old in enumerate(old_steps):
            step_path = f"{path}[{index}]"
            if not isinstance(old, dict):
                continue
            if index >= len(new_steps) or not isinstance(new_steps[index], dict):
                if _step_has_provider_features(old):
                    raise ValueError(
                        f"Update would remove Garmin-specific workout data at {step_path}; "
                        "read and preserve the existing target/repeat/exercise details first."
                    )
                continue
            new = new_steps[index]
            if index >= len(model_steps):
                if _step_has_provider_features(old):
                    raise ValueError(
                        f"Update would remove Garmin-specific workout data at {step_path}."
                    )
                continue
            model_step = model_steps[index]
            old_target = old.get("targetType") or {}
            new_target = new.get("targetType") or {}
            old_target_key = old_target.get("workoutTargetTypeKey", "no.target")
            if old_target_key != "no.target":
                target_keys = (
                    "targetType", "targetValueOne", "targetValueTwo", "zoneNumber",
                    "secondaryTargetType", "secondaryTargetValueOne",
                    "secondaryTargetValueTwo",
                )
                if (any(old.get(key) != new.get(key) for key in target_keys)
                        and "target" not in model_step.model_fields_set):
                    raise ValueError(
                        f"Update would change or discard the existing Garmin target at {step_path}; "
                        "include an explicit target in the replacement to confirm that change."
                    )
            if old.get("type") == "RepeatGroupDTO":
                for key, model_key in (
                    ("smartRepeat", "smart_repeat"),
                    ("skipLastRestStep", "skip_last_rest_step"),
                ):
                    if (old.get(key) is not None and old.get(key) != new.get(key)
                            and model_key not in model_step.model_fields_set):
                        raise ValueError(
                            f"Update would change existing repeat-group field '{key}' at {step_path}; "
                            "include the field explicitly to confirm that change."
                        )
            for key, model_key in (
                ("category", "exercise_category"),
                ("exerciseName", "exercise_name"),
                ("weightValue", "weight_value"),
                ("weightUnit", "weight_unit"),
                ("preferredEndConditionUnit", "preferred_end_condition_unit"),
            ):
                if (old.get(key) is not None and old.get(key) != new.get(key)
                        and model_key not in model_step.model_fields_set):
                    raise ValueError(
                        f"Update would change or discard existing strength metadata '{key}' at {step_path}; "
                        "include the field explicitly to confirm that change."
                    )
            old_children = old.get("workoutSteps") or []
            new_children = new.get("workoutSteps") or []
            if old_children:
                if old.get("type") != "RepeatGroupDTO" or new.get("type") != "RepeatGroupDTO":
                    raise ValueError(
                        f"Update would flatten or remove an existing repeat group at {step_path}."
                    )
                compare_steps(
                    old_children, new_children, model_step.steps,
                    step_path + ".workoutSteps",
                )

    def _step_has_provider_features(step: dict) -> bool:
        target = step.get("targetType") or {}
        return (
            target.get("workoutTargetTypeKey", "no.target") != "no.target"
            or step.get("type") == "RepeatGroupDTO"
            or any(step.get(key) is not None for key in
                   ("category", "exerciseName", "weightValue", "weightUnit",
                    "preferredEndConditionUnit"))
            or bool(step.get("workoutSteps"))
        )

    if len(old_segments) != len(new_segments):
        if any(_step_has_provider_features(step)
               for steps in old_segments for step in steps if isinstance(step, dict)):
            raise ValueError(
                "Update would change the existing Garmin workout segment structure "
                "and may discard provider-specific step data."
            )
        return
    for index, (old_steps, new_steps) in enumerate(zip(old_segments, new_segments)):
        compare_steps(
            old_steps, new_steps, workout.steps,
            f"workoutSegments[{index}].workoutSteps",
        )



def _target(target, sport: str) -> dict:
    if target.type == "none":
        return {"targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}}
    if target.type == "swim_css_offset":
        if sport != "swimming":
            raise ValueError("Swim CSS-offset targets are only supported for swimming workouts.")
        return {
            "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1},
            "secondaryTargetType": {"workoutTargetTypeId": 17, "workoutTargetTypeKey": "swim.css.offset", "displayOrder": 2},
            "secondaryTargetValueOne": target.offset_seconds,
            "secondaryTargetValueTwo": 0.0,
        }
    if target.type == "heart_rate":
        result = {"targetType": {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone", "displayOrder": 4}}
        if target.zone_number is not None:
            result["zoneNumber"] = target.zone_number
        elif target.minimum is not None:
            result.update(targetValueOne=target.minimum, targetValueTwo=target.maximum)
        return result
    if target.type == "power_zone":
        if sport != "cycling":
            raise ValueError("Power zone targets are only supported for cycling.")
        if target.zone_number is None:
            raise ValueError("Cycling power zone targets require zone_number 1–7.")
        return {
            "targetType": {"workoutTargetTypeId": 2, "workoutTargetTypeKey": "power.zone", "displayOrder": 2},
            "zoneNumber": target.zone_number,
        }
    if target.type == "pace":
        if sport not in {"running", "walking", "swimming"}:
            raise ValueError("Pace targets are only valid for running, walking or swimming.")
        # Internal pace bounds are seconds/km; Garmin expects metres/second.
        result = {"targetType": {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone", "displayOrder": 6}}
        if target.minimum is not None:
            distance_m = 100.0 if sport == "swimming" else 1000.0
            expected_unit = "seconds_per_100m" if sport == "swimming" else "seconds_per_km"
            if target.unit != expected_unit:
                raise ValueError(f"{sport} pace targets require unit='{expected_unit}'.")
            fast, slow = target.minimum, target.maximum
            if fast <= 0 or slow <= 0:
                raise ValueError("Pace target values must be positive.")
            fast_speed, slow_speed = distance_m / fast, distance_m / slow
            if sport == "swimming":
                raise ValueError(
                    "Absolute swim pace ranges are not supported by Garmin's workout DTO. "
                    "Use an open/time/distance swim step until CSS-offset targets are implemented."
                )
            # Garmin's pace.zone DTO stores the faster (higher m/s) bound first.
            result.update(targetValueOne=fast_speed, targetValueTwo=slow_speed)
        return result
    if target.type == "power":
        if sport != "cycling":
            raise ValueError("Absolute power targets are only supported for cycling.")
        result = {"targetType": {"workoutTargetTypeId": 2, "workoutTargetTypeKey": "power.zone"}}
        if target.minimum is not None:
            result.update(targetValueOne=target.minimum, targetValueTwo=target.maximum)
        return result
    if target.type == "cadence":
        if sport not in {"running", "cycling"}:
            raise ValueError("Cadence targets are only supported for running and cycling.")
        return {
            "targetType": {"workoutTargetTypeId": 3, "workoutTargetTypeKey": "cadence", "displayOrder": 3},
            "targetValueOne": target.minimum,
            "targetValueTwo": target.maximum,
        }
    if target.type == "speed":
        if sport not in {"running", "cycling"}:
            raise ValueError("Speed targets are currently mapped for running and cycling only.")
        result = {"targetType": {"workoutTargetTypeId": 5, "workoutTargetTypeKey": "speed.zone", "displayOrder": 5}}
        if target.minimum is not None:
            result.update(targetValueOne=target.minimum, targetValueTwo=target.maximum)
        return result
    raise ValueError(f"Unsupported target type: {target.type}")


def from_garmin_dto(value: dict) -> dict:
    """Convert Garmin's detail DTO to a structured draft with an explicit loss report.

    Unknown Garmin fields are never silently treated as editable. The complete
    original DTO is retained in metadata, while conversion_report lists every
    unsupported or ambiguous feature that needs attention before an update.
    """
    from runfuel.models.workout import WorkoutTarget

    if not isinstance(value, dict):
        raise ValueError("Garmin workout detail must be an object.")
    sport_obj = value.get("sportType") or {}
    sport_key = sport_obj.get("sportTypeKey") if isinstance(sport_obj, dict) else None
    sport_by_key = {
        "running": "running", "cycling": "cycling", "swimming": "swimming",
        "walking": "walking", "strength_training": "strength", "strength": "strength",
        "other": "other",
    }
    sport = sport_by_key.get(sport_key)
    issues: list[str] = []
    assumptions: list[str] = []
    if sport is None:
        sport = "other"
        issues.append(f"Unsupported or missing Garmin sport type: {sport_key!r}.")

    def is_empty_garmin_enum(value) -> bool:
        if value in (None, "", "GENERIC", "NONE", "none"):
            return True
        if not isinstance(value, dict):
            return False
        # Garmin's actual enum DTOs use type-specific property names
        # (e.g. strokeTypeId/strokeTypeKey), not the generic id/key
        # aliases used by a few fixtures and provider responses.
        id_fields = [key for key in value if key == "id" or key.endswith("Id")]
        key_fields = [key for key in value if key == "key" or key.endswith("Key")]
        return (
            any(value.get(key) == 0 for key in id_fields)
            and any(value.get(key) is None for key in key_fields)
        )

    def target_from_step(step: dict, step_path: str) -> WorkoutTarget:
        primary = step.get("targetType") or {}
        key = primary.get("workoutTargetTypeKey", "no.target") if isinstance(primary, dict) else "no.target"
        one, two = step.get("targetValueOne"), step.get("targetValueTwo")
        zone = step.get("zoneNumber")
        secondary = step.get("secondaryTargetType") or {}
        secondary_key = secondary.get("workoutTargetTypeKey") if isinstance(secondary, dict) else None
        if key != "no.target" and secondary_key not in (None, "no.target"):
            if secondary_key != "swim.css.offset":
                issues.append(f"{step_path}: unsupported secondary target {secondary_key!r}.")
            else:
                issues.append(f"{step_path}: simultaneous primary and CSS-offset targets are not representable.")
        if key == "no.target":
            # Garmin commonly serializes zero-valued defaults alongside a
            # no-target descriptor. Ignore those neutral defaults, but never
            # silently discard populated values or a zone number.
            if one not in (None, 0, 0.0) or two not in (None, 0, 0.0) or zone is not None:
                issues.append(f"{step_path}: no-target descriptor contains populated primary target values.")
            if secondary_key == "swim.css.offset":
                offset = step.get("secondaryTargetValueOne")
                secondary_two = step.get("secondaryTargetValueTwo")
                if secondary_two not in (None, 0, 0.0):
                    issues.append(f"{step_path}: CSS-offset target contains an unsupported second value.")
                if offset is not None:
                    return WorkoutTarget(type="swim_css_offset", offset_seconds=float(offset))
                issues.append(f"{step_path}: CSS-offset target has no offset value.")
            elif secondary_key not in (None, "no.target"):
                issues.append(f"{step_path}: unsupported secondary target {secondary_key!r}.")
            elif (step.get("secondaryTargetValueOne") not in (None, 0, 0.0)
                  or step.get("secondaryTargetValueTwo") not in (None, 0, 0.0)):
                issues.append(f"{step_path}: no-target descriptor contains populated secondary target values.")
            return WorkoutTarget()
        if key == "heart.rate.zone":
            if zone is not None:
                if one is not None or two is not None:
                    issues.append(f"{step_path}: heart-rate zone and explicit range are both present.")
                return WorkoutTarget(type="heart_rate", zone_number=int(zone))
            if one is not None and two is not None:
                if step.get("targetValueUnit") in (None, ""):
                    assumptions.append(
                        f"{step_path}: heart-rate target unit is null; interpreted Garmin target values as beats per minute."
                    )
                return WorkoutTarget(type="heart_rate", minimum=float(one), maximum=float(two), unit="bpm")
            issues.append(f"{step_path}: heart-rate target is missing a zone or complete range.")
        elif key == "power.zone":
            if zone is not None:
                if one is not None or two is not None:
                    issues.append(f"{step_path}: power zone and explicit watt range are both present.")
                return WorkoutTarget(type="power_zone", zone_number=int(zone), unit="zone")
            if one is not None and two is not None:
                if step.get("targetValueUnit") in (None, ""):
                    assumptions.append(
                        f"{step_path}: power target unit is null; interpreted Garmin target values as watts."
                    )
                return WorkoutTarget(type="power", minimum=float(one), maximum=float(two), unit="watts")
            issues.append(f"{step_path}: power target is missing a zone or complete watt range.")
        elif key == "cadence":
            if one is not None and two is not None:
                unit = "rpm" if sport == "cycling" else "steps_per_minute"
                if step.get("targetValueUnit") in (None, ""):
                    assumptions.append(
                        f"{step_path}: cadence unit inferred from {sport} sport semantics as {unit}."
                    )
                return WorkoutTarget(type="cadence", minimum=float(one), maximum=float(two), unit=unit)
            issues.append(f"{step_path}: cadence target is missing a complete range.")
        elif key == "pace.zone":
            if one is not None and two is not None and float(one) > 0 and float(two) > 0:
                if sport == "swimming":
                    issues.append(f"{step_path}: absolute swim pace targets cannot currently be edited losslessly.")
                else:
                    if step.get("targetValueUnit") in (None, ""):
                        assumptions.append(
                            f"{step_path}: pace.zone target unit is null; interpreted Garmin target values as metres per second."
                        )
                    pace_bounds = sorted((1000.0 / float(one), 1000.0 / float(two)))
                    return WorkoutTarget(
                        type="pace", minimum=pace_bounds[0],
                        maximum=pace_bounds[1], unit="seconds_per_km",
                    )
            else:
                issues.append(f"{step_path}: pace target is missing a complete positive speed range.")
        elif key == "speed.zone":
            if one is not None and two is not None and float(one) > 0 and float(two) > 0:
                if step.get("targetValueUnit") in (None, ""):
                    assumptions.append(
                        f"{step_path}: speed.zone target unit is null; interpreted Garmin target values as metres per second."
                    )
                return WorkoutTarget(
                    type="speed", minimum=float(one), maximum=float(two), unit="mps",
                )
            issues.append(f"{step_path}: speed target is missing a complete positive metres-per-second range.")
        else:
            issues.append(f"{step_path}: unsupported Garmin target type {key!r}.")
        return WorkoutTarget()

    def convert_steps(items, path: str):
        converted = []
        if not isinstance(items, list):
            issues.append(f"{path}: workoutSteps is not a list.")
            return converted
        for index, step in enumerate(items):
            step_path = f"{path}[{index}]"
            if not isinstance(step, dict):
                issues.append(f"{step_path}: step is not an object.")
                continue
            supported_step_fields = {
                "type", "stepOrder", "stepType", "description", "stepName",
                "endCondition", "endConditionValue", "targetType", "targetValueOne",
                "targetValueTwo", "zoneNumber", "secondaryTargetType",
                "secondaryTargetValueOne", "secondaryTargetValueTwo", "category",
                "exerciseName", "weightValue", "weightUnit", "numberOfIterations",
                "smartRepeat", "skipLastRestStep", "workoutSteps", "childStepId",
                "stepId", "workoutStepId", "strokeType", "equipmentType",
                "targetValueUnit", "subSportType", "preferredEndConditionUnit",
            }
            # Garmin includes many optional DTO properties on every step. Null
            # values carry no workout semantics and must not make an otherwise
            # ordinary workout non-editable. Unknown populated fields still fail
            # closed because their meaning cannot be represented safely.
            for field, field_value in step.items():
                if field not in supported_step_fields and field_value is not None:
                    issues.append(f"{step_path}: unsupported Garmin step field {field!r}.")
            if step.get("subSportType") not in (None, "GENERIC"):
                issues.append(f"{step_path}: unsupported Garmin sub-sport type {step.get('subSportType')!r}.")
            for neutral_field in ("strokeType", "equipmentType", "targetValueUnit"):
                neutral_value = step.get(neutral_field)
                if not is_empty_garmin_enum(neutral_value):
                    issues.append(f"{step_path}: unsupported {neutral_field} value {neutral_value!r}.")
            preferred_unit = step.get("preferredEndConditionUnit")
            if preferred_unit is not None and not isinstance(preferred_unit, dict):
                issues.append(
                    f"{step_path}: preferred end-condition unit has unsupported value {preferred_unit!r}."
                )
            step_type = step.get("type")
            raw_description = step.get("description")
            if raw_description is None:
                raw_description = step.get("stepName")
            if not isinstance(raw_description, str) or not raw_description.strip():
                # The model requires a display name, so use a stable placeholder,
                # but mark the import non-lossless: writing it back would replace
                # Garmin's missing/blank description with invented text.
                description = f"Step {index + 1}"
                name_is_placeholder = True
                issues.append(f"{step_path}: Garmin step has no description; a placeholder name was generated.")
            else:
                description = raw_description.strip()[:100]
                name_is_placeholder = False
            if step_type == "RepeatGroupDTO":
                children = convert_steps(step.get("workoutSteps") or [], step_path + ".workoutSteps")
                iterations = step.get("numberOfIterations")
                if not isinstance(iterations, int) or isinstance(iterations, bool) or iterations < 2:
                    issues.append(f"{step_path}: repeat group has unsupported iteration count {iterations!r}.")
                    continue
                if not children:
                    issues.append(f"{step_path}: repeat group contains no convertible child steps.")
                    continue
                converted.append(WorkoutStep(
                    name=description, name_is_placeholder=name_is_placeholder,
                    intensity="interval", duration_type="repetitions", repetitions=iterations,
                    preferred_end_condition_unit=preferred_unit,
                    skip_last_rest_step=step.get("skipLastRestStep", False),
                    smart_repeat=step.get("smartRepeat", False), steps=children,
                ))
                continue
            if step_type != "ExecutableStepDTO":
                issues.append(f"{step_path}: unsupported Garmin step DTO type {step_type!r}.")
                continue
            condition = step.get("endCondition") or {}
            condition_key = condition.get("conditionTypeKey") if isinstance(condition, dict) else None
            duration_map = {
                "time": "time", "distance": "distance",
                "lap.button": "open", "iterations": "open", "reps": "reps",
            }
            duration_type = duration_map.get(condition_key)
            if duration_type is None:
                issues.append(f"{step_path}: unsupported end condition {condition_key!r}.")
                continue
            raw_duration = step.get("endConditionValue")
            duration_value = None if duration_type == "open" else raw_duration
            if duration_type != "open" and (
                isinstance(duration_value, bool) or not isinstance(duration_value, (int, float))
                or not math.isfinite(float(duration_value)) or float(duration_value) <= 0
            ):
                issues.append(f"{step_path}: missing or invalid {condition_key} end-condition value.")
                continue
            step_type_obj = step.get("stepType") or {}
            step_key = step_type_obj.get("stepTypeKey") if isinstance(step_type_obj, dict) else None
            intensity_map = {
                "warmup": "warmup", "cooldown": "cooldown",
                "recovery": "recovery", "rest": "rest", "interval": "interval",
            }
            if step_key in intensity_map:
                intensity = intensity_map[step_key]
            elif duration_type == "reps":
                intensity = "strength"
            else:
                intensity = "unknown"
                issues.append(
                    f"{step_path}: unrecognised step type {step_key!r}; preserved as unknown, not guessed."
                )
            if duration_type == "reps" and sport != "strength":
                issues.append(f"{step_path}: repetition-count step appears in non-strength sport.")
                continue
            kwargs = {
                "name": description, "name_is_placeholder": name_is_placeholder,
                "intensity": intensity, "duration_type": duration_type,
                "duration_value": duration_value,
                "preferred_end_condition_unit": preferred_unit,
                "target": target_from_step(step, step_path),
                # Garmin can populate exercise metadata on ordinary sport steps too
                # (for example category/exerciseName="RUN"), not only strength reps.
                "exercise_category": step.get("category"),
                "exercise_name": step.get("exerciseName"),
            }
            if duration_type == "reps":
                kwargs["intensity"] = "strength"
                weight = step.get("weightValue")
                weight_unit = step.get("weightUnit") or {}
                if weight is not None:
                    unit_key = weight_unit.get("unitKey") if isinstance(weight_unit, dict) else None
                    if unit_key == "kilogram":
                        kwargs["weight_value"] = float(weight) / 1000.0
                        kwargs["weight_unit"] = "kilogram"
                    else:
                        issues.append(f"{step_path}: unsupported strength weight unit {unit_key!r}.")
            converted.append(WorkoutStep(**kwargs))
        return converted

    # Audit the workout and segment envelopes as well as individual steps.
    # Provider-generated identifiers/timestamps are deliberately outside
    # portable workout semantics; every other populated unknown field must
    # block an editable/lossless claim until it is explicitly mapped.
    def is_empty_distance_unit(value) -> bool:
        return isinstance(value, dict) and all(item is None for item in value.values())

    supported_workout_fields = {
        "workoutId", "ownerId", "createdDate", "updatedDate",
        "createdDateLocal", "updatedDateLocal", "lastModifiedDate",
        "workoutName", "description", "estimatedDurationInSecs",
        "estimatedDistanceInMeters", "sportType", "workoutSegments",
        # Garmin-generated/provenance/presentation fields. These are retained
        # in the original DTO but do not alter portable workout semantics.
        "author", "atpPlanId", "avgTrainingSpeed",
        "workoutThumbnailUrl", "shared", "subSportType", "estimateType", "isWheelchair",
    }
    if value.get("subSportType") not in (None, "GENERIC"):
        issues.append(f"$: unsupported Garmin sub-sport type {value.get('subSportType')!r}.")
    if value.get("estimateType") not in (None, "TIME_ESTIMATED", "DISTANCE_ESTIMATED"):
        issues.append(f"$: unsupported Garmin estimate type {value.get('estimateType')!r}.")
    if value.get("isWheelchair") is not None and not isinstance(value.get("isWheelchair"), bool):
        issues.append("$: Garmin isWheelchair flag is not a boolean.")
    for field, field_value in value.items():
        if field == "estimatedDistanceUnit" and is_empty_distance_unit(field_value):
            continue
        if field not in supported_workout_fields and field_value is not None:
            issues.append(f"$: unsupported Garmin workout field {field!r}.")

    segments = value.get("workoutSegments") or []
    if not isinstance(segments, list) or not segments:
        raise ValueError("Garmin workout has no readable workoutSegments.")
    if len(segments) != 1:
        issues.append(f"Workout contains {len(segments)} segments; the structured model currently supports one.")
    all_steps = []
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict):
            issues.append(f"workoutSegments[{index}] is not an object.")
            continue
        supported_segment_fields = {
            "segmentOrder", "sportType", "sportTypeId", "sportTypeKey",
            "workoutSteps", "avgTrainingSpeed", "subSportType",
        }
        if segment.get("subSportType") not in (None, "GENERIC"):
            issues.append(f"workoutSegments[{index}]: unsupported Garmin sub-sport type {segment.get('subSportType')!r}.")
        for field, field_value in segment.items():
            if field == "estimatedDistanceUnit" and is_empty_distance_unit(field_value):
                continue
            if field not in supported_segment_fields and field_value is not None:
                issues.append(f"workoutSegments[{index}]: unsupported Garmin segment field {field!r}.")
        segment_sport = segment.get("sportType") or {}
        if isinstance(segment_sport, dict) and segment_sport.get("sportTypeKey") not in (None, sport_key):
            issues.append(f"workoutSegments[{index}] uses a different sport type.")
        all_steps.extend(convert_steps(segment.get("workoutSteps") or [], f"workoutSegments[{index}].workoutSteps"))
    if not all_steps:
        raise ValueError("Garmin workout contains no supported structured steps.")
    model = StructuredWorkout(
        name=str(value.get("workoutName") or "Imported Garmin workout")[:100],
        description=(value.get("description") or None),
        sport=sport, steps=all_steps,
        estimated_duration_seconds=(
            int(value["estimatedDurationInSecs"])
            if isinstance(value.get("estimatedDurationInSecs"), (int, float))
            and not isinstance(value.get("estimatedDurationInSecs"), bool)
            and value["estimatedDurationInSecs"] >= 0 else None
        ),
        estimated_distance_meters=(
            float(value["estimatedDistanceInMeters"])
            if isinstance(value.get("estimatedDistanceInMeters"), (int, float))
            and not isinstance(value.get("estimatedDistanceInMeters"), bool)
            and value["estimatedDistanceInMeters"] >= 0 else None
        ),
        metadata={
            "garmin_original_dto": value,
            "garmin_conversion_issues": list(issues),
        },
    )
    def describe_blocker(issue: str) -> dict:
        path, separator, detail = issue.partition(": ")
        if not separator:
            path, detail = "$", issue
        if "unrecognised step type" in detail:
            code = "unknown_step_type"
        elif "no description; a placeholder name was generated" in detail:
            code = "missing_description"
        elif "unsupported" in detail.lower():
            code = "unsupported_garmin_feature"
        else:
            code = "ambiguous_garmin_data"
        return {
            "code": code,
            "path": path,
            "message": detail,
            "blocks_editing": True,
        }

    blockers = [describe_blocker(issue) for issue in issues]
    return {
        "workout": model.model_dump(mode="json"),
        "conversion_report": {
            # "lossless" describes portable workout semantics, not provider-generated
            # identifiers or byte-for-byte DTO identity. The original DTO is retained
            # separately in metadata for exact source recovery.
            "lossless": not issues,
            "lossless_scope": "portable_workout_semantics_excludes_provider_generated_step_ids",
            "editable": not blockers,
            "issues": issues,
            "blockers": blockers,
            "assumptions": assumptions,
            "source_workout_id": value.get("workoutId"),
            "source_workout_name": value.get("workoutName"),
        },
    }


def to_garmin_dto(workout: StructuredWorkout) -> dict:
    sport = SPORTS.get(workout.sport)
    if sport is None:
        raise ValueError(f"Garmin workout upload is not yet mapped for sport '{workout.sport}'.")
    sport_id, sport_key = sport
    order = 0

    def convert(step: WorkoutStep) -> dict:
        nonlocal order
        if step.name_is_placeholder:
            raise ValueError(
                f"Step '{step.name}' has an importer-generated placeholder name; "
                "supply a real name before uploading."
            )
        if step.intensity == "unknown":
            raise ValueError(
                f"Step '{step.name}' has an unsupported Garmin step type; "
                "choose a supported intensity before uploading."
            )
        if step.repetitions is not None:
            order += 1
            group_order = order
            nested = [convert(child) for child in step.steps]
            result = {
                "type": "RepeatGroupDTO", "stepOrder": group_order,
                "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat", "displayOrder": 6},
                "description": step.name,
                "numberOfIterations": step.repetitions, "smartRepeat": step.smart_repeat,
                "skipLastRestStep": step.skip_last_rest_step,
                "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations", "displayOrder": 7, "displayable": True},
                "endConditionValue": float(step.repetitions),
                "workoutSteps": nested,
            }
            if step.preferred_end_condition_unit is not None:
                result["preferredEndConditionUnit"] = step.preferred_end_condition_unit
            return result
        order += 1
        step_id, step_key = STEP_IDS[step.intensity]
        end_id, end_key = END_IDS[step.duration_type]
        result = {
            "type": "ExecutableStepDTO", "stepOrder": order,
            "stepType": {"stepTypeId": step_id, "stepTypeKey": step_key, "displayOrder": step_id},
            "description": step.name,
            "endCondition": {"conditionTypeId": end_id, "conditionTypeKey": end_key,
                             "displayOrder": end_id, "displayable": True},
            "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1},
        }
        if step.duration_value is not None:
            result["endConditionValue"] = float(step.duration_value)
        if step.preferred_end_condition_unit is not None:
            result["preferredEndConditionUnit"] = step.preferred_end_condition_unit
        result.update(_target(step.target, workout.sport))
        if step.exercise_category:
            result["category"] = step.exercise_category
        if step.exercise_name:
            result["exerciseName"] = step.exercise_name
        if step.weight_value is not None:
            result["weightValue"] = float(step.weight_value) * 1000.0
            result["weightUnit"] = {"unitId": 8, "unitKey": "kilogram", "factor": 1000.0}
        return result

    steps = [convert(step) for step in workout.steps]
    payload = {
        "workoutName": workout.name,
        "description": workout.description or "",
        "estimatedDurationInSecs": int(workout.estimated_duration_seconds or 0),
        "author": {},
        "sportType": {"sportTypeId": sport_id, "sportTypeKey": sport_key, "displayOrder": sport_id},
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeId": sport_id, "sportTypeKey": sport_key},
            "workoutSteps": steps,
        }],
    }
    if workout.estimated_distance_meters is not None:
        payload["estimatedDistanceInMeters"] = workout.estimated_distance_meters
    return payload


class GarminWorkoutClient:
    """Thin adapter around a logged-in python-garminconnect Garmin instance."""

    # These methods are read-only methods present in the pinned 0.3.20 client.
    # They are delegated only after GarminService has checked READ_METHODS.
    DELEGATED_READ_METHODS = frozenset({
        "get_max_metrics_range", "get_endurance_score", "get_running_tolerance",
        "get_hill_score", "get_training_readiness_range", "get_weekly_training_status",
        "get_heat_altitude_acclimation_range", "get_cycling_ability_range",
        "get_running_economy_range", "get_stamina_curve", "get_critical_swim_speed_range",
        "get_power_curve", "get_fitness_age_daily", "get_fitness_age_weekly",
        "get_training_load_activities", "get_weekly_activity_stats", "get_fastest_splits",
        "get_activity_typed_splits", "get_activity_step_details", "get_activity_laps",
        "get_activity_power_in_timezones", "get_activity_exercise_sets", "get_available_metrics",
        "get_activity_gear", "get_activity_gear_v2", "get_calendar_events", "get_upcoming_events",
        "get_active_training_plans", "get_training_plans", "get_training_plan_by_id",
        "get_training_plan_tasks", "get_max_metrics_latest", "get_current_biometrics",
        "get_calendar_week", "get_calendar_year", "get_calendar_event", "get_primary_event",
        "get_courses", "get_course", "get_course_favorites", "get_pace_bands",
        "get_fitnessage_data", "get_fitness_age_details", "get_fitness_age_daily",
        "get_fitness_age_weekly", "get_heat_altitude_acclimation", "get_cycling_ability",
        "get_running_economy", "get_critical_swim_speed", "get_one_rep_max",
        "get_one_rep_max_history", "get_activity_power_curve", "get_progress_summary_between_dates",
    })

    def __init__(self, client):
        self.client = client

    def __getattr__(self, name: str):
        if name in self.DELEGATED_READ_METHODS:
            return getattr(self.client, name)
        raise AttributeError(name)

    def download_activity(self, activity_id: int, *, dl_fmt=None):
        """Download an activity in memory, allowing callers to select ORIGINAL FIT."""
        if dl_fmt is None:
            return self.client.download_activity(int(activity_id))
        return self.client.download_activity(int(activity_id), dl_fmt=dl_fmt)

    @staticmethod
    def _nutrition_date(day: str) -> str:
        import re
        from datetime import date
        if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError("Nutrition date must use YYYY-MM-DD.")
        try:
            return date.fromisoformat(day).isoformat()
        except ValueError:
            raise ValueError("Nutrition date must use YYYY-MM-DD.") from None

    def get_nutrition_meals(self, day: str) -> dict:
        day = self._nutrition_date(day)
        result = self.client.connectapi(f"/nutrition-service/meals/{day}")
        if not isinstance(result, dict):
            raise RuntimeError("Garmin returned an unexpected nutrition meals response.")
        meals = result.get("meals")
        if not isinstance(meals, list):
            raise RuntimeError("Garmin nutrition response did not contain a meals list.")
        return {"date": day, "meals": meals}

    def quick_add_nutrition_food(self, *, day: str, meal_time: str, name: str,
                                 calories: float, carbs: float, protein: float,
                                 fat: float) -> dict:
        from datetime import datetime, time, timezone
        day = self._nutrition_date(day)
        import re
        if not isinstance(meal_time, str) or not re.fullmatch(r"\d{2}:\d{2}:\d{2}", meal_time):
            raise ValueError("meal_time must use HH:MM:SS in the Garmin account timezone.")
        try:
            time.fromisoformat(meal_time)
        except ValueError:
            raise ValueError("meal_time must use HH:MM:SS in the Garmin account timezone.") from None
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ValueError("Food name must contain 1–120 characters.")
        values = {"calories": calories, "carbs": carbs, "protein": protein, "fat": fat}
        for field, value in values.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 or value > 100000:
                raise ValueError(f"{field} must be a finite number between 0 and 100000.")
        if calories == 0 and carbs == 0 and protein == 0 and fat == 0:
            raise ValueError("At least one nutrition value must be greater than zero.")

        meals_data = self.get_nutrition_meals(day)
        meals = meals_data["meals"]
        selected = next((m for m in meals
                         if m.get("startTime") and m.get("endTime")
                         and m["startTime"] <= meal_time <= m["endTime"]), None)
        if selected is None:
            selected = next((m for m in meals if str(m.get("mealName", "")).upper() == "SNACKS"), None)
        if selected is None or selected.get("mealId") is None:
            raise RuntimeError("Garmin returned no matching meal window or SNACKS meal; refusing to log food.")

        payload = {
            "mealDate": day,
            "quickAddItems": [{
                "name": name.strip(), "logId": None,
                "logTimestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "logSource": "GCW", "logCategory": "QUICK_ADD",
                "mealTime": meal_time, "mealId": selected["mealId"], "action": "ADD",
                "calories": self._nutrition_number(calories),
                "carbs": self._nutrition_number(carbs),
                "protein": self._nutrition_number(protein),
                "fat": self._nutrition_number(fat),
            }],
        }
        response = self.client.client.put(
            "connectapi", "/nutrition-service/food/logs/quickAdd", json=payload, api=True,
        )
        # Garmin's quick-add endpoint may return no stable log ID. Never claim
        # verification unless a provider identifier can be read back.
        log_id = self._find_nested_log_id(response)
        readback = self.get_nutrition_food_log(day)
        verified = bool(log_id and self._contains_log_id(readback, log_id))
        return {
            "status": "verified" if verified else "accepted_unverified",
            "date": day, "meal_name": selected.get("mealName"),
            "food_name": name.strip(), "provider_log_id": log_id,
            "verified": verified, "provider_response": response,
            "readback": readback,
            "message": "Food entry was read back from Garmin." if verified else
                       "Garmin accepted the quick-add request, but a stable matching log ID could not be verified. Check Garmin Connect before retrying.",
        }

    @staticmethod
    def _nutrition_number(value: float) -> str:
        number = float(value)
        return str(int(number)) if number.is_integer() else str(number)

    @staticmethod
    def _find_nested_log_id(value):
        if isinstance(value, dict):
            if value.get("logId") is not None:
                return str(value["logId"])
            for child in value.values():
                found = GarminWorkoutClient._find_nested_log_id(child)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = GarminWorkoutClient._find_nested_log_id(child)
                if found:
                    return found
        return None

    @staticmethod
    def _contains_log_id(value, log_id: str) -> bool:
        if isinstance(value, dict):
            if value.get("logId") is not None and str(value["logId"]) == log_id:
                return True
            return any(GarminWorkoutClient._contains_log_id(v, log_id) for v in value.values())
        if isinstance(value, list):
            return any(GarminWorkoutClient._contains_log_id(v, log_id) for v in value)
        return False

    def upload(self, workout: StructuredWorkout) -> dict:
        payload = to_garmin_dto(workout)
        result = self.client.upload_workout(payload)
        if not isinstance(result, dict) or not result.get("workoutId"):
            raise RuntimeError("Garmin did not return a workout identifier.")
        workout_id = int(result["workoutId"])
        try:
            saved = self.client.get_workout_by_id(workout_id)
        except Exception as error:
            return {
                "workout_id": workout_id, "uploaded": True, "verified_in_connect": False,
                "status": "accepted_unverified", "name": workout.name,
                "provider_response": _provider_id_receipt(result, "workoutId"), "saved_workout": None,
                "verification_error": type(error).__name__,
                "message": (
                    f"Garmin accepted workout {workout_id}, but the follow-up read failed. "
                    "Check the Garmin workout library before attempting another upload."
                ),
            }
        if not isinstance(saved, dict):
            return {
                "workout_id": workout_id, "uploaded": True, "verified_in_connect": False,
                "status": "accepted_unverified", "name": workout.name,
                "provider_response": _provider_id_receipt(result, "workoutId"), "saved_workout": None,
                "verification_error": "unexpected_readback",
                "message": (
                    f"Garmin accepted workout {workout_id}, but returned an unexpected read-back. "
                    "Check the Garmin workout library before attempting another upload."
                ),
            }
        if not workout_readback_matches(payload, saved):
            return {
                "workout_id": workout_id, "uploaded": True, "verified_in_connect": False,
                "status": "accepted_unverified", "name": saved.get("workoutName") or workout.name,
                "provider_response": _provider_id_receipt(result, "workoutId"), "saved_workout": _workout_receipt(saved),
                "verification_error": "readback_mismatch",
                "message": (
                    f"Garmin accepted workout {workout_id}, but the saved workout did not match "
                    "the requested definition. Inspect it in Garmin Connect before retrying."
                ),
            }
        return {"workout_id": workout_id, "uploaded": True, "verified_in_connect": True,
                "status": "verified", "name": saved.get("workoutName") or workout.name,
                "provider_response": _provider_id_receipt(result, "workoutId"), "saved_workout": _workout_receipt(saved)}

    def update_workout(self, workout_id: int, workout: StructuredWorkout) -> dict:
        workout_id = self._positive_identifier(workout_id, "workout_id")
        existing = self.get_workout(workout_id)
        payload = to_garmin_dto(workout)
        payload = _merge_existing_provider_fields(existing, payload)
        _assert_existing_features_preserved(existing, payload, workout)
        payload["workoutId"] = workout_id
        response = self.client.update_workout(workout_id, payload)
        try:
            saved = self.get_workout(workout_id)
        except Exception as error:
            return {
                "workout_id": int(workout_id), "updated": True, "verified_in_connect": False,
                "status": "accepted_unverified", "previous_workout": _workout_receipt(existing),
                "saved_workout": None, "provider_response": _provider_id_receipt(response, "workoutId"),
                "verification_error": type(error).__name__,
                "message": (
                    f"Garmin accepted the update to workout {workout_id}, but the follow-up read failed. "
                    "Inspect the workout in Garmin Connect before attempting another update."
                ),
            }
        if not isinstance(saved, dict) or str(saved.get("workoutId")) != str(workout_id) or not workout_readback_matches(payload, saved):
            return {
                "workout_id": int(workout_id), "updated": True, "verified_in_connect": False,
                "status": "accepted_unverified", "previous_workout": _workout_receipt(existing),
                "saved_workout": _workout_receipt(saved), "provider_response": _provider_id_receipt(response, "workoutId"),
                "verification_error": "readback_mismatch",
                "message": (
                    f"Garmin accepted the update to workout {workout_id}, but the saved workout "
                    "did not match the requested definition. Inspect it before retrying."
                ),
            }
        return {
            "workout_id": int(workout_id), "updated": True, "verified_in_connect": True,
            "status": "verified", "previous_workout": _workout_receipt(existing),
            "saved_workout": _workout_receipt(saved), "provider_response": _provider_id_receipt(response, "workoutId"),
        }

    def get_devices(self) -> list[dict]:
        result = self.client.get_devices()
        return result if isinstance(result, list) else []

    def get_workout_types(self) -> dict:
        result = self.client.get_workout_types()
        if not isinstance(result, dict):
            raise RuntimeError("Garmin returned an unexpected workout type catalogue.")
        return result

    def push_workout_to_device(self, workout_id: int, device_id: int | None = None) -> dict:
        workout_id = self._positive_identifier(workout_id, "workout_id")
        if device_id is not None:
            device_id = self._positive_identifier(device_id, "device_id")
        saved = self.get_workout(workout_id)
        response = self.client.push_workout_to_device(
            workout_id=workout_id, device_id=device_id,
        )
        return {
            "workout_id": workout_id,
            "device_id": int(device_id) if device_id is not None else None,
            "workout_name": saved.get("workoutName"),
            "push_requested": True,
            "device_sync_confirmed": False,
            "status": "accepted_unverified",
            "provider_response": response,
            "message": "Garmin accepted the device push request; physical device synchronisation is not independently confirmed.",
        }

    def get_activities(self, start: int = 0, limit: int = 20) -> list[dict]:
        if not 0 <= start <= 100000 or not 1 <= limit <= 100:
            raise ValueError("Activity pagination must use start 0–100000 and limit 1–100.")
        result = self.client.get_activities(start, limit)
        return result if isinstance(result, list) else []

    def get_activities_by_date(self, start_date: str, end_date: str,
                               page: int = 0, page_size: int = 100,
                               activity_type: str = "") -> dict:
        from datetime import date
        start_day, end_day = date.fromisoformat(start_date), date.fromisoformat(end_date)
        if start_day > end_day or (end_day - start_day).days > 365:
            raise ValueError("Activity date range must be ordered and no longer than 365 days.")
        if not 0 <= page <= 10000 or not 1 <= page_size <= 200:
            raise ValueError("Activity pagination is outside supported bounds.")
        params = {
            "startDate": start_date, "endDate": end_date,
            "start": str(page * page_size), "limit": str(page_size),
        }
        if activity_type:
            params["activityType"] = activity_type
        items = self.client.connectapi(self.client.garmin_connect_activities, params=params) or []
        if not isinstance(items, list):
            raise RuntimeError("Garmin returned an unexpected activity list.")
        return {
            "count": len(items), "page": page, "page_size": page_size,
            "has_more": len(items) == page_size,
            "next_page": page + 1 if len(items) == page_size else None,
            "activities": items,
        }

    def get_activity(self, activity_id: int) -> dict:
        result = self.client.get_activity(int(activity_id))
        if not result:
            raise LookupError(f"Garmin activity {activity_id} was not found.")
        normalized = {}
        distance = result.get("distance")
        duration = result.get("duration")
        average_speed = result.get("averageSpeed")
        maximum_speed = result.get("maxSpeed")
        if isinstance(distance, (int, float)):
            normalized["distance_meters"] = float(distance)
            normalized["distance_kilometers"] = float(distance) / 1000.0
        if isinstance(duration, (int, float)):
            normalized["duration_seconds"] = float(duration)
        if isinstance(average_speed, (int, float)) and average_speed > 0:
            pace = 1000.0 / float(average_speed)
            total_seconds = int(round(pace))
            normalized["average_speed_meters_per_second"] = float(average_speed)
            normalized["average_speed_kilometers_per_hour"] = float(average_speed) * 3.6
            normalized["average_pace_seconds_per_kilometer"] = pace
            normalized["average_pace_mm_ss_per_kilometer"] = f"{total_seconds // 60}:{total_seconds % 60:02d}/km"
        if isinstance(maximum_speed, (int, float)) and maximum_speed > 0:
            normalized["maximum_speed_meters_per_second"] = float(maximum_speed)
            normalized["maximum_speed_kilometers_per_hour"] = float(maximum_speed) * 3.6
        for source_key, normalized_key in (
            ("averageHR", "average_heart_rate_bpm"),
            ("maxHR", "maximum_heart_rate_bpm"),
            ("averageRunningCadenceInStepsPerMinute", "average_running_cadence_steps_per_minute"),
            ("averageBikeCadenceInRoundsPerMinute", "average_cycling_cadence_rpm"),
            ("elevationGain", "elevation_gain_meters"),
            ("calories", "calories_kcal"),
        ):
            value = result.get(source_key)
            if isinstance(value, (int, float)):
                normalized[normalized_key] = value
        return {**result, "normalized": normalized}

    def update_activity(self, activity_id: int, *, title: str | None = None,
                         description: str | None = None) -> dict:
        fields = {}
        if title is not None:
            if not isinstance(title, str) or not title.strip() or len(title) > 100:
                raise ValueError("Activity title must contain 1–100 characters.")
            fields["activityName"] = title.strip()
        if description is not None:
            if not isinstance(description, str) or len(description) > 2000:
                raise ValueError("Activity description must be 0–2,000 characters.")
            fields["description"] = description
        if not fields:
            raise ValueError("Supply an activity title and/or description to update.")
        before = self.get_activity(activity_id)
        response = self.client.update_activity(int(activity_id), fields)
        saved = self.get_activity(activity_id)
        verified = all(saved.get(key) == value for key, value in fields.items())
        if not verified:
            raise RuntimeError("Garmin accepted the activity update, but read-back did not match requested fields.")
        return {
            "activity_id": int(activity_id), "updated": True, "verified": True,
            "previous_activity": before, "saved_activity": saved, "provider_response": response,
        }

    def get_activity_details(self, activity_id: int, maxchart: int = 2000, maxpoly: int = 0) -> dict:
        """Retrieve Garmin activity detail series (HR, pace, cadence, etc.) with bounded payload sizes."""
        activity_id = int(activity_id)
        if activity_id <= 0:
            raise ValueError("activity_id must be a positive integer.")
        if not 1 <= int(maxchart) <= 10000 or not 0 <= int(maxpoly) <= 4000:
            raise ValueError("Garmin activity detail limits are outside supported bounds.")
        result = self.client.get_activity_details(activity_id, maxchart=int(maxchart), maxpoly=int(maxpoly))
        if not isinstance(result, dict):
            raise RuntimeError("Garmin returned an unexpected activity-details response.")
        return result

    def get_activity_hr_in_timezones(self, activity_id: int) -> dict:
        """Retrieve Garmin's per-activity HR zone time totals."""
        activity_id = int(activity_id)
        if activity_id <= 0:
            raise ValueError("activity_id must be a positive integer.")
        result = self.client.get_activity_hr_in_timezones(activity_id)
        if not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected HR-zone response.")
        return result

    def search_activities(self, filters: dict, limit: int = 10, offset: int = 0):
        """Search activities using Garmin's fixed activity-search endpoint."""
        if not isinstance(filters, dict):
            raise ValueError("filters must be an object.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer from 1 to 200.")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer.")

        allowed = {
            "start", "end", "search", "activity_type", "activity_subtype",
            "excluded_activity_subtypes", "event_type", "favorite", "exclude_children",
            "sort_by", "sort_order", "min_distance", "max_distance", "min_duration",
            "max_duration", "min_elapsed_duration", "max_elapsed_duration",
            "min_elevation", "max_elevation", "min_avg_power", "north", "south",
            "east", "west", "min_max_depth", "max_max_depth", "deco_dive",
            "min_bottom_time", "max_bottom_time", "required_fields",
        }
        unknown = set(filters) - allowed
        if unknown:
            raise ValueError(f"Unsupported activity-search filters: {', '.join(sorted(unknown))}.")

        params: dict[str, object] = {"start": offset, "limit": limit}
        start_value, end_value = filters.get("start"), filters.get("end")
        if start_value is not None or end_value is not None:
            if start_value is None or end_value is None:
                raise ValueError("Activity-search start and end must be supplied together.")
            start, end = self._bounded_range(start_value, end_value, maximum_days=366)
            params.update({"startDate": start, "endDate": end})

        string_fields = {
            "search": "search",
            "activity_type": "activityType",
            "activity_subtype": "activitySubType",
            "event_type": "eventType",
            "sort_by": "sortBy",
        }
        for source, target in string_fields.items():
            value = filters.get(source)
            if value is not None:
                if not isinstance(value, str) or len(value) > 500:
                    raise ValueError(f"{source} must be a string no longer than 500 characters.")
                if value:
                    params[target] = value

        sort_order = filters.get("sort_order")
        if sort_order is not None:
            if sort_order not in {"asc", "desc"}:
                raise ValueError("sort_order must be 'asc' or 'desc'.")
            params["sortOrder"] = sort_order

        numeric_fields = {
            "min_distance": "minDistance", "max_distance": "maxDistance",
            "min_duration": "minDuration", "max_duration": "maxDuration",
            "min_elapsed_duration": "minElapsedDuration",
            "max_elapsed_duration": "maxElapsedDuration",
            "min_elevation": "minElevation", "max_elevation": "maxElevation",
            "min_avg_power": "minAvgPower", "min_max_depth": "lowerMaxDepth",
            "max_max_depth": "upperMaxDepth", "min_bottom_time": "minBottomTime",
            "max_bottom_time": "maxBottomTime",
        }
        for source, target in numeric_fields.items():
            value = filters.get(source)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(f"{source} must be a non-negative integer.")
                params[target] = value

        for low, high in (
            ("min_distance", "max_distance"), ("min_duration", "max_duration"),
            ("min_elapsed_duration", "max_elapsed_duration"),
            ("min_elevation", "max_elevation"), ("min_max_depth", "max_max_depth"),
            ("min_bottom_time", "max_bottom_time"),
        ):
            if filters.get(low) is not None and filters.get(high) is not None:
                if filters[low] > filters[high]:
                    raise ValueError(f"{low} must be less than or equal to {high}.")

        for source, target in (
            ("favorite", "favorite"), ("exclude_children", "excludeChildren"),
            ("deco_dive", "decoDive"),
        ):
            value = filters.get(source)
            if value is None:
                if source == "exclude_children":
                    value = True
                else:
                    continue
            if not isinstance(value, bool):
                raise ValueError(f"{source} must be a boolean.")
            params[target] = int(value) if source == "favorite" else str(value).lower()

        for source, target in (
            ("excluded_activity_subtypes", "excludedActivitySubType"),
            ("required_fields", "requiredField"),
        ):
            values = filters.get(source)
            if values is not None:
                if not isinstance(values, (list, tuple)) or len(values) > 100:
                    raise ValueError(f"{source} must be a list of at most 100 strings.")
                if any(not isinstance(value, str) or len(value) > 128 for value in values):
                    raise ValueError(f"{source} entries must be strings no longer than 128 characters.")
                if values:
                    params[target] = list(values)

        coordinates = {
            "north": "upperLatitude", "south": "lowerLatitude",
            "east": "rightLongitude", "west": "leftLongitude",
        }
        coordinate_values = [filters.get(key) for key in coordinates]
        if any(value is not None for value in coordinate_values):
            if any(value is None for value in coordinate_values):
                raise ValueError("Pass north, south, east, and west together, or omit all four.")
            north, south, east, west = coordinate_values
            if any(isinstance(value, bool) or not isinstance(value, (int, float))
                   for value in coordinate_values):
                raise ValueError("Activity-search coordinates must be numeric.")
            if not -90 <= south < north <= 90 or not -180 <= west <= 180 or not -180 <= east <= 180:
                raise ValueError("Activity-search coordinates are outside valid latitude/longitude bounds.")
            for source, target in coordinates.items():
                params[target] = filters[source]

        result = self.client.connectapi(
            "/activitylist-service/activities/search/activities",
            params=params,
        )
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected activity-search response.")
        return result

    def get_activity_workouts(self, activity_id: int):
        """Read the structured workout linked to one completed activity."""
        if isinstance(activity_id, bool) or not isinstance(activity_id, int) or activity_id <= 0:
            raise ValueError("activity_id must be a positive integer.")
        result = self.client.connectapi(f"/activity-service/activity/{activity_id}/workouts")
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected activity-workouts response.")
        return result

    def get_heart_rate_zones(self, generate_defaults: bool = True):
        """Read configured Garmin heart-rate zones using a fixed, read-only endpoint."""
        if not isinstance(generate_defaults, bool):
            raise ValueError("generate_defaults must be a boolean.")
        result = self.client.connectapi(
            "/biometric-service/heartRateZones/v2",
            params={"generateDefaults": str(generate_defaults).lower()},
        )
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected heart-rate-zones response.")
        return result

    @staticmethod
    def _nz_today():
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Pacific/Auckland")).date()

    @staticmethod
    def _canonical_day(value: str, field: str) -> str:
        from datetime import date
        if not isinstance(value, str):
            raise ValueError(f"{field} must use canonical YYYY-MM-DD.")
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{field} must use canonical YYYY-MM-DD.") from None
        if parsed.isoformat() != value:
            raise ValueError(f"{field} must use canonical YYYY-MM-DD.")
        return value

    @staticmethod
    def _bounded_range(start_date: str, end_date: str, maximum_days: int = 366) -> tuple[str, str]:
        from datetime import date
        start = GarminWorkoutClient._canonical_day(start_date, "start_date")
        end = GarminWorkoutClient._canonical_day(end_date, "end_date")
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if first > last or (last - first).days >= maximum_days:
            raise ValueError(f"Date range must be ordered and no longer than {maximum_days} inclusive days.")
        return start, end

    def get_daily_summary(self, day: str):
        """Read one Garmin daily summary using the pinned get_user_summary method."""
        day = self._canonical_day(day, "date")
        result = self.client.get_user_summary(day)
        if result is not None and not isinstance(result, dict):
            raise RuntimeError("Garmin returned an unexpected daily-summary response.")
        return result

    def get_sleep(self, day: str):
        """Read one Garmin sleep record using the pinned get_sleep_data method."""
        day = self._canonical_day(day, "date")
        result = self.client.get_sleep_data(day)
        if result is not None and not isinstance(result, dict):
            raise RuntimeError("Garmin returned an unexpected sleep response.")
        return result

    def get_hrv(self, day: str, return_timeseries: bool = False):
        """Read one Garmin HRV record; time-series output is not supported."""
        if not isinstance(return_timeseries, bool):
            raise ValueError("return_timeseries must be a boolean.")
        if return_timeseries:
            raise ValueError("Garmin HRV endpoint does not support a return_timeseries option.")
        day = self._canonical_day(day, "date")
        result = self.client.get_hrv_data(day)
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected HRV response.")
        return result

    @staticmethod
    def _date_windows(start_date: str, end_date: str, window_days: int, maximum_days: int = 366):
        from datetime import date, timedelta

        if isinstance(window_days, bool) or not isinstance(window_days, int) or window_days < 1:
            raise ValueError("window_days must be a positive integer.")
        start, end = GarminWorkoutClient._bounded_range(
            start_date, end_date, maximum_days=maximum_days
        )
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        windows = []
        current = first
        while current <= last:
            window_end = min(current + timedelta(days=window_days - 1), last)
            windows.append((current.isoformat(), window_end.isoformat()))
            current = window_end + timedelta(days=1)
        return windows

    def get_steps(self, start_date: str, end_date: str):
        """Read daily step statistics through the pinned range-aware client method."""
        start, end = self._bounded_range(start_date, end_date, maximum_days=366)
        result = self.client.get_daily_steps(start, end)
        if result is not None and not isinstance(result, list):
            raise RuntimeError("Garmin returned an unexpected steps response.")
        return result or []

    def get_stress(self, start_date: str, end_date: str):
        """Read daily stress statistics through the pinned range-aware client method."""
        start, end = self._bounded_range(start_date, end_date, maximum_days=366)
        result = self.client.get_daily_stress_stats(start, end)
        if result is not None and not isinstance(result, list):
            raise RuntimeError("Garmin returned an unexpected stress response.")
        return result or []

    def get_hydration(self, start_date: str, end_date: str):
        """Read daily hydration statistics through the pinned range-aware client method."""
        start, end = self._bounded_range(start_date, end_date, maximum_days=366)
        result = self.client.get_daily_hydration_stats(start, end)
        if result is not None and not isinstance(result, list):
            raise RuntimeError("Garmin returned an unexpected hydration response.")
        return result or []

    def get_daily_summaries(self, start_date: str, end_date: str):
        """Read daily summaries through the pinned client method in 365-day windows."""
        rows = []
        for first, last in self._date_windows(start_date, end_date, 365):
            result = self.client.get_daily_summaries(first, last)
            if result is None:
                continue
            if not isinstance(result, dict) or not isinstance(result.get("data", []), list):
                raise RuntimeError("Garmin returned an unexpected daily-summaries response.")
            rows.extend(result.get("data", []))
        return {"data": rows}

    def get_sleep_summaries(self, start_date: str, end_date: str):
        """Read sleep summaries using the pinned Garmin client range method."""
        start, end = self._bounded_range(start_date, end_date, maximum_days=366)
        result = self.client.get_sleep_daily(start, end)
        if result is not None and not isinstance(result, list):
            raise RuntimeError("Garmin returned an unexpected sleep-summaries response.")
        return result or []

    def get_hrv_summaries(self, start_date: str, end_date: str):
        """Read HRV summaries using the pinned Garmin client range method."""
        start, end = self._bounded_range(start_date, end_date, maximum_days=366)
        result = self.client.get_hrv_data_range(start, end)
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected HRV-summaries response.")
        return result

    def get_body_battery(self, start_date: str, end_date: str, chunks: int | None = None):
        """Read body-battery reports in 31-day windows; compact full-resolution samples by default."""
        from datetime import date, timedelta

        start, end = self._bounded_range(start_date, end_date, maximum_days=94)
        if chunks is not None and (
            not isinstance(chunks, int) or isinstance(chunks, bool) or not 1 <= chunks <= 1440
        ):
            raise ValueError("chunks must be an integer from 1 to 1440 or None.")

        first, last = date.fromisoformat(start), date.fromisoformat(end)
        reports = []
        window_start = first
        while window_start <= last:
            window_end = min(window_start + timedelta(days=30), last)
            params = {
                "startDate": window_start.isoformat(),
                "endDate": window_end.isoformat(),
            }
            if chunks is not None:
                params["chunks"] = chunks
            result = self.client.connectapi(
                "/wellness-service/wellness/bodyBattery/reports/daily",
                params=params,
            )
            if result is not None and not isinstance(result, (dict, list)):
                raise RuntimeError("Garmin returned an unexpected body-battery response.")
            if isinstance(result, list):
                reports.extend(result)
            elif isinstance(result, dict):
                reports.append(result)
            window_start = window_end + timedelta(days=1)

        if chunks is None:
            sample_keys = {"bodyBatteryValuesArray", "bodyBatteryValueDescriptorDTOList"}
            reports = [
                {key: value for key, value in item.items() if key not in sample_keys}
                if isinstance(item, dict) else item
                for item in reports
            ]
        return reports

    def get_heart_rate(self, day: str, include_samples: bool = False):
        """Read one day's heart-rate summary; sample arrays are opt-in."""
        day = self._canonical_day(day, "date")
        if not isinstance(include_samples, bool):
            raise ValueError("include_samples must be a boolean.")
        result = self.client.get_heart_rates(day)
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected daily heart-rate response.")
        if not include_samples and isinstance(result, dict):
            result = {key: value for key, value in result.items()
                      if key not in {"heartRateValues", "heartRateValueDescriptors"}}
        return result

    def get_spo2(self, day: str, include_samples: bool = False):
        """Read one day's SpO2 summary; sample arrays are opt-in."""
        day = self._canonical_day(day, "date")
        if not isinstance(include_samples, bool):
            raise ValueError("include_samples must be a boolean.")
        result = self.client.get_spo2_acclimation_data(day)
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected SpO2 response.")
        if not include_samples and isinstance(result, dict):
            result = {key: value for key, value in result.items()
                      if key not in {"spO2SingleValues", "spO2SingleValuesDescriptorList"}}
        return result

    def get_weight(self, start_date: str, end_date: str, include_all: bool = False):
        """Read weigh-ins for a bounded date range with Garmin's includeAll option."""
        start, end = self._bounded_range(start_date, end_date, maximum_days=94)
        if not isinstance(include_all, bool):
            raise ValueError("include_all must be a boolean.")
        result = self.client.connectapi(
            f"/weight-service/weight/range/{start}/{end}",
            params={"includeAll": str(include_all).lower()},
        )
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected weight-range response.")
        return result

    def get_weight_goals(self, start_date: str, end_date: str):
        """Read effective weight goals for a bounded date range."""
        start, end = self._bounded_range(start_date, end_date)
        result = self.client.get_weight_goal(start, end)
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected weight-goals response.")
        return result

    def get_nutrition_food_log(
        self,
        day: str,
        meal_id: int | None = None,
        include_goals: bool = True,
        include_nutrition: bool = True,
        include_media: bool = False,
    ):
        """Read Garmin's daily nutrition food log through a fixed Connect endpoint."""
        day = self._canonical_day(day, "date")
        if meal_id is not None and (
            not isinstance(meal_id, int) or isinstance(meal_id, bool) or meal_id <= 0
        ):
            raise ValueError("meal_id must be a positive integer or None.")
        for name, value in (
            ("include_goals", include_goals),
            ("include_nutrition", include_nutrition),
            ("include_media", include_media),
        ):
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be a boolean.")
        params = {
            "includeGoals": str(include_goals).lower(),
            "includeNutrition": str(include_nutrition).lower(),
            "includeMedia": str(include_media).lower(),
        }
        if meal_id is not None:
            params["mealId"] = meal_id
        result = self.client.connectapi(
            f"/nutrition-service/food/logs/{day}",
            params=params,
        )
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected nutrition food-log response.")
        return result

    def get_wellness_activities(self, start_date: str, end_date: str):
        """Read Garmin wellness-activity summaries for a bounded date range."""
        start, end = self._bounded_range(start_date, end_date, maximum_days=31)
        result = self.client.connectapi(
            f"/wellnessactivity-service/activity/summary/range/{start}/{end}",
        )
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected wellness-activities response.")
        return result

    def get_fitness_age(self, day: str, full_history_scan: bool = True):
        """Read Garmin fitness age using the documented v2 daily endpoint."""
        day = self._canonical_day(day, "date")
        if not isinstance(full_history_scan, bool):
            raise ValueError("full_history_scan must be a boolean.")
        result = self.client.connectapi(
            f"/fitnessage-service/fitnessage/v2/{day}",
            params={"fullHistoryScan": str(full_history_scan).lower()},
        )
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected fitness-age response.")
        return result

    def get_menstrual_cycle(self, day: str):
        """Read Garmin's menstrual-cycle summary for a date."""
        day = self._canonical_day(day, "date")
        result = self.client.get_menstrual_cycle_summary(day)
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected menstrual-cycle response.")
        return result

    def get_menstrual_day(self, day: str, today: str, reduced: bool = False,
                          skip_baby_movement: bool = False,
                          include_analysis: bool = False):
        """Read Garmin's menstrual day view with explicit query controls."""
        day = self._canonical_day(day, "date")
        today = self._canonical_day(today, "today")
        for field, value in (("reduced", reduced),
                             ("skip_baby_movement", skip_baby_movement),
                             ("include_analysis", include_analysis)):
            if not isinstance(value, bool):
                raise ValueError(f"{field} must be a boolean.")
        result = self.client.connectapi(
            f"/periodichealth-service/menstrualcycle/dayview/{day}",
            params={
                "todayDate": today,
                "reducedResponse": str(reduced).lower(),
                "skipbm": str(skip_baby_movement).lower(),
                "includeAnalysis": str(include_analysis).lower(),
            },
        )
        if result is not None and not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected menstrual-day response.")
        return result

    def reschedule_workout(self, scheduled_workout_id: int, new_date: str) -> dict:
        from datetime import date
        if isinstance(scheduled_workout_id, bool) or not isinstance(scheduled_workout_id, int) or scheduled_workout_id <= 0:
            raise ValueError("scheduled_workout_id must be a positive integer.")
        parsed = date.fromisoformat(new_date)
        if parsed.isoformat() != new_date:
            raise ValueError("new_date must use canonical YYYY-MM-DD.")
        before = self.client.get_scheduled_workout_by_id(scheduled_workout_id)
        if not isinstance(before, dict) or not before:
            raise LookupError("Scheduled workout was not found.")
        response = self.client.reschedule_workout(scheduled_workout_id, new_date)
        after = self.client.get_scheduled_workout_by_id(scheduled_workout_id)
        actual_date = (after or {}).get("calendarDate") or (after or {}).get("date")
        return {"scheduled_workout_id": scheduled_workout_id, "previous_date": before.get("calendarDate") or before.get("date"),
                "requested_date": new_date, "saved_date": actual_date,
                "verified": actual_date == new_date, "status": "verified" if actual_date == new_date else "accepted_unverified",
                "provider_response": response}

    def update_heart_rate_zones(self, zones: list[dict]) -> dict:
        if not isinstance(zones, list) or not zones or any(not isinstance(item, dict) for item in zones):
            raise ValueError("zones must be a non-empty list of Garmin sport-zone objects.")
        before = self.get_heart_rate_zones(generate_defaults=False)
        self.client.update_heart_rate_zones(zones)
        after = self.get_heart_rate_zones(generate_defaults=False)
        before_rows = before if isinstance(before, list) else before.get("zones", []) if isinstance(before, dict) else []
        after_rows = after if isinstance(after, list) else after.get("zones", []) if isinstance(after, dict) else []
        expected_sports = {str(item.get("sport")): item for item in zones}
        saved_sports = {str(item.get("sport")): item for item in after_rows if isinstance(item, dict)}
        verified = all(
            sport in saved_sports and all(saved_sports[sport].get(key) == value for key, value in expected.items())
            for sport, expected in expected_sports.items()
        )
        return {"before": before_rows, "requested": zones, "after": after_rows,
                "verified": verified, "status": "verified" if verified else "accepted_unverified"}

    def link_gear_to_activity(self, gear_uuid: str, activity_id: int) -> dict:
        if not isinstance(gear_uuid, str) or not gear_uuid.strip():
            raise ValueError("gear_uuid is required.")
        if isinstance(activity_id, bool) or not isinstance(activity_id, int) or activity_id <= 0:
            raise ValueError("activity_id must be a positive integer.")
        before = self.client.get_activity_gear_v2(activity_id)
        response = self.client.add_gear_to_activity(gear_uuid, activity_id)
        after = self.client.get_activity_gear_v2(activity_id)
        entries = after if isinstance(after, list) else [after] if isinstance(after, dict) else []
        linked = any(str(item.get("uuid") or item.get("gearUUID")) == gear_uuid
                     for item in entries if isinstance(item, dict))
        return {"activity_id": activity_id, "gear_uuid": gear_uuid, "before": before,
                "after": after, "verified": linked,
                "status": "verified" if linked else "accepted_unverified",
                "provider_response": response}

    @staticmethod
    def _find_calendar_note(payload, note_id):
        if isinstance(payload, dict):
            candidate_id = payload.get("id") or payload.get("noteId")
            if str(candidate_id) == str(note_id) and ("noteName" in payload or "content" in payload):
                return payload
            for value in payload.values():
                found = GarminWorkoutClient._find_calendar_note(value, note_id)
                if found is not None:
                    return found
        elif isinstance(payload, list):
            for value in payload:
                found = GarminWorkoutClient._find_calendar_note(value, note_id)
                if found is not None:
                    return found
        return None

    def create_calendar_note(self, calendar_date: str, name: str, content: str = "") -> dict:
        from datetime import date
        parsed = date.fromisoformat(calendar_date)
        if parsed.isoformat() != calendar_date or not isinstance(name, str) or not name.strip():
            raise ValueError("calendar_date must be YYYY-MM-DD and name must be non-empty.")
        if not isinstance(content, str):
            raise ValueError("content must be a string.")
        response = self.client.create_calendar_note(calendar_date, name, content)
        note_id = response.get("id") or response.get("noteId") if isinstance(response, dict) else None
        calendar = self.client.get_calendar_week(calendar_date)
        saved = self._find_calendar_note(calendar, note_id) if note_id is not None else None
        verified = bool(saved and saved.get("noteName") == name and saved.get("content", "") == content)
        return {"note_id": note_id, "date": calendar_date, "name": name, "content": content,
                "verified": verified, "status": "verified" if verified else "accepted_unverified",
                "provider_response": response}

    def update_calendar_note(self, note_id: int, calendar_date: str,
                             name: str, content: str = "") -> dict:
        if isinstance(note_id, bool) or not isinstance(note_id, int) or note_id <= 0:
            raise ValueError("note_id must be a positive integer.")
        response = self.client.update_calendar_note(note_id, calendar_date, name, content)
        calendar = self.client.get_calendar_week(calendar_date)
        saved = self._find_calendar_note(calendar, note_id)
        verified = bool(saved and saved.get("noteName") == name and saved.get("content", "") == content)
        return {"note_id": note_id, "date": calendar_date, "name": name, "content": content,
                "verified": verified, "status": "verified" if verified else "accepted_unverified",
                "provider_response": response}

    def delete_calendar_note(self, note_id: int, calendar_date: str) -> dict:
        if isinstance(note_id, bool) or not isinstance(note_id, int) or note_id <= 0:
            raise ValueError("note_id must be a positive integer.")
        response = self.client.delete_calendar_note(note_id)
        calendar = self.client.get_calendar_week(calendar_date)
        remaining = self._find_calendar_note(calendar, note_id)
        verified = remaining is None
        return {"note_id": note_id, "date": calendar_date, "verified": verified,
                "status": "verified" if verified else "accepted_unverified",
                "provider_response": response}

    def get_activity_splits(self, activity_id: int) -> dict:
        """Retrieve native Garmin lap/split records for one activity."""
        if isinstance(activity_id, bool) or not isinstance(activity_id, int) or activity_id <= 0:
            raise ValueError("activity_id must be a positive integer.")
        result = self.client.get_activity_splits(activity_id)
        if not isinstance(result, (dict, list)):
            raise RuntimeError("Garmin returned an unexpected activity-splits response.")
        return result if isinstance(result, dict) else {"data": result}

    def get_activity_gps(self, activity_id: int, max_points: int = 10000) -> dict:
        from garminconnect import Garmin
        from fitparse import FitFile
        import io
        if not 1 <= max_points <= 20000:
            raise ValueError("max_points must be between 1 and 20,000.")
        raw = self.client.download_activity(
            int(activity_id), dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL,
        )
        if not raw:
            raise LookupError(f"Garmin returned no route data for activity {activity_id}.")
        fitfile = FitFile(io.BytesIO(bytes(raw)))
        points = []
        for record in fitfile.get_messages("record"):
            values = {field.name: field.value for field in record}
            lat_raw, lon_raw = values.get("position_lat"), values.get("position_long")
            if lat_raw is None or lon_raw is None:
                continue
            point = {
                "latitude": float(lat_raw) * 180.0 / (2 ** 31),
                "longitude": float(lon_raw) * 180.0 / (2 ** 31),
                "elevation_meters": values.get("enhanced_altitude", values.get("altitude")),
                "distance_meters": values.get("distance"),
                "speed_mps": values.get("enhanced_speed", values.get("speed")),
                "heart_rate_bpm": values.get("heart_rate"),
                "cadence_rpm": values.get("cadence"),
                "timestamp": values.get("timestamp").isoformat() if values.get("timestamp") else None,
            }
            points.append({key: value for key, value in point.items() if value is not None})
        total = len(points)
        if total > max_points:
            stride = (total + max_points - 1) // max_points
            if max_points == 1:
                points = [points[-1]]
            else:
                points = points[::stride][:max_points - 1] + [points[-1]]
        return {"activity_id": int(activity_id), "point_count": len(points),
                "total_points": total, "downsampled": total > len(points), "points": points}

    def get_lactate_threshold(self, latest: bool = True, start_date: str | None = None,
                              end_date: str | None = None, aggregation: str = "daily") -> dict:
        from datetime import date
        if not isinstance(latest, bool):
            raise ValueError("latest must be a boolean.")
        if latest:
            return self.client.get_lactate_threshold(latest=True)
        if not start_date:
            raise ValueError("start_date is required when latest is false.")
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date) if end_date else self._nz_today()
        if start > end or (end - start).days > 366:
            raise ValueError("Lactate-threshold range must be ordered and no longer than 366 days.")
        if aggregation not in {"daily", "weekly", "monthly", "yearly"}:
            raise ValueError("aggregation must be daily, weekly, monthly, or yearly.")
        return self.client.get_lactate_threshold(
            latest=False, start_date=start.isoformat(), end_date=end.isoformat(), aggregation=aggregation,
        )

    def get_race_predictions(self, startdate: str | None = None, enddate: str | None = None,
                             _type: str | None = None) -> dict:
        from datetime import date
        if startdate is None and enddate is None and _type is None:
            return self.client.get_race_predictions()
        if not startdate or not enddate or _type not in {"daily", "monthly"}:
            raise ValueError("Provide startdate, enddate, and _type='daily' or 'monthly' together.")
        start, end = date.fromisoformat(startdate), date.fromisoformat(enddate)
        if start > end or (end - start).days > 366:
            raise ValueError("Race-prediction range must be ordered and no longer than 366 days.")
        return self.client.get_race_predictions(start.isoformat(), end.isoformat(), _type)

    def get_personal_record(self, include_history: bool | None = None, months: int | None = None) -> dict:
        if include_history is not None and not isinstance(include_history, bool):
            raise ValueError("include_history must be a boolean or null.")
        if months is not None and (isinstance(months, bool) or not isinstance(months, int) or not 1 <= months <= 120):
            raise ValueError("months must be an integer from 1 to 120.")
        return self.client.get_personal_record(include_history=include_history, months=months)

    def get_gear_list(self, start: int = 0, limit: int = 20) -> list:
        if isinstance(start, bool) or not isinstance(start, int) or start < 0:
            raise ValueError("start must be a non-negative integer.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer from 1 to 100.")
        return self.client.get_gear_list(start=start, limit=limit)

    def get_gear_details(self, gear_uuid: str) -> dict:
        if not isinstance(gear_uuid, str) or not gear_uuid.strip():
            raise ValueError("gear_uuid is required.")
        return self.client.get_gear_details(gear_uuid)

    def get_gear_stats(self, gear_uuid: str) -> dict:
        if not isinstance(gear_uuid, str) or not gear_uuid.strip():
            raise ValueError("gear_uuid is required.")
        return self.client.get_gear_stats(gear_uuid)

    def get_gear_activities(self, gear_uuid: str, limit: int = 1000) -> list:
        if not isinstance(gear_uuid, str) or not gear_uuid.strip():
            raise ValueError("gear_uuid is required.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer from 1 to 1000.")
        return self.client.get_gear_activities(gear_uuid, limit=limit)

    def get_activity_weather(self, activity_id: int) -> dict:
        if isinstance(activity_id, bool) or not isinstance(activity_id, int) or activity_id <= 0:
            raise ValueError("activity_id must be a positive integer.")
        return self.client.get_activity_weather(str(activity_id))

    def get_training_status(self, day: str) -> dict:
        from datetime import date
        date.fromisoformat(day)
        return self.client.get_training_status(day)

    def get_training_readiness(self, day: str) -> dict:
        from datetime import date
        date.fromisoformat(day)
        return self.client.get_training_readiness(day)

    def get_resting_hr(self, day: str) -> dict:
        from datetime import date
        date.fromisoformat(day)
        return self.client.get_rhr_day(day)

    def get_body_composition(self, start_date: str, end_date: str) -> dict:
        from datetime import date
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        if start > end or (end - start).days > 366:
            raise ValueError("Body composition range must be ordered and no longer than 366 days.")
        return self.client.get_body_composition(start_date, end_date)

    def add_body_composition(self, composition: dict, timestamp: str | None = None) -> dict:
        from datetime import datetime
        allowed = {
            "weight", "percent_fat", "percent_hydration", "visceral_fat_mass",
            "bone_mass", "muscle_mass", "basal_met", "active_met", "physique_rating",
            "metabolic_age", "visceral_fat_rating", "bmi",
        }
        if not isinstance(composition, dict) or set(composition) - allowed or "weight" not in composition:
            raise ValueError("Body composition requires weight and only supported Garmin body-composition fields.")
        for key, value in composition.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} must be a finite numeric value.")
            if not math.isfinite(float(value)):
                raise ValueError(f"{key} must be a finite numeric value.")
            if key == "weight" and not 0 < value < 1000:
                raise ValueError("Body-composition weight must be between 0 and 1,000 kg.")
            if key in {"percent_fat", "percent_hydration"} and not 0 <= value <= 100:
                raise ValueError(f"{key} must be between 0 and 100.")
            if key not in {"percent_fat", "percent_hydration"} and value < 0:
                raise ValueError(f"{key} cannot be negative.")
        if timestamp is not None:
            day = datetime.fromisoformat(timestamp).date().isoformat()
        else:
            day = self._nz_today().isoformat()
        saved = self.client.add_body_composition(timestamp=timestamp, **composition)
        readback = self.get_body_composition(day, day)
        return {
            "saved": saved, "date": day, "composition": composition,
            "readback": readback, "status": "accepted_unverified",
            "verified": False, "verification_status": "readback_available_matcher_not_implemented",
            "message": (
                "Garmin accepted the body-composition FIT upload and a same-day read-back was retrieved, "
                "but the provider response shape is not yet matched field-by-field. Do not treat this as verified."
            ),
        }

    def add_weight(self, value: float, unit: str = "kg", timestamp: str | None = None) -> dict:
        from datetime import datetime
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1000:
            raise ValueError("Weight must be a positive value below 1,000.")
        if unit not in {"kg", "lbs"}:
            raise ValueError("Weight unit must be 'kg' or 'lbs'.")
        if timestamp is not None:
            day = datetime.fromisoformat(timestamp).date().isoformat()
        else:
            day = self._nz_today().isoformat()
        saved = self.client.add_weigh_in(float(value), unitKey=unit, timestamp=timestamp or "")
        readback = self.get_weight(day, day)
        return {
            "saved": saved, "date": day, "value": float(value), "unit": unit,
            "readback": readback,
            "status": "accepted_unverified", "verified": False,
            "verification_status": "readback_available_matcher_not_implemented",
            "message": (
                "Garmin accepted the weigh-in and a same-day read-back was retrieved, "
                "but the provider response shape is not yet matched field-by-field. Do not treat this as verified."
            ),
        }

    def add_hydration(self, milliliters: float, day: str) -> dict:
        from datetime import date
        date.fromisoformat(day)
        if isinstance(milliliters, bool) or not isinstance(milliliters, (int, float)) or not 0 < milliliters <= 10000:
            raise ValueError("Hydration addition must be between 1 and 10,000 ml.")
        saved = self.client.add_hydration_data(float(milliliters), cdate=day)
        readback = self.get_hydration(day, day)
        return {
            "saved": saved, "date": day, "added_milliliters": float(milliliters),
            "readback": readback, "status": "accepted_unverified",
            "verified": False, "verification_status": "readback_available_matcher_not_implemented",
            "message": (
                "Garmin accepted the hydration update and a same-day read-back was retrieved, "
                "but the provider response shape is not yet matched against the expected total. "
                "Do not treat this as verified."
            ),
        }

    @staticmethod
    def _positive_identifier(value: int, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{label} must be a positive integer.")
        return value

    def get_workout(self, workout_id: int) -> dict:
        workout_id = self._positive_identifier(workout_id, "workout_id")
        result = self.client.get_workout_by_id(workout_id)
        if not result:
            raise LookupError(f"Garmin workout {workout_id} was not found.")
        return result

    def get_workouts(self, start: int = 0, limit: int = 100, *,
                     order_by: str | None = None, order_seq: str | None = None,
                     include_atp: bool | None = None) -> list[dict]:
        if isinstance(start, bool) or not isinstance(start, int) or not 0 <= start <= 100000:
            raise ValueError("Workout pagination start must be an integer from 0 to 100000.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("Workout pagination limit must be an integer from 1 to 100.")
        allowed_order = {"WORKOUT_NAME", "WORKOUT_SPORT_PK", "CREATED_DATE",
                         "UPDATE_DATE", "WORKOUT_PROVIDER"}
        if order_by is not None and (not isinstance(order_by, str) or order_by.strip().upper() not in allowed_order):
            raise ValueError(f"Workout order_by must be one of {sorted(allowed_order)}.")
        if order_seq is not None and (not isinstance(order_seq, str) or order_seq.strip().upper() not in {"ASC", "DESC"}):
            raise ValueError("Workout order_seq must be ASC or DESC.")
        if include_atp is not None and not isinstance(include_atp, bool):
            raise ValueError("include_atp must be a boolean or null.")
        result = self.client.get_workouts(
            start=start, limit=limit,
            order_by=order_by.strip().upper() if order_by else None,
            order_seq=order_seq.strip().upper() if order_seq else None,
            include_atp=include_atp,
        )
        if not isinstance(result, list):
            raise RuntimeError("Garmin returned an unexpected workout-library response.")
        return result

    def get_workout_count(self, include_atp: bool = False) -> dict:
        if not isinstance(include_atp, bool):
            raise ValueError("include_atp must be a boolean.")
        result = self.client.get_workout_count(include_atp=include_atp)
        if not isinstance(result, dict):
            raise RuntimeError("Garmin returned an unexpected workout count response.")
        return result

    def get_all_workouts(self, *, limit: int = 100, include_atp: bool = False,
                         overlap: int = 20, max_passes: int = 3) -> dict:
        """Fetch a stable, count-verified workout library.

        Garmin's offset pages can shift around equal timestamps while the
        library changes. Each pass therefore reads the complete offset range,
        and success requires two consecutive complete passes with the same
        workout-ID set. A matching count from one partial sweep is insufficient.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 2 <= limit <= 100:
            raise ValueError("Workout page limit must be an integer from 2 to 100.")
        if isinstance(overlap, bool) or not isinstance(overlap, int) or not 1 <= overlap < limit:
            raise ValueError("Workout page overlap must be at least 1 and smaller than limit.")
        if isinstance(max_passes, bool) or not isinstance(max_passes, int) or not 2 <= max_passes <= 5:
            raise ValueError("Workout pagination passes must be between 2 and 5 for stable verification.")
        if not isinstance(include_atp, bool):
            raise ValueError("include_atp must be a boolean.")

        count_result = self.get_workout_count(include_atp=include_atp)
        expected = count_result.get("totalCount")
        if isinstance(expected, bool):
            raise RuntimeError("Garmin workout count did not contain a valid totalCount.")
        try:
            expected = int(expected)
        except (TypeError, ValueError):
            raise RuntimeError("Garmin workout count did not contain a valid totalCount.") from None
        if expected < 0:
            raise RuntimeError("Garmin returned a negative workout count.")
        if expected == 0:
            return {
                "total_count": 0, "unique_count": 0, "page_calls": 0,
                "passes": 0, "duplicate_ids": [], "workouts": [],
                "sort": "CREATED_DATE ASC, workoutId ASC",
                "stable_snapshot": True,
            }

        previous_ids: set[str] | None = None
        stable_confirmed = False
        stable_records: dict[str, dict] | None = None
        duplicate_ids: set[str] = set()
        page_calls = 0
        used_passes = 0

        for pass_number in range(1, max_passes + 1):
            used_passes = pass_number
            pass_records: dict[str, dict] = {}
            start = 0
            complete_sweep = True
            while start < expected:
                page = self.get_workouts(
                    start=start, limit=limit, order_by="CREATED_DATE",
                    order_seq="ASC", include_atp=include_atp,
                )
                page_calls += 1
                if not page:
                    complete_sweep = False
                    break
                for item in page:
                    if not isinstance(item, dict):
                        raise RuntimeError("Garmin returned a malformed workout row.")
                    workout_id = item.get("workoutId")
                    if workout_id is None:
                        raise RuntimeError("Garmin returned a workout without workoutId; refusing an unverifiable complete list.")
                    key = str(workout_id)
                    if key in pass_records:
                        duplicate_ids.add(key)
                    else:
                        pass_records[key] = item
                if len(pass_records) > expected:
                    raise RuntimeError(
                        f"Garmin returned {len(pass_records)} unique workout IDs but its count endpoint reported {expected}."
                    )
                if start + len(page) >= expected:
                    break
                if len(page) < limit:
                    complete_sweep = False
                    break
                start += limit - overlap

            if not complete_sweep or len(pass_records) != expected:
                previous_ids = None
                stable_records = None
                continue

            current_ids = set(pass_records)
            if previous_ids == current_ids:
                stable_records = pass_records
                stable_confirmed = True
                break
            previous_ids = current_ids
            stable_records = pass_records

        if stable_records is None or previous_ids is None or len(previous_ids) != expected:
            retrieved = len(previous_ids) if previous_ids is not None else 0
            raise RuntimeError(
                f"Garmin workout pagination remained incomplete after {used_passes} passes: "
                f"retrieved {retrieved} unique IDs, count endpoint reported {expected}."
            )
        # A single complete sweep is not enough: require the final two complete
        # sweeps to agree. If max_passes ended after only one, fail closed.
        if not stable_confirmed:
            raise RuntimeError(
                f"Garmin workout pagination did not stabilise after {used_passes} passes; "
                "the final two complete sweeps did not confirm the same workout IDs."
            )

        workouts = sorted(
            stable_records.values(),
            key=lambda item: (
                str(item.get("createdDate") or item.get("createdDateLocal") or ""),
                str(item.get("workoutId")),
            ),
        )
        return {
            "total_count": expected,
            "unique_count": len(workouts),
            "page_calls": page_calls,
            "passes": used_passes,
            "duplicate_ids": sorted(duplicate_ids),
            "sort": "CREATED_DATE ASC, workoutId ASC (client-side tie-break)",
            "stable_snapshot": True,
            "workouts": workouts,
        }

    @staticmethod
    def _calendar_entries(value) -> list[dict]:
        """Normalize Garmin's empty, singleton-object and list calendar responses."""
        if value == {}:
            return []
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, list) or any(not isinstance(entry, dict) for entry in value):
            raise RuntimeError("Garmin calendar returned an unexpected response.")
        return value

    def _scheduled_for_date(self, workout_id: int, calendar_date: str) -> list[dict]:
        entries = self._calendar_entries(
            self.client.get_scheduled_workouts_by_period(calendar_date, calendar_date)
        )
        matches = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            scheduled_date = entry.get("date") or entry.get("scheduleDate") or entry.get("calendarDate")
            workout = entry.get("workout") if isinstance(entry.get("workout"), dict) else {}
            entry_workout_id = entry.get("workoutId") or workout.get("workoutId")
            if str(entry_workout_id) == str(workout_id) and scheduled_date == calendar_date:
                matches.append(entry)
        return matches

    @staticmethod
    def _is_not_found_error(error: Exception) -> bool:
        """Return true only when the provider explicitly reports HTTP 404."""
        response = getattr(error, "response", None)
        status = getattr(error, "status_code", None)
        if status is None and response is not None:
            status = getattr(response, "status_code", None)
        return status == 404

    def delete_workout(self, workout_id: int) -> dict:
        workout_id = self._positive_identifier(workout_id, "workout_id")
        preview = self.get_workout(workout_id)
        # Capture whether this workout was visible in the library listing before
        # deletion. The listing can be capped, so absence after deletion is only
        # useful evidence when the same ID was present before the delete.
        before_list = self.get_workouts(start=0, limit=100)
        was_listed = any(
            isinstance(item, dict) and str(item.get("workoutId")) == str(workout_id)
            for item in before_list
        )
        self.client.delete_workout(workout_id)
        try:
            # A successful detail response, even an empty object, is not
            # affirmative evidence that Garmin removed the workout.
            self.client.get_workout_by_id(workout_id)
            verified = False
        except Exception as error:
            verified = self._is_not_found_error(error)
            if not verified and was_listed:
                try:
                    after_list = self.get_workouts(start=0, limit=100)
                    verified = not any(
                        isinstance(item, dict) and str(item.get("workoutId")) == str(workout_id)
                        for item in after_list
                    )
                except Exception:
                    verified = False
        return {
            "workout_id": workout_id,
            "deleted": True,
            "delete_confirmed": bool(verified),
            "status": "verified" if verified else "accepted_unverified",
            "verified": bool(verified),
            "verified_deleted": bool(verified),
            "previous_workout": preview,
            "message": "Garmin workout removal was confirmed by read-back." if verified else
                       "Garmin accepted the delete request, but removal could not be confirmed. Check the workout library before retrying.",
        }

    def unschedule_workout(self, scheduled_workout_id: int) -> dict:
        import time
        scheduled_workout_id = self._positive_identifier(scheduled_workout_id, "scheduled_workout_id")
        before = self.client.get_scheduled_workout_by_id(scheduled_workout_id)
        if not before:
            raise LookupError(f"Scheduled calendar entry {scheduled_workout_id} was not found.")
        # Garmin's single-entry lookup can remain stale after a successful
        # DELETE. Verify against the calendar range instead, keyed by the
        # provider's scheduled-workout ID (not the underlying workout ID).
        calendar_date = (
            before.get("date") or before.get("scheduleDate") or before.get("calendarDate")
            if isinstance(before, dict) else None
        )
        if not isinstance(before, dict):
            raise RuntimeError("Garmin returned an unexpected scheduled-workout detail; refusing to unschedule.")
        schedule_ids = [
            before.get(key) for key in ("scheduledWorkoutId", "workoutScheduleId", "scheduleId")
            if before.get(key) is not None
        ]
        if not any(str(value) == str(scheduled_workout_id) for value in schedule_ids):
            raise RuntimeError("Garmin scheduled-workout detail did not confirm the requested ID; refusing to unschedule.")
        if not isinstance(calendar_date, str):
            raise RuntimeError("Garmin scheduled-workout detail has no calendar date for safe verification; refusing to unschedule.")
        from datetime import date
        try:
            parsed_date = date.fromisoformat(calendar_date)
        except ValueError:
            raise RuntimeError("Garmin scheduled-workout detail has an invalid calendar date; refusing to unschedule.") from None
        if parsed_date.isoformat() != calendar_date:
            raise RuntimeError("Garmin scheduled-workout detail has an invalid calendar date; refusing to unschedule.")
        self.client.unschedule_workout(int(scheduled_workout_id))
        verified = False
        readback_error = None
        for attempt in range(3):
            try:
                entries = self._calendar_entries(
                    self.client.get_scheduled_workouts_by_period(
                        str(calendar_date), str(calendar_date)
                    )
                )
                still_present = any(
                    isinstance(entry, dict) and any(
                        str(entry.get(key)) == str(scheduled_workout_id)
                        for key in ("scheduledWorkoutId", "workoutScheduleId", "scheduleId")
                        if entry.get(key) is not None
                    )
                    for entry in entries
                )
                if not still_present:
                    verified = True
                    break
            except Exception as error:
                readback_error = type(error).__name__
            if attempt < 2:
                time.sleep(0.5)
        return {
            "scheduled_workout_id": int(scheduled_workout_id),
            "unscheduled": True,
            "unschedule_confirmed": bool(verified),
            "status": "verified" if verified else "accepted_unverified",
            "verified": bool(verified),
            "verified_removed": bool(verified),
            "verification_attempts": attempt + 1 if calendar_date else 0,
            "verification_date": str(calendar_date) if calendar_date else None,
            "verification_error": readback_error,
            "message": "Garmin calendar removal was confirmed by date-range read-back." if verified else
                       "Garmin accepted the unschedule request, but date-range calendar read-back could not confirm removal. Check the calendar before retrying.",
        }

    def get_calendar(self, start_date: str, end_date: str, compact: bool = False) -> list[dict]:
        from datetime import date
        if not isinstance(start_date, str) or not isinstance(end_date, str):
            raise ValueError("Calendar dates must use YYYY-MM-DD.")
        if not isinstance(compact, bool):
            raise ValueError("Calendar compact must be a boolean.")
        try:
            start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        except ValueError:
            raise ValueError("Calendar dates must use YYYY-MM-DD.") from None
        if start.isoformat() != start_date or end.isoformat() != end_date:
            raise ValueError("Calendar dates must use YYYY-MM-DD.")
        # The documented maximum is 93 calendar dates, inclusive.
        if start > end or (end - start).days > 92:
            raise ValueError("Calendar range must be ordered and no longer than 93 days.")
        result = self._calendar_entries(
            self.client.get_scheduled_workouts_by_period(start_date, end_date)
        )
        if not compact:
            return result
        return [_calendar_receipt(entry) for entry in result]

    def schedule(self, workout_id: int, calendar_date: str) -> dict:
        from datetime import date
        workout_id = self._positive_identifier(workout_id, "workout_id")
        if not isinstance(calendar_date, str):
            raise ValueError("calendar_date must use YYYY-MM-DD.")
        parsed_date = date.fromisoformat(calendar_date)
        if parsed_date.isoformat() != calendar_date:
            raise ValueError("calendar_date must use YYYY-MM-DD.")
        existing = self._scheduled_for_date(workout_id, calendar_date)
        if existing:
            return {"workout_id": int(workout_id), "scheduled_date": calendar_date,
                    "scheduled": True, "verified": True, "already_scheduled": True,
                    "schedule_entry": _schedule_receipt(existing[0])}
        response = self.client.schedule_workout(int(workout_id), calendar_date)
        try:
            verified = self._scheduled_for_date(workout_id, calendar_date)
        except Exception as error:
            return {
                "workout_id": int(workout_id), "scheduled_date": calendar_date,
                "scheduled": True, "verified": False, "status": "accepted_unverified",
                "already_scheduled": False, "schedule_response": _schedule_receipt(response),
                "schedule_entry": None, "verification_error": type(error).__name__,
                "message": (
                    "Garmin accepted the schedule request, but calendar read-back failed. "
                    "Check the Garmin calendar before attempting another schedule."
                ),
            }
        if not verified:
            return {
                "workout_id": int(workout_id), "scheduled_date": calendar_date,
                "scheduled": True, "verified": False, "status": "accepted_unverified",
                "already_scheduled": False, "schedule_response": _provider_id_receipt(response, "scheduledWorkoutId"),
                "schedule_entry": None, "verification_error": "calendar_entry_not_found",
                "message": (
                    "Garmin accepted the schedule request, but calendar read-back did not confirm it. "
                    "Check the Garmin calendar before attempting another schedule."
                ),
            }
        return {"workout_id": int(workout_id), "scheduled_date": calendar_date,
                "scheduled": True, "verified": True, "status": "verified",
                "already_scheduled": False, "schedule_response": _provider_id_receipt(response, "scheduledWorkoutId"),
                "schedule_entry": _schedule_receipt(verified[0])}
