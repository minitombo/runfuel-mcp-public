import unittest
from unittest import mock

from api import index, request_identity


class GarminCalendarResponseShapeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.principal_token = request_identity.set_principal("calendar-shape-principal")

    async def asyncTearDown(self):
        request_identity.reset_principal(self.principal_token)

    async def _call(self, response, compact=False):
        garmin = mock.AsyncMock()
        garmin.get_calendar.return_value = response
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(None, garmin, None, None),
        ):
            result = await index.garmin_connect_get_calendar(
                "2026-12-01", "2026-12-07", compact=compact,
            )
        garmin.get_calendar.assert_awaited_once_with(
            "calendar-shape-principal", "2026-12-01", "2026-12-07",
            compact=compact,
        )
        return result

    async def test_single_calendar_object_is_returned_as_one_item_list(self):
        entry = {
            "scheduledWorkoutId": 456,
            "date": "2026-12-04",
            "workout": {"workoutId": 123, "workoutName": "Easy Run"},
        }
        result = await self._call(entry)
        self.assertEqual(result, [entry])

    async def test_empty_calendar_response_is_an_empty_list(self):
        self.assertEqual(await self._call({}), [])
        self.assertEqual(await self._call(None), [])

    async def test_provider_audit_dates_are_preserved_without_timezone_guessing(self):
        entry = {
            "scheduledWorkoutId": 456,
            "date": "2026-12-06",
            "createdDate": "2026-12-05",
            "updatedDate": "2026-12-05",
        }
        result = await self._call(entry)
        self.assertEqual(result[0]["date"], "2026-12-06")
        self.assertEqual(result[0]["createdDate"], "2026-12-05")
        self.assertEqual(result[0]["updatedDate"], "2026-12-05")

    async def test_calendar_list_shape_is_preserved(self):
        entries = [
            {"scheduledWorkoutId": 456, "date": "2026-12-04"},
            {"scheduledWorkoutId": 457, "date": "2026-12-05"},
        ]
        self.assertEqual(await self._call(entries), entries)

    async def test_compact_option_is_forwarded_to_garmin_service(self):
        compact_entries = [
            {
                "workoutScheduleId": 456,
                "workoutId": 123,
                "date": "2026-12-04",
                "workoutName": "Easy Run",
                "sport": "running",
            }
        ]
        result = await self._call(compact_entries, compact=True)
        self.assertEqual(result, compact_entries)

    async def test_malformed_calendar_response_is_rejected(self):
        garmin = mock.AsyncMock()
        garmin.get_calendar.return_value = "not-a-calendar"
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(None, garmin, None, None),
        ):
            with self.assertRaisesRegex(RuntimeError, "unexpected response shape"):
                await index.garmin_connect_get_calendar(
                    "2026-12-01", "2026-12-07",
                )


if __name__ == "__main__":
    unittest.main()
