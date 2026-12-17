from datetime import datetime, timezone
from types import SimpleNamespace
import pytest

from garminconnect import Garmin
from runfuel.providers.garmin.auth import GarminService
from runfuel.providers.garmin.workout_adapter import GarminWorkoutClient


class ActivityGarmin:
    garmin_connect_activities = "/activitylist-service/activities/search/activities"

    def __init__(self):
        self.params = None

    def get_activities(self, start, limit):
        return [{"activityId": 1}, {"activityId": 2}]

    def connectapi(self, endpoint, params):
        self.params = (endpoint, params)
        return [{"activityId": 3}]

    def download_activity(self, activity_id, dl_fmt):
        return b"fake-fit"


class Field:
    def __init__(self, name, value):
        self.name, self.value = name, value


class Record:
    def __init__(self, lat, lon, distance):
        self.fields = [
            Field("position_lat", lat), Field("position_long", lon),
            Field("distance", distance), Field("timestamp", datetime(2026, 1, 1, tzinfo=timezone.utc)),
        ]

    def __iter__(self):
        return iter(self.fields)


class FakeFitFile:
    def __init__(self, buffer):
        self.buffer = buffer

    def get_messages(self, name):
        assert name == "record"
        return [Record(0, 0, 0), Record(1000000, 2000000, 100), Record(2000000, 3000000, 200)]


def test_activity_reads_use_bounded_pagination():
    garmin = ActivityGarmin()
    client = GarminWorkoutClient(garmin)
    assert client.get_activities(0, 2) == [{"activityId": 1}, {"activityId": 2}]
    result = client.get_activities_by_date("2026-11-01", "2026-11-04", page=1, page_size=50, activity_type="running")
    assert result["count"] == 1
    assert result["has_more"] is False
    assert garmin.params[1]["start"] == "50"
    assert garmin.params[1]["activityType"] == "running"


def test_gps_read_is_explicit_and_downsampling_keeps_last_point(monkeypatch):
    import fitparse
    monkeypatch.setattr(fitparse, "FitFile", FakeFitFile)
    client = GarminWorkoutClient(ActivityGarmin())
    result = client.get_activity_gps(55, max_points=2)
    assert result["total_points"] == 3
    assert result["point_count"] == 2
    assert result["downsampled"] is True
    assert result["points"][-1]["distance_meters"] == 200

def test_activity_detail_preserves_source_and_adds_normalized_pace():
    client = SimpleNamespace(get_activity=lambda activity_id: {
        "activityId": activity_id, "distance": 5000.0, "duration": 1500.0,
        "averageSpeed": 3.3333333333, "averageHR": 150,
    })
    from runfuel.providers.garmin.workout_adapter import GarminWorkoutClient
    result = GarminWorkoutClient(client).get_activity(42)
    assert result["distance"] == 5000.0
    assert result["normalized"]["distance_kilometers"] == 5.0
    assert result["normalized"]["average_pace_mm_ss_per_kilometer"] == "5:00/km"
    assert result["normalized"]["average_heart_rate_bpm"] == 150

def test_activity_detail_series_and_hr_zone_reads_are_supported_and_bounded():
    class DetailGarmin:
        def __init__(self):
            self.detail_args = None
        def get_activity_details(self, activity_id, maxchart=2000, maxpoly=4000):
            self.detail_args = (activity_id, maxchart, maxpoly)
            return {"activityDetailMetrics": [{"metrics": [140, 145, 150]}]}
        def get_activity_hr_in_timezones(self, activity_id):
            return {"zones": [{"zoneNumber": 2, "secsInZone": 900}]}
    raw = DetailGarmin()
    client = GarminWorkoutClient(raw)
    details = client.get_activity_details(77, maxchart=500, maxpoly=0)
    zones = client.get_activity_hr_in_timezones(77)
    assert raw.detail_args == (77, 500, 0)
    assert details["activityDetailMetrics"][0]["metrics"] == [140, 145, 150]
    assert zones["zones"][0]["secsInZone"] == 900

def test_activity_detail_reads_reject_invalid_ids_and_payload_limits():
    client = GarminWorkoutClient(object())
    import pytest
    with pytest.raises(ValueError, match="positive integer"):
        client.get_activity_details(0)
    with pytest.raises(ValueError, match="outside supported bounds"):
        client.get_activity_details(1, maxchart=20000)
    with pytest.raises(ValueError, match="positive integer"):
        client.get_activity_hr_in_timezones(-1)

def test_activity_title_and_description_update_is_verified():
    class UpdateGarmin:
        def __init__(self):
            self.saved = {"activityId": 55, "activityName": "Old", "description": "Old note"}
        def get_activity(self, activity_id):
            return dict(self.saved)
        def update_activity(self, activity_id, fields):
            self.saved.update(fields)
            return {"activityId": activity_id}
    result = GarminWorkoutClient(UpdateGarmin()).update_activity(
        55, title="New title", description="Updated notes",
    )
    assert result["verified"] is True
    assert result["saved_activity"]["activityName"] == "New title"
    assert result["saved_activity"]["description"] == "Updated notes"

def test_weight_write_reads_back_date_history_without_claiming_unknown_verification():
    class WeightGarmin:
        def today(self):
            from datetime import date
            return date(2026, 10, 15)
        def add_weigh_in(self, value, unitKey="kg", timestamp=""):
            return {"value": value, "unitKey": unitKey}
        def connectapi(self, endpoint, params=None):
            return {"dateWeightList": [{"weight": 72.4, "unitKey": "kg"}]}
    result = GarminWorkoutClient(WeightGarmin()).add_weight(72.4, "kg", "2026-10-15T07:00:00")
    assert result["date"] == "2026-10-15"
    assert result["readback"]["dateWeightList"][0]["weight"] == 72.4
    assert result["status"] == "accepted_unverified"
    assert result["verified"] is False
    assert result["verification_status"] == "readback_available_matcher_not_implemented"


def test_hydration_write_reads_back_daily_summary():
    class HydrationGarmin:
        def add_hydration_data(self, value, cdate=None):
            return {"valueInML": value, "calendarDate": cdate}
        def get_daily_hydration_stats(self, start, end):
            return [{"calendarDate": end, "valueInML": 750}]
    result = GarminWorkoutClient(HydrationGarmin()).add_hydration(250, "2026-10-15")
    assert result["added_milliliters"] == 250
    assert result["readback"][0]["valueInML"] == 750
    assert result["status"] == "accepted_unverified"
    assert result["verified"] is False
    assert result["verification_status"] == "readback_available_matcher_not_implemented"

def test_body_composition_write_retrieves_readback():
    class BodyCompositionGarmin:
        def add_body_composition(self, timestamp, **fields):
            return {"uploaded": True, "fields": fields}
        def get_body_composition(self, start, end):
            return {"startDate": start, "endDate": end, "entries": []}
    result = GarminWorkoutClient(BodyCompositionGarmin()).add_body_composition(
        {"weight": 72.4, "percent_fat": 18.5, "muscle_mass": 32.0},
        "2026-10-15T07:00:00",
    )
    assert result["date"] == "2026-10-15"
    assert result["readback"]["startDate"] == "2026-10-15"
    assert result["status"] == "accepted_unverified"
    assert result["verified"] is False
    assert result["verification_status"] == "readback_available_matcher_not_implemented"


def test_body_composition_rejects_unknown_or_invalid_values():
    client = GarminWorkoutClient(object())
    with pytest.raises(ValueError, match="only supported"):
        client.add_body_composition({"weight": 72.4, "unsupported": 1})
    with pytest.raises(ValueError, match="between 0 and 100"):
        client.add_body_composition({"weight": 72.4, "percent_fat": 150})


def test_activity_splits_read_returns_native_lap_data_and_validates_id():
    class SplitsGarmin:
        def __init__(self):
            self.activity_id = None
        def get_activity_splits(self, activity_id):
            self.activity_id = activity_id
            return {"activityId": activity_id, "lapDTOs": [{"lapIndex": 1, "distance": 1000}]}
    raw = SplitsGarmin()
    result = GarminWorkoutClient(raw).get_activity_splits(9876543216)
    assert raw.activity_id == 9876543216
    assert result["lapDTOs"][0]["distance"] == 1000


def test_activity_splits_reject_invalid_ids():
    client = GarminWorkoutClient(object())
    with pytest.raises(ValueError, match="positive integer"):
        client.get_activity_splits(0)
    with pytest.raises(ValueError, match="positive integer"):
        client.get_activity_splits(True)


def test_hrv_read_uses_pinned_garminconnect_signature():
    class HrvGarmin:
        def __init__(self):
            self.days = []
        def get_hrv_data(self, cdate):
            self.days.append(cdate)
            return {"calendarDate": cdate, "hrvSummary": {"lastNightAvg": 52}}

    raw = HrvGarmin()
    result = GarminWorkoutClient(raw).get_hrv("2026-12-07")
    assert raw.days == ["2026-12-07"]
    assert result["hrvSummary"]["lastNightAvg"] == 52


def test_hrv_timeseries_flag_fails_clearly_when_not_supported():
    import pytest
    client = GarminWorkoutClient(object())
    with pytest.raises(ValueError, match="does not support a return_timeseries option"):
        client.get_hrv("2026-12-07", return_timeseries=True)


def test_activity_workout_and_configured_hr_zones_use_fixed_read_endpoints():
    class FixedEndpointGarmin:
        def __init__(self):
            self.calls = []
        def connectapi(self, path, **kwargs):
            self.calls.append((path, kwargs))
            if path.startswith("/activity-service/activity/"):
                return [{"workoutId": 123, "workoutName": "Easy Run"}]
            return [{"sport": "running", "zones": [{"zoneNumber": 4, "lowEdge": 161}]}]

    raw = FixedEndpointGarmin()
    client = GarminWorkoutClient(raw)
    workouts = client.get_activity_workouts(456)
    zones = client.get_heart_rate_zones(generate_defaults=False)

    assert workouts[0]["workoutId"] == 123
    assert zones[0]["zones"][0]["lowEdge"] == 161
    assert raw.calls == [
        ("/activity-service/activity/456/workouts", {}),
        ("/biometric-service/heartRateZones/v2", {"params": {"generateDefaults": "false"}}),
    ]


def test_activity_workouts_and_hr_zone_arguments_are_validated():
    client = GarminWorkoutClient(object())
    with pytest.raises(ValueError, match="positive integer"):
        client.get_activity_workouts(0)
    with pytest.raises(ValueError, match="boolean"):
        client.get_heart_rate_zones(generate_defaults="false")


@pytest.mark.asyncio
async def test_readiness_and_training_status_range_tools_return_compact_date_rows(monkeypatch):
    from runfuel import server

    class FakeService:
        async def read_data(self, principal, method, day):
            if method == "get_training_readiness":
                return [
                    {"inputContext": "AFTER_WAKEUP_RESET", "score": 85, "level": "HIGH"},
                    {"inputContext": "DURING_DAY", "score": 70, "level": "MODERATE"},
                ]
            return {"trainingStatus": "PRODUCTIVE", "acuteTrainingLoad": 358}

    monkeypatch.setattr(server, "_services", lambda: (None, None, FakeService()))
    monkeypatch.setattr(server, "get_principal", lambda: "test-principal")
    readiness = await server.garmin_get_readiness("2026-12-07", "2026-12-07", "morning")
    status = await server.garmin_get_training_status(start_date="2026-12-07", end_date="2026-12-07")
    assert readiness["results"][0]["data"][0]["score"] == 85
    assert len(readiness["results"][0]["data"]) == 1
    assert status["results"][0]["data"]["trainingStatus"] == "PRODUCTIVE"


@pytest.mark.asyncio
async def test_readiness_range_rejects_invalid_snapshot_and_long_ranges(monkeypatch):
    from runfuel import server
    with pytest.raises(ValueError, match="snapshot"):
        await server.garmin_get_readiness("2026-12-07", "2026-12-07", "invalid")
    with pytest.raises(ValueError, match="no longer than 31 days"):
        await server.garmin_get_readiness("2026-01-01", "2026-02-02")


def test_performance_records_gear_and_weather_reads_call_pinned_client_methods():
    class ExtendedGarmin:
        def __init__(self):
            self.calls = []
        def get_lactate_threshold(self, **kwargs):
            self.calls.append(("threshold", kwargs)); return {"heartRate": 165}
        def get_race_predictions(self, *args):
            self.calls.append(("predictions", args)); return {"halfMarathon": 5400}
        def get_personal_record(self, **kwargs):
            self.calls.append(("records", kwargs)); return [{"typeId": 3, "value": 1500}]
        def get_gear_list(self, **kwargs):
            self.calls.append(("gear_list", kwargs)); return [{"uuid": "gear-uuid"}]
        def get_gear_details(self, value):
            self.calls.append(("gear_details", value)); return {"uuid": value}
        def get_gear_stats(self, value):
            self.calls.append(("gear_stats", value)); return {"totalDistance": 1234}
        def get_gear_activities(self, value, limit=1000):
            self.calls.append(("gear_activities", (value, limit))); return []
        def get_activity_weather(self, value):
            self.calls.append(("weather", value)); return {"temperature": 18}

    raw = ExtendedGarmin()
    client = GarminWorkoutClient(raw)
    assert client.get_lactate_threshold()["heartRate"] == 165
    assert client.get_lactate_threshold(False, "2026-01-01", "2026-01-31")["heartRate"] == 165
    assert client.get_race_predictions()["halfMarathon"] == 5400
    assert client.get_personal_record(months=12)[0]["typeId"] == 3
    assert client.get_gear_list(limit=20)[0]["uuid"] == "gear-uuid"
    assert client.get_gear_details("gear-uuid")["uuid"] == "gear-uuid"
    assert client.get_gear_stats("gear-uuid")["totalDistance"] == 1234
    assert client.get_gear_activities("gear-uuid", 50) == []
    assert client.get_activity_weather(123)["temperature"] == 18
    assert raw.calls[0] == ("threshold", {"latest": True})
    assert raw.calls[1][1]["latest"] is False
    assert raw.calls[-1] == ("weather", "123")


def test_extended_garmin_reads_validate_ranges_and_pagination():
    client = GarminWorkoutClient(object())
    with pytest.raises(ValueError, match="start_date is required"):
        client.get_lactate_threshold(latest=False)
    with pytest.raises(ValueError, match="startdate, enddate"):
        client.get_race_predictions("2026-01-01", None, "daily")
    with pytest.raises(ValueError, match="limit"):
        client.get_gear_list(limit=0)


def test_reschedule_workout_verifies_saved_calendar_date():
    class ScheduleGarmin:
        def __init__(self):
            self.entry = {"scheduledWorkoutId": 44, "calendarDate": "2026-12-07",
                          "workout": {"workoutId": 55}}
        def get_scheduled_workout_by_id(self, scheduled_workout_id):
            return dict(self.entry)
        def reschedule_workout(self, scheduled_workout_id, cdate):
            self.entry["calendarDate"] = cdate
            return {"accepted": True}
    result = GarminWorkoutClient(ScheduleGarmin()).reschedule_workout(44, "2026-12-08")
    assert result["verified"] is True
    assert result["previous_date"] == "2026-12-07"
    assert result["saved_date"] == "2026-12-08"


def test_hr_zone_update_reads_before_and_after_and_verifies():
    class ZonesGarmin:
        def __init__(self):
            self.zones = [{"sport": "running", "zone1Floor": 100, "zone2Floor": 120}]
            self.updated = False
        def connectapi(self, path, **kwargs):
            return [dict(item) for item in self.zones]
        def update_heart_rate_zones(self, zones):
            self.zones = [dict(item) for item in zones]
            self.updated = True
    raw = ZonesGarmin()
    updated = [{"sport": "running", "zone1Floor": 105, "zone2Floor": 125}]
    result = GarminWorkoutClient(raw).update_heart_rate_zones(updated)
    assert raw.updated is True
    assert result["before"][0]["zone1Floor"] == 100
    assert result["verified"] is True
    assert result["after"][0]["zone1Floor"] == 105


def test_gear_link_reads_back_linked_activity_gear():
    class GearGarmin:
        def __init__(self):
            self.gear = []
        def get_activity_gear_v2(self, activity_id):
            return list(self.gear)
        def add_gear_to_activity(self, gear_uuid, activity_id):
            self.gear.append({"uuid": gear_uuid})
            return {"accepted": True}
    result = GarminWorkoutClient(GearGarmin()).link_gear_to_activity("shoe-uuid", 123)
    assert result["verified"] is True
    assert result["after"] == [{"uuid": "shoe-uuid"}]


def test_calendar_note_create_update_delete_are_read_back_verified():
    class CalendarGarmin:
        def __init__(self):
            self.notes = {}
        def create_calendar_note(self, day, name, content):
            self.notes[7] = {"id": 7, "noteName": name, "content": content, "date": day}
            return dict(self.notes[7])
        def update_calendar_note(self, note_id, day, name, content):
            self.notes[note_id] = {"id": note_id, "noteName": name, "content": content, "date": day}
            return {"accepted": True}
        def delete_calendar_note(self, note_id):
            self.notes.pop(note_id, None)
            return {"accepted": True}
        def get_calendar_week(self, day):
            return {"calendarItems": list(self.notes.values())}

    client = GarminWorkoutClient(CalendarGarmin())
    created = client.create_calendar_note("2026-12-07", "Race week", "Taper")
    assert created["verified"] is True
    updated = client.update_calendar_note(7, "2026-12-08", "Race week", "Rest")
    assert updated["verified"] is True
    deleted = client.delete_calendar_note(7, "2026-12-08")
    assert deleted["verified"] is True


def test_reviewed_read_only_garmin_methods_are_delegated_but_not_arbitrary():
    class MetricsGarmin:
        def get_running_economy_range(self, start, end, aggregation="daily"):
            return {"start": start, "end": end, "aggregation": aggregation}
        def delete_workout(self, workout_id):
            raise AssertionError("write methods must never be delegated")

    client = GarminWorkoutClient(MetricsGarmin())
    assert client.get_running_economy_range("2026-01-01", "2026-01-31") == {
        "start": "2026-01-01", "end": "2026-01-31", "aggregation": "daily",
    }
    with pytest.raises(AttributeError):
        client.delete_workout(123)



def test_remaining_legacy_garmin_reads_use_pinned_and_fixed_connect_endpoints():
    class FixedEndpointGarmin:
        def __init__(self):
            self.calls = []

        def get_heart_rates(self, day):
            self.calls.append(("get_heart_rates", day))
            return {"restingHeartRate": 51, "heartRateValues": [1, 2],
                    "heartRateValueDescriptors": ["a", "b"]}

        def get_spo2_acclimation_data(self, day):
            self.calls.append(("get_spo2_acclimation_data", day))
            return {"averageSpO2": 98, "spO2SingleValues": [97, 98],
                    "spO2SingleValuesDescriptorList": ["a", "b"]}

        def get_weight_goal(self, start, end):
            self.calls.append(("get_weight_goal", start, end))
            return [{"startDate": start, "goalWeight": 85000}]

        def get_menstrual_cycle_summary(self, day):
            self.calls.append(("get_menstrual_cycle_summary", day))
            return {"cycleDay": 4}

        def connectapi(self, path, **kwargs):
            self.calls.append((path, kwargs))
            if "bodyBattery/reports/daily" in path:
                return [{"bodyBatteryChargedValue": 50, "bodyBatteryValuesArray": [1, 2],
                         "bodyBatteryValueDescriptorDTOList": ["a", "b"]}]
            if "activitylist-service/activities/search/activities" in path:
                return [{"activityId": 123, "activityType": "running"}]
            if "weight-service/weight/range" in path:
                return {"dateWeightList": [{"weight": 72.4}]}
            if "nutrition-service/food/logs" in path:
                return {"mealDetails": [{"mealId": 3}], "goals": {"calories": 2200}}
            if "wellnessactivity-service" in path:
                return [{"activityType": "breathing", "duration": 300}]
            if "fitnessage/v2" in path:
                return {"fitnessAge": 32, "fullHistoryScan": True}
            if "menstrualcycle/dayview" in path:
                return {"flow": "light"}
            return None

    raw = FixedEndpointGarmin()
    client = GarminWorkoutClient(raw)
    hr = client.get_heart_rate("2026-12-07")
    hr_full = client.get_heart_rate("2026-12-07", include_samples=True)
    spo2 = client.get_spo2("2026-12-07")
    goals = client.get_weight_goals("2026-12-01", "2026-12-07")
    body = client.get_body_battery("2026-12-07", "2026-12-07")
    body_full = client.get_body_battery("2026-12-07", "2026-12-07", chunks=12)
    body_long = client.get_body_battery("2026-01-01", "2026-03-31")
    weight = client.get_weight("2026-12-01", "2026-12-07", include_all=True)
    food_log = client.get_nutrition_food_log(
        "2026-12-07", meal_id=3, include_goals=False,
        include_nutrition=True, include_media=True,
    )
    wellness = client.get_wellness_activities("2026-12-01", "2026-12-07")
    age = client.get_fitness_age("2026-12-07", full_history_scan=True)
    cycle = client.get_menstrual_cycle("2026-12-07")
    day = client.get_menstrual_day("2026-12-07", "2026-12-09", reduced=True)

    assert hr["restingHeartRate"] == 51
    assert "heartRateValues" not in hr
    assert "heartRateValues" in hr_full
    assert "spO2SingleValues" not in spo2
    assert goals[0]["goalWeight"] == 85000
    assert "bodyBatteryValuesArray" not in body[0]
    assert "bodyBatteryValuesArray" in body_full[0]
    assert len(body_long) == 3
    assert weight["dateWeightList"][0]["weight"] == 72.4
    assert food_log["mealDetails"][0]["mealId"] == 3
    assert wellness[0]["activityType"] == "breathing"
    assert age["fitnessAge"] == 32
    assert cycle["cycleDay"] == 4
    assert day["flow"] == "light"
    assert raw.calls == [
        ("get_heart_rates", "2026-12-07"),
        ("get_heart_rates", "2026-12-07"),
        ("get_spo2_acclimation_data", "2026-12-07"),
        ("get_weight_goal", "2026-12-01", "2026-12-07"),
        ("/wellness-service/wellness/bodyBattery/reports/daily", {"params": {"startDate": "2026-12-07", "endDate": "2026-12-07"}}),
        ("/wellness-service/wellness/bodyBattery/reports/daily", {"params": {"startDate": "2026-12-07", "endDate": "2026-12-07", "chunks": 12}}),
        ("/wellness-service/wellness/bodyBattery/reports/daily", {"params": {"startDate": "2026-01-01", "endDate": "2026-01-31"}}),
        ("/wellness-service/wellness/bodyBattery/reports/daily", {"params": {"startDate": "2026-02-01", "endDate": "2026-03-03"}}),
        ("/wellness-service/wellness/bodyBattery/reports/daily", {"params": {"startDate": "2026-03-04", "endDate": "2026-03-31"}}),
        ("/weight-service/weight/range/2026-12-01/2026-12-07", {"params": {"includeAll": "true"}}),
        ("/nutrition-service/food/logs/2026-12-07", {"params": {"includeGoals": "false", "includeNutrition": "true", "includeMedia": "true", "mealId": 3}}),
        ("/wellnessactivity-service/activity/summary/range/2026-12-01/2026-12-07", {}),
        ("/fitnessage-service/fitnessage/v2/2026-12-07", {"params": {"fullHistoryScan": "true"}}),
        ("get_menstrual_cycle_summary", "2026-12-07"),
        ("/periodichealth-service/menstrualcycle/dayview/2026-12-07", {
            "params": {"todayDate": "2026-12-09", "reducedResponse": "true",
                       "skipbm": "false", "includeAnalysis": "false"},
        }),
    ]


def test_every_allowlisted_read_resolves_to_adapter_or_pinned_client_method():
    adapter_methods = {
        name for name in dir(GarminWorkoutClient)
        if not name.startswith("_") and callable(getattr(GarminWorkoutClient, name, None))
    }
    covered = adapter_methods | GarminWorkoutClient.DELEGATED_READ_METHODS
    assert GarminService.READ_METHODS <= covered

    missing_pinned_methods = sorted(
        name for name in GarminWorkoutClient.DELEGATED_READ_METHODS
        if not callable(getattr(Garmin, name, None))
    )
    assert missing_pinned_methods == []


def test_daily_summary_sleep_and_hrv_day_reads_use_pinned_client_methods():
    class RawGarmin:
        def __init__(self):
            self.calls = []

        def get_user_summary(self, day):
            self.calls.append(("get_user_summary", day))
            return {"calendarDate": day, "steps": 9000}

        def get_sleep_data(self, day):
            self.calls.append(("get_sleep_data", day))
            return {"calendarDate": day, "sleepLevels": [{"start": 1}]}

        def get_hrv_data(self, day):
            self.calls.append(("get_hrv_data", day))
            return {"calendarDate": day, "lastNightAvg": 52}

    raw = RawGarmin()
    client = GarminWorkoutClient(raw)
    assert client.get_daily_summary("2026-12-07")["steps"] == 9000
    assert client.get_sleep("2026-12-07")["sleepLevels"]
    assert client.get_hrv("2026-12-07")["lastNightAvg"] == 52
    assert raw.calls == [
        ("get_user_summary", "2026-12-07"),
        ("get_sleep_data", "2026-12-07"),
        ("get_hrv_data", "2026-12-07"),
    ]
    with pytest.raises(ValueError, match="canonical YYYY-MM-DD"):
        client.get_sleep("20261207")


def test_daily_metric_and_sleep_hrv_summary_ranges_use_pinned_client_methods():
    class RawGarmin:
        def __init__(self):
            self.calls = []

        def get_daily_steps(self, start, end):
            self.calls.append(("get_daily_steps", start, end))
            return [{"calendarDate": start}]

        def get_daily_stress_stats(self, start, end):
            self.calls.append(("get_daily_stress_stats", start, end))
            return [{"calendarDate": start}]

        def get_daily_hydration_stats(self, start, end):
            self.calls.append(("get_daily_hydration_stats", start, end))
            return [{"calendarDate": start}]

        def get_daily_summaries(self, start, end):
            self.calls.append(("get_daily_summaries", start, end))
            return {"data": [{"calendarDate": start}]}

        def get_sleep_daily(self, start, end):
            self.calls.append(("get_sleep_daily", start, end))
            return [{"calendarDate": start}]

        def get_hrv_data_range(self, start, end):
            self.calls.append(("get_hrv_data_range", start, end))
            return {"start": start, "end": end}

    raw = RawGarmin()
    client = GarminWorkoutClient(raw)
    steps = client.get_steps("2026-01-01", "2026-01-30")
    stress = client.get_stress("2026-01-01", "2026-01-02")
    hydration = client.get_hydration("2026-01-01", "2026-02-01")
    daily = client.get_daily_summaries("2026-01-01", "2027-01-01")
    sleep = client.get_sleep_summaries("2026-12-01", "2026-12-07")
    hrv = client.get_hrv_summaries("2026-12-01", "2026-12-07")

    assert steps[0]["calendarDate"] == "2026-01-01"
    assert stress[0]["calendarDate"] == "2026-01-01"
    assert hydration[0]["calendarDate"] == "2026-01-01"
    assert len(daily["data"]) == 2
    assert sleep[0]["calendarDate"] == "2026-12-01"
    assert hrv == {"start": "2026-12-01", "end": "2026-12-07"}
    assert raw.calls == [
        ("get_daily_steps", "2026-01-01", "2026-01-30"),
        ("get_daily_stress_stats", "2026-01-01", "2026-01-02"),
        ("get_daily_hydration_stats", "2026-01-01", "2026-02-01"),
        ("get_daily_summaries", "2026-01-01", "2026-12-31"),
        ("get_daily_summaries", "2027-01-01", "2027-01-01"),
        ("get_sleep_daily", "2026-12-01", "2026-12-07"),
        ("get_hrv_data_range", "2026-12-01", "2026-12-07"),
    ]


def test_activity_search_maps_validated_filters_to_fixed_connect_endpoint():
    class RawGarmin:
        def __init__(self):
            self.calls = []

        def connectapi(self, path, **kwargs):
            self.calls.append((path, kwargs))
            return [{"activityId": 123, "activityType": "running"}]

    raw = RawGarmin()
    client = GarminWorkoutClient(raw)
    filters = {
        "start": "2026-12-01", "end": "2026-12-07",
        "search": "Sample City", "activity_type": "running",
        "activity_subtype": "trail_running",
        "excluded_activity_subtypes": ["treadmill_running"],
        "event_type": "training", "favorite": True,
        "exclude_children": False, "sort_by": "distance", "sort_order": "desc",
        "min_distance": 1000, "max_distance": 10000,
        "min_duration": 300, "max_duration": 3600,
        "min_elapsed_duration": 300, "max_elapsed_duration": 4000,
        "min_elevation": 0, "max_elevation": 500, "min_avg_power": 150,
        "north": 40.8, "south": 40.6, "east": -73.9, "west": -74.2,
        "min_max_depth": 0, "max_max_depth": 100, "deco_dive": False,
        "min_bottom_time": 0, "max_bottom_time": 120,
        "required_fields": ["activityId", "distance"],
    }
    result = client.search_activities(filters, limit=10, offset=20)
    assert result[0]["activityId"] == 123
    assert raw.calls == [(
        "/activitylist-service/activities/search/activities",
        {"params": {
            "start": 20, "limit": 10,
            "startDate": "2026-12-01", "endDate": "2026-12-07",
            "search": "Sample City", "activityType": "running",
            "activitySubType": "trail_running",
            "excludedActivitySubType": ["treadmill_running"],
            "eventType": "training", "favorite": 1,
            "excludeChildren": "false", "sortBy": "distance", "sortOrder": "desc",
            "minDistance": 1000, "maxDistance": 10000,
            "minDuration": 300, "maxDuration": 3600,
            "minElapsedDuration": 300, "maxElapsedDuration": 4000,
            "minElevation": 0, "maxElevation": 500, "minAvgPower": 150,
            "upperLatitude": 40.8, "lowerLatitude": 40.6,
            "rightLongitude": -73.9, "leftLongitude": -74.2,
            "lowerMaxDepth": 0, "upperMaxDepth": 100,
            "decoDive": "false", "minBottomTime": 0, "maxBottomTime": 120,
            "requiredField": ["activityId", "distance"],
        }},
    )]


def test_activity_search_rejects_partial_location_and_inverted_ranges():
    client = GarminWorkoutClient(object())
    with pytest.raises(ValueError, match="all four"):
        client.search_activities({"north": -37.0}, limit=10, offset=0)
    with pytest.raises(ValueError, match="min_distance"):
        client.search_activities(
            {"min_distance": 5000, "max_distance": 1000}, limit=10, offset=0
        )
    with pytest.raises(ValueError, match="sort_order"):
        client.search_activities({"sort_order": "sideways"}, limit=10, offset=0)


def test_remaining_legacy_garmin_read_endpoints_reject_invalid_inputs():
    client = GarminWorkoutClient(object())
    with pytest.raises(ValueError, match="canonical YYYY-MM-DD"):
        client.get_heart_rate("2026-12-7")
    with pytest.raises(ValueError, match="boolean"):
        client.get_spo2("2026-12-07", include_samples="false")
    with pytest.raises(ValueError, match="no longer than 31"):
        client.get_wellness_activities("2025-01-01", "2026-12-07")
    with pytest.raises(ValueError, match="no longer than 94"):
        client.get_body_battery("2025-01-01", "2026-12-07")
    with pytest.raises(ValueError, match="no longer than 94"):
        client.get_weight("2025-01-01", "2026-12-07")
    with pytest.raises(ValueError, match="canonical YYYY-MM-DD"):
        client.get_menstrual_day("2026-12-07", "2026-12-9")
