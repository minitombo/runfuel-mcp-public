from types import SimpleNamespace

import pytest

from runfuel.providers.garmin.workout_adapter import GarminWorkoutClient


class FakeNutritionGarmin:
    def __init__(self):
        self.put_calls = []
        self.food_log = {"mealDate": "2026-10-15", "meals": [
            {"mealId": 10, "mealName": "BREAKFAST", "startTime": "06:00:00", "endTime": "10:00:00"},
            {"mealId": 20, "mealName": "LUNCH", "startTime": "11:00:00", "endTime": "15:00:00"},
            {"mealId": 30, "mealName": "DINNER", "startTime": "17:00:00", "endTime": "21:00:00"},
            {"mealId": 40, "mealName": "SNACKS", "startTime": None, "endTime": None},
        ]}
        self.saved_log = {"foodLogItems": []}
        self.client = SimpleNamespace(put=self.put)

    def connectapi(self, endpoint, params=None):
        if endpoint == "/nutrition-service/meals/2026-10-15":
            return self.food_log
        if endpoint == "/nutrition-service/food/logs/2026-10-15":
            return self.saved_log
        raise AssertionError(endpoint)

    def put(self, service, endpoint, *, json, api):
        self.put_calls.append((service, endpoint, json, api))
        entry = dict(json["quickAddItems"][0], logId="abc123")
        self.saved_log["foodLogItems"].append(entry)
        return {"logId": "abc123"}


def test_quick_add_food_selects_meal_and_verifies_stable_log_id():
    garmin = FakeNutritionGarmin()
    result = GarminWorkoutClient(garmin).quick_add_nutrition_food(
        day="2026-10-15", meal_time="12:30:00", name="Banana",
        calories=105, carbs=27.0, protein=1.3, fat=0.4,
    )
    assert result["status"] == "verified"
    assert result["provider_log_id"] == "abc123"
    assert result["meal_name"] == "LUNCH"
    _, endpoint, payload, api = garmin.put_calls[0]
    assert endpoint == "/nutrition-service/food/logs/quickAdd"
    assert api is True
    item = payload["quickAddItems"][0]
    assert item["mealId"] == 20
    assert item["calories"] == "105"
    assert item["carbs"] == "27"


def test_quick_add_food_falls_back_to_snacks_when_no_meal_window_matches():
    garmin = FakeNutritionGarmin()
    result = GarminWorkoutClient(garmin).quick_add_nutrition_food(
        day="2026-10-15", meal_time="22:30:00", name="Yoghurt",
        calories=150, carbs=10, protein=15, fat=5,
    )
    assert result["meal_name"] == "SNACKS"


def test_quick_add_rejects_invalid_macros_before_writing():
    garmin = FakeNutritionGarmin()
    with pytest.raises(ValueError, match="calories"):
        GarminWorkoutClient(garmin).quick_add_nutrition_food(
            day="2026-10-15", meal_time="12:00:00", name="Food",
            calories=float("nan"), carbs=10, protein=2, fat=1,
        )
    assert garmin.put_calls == []


def test_quick_add_reports_unverified_when_provider_returns_no_stable_id():
    garmin = FakeNutritionGarmin()
    garmin.client.put = lambda *args, **kwargs: {"accepted": True}
    result = GarminWorkoutClient(garmin).quick_add_nutrition_food(
        day="2026-10-15", meal_time="12:30:00", name="Banana",
        calories=105, carbs=27, protein=1, fat=0,
    )
    assert result["status"] == "accepted_unverified"
    assert result["verified"] is False


def test_nutrition_date_validation_fails_closed():
    garmin = FakeNutritionGarmin()
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        GarminWorkoutClient(garmin).get_nutrition_meals("2026-13-01")


def test_nutrition_date_requires_exact_iso_format():
    garmin = FakeNutritionGarmin()
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        GarminWorkoutClient(garmin).get_nutrition_meals("20261201")


def test_nutrition_meal_time_requires_seconds():
    garmin = FakeNutritionGarmin()
    with pytest.raises(ValueError, match="HH:MM:SS"):
        GarminWorkoutClient(garmin).quick_add_nutrition_food(
            day="2026-10-15", meal_time="12:30", name="Banana",
            calories=105, carbs=27, protein=1, fat=0,
        )
    assert garmin.put_calls == []
