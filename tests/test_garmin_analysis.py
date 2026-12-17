from api.garmin_analysis import (
    activity_context, compare_periods, efficiency_trend, gear_report,
    load_change_flags, long_run_progression, performance_trends,
    race_readiness, training_load_review,
)


def test_training_load_review_separates_running_and_cycling():
    result = training_load_review([
        {"activityId": 1, "startTimeLocal": "2026-12-07T08:00:00+13:00",
         "activityType": {"typeKey": "running"}, "distance": 7000, "duration": 2700,
         "trainingEffect": 2.7, "anaerobicTrainingEffect": 1.2},
        {"activityId": 2, "startTimeLocal": "2026-12-08T08:00:00+13:00",
         "activityType": {"typeKey": "cycling"}, "distance": 12000, "duration": 1800},
    ], [])
    assert result["weekly"][0]["running_distance_m"] == 7000
    assert result["weekly"][0]["cycling_distance_m"] == 12000
    assert result["weekly"][0]["mean_aerobic_effect"] == 2.7


def test_efficiency_trend_is_labelled_as_proxy_not_running_economy():
    result = efficiency_trend([{
        "activityId": 1, "activityName": "Easy run",
        "startTimeLocal": "2026-12-07T08:00:00+13:00",
        "activityType": {"typeKey": "running"}, "distance": 5000,
        "duration": 1500, "averageHR": 150,
    }])
    assert result["easy_run_proxy"][0]["pace_seconds_per_km"] == 300
    assert "not laboratory running economy" in result["definition"]


def test_long_run_progression_uses_longest_run_per_monday_week():
    result = long_run_progression([
        {"activityId": 1, "startTimeLocal": "2026-12-05T08:00:00+13:00",
         "activityType": {"typeKey": "running"}, "distance": 9000},
        {"activityId": 2, "startTimeLocal": "2026-12-06T08:00:00+13:00",
         "activityType": {"typeKey": "running"}, "distance": 11000},
        {"activityId": 3, "startTimeLocal": "2026-12-12T08:00:00+13:00",
         "activityType": {"typeKey": "running"}, "distance": 12000},
    ])
    assert len(result["weeks"]) == 2
    assert result["weeks"][0]["long_run"]["distance_m"] == 11000
    assert result["weeks"][1]["change_from_previous_m"] == 1000


def test_load_change_flags_are_observational_only():
    result = load_change_flags([
        {"week_start": "2026-11-30", "running_distance_m": 20000},
        {"week_start": "2026-12-07", "running_distance_m": 26000},
    ])
    assert result["flags"][0]["change_pct"] == 30
    assert "not injury prediction" in result["warning"]


def test_period_comparison_and_gear_report_preserve_missing_data():
    compared = compare_periods({"running_distance_m": 10000}, {"running_distance_m": 12000})
    assert compared["metrics"]["running_distance_m"]["change_pct"] == 20
    gear = gear_report([{"uuid": "shoe-1", "name": "Daily trainer"}],
                       {"shoe-1": {"totalDistance": 250000}}, {"shoe-1": 800},
                       {"shoe-1": [{"distance": 100000}, {"distance": 150000}]})
    assert gear["gear"][0]["distance_km"] == 250
    assert gear["gear"][0]["distance_source"] == "sum_of_linked_activity_distances"
    assert gear["gear"][0]["limit_reached"] is False
    missing = gear_report([{"uuid": "shoe-2"}], {}, {})
    assert missing["gear"][0]["distance_km"] is None


def test_performance_and_race_readiness_do_not_invent_scores():
    perf = performance_trends({"heartRate": 165}, None, [])
    assert perf["race_predictions"]["status"] == "not_recorded"
    readiness = race_readiness("2027-03-14", 6900, predictions=None,
                               long_runs={"weeks": []}, training_load={"weekly": []})
    assert readiness["assessment"] == "evidence_checklist_only"
    assert "score" not in readiness


def test_activity_context_keeps_garmin_feel_effort_and_weather_distinct():
    result = activity_context({"activityId": 1, "directWorkoutFeel": 3,
                               "directWorkoutRpe": 4}, {"temperature": 18}, [])
    assert result["feel"] == 3
    assert result["effort"] == 4
    assert result["weather"]["temperature"] == 18


def test_activity_context_normalizes_alternate_feel_effort_stamina_and_gear_fields():
    result = activity_context({
        "activityId": 42,
        "feel": 50,
        "perceivedEffort": 40,
        "beginningPotentialStamina": 100,
        "endingPotentialStamina": 40,
        "gearUuid": "shoe-uuid",
    }, {"temperature": 70})
    assert result["feel"] == 50
    assert result["effort"] == 40
    assert result["stamina"] == {"start": 100, "end": 40, "minimum_available": None}
    assert result["gear"]["gear_id"] == "shoe-uuid"
    assert result["weather"]["temperature_unit"] == "not_supplied_by_provider"


def test_load_change_flags_include_observed_recovery_changes_without_diagnosis():
    daily = []
    for value in (50, 51, 50, 52, 60, 61, 62, 63):
        daily.append({"resting_hr": {"restingHeartRate": value},
                      "hrv": {"hrvSummary": {"lastNightAvg": 55 - (value - 50) * 2}},
                      "sleep": {"dailySleepDTO": {"sleepTimeSeconds": 28800 if value < 60 else 24000}}})
    result = load_change_flags([], daily)
    assert "resting_hr_bpm" in result["recovery_trends"]
    assert any(flag["metric"] == "resting_hr_bpm" for flag in result["flags"])
    assert "not injury prediction" in result["warning"]


import os
import unittest
from unittest import mock


class GarminPerformanceToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_performance_metrics_tool_returns_sourced_metrics_and_missing_reasons(self):
        with mock.patch.dict(os.environ, {"RUNFUEL_BASE_URL": "https://runfuel-test.invalid"}):
            from api import index, request_identity
        principal = request_identity.set_principal("garmin-performance-test")
        try:
            garmin = mock.AsyncMock()
            async def read_data(_principal, method, *args):
                if method == "get_hill_score":
                    raise LookupError("not recorded")
                return {"method": method, "args": args}
            garmin.read_data.side_effect = read_data
            with mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)):
                result = await index.garmin_get_performance_metrics(
                    "2026-11-01", "2026-11-30", "running",
                )
            self.assertEqual(result["metrics"]["running_economy"]["status"], "available")
            self.assertIsNone(result["metrics"]["hill_score"]["data"])
            self.assertEqual(result["metrics"]["hill_score"]["status"], "unavailable_or_not_recorded")
            self.assertEqual(result["metrics"]["lactate_threshold"]["source"], "Garmin")
        finally:
            request_identity.reset_principal(principal)

    async def test_performance_metrics_tool_rejects_invalid_range_and_sport(self):
        with mock.patch.dict(os.environ, {"RUNFUEL_BASE_URL": "https://runfuel-test.invalid"}):
            from api import index
        with self.assertRaisesRegex(ValueError, "sport must be"):
            await index.garmin_get_performance_metrics("2026-11-01", "2026-11-30", "other")
        with self.assertRaisesRegex(ValueError, "no longer than"):
            await index.garmin_get_performance_metrics("2025-01-01", "2026-12-31", "running")


def test_capability_catalogue_generates_typed_examples_for_unreviewed_methods():
    import inspect
    from api.index import _garmin_capability_category, _garmin_capability_example

    def get_gear_activities(gear_uuid: str, limit: int = 1000):
        pass

    example = _garmin_capability_example(
        "get_gear_activities", inspect.signature(get_gear_activities),
    )
    assert example == {"gear_uuid": "GEAR_UUID"}
    assert _garmin_capability_category("get_activity_laps") == "activities"
    assert _garmin_capability_category("get_training_readiness") == "training"
    assert _garmin_capability_category("get_sleep_data") == "recovery"
    assert _garmin_capability_category("update_workout") == "write_or_admin_unexposed"


def test_capability_catalogue_example_uses_parameter_types_for_unknown_arguments():
    import inspect
    from api.index import _garmin_capability_example

    def get_sample(start_date: str, include_history: bool, max_points: int):
        pass

    example = _garmin_capability_example("get_sample", inspect.signature(get_sample))
    assert example == {
        "start_date": "2026-12-01",
        "include_history": False,
        "max_points": 2000,
    }


def test_gear_report_accepts_garmin_gear_uuid_field():
    result = gear_report(
        [{"gearUUID": "shoe-2", "displayName": "Race shoe"}],
        {"shoe-2": {"totalDistanceInMeters": 42000}},
        {"shoe-2": 500},
        {"shoe-2": [{"distance": 42000}]},
    )
    row = result["gear"][0]
    assert row["gear_id"] == "shoe-2"
    assert row["distance_km"] == 42


def test_activity_context_reads_garmin_summary_dto_and_v2_gear_name():
    result = activity_context({
        "activityId": 9876543215,
        "activityName": "Sample Afternoon Run",
        "distance": 5000.0,
        "duration": 1800.0,
        "summaryDTO": {
            "directWorkoutFeel": 12,
            "directWorkoutRpe": 30,
            "beginPotentialStamina": 88.0,
            "endPotentialStamina": 70.0,
            "minAvailableStamina": 70.0,
        },
    }, None, {
        "uuid": "gear-uuid",
        "brand": "SampleBrand",
        "model": "Daily Trainer",
        "distanceUsedMeters": 12000,
    })
    assert result["feel"] == 12
    assert result["effort"] == 30
    assert result["stamina"] == {"start": 88.0, "end": 70.0}
    assert result["gear"]["name"] == "SampleBrand Daily Trainer"
    assert result["summary"]["distance_m"] == 5000.0
    assert result["summary"]["duration_s"] == 1800.0
