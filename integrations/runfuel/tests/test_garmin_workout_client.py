from copy import deepcopy
from types import SimpleNamespace

import pytest

from runfuel.models.workout import StructuredWorkout, WorkoutStep
from runfuel.providers.garmin.workout_adapter import (
    GarminWorkoutClient, from_garmin_dto, to_garmin_dto, workout_readback_matches,
)


class FakeResponse:
    status_code = 200


class FakeGarmin:
    def __init__(self, calendar_reads=None):
        self.uploaded = None
        self.deleted = []
        self.calendar_reads = list(calendar_reads or [])
        self.posts = []
        self.client = SimpleNamespace(post=self.post)

    def upload_workout(self, payload):
        self.uploaded = deepcopy(payload)
        self.saved_workout = deepcopy(payload)
        return {"workoutId": 12345, "workoutName": payload["workoutName"]}

    def get_workout_by_id(self, workout_id):
        saved = deepcopy(getattr(self, "saved_workout", None))
        if not saved:
            saved = {
                "workoutId": workout_id,
                "workoutName": "Existing workout",
                "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
                "workoutSegments": [{
                    "segmentOrder": 1,
                    "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
                    "workoutSteps": [{
                        "type": "ExecutableStepDTO", "stepOrder": 1,
                        "description": "Existing easy step",
                        "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
                        "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
                        "endConditionValue": 60,
                        "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
                    }],
                }],
            }
        saved["workoutId"] = workout_id
        return saved

    def update_workout(self, workout_id, payload):
        self.saved_workout = deepcopy(payload)
        return {"workoutId": workout_id, "workoutName": payload["workoutName"]}

    def get_workouts(self, start=0, limit=100, **kwargs):
        return [{"workoutId": 12345, "workoutName": "Easy Run"}]

    def get_devices(self):
        return [{"deviceId": 999, "displayName": "Test watch"}]

    def push_workout_to_device(self, workout_id=None, device_id=None):
        return {"workoutId": workout_id, "deviceId": device_id, "status": "accepted"}

    def get_scheduled_workouts_by_period(self, start, end):
        if not self.calendar_reads:
            raise AssertionError("No calendar fixture remains.")
        return self.calendar_reads.pop(0)

    def schedule_workout(self, workout_id, date_str):
        self.posts.append((workout_id, date_str))
        return {"workoutId": workout_id, "date": date_str}

    def post(self, *args, **kwargs):
        self.posts.append((args, kwargs))
        return FakeResponse()


def test_get_workouts_passes_verified_sorting_options():
    class SortedGarmin(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.options = None

        def get_workouts(self, start=0, limit=100, **kwargs):
            self.options = (start, limit, kwargs)
            return []

    garmin = SortedGarmin()
    GarminWorkoutClient(garmin).get_workouts(
        start=200, limit=50, order_by="created_date",
        order_seq="asc", include_atp=False,
    )
    assert garmin.options == (200, 50, {
        "order_by": "CREATED_DATE", "order_seq": "ASC", "include_atp": False,
    })


@pytest.mark.parametrize("kwargs", [
    {"order_by": "RANDOM"},
    {"order_seq": "SIDEWAYS"},
    {"include_atp": "false"},
])
def test_get_workouts_rejects_invalid_sorting_options(kwargs):
    with pytest.raises(ValueError):
        GarminWorkoutClient(FakeGarmin()).get_workouts(**kwargs)


def test_get_workout_count_returns_provider_counts():
    class CountGarmin(FakeGarmin):
        def get_workout_count(self, include_atp=False):
            self.include_atp = include_atp
            return {"totalCount": 123, "runningCount": 80}

    garmin = CountGarmin()
    result = GarminWorkoutClient(garmin).get_workout_count(include_atp=True)
    assert result["totalCount"] == 123
    assert garmin.include_atp is True


def test_get_workouts_uses_requested_pagination():
    class PagedGarmin(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.page_args = None

        def get_workouts(self, start=0, limit=100, **kwargs):
            self.page_args = (start, limit)
            return [{"workoutId": start + 1, "workoutName": "Page item"}]

    garmin = PagedGarmin()
    result = GarminWorkoutClient(garmin).get_workouts(start=100, limit=25)
    assert garmin.page_args == (100, 25)
    assert result[0]["workoutId"] == 101


@pytest.mark.parametrize("start,limit", [(-1, 10), (0, 0), (100001, 10), (0, 101), (True, 10)])
def test_get_workouts_rejects_invalid_pagination(start, limit):
    with pytest.raises(ValueError, match="Workout pagination"):
        GarminWorkoutClient(FakeGarmin()).get_workouts(start=start, limit=limit)


@pytest.mark.parametrize(
    ("step_type", "description", "expected_error"),
    [
        ("interval", None, "placeholder name"),
        ("other", "Unmapped step", "unsupported Garmin step type"),
    ],
)
def test_uneditable_garmin_steps_never_reach_upload_provider(step_type, description, expected_error):
    raw = {
        "workoutName": "Unsafe source",
        "sportType": {"sportTypeKey": "running"},
        "workoutSegments": [{
            "workoutSteps": [{
                "type": "ExecutableStepDTO",
                "description": description,
                "stepType": {"stepTypeKey": step_type},
                "endCondition": {"conditionTypeKey": "time"},
                "endConditionValue": 60,
                "targetType": {"workoutTargetTypeKey": "no.target"},
            }],
        }],
    }
    converted = from_garmin_dto(raw)
    workout = StructuredWorkout.model_validate(converted["workout"])
    garmin = FakeGarmin()
    with pytest.raises(ValueError, match=expected_error):
        GarminWorkoutClient(garmin).upload(workout)
    assert garmin.uploaded is None


def test_upload_calls_garmin_and_verifies_saved_workout():
    class LargeEchoGarmin(FakeGarmin):
        def upload_workout(self, payload):
            response = super().upload_workout(payload)
            response["echoedWorkout"] = {"providerPayload": "x" * 10000}
            return response

        def get_workout_by_id(self, workout_id):
            saved = super().get_workout_by_id(workout_id)
            saved["providerEcho"] = {"nestedPayload": "x" * 10000}
            return saved

    garmin = LargeEchoGarmin()
    workout = StructuredWorkout(name="Easy Run", sport="running", steps=[
        WorkoutStep(name="Easy", duration_type="time", duration_value=1800)
    ])
    result = GarminWorkoutClient(garmin).upload(workout)
    assert result["uploaded"] is True
    assert result["verified_in_connect"] is True
    assert result["workout_id"] == 12345
    assert result["saved_workout"]["workoutName"] == "Easy Run"
    assert "workoutSegments" not in result["saved_workout"]
    assert result["provider_response"] == {"workoutId": 12345}
    assert len(str(result)) < 1000
    assert garmin.uploaded["workoutName"] == "Easy Run"

def test_upload_reports_accepted_unverified_when_readback_fails():
    class Unavailable(Exception):
        status_code = 503

    class BrokenReadback(FakeGarmin):
        def get_workout_by_id(self, workout_id):
            raise Unavailable("Garmin read unavailable after accepted upload")

    workout = StructuredWorkout(name="Temporary", sport="running", steps=[
        WorkoutStep(name="Easy", duration_type="time", duration_value=600)
    ])
    result = GarminWorkoutClient(BrokenReadback()).upload(workout)
    assert result["uploaded"] is True
    assert result["verified_in_connect"] is False
    assert result["status"] == "accepted_unverified"
    assert result["workout_id"] == 12345
    assert result["verification_error"] == "Unavailable"




def test_delete_verifies_explicit_not_found_after_delete():
    class NotFound(Exception):
        status_code = 404

    class DeletedGarmin(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.exists = True

        def get_workouts(self, start=0, limit=100, **kwargs):
            return ([{"workoutId": 12345, "workoutName": "Temporary"}]
                    if self.exists else [])

        def get_workout_by_id(self, workout_id):
            if not self.exists:
                raise NotFound("workout no longer exists")
            return {"workoutId": workout_id, "workoutName": "Temporary"}

        def delete_workout(self, workout_id):
            assert workout_id == 12345
            self.exists = False

    garmin = DeletedGarmin()
    result = GarminWorkoutClient(garmin).delete_workout(12345)
    assert result["deleted"] is True
    assert result["verified_deleted"] is True
    assert result["workout_id"] == 12345


def test_delete_does_not_treat_transient_read_error_as_deleted():
    class Unavailable(Exception):
        status_code = 503

    class BrokenVerification(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.exists = True

        def get_workouts(self, start=0, limit=100, **kwargs):
            return [{"workoutId": 12345, "workoutName": "Temporary"}]

        def get_workout_by_id(self, workout_id):
            if not self.exists:
                raise Unavailable("provider unavailable")
            return {"workoutId": workout_id, "workoutName": "Temporary"}

        def delete_workout(self, workout_id):
            self.exists = False

    result = GarminWorkoutClient(BrokenVerification()).delete_workout(12345)
    assert result["deleted"] is True
    assert result["verified_deleted"] is False


def test_schedule_checks_calendar_before_and_after_post():
    empty = []
    scheduled = [
        {
            "scheduledWorkoutId": 777, "workoutId": 12345, "date": "2026-11-10",
            "workout": {"workoutName": "Easy Run", "providerEcho": "x" * 10000},
        }
    ]
    garmin = FakeGarmin([empty, scheduled])
    result = GarminWorkoutClient(garmin).schedule(12345, "2026-11-10")
    assert result["verified"] is True
    assert result["already_scheduled"] is False
    assert result["schedule_entry"]["scheduledWorkoutId"] == 777
    assert "workout" not in result["schedule_entry"]
    assert len(str(result)) < 500
    assert garmin.posts == [(12345, "2026-11-10")]

def test_schedule_reports_accepted_unverified_when_calendar_readback_fails():
    class BrokenAfterPost(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.read_count = 0

        def get_scheduled_workouts_by_period(self, start, end):
            self.read_count += 1
            if self.read_count == 1:
                return []
            raise RuntimeError("calendar unavailable after POST")

    garmin = BrokenAfterPost()
    result = GarminWorkoutClient(garmin).schedule(12345, "2026-11-10")
    assert result["scheduled"] is True
    assert result["verified"] is False
    assert result["status"] == "accepted_unverified"
    assert result["verification_error"] == "RuntimeError"
    assert garmin.posts == [(12345, "2026-11-10")]




def test_schedule_does_not_duplicate_existing_calendar_entry():
    existing = [
        {"scheduledWorkoutId": 777, "workoutId": 12345, "date": "2026-11-10"}
    ]
    garmin = FakeGarmin([existing])
    result = GarminWorkoutClient(garmin).schedule(12345, "2026-11-10")
    assert result["already_scheduled"] is True
    assert garmin.posts == []


def test_schedule_fails_closed_when_calendar_precheck_fails():
    class BrokenCalendar(FakeGarmin):
        def get_scheduled_workouts_by_period(self, start, end):
            return None
    garmin = BrokenCalendar()
    with pytest.raises(RuntimeError, match="unexpected response"):
        GarminWorkoutClient(garmin).schedule(12345, "2026-11-10")
    assert garmin.posts == []

def test_update_replaces_existing_workout_and_verifies_readback():
    garmin = FakeGarmin()
    workout = StructuredWorkout(name="Tempo Run Updated", sport="running", steps=[
        WorkoutStep(name="Tempo", intensity="tempo", duration_type="time", duration_value=1200)
    ])
    result = GarminWorkoutClient(garmin).update_workout(12345, workout)
    assert result["updated"] is True
    assert result["verified_in_connect"] is True
    assert result["workout_id"] == 12345
    assert result["saved_workout"]["workoutName"] == "Tempo Run Updated"
    assert "workoutSegments" not in result["saved_workout"]

def test_update_reports_accepted_unverified_when_readback_fails():
    class Unavailable(Exception):
        status_code = 503

    class BrokenReadback(FakeGarmin):
        def get_workout_by_id(self, workout_id):
            if getattr(self, "updated", False):
                raise Unavailable("Garmin read unavailable after accepted update")
            self.updated = True
            return super().get_workout_by_id(workout_id)

    workout = StructuredWorkout(name="Updated", sport="running", steps=[
        WorkoutStep(name="Easy", duration_type="time", duration_value=600)
    ])
    result = GarminWorkoutClient(BrokenReadback()).update_workout(12345, workout)
    assert result["updated"] is True
    assert result["verified_in_connect"] is False
    assert result["status"] == "accepted_unverified"
    assert result["verification_error"] == "Unavailable"



def test_device_push_is_reported_separately_from_physical_sync():
    garmin = FakeGarmin()
    result = GarminWorkoutClient(garmin).push_workout_to_device(12345, 999)
    assert result["push_requested"] is True
    assert result["device_sync_confirmed"] is False
    assert result["status"] == "accepted_unverified"
    assert result["device_id"] == 999

def test_device_push_rejects_invalid_identifiers():
    with pytest.raises(ValueError, match="positive integer"):
        GarminWorkoutClient(FakeGarmin()).push_workout_to_device(0, 999)
    with pytest.raises(ValueError, match="positive integer"):
        GarminWorkoutClient(FakeGarmin()).push_workout_to_device(12345, -1)



def test_get_all_workouts_overlaps_pages_deduplicates_and_matches_count():
    class BoundaryGarmin(FakeGarmin):
        def get_workout_count(self, include_atp=False):
            return {"totalCount": 4}
        def get_workouts(self, start=0, limit=100, **kwargs):
            rows = [
                {"workoutId": 1, "createdDate": "2023-01-01"},
                {"workoutId": 2, "createdDate": "2023-01-01"},
                {"workoutId": 3, "createdDate": "2023-01-02"},
                {"workoutId": 4, "createdDate": "2023-01-03"},
            ]
            return rows[start:start + limit]

    result = GarminWorkoutClient(BoundaryGarmin()).get_all_workouts(
        limit=3, overlap=1, include_atp=True,
    )
    assert result["total_count"] == 4
    assert result["unique_count"] == 4
    assert result["duplicate_ids"] == ["3"]
    assert [row["workoutId"] for row in result["workouts"]] == [1, 2, 3, 4]
    assert result["page_calls"] >= 4
    assert result["stable_snapshot"] is True


def test_get_all_workouts_requires_two_matching_complete_sweeps():
    class ShiftingGarmin(FakeGarmin):
        def __init__(self):
            self.calls = 0
        def get_workout_count(self, include_atp=False):
            return {"totalCount": 4}
        def get_workouts(self, start=0, limit=100, **kwargs):
            sweep = self.calls // 2
            self.calls += 1
            rows = (
                [
                    {"workoutId": 1}, {"workoutId": 2},
                    {"workoutId": 4}, {"workoutId": 5},
                ] if sweep == 0 else [
                    {"workoutId": 1}, {"workoutId": 2},
                    {"workoutId": 3}, {"workoutId": 4},
                ]
            )
            return rows[start:start + limit]

    garmin = ShiftingGarmin()
    result = GarminWorkoutClient(garmin).get_all_workouts(limit=3, overlap=1, max_passes=3)
    assert result["stable_snapshot"] is True
    assert result["unique_count"] == 4
    assert {row["workoutId"] for row in result["workouts"]} == {1, 2, 3, 4}
    assert result["passes"] == 3


def test_get_all_workouts_fails_when_complete_sweeps_never_stabilise():
    class NeverStableGarmin(FakeGarmin):
        def __init__(self):
            self.calls = 0
        def get_workout_count(self, include_atp=False):
            return {"totalCount": 4}
        def get_workouts(self, start=0, limit=100, **kwargs):
            sweep = self.calls // 2
            self.calls += 1
            rows = (
                [{"workoutId": 1}, {"workoutId": 2}, {"workoutId": 3}, {"workoutId": 4}]
                if sweep % 2 == 0 else
                [{"workoutId": 1}, {"workoutId": 2}, {"workoutId": 3}, {"workoutId": 5}]
            )
            return rows[start:start + limit]

    with pytest.raises(RuntimeError, match="did not stabilise"):
        GarminWorkoutClient(NeverStableGarmin()).get_all_workouts(
            limit=3, overlap=1, max_passes=3,
        )


def test_get_all_workouts_fails_closed_when_count_cannot_be_reconciled():
    class IncompleteGarmin(FakeGarmin):
        def get_workout_count(self, include_atp=False):
            return {"totalCount": 4}
        def get_workouts(self, start=0, limit=100, **kwargs):
            return [{"workoutId": 1}, {"workoutId": 2}, {"workoutId": 3}]

    with pytest.raises(RuntimeError, match="remained incomplete"):
        GarminWorkoutClient(IncompleteGarmin()).get_all_workouts(
            limit=3, overlap=1, max_passes=2,
        )


@pytest.mark.parametrize("workout_id", [0, -1, True])
def test_workout_detail_rejects_non_positive_or_boolean_identifiers(workout_id):
    garmin = FakeGarmin()
    with pytest.raises(ValueError, match="positive integer"):
        GarminWorkoutClient(garmin).get_workout(workout_id)


def test_schedule_rejects_non_positive_workout_id_before_calendar_read():
    garmin = FakeGarmin()
    with pytest.raises(ValueError, match="positive integer"):
        GarminWorkoutClient(garmin).schedule(0, "2026-12-10")
    assert garmin.posts == []



def test_unschedule_verifies_removal_by_calendar_date_and_schedule_id(monkeypatch):
    class UnscheduleGarmin(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.deleted_ids = []
            self.calendar_reads = [
                [{"scheduledWorkoutId": 777, "workoutId": 12345, "date": "2026-12-20"}],
                [{"scheduledWorkoutId": 777, "workoutId": 12345, "date": "2026-12-20"}],
                [],
            ]
        def get_scheduled_workout_by_id(self, scheduled_workout_id):
            return {"scheduledWorkoutId": scheduled_workout_id, "date": "2026-12-20"}
        def unschedule_workout(self, scheduled_workout_id):
            self.deleted_ids.append(scheduled_workout_id)

    monkeypatch.setattr("time.sleep", lambda _: None)
    garmin = UnscheduleGarmin()
    result = GarminWorkoutClient(garmin).unschedule_workout(777)
    assert garmin.deleted_ids == [777]
    assert result["verified_removed"] is True
    assert result["status"] == "verified"
    assert result["verification_attempts"] == 3
    assert result["verification_date"] == "2026-12-20"


def test_unschedule_refuses_to_delete_when_preflight_has_no_verifiable_date():
    class MissingDate(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.deleted_ids = []

        def get_scheduled_workout_by_id(self, scheduled_workout_id):
            return {"scheduledWorkoutId": scheduled_workout_id}

        def unschedule_workout(self, scheduled_workout_id):
            self.deleted_ids.append(scheduled_workout_id)

    garmin = MissingDate()
    with pytest.raises(RuntimeError, match="no calendar date"):
        GarminWorkoutClient(garmin).unschedule_workout(777)
    assert garmin.deleted_ids == []


def test_unschedule_does_not_verify_when_calendar_entry_still_exists(monkeypatch):
    class StillScheduledGarmin(FakeGarmin):
        def __init__(self):
            super().__init__([[{"scheduledWorkoutId": 777, "workoutId": 12345, "date": "2026-12-20"}]] * 3)
        def get_scheduled_workout_by_id(self, scheduled_workout_id):
            return {"scheduledWorkoutId": scheduled_workout_id, "date": "2026-12-20"}
        def unschedule_workout(self, scheduled_workout_id):
            pass

    monkeypatch.setattr("time.sleep", lambda _: None)
    result = GarminWorkoutClient(StillScheduledGarmin()).unschedule_workout(777)
    assert result["verified_removed"] is False
    assert result["status"] == "accepted_unverified"
    assert result["verification_attempts"] == 3



@pytest.mark.parametrize("location", ["workout", "segment", "step"])
def test_update_fails_closed_for_unknown_populated_fields_even_with_fresh_replacement(location):
    garmin = FakeGarmin()
    garmin.saved_workout = {
        "workoutId": 12345,
        "workoutName": "Existing workout",
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
            "workoutSteps": [{
                "type": "ExecutableStepDTO", "stepOrder": 1,
                "description": "Existing step",
                "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
                "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
                "endConditionValue": 60,
                "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
            }],
        }],
    }
    if location == "workout":
        garmin.saved_workout["customWorkoutFlag"] = True
    elif location == "segment":
        garmin.saved_workout["workoutSegments"][0]["customSegmentFlag"] = True
    else:
        garmin.saved_workout["workoutSegments"][0]["workoutSteps"][0]["customStepFlag"] = True

    replacement = StructuredWorkout(name="Replacement", sport="running", steps=[
        WorkoutStep(name="New step", duration_type="time", duration_value=60)
    ])
    with pytest.raises(ValueError, match="unsupported Garmin"):
        GarminWorkoutClient(garmin).update_workout(12345, replacement)
    assert garmin.saved_workout["workoutName"] == "Existing workout"


def test_update_fails_closed_if_it_would_drop_an_existing_target():
    garmin = FakeGarmin()
    garmin.saved_workout = {
        "workoutId": 12345,
        "workoutName": "Targeted Run",
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
            "workoutSteps": [{
                "type": "ExecutableStepDTO",
                "stepOrder": 1,
                "description": "Existing targeted step",
                "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
                "targetType": {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone"},
                "zoneNumber": 2,
                "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
                "endConditionValue": 900,
            }],
        }],
    }
    workout = StructuredWorkout(name="Targeted Run", sport="running", steps=[
        WorkoutStep(name="Easy", duration_type="time", duration_value=900)
    ])
    with pytest.raises(ValueError, match="discard the existing Garmin target"):
        GarminWorkoutClient(garmin).update_workout(12345, workout)
    assert garmin.uploaded is None


def test_update_fails_closed_if_it_would_change_repeat_group_controls():
    garmin = FakeGarmin()
    garmin.saved_workout = {
        "workoutId": 12345,
        "workoutName": "Intervals",
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
            "workoutSteps": [{
                "type": "RepeatGroupDTO",
                "stepOrder": 1,
                "description": "Six repetitions",
                "numberOfIterations": 6,
                "smartRepeat": False,
                "skipLastRestStep": True,
                "endCondition": {"conditionTypeKey": "iterations"},
                "endConditionValue": 6,
                "workoutSteps": [
                    {"type": "ExecutableStepDTO", "stepOrder": 2,
                     "description": "Fast", "stepType": {"stepTypeKey": "interval"},
                     "endCondition": {"conditionTypeKey": "distance"}, "endConditionValue": 400,
                     "targetType": {"workoutTargetTypeKey": "no.target"}},
                    {"type": "ExecutableStepDTO", "stepOrder": 3,
                     "description": "Recovery", "stepType": {"stepTypeKey": "recovery"},
                     "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 120,
                     "targetType": {"workoutTargetTypeKey": "no.target"}},
                ],
            }],
        }],
    }
    workout = StructuredWorkout(name="Intervals", sport="running", steps=[
        WorkoutStep(name="Repeat", duration_type="repetitions", repetitions=6, steps=[
            WorkoutStep(name="Run", intensity="interval", duration_type="distance", duration_value=400),
            WorkoutStep(name="Recover", intensity="recovery", duration_type="distance", duration_value=200),
        ])
    ])
    with pytest.raises(ValueError, match="skipLastRestStep"):
        GarminWorkoutClient(garmin).update_workout(12345, workout)
    assert garmin.uploaded is None



def test_update_reports_accepted_unverified_when_readback_mismatches():
    class MismatchedReadback(FakeGarmin):
        def update_workout(self, workout_id, payload):
            response = super().update_workout(workout_id, payload)
            # Simulate Garmin accepting the update but persisting a different
            # workout definition. The adapter must not report verified success.
            self.saved_workout["workoutSegments"][0]["workoutSteps"][0][
                "description"
            ] = "Provider altered step"
            return response

    workout = StructuredWorkout(
        name="Updated easy run",
        sport="running",
        steps=[
            WorkoutStep(
                name="Easy run",
                intensity="easy",
                duration_type="time",
                duration_value=600,
            )
        ],
    )
    result = GarminWorkoutClient(MismatchedReadback()).update_workout(
        12345, workout
    )

    assert result["updated"] is True
    assert result["verified_in_connect"] is False
    assert result["status"] == "accepted_unverified"
    assert result["verification_error"] == "readback_mismatch"
    assert result["saved_workout"]["workoutName"] == "Updated easy run"
    assert "workoutSegments" not in result["saved_workout"]
    assert result["saved_workout"]["total_step_count"] == 1
    assert "workoutSegments" not in result["previous_workout"]

def test_get_calendar_normalizes_singleton_object_and_empty_response():
    class SingletonCalendar(FakeGarmin):
        def __init__(self, response):
            super().__init__()
            self.response = response

        def get_scheduled_workouts_by_period(self, start, end):
            return self.response

    entry = {"scheduledWorkoutId": 456, "date": "2026-12-04"}
    assert GarminWorkoutClient(SingletonCalendar(entry)).get_calendar(
        "2026-12-04", "2026-12-04",
    ) == [entry]
    with pytest.raises(RuntimeError, match="unexpected response"):
        GarminWorkoutClient(SingletonCalendar(None)).get_calendar(
            "2026-12-04", "2026-12-04",
        )
    assert GarminWorkoutClient(SingletonCalendar({})).get_calendar(
        "2026-12-04", "2026-12-04",
    ) == []


def test_schedule_handles_singleton_object_response_without_duplicate_post():
    class SingletonCalendar(FakeGarmin):
        def get_scheduled_workouts_by_period(self, start, end):
            return {
                "scheduledWorkoutId": 778,
                "date": "2026-12-10",
                "workout": {"workoutId": 12345},
            }

    garmin = SingletonCalendar()
    result = GarminWorkoutClient(garmin).schedule(12345, "2026-12-10")
    assert result["already_scheduled"] is True
    assert result["verified"] is True
    assert result["schedule_entry"]["scheduledWorkoutId"] == 778
    assert garmin.posts == []


def test_get_calendar_compact_returns_summary_without_nested_workout_payload():
    class LargeCalendar(FakeGarmin):
        def get_scheduled_workouts_by_period(self, start, end):
            return [{
                "workoutScheduleId": 9876,
                "workoutId": 12345,
                "date": "2026-12-15",
                "workout": {
                    "workoutName": "Tuesday Spin",
                    "sportType": {"sportTypeKey": "cycling"},
                    "estimatedDistanceInMeters": 18000,
                    "estimatedDurationInSecs": 2100,
                    "providerEcho": {"large": "x" * 10000},
                },
                "largeProviderMetadata": "y" * 10000,
            }]

    result = GarminWorkoutClient(LargeCalendar()).get_calendar(
        "2026-12-15", "2026-12-15", compact=True,
    )
    assert result == [{
        "workoutScheduleId": 9876,
        "workoutId": 12345,
        "date": "2026-12-15",
        "workoutName": "Tuesday Spin",
        "sport": "cycling",
        "estimatedDistanceInMeters": 18000,
        "estimatedDurationInSecs": 2100,
    }]
    assert len(str(result)) < 500


def test_get_calendar_full_mode_remains_backward_compatible():
    entry = {
        "workoutScheduleId": 9876,
        "workoutId": 12345,
        "date": "2026-12-15",
        "workout": {"workoutName": "Tuesday Spin", "providerEcho": "x" * 1000},
    }
    assert GarminWorkoutClient(FakeGarmin([entry])).get_calendar(
        "2026-12-15", "2026-12-15",
    ) == [entry]


def test_schedule_receipt_normalizes_workout_schedule_id_alias():
    class ScheduleIdCalendar(FakeGarmin):
        def get_scheduled_workouts_by_period(self, start, end):
            return [{
                "workoutScheduleId": 9876,
                "workoutId": 12345,
                "date": "2026-12-15",
                "createdDate": "2026-12-14",
                "workout": {"workoutName": "Tuesday Spin"},
                "largeProviderMetadata": "x" * 10000,
            }]

    result = GarminWorkoutClient(ScheduleIdCalendar()).schedule(12345, "2026-12-15")
    assert result["verified"] is True
    assert result["schedule_entry"]["workoutScheduleId"] == 9876
    assert result["schedule_entry"]["workoutId"] == 12345
    assert "largeProviderMetadata" not in result["schedule_entry"]


def test_get_calendar_rejects_malformed_single_entry_container():
    class MalformedCalendar(FakeGarmin):
        def get_scheduled_workouts_by_period(self, start, end):
            return "not-a-calendar"

    with pytest.raises(RuntimeError, match="unexpected response"):
        GarminWorkoutClient(MalformedCalendar()).get_calendar(
            "2026-12-04", "2026-12-04",
        )


def test_schedule_detects_nested_workout_id_and_prevents_duplicate_post():
    class NestedCalendarGarmin(FakeGarmin):
        def get_scheduled_workouts_by_period(self, start, end):
            return [{
                "scheduledWorkoutId": 778,
                "date": "2026-12-10",
                "workout": {"workoutId": 12345},
            }]

    garmin = NestedCalendarGarmin()
    result = GarminWorkoutClient(garmin).schedule(12345, "2026-12-10")
    assert result["already_scheduled"] is True
    assert result["verified"] is True
    assert result["schedule_entry"]["scheduledWorkoutId"] == 778
    assert garmin.posts == []


def test_unschedule_refuses_mismatched_provider_schedule_id():
    class MismatchedSchedule(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.deleted_ids = []

        def get_scheduled_workout_by_id(self, scheduled_workout_id):
            return {"scheduledWorkoutId": 999, "date": "2026-12-20"}

        def unschedule_workout(self, scheduled_workout_id):
            self.deleted_ids.append(scheduled_workout_id)

    garmin = MismatchedSchedule()
    with pytest.raises(RuntimeError, match="did not confirm the requested ID"):
        GarminWorkoutClient(garmin).unschedule_workout(777)
    assert garmin.deleted_ids == []


@pytest.mark.parametrize("bad_date", ["2026-2-20", "not-a-date", "2026-02-30"])
def test_unschedule_refuses_invalid_preflight_date_without_provider_delete(bad_date):
    class InvalidScheduleDate(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.deleted_ids = []

        def get_scheduled_workout_by_id(self, scheduled_workout_id):
            return {"scheduledWorkoutId": scheduled_workout_id, "date": bad_date}

        def unschedule_workout(self, scheduled_workout_id):
            self.deleted_ids.append(scheduled_workout_id)

    garmin = InvalidScheduleDate()
    with pytest.raises(RuntimeError, match="invalid calendar date"):
        GarminWorkoutClient(garmin).unschedule_workout(777)
    assert garmin.deleted_ids == []


def test_get_calendar_accepts_exactly_93_inclusive_dates():
    class CalendarGarmin(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.requested_range = None

        def get_scheduled_workouts_by_period(self, start, end):
            self.requested_range = (start, end)
            return []

    garmin = CalendarGarmin()
    result = GarminWorkoutClient(garmin).get_calendar("2026-12-01", "2027-03-03")
    assert result == []
    assert garmin.requested_range == ("2026-12-01", "2027-03-03")


def test_get_calendar_rejects_94_inclusive_dates_before_provider_read():
    class CalendarGarmin(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.reads = []

        def get_scheduled_workouts_by_period(self, start, end):
            self.reads.append((start, end))
            return []

    garmin = CalendarGarmin()
    with pytest.raises(ValueError, match="no longer than 93 days"):
        GarminWorkoutClient(garmin).get_calendar("2026-12-01", "2027-03-04")
    assert garmin.reads == []


@pytest.mark.parametrize("start,end", [
    ("2026-2-01", "2026-02-10"),
    ("2026-02-30", "2026-03-01"),
    ("2026-12-10", "2026-12-01"),
    (None, "2026-12-10"),
])
def test_get_calendar_rejects_invalid_dates_before_provider_read(start, end):
    class CalendarGarmin(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.reads = []

        def get_scheduled_workouts_by_period(self, start, end):
            self.reads.append((start, end))
            return []

    garmin = CalendarGarmin()
    with pytest.raises(ValueError, match="Calendar"):
        GarminWorkoutClient(garmin).get_calendar(start, end)
    assert garmin.reads == []



def test_garmin_step_identifiers_are_metadata_not_portable_workout_content():
    original = {
        "workoutId": 12345,
        "workoutName": "Identifier round trip",
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
            "workoutSteps": [{
                "type": "ExecutableStepDTO",
                "stepOrder": 1,
                "stepId": 111,
                "childStepId": 222,
                "description": "Easy run",
                "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
                "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
                "endConditionValue": 240,
                "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
            }],
        }],
    }
    converted = from_garmin_dto(original)
    workout = StructuredWorkout.model_validate(converted["workout"])
    replacement = to_garmin_dto(workout)
    replacement_step = replacement["workoutSegments"][0]["workoutSteps"][0]

    assert converted["conversion_report"]["lossless"] is True
    assert converted["conversion_report"]["editable"] is True
    assert workout.metadata["garmin_original_dto"] == original
    assert "stepId" not in replacement_step
    assert "childStepId" not in replacement_step

    # Garmin is free to assign fresh provider IDs on update; those IDs do not
    # participate in semantic read-back verification.
    readback = deepcopy(replacement)
    readback_step = readback["workoutSegments"][0]["workoutSteps"][0]
    readback_step["stepId"] = 987
    readback_step["childStepId"] = 654
    assert workout_readback_matches(replacement, readback)


def test_simple_workout_edit_preserves_neutral_provider_metadata():
    from copy import deepcopy
    from runfuel.providers.garmin.workout_adapter import from_garmin_dto
    from runfuel.models.workout import StructuredWorkout

    original = {
        "workoutId": 700, "workoutName": "Easy run", "description": "Easy",
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "subSportType": "GENERIC", "estimateType": "TIME_ESTIMATED",
        "isWheelchair": False, "avgTrainingSpeed": 3.0,
        "estimatedDistanceUnit": {"unitKey": None},
        "workoutSegments": [{
            "segmentOrder": 1,
            "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
            "subSportType": "GENERIC",
            "workoutSteps": [{
                "type": "ExecutableStepDTO", "stepId": 1, "stepOrder": 1,
                "stepType": {"stepTypeId": 3, "stepTypeKey": "interval"},
                "description": "Easy run",
                "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
                "endConditionValue": 1800,
                "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
                "subSportType": "GENERIC",
            }],
        }],
    }
    imported = from_garmin_dto(original)
    assert imported["conversion_report"]["lossless"] is True
    assert imported["conversion_report"]["editable"] is True
    workout = StructuredWorkout.model_validate(imported["workout"])

    class Garmin:
        def __init__(self):
            self.saved = deepcopy(original)
        def get_workout_by_id(self, workout_id):
            return deepcopy(self.saved)
        def update_workout(self, workout_id, payload):
            self.saved = deepcopy(payload)
            return {"workoutId": workout_id}

    raw = Garmin()
    result = GarminWorkoutClient(raw).update_workout(700, workout)
    assert result["verified_in_connect"] is True
    assert raw.saved["subSportType"] == "GENERIC"
    assert raw.saved["estimateType"] == "TIME_ESTIMATED"
    assert raw.saved["isWheelchair"] is False
    assert raw.saved["workoutSegments"][0]["subSportType"] == "GENERIC"
    assert raw.saved["workoutSegments"][0]["workoutSteps"][0]["subSportType"] == "GENERIC"


def test_unknown_estimate_type_remains_non_editable():
    from runfuel.providers.garmin.workout_adapter import from_garmin_dto
    dto = {
        "workoutName": "Easy", "sportType": {"sportTypeKey": "running"},
        "estimateType": "UNKNOWN_PROVIDER_MODE",
        "workoutSegments": [{"sportType": {"sportTypeKey": "running"},
                             "workoutSteps": [{
                                 "type": "ExecutableStepDTO", "description": "Easy",
                                 "stepType": {"stepTypeKey": "interval"},
                                 "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 600,
                                 "targetType": {"workoutTargetTypeKey": "no.target"},
                             }]}],
    }
    result = from_garmin_dto(dto)
    assert result["conversion_report"]["editable"] is False
    assert any("estimate type" in issue for issue in result["conversion_report"]["issues"])


def test_lactate_threshold_adapter_forwards_keyword_only_garmin_arguments():
    class RawGarmin:
        def __init__(self):
            self.kwargs = None
        def get_lactate_threshold(self, *, latest=True, start_date=None,
                                  end_date=None, aggregation="daily"):
            self.kwargs = {
                "latest": latest, "start_date": start_date,
                "end_date": end_date, "aggregation": aggregation,
            }
            return {"lactateThresholdHeartRate": 164}

    raw = RawGarmin()
    client = GarminWorkoutClient(raw)
    result = client.get_lactate_threshold(
        False, "2026-11-01", "2026-12-08", "daily",
    )
    assert result["lactateThresholdHeartRate"] == 164
    assert raw.kwargs == {
        "latest": False, "start_date": "2026-11-01",
        "end_date": "2026-12-08", "aggregation": "daily",
    }
