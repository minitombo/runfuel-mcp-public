"""Regression coverage for neutral intensity to Garmin step-type mappings."""

import pytest

from runfuel.models.workout import StructuredWorkout, WorkoutStep
from runfuel.providers.garmin.workout_adapter import from_garmin_dto, to_garmin_dto


@pytest.mark.parametrize(
    ("intensity", "garmin_step_type"),
    [
        ("easy", "interval"),
        ("steady", "interval"),
        ("tempo", "interval"),
        ("threshold", "interval"),
        ("vo2max", "interval"),
        ("warmup", "warmup"),
        ("cooldown", "cooldown"),
        ("recovery", "recovery"),
        ("rest", "rest"),
    ],
)
def test_intensity_mapping_round_trip_is_explicit_and_preserves_step_name(
    intensity, garmin_step_type,
):
    workout = StructuredWorkout(
        name="Intensity mapping regression",
        sport="running",
        steps=[
            WorkoutStep(
                name=f"Run ({intensity})",
                intensity=intensity,
                duration_type="time",
                duration_value=180,
            )
        ],
    )

    garmin_dto = to_garmin_dto(workout)
    garmin_step = garmin_dto["workoutSegments"][0]["workoutSteps"][0]

    assert garmin_step["stepType"]["stepTypeKey"] == garmin_step_type
    assert garmin_step["description"] == f"Run ({intensity})"
    assert garmin_step["endCondition"]["conditionTypeKey"] == "time"
    assert garmin_step["endConditionValue"] == 180.0

    imported = from_garmin_dto(garmin_dto)
    imported_step = imported["workout"]["steps"][0]

    # Garmin's generic interval type cannot reveal whether the source was easy,
    # steady, tempo, threshold or VO2max. The description is the preserved label.
    expected_imported_intensity = (
        "interval" if garmin_step_type == "interval" else intensity
    )
    assert imported_step["intensity"] == expected_imported_intensity
    assert imported_step["name"] == f"Run ({intensity})"
    assert imported["conversion_report"]["lossless"] is True
    assert imported["conversion_report"]["editable"] is True


def test_live_test_workout_easy_step_maps_to_garmin_interval():
    workout = StructuredWorkout(
        name="RunFuel Live Write Test",
        sport="running",
        steps=[
            WorkoutStep(
                name="Run (easy)",
                intensity="easy",
                duration_type="time",
                duration_value=180,
            )
        ],
    )

    payload = to_garmin_dto(workout)
    step = payload["workoutSegments"][0]["workoutSteps"][0]

    assert step["description"] == "Run (easy)"
    assert step["stepType"] == {
        "stepTypeId": 3,
        "stepTypeKey": "interval",
        "displayOrder": 3,
    }

    readback = from_garmin_dto(payload)
    assert readback["workout"]["steps"][0]["name"] == "Run (easy)"
    assert readback["workout"]["steps"][0]["intensity"] == "interval"
    assert readback["conversion_report"]["lossless"] is True
    assert readback["conversion_report"]["editable"] is True
