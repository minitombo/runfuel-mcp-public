from copy import deepcopy

from pydantic import ValidationError
import pytest

from runfuel.models.workout import StructuredWorkout, WorkoutStep, WorkoutTarget
from runfuel.providers.garmin.workout_adapter import (
    _assert_existing_features_preserved, from_garmin_dto, to_garmin_dto, workout_readback_matches,
)


def test_running_interval_workout_maps_repeat_group_and_pace():
    workout = StructuredWorkout(
        name="1km repeats",
        sport="running",
        steps=[
            WorkoutStep(name="Warm up", intensity="warmup", duration_type="time", duration_value=600),
            WorkoutStep(
                name="Intervals", intensity="interval", duration_type="repetitions",
                repetitions=5,
                steps=[
                    WorkoutStep(name="Fast 1km", intensity="threshold", duration_type="distance",
                                duration_value=1000,
                                target=WorkoutTarget(type="pace", minimum=300, maximum=315, unit="seconds_per_km")),
                    WorkoutStep(name="Recovery", intensity="recovery", duration_type="time", duration_value=120),
                ],
            ),
            WorkoutStep(name="Cool down", intensity="cooldown", duration_type="time", duration_value=600),
        ],
    )
    dto = to_garmin_dto(workout)
    steps = dto["workoutSegments"][0]["workoutSteps"]
    assert dto["sportType"]["sportTypeId"] == 1
    assert steps[1]["type"] == "RepeatGroupDTO"
    assert steps[1]["stepType"] == {"stepTypeId": 6, "stepTypeKey": "repeat", "displayOrder": 6}
    assert steps[1]["smartRepeat"] is False
    assert steps[1]["numberOfIterations"] == 5
    assert [s["stepOrder"] for s in [steps[0], steps[1], *steps[1]["workoutSteps"], steps[2]]] == [1, 2, 3, 4, 5]
    pace = steps[1]["workoutSteps"][0]
    assert pace["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    # Garmin pace.zone stores faster (higher m/s) bound first.
    assert pace["targetValueOne"] == pytest.approx(1000 / 300)
    assert pace["targetValueTwo"] == pytest.approx(1000 / 315)


def test_invalid_repeat_group_without_count_is_rejected():
    with pytest.raises(ValidationError):
        WorkoutStep(name="bad repeat", duration_type="repetitions", steps=[
            WorkoutStep(name="run", duration_type="time", duration_value=60)
        ])


def test_swimming_sport_maps_to_garmin_workout_sport_id():
    workout = StructuredWorkout(name="Swim", sport="swimming", steps=[
        WorkoutStep(name="Main set", duration_type="distance", duration_value=500)
    ])
    assert to_garmin_dto(workout)["sportType"]["sportTypeId"] == 4

def test_named_heart_rate_zone_uses_zone_number():
    workout = StructuredWorkout(name="Z2", sport="running", steps=[
        WorkoutStep(name="Steady", duration_type="time", duration_value=1200,
                    target=WorkoutTarget(type="heart_rate", zone_number=2))
    ])
    step = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"][0]
    assert step["targetType"]["workoutTargetTypeId"] == 4
    assert step["zoneNumber"] == 2
    assert "targetValueOne" not in step


def test_cycling_power_zone_and_absolute_power_mapping():
    workout = StructuredWorkout(name="Bike", sport="cycling", steps=[
        WorkoutStep(name="Power zone", duration_type="time", duration_value=300,
                    target=WorkoutTarget(type="power_zone", zone_number=4)),
        WorkoutStep(name="Watts", duration_type="time", duration_value=300,
                    target=WorkoutTarget(type="power", minimum=200, maximum=250, unit="watts")),
    ])
    steps = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"]
    assert steps[0]["targetType"]["workoutTargetTypeId"] == 2
    assert steps[0]["zoneNumber"] == 4
    assert steps[1]["targetType"] == {"workoutTargetTypeId": 2, "workoutTargetTypeKey": "power.zone"}
    assert steps[1]["targetValueOne"] == 200


def test_swimming_pace_is_encoded_as_secondary_target():
    workout = StructuredWorkout(name="Swim", sport="swimming", steps=[
        WorkoutStep(name="100m", duration_type="distance", duration_value=100,
                    target=WorkoutTarget(type="pace", minimum=140, maximum=160,
                                         unit="seconds_per_100m"))
    ])
    with pytest.raises(ValueError, match="Absolute swim pace ranges"):
        to_garmin_dto(workout)


def test_strength_workout_reps_and_weight_fields():
    workout = StructuredWorkout(name="Strength", sport="strength", steps=[
        WorkoutStep(name="Bench press", intensity="strength", duration_type="reps",
                    duration_value=10, exercise_category="BENCH_PRESS",
                    exercise_name="BARBELL_BENCH_PRESS", weight_value=40),
    ])
    step = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"][0]
    assert step["stepType"] == {"stepTypeId": 3, "stepTypeKey": "interval", "displayOrder": 3}
    assert step["endCondition"] == {"conditionTypeId": 10, "conditionTypeKey": "reps", "displayOrder": 10, "displayable": True}
    assert step["category"] == "BENCH_PRESS"
    assert step["weightUnit"] == {"unitId": 8, "unitKey": "kilogram", "factor": 1000.0}
    assert step["weightValue"] == 40000

def test_workout_target_units_are_validated_before_garmin_conversion():
    with pytest.raises(ValueError, match="watts"):
        WorkoutTarget(type="power", minimum=100, maximum=200, unit="mps")
    with pytest.raises(ValueError, match="seconds_per_km"):
        WorkoutTarget(type="pace", minimum=300, maximum=330, unit="mps")
    with pytest.raises(ValueError, match="positive"):
        WorkoutTarget(type="heart_rate", minimum=0, maximum=150, unit="bpm")


def test_walking_pace_is_allowed_with_running_pace_units():
    workout = StructuredWorkout(name="Brisk walk", sport="walking", steps=[
        WorkoutStep(name="Steady walk", duration_type="time", duration_value=900,
                    target=WorkoutTarget(type="pace", minimum=600, maximum=660,
                                         unit="seconds_per_km"))
    ])
    step = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"][0]
    assert step["targetType"]["workoutTargetTypeKey"] == "pace.zone"

def test_walking_workout_maps_to_garmin_sport_type():
    workout = StructuredWorkout(name="Walk", sport="walking", steps=[
        WorkoutStep(name="Walk", duration_type="time", duration_value=1800)
    ])
    assert to_garmin_dto(workout)["sportType"]["sportTypeId"] == 6



def test_running_cadence_target_uses_garmin_cadence_type():
    workout = StructuredWorkout(name="Cadence", sport="running", steps=[
        WorkoutStep(name="Strides", duration_type="time", duration_value=120,
                    target=WorkoutTarget(type="cadence", minimum=170, maximum=180,
                                         unit="steps_per_minute"))
    ])
    step = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"][0]
    assert step["targetType"]["workoutTargetTypeId"] == 3
    assert step["targetType"]["workoutTargetTypeKey"] == "cadence"
    assert step["targetValueOne"] == 170
    assert step["targetValueTwo"] == 180

def test_strength_repetition_count_must_be_integer():
    with pytest.raises(ValueError, match="whole numbers"):
        WorkoutStep(name="Bench", intensity="strength", duration_type="reps",
                    duration_value=10.5, exercise_category="BENCH_PRESS")


def test_workout_repeat_nesting_is_bounded():
    leaf = WorkoutStep(name="Fast", duration_type="time", duration_value=60)
    nested = leaf
    for index in range(5):
        nested = WorkoutStep(name=f"Repeat {index}", duration_type="repetitions",
                             repetitions=2, steps=[nested])
    with pytest.raises(ValueError, match="four levels"):
        StructuredWorkout(name="Too deep", sport="running", steps=[nested])

def test_swimming_css_offset_maps_to_secondary_target():
    workout = StructuredWorkout(name="CSS Swim", sport="swimming", steps=[
        WorkoutStep(name="CSS + 5", duration_type="distance", duration_value=400,
                    target=WorkoutTarget(type="swim_css_offset", offset_seconds=5))
    ])
    step = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"][0]
    assert step["targetType"]["workoutTargetTypeKey"] == "no.target"
    assert step["secondaryTargetType"]["workoutTargetTypeId"] == 17
    assert step["secondaryTargetType"]["workoutTargetTypeKey"] == "swim.css.offset"
    assert step["secondaryTargetValueOne"] == 5
    assert step["secondaryTargetValueTwo"] == 0

def test_other_sport_uses_garmin_other_workout_type():
    workout = StructuredWorkout(name="Other", sport="other", steps=[
        WorkoutStep(name="Open", duration_type="open")
    ])
    dto = to_garmin_dto(workout)
    assert dto["sportType"]["sportTypeId"] == 3
    assert dto["sportType"]["sportTypeKey"] == "other"

def test_garmin_workout_readback_verifies_full_structure_and_targets():
    workout = StructuredWorkout(name="Readback", sport="running", description="Easy run",
                                estimated_duration_seconds=900, steps=[
        WorkoutStep(name="Warm up", intensity="warmup", duration_type="time",
                    duration_value=300),
        WorkoutStep(name="Steady", intensity="steady", duration_type="time",
                    duration_value=600,
                    target=WorkoutTarget(type="heart_rate", zone_number=2)),
    ])
    expected = to_garmin_dto(workout)
    saved = deepcopy(expected)
    saved["workoutId"] = 123
    saved["ownerId"] = 456
    assert workout_readback_matches(expected, saved)

    changed_target = deepcopy(saved)
    changed_target["workoutSegments"][0]["workoutSteps"][1]["targetType"] = {
        "workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"
    }
    assert not workout_readback_matches(expected, changed_target)

    missing_step = deepcopy(saved)
    missing_step["workoutSegments"][0]["workoutSteps"].pop()
    assert not workout_readback_matches(expected, missing_step)

    wrong_sport = deepcopy(saved)
    wrong_sport["sportType"]["sportTypeId"] = 2
    assert not workout_readback_matches(expected, wrong_sport)



class FakeWellnessClient:
    def today(self):
        from datetime import date
        return date(2026, 12, 2)

    def add_body_composition(self, **kwargs):
        return {"accepted": True}

    def get_body_composition(self, start_date, end_date):
        return {"date": start_date, "items": [{"weight": 80.0}]}

    def add_weigh_in(self, value, unitKey, timestamp):
        return {"accepted": True}

    def connectapi(self, path, **kwargs):
        if path.startswith("/weight-service/weight/range/"):
            return {"dateWeightList": [{"weight": 80.0, "unit": "kg"}]}
        raise AssertionError(f"Unexpected Garmin endpoint: {path}")

    def add_hydration_data(self, value, cdate):
        return {"accepted": True}

    def get_daily_hydration_stats(self, start_date, end_date):
        return [{"calendarDate": start_date, "valueInMilliliters": 500}]


def test_wellness_writes_are_explicitly_accepted_but_unverified():
    from runfuel.providers.garmin.workout_adapter import GarminWorkoutClient

    adapter = GarminWorkoutClient(FakeWellnessClient())

    weight = adapter.add_weight(80, "kg", "2026-12-02T08:00:00")
    assert weight["status"] == "accepted_unverified"
    assert weight["verified"] is False
    assert weight["readback"]

    hydration = adapter.add_hydration(250, "2026-12-02")
    assert hydration["status"] == "accepted_unverified"
    assert hydration["verified"] is False
    assert hydration["readback"]

    composition = adapter.add_body_composition(
        {"weight": 80}, "2026-12-02T08:00:00"
    )
    assert composition["status"] == "accepted_unverified"
    assert composition["verified"] is False
    assert composition["readback"]


def test_delete_does_not_treat_empty_detail_response_as_confirmation():
    from runfuel.providers.garmin.workout_adapter import GarminWorkoutClient

    class EmptyReadback:
        def __init__(self):
            self.detail_reads = 0

        def get_workout_by_id(self, workout_id):
            self.detail_reads += 1
            if self.detail_reads == 1:
                return {"workoutId": workout_id, "workoutName": "Temporary"}
            return {}

        def get_workouts(self, start=0, limit=100, **kwargs):
            return [{"workoutId": 12345, "workoutName": "Temporary"}]

        def delete_workout(self, workout_id):
            return {"accepted": True}

    result = GarminWorkoutClient(EmptyReadback()).delete_workout(12345)
    assert result["deleted"] is True
    assert result["verified_deleted"] is False
    assert result["status"] == "accepted_unverified"


@pytest.mark.parametrize(
    ("workout_id", "device_id"),
    [
        (True, 999), (12345, True), (1.5, 999), (12345, 1.5),
        ("12345", 999), (12345, "999"), (0, 999), (12345, -1),
    ],
)
def test_device_push_rejects_invalid_identifiers(workout_id, device_id):
    from runfuel.providers.garmin.workout_adapter import GarminWorkoutClient

    class NoCalls:
        def get_workout_by_id(self, workout_id):
            raise AssertionError("Identifier validation must run before provider reads.")

    with pytest.raises(ValueError, match="positive integer"):
        GarminWorkoutClient(NoCalls()).push_workout_to_device(workout_id, device_id)


def test_garmin_delete_workout_does_not_claim_unverified_removal():
    from runfuel.providers.garmin.workout_adapter import GarminWorkoutClient

    class DeleteClient:
        def __init__(self):
            self.lookup_count = 0

        def get_workout_by_id(self, workout_id):
            self.lookup_count += 1
            if self.lookup_count == 1:
                return {"workoutId": workout_id, "workoutName": "Test"}
            raise RuntimeError("temporary provider read failure")

        def get_workouts(self, **kwargs):
            return []

        def delete_workout(self, workout_id):
            return {"accepted": True}

    result = GarminWorkoutClient(DeleteClient()).delete_workout(123)
    assert result["status"] == "accepted_unverified"
    assert result["deleted"] is True
    assert result["delete_confirmed"] is False
    assert result["verified"] is False
    assert "before retrying" in result["message"]


def test_garmin_unschedule_reports_unverified_when_calendar_read_fails():
    from runfuel.providers.garmin.workout_adapter import GarminWorkoutClient

    class ScheduleClient:
        def __init__(self):
            self.lookup_count = 0

        def get_scheduled_workout_by_id(self, scheduled_id):
            self.lookup_count += 1
            return {"scheduledWorkoutId": scheduled_id, "date": "2026-12-06"}

        def unschedule_workout(self, scheduled_id):
            return {"accepted": True}

        def get_scheduled_workouts_by_period(self, start, end):
            raise RuntimeError("temporary provider read failure")

    result = GarminWorkoutClient(ScheduleClient()).unschedule_workout(456)
    assert result["status"] == "accepted_unverified"
    assert result["unscheduled"] is True
    assert result["unschedule_confirmed"] is False
    assert result["verified"] is False
    assert "before retrying" in result["message"]



def test_repeat_group_preserves_garmin_repeat_flags_and_verifies_them():
    workout = StructuredWorkout(name="Six by 400", sport="running", steps=[
        WorkoutStep(
            name="Six repeats", duration_type="repetitions", repetitions=6,
            skip_last_rest_step=True, smart_repeat=False,
            steps=[
                WorkoutStep(name="Sprint", intensity="interval",
                            duration_type="distance", duration_value=400),
                WorkoutStep(name="Recovery", intensity="recovery",
                            duration_type="distance", duration_value=200),
            ],
        ),
    ])
    expected = to_garmin_dto(workout)
    group = expected["workoutSegments"][0]["workoutSteps"][0]
    assert group["numberOfIterations"] == 6
    assert group["skipLastRestStep"] is True
    assert group["smartRepeat"] is False
    assert [step["stepOrder"] for step in group["workoutSteps"]] == [2, 3]

    saved = deepcopy(expected)
    saved["workoutId"] = 123
    assert workout_readback_matches(expected, saved)

    changed = deepcopy(saved)
    changed["workoutSegments"][0]["workoutSteps"][0]["skipLastRestStep"] = False
    assert not workout_readback_matches(expected, changed)


def test_repeat_group_flags_are_rejected_on_executable_steps():
    with pytest.raises(ValidationError, match="Repeat-group flags"):
        WorkoutStep(name="Easy", duration_type="time", duration_value=60,
                    skip_last_rest_step=True)



def test_garmin_detail_converter_round_trips_repeat_and_heart_rate_target():
    raw = {
        "workoutId": 7788,
        "workoutName": "Imported intervals",
        "description": "Structured test",
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "estimatedDurationInSecs": 1800,
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
            "workoutSteps": [
                {
                    "type": "ExecutableStepDTO", "stepOrder": 1,
                    "stepType": {"stepTypeId": 1, "stepTypeKey": "warmup"},
                    "description": "Warm up",
                    "endCondition": {"conditionTypeKey": "time"},
                    "endConditionValue": 600,
                    "targetType": {"workoutTargetTypeKey": "no.target"},
                },
                {
                    "type": "RepeatGroupDTO", "stepOrder": 2,
                    "description": "Six intervals", "numberOfIterations": 6,
                    "smartRepeat": False, "skipLastRestStep": True,
                    "endCondition": {"conditionTypeKey": "iterations"},
                    "endConditionValue": 6,
                    "workoutSteps": [
                        {
                            "type": "ExecutableStepDTO", "stepOrder": 3,
                            "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
                            "description": "Fast",
                            "endCondition": {"conditionTypeKey": "distance"},
                            "endConditionValue": 400,
                            "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
                            "zoneNumber": 4,
                        },
                        {
                            "type": "ExecutableStepDTO", "stepOrder": 4,
                            "stepType": {"stepTypeId": 4, "stepTypeKey": "recovery"},
                            "description": "Recover",
                            "endCondition": {"conditionTypeKey": "time"},
                            "endConditionValue": 120,
                            "targetType": {"workoutTargetTypeKey": "no.target"},
                        },
                    ],
                },
            ],
        }],
    }
    result = from_garmin_dto(raw)
    assert result["conversion_report"]["lossless"] is True
    assert result["conversion_report"]["editable"] is True
    workout = StructuredWorkout.model_validate(result["workout"])
    assert workout.steps[0].duration_value == 600
    repeat = workout.steps[1]
    assert repeat.repetitions == 6
    assert repeat.skip_last_rest_step is True
    assert repeat.smart_repeat is False
    assert repeat.steps[0].target.type == "heart_rate"
    assert repeat.steps[0].target.zone_number == 4
    assert repeat.steps[0].duration_value == 400
    rebuilt = to_garmin_dto(workout)
    rebuilt_group = rebuilt["workoutSegments"][0]["workoutSteps"][1]
    assert rebuilt_group["numberOfIterations"] == 6
    assert rebuilt_group["skipLastRestStep"] is True
    assert rebuilt_group["workoutSteps"][0]["zoneNumber"] == 4
    assert rebuilt_group["workoutSteps"][0]["endConditionValue"] == 400


def test_garmin_detail_converter_maps_speed_targets_and_round_trips():
    result = from_garmin_dto({
        "workoutName": "Speed", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Fast",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 120,
            "targetType": {"workoutTargetTypeKey": "speed.zone"},
            "targetValueOne": 2.5, "targetValueTwo": 3.2,
        }]}],
    })
    assert result["conversion_report"]["editable"] is True
    assert any("speed.zone target unit is null" in item
               for item in result["conversion_report"]["assumptions"])
    workout = StructuredWorkout.model_validate(result["workout"])
    speed = workout.steps[0].target
    assert speed.type == "speed"
    assert speed.minimum == pytest.approx(2.5)
    assert speed.maximum == pytest.approx(3.2)
    assert speed.unit == "mps"
    rebuilt = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"][0]
    assert rebuilt["targetType"]["workoutTargetTypeKey"] == "speed.zone"
    assert rebuilt["targetValueOne"] == pytest.approx(2.5)
    assert rebuilt["targetValueTwo"] == pytest.approx(3.2)


def test_garmin_detail_converter_maps_pace_and_cycling_power_targets():
    running = from_garmin_dto({
        "workoutName": "Pace", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Tempo",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "distance"}, "endConditionValue": 1000,
            "targetType": {"workoutTargetTypeKey": "pace.zone"},
            "targetValueOne": 3.3333333333, "targetValueTwo": 3.0,
        }]}],
    })
    assert running["conversion_report"]["editable"] is True
    pace = StructuredWorkout.model_validate(running["workout"]).steps[0].target
    assert pace.type == "pace"
    assert pace.minimum == pytest.approx(300)
    assert pace.maximum == pytest.approx(333.3333333)
    rebuilt_pace = to_garmin_dto(StructuredWorkout.model_validate(running["workout"]))
    rebuilt_step = rebuilt_pace["workoutSegments"][0]["workoutSteps"][0]
    assert rebuilt_step["targetValueOne"] == pytest.approx(3.3333333333)
    assert rebuilt_step["targetValueTwo"] == pytest.approx(3.0)

    # Match the ordering seen in live Garmin Coach DTOs: faster m/s bound first.
    coach = from_garmin_dto({
        "workoutName": "Coach pace", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Goal pace",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 300,
            "targetType": {"workoutTargetTypeKey": "pace.zone"},
            "targetValueOne": 2.9846216, "targetValueTwo": 2.8778775,
            "targetValueUnit": None, "zoneNumber": None,
        }]}],
    })
    assert coach["conversion_report"]["lossless"] is True
    assert coach["conversion_report"]["editable"] is True
    assert coach["conversion_report"]["lossless_scope"] == (
        "portable_workout_semantics_excludes_provider_generated_step_ids"
    )
    assert len(coach["conversion_report"]["assumptions"]) == 1
    assert "metres per second" in coach["conversion_report"]["assumptions"][0]
    coach_workout = StructuredWorkout.model_validate(coach["workout"])
    coach_pace = coach_workout.steps[0].target
    assert coach_pace.minimum == pytest.approx(1000 / 2.9846216)
    assert coach_pace.maximum == pytest.approx(1000 / 2.8778775)
    coach_roundtrip = to_garmin_dto(coach_workout)["workoutSegments"][0]["workoutSteps"][0]
    assert coach_roundtrip["targetValueOne"] == pytest.approx(2.9846216)
    assert coach_roundtrip["targetValueTwo"] == pytest.approx(2.8778775)

    cycling = from_garmin_dto({
        "workoutName": "Power", "sportType": {"sportTypeKey": "cycling"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Power",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 300,
            "targetType": {"workoutTargetTypeKey": "power.zone"},
            "targetValueOne": 200, "targetValueTwo": 250,
        }]}],
    })
    assert cycling["conversion_report"]["editable"] is True
    power = StructuredWorkout.model_validate(cycling["workout"]).steps[0].target
    assert power.type == "power"
    assert power.minimum == 200
    assert power.maximum == 250


def test_unitless_cycling_target_ranges_report_assumptions_and_round_trip():
    raw = {
        "workoutName": "Unit assumptions",
        "sportType": {"sportTypeKey": "cycling"},
        "workoutSegments": [{"segmentOrder": 1, "workoutSteps": [
            {
                "type": "ExecutableStepDTO", "stepOrder": 1, "description": "Heart rate",
                "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 300,
                "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
                "targetValueOne": 120, "targetValueTwo": 150, "targetValueUnit": None,
            },
            {
                "type": "ExecutableStepDTO", "stepOrder": 2, "description": "Power",
                "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 300,
                "targetType": {"workoutTargetTypeKey": "power.zone"},
                "targetValueOne": 180, "targetValueTwo": 220, "targetValueUnit": None,
            },
            {
                "type": "ExecutableStepDTO", "stepOrder": 3, "description": "Power zone",
                "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 300,
                "targetType": {"workoutTargetTypeKey": "power.zone"}, "zoneNumber": 4,
            },
            {
                "type": "ExecutableStepDTO", "stepOrder": 4, "description": "Speed",
                "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "distance"}, "endConditionValue": 1000,
                "targetType": {"workoutTargetTypeKey": "speed.zone"},
                "targetValueOne": 6.0, "targetValueTwo": 8.0, "targetValueUnit": None,
            },
            {
                "type": "ExecutableStepDTO", "stepOrder": 5, "description": "Cadence",
                "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 120,
                "targetType": {"workoutTargetTypeKey": "cadence"},
                "targetValueOne": 80, "targetValueTwo": 95, "targetValueUnit": None,
            },
        ]}],
    }
    converted = from_garmin_dto(raw)
    assert converted["conversion_report"]["lossless"] is True
    assert converted["conversion_report"]["editable"] is True
    assumptions = converted["conversion_report"]["assumptions"]
    assert len(assumptions) == 4
    assert any("beats per minute" in item for item in assumptions)
    assert any("watts" in item for item in assumptions)
    assert any("metres per second" in item for item in assumptions)
    assert any("rpm" in item for item in assumptions)

    workout = StructuredWorkout.model_validate(converted["workout"])
    rebuilt_steps = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"]
    assert rebuilt_steps[0]["targetValueOne"] == 120
    assert rebuilt_steps[0]["targetValueTwo"] == 150
    assert rebuilt_steps[1]["targetValueOne"] == 180
    assert rebuilt_steps[1]["targetValueTwo"] == 220
    assert rebuilt_steps[2]["zoneNumber"] == 4
    assert rebuilt_steps[3]["targetValueOne"] == pytest.approx(6.0)
    assert rebuilt_steps[3]["targetValueTwo"] == pytest.approx(8.0)
    assert rebuilt_steps[4]["targetValueOne"] == 80
    assert rebuilt_steps[4]["targetValueTwo"] == 95


def test_composite_running_workout_round_trips_steps_repeats_pace_and_metadata():
    raw = {
        "workoutId": 9001,
        "workoutName": "Composite run",
        "description": "Warm-up, repeats and cool-down",
        "author": {"userPro": True},
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "estimatedDurationInSecs": 1800,
        "estimatedDistanceInMeters": 5000,
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
            "workoutSteps": [
                {
                    "type": "ExecutableStepDTO", "stepOrder": 1, "description": "Warm up",
                    "stepType": {"stepTypeKey": "warmup"},
                    "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 600,
                    "targetType": {"workoutTargetTypeKey": "no.target"},
                },
                {
                    "type": "RepeatGroupDTO", "stepOrder": 2, "description": "Four reps",
                    "numberOfIterations": 4, "smartRepeat": False, "skipLastRestStep": True,
                    "endCondition": {"conditionTypeKey": "iterations"}, "endConditionValue": 4,
                    "workoutSteps": [
                        {
                            "type": "ExecutableStepDTO", "stepOrder": 3, "description": "Fast 400",
                            "stepType": {"stepTypeKey": "interval"},
                            "endCondition": {"conditionTypeKey": "distance"}, "endConditionValue": 400,
                            "targetType": {"workoutTargetTypeKey": "pace.zone"},
                            "targetValueOne": 3.3333333333, "targetValueTwo": 3.1746031746,
                            "targetValueUnit": None,
                        },
                        {
                            "type": "ExecutableStepDTO", "stepOrder": 4, "description": "Recovery",
                            "stepType": {"stepTypeKey": "recovery"},
                            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 120,
                            "targetType": {"workoutTargetTypeKey": "no.target"},
                        },
                    ],
                },
                {
                    "type": "ExecutableStepDTO", "stepOrder": 5, "description": "Cool down",
                    "stepType": {"stepTypeKey": "cooldown"},
                    "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 600,
                    "targetType": {"workoutTargetTypeKey": "heart.rate.zone"}, "zoneNumber": 1,
                },
            ],
        }],
    }
    converted = from_garmin_dto(raw)
    assert converted["conversion_report"]["lossless"] is True
    assert converted["conversion_report"]["editable"] is True
    assert converted["workout"]["metadata"]["garmin_original_dto"] == raw
    workout = StructuredWorkout.model_validate(converted["workout"])
    rebuilt = to_garmin_dto(workout)
    steps = rebuilt["workoutSegments"][0]["workoutSteps"]
    assert rebuilt["estimatedDurationInSecs"] == 1800
    assert rebuilt["estimatedDistanceInMeters"] == pytest.approx(5000)
    assert [step["description"] for step in steps] == ["Warm up", "Four reps", "Cool down"]
    assert steps[0]["endCondition"]["conditionTypeKey"] == "time"
    assert steps[0]["endConditionValue"] == 600
    assert steps[1]["numberOfIterations"] == 4
    assert steps[1]["skipLastRestStep"] is True
    assert steps[1]["workoutSteps"][0]["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    assert steps[1]["workoutSteps"][0]["targetValueOne"] == pytest.approx(3.3333333333)
    assert steps[1]["workoutSteps"][0]["targetValueTwo"] == pytest.approx(3.1746031746)
    assert steps[2]["stepType"]["stepTypeKey"] == "cooldown"
    assert steps[2]["zoneNumber"] == 1
    # Garmin owns the author field; the source author DTO is retained for audit
    # but is not copied into a new portable workout payload.
    assert rebuilt["author"] == {}
    assert workout.metadata["garmin_original_dto"]["workoutId"] == 9001


def test_garmin_detail_converter_maps_strength_reps_and_weight():
    result = from_garmin_dto({
        "workoutName": "Strength", "sportType": {"sportTypeKey": "strength_training"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Bench press",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "reps"}, "endConditionValue": 10,
            "targetType": {"workoutTargetTypeKey": "no.target"},
            "category": "BENCH_PRESS", "exerciseName": "BARBELL_BENCH_PRESS",
            "weightValue": 40000,
            "weightUnit": {"unitKey": "kilogram"},
        }]}],
    })
    assert result["conversion_report"]["editable"] is True
    workout = StructuredWorkout.model_validate(result["workout"])
    step = workout.steps[0]
    assert step.duration_type == "reps"
    assert step.duration_value == 10
    assert step.exercise_category == "BENCH_PRESS"
    assert step.exercise_name == "BARBELL_BENCH_PRESS"
    assert step.weight_value == 40
    assert step.weight_unit == "kilogram"

    rebuilt = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"][0]
    assert rebuilt["endCondition"]["conditionTypeKey"] == "reps"
    assert rebuilt["endConditionValue"] == 10
    assert rebuilt["category"] == "BENCH_PRESS"
    assert rebuilt["exerciseName"] == "BARBELL_BENCH_PRESS"
    assert rebuilt["weightValue"] == pytest.approx(40000)
    assert rebuilt["weightUnit"]["unitKey"] == "kilogram"
    rebuilt = to_garmin_dto(StructuredWorkout.model_validate(result["workout"]))
    rebuilt_step = rebuilt["workoutSegments"][0]["workoutSteps"][0]
    assert rebuilt_step["endCondition"]["conditionTypeKey"] == "reps"
    assert rebuilt_step["endConditionValue"] == 10
    assert rebuilt_step["category"] == "BENCH_PRESS"
    assert rebuilt_step["exerciseName"] == "BARBELL_BENCH_PRESS"
    assert rebuilt_step["weightValue"] == 40000
    assert rebuilt_step["weightUnit"]["unitKey"] == "kilogram"


def test_garmin_running_exercise_metadata_is_preserved_and_pace_unit_is_reported():
    result = from_garmin_dto({
        "workoutName": "Run metadata", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Steady run",
            "category": "RUN", "exerciseName": "RUN",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 300,
            "targetType": {"workoutTargetTypeKey": "pace.zone"},
            "targetValueOne": 2.9846216, "targetValueTwo": 2.8778775,
            "targetValueUnit": None,
        }]}],
    })
    workout = StructuredWorkout.model_validate(result["workout"])
    step = workout.steps[0]
    assert step.exercise_category == "RUN"
    assert step.exercise_name == "RUN"
    assert result["conversion_report"]["lossless"] is True
    assert len(result["conversion_report"]["assumptions"]) == 1
    rebuilt = to_garmin_dto(workout)["workoutSegments"][0]["workoutSteps"][0]
    assert rebuilt["category"] == "RUN"
    assert rebuilt["exerciseName"] == "RUN"


def test_conversion_report_documents_lossless_scope_and_omits_provider_ids():
    result = from_garmin_dto({
        "workoutName": "Identifier scope", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "stepId": 123, "childStepId": 456,
            "description": "Easy", "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 60,
            "targetType": {"workoutTargetTypeKey": "no.target"},
        }]}],
    })
    report = result["conversion_report"]
    assert report["lossless"] is True
    assert report["lossless_scope"] == (
        "portable_workout_semantics_excludes_provider_generated_step_ids"
    )
    assert result["workout"]["metadata"]["garmin_original_dto"]["workoutSegments"][0]["workoutSteps"][0]["stepId"] == 123


def test_garmin_detail_converter_flags_unknown_targets_as_not_editable():
    result = from_garmin_dto({
        "workoutName": "Unsupported target", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Step",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 60,
            "targetType": {"workoutTargetTypeKey": "unknown.vendor.target"},
        }]}],
    })
    assert result["conversion_report"]["lossless"] is False
    assert result["conversion_report"]["editable"] is False
    assert "unsupported Garmin target" in result["conversion_report"]["issues"][0]
    assert result["workout"]["metadata"]["garmin_original_dto"]["workoutName"] == "Unsupported target"



def test_update_refuses_garmin_draft_with_conversion_loss_report():
    result = from_garmin_dto({
        "workoutName": "Unsupported target", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Step",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 60,
            "targetType": {"workoutTargetTypeKey": "unknown.vendor.target"},
        }]}],
    })
    workout = StructuredWorkout.model_validate(result["workout"])
    with pytest.raises(ValueError, match="unsupported or ambiguous fields"):
        _assert_existing_features_preserved(
            result["metadata"]["garmin_original_dto"]
            if "metadata" in result else workout.metadata["garmin_original_dto"],
            to_garmin_dto(workout), workout,
        )


def test_garmin_detail_converter_maps_interval_steps_and_ignores_null_optional_fields():
    raw = {
        "workoutName": "Intervals", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Sprint",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "distance"}, "endConditionValue": 400,
            "targetType": {"workoutTargetTypeKey": "no.target"},
            "strokeType": None, "equipmentType": None, "targetValueUnit": None,
            "providerSpecificNullField": None,
        }]}],
    }
    result = from_garmin_dto(raw)
    assert result["conversion_report"]["issues"] == []
    assert result["conversion_report"]["blockers"] == []
    assert result["conversion_report"]["editable"] is True
    workout = StructuredWorkout.model_validate(result["workout"])
    assert workout.steps[0].intensity == "interval"
    assert workout.steps[0].duration_value == 400


def test_garmin_detail_converter_preserves_null_repeat_flags():
    raw = {
        "workoutName": "Nullable repeat", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "RepeatGroupDTO", "description": "Repeats",
            "numberOfIterations": 3, "smartRepeat": False,
            "skipLastRestStep": None,
            "workoutSteps": [{
                "type": "ExecutableStepDTO", "description": "Run",
                "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 60,
                "targetType": {"workoutTargetTypeKey": "no.target"},
            }],
        }]}],
    }
    result = from_garmin_dto(raw)
    workout = StructuredWorkout.model_validate(result["workout"])
    group = workout.steps[0]
    assert group.skip_last_rest_step is None
    rebuilt = to_garmin_dto(workout)
    rebuilt_group = rebuilt["workoutSegments"][0]["workoutSteps"][0]
    assert rebuilt_group["skipLastRestStep"] is None
    assert rebuilt_group["smartRepeat"] is False



def test_garmin_detail_converter_marks_generated_step_name_as_non_lossless():
    result = from_garmin_dto({
        "workoutName": "Unnamed step", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 60,
            "targetType": {"workoutTargetTypeKey": "no.target"},
            "description": None, "stepName": "",
        }]}],
    })
    assert result["workout"]["steps"][0]["name"] == "Step 1"
    assert result["conversion_report"]["lossless"] is False
    assert result["conversion_report"]["editable"] is False
    assert any("placeholder name was generated" in issue
               for issue in result["conversion_report"]["issues"])
    assert result["conversion_report"]["blockers"] == [{
        "code": "missing_description",
        "path": "workoutSegments[0].workoutSteps[0]",
        "message": "Garmin step has no description; a placeholder name was generated.",
        "blocks_editing": True,
    }]



def test_garmin_no_target_ignores_zero_default_values():
    raw = {
        "workoutName": "Neutral defaults", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Easy",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 60,
            "targetType": {"workoutTargetTypeKey": "no.target"},
            "targetValueOne": 0.0, "targetValueTwo": 0.0,
            "secondaryTargetValueOne": 0.0, "secondaryTargetValueTwo": 0.0,
        }]}],
    }
    result = from_garmin_dto(raw)
    assert result["conversion_report"]["issues"] == []
    assert result["conversion_report"]["editable"] is True


def test_garmin_no_target_with_populated_values_is_not_editable():
    raw = {
        "workoutName": "Unexpected values", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Easy",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 60,
            "targetType": {"workoutTargetTypeKey": "no.target"},
            "targetValueOne": 125.0, "targetValueTwo": 0.0,
        }]}],
    }
    result = from_garmin_dto(raw)
    assert result["conversion_report"]["lossless"] is False
    assert result["conversion_report"]["editable"] is False
    assert any("no-target descriptor contains populated primary target values" in issue
               for issue in result["conversion_report"]["issues"])



def test_garmin_empty_enum_placeholders_are_ignored_and_other_step_type_is_not_guessed():
    raw = {
        "workoutName": "Unknown step type", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Dynamic Stretches",
            "stepType": {"stepTypeId": 7, "stepTypeKey": "other"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 120,
            "targetType": {"workoutTargetTypeKey": "no.target"},
            "strokeType": {"strokeTypeId": 0, "strokeTypeKey": None, "displayOrder": 0},
            "equipmentType": {"equipmentTypeId": 0, "equipmentTypeKey": None, "displayOrder": 0},
        }]}],
    }
    result = from_garmin_dto(raw)
    step = StructuredWorkout.model_validate(result["workout"]).steps[0]
    assert step.intensity == "unknown"
    assert result["conversion_report"]["lossless"] is False
    assert not any("strokeType" in issue or "equipmentType" in issue
                   for issue in result["conversion_report"]["issues"])
    assert any("preserved as unknown, not guessed" in issue
               for issue in result["conversion_report"]["issues"])
    assert result["conversion_report"]["blockers"][0]["code"] == "unknown_step_type"
    assert result["conversion_report"]["blockers"][0]["path"] == "workoutSegments[0].workoutSteps[0]"
    assert result["conversion_report"]["blockers"][0]["blocks_editing"] is True
    with pytest.raises(ValueError, match="unsupported Garmin step type"):
        to_garmin_dto(StructuredWorkout.model_validate(result["workout"]))


def test_garmin_preferred_end_condition_unit_round_trips_unchanged():
    unit = {"unitId": 3, "unitKey": "kilometer", "factor": 1000.0}
    raw = {
        "workoutName": "Preferred unit", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Short recovery",
            "stepType": {"stepTypeKey": "recovery"},
            "endCondition": {"conditionTypeKey": "distance"}, "endConditionValue": 40,
            "preferredEndConditionUnit": unit,
            "targetType": {"workoutTargetTypeKey": "no.target"},
        }]}],
    }
    result = from_garmin_dto(raw)
    assert result["conversion_report"]["issues"] == []
    workout = StructuredWorkout.model_validate(result["workout"])
    assert workout.steps[0].preferred_end_condition_unit == unit
    rebuilt = to_garmin_dto(workout)
    assert rebuilt["workoutSegments"][0]["workoutSteps"][0]["preferredEndConditionUnit"] == unit


def test_generated_placeholder_names_cannot_be_uploaded():
    result = from_garmin_dto({
        "workoutName": "Unnamed step", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 60,
            "targetType": {"workoutTargetTypeKey": "no.target"},
            "description": None,
        }]}],
    })
    workout = StructuredWorkout.model_validate(result["workout"])
    with pytest.raises(ValueError, match="importer-generated placeholder name"):
        to_garmin_dto(workout)


def test_cadence_unit_inference_is_reported_as_assumption():
    result = from_garmin_dto({
        "workoutName": "Cadence", "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{"workoutSteps": [{
            "type": "ExecutableStepDTO", "description": "Run",
            "stepType": {"stepTypeKey": "interval"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 60,
            "targetType": {"workoutTargetTypeKey": "cadence"},
            "targetValueOne": 175, "targetValueTwo": 185, "targetValueUnit": None,
        }]}],
    })
    assert result["conversion_report"]["issues"] == []
    assert result["conversion_report"]["blockers"] == []
    assert result["conversion_report"]["lossless"] is True
    assert result["conversion_report"]["editable"] is True
    assert len(result["conversion_report"]["assumptions"]) == 1
    assert "steps_per_minute" in result["conversion_report"]["assumptions"][0]

def test_running_exercise_labels_are_allowed_but_weights_remain_strength_only():
    workout = StructuredWorkout(name="Run metadata", sport="running", steps=[
        WorkoutStep(
            name="Run", duration_type="time", duration_value=300,
            exercise_category="RUN", exercise_name="RUN",
        )
    ])
    assert workout.steps[0].exercise_category == "RUN"
    assert workout.steps[0].exercise_name == "RUN"

    with pytest.raises(ValueError, match="weight steps require sport='strength'"):
        StructuredWorkout(name="Invalid running weight", sport="running", steps=[
            WorkoutStep(
                name="Weighted run", duration_type="time", duration_value=300,
                weight_value=10, weight_unit="kilogram",
            )
        ])

@pytest.mark.parametrize(
    ("location", "field"),
    [("workout", "customWorkoutFlag"), ("segment", "customSegmentFlag")],
)
def test_unknown_populated_workout_envelope_fields_block_lossless_editing(location, field):
    dto = {
        "workoutId": 987,
        "workoutName": "Envelope audit",
        "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeKey": "running"},
            "workoutSteps": [{
                "type": "ExecutableStepDTO",
                "description": "Easy",
                "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "time"},
                "endConditionValue": 300,
            }],
        }],
    }
    if location == "workout":
        dto[field] = True
    else:
        dto["workoutSegments"][0][field] = True

    result = from_garmin_dto(dto)
    report = result["conversion_report"]
    assert report["lossless"] is False
    assert report["editable"] is False
    assert len(report["issues"]) == 1
    assert len(report["blockers"]) == 1
    assert field in report["issues"][0]


@pytest.mark.parametrize("segment_unit", [
    None,
    {"unitId": None, "unitKey": None, "factor": None},
])
def test_garmin_generated_segment_metadata_does_not_block_editing(segment_unit):
    dto = {
        "workoutName": "Segment metadata",
        "sportType": {"sportTypeKey": "running"},
        "estimatedDistanceUnit": {"unitId": None, "unitKey": None, "factor": None},
        "workoutSegments": [{
            "segmentOrder": 1,
            "avgTrainingSpeed": 0.0,
            "estimatedDistanceUnit": segment_unit,
            "workoutSteps": [{
                "type": "ExecutableStepDTO", "stepOrder": 1,
                "description": "Easy", "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 600,
                "targetType": {"workoutTargetTypeKey": "no.target"},
            }],
        }],
    }
    result = from_garmin_dto(dto)
    report = result["conversion_report"]
    assert report["lossless"] is True
    assert report["editable"] is True
    assert report["issues"] == []
    assert report["blockers"] == []


@pytest.mark.parametrize("location", ["workout", "segment"])
def test_populated_estimated_distance_unit_remains_fail_closed(location):
    dto = {
        "workoutName": "Distance unit",
        "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{
            "segmentOrder": 1,
            "workoutSteps": [{
                "type": "ExecutableStepDTO", "stepOrder": 1,
                "description": "Easy", "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 600,
                "targetType": {"workoutTargetTypeKey": "no.target"},
            }],
        }],
    }
    populated_unit = {"unitId": 1, "unitKey": "kilometer", "factor": 1000}
    if location == "workout":
        dto["estimatedDistanceUnit"] = populated_unit
    else:
        dto["workoutSegments"][0]["estimatedDistanceUnit"] = populated_unit
    report = from_garmin_dto(dto)["conversion_report"]
    assert report["lossless"] is False
    assert report["editable"] is False
    assert any("estimatedDistanceUnit" in issue for issue in report["issues"])


@pytest.mark.parametrize(
    ("field", "field_value"),
    [
        ("author", {"profileImage": None, "userPro": True, "vivokidUser": False}),
        ("atpPlanId", 1690365209),
        ("avgTrainingSpeed", 0.0),
        ("estimatedDistanceUnit", {"unitId": None, "unitKey": None, "factor": None}),
        ("workoutThumbnailUrl", "https://connect.garmin.com/chart-service/workout/preview"),
        ("shared", False),
    ],
)
def test_garmin_generated_workout_envelope_metadata_does_not_block_editing(field, field_value):
    dto = {
        "workoutId": 988,
        "workoutName": "Envelope metadata",
        "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeKey": "running"},
            "workoutSteps": [{
                "type": "ExecutableStepDTO",
                "description": "Easy",
                "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "time"},
                "endConditionValue": 300,
            }],
        }],
        field: field_value,
    }

    result = from_garmin_dto(dto)
    report = result["conversion_report"]
    assert report["lossless"] is True
    assert report["editable"] is True
    assert report["issues"] == []
    assert report["blockers"] == []
    assert result["workout"]["metadata"]["garmin_original_dto"] == dto

