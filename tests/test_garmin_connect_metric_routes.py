import unittest
from datetime import date, timedelta
from unittest import mock

from api import index


class GarminConnectMetricRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = {
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": False},
            },
            "garmin_auth_mode": "garmin_connect",
            "mfp_to_garmin_nutrition_sync": False,
        }
        self.garmin = mock.AsyncMock()
        self.garmin.read_data.return_value = {"value": 123}
        self.identity = mock.Mock()
        self.identity.get_principal.return_value = "principal-test"

    def _route(self, name):
        async def tool(**kwargs):
            return {"legacy_tool": name, "kwargs": kwargs}
        tool.__name__ = name
        return index._privacy_filtered_tool(tool, provider="garmin")

    async def _invoke(self, name, **kwargs):
        with (
            mock.patch.object(index.integration_settings, "get_settings",
                              new=mock.AsyncMock(return_value=self.settings)),
            mock.patch("api.full_read_write.get_services",
                       return_value=(None, self.garmin, None, None)),
            mock.patch.object(index, "request_identity", self.identity),
        ):
            return await self._route(name)(**kwargs)

    async def test_steps_and_stress_use_range_methods(self):
        start = "2026-12-01"
        end = "2026-12-03"
        await self._invoke("garmin_get_steps", start=start, end=end)
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_steps", start, end,
        )

        self.garmin.read_data.reset_mock()
        await self._invoke("garmin_get_stress", start=start, end=end)
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_stress", start, end,
        )

    async def test_daily_summary_and_food_log_use_exact_day_methods(self):
        await self._invoke("garmin_get_daily_summary", date="2026-12-03")
        self.garmin.read_data.assert_awaited_with(
            "principal-test", "get_daily_summary", "2026-12-03"
        )
        self.garmin.read_data.reset_mock()
        await self._invoke(
            "garmin_get_food_log", date="2026-12-03", meal_id=5,
            include_goals=False, include_nutrition=False, include_media=True,
        )
        self.garmin.read_data.assert_awaited_with(
            "principal-test", "get_nutrition_food_log", "2026-12-03",
            5, False, False, True,
        )

    async def test_readiness_uses_range_endpoint_and_groups_snapshots_by_day(self):
        self.garmin.read_data.return_value = [
            {"calendarDate": "2026-12-01", "inputContext": "AFTER_WAKEUP_RESET", "score": 80},
            {"calendarDate": "2026-12-01", "inputContext": "AFTER_ACTIVITY", "score": 70},
            {"calendarDate": "2026-12-02", "inputContext": "AFTER_WAKEUP_RESET", "score": 85},
        ]
        result = await self._invoke(
            "garmin_get_readiness", start_date="2026-12-01",
            end_date="2026-12-03", snapshot="morning",
        )
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_training_readiness_range",
            "2026-12-01", "2026-12-03",
        )
        self.assertEqual(result["results"][0]["data"][0]["score"], 80)
        self.assertEqual(result["results"][1]["data"][0]["score"], 85)
        self.assertEqual(result["results"][2]["missing_reason"], "not_recorded")

    async def test_training_status_range_uses_daily_reads_and_day_uses_single_read(self):
        self.garmin.read_data.return_value = {"trainingStatusData": [{"calendarDate": "2026-12-01"}]}
        result = await self._invoke(
            "garmin_get_training_status",
            start_date="2026-12-01", end_date="2026-12-02",
        )
        self.assertEqual(
            [call.args[1:] for call in self.garmin.read_data.await_args_list],
            [
                ("get_training_status", "2026-12-01"),
                ("get_training_status", "2026-12-02"),
            ],
        )
        self.assertEqual(len(result["results"]), 2)

        self.garmin.read_data.reset_mock()
        await self._invoke("garmin_get_training_status", day="2026-12-07")
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_training_status", "2026-12-07"
        )

    async def test_activity_search_forwards_filters_and_allows_all_dates(self):
        await self._invoke(
            "garmin_search_activities",
            search="Hamilton", activity_type="running", favorite=True,
            min_distance=5000, limit=10, offset=20,
        )
        call = self.garmin.read_data.await_args
        self.assertEqual(call.args[0:2], ("principal-test", "search_activities"))
        filters = call.args[2]
        self.assertEqual(filters["search"], "Hamilton")
        self.assertEqual(filters["activity_type"], "running")
        self.assertTrue(filters["favorite"])
        self.assertEqual(filters["min_distance"], 5000)
        self.assertTrue(filters["exclude_children"])
        self.assertNotIn("start", filters)
        self.assertNotIn("end", filters)
        self.assertEqual(call.args[3:], (10, 20))

    async def test_weight_read_forwards_include_all_and_bounds_range(self):
        await self._invoke(
            "garmin_get_weight", start="2026-12-01", end="2026-12-03",
            include_all=True,
        )
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_weight", "2026-12-01", "2026-12-03", True
        )

    async def test_sleep_summary_compacts_timeline_by_default(self):
        self.garmin.read_data.return_value = {
            "calendarDate": "2026-12-08",
            "sleepLevels": [{"start": 1, "end": 2}],
            "sleepScores": {"overall": 90},
        }
        result = await self._invoke("garmin_get_sleep", day="2026-12-08")
        self.assertNotIn("sleepLevels", result)
        self.assertIn("sleepScores", result)

    async def test_sleep_uses_requested_day_and_respects_full_detail(self):
        await self._invoke("garmin_get_sleep", day="2026-12-08", detail="full")
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_sleep", "2026-12-08"
        )

    async def test_body_battery_uses_range_method_and_rejects_overlong_range(self):
        await self._invoke("garmin_get_body_battery",
                           start="2026-12-01", end="2026-12-03")
        self.garmin.read_data.assert_awaited_with(
            "principal-test", "get_body_battery", "2026-12-01", "2026-12-03", None
        )
        self.garmin.read_data.reset_mock()
        with self.assertRaisesRegex(ValueError, "limited to 94 days"):
            await self._invoke(
                "garmin_get_body_battery",
                start="2026-01-01", end=(date(2026, 1, 1) + timedelta(days=94)).isoformat(),
            )
        self.garmin.read_data.assert_not_awaited()

    async def test_daily_metric_range_is_bounded_and_invalid_dates_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "limited to 366 days"):
            await self._invoke(
                "garmin_get_steps",
                start="2026-01-01", end=(date(2026, 1, 1) + timedelta(days=366)).isoformat(),
            )
        self.garmin.read_data.assert_not_awaited()
        with self.assertRaises(ValueError):
            await self._invoke("garmin_get_steps", start="not-a-date", end="2026-12-03")
        self.garmin.read_data.assert_not_awaited()

    async def test_hydration_uses_range_method_and_sleep_hrv_use_day_methods(self):
        await self._invoke("garmin_get_hydration", start="2026-12-02", end="2026-12-03")
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_hydration", "2026-12-02", "2026-12-03"
        )

        self.garmin.read_data.reset_mock()
        await self._invoke("garmin_get_sleep", day="2026-12-03")
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_sleep", "2026-12-03"
        )

        self.garmin.read_data.reset_mock()
        await self._invoke("garmin_get_hrv", date="2026-12-03")
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_hrv", "2026-12-03"
        )

    async def test_daily_sleep_and_hrv_summaries_use_range_methods(self):
        await self._invoke(
            "garmin_get_sleep_summaries", start="2026-12-01", end="2026-12-02"
        )
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_sleep_summaries", "2026-12-01", "2026-12-02"
        )

        self.garmin.read_data.reset_mock()
        await self._invoke(
            "garmin_get_hrv_summaries", start="2026-12-01", end="2026-12-02"
        )
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_hrv_summaries", "2026-12-01", "2026-12-02"
        )

    async def test_daily_summaries_use_range_method(self):
        await self._invoke("garmin_get_daily_summaries",
                           start="2026-12-01", end="2026-12-02")
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_daily_summaries", "2026-12-01", "2026-12-02"
        )

    async def test_spo2_maps_to_the_connect_read_adapter(self):
        await self._invoke("garmin_get_spo2", date="2026-12-03")
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_spo2", "2026-12-03", False,
        )

    async def test_wellness_activities_map_to_bounded_connect_read(self):
        await self._invoke(
            "garmin_get_wellness_activities",
            start="2026-12-01", end="2026-12-03",
        )
        self.garmin.read_data.assert_awaited_once_with(
            "principal-test", "get_wellness_activities", "2026-12-01", "2026-12-03",
        )


if __name__ == "__main__":
    unittest.main()
